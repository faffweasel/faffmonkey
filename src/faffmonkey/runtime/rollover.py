import json
import logging
import re
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from threading import Event
from zoneinfo import ZoneInfo

from faffmonkey.config import Config, ModelConfig
from faffmonkey.runtime.bootstrap import strip_html_comments
from faffmonkey.runtime.compaction import load_rules
from faffmonkey.runtime.ingest import flag_response, ingest
from faffmonkey.runtime.redaction import redact
from faffmonkey.runtime.retry import provider_complete_with_timeout, retry_with_fallback
from faffmonkey.runtime.scheduler import MEMORY_BACKUP_PATTERN, _retire_main_session, main_session_lock, write_trigger
from faffmonkey.runtime.session import MAIN_SESSION_KEY, SessionStore
from faffmonkey.runtime.tokens import count_tokens, cut_to_budget
from faffmonkey.runtime.tools import ToolRegistry, _safe_write_bytes, validate_workspace_path
from faffmonkey.seams.provider import Provider
from faffmonkey.types import CompletionRequest, CompletionResponse, Message, ToolCall, ToolResult

logger = logging.getLogger(__name__)

MAX_ROLLOVER_ROUNDS = 25
MIN_LOG_BODY_RATIO = 0.4
_ISSUES_PATH = "memory/issues.md"
_ISSUE_LINE = re.compile(
    r"- ([a-z0-9]+(?:-[a-z0-9]+)*) \| (?:failure|mistake|missing) \| "
    r"(open|fixed|accepted|rule)(?: (\d{4}-\d{2}-\d{2}))? \| [1-9][0-9]* \| "
    r"(\d{4}-\d{2}-\d{2}) \| (\d{4}-\d{2}-\d{2}) \| [^|\r\n]{0,100}"
)
_MEMORY_PATH = re.compile(
    r"(?<![\w./])memory/(?:people|projects)/[^\s/<>\[\]()'\"`]+\.md(?![\w./])"
)
_CORRECTION = (
    "You answered without finishing. Use read_file, edit_file and write_log as needed, "
    "then reply with exactly ROLLOVER_DONE."
)


@dataclass
class Chunk:
    date: str
    text: str
    through: str


@dataclass
class _CheckFailure:
    check: str
    path: str
    reason: str


@dataclass
class _Issue:
    slug: str
    status: str
    closed: date | None


def build_chunks(
    messages: list[Message], timezone: ZoneInfo, max_tokens: int,
) -> list[Chunk]:
    """Chunk timestamp-ordered conversation text by local date and token budget."""
    chunks: list[Chunk] = []
    current: Chunk | None = None
    for message in messages:
        if (message.role not in ("user", "assistant")
                or not message.content or message.timestamp is None):
            continue
        local = datetime.fromisoformat(message.timestamp).astimezone(timezone)
        date = local.date().isoformat()
        prefix = f"[{local:%Y-%m-%d %H:%M}] {message.role}: "
        text = prefix + message.content
        if count_tokens(text) > max_tokens:
            content_budget = max_tokens - count_tokens(prefix)
            text = prefix + cut_to_budget(message.content, content_budget)
        if current is not None:
            combined = f"{current.text}\n{text}"
            if current.date == date and count_tokens(combined) <= max_tokens:
                current.text = combined
                current.through = message.timestamp
                continue
            chunks.append(current)
        current = Chunk(date=date, text=text, through=message.timestamp)
    if current is not None:
        chunks.append(current)
    return chunks


def main_session_chunks(
    store: SessionStore, since: str, timezone: ZoneInfo, max_tokens: int,
) -> list[Chunk]:
    """Build unsettled chunks across the live and retired main sessions."""
    return build_chunks(
        store.get_messages_since(MAIN_SESSION_KEY, since), timezone, max_tokens,
    )


def run_rollover(
    config: Config, resolve_provider: Callable[[ModelConfig], Provider],
    workspace: Path, state_dir: Path, settled_through: str,
    save_progress: Callable[[str], None], stop_event: Event, backup_dir: Path,
    warned_on: dict[str, date],
) -> None:
    """Settle pending conversation in order and retire main only after completion."""
    lock = main_session_lock(state_dir)
    if not lock.acquire(blocking=False):
        raise RuntimeError("main session in active use; rollover deferred")
    try:
        _recover_chunk(workspace, state_dir)
        store = SessionStore(state_dir / "sessions.db")
        try:
            live = store.get_or_create_main_session(MAIN_SESSION_KEY)
            budget = int(config.resolve_model("memory").context_window * 0.4)
            chunks = main_session_chunks(store, settled_through, config.timezone, budget)
            for chunk in chunks:
                if stop_event.is_set():
                    raise RuntimeError("shutdown requested; rollover deferred")
                if settle_chunk(chunk, workspace, resolve_provider, config, backup_dir, state_dir) is None:
                    raise RuntimeError(f"rollover chunk through {chunk.through} did not settle")
                save_progress(chunk.through)
                store.advance_daily_note_at(
                    MAIN_SESSION_KEY, settled_through, chunk.through,
                )
                settled_through = chunk.through
            if stop_event.is_set():
                raise RuntimeError("shutdown requested; rollover deferred")
            _maintain_memory_lists(
                workspace, backup_dir, config.memory.list_cleanup_days,
            )
            today = datetime.now(config.timezone).date()
            for filename, limit in config.memory.limits.items():
                path = workspace / filename
                if not path.exists():
                    warned_on.pop(filename, None)
                    continue
                lines = [
                    line for line in strip_html_comments(path.read_text(encoding="utf-8")).splitlines()
                    if line.strip()
                ]
                long_lines = sum(len(line) > limit.max_line_chars for line in lines)
                excess = []
                if len(lines) > limit.max_lines:
                    excess.append(f"{len(lines)} lines, limit {limit.max_lines}")
                if long_lines:
                    excess.append(f"lines over {limit.max_line_chars} characters: {long_lines}")
                if not excess:
                    warned_on.pop(filename, None)
                    continue
                last_warning = warned_on.get(filename)
                if config.memory.warn_every_days and (
                    last_warning is None
                    or (today - last_warning).days >= config.memory.warn_every_days
                ):
                    _flag_memory_failure(workspace, _CheckFailure(
                        "budget", filename, "; ".join(excess),
                    ), "left as it is")
                    warned_on[filename] = today
            _maintain_issues(workspace, backup_dir, config.timezone, config.memory.closed_issue_days)
            if store.message_count(live.id, include_compacted=True):
                _retire_main_session(store, MAIN_SESSION_KEY, live.id)
            if config.memory.retain_days:
                cutoff = (datetime.now(timezone.utc) - timedelta(days=config.memory.retain_days)).isoformat()
                sessions, messages = store.delete_expired(cutoff)
                logger.info("rollover retention deleted %d sessions and %d messages", sessions, messages)
                backups = state_dir / "backups"
                if backups.exists():
                    for directory in backups.iterdir():
                        if (not MEMORY_BACKUP_PATTERN.fullmatch(directory.name)
                                or not directory.is_dir() or directory.resolve() == backup_dir.resolve()):
                            continue
                        timestamp = datetime.strptime(directory.name, "memory-%Y%m%dT%H%M%SZ")
                        if timestamp.replace(tzinfo=timezone.utc).isoformat() < cutoff:
                            shutil.rmtree(directory)
        finally:
            store.close()
    finally:
        lock.release()


def _system_prompt(date: str, daily_log_kb: int) -> str:
    return (
        f"Below are USER.md, messages between the user and the agent from {date}, "
        f"the current content of memory/daily/{date}.md, and the "
        "names of the person and project files. Rewrite the log as the "
        f"record of {date}, following the memory rules below: "
        "merge, dedupe and fix the notes already there and add what the messages show, "
        f"staying under {daily_log_kb} KB. Then update each person and project file the "
        "messages touch, following the same rules. "
        "Person files are for other people. Never create or edit one for the user; "
        "the user is in USER.md, which you do not edit. "
        "Read it first. A person or project file without `## Current` before `## History` heading lines "
        "must be converted with convert_file before editing: give only what "
        "is true now; the runtime keeps the old text under `## History`. "
        "Keep `## Current` to what is true now. When a change is worth "
        f"keeping, add `- {date}: what changed and why` under `## History`. "
        "Never remove a History line. "
        "When you change a person or project file that MEMORY.md does not "
        "list under `## Active projects` or `## Key people`, add one line for "
        "it there with its path. "
        "Also maintain memory/issues.md for issues defined by the memory rules. "
        "Read it first. To add an issue, use edit_file with one edit whose old_text is empty "
        "and the new line as new_text; this also creates the file. "
        "One line per issue, in exactly this format: "
        "- <slug> | <kind> | <status> | <count> | <first seen> | <last seen> | <summary>. "
        "Use a stable lowercase hyphen-separated slug; kind is failure, mistake or missing. "
        "Dates are YYYY-MM-DD and summary is at most 100 characters, with no pipe characters. "
        f"A new issue has count 1, status open, and both dates {date}. "
        "Match repeats by the underlying issue however worded, not by symptom: reuse its line, "
        f"increase count by one and set last seen to {date}, preserving first seen. "
        "A repeat of fixed or rule reopens it; a repeat of accepted keeps its status and closure date. "
        "When the user says an issue is fixed, to leave it, or to make it a rule, set status "
        f"to fixed {date}, accepted {date}, or rule {date}, respectively. "
        "Otherwise preserve its status. Leave lines that do not match the format unchanged. "
        "When finished, reply with exactly ROLLOVER_DONE."
    )


def _allowed_path(path: object, edit: bool) -> bool:
    if not isinstance(path, str) or not path:
        return False
    parts = Path(path).parts
    if Path(path).is_absolute() or ".." in parts:
        return False
    if path in ("MEMORY.md", _ISSUES_PATH):
        return True
    if not edit:
        return len(parts) > 1 and parts[0] == "memory"
    return (
        len(parts) == 3 and parts[0] == "memory"
        and parts[1] in ("people", "projects") and Path(path).suffix == ".md"
    )


def backup_memory_file(
    backup_dir: Path, workspace: Path, relative_path: str, *, atomic: bool = False,
) -> None:
    """Preserve a validated workspace path once in this directory before a write."""
    destination = backup_dir / relative_path
    created = backup_dir / "created.txt"
    if destination.exists():
        return
    if created.exists() and relative_path in created.read_text().splitlines():
        return
    source = workspace / relative_path
    if source.exists():
        destination.parent.mkdir(parents=True, exist_ok=True)
        if atomic:
            pending = destination.with_suffix(".copy")
            shutil.copy2(source, pending)
            pending.replace(destination)
        else:
            shutil.copy2(source, destination)
    else:
        backup_dir.mkdir(parents=True, exist_ok=True)
        with created.open("a") as manifest:
            manifest.write(f"{relative_path}\n")


def _restore_chunk_files(workspace: Path, working_dir: Path) -> None:
    created = working_dir / "created.txt"
    new_files = set(created.read_text(encoding="utf-8").splitlines()) if created.exists() else set()
    paths = {
        path.relative_to(working_dir).as_posix() for path in working_dir.rglob("*.md")
        if path.is_file()
    } | new_files
    for path in sorted(paths):
        target = validate_workspace_path(workspace, path)
        if target is None:
            raise ValueError(f"rollover restore path rejected: {path}")
        working_copy = working_dir / path
        if working_copy.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(working_copy, target)
        elif path in new_files:
            target.unlink(missing_ok=True)


def _recover_chunk(workspace: Path, state_dir: Path) -> None:
    directory = state_dir / "rollover"
    _restore_chunk_files(workspace, directory / "working")
    if directory.exists():
        shutil.rmtree(directory)


def _is_converted(lines: list[str]) -> bool:
    return (
        "## Current" in lines and "## History" in lines
        and lines.index("## Current") < lines.index("## History")
    )


def _history_lines(lines: list[str]) -> list[str]:
    if "## History" not in lines:
        return []
    history: list[str] = []
    for line in lines[lines.index("## History") + 1:]:
        if line.startswith("## "):
            break
        if line.strip():
            history.append(line)
    return history


def _conversion_history(text: str) -> str:
    lines = text.splitlines(keepends=True)
    if lines and lines[0].startswith("# "):
        lines = lines[1:]
    while lines and not lines[0].strip():
        lines = lines[1:]
    return "".join("##" + line if line.startswith("#") else line for line in lines)


def _log_body_size(text: str) -> int:
    first, _, rest = text.partition("\n")
    return len((rest if first.startswith("# ") else text).strip().encode("utf-8"))


def _check_memory_files(
    workspace: Path, working_dir: Path, changed: set[str], log_path: str,
) -> list[_CheckFailure]:
    failures: list[_CheckFailure] = []
    for path in sorted(changed):
        if not path.startswith(("memory/people/", "memory/projects/")):
            continue
        backup = working_dir / path
        original = backup.read_bytes().decode("utf-8") if backup.is_file() else ""
        before = [line.rstrip() for line in original.splitlines()]
        if not _is_converted(before):
            required_history = [
                line.rstrip() for line in _conversion_history(original).splitlines() if line.strip()
            ]
        else:
            required_history = _history_lines(before)
        target = workspace / path
        current = (
            [line.rstrip() for line in target.read_text(encoding="utf-8").splitlines()]
            if target.exists() else []
        )
        if not _is_converted(current):
            failures.append(_CheckFailure(
                "layout", path, "must have ## Current before ## History heading lines",
            ))
        history = _history_lines(current)
        missing = [line for line in required_history if line not in history]
        if missing:
            failures.append(_CheckFailure(
                "history", path, "missing lines under ## History: " + "; ".join(missing),
            ))
    log = workspace / log_path
    if not log.exists():
        failures.append(_CheckFailure("log", log_path, "log does not exist"))
        return failures
    size = _log_body_size(log.read_text(encoding="utf-8"))
    backup = working_dir / log_path
    created = working_dir / "created.txt"
    if backup.is_file():
        before_size = _log_body_size(backup.read_text(encoding="utf-8"))
    elif created.exists() and log_path in created.read_text(encoding="utf-8").splitlines():
        before_size = 0
    else:
        before_size = size
    if size == 0:
        failures.append(_CheckFailure("log", log_path, "log body is empty"))
    elif before_size > 0 and size < before_size * MIN_LOG_BODY_RATIO:
        failures.append(_CheckFailure(
            "log", log_path,
            f"log body is {size} UTF-8 bytes, below {MIN_LOG_BODY_RATIO:.0%} "
            f"of {before_size} bytes before the chunk",
        ))
    return failures


def _flag_memory_failure(workspace: Path, failure: _CheckFailure, action: str) -> None:
    path = workspace / "triggers" / f"memory-{failure.check}.json"
    text = f"{failure.path}: {failure.reason}; {action}"
    try:
        existing = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        existing = None
    if isinstance(existing, dict) and isinstance(existing.get("text"), str):
        text = f"{existing['text']}; {text}"
    write_trigger(workspace, f"memory-{failure.check}", "memory", text)


def _parse_issue(line: str) -> _Issue | None:
    match = _ISSUE_LINE.fullmatch(line.rstrip("\r\n"))
    if match is None:
        return None
    slug, status, closed, first_seen, last_seen = match.groups()
    if (status == "open") != (closed is None):
        return None
    try:
        date.fromisoformat(first_seen)
        date.fromisoformat(last_seen)
        closed_date = date.fromisoformat(closed) if closed else None
        return _Issue(slug, status, closed_date)
    except ValueError:
        return None


def _maintain_issues(workspace: Path, backup_dir: Path, tz: ZoneInfo, closed_issue_days: int) -> None:
    path = validate_workspace_path(workspace, _ISSUES_PATH)
    if (path is None or path.relative_to(workspace.resolve()).as_posix() != _ISSUES_PATH
            or not path.is_file()):
        return
    try:
        original = path.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        return
    cutoff = datetime.now(tz).date() - timedelta(days=closed_issue_days)
    kept: list[str] = []
    for line in original.splitlines(keepends=True):
        issue = _parse_issue(line)
        if not closed_issue_days or issue is None or issue.closed is None or issue.closed >= cutoff:
            kept.append(line)
    content = "".join(kept)
    if content != original:
        backup_memory_file(backup_dir, workspace, _ISSUES_PATH)
        _safe_write_bytes(path, content.encode("utf-8"))


def _maintain_memory_lists(workspace: Path, backup_dir: Path, list_cleanup_days: int) -> None:
    if not list_cleanup_days:
        return
    path = workspace / "MEMORY.md"
    try:
        original = path.read_bytes().decode("utf-8")
    except FileNotFoundError:
        return
    cutoff = datetime.now(timezone.utc).timestamp() - list_cleanup_days * 86400
    kept: list[str] = []
    in_list = False
    for line in original.splitlines(keepends=True):
        if line.startswith("## "):
            in_list = line.rstrip() in ("## Active projects", "## Key people")
        paths = [p for p in _MEMORY_PATH.findall(line) if ".." not in p] if in_list else []
        stale = bool(paths)
        for relative in paths:
            try:
                if (workspace / relative).stat().st_mtime >= cutoff:
                    stale = False
                    break
            except FileNotFoundError:
                continue
        if not stale:
            kept.append(line)
    content = "".join(kept)
    if content != original:
        backup_memory_file(backup_dir, workspace, "MEMORY.md")
        _safe_write_bytes(path, content.encode("utf-8"))


def _run_tool(
    call: ToolCall, registry: ToolRegistry, workspace: Path, log_path: str, backup_dir: Path,
    working_dir: Path,
) -> tuple[ToolResult, str | None]:
    if not isinstance(call.arguments, dict):
        return ToolResult(call.id, "arguments must be a JSON object", is_error=True), None
    if call.name == "write_log":
        tool = "file_write"
        args = {"path": log_path, "content": call.arguments.get("content"), "mode": "overwrite"}
    elif call.name == "convert_file":
        tool = "file_write"
        args = {"path": call.arguments.get("path"), "mode": "overwrite"}
    elif call.name in ("read_file", "edit_file"):
        tool = "file_read" if call.name == "read_file" else "file_edit"
        args = call.arguments
    else:
        return ToolResult(call.id, "unknown rollover tool", is_error=True), None
    path = args.get("path")
    edit_scope = call.name in ("edit_file", "convert_file")
    if (not _allowed_path(path, edit=edit_scope)
            or (call.name == "convert_file" and path in ("MEMORY.md", _ISSUES_PATH))):
        return ToolResult(call.id, "path is outside this rollover tool's scope", is_error=True), None
    resolved = validate_workspace_path(workspace, path)
    if resolved is None:
        return ToolResult(call.id, "path rejected", is_error=True), None
    relative = resolved.relative_to(workspace.resolve()).as_posix()
    if (not _allowed_path(relative, edit=edit_scope)
            or (call.name == "write_log" and relative != log_path)
            or (call.name == "convert_file" and relative in ("MEMORY.md", _ISSUES_PATH))):
        return ToolResult(call.id, "resolved path is outside this rollover tool's scope", is_error=True), None
    try:
        before = resolved.read_bytes() if tool != "file_read" and resolved.is_file() else None
        if call.name == "edit_file" and relative == _ISSUES_PATH:
            try:
                original = (before or b"").decode("utf-8")
            except UnicodeDecodeError:
                return ToolResult(
                    call.id, "memory/issues.md is not valid UTF-8, so it cannot be edited; carry on without it",
                    is_error=True,
                ), None
        if call.name == "convert_file" and before is None:
            return ToolResult(call.id, "convert_file requires an existing file", is_error=True), None
        if (call.name == "edit_file" and relative != "MEMORY.md"
                and (relative == _ISSUES_PATH or before is None)):
            edits = args.get("edits")
            if (isinstance(edits, list) and len(edits) == 1
                    and isinstance(edits[0], dict) and edits[0].get("old_text") == ""
                    and isinstance(edits[0].get("new_text"), str) and edits[0]["new_text"]):
                content = edits[0]["new_text"]
                if before and not before.endswith(b"\n"):
                    content = "\n" + content
                tool = "file_write"
                args = {
                    "path": relative, "content": content,
                    "mode": "append" if before is not None else "overwrite",
                }
            elif relative == _ISSUES_PATH and before is None:
                return ToolResult(
                    call.id, "creating memory/issues.md requires one edit with empty old_text and non-empty new_text",
                    is_error=True,
                ), None
        if edit_scope and relative not in ("MEMORY.md", _ISSUES_PATH) and before is not None:
            original = before.decode("utf-8")
            converted = _is_converted([line.rstrip() for line in original.splitlines()])
            if call.name == "convert_file":
                if converted:
                    return ToolResult(
                        call.id, "file already has ## Current before ## History heading lines", is_error=True,
                    ), None
                current = call.arguments.get("current")
                if (not isinstance(current, str) or not current.strip()
                        or any(line.startswith(("# ", "## ")) for line in current.splitlines())):
                    return ToolResult(call.id, "current must be non-empty text without # or ## headings", is_error=True), None
                title = original.splitlines()[0] if original.startswith("# ") else f"# {resolved.stem}"
                args["content"] = (
                    f"{title}\n\n## Current\n{current.strip()}\n\n## History\n"
                    + _conversion_history(original)
                )
            elif not converted:
                return ToolResult(
                    call.id, "file lacks ## Current before ## History heading lines; must be converted with convert_file first",
                    is_error=True,
                ), None
    except (OSError, UnicodeError) as error:
        return ToolResult(call.id, f"file error: {error}", is_error=True), None
    if tool == "file_write" and isinstance(args.get("content"), str):
        content, _ = flag_response(args["content"], str(resolved), "rollover write")
        args = args | {"content": content}
    elif tool == "file_edit" and isinstance(args.get("edits"), list):
        edits = []
        for edit in args["edits"]:
            if isinstance(edit, dict) and isinstance(edit.get("new_text"), str):
                content, _ = flag_response(edit["new_text"], str(resolved), "rollover write")
                edit = edit | {"new_text": content}
            edits.append(edit)
        args = args | {"edits": edits}
    if tool == "file_write" or (tool == "file_edit" and resolved.is_file()):
        backup_memory_file(backup_dir, workspace, relative)
        backup_memory_file(working_dir, workspace, relative, atomic=True)
    try:
        result = registry.dispatch(ToolCall(call.id, tool, args))
        if not result.is_error and call.name == "edit_file" and relative == _ISSUES_PATH:
            previous = {
                issue.slug for line in original.splitlines()
                if (issue := _parse_issue(line)) is not None
            }
            for line in resolved.read_text(encoding="utf-8").splitlines():
                issue = _parse_issue(line)
                if issue is not None and issue.slug not in previous and issue.status != "open":
                    if before is None:
                        resolved.unlink()
                        for directory in (backup_dir, working_dir):
                            created = directory / "created.txt"
                            if created.is_file():
                                entries = created.read_bytes().splitlines(keepends=True)
                                _safe_write_bytes(created, b"".join(
                                    line for line in entries if line.rstrip(b"\r\n") != relative.encode("utf-8")
                                ))
                    else:
                        _safe_write_bytes(resolved, before)
                    return ToolResult(
                        call.id,
                        "a new issue must have status open: a problem solved in the same conversation is not an issue",
                        is_error=True,
                    ), None
        if not result.is_error and tool != "file_read" and resolved.read_bytes() != before:
            return result, relative
    except OSError as error:
        return ToolResult(call.id, f"file error: {error}", is_error=True), None
    return result, None


def settle_chunk(
    chunk: Chunk, workspace: Path, resolve_provider: Callable[[ModelConfig], Provider],
    config: Config, backup_dir: Path, state_dir: Path,
) -> set[str] | None:
    """Settle one dated chunk, restoring its files if it cannot finish."""
    working_dir = state_dir / "rollover/working"
    registry = ToolRegistry(
        workspace, {"file_read": "always", "file_edit": "always", "file_write": "always"},
        shell_preapproved=[], tz=str(config.timezone),
    )
    schemas: list[dict] = []
    for schema in registry.schemas():
        function = schema["function"]
        if function["name"] == "file_read":
            function = function | {
                "name": "read_file", "description": "Read MEMORY.md or a file under memory/.",
                "parameters": {
                    "type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"],
                },
            }
        elif function["name"] == "file_edit":
            function = function | {
                "name": "edit_file", "description": (
                    "Edit MEMORY.md, memory/issues.md or a .md file directly in "
                    "memory/people/ or memory/projects/. Each old_text must match exactly once. "
                    "Read it first. One edit with empty old_text adds new_text at the end of "
                    "memory/issues.md, creating it if needed, or creates a new person or project "
                    "file with new_text as its content. A new person or project file must have "
                    "`## Current` before `## History`."
                ),
            }
        else:
            continue
        schemas.append({"type": "function", "function": function})
    schemas.append({"type": "function", "function": {
        "name": "convert_file", "description": (
            "A file is converted only if it has both heading lines in this order: "
            "`## Current`, then `## History`. "
            "Convert an existing unconverted person or project file before editing it: "
            "give only what is true now; the runtime keeps the old text under `## History`."
        ),
        "parameters": {
            "type": "object", "properties": {
                "path": {"type": "string"}, "current": {"type": "string"},
            }, "required": ["path", "current"],
        },
    }})
    schemas.append({"type": "function", "function": {
        "name": "write_log", "description": f"Replace memory/daily/{chunk.date}.md.",
        "parameters": {
            "type": "object", "properties": {"content": {"type": "string"}}, "required": ["content"],
        },
    }})
    system = (
        _system_prompt(chunk.date, config.memory.daily_log_kb)
        + "\n\nMemory rules:\n" + load_rules(state_dir, "memory-rules.md")
    )
    log_path = f"memory/daily/{chunk.date}.md"
    log, _ = _run_tool(
        ToolCall("log", "read_file", {"path": log_path}), registry, workspace, log_path, backup_dir,
        working_dir,
    )
    if not (workspace / log_path).exists():
        log = ToolResult("log", f"{log_path} does not exist yet.")
    files = sorted(
        path.relative_to(workspace).as_posix()
        for directory in ("people", "projects")
        for path in (workspace / "memory" / directory).glob("*.md") if path.is_file()
    )
    user_path = workspace / "USER.md"
    about_user = (
        f"About the user (USER.md):\n{redact(strip_html_comments(user_path.read_text(encoding='utf-8')))}\n\n"
        if user_path.exists() else ""
    )
    messages = [
        Message(role="system", content=system),
        Message(role="user", content=(
            f"{about_user}Messages:\n{redact(chunk.text)}\n\nCurrent log ({log_path}):\n{redact(log.content)}\n\n"
            "Person and project files:\n" + "\n".join(files)
        )),
    ]
    model = config.resolve_model("memory")

    def complete(model: ModelConfig) -> CompletionResponse:
        request = CompletionRequest(messages=list(messages), model=model.model, tools=schemas)
        return provider_complete_with_timeout(resolve_provider(model), request, float(model.timeout))

    changed: set[str] = set()
    corrected = False
    retried_checks = False
    try:
        for replies in range(1, MAX_ROLLOVER_ROUNDS + 1):
            try:
                response = retry_with_fallback(
                    lambda: complete(model),
                    [
                        (lambda fallback=fallback: complete(fallback), fallback.retries, fallback.max_retry_wait)
                        for fallback in config.fallback_models
                    ],
                    label="rollover",
                    primary_retries=model.retries,
                    primary_max_retry_wait=model.max_retry_wait,
                    on_fallback=lambda index: logger.warning(
                        "rollover: answered by fallback model %s", config.fallback_models[index].model,
                    ),
                )
            except Exception:
                logger.exception("rollover provider failed for %s", chunk.date)
                return None
            messages.append(Message(role="assistant", content=response.text, tool_calls=response.tool_calls))
            if response.tool_calls:
                for call in response.tool_calls:
                    result, path = _run_tool(call, registry, workspace, log_path, backup_dir, working_dir)
                    if path is not None:
                        changed.add(path)
                    messages.append(Message(
                        role="tool", tool_call_id=call.id,
                        content=redact(f"Error: {result.content}" if result.is_error else result.content),
                    ))
                continue
            reply_lines = response.text.rstrip().splitlines()
            if reply_lines and reply_lines[-1].strip() == "ROLLOVER_DONE":
                failures = _check_memory_files(workspace, working_dir, changed, log_path)
                if failures and not retried_checks:
                    repair_lines = []
                    for failure in failures:
                        reason = failure.reason
                        if failure.check == "history":
                            description, _, quoted = reason.partition(": ")
                            reason = f"{description}:\n{redact(ingest(quoted, label=failure.path))}"
                        repair_lines.append(f"{failure.check}: {failure.path}: {reason}")
                    messages.append(Message(role="user", content=(
                        "\n".join(repair_lines)
                        + "\nFix these with the tools, then reply with exactly ROLLOVER_DONE."
                    )))
                    retried_checks = True
                    continue
                if failures:
                    _recover_chunk(workspace, state_dir)
                    for failure in failures:
                        _flag_memory_failure(
                            workspace, failure, "chunk failed; all file changes restored to before this chunk",
                        )
                    logger.warning(
                        f"rollover chunk {chunk.date}: memory checks still failing after repair; "
                        f"{replies} model replies; last reply: {redact(response.text)[:200]!r}"
                    )
                    return None
                log = workspace / log_path
                if log.exists() and (size := log.stat().st_size) > config.memory.daily_log_kb * 1024:
                    _flag_memory_failure(workspace, _CheckFailure(
                        "log-size", log_path,
                        f"log file is {size / 1024:.3f} KB, over {config.memory.daily_log_kb} KB",
                    ), "left as it is")
                if working_dir.exists():
                    working_dir.rename(state_dir / "rollover/settled")
                return changed
            if corrected:
                logger.warning(
                    f"rollover chunk {chunk.date}: unfinished, no ROLLOVER_DONE after correction; "
                    f"{replies} model replies; last reply: {redact(response.text)[:200]!r}"
                )
                return None
            messages.append(Message(role="user", content=_CORRECTION))
            corrected = True
        logger.warning(
            f"rollover chunk {chunk.date}: round limit reached; "
            f"{MAX_ROLLOVER_ROUNDS} model replies; last reply: {redact(response.text)[:200]!r}"
        )
        return None
    finally:
        _recover_chunk(workspace, state_dir)
