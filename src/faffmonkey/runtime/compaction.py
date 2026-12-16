from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from faffmonkey.config import CompactionConfig, Config, ConfigError, DailyNoteConfig, ModelConfig
from faffmonkey.runtime.bootstrap import _find_template_dir, strip_html_comments
from faffmonkey.runtime.ingest import flag_response
from faffmonkey.runtime.redaction import redact
from faffmonkey.runtime.retry import provider_complete_with_timeout
from faffmonkey.runtime.session import SessionStore
from faffmonkey.runtime.tokens import count_tokens, cut_to_budget
from faffmonkey.runtime.tools import _safe_write_text, memory_lines
from faffmonkey.runtime.trust import read_and_check_trust
from faffmonkey.seams.provider import Provider
from faffmonkey.types import CompletionRequest, Message, ToolCall

logger = logging.getLogger(__name__)

MAX_TOOL_RESULT_CHARS = 2000
_NOTHING_TO_SAVE = "NOTHING_TO_SAVE"

_SUMMARY_PROMPT = (
    "Summarise this conversation so it can continue without the earlier messages. "
    'Write "(none)" under a section with nothing in it. Keep each section short.'
)

_RESUMARY_TEMPLATE = (
    "<previous-summary>\n"
    "{existing_summary}\n"
    "</previous-summary>\n\n"
    "Update the summary:\n"
    "- PRESERVE existing information still relevant\n"
    "- ADD new progress, decisions, context\n"
    "- UPDATE what has changed\n"
    "- REMOVE items no longer relevant"
)

_AGGRESSIVE_PROMPT = (
    "Summarise this conversation very briefly: one sentence per section at most. "
    'Write "(none)" under a section with nothing in it.'
)

_TRUNCATION_WARNING = "[WARNING: conversation heavily truncated due to compaction failure]"
_TRUNCATION_MARKER = "[Earlier conversation truncated for context management]"


def load_rules(state_dir: Path | None, name: str) -> str:
    """Use the operator's rules, falling back to the named shipped template."""
    if state_dir is not None:
        path = state_dir / name
        if path.exists():
            return strip_html_comments(path.read_text(encoding="utf-8"))
    template_dir = _find_template_dir()
    if template_dir is None:
        raise FileNotFoundError(f"{name} template directory not found")
    return strip_html_comments(
        (template_dir / "state" / name).read_text(encoding="utf-8")
    )


def _serialize_messages(
    messages: list[Message],
    tool_result_chars: int | None = MAX_TOOL_RESULT_CHARS,
    *,
    include_tool_arguments: bool = False,
) -> str:
    """Tool results are cut to tool_result_chars for the summariser, where
    a file dump is noise; None keeps them whole, which is what the size
    check needs because the provider receives them whole."""
    lines: list[str] = []
    for msg in messages:
        content = msg.content
        if (
            content and msg.role == "tool"
            and tool_result_chars is not None and len(content) > tool_result_chars
        ):
            content = content[:tool_result_chars] + "..."
        if content:
            lines.append(f"[{msg.role}]: {content}")
        if msg.tool_calls:
            for tc in msg.tool_calls:
                arguments = f" {json.dumps(tc.arguments)}" if include_tool_arguments else ""
                lines.append(f"[{msg.role}]: (tool_call: {tc.name}{arguments})")
    return "\n".join(lines)


def _find_existing_summary(messages: list[Message]) -> str | None:
    """A truncation fallback is raw transcript, not a summary: it is left in
    the conversation so it is chunked and summarised like the rest."""
    for msg in messages:
        if msg.role == "system" and msg.content and not msg.content.startswith(_TRUNCATION_WARNING):
            return msg.content
    return None


def _is_nothing_to_save(text: str) -> bool:
    normalized = text.strip().strip("`").removesuffix(".").strip("`").strip()
    return normalized == _NOTHING_TO_SAVE


def _save_attempt(
    provider: Provider,
    messages: list[Message],
    model_config: ModelConfig,
    tool_schema: dict,
) -> list[ToolCall] | None:
    """One model's attempt to save a daily note: the request and one nudge.

    The reply must call the offered tool with nonblank string content or
    give the nothing-to-save marker.
    Anything else is corrected once, naming the offered tool and any
    unoffered tools the model called. None means failure; an empty batch
    means the model explicitly had nothing to save.
    """
    name = tool_schema["function"]["name"]
    request = CompletionRequest(
        messages=messages, model=model_config.model, tools=[tool_schema],
    )
    response = provider_complete_with_timeout(provider, request, float(model_config.timeout))
    for nudged in (False, True):
        tool_calls = response.tool_calls or []
        note_calls = [tc for tc in tool_calls if tc.name == name]
        valid_calls = [
            tc for tc in note_calls
            if isinstance(tc.arguments.get("content"), str) and tc.arguments["content"].strip()
        ]
        if valid_calls:
            return valid_calls
        if not tool_calls and _is_nothing_to_save(response.text):
            return []
        if nudged:
            return None
        if note_calls:
            logger.warning("%s: %s call had no content", name, model_config.model)
            did = f"Your {name} call had no content."
        elif tool_calls:
            names = ", ".join(sorted({tc.name for tc in tool_calls}))
            logger.warning("%s: %s called %s instead of %s", name, model_config.model, names, name)
            did = f"You called {names}, which does not exist in this step."
        else:
            logger.warning("%s: %s answered in prose: %.200s", name, model_config.model, response.text)
            did = "You answered in prose."
        nudge = (
            f"{did} {name} is the only tool here and the only way to "
            "save. Call it now, or "
            f"reply with exactly {_NOTHING_TO_SAVE}."
        )
        request = CompletionRequest(
            messages=[
                *messages,
                Message(role="assistant", content=response.text),
                Message(role="user", content=nudge),
            ],
            model=model_config.model,
            tools=[tool_schema],
        )
        response = provider_complete_with_timeout(provider, request, float(model_config.timeout))


MAX_DAILY_NOTE_CHARS = 2000


def read_name(path: Path) -> str:
    if not path.exists():
        return ""
    content = strip_html_comments(path.read_text(encoding="utf-8"))
    return next(
        (line.removeprefix("Name:").strip() for line in content.splitlines()
         if line.startswith("Name:")),
        "",
    )


def _daily_note_prompt(date: str, workspace: Path) -> str:
    name = read_name(workspace / "USER.md")
    name_instruction = (
        f"The user's name is {redact(name)}. "
        if name else 'Call the user "the user". '
    )
    return (
        "Below are the latest messages between the user and the agent, "
        f"from {date}. {name_instruction}Call daily_note with what is worth "
        "keeping from them, following the memory rules below; the runtime "
        f"adds it to memory/daily/{date}.md. If nothing is worth keeping, reply with "
        f"exactly {_NOTHING_TO_SAVE}."
    )


def _pending_since_note(
    session_store: SessionStore, session_id: str,
) -> list[Message]:
    """Conversation since the last daily note: user and assistant text
    only. Tool traffic is noise for a note and may start mid-exchange."""
    cursor = session_store.daily_note_at(session_id)
    return [
        m for m in session_store.get_history(session_id, include_compacted=True)
        if m.role in ("user", "assistant")
        and m.content
        and m.timestamp is not None
        and (cursor is None or m.timestamp > cursor)
    ]


def daily_note_due(
    session_store: SessionStore,
    session_id: str,
    config: DailyNoteConfig,
    now: datetime | None = None,
) -> bool:
    """Whether the loop should ask for a daily note this turn.

    Fires when daily_note.every_turns user turns or daily_note.every_minutes
    minutes have passed since the last note, whichever comes first, and
    never when no user message is pending: an idle session costs no calls.
    """
    pending = _pending_since_note(session_store, session_id)
    user_turns = [m for m in pending if m.role == "user"]
    if not user_turns:
        return False
    if len(user_turns) >= config.every_turns:
        return True
    since = session_store.daily_note_at(session_id) or user_turns[0].timestamp
    try:
        since_dt = datetime.fromisoformat(since)
    except ValueError:
        return True
    if since_dt.tzinfo is None:
        since_dt = since_dt.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    return now - since_dt >= timedelta(minutes=config.every_minutes)


def _append_daily_note(workspace: Path, content: str, now: datetime) -> Path:
    """The runtime fixes the file and time from the covered messages.
    Left to choose, the model favours whichever log already has content."""
    path = workspace / "memory" / "daily" / f"{now.date().isoformat()}.md"
    content, _ = flag_response(content, str(path), "daily note")
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = content.strip().splitlines()
    body = f"- {now.strftime('%H:%M')} " + "\n  ".join(line.strip() for line in lines if line.strip())
    with path.open("a", encoding="utf-8") as f:
        if path.stat().st_size == 0:
            f.write(f"# {now.date().isoformat()}\n")
        f.write(f"\n{body}\n")
    return path


def remove_daily_notes(workspace: Path, start: datetime, end: datetime) -> None:
    """Remove capture entries in an inclusive local minute window.

    Work in bytes so unrelated text and line endings remain untouched.
    """
    entry = re.compile(
        rb"^(?:\r?\n)?- ((?:[01][0-9]|2[0-3]):[0-5][0-9]) [^\r\n]*(?:\r?\n|$)"
        rb"(?:  [^\r\n]*(?:\r?\n|$))*",
        re.MULTILINE,
    )
    for day in range((end.date() - start.date()).days + 1):
        date = start.date() + timedelta(days=day)
        path = workspace / "memory" / "daily" / f"{date.isoformat()}.md"
        lower = start.strftime("%H:%M").encode() if date == start.date() else b"00:00"
        upper = end.strftime("%H:%M").encode() if date == end.date() else b"23:59"
        try:
            original = path.read_bytes()
        except FileNotFoundError:
            continue
        remaining = entry.sub(
            lambda match: b"" if lower <= match[1] <= upper else match[0],
            original,
        )
        if remaining != original:
            path.write_bytes(remaining)


def _update_now(workspace: Path, current: str, replacement: object, config: Config) -> None:
    path = workspace / "NOW.md"
    if not isinstance(replacement, str) or not replacement.strip():
        logger.warning("daily_note: NOW.md replacement must be a nonblank string")
        return
    try:
        labels = {line.partition(":")[0] for line in current.splitlines() if ":" in line}
        new_labels = {line.partition(":")[0] for line in replacement.splitlines() if ":" in line}
        if not labels <= new_labels:
            logger.warning("daily_note: NOW.md replacement dropped or changed labels")
            return
        lines = memory_lines(replacement)
        limit = config.memory.limits["NOW.md"]
        if len(lines) > limit.max_lines or any(len(line) > limit.max_line_chars for _, line in lines):
            logger.warning("daily_note: NOW.md replacement exceeds memory.limits")
            return
        _, hit = flag_response(replacement, str(path), "NOW.md replacement")
        if hit is not None:
            logger.warning("daily_note: NOW.md replacement refused: %s", hit)
            return
        _safe_write_text(path, replacement)
    except (OSError, UnicodeError) as error:
        logger.warning("daily_note: could not replace NOW.md: %s", error)


def daily_note(
    session_store: SessionStore,
    session_id: str,
    workspace: Path,
    state_dir: Path,
    provider_fn: Callable[[ModelConfig], Provider],
    config: Config,
) -> bool:
    """Ask the model named by the compaction route, then the conversation
    model, whether the conversation since the last note
    holds anything for the daily log of its latest message's local date,
    and append it if so.

    Storage only: history is untouched, no compaction, no new session.
    The cursor advances after a note or an explicit NOTHING_TO_SAVE.
    Unconfirmed capture leaves the cursor where it was so the next
    due turn tries again.
    """
    pending = _pending_since_note(session_store, session_id)
    if not pending:
        return True
    latest = max(m.timestamp for m in pending if m.timestamp is not None)
    now = datetime.fromisoformat(latest).astimezone(config.timezone)
    date = now.date().isoformat()
    now_file = read_and_check_trust("NOW.md", workspace)
    now_content = now_file.content if now_file is not None else None
    prompt = _daily_note_prompt(date, workspace)
    if now_content is not None:
        changed = datetime.fromtimestamp((workspace / "NOW.md").stat().st_mtime, config.timezone)
        prompt += (
            f"\n\nThe latest message's local time is {now.isoformat(sep=' ', timespec='minutes')}. "
            f"NOW.md was last changed {changed.isoformat(sep=' ', timespec='minutes')}. "
            "Review the current NOW.md below against this same conversation. "
            "Rewrite any line the conversation made untrue, or that is no longer likely true at that time. "
            "Return the whole file in "
            "daily_note's now argument, keeping every label exactly as written, brackets included. "
            "A label is the text before the first colon on a line. "
            "Leave now out when every line is still true.\n\nCurrent NOW.md:\n"
            + redact(now_content)
        )
    system = Message(
        role="system",
        content=prompt
        + "\n\nMemory rules:\n" + load_rules(state_dir, "memory-rules.md"),
    )
    conversation = [Message(role=m.role, content=redact(m.content)) for m in pending]
    tool_schema = {
        "type": "function",
        "function": {
            "name": "daily_note",
            "description": f"Add short notes to memory/daily/{date}.md.",
            "parameters": {
                "type": "object",
                "properties": {
                    "content": {
                        "type": "string",
                        "description": "Notes for the log, following the memory rules.",
                    },
                },
                "required": ["content"],
            },
        },
    }
    if now_content is not None:
        tool_schema["function"]["parameters"]["properties"]["now"] = {
            "type": "string",
            "description": "The whole updated NOW.md, with every existing label preserved exactly.",
        }
    # The compaction route's model is tried first, then the conversation model.
    calls = None
    answered_wrongly: set[tuple[str, str]] = set()
    for task in ("compaction", "conversation"):
        try:
            model_config = config.resolve_model(task)
        except ConfigError:
            continue
        key = (model_config.provider, model_config.model)
        if key in answered_wrongly:
            continue
        budget = int(model_config.context_window * 0.4)
        sizes = [count_tokens(m.content or "") for m in conversation]
        total = count_tokens(system.content or "") + sum(sizes)
        omitted = 0
        while total > budget and omitted < len(conversation) - 1:
            total -= sizes[omitted]
            omitted += 1
        messages = [system, *conversation[omitted:]]
        if total > budget:
            messages[-1] = Message(
                role=messages[-1].role,
                content=cut_to_budget(
                    messages[-1].content or "", budget - count_tokens(system.content or ""),
                ),
            )
        if omitted:
            logger.warning(
                "daily_note: %s left out %d oldest pending messages to fit its budget",
                model_config.model, omitted,
            )
        try:
            calls = _save_attempt(
                provider_fn(model_config), messages, model_config, tool_schema,
            )
        except Exception as e:
            logger.warning("daily_note: %s model failed: %s", task, e)
            continue
        if calls is not None:
            break
        answered_wrongly.add(key)
    if calls is None:
        return False

    for tc in calls:
        content = tc.arguments["content"]
        if len(content) > MAX_DAILY_NOTE_CHARS:
            logger.warning(
                "daily_note: cutting content of %d characters to the %d character limit",
                len(content), MAX_DAILY_NOTE_CHARS,
            )
            content = content[:MAX_DAILY_NOTE_CHARS]
        path = _append_daily_note(workspace, content, now)
        logger.info("daily_note: appended to %s", path.name)
        if now_content is not None and "now" in tc.arguments:
            _update_now(workspace, now_content, tc.arguments["now"], config)
    session_store.set_daily_note_at(session_id, latest)
    return True


@dataclass(frozen=True)
class PromptUsage:
    session_id: str
    prompt_tokens: int
    message_ids: frozenset[str]
    compacted_count: int


def should_compact(
    session_store: SessionStore,
    session_id: str,
    config: CompactionConfig,
    context_window: int,
    system_tokens: int,
    last_request: PromptUsage | None = None,
) -> bool:
    """The provider's count covers tool definitions, images and the style
    reminder that a text estimate misses.

    The fallback estimate includes the system prompt because it can take
    two thirds of the compaction threshold on its own (more with
    --allow-overflow); history measured alone can pass the
    window without ever reaching the threshold.
    """
    count = session_store.message_count(session_id)
    if count >= config.hard_message_limit:
        return True
    history = session_store.get_history(session_id)
    tokens = system_tokens
    if (
        last_request is not None
        and last_request.prompt_tokens > 0
        and last_request.session_id == session_id
        and last_request.compacted_count == (
            session_store.message_count(session_id, include_compacted=True) - len(history)
        )
        and last_request.message_ids <= {m.id for m in history}
    ):
        tokens = last_request.prompt_tokens
        history = [m for m in history if m.id not in last_request.message_ids]
    sent = _serialize_messages(
        history, tool_result_chars=None, include_tool_arguments=True,
    )
    tokens += count_tokens(sent)
    return tokens >= int(context_window * config.threshold)


def _determine_protected_tail(
    messages: list[Message],
    protect_last_n: int,
) -> list[Message]:
    if len(messages) <= protect_last_n:
        return list(messages)

    tail_start = len(messages) - protect_last_n

    while 0 < tail_start < len(messages):
        msg = messages[tail_start]
        if msg.role == "tool" and msg.tool_call_id:
            tail_start -= 1
        else:
            break

    return list(messages[tail_start:])


def _just_after(timestamp: str | None) -> str:
    """One microsecond after a stored timestamp.

    get_history orders by timestamp, so a stub result with no timestamp
    would take the current wall clock on insert and land at the end of
    the conversation, detached from the call it answers; strict providers
    reject that sequence on every subsequent turn.
    """
    try:
        dt = datetime.fromisoformat(timestamp)
    except ValueError:
        return timestamp
    return (dt + timedelta(microseconds=1)).isoformat()


def _strip_orphaned_tool_messages(tail: list[Message]) -> list[Message]:
    tail_assistant_tc_ids: set[str] = set()
    for m in tail:
        if m.role == "assistant" and m.tool_calls:
            for tc in m.tool_calls:
                tail_assistant_tc_ids.add(tc.id)

    orphaned = {
        m.tool_call_id
        for m in tail
        if m.role == "tool" and m.tool_call_id
        and m.tool_call_id not in tail_assistant_tc_ids
    }

    if orphaned:
        logger.warning(
            "compaction: stripping %d orphaned tool result messages from tail",
            len(orphaned),
        )
        tail = [
            m for m in tail
            if not (m.role == "tool" and m.tool_call_id in orphaned)
        ]

    tail_result_ids: set[str] = set()
    for m in tail:
        if m.role == "tool" and m.tool_call_id:
            tail_result_ids.add(m.tool_call_id)

    orphaned_calls: dict[int, list[ToolCall]] = {}
    for i, m in enumerate(tail):
        if m.role == "assistant" and m.tool_calls:
            for tc in m.tool_calls:
                if tc.id not in tail_result_ids:
                    orphaned_calls.setdefault(i, []).append(tc)

    if orphaned_calls:
        total = sum(len(v) for v in orphaned_calls.values())
        logger.warning(
            "compaction: stubbing %d orphaned tool calls with error results",
            total,
        )
        result: list[Message] = []
        for i, m in enumerate(tail):
            result.append(m)
            if i in orphaned_calls:
                for tc in orphaned_calls[i]:
                    result.append(Message(
                        role="tool",
                        content="[error: tool result lost during compaction]",
                        tool_call_id=tc.id,
                        timestamp=_just_after(m.timestamp),
                    ))
        return result

    return tail


# Half the context window leaves room for the prompt, the running summary
# and the reply.
_SUMMARY_INPUT_FRACTION = 0.5


def _input_chunks(serialised: str, context_window: int) -> list[str]:
    """Keep lines whole where possible within the summariser's token budget."""
    budget = max(int(context_window * _SUMMARY_INPUT_FRACTION), 1024)
    chunks: list[str] = []
    current: list[str] = []
    size = 0
    for line in serialised.splitlines(keepends=True):
        line_tokens = count_tokens(line)
        # Per-line rounding makes this sum an upper bound for the joined text.
        if current and size + line_tokens > budget:
            chunks.append("".join(current))
            current, size = [], 0
        if line_tokens > budget:
            # Bound prefix probes using the line's average token density;
            # higher local density only requires halving these short probes.
            piece_chars = len(line) * budget // line_tokens
            start = 0
            while start < len(line):
                end = min(start + piece_chars, len(line))
                piece = line[start:end]
                piece_tokens = count_tokens(piece)
                while piece_tokens > budget:
                    end = start + (end - start) // 2
                    piece = line[start:end]
                    piece_tokens = count_tokens(piece)
                if end == len(line):
                    line, line_tokens = piece, piece_tokens
                    break
                chunks.append(piece)
                start = end
        current.append(line)
        size += line_tokens
    if current or not chunks:
        chunks.append("".join(current))
    return chunks


def _summarise_with(
    provider: Provider,
    mc: ModelConfig,
    serialised: str,
    first_prompt: str,
    existing: str | None,
    max_tokens: int,
    temperature: float,
    summary_rules: str,
) -> str | None:
    """One request per chunk, each folding its chunk into the summary so
    far. The compaction slot is usually the cheap model, whose window may
    be a fraction of the conversation model's; a single request holding
    the whole head would be refused by exactly the setups that need it."""
    summary = existing
    for chunk in _input_chunks(serialised, mc.context_window):
        prompt = (
            _RESUMARY_TEMPLATE.format(existing_summary=summary)
            if summary
            else first_prompt
        )
        request = CompletionRequest(
            messages=[
                Message(role="system", content=prompt + "\n\nSummary rules:\n" + summary_rules),
                Message(role="user", content=chunk),
            ],
            model=mc.model,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        resp = provider_complete_with_timeout(provider, request, float(mc.timeout))
        if not resp.text:
            return None
        summary = resp.text
    return summary


def _summarise(
    messages: list[Message],
    provider_fn: Callable[[ModelConfig], Provider],
    config: Config,
    state_dir: Path | None = None,
) -> str | None:
    summary_rules = load_rules(state_dir, "summary-rules.md")
    existing = _find_existing_summary(messages)
    tier1_messages = messages
    if existing is not None:
        summary_index = next(
            i for i, msg in enumerate(messages)
            if msg.role == "system" and msg.content == existing
        )
        tier1_messages = messages[:summary_index] + messages[summary_index + 1:]

    tier1_mc: ModelConfig | None = None
    try:
        tier1_mc = config.resolve_model("compaction")
        summary = _summarise_with(
            provider_fn(tier1_mc), tier1_mc, _serialize_messages(tier1_messages), _SUMMARY_PROMPT,
            existing, max_tokens=1200, temperature=0.2, summary_rules=summary_rules,
        )
        if summary:
            logger.info("compaction: summarised with %s", tier1_mc.model)
            return summary
    except Exception as e:
        logger.warning("compaction tier 1 (normal) failed: %s", e)

    try:
        # "cheap" is a model slot, not a routing task, so it is read from
        # config.models rather than through resolve_model.
        cheap_mc = config.models.get("cheap")
        if cheap_mc is None:
            raise ConfigError("no 'cheap' model slot configured")
        if tier1_mc and cheap_mc.provider == tier1_mc.provider and cheap_mc.model == tier1_mc.model:
            logger.info("compaction: cheap model same as tier-1, skipping")
        else:
            summary = _summarise_with(
                provider_fn(cheap_mc), cheap_mc, _serialize_messages(messages), _AGGRESSIVE_PROMPT,
                None, max_tokens=600, temperature=0.1, summary_rules=summary_rules,
            )
            if summary:
                logger.info("compaction: summarised with cheap fallback")
                return summary
    except Exception as e:
        logger.warning("compaction tier 2 (cheap fallback) failed: %s", e)

    return None


def _deterministic_truncate(messages: list[Message], context_window: int) -> str:
    serialised = _serialize_messages(messages)
    char_budget = max(int(context_window * 0.3), 4096)
    truncated = serialised[:char_budget]
    return f"{_TRUNCATION_WARNING}\n{truncated}\n\n{_TRUNCATION_MARKER}"


def compact(
    session_store: SessionStore,
    session_id: str,
    config: Config,
    provider_fn: Callable[[ModelConfig], Provider],
    context_window: int,
    state_dir: Path | None = None,
) -> dict:
    history = session_store.get_history(session_id)
    before_count = len(history)
    before_tokens = count_tokens(_serialize_messages(history))

    protected = _determine_protected_tail(history, config.compaction.protect_last_n)
    head = history[: len(history) - len(protected)]

    if not head:
        logger.warning(
            "compaction: protected tail (%d messages) exceeds threshold, "
            "nothing to summarise, skipping",
            len(protected),
        )
        return {
            "before_messages": before_count,
            "after_messages": before_count,
            "before_tokens": before_tokens,
            "after_tokens": before_tokens,
            "skipped": True,
        }

    original_tail = protected
    protected = _strip_orphaned_tool_messages(original_tail)
    protected_ids = {msg.id for msg in protected if msg.id is not None}
    orphaned = [msg for msg in original_tail if msg.id not in protected_ids]

    # Summarise OUTSIDE any transaction -- this makes a network call.
    summary_text = _summarise(head, provider_fn, config, state_dir)
    if summary_text is None:
        summary_text = _deterministic_truncate(head, context_window)
        logger.info("compaction: fell back to deterministic truncation")
    else:
        summary_text, _ = flag_response(summary_text, "<compaction>", "compaction summary")

    # Acquire write lock ONLY for the atomic swap.
    session_store.begin()
    try:
        current_count = session_store.message_count(session_id)
        if current_count != before_count:
            session_store.rollback()
            logger.warning(
                "compaction aborted: message count changed during summarisation "
                "(%d -> %d), will retry next cycle",
                before_count,
                current_count,
            )
            return {"aborted": True, "reason": "concurrent_modification"}

        session_store.mark_compacted(
            session_id, [msg.id for msg in head + orphaned if msg.id is not None],
        )
        summary_ts = head[0].timestamp if head and head[0].timestamp else None
        session_store.append_message(
            session_id, "system", summary_text, timestamp=summary_ts,
        )
        for msg in protected:
            if msg.id is not None:
                continue
            session_store.append_message(
                session_id,
                msg.role,
                msg.content or None,
                msg.tool_calls,
                msg.tool_call_id,
                timestamp=msg.timestamp,
                images=msg.images or None,
            )
        session_store.commit()
    except Exception:
        session_store.rollback()
        raise

    after_count = 1 + len(protected)
    after_text = summary_text + _serialize_messages(protected)
    after_tokens = count_tokens(after_text)

    logger.info(
        "compaction: %d -> %d messages, %d -> %d tokens",
        before_count, after_count, before_tokens, after_tokens,
    )

    return {
        "before_messages": before_count,
        "after_messages": after_count,
        "before_tokens": before_tokens,
        "after_tokens": after_tokens,
    }
