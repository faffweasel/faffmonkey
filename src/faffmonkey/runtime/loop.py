from __future__ import annotations

import dataclasses
import json
import logging
import os
import re
import shlex
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from faffmonkey.config import (
    DEFAULT_CONTEXT_WINDOW,
    DEFAULT_MAX_ATTACHMENT_MIB,
    Config,
    ConfigError,
    ModelConfig,
    read_json_object,
    write_json_object,
)
from faffmonkey.runtime.bootstrap import BootstrapResult, with_style_reminder, with_system_prompt
from faffmonkey.runtime.compaction import PromptUsage
from faffmonkey.runtime.ingest import flag_response, scan_patterns, strip_invisible
from faffmonkey.runtime.redaction import redact
from faffmonkey.runtime.retry import provider_complete_with_timeout, retry_with_fallback, run_with_timeout
from faffmonkey.runtime.scheduler import CRON_DELIVERY_PREFIX, parse_timestamp, recent_cron_runs
from faffmonkey.runtime.session import MAIN_SESSION_KEY, SessionStore
from faffmonkey.runtime.skills import invoke as skill_invoke, load_full as skill_load_full, scan_skills
from faffmonkey.runtime.tools import ApprovalRequired, ToolRegistry
from faffmonkey.runtime.tokens import BudgetResult, check_budget, count_tokens
from faffmonkey.seams.channel import Channel
from faffmonkey.seams.provider import Provider
from faffmonkey.seams.synthesiser import NoopSynthesiser, Synthesiser
from faffmonkey.seams.transcriber import NoopTranscriber, Transcriber
from faffmonkey.types import (
    CompletionRequest,
    CompletionResponse,
    ContextLengthError,
    InboundMessage,
    Message,
    OutboundMessage,
    TokenUsage,
    ToolCall,
    ToolResult,
)

logger = logging.getLogger(__name__)

MAX_TOOL_CALLS_PER_TURN = 50
MAX_LLM_CALLS_PER_TURN = 25
INACTIVITY_TIMEOUT = 600
MAX_TURN_DURATION = 3600
# How many images a single request may carry. Older ones degrade to a
# text reference, so a long conversation full of photos cannot quietly
# grow into a megabyte of base64 per turn.
MAX_REQUEST_IMAGES = 4
EMPTY_RESPONSE_RETRIES = 3
# /model names come from chat messages and are saved to state/config.json,
# so validate their format before changing the slot.
_MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
EMPTY_RESPONSE_NUDGE = "[Runtime notice, not from the user: your last turn had no visible response. Please continue.]"

SLASH_COMMANDS = {
    "/help": "list available slash commands",
    "/status": "show runtime status",
    "/new": "note this conversation in today's log, then start a new session",
    "/clear": "delete this conversation and its notes in the daily log",
    "/retry": (
        "replace the latest user message's final reply; /retry [correction] corrects how it was read. "
        "The correction is not saved; type it again for another /retry"
    ),
    "/approve": "run the waiting tool call and continue the conversation",
    "/decline": "decline the waiting tool call",
    "/model": "show model config, or /model <slot> [provider] <model> to switch",
    "/compact": "force compaction now",
    "/skill": "invoke a skill: /skill <name>",
    "/cron": "list cron jobs, or /cron history <job-id>",
}


def with_request_images(history: list[Message], cutoff: int) -> list[Message]:
    """Keep at most four images from the current turn, leaving history intact."""
    messages = list(history)
    for i, m in enumerate(messages):
        if not m.images:
            continue
        if i >= cutoff and len(m.images) <= MAX_REQUEST_IMAGES:
            continue
        keep = m.images[-MAX_REQUEST_IMAGES:] if i >= cutoff else []
        refs = ", ".join(im for im in m.images if im not in keep)
        messages[i] = dataclasses.replace(
            m,
            content=f"{m.content}\n[earlier images, not resent: {refs}]".strip(),
            images=keep,
        )
    return messages


def _handle_help() -> str:
    lines = ["Available commands:"]
    for cmd, desc in SLASH_COMMANDS.items():
        lines.append(f"  {cmd:12s} {desc}")
    return "\n".join(lines)


def _is_silent_reply(text: str) -> bool:
    text = text.strip()
    if text.strip("\"'`*.").casefold() == "no_reply":
        return True
    return len(text) <= 80 and len(text.splitlines()) == 1 and (
        (text.startswith("(") and text.endswith(")"))
        or (text.startswith("[") and text.endswith("]"))
    )


def _approval_call(call: ToolCall) -> str:
    if call.name == "shell_exec":
        display = call.arguments["command"]
    else:
        display = f"{call.name} {json.dumps(call.arguments, ensure_ascii=False)}"
    return display.replace("\n", "\\n").replace("\t", "\\t")


def _cron_health_line(state_dir: Path, tz: ZoneInfo) -> str:
    runs = recent_cron_runs(state_dir, limit=None)
    if not runs:
        return "Cron: no runs recorded"

    cutoff = datetime.now(tz) - timedelta(hours=24)
    recent = []
    for run in runs:
        ts = parse_timestamp(run.timestamp, tz)
        if ts is None:
            continue
        if ts >= cutoff:
            recent.append((ts.astimezone(tz), run))
    recent.sort(key=lambda pair: pair[0], reverse=True)

    if not recent:
        return "Cron: no runs in last 24h"

    count = f"{len(recent)} run{'' if len(recent) == 1 else 's'}"
    failed = [(ts, run) for ts, run in recent if run.status == "error"]
    if not failed:
        return f"Cron: {count} in last 24h, all ok"

    shown = ", ".join(
        f"{run.job_id} {ts.strftime('%H:%M')}" for ts, run in failed[:3]
    )
    more = f", +{len(failed) - 3} more" if len(failed) > 3 else ""
    return f"Cron: {count} in last 24h, {len(failed)} failed ({shown}{more})"


def _format_status(
    config: Config,
    session_id: str | None,
    message_count: int | None,
    usage: TokenUsage,
    state_dir: Path | None,
) -> str:
    lines = ["Status:"]

    for task, slot in config.routing.items():
        mc = config.models.get(slot)
        model = mc.model if mc else "(unconfigured)"
        lines.append(f"  {task}: {model} [{slot}]")

    if session_id is None:
        lines.append("  Session: none (not persisted)")
    else:
        count = "unknown" if message_count is None else str(message_count)
        lines.append(f"  Session: {session_id} ({count} messages)")

    try:
        window = config.resolve_model("conversation").context_window
    except ConfigError:
        window = None
    if window is not None:
        lines.append(
            f"  Context window: {window} tokens, compaction at "
            f"{int(config.compaction.threshold * 100)}%"
        )

    lines.append(
        f"  Tokens this session: {usage.total_tokens}"
        f" ({usage.prompt_tokens} in, {usage.completion_tokens} out)"
    )

    if state_dir is not None:
        lines.append(f"  {_cron_health_line(state_dir, config.timezone)}")

    return "\n".join(lines)


def _find_provider_preset(provider_key: str) -> dict | None:
    from faffmonkey.cli.init import _find_project_root
    preset_dir = _find_project_root() / "contrib" / "providers" / "openai-compatible"
    for path in sorted(preset_dir.glob("*.json")):
        try:
            data = json.loads(path.read_text())
        except (ValueError, OSError):
            continue
        if isinstance(data, dict) and data.get("provider_key") == provider_key and data.get("base_url"):
            return data
    return None


def _handle_model(args: str, config: Config, state_dir: Path | None = None) -> str:
    parts = args.split()
    if not parts:
        lines = ["Model configuration:"]
        for slot, mc in config.models.items():
            lines.append(f"  {slot}: {mc.model} ({mc.provider}, {mc.base_url})")
        lines.append("")
        lines.append("Routing:")
        for task, slot in config.routing.items():
            lines.append(f"  {task} -> {slot}")
        return "\n".join(lines)

    if len(parts) not in (2, 3):
        return "Usage: /model <slot> <model>, or /model <slot> <provider> <model>"

    if len(parts) == 2:
        slot, new_model = parts
        provider_key = None
    else:
        slot, provider_key, new_model = parts
    mc = config.models.get(slot)
    if mc is None:
        available = ", ".join(config.models.keys())
        return f"Unknown slot {slot!r}. Available: {available}"

    if not _MODEL_NAME_RE.match(new_model):
        return (
            f"Invalid model name {new_model!r}. Nothing was changed. "
            "A model name starts with a letter or digit and uses only "
            "letters, digits and . _ : / -"
        )

    old_model = mc.model
    old_provider = mc.provider
    raw_extra: dict[str, object] = {}
    if provider_key is None or provider_key == mc.provider:
        config.models[slot] = dataclasses.replace(mc, model=new_model)
    else:
        # Switching provider live: resolve_provider builds from the slot's
        # ModelConfig on every call, so no restart is needed as long as the
        # provider's API key is already in the environment. Connection
        # details come from another slot on that provider, else from the
        # contrib preset.
        donor_name = next(
            (n for n, m in config.models.items() if m.provider == provider_key),
            None,
        )
        if donor_name is not None:
            donor = config.models[donor_name]
            config.models[slot] = dataclasses.replace(
                mc, provider=donor.provider, base_url=donor.base_url,
                api_key=donor.api_key, module=donor.module,
                allow_insecure=donor.allow_insecure, model=new_model,
            )
            raw_extra = {"base_url": donor.base_url, "_donor": donor_name}
        else:
            preset = _find_provider_preset(provider_key)
            if preset is None:
                known = sorted({m.provider for m in config.models.values()})
                return (
                    f"Unknown provider {provider_key!r}. Nothing was changed. "
                    f"Slots use: {', '.join(known)}; presets live in "
                    f"contrib/providers/openai-compatible/."
                )
            api_key_env = preset.get("api_key_env", "")
            api_key = os.environ.get(api_key_env, "").strip() if api_key_env else ""
            if api_key_env and not api_key:
                return (
                    f"{api_key_env} is not in the environment, so "
                    f"{provider_key} cannot be reached from this process. "
                    f"Add it to state/.env and restart, or switch from a "
                    f"slot already on {provider_key}. Nothing was changed."
                )
            config.models[slot] = dataclasses.replace(
                mc, provider=provider_key, base_url=preset["base_url"],
                api_key=api_key, module="", model=new_model,
            )
            raw_extra = {
                "base_url": preset["base_url"], "_api_key_env": api_key_env,
            }

    # The window belongs to the model, not the slot: a switch that kept
    # the old value would size compaction for the wrong model.
    from faffmonkey.cli.setup_provider import detect_context_window
    new_mc = config.models[slot]
    window = detect_context_window(new_mc.base_url, new_mc.api_key, new_model)
    if window is not None:
        config.models[slot] = dataclasses.replace(new_mc, context_window=window)
        window_note = f"context window {window} tokens (reported by the provider)"
    else:
        window_note = (
            f"context window kept at {new_mc.context_window} tokens; the provider "
            f"does not report one for {new_model}, so set "
            f"models.{slot}.context_window in config.json if that is wrong"
        )

    # Persist, or the switch reverts on restart with nothing to say so.
    # Slots stay global on purpose, so a cron job labelled "main" follows
    # the main model, which is the point of having slots.
    if state_dir is None:
        return (
            f"Switched {slot}: {old_model} -> {new_model}, {window_note}\n"
            f"(this session only; no state directory to persist to)"
        )
    switched = (
        f"Switched {slot}: {old_model} on {old_provider} -> "
        f"{new_model} on {config.models[slot].provider}, {window_note}"
    )
    config_path = state_dir / "config.json"
    try:
        raw = read_json_object(config_path, "config.json")
        models_raw = raw.setdefault("models", {})
        entry = models_raw.setdefault(slot, {})
        entry["model"] = new_model
        if window is not None:
            entry["context_window"] = window
        if raw_extra:
            entry["provider"] = config.models[slot].provider
            entry["base_url"] = raw_extra["base_url"]
            donor_name = raw_extra.get("_donor")
            if donor_name is not None:
                donor_raw = models_raw.get(donor_name, {})
                for key in ("api_key_env", "module", "allow_insecure"):
                    if key in donor_raw:
                        entry[key] = donor_raw[key]
                    else:
                        entry.pop(key, None)
            else:
                api_key_env = raw_extra.get("_api_key_env", "")
                if api_key_env:
                    entry["api_key_env"] = api_key_env
                else:
                    entry.pop("api_key_env", None)
                entry.pop("module", None)
        write_json_object(config_path, raw)
    except (ConfigError, OSError) as e:
        return f"{switched}\n(not saved: {e}; it will revert on restart)"
    return f"{switched} (saved)"


def _handle_compact(compact_fn: Callable[[], dict] | None) -> str:
    if compact_fn is None:
        return "Compaction not available (no session store)."
    stats = compact_fn()
    if stats.get("aborted"):
        return f"Compaction aborted: {stats.get('reason', 'unknown')}"
    if stats.get("skipped"):
        return "Nothing to compact (the protected tail covers the whole session)."
    return (
        f"Compaction complete.\n"
        f"  Before: {stats['before_tokens']} tokens ({stats['before_messages']} messages)\n"
        f"  After:  {stats['after_tokens']} tokens ({stats['after_messages']} messages)"
    )


def _handle_skill(
    args: str,
    workspace: Path | None = None,
    tz: str = "UTC",
    state_dir: Path | None = None,
    max_attachment_mib: int = DEFAULT_MAX_ATTACHMENT_MIB,
) -> OutboundMessage:
    # shlex, not str.split: the same quoting rule the skill_invoke tool
    # follows, so /skill and the tool behave identically.
    try:
        parts = shlex.split(args.strip())
    except ValueError as e:
        return OutboundMessage(text=f"could not parse skill input: {e}")
    if not parts:
        return OutboundMessage(text="Usage: /skill <name> [action] [args...]")

    name = parts[0]

    if workspace is None:
        return OutboundMessage(text="error: no workspace configured for skill invocation")

    full_md = skill_load_full(workspace, name)
    if full_md is None:
        available = scan_skills(workspace, state_dir)
        if available:
            names = ", ".join(n for n, _ in available)
            return OutboundMessage(text=f"skill not found: {name}. Available: {names}")
        return OutboundMessage(text=f"skill not found: {name}. No skills installed.")

    if len(parts) < 2:
        return OutboundMessage(text=f"[SKILL.md for {name}]\n\n{full_md}")

    action = parts[1]
    action_args = parts[2:] if len(parts) > 2 else []

    output, attachments, _ = skill_invoke(
        workspace, name, action, action_args, tz=tz, state_dir=state_dir,
        max_attachment_mib=max_attachment_mib,
    )
    return OutboundMessage(text=output, attachments=attachments)


def _handle_cron(
    args: str, workspace: Path | None = None, state_dir: Path | None = None,
    tz: ZoneInfo | None = None,
) -> str:
    """Deterministic cron visibility: no LLM call and no skill invocation,
    so it works even when the agent or its model is the thing being
    debugged. Reuses the faff cron renderers via stdout capture rather than
    duplicating their formatting."""
    if workspace is None or state_dir is None:
        return "error: cron inspection needs a workspace and state directory"
    import io
    from contextlib import redirect_stdout

    from faffmonkey.cli.cron import run_cron_history, run_cron_list

    parts = args.split()
    buf = io.StringIO()
    try:
        if not parts:
            with redirect_stdout(buf):
                run_cron_list(state_dir, workspace)
        elif parts[0] == "history" and len(parts) == 2:
            with redirect_stdout(buf):
                run_cron_history(state_dir, parts[1], tz=tz)
        else:
            return "Usage: /cron, or /cron history <job-id>"
    except Exception as e:
        return f"error reading cron state: {e}"
    out = buf.getvalue().strip()
    return out or "No cron output."


def handle_slash_command(
    text: str,
    config: Config,
    clear_history: Callable[[], None],
    new_session: Callable[[], None],
    status_fn: Callable[[], str],
    delete_fn: Callable[[], None],
    workspace: Path | None = None,
    compact_fn: Callable[[], dict] | None = None,
    capture_fn: Callable[[], bool] | None = None,
    state_dir: Path | None = None,
) -> str | OutboundMessage | None:
    text = text.strip()
    if not text.startswith("/"):
        return None

    parts = text.split(None, 1)
    cmd = parts[0].lower()
    args = parts[1] if len(parts) > 1 else ""

    if cmd == "/help":
        return _handle_help()
    if cmd == "/status":
        return status_fn()
    if cmd == "/new":
        captured = True
        if capture_fn is not None:
            try:
                captured = capture_fn()
            except Exception:
                captured = False
                logger.exception("daily capture failed during /new; starting a new session")
        clear_history()
        new_session()
        if captured:
            return "Started a new session."
        return (
            "Started a new session. This conversation couldn't be noted in "
            "today's log yet; it's kept, and I'll note it once the provider is back."
        )
    if cmd == "/clear":
        delete_fn()
        new_session()
        return (
            "Deleted this conversation and its notes in the daily log. "
            "Anything I saved to a person, project or MEMORY.md stays; ask me to forget it."
        )
    if cmd == "/model":
        return _handle_model(args, config, state_dir)
    if cmd == "/compact":
        return _handle_compact(compact_fn)
    if cmd == "/skill":
        return _handle_skill(
            args, workspace=workspace, tz=str(config.timezone), state_dir=state_dir,
            max_attachment_mib=config.max_attachment_mib,
        )
    if cmd == "/cron":
        return _handle_cron(args, workspace=workspace, state_dir=state_dir, tz=config.timezone)

    return f"Unknown command: {cmd}. Type /help for available commands."


@dataclasses.dataclass
class _FixedContentBudget:
    result: BudgetResult
    overhead: list[tuple[str, int]]
    largest: str


class AgentLoop:
    def __init__(
        self,
        resolve_provider: Callable[[ModelConfig], Provider],
        config: Config,
        channel: Channel,
        system_prompt: str = "",
        context_window: int = DEFAULT_CONTEXT_WINDOW,
        db_path: Path | None = None,
        channel_id: str = "cli",
        tool_registry: ToolRegistry | None = None,
        workspace: Path | None = None,
        allow_overflow: bool = False,
        bootstrap_file_tokens: dict[str, int] | None = None,
        session_lock: threading.RLock | None = None,
        session_key: str | None = None,
        on_activity: Callable[[str], None] | None = None,
        transcriber: Transcriber | None = None,
        synthesiser: Synthesiser | None = None,
        state_dir: Path | None = None,
        system_prompt_fn: Callable[[], BootstrapResult] | None = None,
        conversation_slot: str | None = None,
        config_readonly: bool = False,
        reminder: str = "",
    ) -> None:
        self.resolve_provider = resolve_provider
        self.config = config
        self._conversation_slot = conversation_slot
        self._config_readonly = config_readonly
        # Callers that are not a person (cron) need to tell an answer from
        # the "provider gave us nothing" message, which is ordinary text.
        self.last_response_empty = False
        self.channel = channel
        self.system_prompt = system_prompt
        self._reminder = reminder
        self._system_prompt_fn = system_prompt_fn
        self._bootstrap_file_tokens = dict(bootstrap_file_tokens or {})
        self._workspace = workspace
        self._context_window = context_window
        self.history: list[Message] = []
        self._turn_is_group = False
        self._turn_fallback_model: str | None = None
        self._after_reply_due = False
        self._db_path = db_path
        self._state_dir = state_dir
        self._store: SessionStore | None = None
        self._channel_id = channel_id
        # Which conversation this loop is in. Defaults to the channel name;
        # faff run passes MAIN_SESSION_KEY for every channel it hosts, to share one.
        self._session_key = session_key or channel_id
        self._active_key = self._session_key
        self._session_id: str | None = None
        self._last_prompt_usage: PromptUsage | None = None
        self._tools = tool_registry
        self._turn_start: float = time.monotonic()
        self._last_activity: float = self._turn_start
        self._turn_attachments: list[Path] = []
        self._session_lock = session_lock
        self._on_activity = on_activity
        self._abandoned_threads: int = 0
        self._transcriber: Transcriber = transcriber or NoopTranscriber()
        self._synthesiser: Synthesiser = synthesiser or NoopSynthesiser()
        self.usage_total = TokenUsage()

        content = self._fixed_content_budget(context_window)
        result = content.result
        if not result.ok and not allow_overflow:
            by_size = sorted(
                (bootstrap_file_tokens or {}).items(),
                key=lambda x: x[1],
                reverse=True,
            )
            for path, tokens in by_size:
                logger.warning("bootstrap file: %s = %d tokens", path, tokens)
            for name, tokens in content.overhead:
                logger.warning("%s: %d tokens", name, tokens)
            raise ConfigError(
                f"Bootstrap exceeds context budget"
                f" ({result.total_tokens} / {result.max_tokens} tokens)."
                f" Largest files: {content.largest}."
                f" Trim bootstrap files or use a larger model."
                f" Override with --allow-overflow."
            )
        elif not result.ok:
            logger.warning(
                "bootstrap exceeds context budget: %d/%d tokens"
                " (--allow-overflow active)",
                result.total_tokens,
                result.max_tokens,
            )

    def _fixed_content_budget(self, context_window: int) -> _FixedContentBudget:
        schemas = self._tools.schemas() if self._tools is not None else None
        tool_definitions = json.dumps(schemas) if schemas is not None else ""
        result = check_budget(
            self.system_prompt or "", context_window, self.config.compaction,
            tool_definitions=tool_definitions, reminder=self._reminder,
        )
        overhead = [
            ("tool definitions", count_tokens(tool_definitions)),
            ("reminder", count_tokens(self._reminder)),
        ]
        by_size = sorted(
            self._bootstrap_file_tokens.items(), key=lambda x: x[1], reverse=True,
        )
        largest = ", ".join(f"{p} ({t})" for p, t in by_size[:3] + overhead)
        return _FixedContentBudget(result=result, overhead=overhead, largest=largest)

    def _ensure_db(self) -> None:
        if self._store is not None or self._db_path is None:
            return
        self._store = SessionStore(self._db_path)
        session = self._store.get_or_create_main_session(self._active_key)
        self._session_id = session.id
        self.history = self._store.get_history(session.id)

    def _switch_session(self, key: str) -> None:
        """Move this loop to another conversation, e.g. a guild room.

        Every direct message shares the main session, so a group message
        needs somewhere else to go; the key follows the message.
        """
        if key == self._active_key:
            return
        self._last_prompt_usage = None
        self._active_key = key
        if self._store is not None:
            session = self._store.get_or_create_main_session(key)
            self._session_id = session.id
            self.history = self._store.get_history(session.id)

    def clear_history(self) -> None:
        self._last_prompt_usage = None
        if self._store is not None and self._session_id is not None:
            self._store.deactivate_session(self._session_id)
            self._session_id = None
        self.history = []
        # /status calls this "Tokens this session", so a session reset has
        # to reset it.
        self.usage_total = TokenUsage()

    def _delete_conversation(self) -> None:
        if self._store is not None and self._session_id is not None:
            if self._active_key == MAIN_SESSION_KEY and self._workspace is not None:
                from faffmonkey.runtime.compaction import remove_daily_notes

                messages = self._store.get_history(self._session_id, include_compacted=True)
                if messages:
                    start = datetime.fromisoformat(messages[0].timestamp).astimezone(self.config.timezone)
                    end = datetime.now(self.config.timezone)
                    remove_daily_notes(self._workspace, start, end)
            self._store.delete_session(self._session_id)
            self._session_id = None
        self.clear_history()

    def _new_session(self) -> None:
        if self._store is not None:
            session = self._store.get_or_create_main_session(self._active_key)
            self._session_id = session.id

    def _mark_activity(self) -> None:
        self._last_activity = time.monotonic()

    def _check_turn_duration(self) -> bool:
        """True when the turn must stop.

        Two timers, not one. The inactivity clock resets whenever the turn
        actually makes progress, so a long chain of quick tools does not
        look like a hang; the absolute cap stops a turn that is genuinely
        making progress from running all day.
        """
        now = time.monotonic()
        if (now - self._last_activity) >= INACTIVITY_TIMEOUT:
            return True
        return (now - self._turn_start) >= MAX_TURN_DURATION

    _MAX_ABANDONED_THREADS = 5

    def _dispatch_with_timeout(
        self, tc: ToolCall, timeout: float = 120.0,
        *, approved_file_hashes: dict[str, str] | None = None,
        skill_instructions_loaded: bool = True,
    ) -> ToolResult:
        dispatch_options = {}
        if not skill_instructions_loaded:
            dispatch_options["skill_instructions_loaded"] = False
        if approved_file_hashes is not None:
            dispatch_options["approved_file_hashes"] = approved_file_hashes
        try:
            result = run_with_timeout(
                lambda: self._tools.dispatch(tc, **dispatch_options), timeout, "tool dispatch"
            )
            self.usage_total = self.usage_total + result.usage
            return result
        except TimeoutError:
            pass
        self._abandoned_threads += 1
        logger.warning(
            "tool dispatch timed out, abandoned thread #%d",
            self._abandoned_threads,
        )
        if self._abandoned_threads >= self._MAX_ABANDONED_THREADS:
            logger.error(
                "too many abandoned tool threads (%d), aborting turn",
                self._abandoned_threads,
            )
        return ToolResult(
            id=tc.id,
            content=f"tool dispatch timed out ({timeout}s)",
            is_error=True,
        )

    def _do_compact(self) -> dict:
        from faffmonkey.runtime.compaction import compact

        stats = compact(
            self._store, self._session_id, self.config,
            self.resolve_provider,
            self._turn_window(),
            state_dir=self._state_dir or (self._workspace.parent / "state" if self._workspace else None),
        )
        if not stats.get("aborted"):
            self.history = self._store.get_history(self._session_id)
            if not stats.get("skipped"):
                self._last_prompt_usage = None
        return stats

    def _do_status(self) -> str:
        message_count: int | None = None
        if self._store is not None and self._session_id is not None:
            try:
                message_count = self._store.message_count(self._session_id)
            except sqlite3.Error as e:
                logger.warning("status: message count failed: %s", e)
        return _format_status(
            self.config, self._session_id, message_count,
            self.usage_total, self._state_dir,
        )

    def _turn_window(self) -> int:
        """The window of the model this turn goes to. A cron job on another
        slot, or a /model switch mid-session, is sized from its own model
        rather than from the conversation slot's number at start-up."""
        try:
            return self._resolve_turn_model(self._turn_task()).context_window
        except ConfigError:
            return self._context_window

    def _maybe_compact(self) -> None:
        """Compact if needed, and never lose a turn because it failed.

        This runs after reply delivery is attempted. A session that is too
        large is a problem for the next turn, so compaction must not hold
        up the reply.
        """
        if not (self._store and self._session_id):
            return
        from faffmonkey.runtime.compaction import should_compact

        window = self._turn_window()
        content = self._fixed_content_budget(window)
        threshold = int(window * self.config.compaction.threshold)
        if content.result.total_tokens >= threshold:
            logger.warning(
                "Fixed request content reaches compaction threshold (%d / %d tokens)."
                " Compaction will run every turn until it is trimmed. Largest files: %s.",
                content.result.total_tokens, threshold, content.largest,
            )
        try:
            if should_compact(
                self._store, self._session_id,
                self.config.compaction, self._turn_window(),
                system_tokens=count_tokens(self.system_prompt or ""),
                last_request=self._last_prompt_usage,
            ):
                self._do_compact()
        except Exception:
            logger.exception("compaction failed; continuing with the turn")

    def _maybe_daily_note(self) -> None:
        """Record the day from the loop, not from the model's goodwill.

        An instruction in AGENTS.md to append to today's log is not
        reliably followed, and a single end-of-day job that fails loses
        the whole day. Runs after reply delivery is attempted for the same
        reason compaction does.
        """
        if self._active_key != MAIN_SESSION_KEY:
            return
        if not (self._store and self._session_id and self._workspace):
            return
        from faffmonkey.runtime.compaction import daily_note, daily_note_due

        try:
            midnight = datetime.now(self.config.timezone).replace(
                hour=0, minute=0, second=0, microsecond=0,
            )
            retired = self._store.retired_session_ids(
                MAIN_SESSION_KEY, midnight.astimezone(timezone.utc).isoformat(),
            )
        except Exception:
            logger.exception("daily note catch-up lookup failed; continuing with the turn")
            retired = []
        for session_id in retired:
            try:
                daily_note(
                    self._store, session_id, self._workspace,
                    self._state_dir or (self._workspace.parent / "state"),
                    self.resolve_provider, self.config,
                )
            except Exception:
                logger.exception("daily note catch-up failed for session %s", session_id)

        try:
            if daily_note_due(self._store, self._session_id, self.config.daily_note):
                daily_note(
                    self._store, self._session_id, self._workspace,
                    self._state_dir or (self._workspace.parent / "state"),
                    self.resolve_provider, self.config,
                )
        except Exception:
            logger.exception("daily note failed; continuing with the turn")

    def _live_image_cutoff(self) -> int:
        """Index of the last user message: only its images are live.

        An image's durable value is extracted in the turn it arrives (the
        model's own reading of it persists as text). Resending the base64
        afterwards costs its token weight on every turn and forces the
        vision route.
        """
        for i in range(len(self.history) - 1, -1, -1):
            if self.history[i].role == "user":
                return i
        return len(self.history)

    def _build_messages(self, *, correction: str = "") -> list[Message]:
        cutoff = self._live_image_cutoff()
        messages = with_request_images(self.history, cutoff)
        system_prompt = self.system_prompt
        if self._turn_is_group:
            system_prompt = (
                f"{system_prompt}\n\n"
                "This message is from a group chat; everyone in it reads your reply."
            ).strip()
        messages = with_system_prompt(messages, system_prompt)
        if correction:
            messages.append(Message(
                role="user",
                content=(
                    "Correction to how you read the user's latest message. "
                    "Answer as if you had understood it correctly the first time:\n"
                    f"{correction}"
                ),
            ))
        return messages

    def _turn_task(self) -> str:
        """Which routing task this turn needs.

        Only the current turn's images ride the request (see
        _live_image_cutoff), so only they force the vision route.
        """
        cutoff = self._live_image_cutoff()
        if any(m.images for m in self.history[cutoff:]):
            # The route key is always present (DEFAULT_ROUTING carries it);
            # what can be missing is the slot it points at, so check the slot.
            slot = self.config.routing.get("image_understanding")
            if slot is not None and slot in self.config.models:
                return "image_understanding"
            logger.warning(
                "conversation contains images but no usable image_understanding "
                "route (slot %r); falling back to conversation", slot,
            )
        return "conversation"

    def _resolve_turn_model(self, task: str) -> ModelConfig:
        """Resolve a turn's model, honouring a caller-supplied slot.

        A caller that already chose the slot (cron) passes it in. Image turns
        still route through image_understanding, because a slot chosen for
        text cannot necessarily read a picture.
        """
        if self._conversation_slot is not None and task == "conversation":
            return self.config.resolve_model(task, override=self._conversation_slot)
        return self.config.resolve_model(task)

    def _complete_once(
        self, model_config: ModelConfig, messages: list[Message], *, retry_empty: bool = False,
        offer_tools: bool = True,
    ) -> CompletionResponse:
        last_request = None
        if self._store is not None and self._session_id is not None:
            stored = self._store.get_history(self._session_id)
            last_request = PromptUsage(
                session_id=self._session_id,
                prompt_tokens=0,
                message_ids=frozenset(m.id for m in stored if m.id is not None),
                compacted_count=(
                    self._store.message_count(self._session_id, include_compacted=True)
                    - len(stored)
                ),
            )
        messages = list(messages)
        if retry_empty:
            messages.extend([
                Message(role="assistant", content=""),
                Message(role="user", content=EMPTY_RESPONSE_NUDGE),
            ])
        tools = self._tools.schemas() if offer_tools and self._tools is not None else None
        tool_count = len(tools) if tools else 0
        logger.debug(
            f"request: model={model_config.model}"
            f" tools={tool_count > 0} tool_count={tool_count}"
        )

        def complete(model: ModelConfig) -> CompletionResponse:
            provider = self.resolve_provider(model)
            request = CompletionRequest(
                messages=with_style_reminder(messages, self._reminder, model, provider),
                model=model.model,
                tools=tools,
            )
            return provider_complete_with_timeout(provider, request, float(model.timeout))

        def fallback_answered(index: int) -> None:
            self._turn_fallback_model = self.config.fallback_models[index].model
            logger.warning("answered by fallback model %s", self._turn_fallback_model)

        self._turn_fallback_model = None
        response = retry_with_fallback(
            lambda: complete(model_config),
            [
                (lambda model=model: complete(model), model.retries, model.max_retry_wait)
                for model in self.config.fallback_models
            ],
            primary_retries=model_config.retries,
            primary_max_retry_wait=model_config.max_retry_wait,
            on_fallback=fallback_answered,
        )

        usage = response.usage
        self.usage_total = self.usage_total + usage
        self._last_prompt_usage = (
            dataclasses.replace(last_request, prompt_tokens=usage.prompt_tokens)
            if last_request is not None else None
        )

        tc_count = len(response.tool_calls) if response.tool_calls else 0
        logger.debug(
            f"response: text_len={len(response.text)}"
            f" tool_calls={tc_count > 0} tool_calls_count={tc_count}"
        )

        return response

    def _persist_message(self, role: str, content: str | None = None, tool_calls: list[ToolCall] | None = None, tool_call_id: str | None = None, images: list[str] | None = None) -> None:
        if self._store is not None and self._session_id is not None:
            self._store.append_message(
                self._session_id, role, content, tool_calls, tool_call_id,
                images=images,
            )

    def _refresh_history(self) -> None:
        """Sync in-memory history with the store, at a turn boundary only.

        Called before the inbound message is appended, never mid-turn:
        replacing self.history after the user's message has been persisted
        to the old session drops that message.
        """
        if self._store is None:
            return
        session = self._store.get_or_create_main_session(self._active_key)
        if session.id != self._session_id:
            self._last_prompt_usage = None
            self._session_id = session.id
            # /status reports usage per session, including after rotation.
            self.usage_total = TokenUsage()
        self.history = self._store.get_history(session.id)

    def _report_limit(
        self, model_config: ModelConfig, limit: str, fallback: str, *, correction: str = "",
    ) -> str:
        messages = self._build_messages(correction=correction)
        messages.append(Message(
            role="user",
            content=(
                f"[Runtime notice: {limit} reached. No more tools are available this turn. "
                "Report which files you changed this turn, what else you did this turn, "
                "and what is unfinished. Answer in text without calling tools. Do not answer NO_REPLY.]"
            ),
        ))
        try:
            response = self._complete_once(model_config, messages, offer_tools=False)
        except Exception:
            logger.exception("limit report failed")
            return fallback
        if not response.text.strip():
            return fallback

        history_text, scan_hit = flag_response(response.text, "<provider>", "provider response")
        with self._session_lock or nullcontext():
            self.history.append(Message(role="assistant", content=history_text))
            self._persist_message("assistant", history_text)
        if scan_hit is not None:
            return f"[WARNING: provider response flagged: {scan_hit}]\n{response.text}"
        return response.text

    def _complete(self, model_config: ModelConfig, *, correction: str = "") -> str:
        self._turn_start = time.monotonic()
        self._last_activity = self._turn_start
        self._abandoned_threads = 0
        tool_call_count = 0
        llm_call_count = 0
        empty_response_retries = 0
        silent_response_retried = False
        retry_silent = False
        latest_tool_text: str | None = None
        compacted_this_turn = False

        while True:
            if self._check_turn_duration():
                return "Turn ended: time limit reached."
            llm_call_count += 1
            if llm_call_count > MAX_LLM_CALLS_PER_TURN:
                # history[-1] is usually a tool result at this point, and
                # handing raw tool output back as if the model had said it
                # is worse than saying nothing.
                last = self.history[-1] if self.history else None
                prefix = last.content if last is not None and last.role == "assistant" else ""
                return self._report_limit(
                    model_config, "Model-call limit (25 per turn)",
                    (prefix or "") + "\n[Turn ended: too many LLM round-trips]",
                    correction=correction,
                )

            try:
                messages = self._build_messages(correction=correction)
                response = self._complete_once(
                    model_config, messages,
                    retry_empty=empty_response_retries > 0 or retry_silent,
                )
                self._mark_activity()
            except ContextLengthError:
                if compacted_this_turn:
                    raise
                if not (self._store and self._session_id):
                    raise
                logger.warning("context length exceeded, triggering emergency compaction")
                stats = self._do_compact()
                if stats.get("aborted"):
                    raise
                compacted_this_turn = True
                continue

            retry_silent = False
            tool_calls = response.tool_calls or []

            if not tool_calls and not response.text.strip():
                if empty_response_retries < EMPTY_RESPONSE_RETRIES:
                    empty_response_retries += 1
                    logger.warning(
                        "empty response, retry %d/%d",
                        empty_response_retries, EMPTY_RESPONSE_RETRIES,
                    )
                    continue

                self.last_response_empty = True
                error_text = (
                    "The model returned an empty response."
                    " Try again or check your provider."
                )
                _lock = self._session_lock or nullcontext()
                with _lock:
                    self.history.append(
                        Message(role="assistant", content=error_text),
                    )
                    self._persist_message("assistant", error_text)
                return error_text

            empty_response_retries = 0
            if (
                self._store is not None
                and (not tool_calls or self._tools is None)
                and _is_silent_reply(response.text)
            ):
                if latest_tool_text is not None:
                    return latest_tool_text
                if not silent_response_retried:
                    silent_response_retried = True
                    retry_silent = True
                    continue

            loaded_skills: set[str] = set()
            skill_calls: dict[str, str] = {}
            for message in messages:
                if message.role == "assistant":
                    skill_calls = {
                        call.id: call.arguments["name"]
                        for call in message.tool_calls or []
                        if call.name == "skill_invoke" and isinstance(call.arguments, dict)
                        and isinstance(call.arguments.get("name"), str)
                    }
                elif message.role == "tool":
                    name = skill_calls.get(message.tool_call_id)
                    if name and (message.content or "").startswith(f"[SKILL.md for {name}]\n\n"):
                        loaded_skills.add(name)
            response_text = response.text
            history_text, scan_hit = flag_response(response_text, "<provider>", "provider response")
            if scan_hit is not None:
                response_text = f"[WARNING: provider response flagged: {scan_hit}]\n{response_text}"

            _lock = self._session_lock or nullcontext()

            if not tool_calls or self._tools is None:
                with _lock:
                    self.history.append(Message(role="assistant", content=history_text))
                    self._persist_message("assistant", history_text)
                return response_text

            with _lock:
                self.history.append(Message(
                    role="assistant",
                    content=history_text,
                    tool_calls=response.tool_calls,
                ))
                self._persist_message(
                    "assistant", history_text or None, tool_calls=response.tool_calls,
                )

            if response.text.strip():
                latest_tool_text = response_text

            for idx, tc in enumerate(tool_calls):
                tool_call_count += 1
                if tool_call_count > MAX_TOOL_CALLS_PER_TURN:
                    with _lock:
                        err = "tool call limit exceeded (50 per turn)"
                        self.history.append(Message(role="tool", content=err, tool_call_id=tc.id))
                        self._persist_message("tool", err, tool_call_id=tc.id)
                    continue

                if self._check_turn_duration():
                    # Every remaining call in the batch needs a result too:
                    # an assistant message whose tool_calls have no answers
                    # is rejected by strict providers on every later turn.
                    with _lock:
                        # Slice by position, not index(tc): index matches by
                        # value, and two identical tool calls in one batch
                        # would both resolve to the first.
                        for remaining in tool_calls[idx:]:
                            err = "turn stopped: time limit reached"
                            self.history.append(Message(role="tool", content=err, tool_call_id=remaining.id))
                            self._persist_message("tool", err, tool_call_id=remaining.id)
                    return "Turn ended: time limit reached."

                tc_hit = scan_patterns(tc.name, path="<provider:tool_call>")
                if tc_hit is None:
                    tc_hit = scan_patterns(
                        json.dumps(tc.arguments), path="<provider:tool_call>",
                    )
                if tc_hit is not None:
                    logger.warning(
                        "tool call blocked: %s (reason: %s)", tc.name, tc_hit,
                    )
                    with _lock:
                        err = f"tool call blocked: {tc_hit}"
                        self.history.append(Message(role="tool", content=err, tool_call_id=tc.id))
                        self._persist_message("tool", err, tool_call_id=tc.id)
                    continue

                try:
                    try:
                        dispatch_ceiling = self._tools.dispatch_timeout(tc)
                    except Exception:
                        dispatch_ceiling = 120.0
                    result = self._dispatch_with_timeout(
                        tc, dispatch_ceiling,
                        skill_instructions_loaded=(
                            tc.name != "skill_invoke"
                            or not isinstance(tc.arguments, dict)
                            or not isinstance(tc.arguments.get("name"), str)
                            or tc.arguments.get("name") in loaded_skills
                        ),
                    )
                    if self._abandoned_threads >= self._MAX_ABANDONED_THREADS:
                        with _lock:
                            for remaining in tool_calls[idx:]:
                                err = "turn stopped: too many hung tools"
                                self.history.append(Message(role="tool", content=err, tool_call_id=remaining.id))
                                self._persist_message("tool", err, tool_call_id=remaining.id)
                        return "Turn ended: too many hung tools."
                    self._mark_activity()
                    self._turn_attachments.extend(result.attachments)
                    redacted_content = redact(result.content)
                except ApprovalRequired as request:
                    if self._store is None or self._session_id is None:
                        redacted_content = "approval requests require a persisted conversation; this call was not run."
                    elif not self._store.request_approval(self._session_id, tc, request.file_hashes):
                        redacted_content = "another approval request is waiting; this call was not run."
                    else:
                        with _lock:
                            content = "Approval requested. The result arrives in a later message. Do not retry this call or ask again."
                            self.history.append(Message(role="tool", content=content, tool_call_id=tc.id))
                            self._persist_message("tool", content, tool_call_id=tc.id)
                            for remaining in tool_calls[idx + 1:]:
                                content = "not run: waiting for approval of an earlier call"
                                self.history.append(Message(role="tool", content=content, tool_call_id=remaining.id))
                                self._persist_message("tool", content, tool_call_id=remaining.id)
                            reply = redact(f"Approval needed: {_approval_call(tc)}. Reply /approve or /decline.")
                        return reply
                except Exception as e:
                    # Every tool_call in the persisted assistant message must
                    # get a result; an orphaned tool_call is rejected by
                    # strict providers on every later turn.
                    logger.exception("tool %s raised", tc.name)
                    redacted_content = f"tool error: {redact(str(e))}"

                with _lock:
                    self.history.append(Message(role="tool", content=redacted_content, tool_call_id=tc.id))
                    self._persist_message("tool", redacted_content, tool_call_id=tc.id)

            if tool_call_count > MAX_TOOL_CALLS_PER_TURN:
                return self._report_limit(
                    model_config, "Tool-call limit (50 per turn)",
                    response_text or "Tool call limit exceeded.",
                    correction=correction,
                )

    def _do_daily_note(self) -> bool:
        if not (self._store and self._session_id and self._workspace):
            return False
        from faffmonkey.runtime.compaction import daily_note

        return daily_note(
            self._store, self._session_id, self._workspace,
            self._state_dir or (self._workspace.parent / "state"),
            self.resolve_provider, self.config,
        )

    def _refresh_system_prompt(self) -> None:
        """Rebuild the prompt so the agent's clock and memory keep moving.

        The current time, daily logs and MEMORY.md are baked into the prompt.
        Main prompts need today's log only when another main conversation
        holds messages from today in the configured timezone. A prompt built
        once at start-up would stay frozen for the life of the container.

        Rebuilt once per turn, not per LLM call, so a turn making twenty
        tool calls still reads the workspace files once.
        """
        if self._system_prompt_fn is None:
            return
        try:
            bootstrap = self._system_prompt_fn()
            self.system_prompt = bootstrap.text
            self._reminder = bootstrap.reminder
            self._bootstrap_file_tokens = dict(bootstrap.file_tokens)
        except Exception:
            # A broken workspace file must not take the turn down; the
            # previous prompt is stale but usable.
            logger.exception("could not rebuild system prompt, keeping previous")

    def _prepare_retry(self) -> str | None:
        if (self._store is not None and self._session_id is not None
                and self._store.get_approval(self._session_id) is not None):
            return "Answer the approval request first: /approve or /decline."
        history = self.history
        if self._store is not None and self._session_id is not None:
            history = self._store.get_history(self._session_id, include_compacted=True)
        user_index = next(
            (i for i in range(len(history) - 1, -1, -1) if history[i].role == "user"),
            None,
        )
        if user_index is None:
            return "Cannot retry: this conversation has no user message."

        pending: set[str] = set()
        final_reply: Message | None = None
        for i in range(user_index + 1, len(history)):
            message = history[i]
            if message.role == "system":
                continue
            if message.role == "assistant" and message.tool_calls:
                pending.update(call.id for call in message.tool_calls)
            elif (message.role == "tool" and message.tool_call_id is not None
                    and message.tool_call_id in pending):
                pending.remove(message.tool_call_id)
            elif (
                message.role == "assistant" and i == len(history) - 1
                and not message.content.startswith(CRON_DELIVERY_PREFIX)
            ):
                final_reply = message
            else:
                return "Cannot retry: the latest user turn contains other messages."

        if (
            final_reply is not None and final_reply.id is not None
            and self._store is not None and self._session_id is not None
        ):
            self._store.delete_messages(self._session_id, [final_reply.id])
        # A long tool turn can have its user message compacted out of the
        # active history. Restore that turn while keeping earlier history compacted.
        active_ids = {message.id for message in self.history}
        turn = history[user_index:-1] if final_reply is not None else history[user_index:]
        self.history = [message for message in history[:user_index] if message.id in active_ids]
        self.history.extend(turn)
        return None

    def _answer_approval(self, approve: bool) -> str | None:
        if self._store is None or self._session_id is None:
            return "No approval request is waiting."
        request = self._store.take_approval(self._session_id)
        if request is None:
            return "No approval request is waiting."
        call = request.call
        text = redact(f"{'Approved' if approve else 'Declined'}: {_approval_call(call)}")
        self.history.append(Message(role="user", content=text))
        self._persist_message("user", text)
        if not approve:
            return "Declined."

        self.history.append(Message(role="assistant", tool_calls=[call]))
        self._persist_message("assistant", tool_calls=[call])
        try:
            if self._tools is None:
                content = f"tool {call.name!r} is disabled"
            else:
                result = self._dispatch_with_timeout(
                    call, self._tools.dispatch_timeout(call),
                    approved_file_hashes=request.file_hashes,
                )
                self._turn_attachments.extend(result.attachments)
                content = result.content
        except Exception as e:
            logger.exception("approved tool %s raised", call.name)
            content = f"tool error: {e}"
        content = redact(content)
        self.history.append(Message(role="tool", content=content, tool_call_id=call.id))
        self._persist_message("tool", content, tool_call_id=call.id)
        return None

    def handle_message(self, text: str, images: list[str] | None = None) -> str:
        self._after_reply_due = False
        self.last_response_empty = False
        self._ensure_db()
        self._refresh_system_prompt()
        self._refresh_history()
        parts = text.strip().split(None, 1)
        correction = ""
        if parts and parts[0].lower() in ("/approve", "/decline"):
            answer = self._answer_approval(parts[0].lower() == "/approve")
            if answer is not None:
                return answer
        elif parts and parts[0].lower() == "/retry":
            refusal = self._prepare_retry()
            if refusal is not None:
                return refusal
            if len(parts) > 1:
                correction = parts[1]
        else:
            compact_fn = (
                self._do_compact
                if (self._store and self._session_id)
                else None
            )
            capture_fn = (
                self._do_daily_note
                if (self._active_key == MAIN_SESSION_KEY
                    and self._store and self._session_id and self._workspace)
                else None
            )
            slash_result = handle_slash_command(
                text, self.config, self.clear_history, self._new_session,
                workspace=self._workspace,
                compact_fn=compact_fn,
                capture_fn=capture_fn,
                status_fn=self._do_status,
                state_dir=None if self._config_readonly else self._state_dir,
                delete_fn=self._delete_conversation,
            )
            if isinstance(slash_result, OutboundMessage):
                self._turn_attachments.extend(slash_result.attachments)
                return slash_result.text
            if slash_result is not None:
                return slash_result

            self.history.append(Message(role="user", content=text, images=images or []))
            self._persist_message("user", text, images=images or None)

        try:
            model_config = self._resolve_turn_model(self._turn_task())
        except ConfigError as e:
            return f"Config error: {e}"

        result = self._complete(model_config, correction=correction)
        self._after_reply_due = True
        return result

    def _resolve_inbound_text(self, msg: InboundMessage) -> tuple[str | None, bool]:
        """Inbound text, or None when a voice message could not be read.

        None is not a transcript: a placeholder would be persisted as the
        user's own words and answered by the model.
        """
        if msg.audio is None:
            return msg.text, False
        try:
            transcript = self._transcriber.transcribe(msg.audio, msg.audio_mime or "")
        except Exception as e:
            logger.warning("transcription failed: %s", e)
            return None, True
        if not transcript or not transcript.strip():
            return None, True
        cleaned = strip_invisible(transcript.strip())
        hit = scan_patterns(cleaned, path="<transcription>")
        if hit is not None:
            logger.warning("transcription blocked: %s", hit)
            return None, True
        return cleaned, True

    def _make_outbound(
        self, response_text: str, was_voice: bool, group_id: str | None = None,
    ) -> OutboundMessage:
        out = OutboundMessage(
            text=redact(response_text),
            attachments=list(self._turn_attachments),
            group_id=group_id,
        )
        if was_voice:
            try:
                result = self._synthesiser.synthesise(out.text)
            except Exception as e:
                logger.warning("speech synthesis failed: %s", e)
                result = None
            if result is not None:
                out.audio, out.audio_mime = result
        return out

    def _turn(self, msg: InboundMessage) -> None:
        """One inbound message, through delivery and after-reply work.

        Errors are contained here, not allowed out: an exception escaping
        run() kills this channel's thread for the lifetime of the process
        while the others carry on, so Docker's restart policy never fires.
        """
        self._turn_attachments = []
        self._turn_fallback_model = None
        text, was_voice = self._resolve_inbound_text(msg)
        if text is not None and was_voice:
            # Mark the transcript, or it reads as typed text and the agent
            # knows neither that it was spoken nor that the reply will be
            # synthesised.
            text = f"{text}\n[voice note, transcribed]"
        images = [str(p) for p in msg.images]
        if text is not None and msg.attachments:
            # Name the saved path: an attachment is not an image part, and
            # the path is what makes file_read usable on it.
            refs = ", ".join(str(p) for p in msg.attachments)
            text = f"{text}\n[file saved to: {refs}]"
        if text is None:
            try:
                self.channel.send(OutboundMessage(
                    text="I could not transcribe that voice message. Send it as text?",
                    group_id=msg.group_id,
                ))
            except Exception:
                logger.exception("failed to send transcription notice")
            return
        key = (
            f"{self._channel_id}:{msg.group_id}" if msg.group_id
            else self._session_key
        )
        # One model turn at a time across loops on the shared session: two
        # channels answering at once would interleave two tool-call
        # sequences in one history. Delivery releases the lock; after-reply
        # work takes it again. RLock, because persist calls take it too.
        _lock = self._session_lock or nullcontext()
        after_reply_due = False
        session_id: str | None = None
        try:
            with _lock:
                self._switch_session(key)
                if self._on_activity is not None and not msg.group_id:
                    self._on_activity(self._channel_id)
                self._turn_is_group = bool(msg.group_id)
                try:
                    response_text = self.handle_message(text, images=images)
                    after_reply_due = self._after_reply_due
                    session_id = self._session_id
                finally:
                    self._turn_is_group = False
        except Exception as e:
            logger.exception("turn failed on channel %s", self._channel_id)
            response_text = f"Sorry, that turn failed: {e}"
        outbound: OutboundMessage | None = None
        try:
            outbound = self._make_outbound(response_text, was_voice, msg.group_id)
            self.channel.send(outbound)
        except Exception:
            logger.exception("failed to send reply on channel %s", self._channel_id)
            if outbound is not None and outbound.attachments:
                names = ", ".join(path.name for path in outbound.attachments)
                try:
                    self.channel.send(OutboundMessage(
                        text=redact(f"Couldn't send: {names}"), group_id=msg.group_id,
                    ))
                except Exception:
                    logger.exception("failed to send attachment notice on channel %s", self._channel_id)
        else:
            if self._turn_fallback_model is not None:
                try:
                    self.channel.send(OutboundMessage(
                        text=redact(f"(answered by fallback model {self._turn_fallback_model})"),
                        group_id=msg.group_id,
                    ))
                except Exception:
                    logger.exception("failed to send fallback notice on channel %s", self._channel_id)

        if after_reply_due:
            try:
                with _lock:
                    if self._store is not None and (
                        session_id is None or not self._store.is_session_active(session_id)
                    ):
                        return
                    self._maybe_compact()
                    self._maybe_daily_note()
            except Exception:
                logger.exception("after-reply work failed on channel %s", self._channel_id)

    def run(self) -> None:
        try:
            self._ensure_db()
            self.channel.start()
            while True:
                msg = self.channel.receive()
                if msg is None:
                    # None means "nothing yet"; only is_closed() ends the
                    # loop. Queue-backed channels return None on every idle
                    # poll.
                    if self.channel.is_closed():
                        break
                    continue
                if not self.channel.is_allowed(msg.sender_id):
                    logger.debug("denied message from %s", msg.sender_id)
                    continue
                self._turn(msg)
        finally:
            self.channel.stop()
            if self._store is not None:
                self._store.close()
