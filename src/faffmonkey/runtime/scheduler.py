from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
import dataclasses
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from faffmonkey.config import DEFAULT_MAX_ATTACHMENT_MIB, Config, ConfigError, ModelConfig, OnFailureConfig, parse_on_failure
from faffmonkey.runtime.bootstrap import (
    _locked_queue, _promote_simmering, strip_html_comments, with_style_reminder, with_system_prompt,
)
from faffmonkey.runtime.ingest import ingest, scan_patterns, strip_invisible
from faffmonkey.runtime.retry import provider_complete_with_timeout, retry_with_fallback, run_with_timeout
from faffmonkey.runtime.session import MAIN_SESSION_KEY, SessionStore
from faffmonkey.runtime.trust import read_and_check_trust
from faffmonkey.seams.channel import Channel
from faffmonkey.seams.search_provider import SearchProvider
from faffmonkey.types import CompletionRequest, CompletionResponse, Message, OutboundMessage, TokenUsage

logger = logging.getLogger(__name__)

BACKOFF_STEPS = [30, 60, 300, 900, 3600]
MEMORY_BACKUP_PATTERN = re.compile(r"memory-[0-9]{8}T[0-9]{6}Z")
EMPTY_RESPONSE_RETRIES = 3
PREFLIGHT_CACHE_SECONDS = 300
PREFLIGHT_NEGATIVE_CACHE_SECONDS = 60
STALE_ACK_PATTERNS = ["on it", "checking", "let me", "pulling"]
STALE_ACK_MAX_CHARS = 300
_NO_TOOLS_NOTICE = "You have no tools in this run. Answer in plain text only."

# A no-tools completion (isolated, main) that tries to call a tool writes
# the call as text; delivered verbatim it is raw XML in the operator's
# channel. Conservative markers only: prose does not contain these.
_TOOL_SYNTAX_MARKERS = ("<function_calls>", "<invoke name=", "<tool_call>", "<|tool_call")

_VALID_SESSIONS = frozenset({"isolated", "main", "none", "agent"})
_VALID_DELIVER_MODES = frozenset({"announce", "none"})
_SAFE_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,62}$")
# Trigger filenames include a prefix and extension around a full job id.
_TRIGGER_NAME_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]*")

# deliver.channel value meaning "wherever the user last spoke".
LAST_CHANNEL = "last"

# How much of what a job delivered is remembered for its next wake: enough
# to know what was already said, not a transcript.
RECENT_DELIVERIES_KEEP = 10
RECENT_DELIVERIES_HOURS = 48
RECENT_DELIVERY_CHARS = 500

# How much of a job's prompt is recorded beside its delivered message. The
# line is replayed on every later turn, so the whole prompt would be paid
# for indefinitely.
MAX_RECORDED_PROMPT_CHARS = 200

# Starts every cron delivery recorded in the conversation; /retry reads it
# to tell a delivery from a reply.
CRON_DELIVERY_PREFIX = "[delivered to you by cron job "

_RUN_LOG_KEEP_DAYS = 14
_RUN_LOG_KEEP_LINES = 2000
_MAX_LOG_LINES_READ = 200

# How far back a tick will look for a fire it owes. Covers a tick that runs
# late and a brief restart without replaying a morning's worth of jobs
# after a long outage.
CATCHUP_WINDOW = timedelta(minutes=11)


class SkillFailed(RuntimeError):
    pass


@dataclass
class CronJob:
    id: str
    schedule: str | None = None
    at: str | None = None
    prompt: str | None = None
    skill: str | None = None
    session: str = "agent"
    context: str | None = None
    model: str | None = None
    deliver_mode: str = "announce"
    deliver_channel: str | None = None
    enabled: bool = True
    on_failure: OnFailureConfig = field(default_factory=OnFailureConfig)
    catch_up_minutes: int | None = None
    require_reply: bool = False


@dataclass
class _FailureStreak:
    count: int
    first_failure: datetime
    last_alert: datetime | None = None


@dataclass
class _CatchUp:
    error: str
    retry: bool = True


@dataclass
class _PendingDelivery:
    job: CronJob
    text: str
    remaining: OutboundMessage
    trigger_snapshots: dict[str, str] = field(default_factory=dict)


@dataclass
class BackoffState:
    failure_count: int = 0
    next_retry_after: float = 0.0
    # The same deadline as an absolute UTC instant. monotonic cannot
    # survive a restart and wall clock cannot survive an NTP step, so the
    # in-process decision uses monotonic and only persistence uses this.
    next_retry_at: datetime | None = None

    def record_failure(self) -> None:
        idx = min(self.failure_count, len(BACKOFF_STEPS) - 1)
        step = BACKOFF_STEPS[idx]
        self.next_retry_after = time.monotonic() + step
        self.next_retry_at = datetime.now(timezone.utc) + timedelta(seconds=step)
        self.failure_count += 1

    def record_success(self) -> None:
        self.failure_count = 0
        self.next_retry_after = 0.0
        self.next_retry_at = None

    def is_backed_off(self) -> bool:
        if self.failure_count == 0:
            return False
        return time.monotonic() < self.next_retry_after


@dataclass
class _ExpectedFire:
    schedule: str
    since: datetime
    at: datetime | None


@dataclass
class RunLog:
    timestamp: str
    job_id: str
    status: str
    duration_ms: int = 0
    tokens: dict = field(default_factory=dict)
    error: str | None = None
    # The job's text, for a manual run to print. Not written to the log.
    output: str | None = None


def _cross_field_error(
    session: str, prompt: str | None, skill: str | None,
) -> str | None:
    """Reject job shapes that run but cannot do what the author meant.

    Only `session: "none"` reads `skill`; every other mode sends
    `prompt or ""`, so a skill-only job on any other session would run an
    empty user turn and log success.
    """
    if session == "none":
        if not skill:
            return "session 'none' requires a skill"
        return None
    if not prompt:
        if skill:
            return (
                f"session {session!r} does not run skills; use session 'none',"
                f" or give the job a prompt"
            )
        return "job has neither 'prompt' nor 'skill'"
    return None


def load_jobs(
    workspace: Path, rejections: list[str] | None = None,
    on_failure: OnFailureConfig | None = None,
) -> list[CronJob]:
    jobs_path = workspace / "config" / "jobs.json"
    try:
        raw = json.loads(jobs_path.read_text())
        if not isinstance(raw, list):
            raise ValueError("expected a list of jobs")
    except FileNotFoundError:
        return []
    except (ValueError, OSError) as e:
        reason = f"jobs.json: {e}"
        logger.error("%s", reason)
        if rejections is not None:
            rejections.append(reason)
        return []
    jobs: list[CronJob] = []
    for position, entry in enumerate(raw, 1):
        name = f"entry {position}"
        try:
            job_id = entry.get("id")
            if not job_id:
                raise ValueError("missing or empty id")
            if not isinstance(job_id, str) or not _SAFE_NAME_RE.fullmatch(job_id):
                raise ValueError(f"invalid id: {job_id!r}")
            name = job_id
            if job_id == "rollover":
                raise ValueError("id is reserved for nightly rollover")
            session = entry.get("session", "agent")
            if session not in _VALID_SESSIONS:
                raise ValueError(f"invalid session {session!r}")
            deliver = entry.get("deliver", {})
            deliver_mode = deliver.get("mode", "announce")
            if deliver_mode not in _VALID_DELIVER_MODES:
                raise ValueError(f"invalid deliver_mode {deliver_mode!r}")
            deliver_channel = deliver.get("channel")
            if deliver_channel is not None and not _SAFE_NAME_RE.match(deliver_channel):
                raise ValueError(f"invalid deliver_channel {deliver_channel!r}")
            skill = entry.get("skill")
            if skill is not None and not _SAFE_NAME_RE.match(skill):
                raise ValueError(f"invalid skill name {skill!r}")
            schedule = entry.get("schedule")
            if schedule is not None:
                try:
                    parse_cron(schedule)
                except ValueError as e:
                    raise ValueError(f"invalid schedule {schedule!r}: {e}") from e
            at = entry.get("at")
            if at is not None:
                try:
                    datetime.strptime(at, "%Y-%m-%d %H:%M")
                except ValueError as e:
                    raise ValueError(f"invalid at {at!r}") from e
            catch_up = entry.get("catch_up_minutes")
            if catch_up is not None:
                if type(catch_up) is not int or not 1 <= catch_up <= 1440:
                    raise ValueError("catch_up_minutes must be an integer from 1 to 1440")
                if schedule is None or at is not None or entry.get("context") == "heartbeat":
                    raise ValueError("catch_up_minutes requires a scheduled non-heartbeat job")
            require_reply = entry.get("require_reply")
            if require_reply is not None:
                if not isinstance(require_reply, bool):
                    raise ValueError("require_reply must be a boolean")
                if schedule is None or at is not None or entry.get("context") == "heartbeat":
                    raise ValueError("require_reply requires a scheduled non-heartbeat job")
            enabled = entry.get("enabled", True)
            # "false" is truthy, and LLM-written JSON produces it.
            if not isinstance(enabled, bool):
                raise ValueError(f"enabled must be true or false, got {enabled!r}")
            prompt = entry.get("prompt")
            if prompt is not None and not isinstance(prompt, str):
                raise ValueError("prompt must be a string")
            reason = _cross_field_error(session, prompt, skill)
            if reason is not None:
                raise ValueError(reason)
            jobs.append(CronJob(
                id=job_id,
                schedule=schedule,
                at=at,
                prompt=prompt,
                skill=skill,
                session=session,
                context=entry.get("context"),
                model=entry.get("model"),
                deliver_mode=deliver_mode,
                deliver_channel=deliver_channel,
                enabled=enabled,
                on_failure=parse_on_failure(entry.get("on_failure", {}), on_failure),
                catch_up_minutes=catch_up,
                require_reply=require_reply is True,
            ))
        except (KeyError, TypeError, AttributeError, ValueError, ConfigError) as e:
            reason = f"{name}: {e}"
            logger.error("skipping job %s", reason)
            if rejections is not None:
                rejections.append(reason)
    return jobs


@contextmanager
def _file_lock(path: Path) -> Iterator[bool]:
    """Hold an exclusive flock on <path>.lock for the duration of the block.

    Yields False when the lock could not be taken, so callers can decide
    whether to proceed unlocked or give up.
    """
    lock_path = path.with_suffix(path.suffix + ".lock")
    try:
        lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
    except OSError as e:
        logger.warning("cannot open lock for %s: %s", path, e)
        yield False
        return
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        yield True
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


def _delete_job(
    workspace: Path, job_id: str, *, expected: CronJob,
    on_failure: OnFailureConfig,
) -> bool:
    """Remove a job only if unchanged, as a locked read-modify-write.

    The cron-manager skill writes this file from a channel turn while the
    scheduler thread can be deleting a fired one-shot.
    """
    jobs_path = workspace / "config" / "jobs.json"
    if not jobs_path.exists():
        return False
    with _file_lock(jobs_path):
        try:
            raw = json.loads(jobs_path.read_text())
        except (json.JSONDecodeError, OSError):
            return False
        current = [j for j in load_jobs(workspace, on_failure=on_failure) if j.id == job_id]
        if current != [expected]:
            return False
        raw = [j for j in raw if j.get("id") != job_id]
        tmp = jobs_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(raw, indent=2) + "\n")
        os.replace(tmp, jobs_path)
    logger.info("deleted one-shot job %s", job_id)
    return True


def utc_now_iso() -> str:
    """Run-log timestamps are UTC with a Z suffix, so every entry names an
    unambiguous instant.
    """
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def render_timestamp(raw: str, tz: ZoneInfo, fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    """Render a stored run-log timestamp in the display timezone. A value
    with no timezone is read as local time."""
    dt = parse_timestamp(raw, tz)
    if dt is None:
        return raw
    return dt.astimezone(tz).strftime(fmt)


def parse_timestamp(raw: str, tz: tzinfo) -> datetime | None:
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (ValueError, TypeError, AttributeError):
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=tz)
    return dt


def _run_sort_key(raw: str) -> datetime:
    """Order run logs by instant, not by the text of the timestamp. An
    unparseable timestamp sorts oldest rather than landing somewhere
    arbitrary."""
    return parse_timestamp(raw, timezone.utc) or datetime.min.replace(tzinfo=timezone.utc)


def _run_log_timestamp(line: str) -> datetime | None:
    """Return a log line's timestamp, or None when it cannot be dated."""
    try:
        stamp = json.loads(line).get("timestamp", "")
    except (json.JSONDecodeError, AttributeError):
        return None
    return parse_timestamp(stamp, timezone.utc)


def _log_run(state_dir: Path, run: RunLog) -> None:
    """Append one run. Entries older than _RUN_LOG_KEEP_DAYS are dropped
    and the file is capped at _RUN_LOG_KEEP_LINES, so a daily job's history
    is a fortnight, not the life of the install."""
    log_dir = state_dir / "logs" / "cron"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"{run.job_id}.jsonl"
    entry = {
        "timestamp": run.timestamp,
        "status": run.status,
        "duration_ms": run.duration_ms,
        "tokens": run.tokens,
    }
    if run.error is not None:
        entry["error"] = run.error
    cutoff = datetime.now(timezone.utc) - timedelta(days=_RUN_LOG_KEEP_DAYS)
    with _file_lock(log_path):
        try:
            lines = log_path.read_text().splitlines()
        except OSError:
            lines = []
        kept = [
            line for line in lines
            if (stamp := _run_log_timestamp(line)) is None or stamp >= cutoff
        ][-(_RUN_LOG_KEEP_LINES - 1):]
        kept.append(json.dumps(entry))
        if len(kept) == len(lines) + 1:
            with open(log_path, "a") as f:
                f.write(kept[-1] + "\n")
        else:
            log_path.write_text("\n".join(kept) + "\n")


def prune_cron_logs(state_dir: Path, live_job_ids: set[str]) -> list[str]:
    """Keep live-job and rollover logs. Delete a removed job's log only
    when no entry has a parseable timestamp within _RUN_LOG_KEEP_DAYS,
    so recent history can still explain its runs.
    """
    log_dir = state_dir / "logs" / "cron"
    if not log_dir.is_dir():
        return []
    cutoff = datetime.now(timezone.utc) - timedelta(days=_RUN_LOG_KEEP_DAYS)
    removed: list[str] = []
    for log_file in sorted(log_dir.iterdir()):
        if (log_file.suffix != ".jsonl" or log_file.stem in live_job_ids
                or log_file.stem == "rollover"):
            continue
        try:
            for line in log_file.read_text().splitlines():
                parsed = _run_log_timestamp(line)
                if parsed is not None and parsed >= cutoff:
                    break
            else:
                log_file.unlink()
                removed.append(log_file.stem)
        except OSError as e:
            logger.warning("failed to prune stale cron log %s: %s", log_file.name, e)
            continue
    if removed:
        logger.info("removed cron logs for deleted jobs: %s", ", ".join(removed))
    return removed


def recent_cron_runs(state_dir: Path, limit: int | None = 10) -> list[RunLog]:
    """Return recent job runs from state/logs/cron, newest first.

    Read each file in full, then parse only its last _MAX_LOG_LINES_READ
    lines. Skip malformed entries.
    """
    log_dir = state_dir / "logs" / "cron"
    if not log_dir.is_dir():
        return []
    runs: list[RunLog] = []
    try:
        log_files = sorted(log_dir.iterdir())
    except OSError as e:
        logger.warning("failed to list cron logs: %s", e)
        return []
    for log_file in log_files:
        if log_file.suffix != ".jsonl":
            continue
        try:
            lines = log_file.read_text().splitlines()[-_MAX_LOG_LINES_READ:]
        except OSError as e:
            logger.warning("failed to read cron log %s: %s", log_file.name, e)
            continue
        for lineno, line in enumerate(lines, 1):
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                # Warn rather than skip silently: a kill mid-append merges
                # a partial record with the next complete one, so one bad
                # line costs two runs.
                logger.warning(
                    "unreadable entry in cron log %s line %d, skipping",
                    log_file.name, lineno,
                )
                continue
            if not isinstance(entry, dict):
                logger.warning(
                    "non-object entry in cron log %s line %d, skipping",
                    log_file.name, lineno,
                )
                continue
            tokens = entry.get("tokens")
            runs.append(RunLog(
                timestamp=str(entry.get("timestamp", "")),
                job_id=log_file.stem,
                status=str(entry.get("status", "")),
                duration_ms=entry.get("duration_ms", 0),
                tokens=tokens if isinstance(tokens, dict) else {},
                error=entry.get("error"),
            ))
    runs.sort(key=lambda r: _run_sort_key(r.timestamp), reverse=True)
    return runs if limit is None else runs[:limit]


# -- cron expression parsing --

_FIELD_NAMES = ("minute", "hour", "day_of_month", "month", "day_of_week")


def _parse_field(expr: str, min_val: int, max_val: int) -> set[int]:
    result: set[int] = set()
    for part in expr.split(","):
        part = part.strip()
        if not part:
            continue
        step = None
        if "/" in part:
            base, step_str = part.split("/", 1)
            step = int(step_str)
            if step < 1:
                raise ValueError(f"step must be >= 1, got {step}")
            if step > (max_val - min_val + 1):
                raise ValueError(f"step {step} exceeds field range {min_val}-{max_val}")
            part = base

        if part == "*":
            vals = range(min_val, max_val + 1)
        elif "-" in part:
            lo, hi = part.split("-", 1)
            lo_int, hi_int = int(lo), int(hi)
            if lo_int < min_val or lo_int > max_val:
                raise ValueError(f"value {lo_int} out of range [{min_val}, {max_val}]")
            if hi_int < min_val or hi_int > max_val:
                raise ValueError(f"value {hi_int} out of range [{min_val}, {max_val}]")
            if lo_int > hi_int:
                raise ValueError(f"range {part!r} runs backwards")
            vals = range(lo_int, hi_int + 1)
        else:
            v = int(part)
            if v < min_val or v > max_val:
                raise ValueError(f"value {v} out of range [{min_val}, {max_val}]")
            vals = [v]

        if step:
            start = min(vals) if part != "*" else min_val
            end = max(vals) + 1 if part != "*" else max_val + 1
            result.update(range(start, end, step))
        else:
            result.update(vals)
    return result


def parse_cron(expression: str) -> dict[str, set[int]]:
    parts = expression.strip().split()
    if len(parts) != 5:
        raise ValueError(f"cron expression must have 5 fields, got {len(parts)}: {expression!r}")

    # day-of-week accepts 7 as Sunday, as standard cron does, and folds it
    # onto 0.
    bounds = [(0, 59), (0, 23), (1, 31), (1, 12), (0, 7)]
    parsed: dict[str, set[int]] = {}
    for i, (name, (lo, hi)) in enumerate(zip(_FIELD_NAMES, bounds)):
        parsed[name] = _parse_field(parts[i], lo, hi)
    if 7 in parsed["day_of_week"]:
        parsed["day_of_week"] = (parsed["day_of_week"] - {7}) | {0}
    return parsed


def _matches_cron(dt: datetime, fields: dict[str, set[int]]) -> bool:
    if dt.minute not in fields["minute"]:
        return False
    if dt.hour not in fields["hour"]:
        return False
    if dt.month not in fields["month"]:
        return False

    dom_wild = fields["day_of_month"] == set(range(1, 32))
    dow_wild = fields["day_of_week"] == set(range(0, 7))

    # OR semantics: when both day-of-month and day-of-week are restricted,
    # match if EITHER matches (standard cron behavior)
    if dom_wild and dow_wild:
        return True
    if dom_wild:
        return dt.weekday() in _convert_dow(fields["day_of_week"])
    if dow_wild:
        return dt.day in fields["day_of_month"]
    return dt.day in fields["day_of_month"] or dt.weekday() in _convert_dow(fields["day_of_week"])


def _convert_dow(cron_dow: set[int]) -> set[int]:
    """Convert cron day-of-week (0=Sun) to Python weekday (0=Mon)."""
    mapping = {0: 6, 1: 0, 2: 1, 3: 2, 4: 3, 5: 4, 6: 5}
    return {mapping[d] for d in cron_dow}


def next_fire_time(
    fields: dict[str, set[int]],
    after: datetime,
    tz: ZoneInfo,
) -> datetime:
    """When this expression will next fire, as a real local instant.

    Walks UTC minutes for the same reason due_fire_time does, so what
    `faff cron list` prints is what the scheduler will actually do; walking
    wall clock can land inside the spring-forward gap, on an instant that
    does not exist. On fall-back, jobs naming specific hours use only the
    first occurrence; jobs naming every hour use both.
    """
    names_specific_hours = len(fields["hour"]) < 24
    candidate = after.astimezone(timezone.utc).replace(second=0, microsecond=0)
    prev_wall = candidate.astimezone(tz).replace(tzinfo=None)
    candidate += timedelta(minutes=1)
    for _ in range(525960):  # ~1 year of minutes
        local = candidate.astimezone(tz)
        wall = local.replace(tzinfo=None)
        skipped = int((wall - prev_wall).total_seconds() // 60) - 1
        for i in range(1, skipped + 1):
            if _matches_cron(prev_wall + timedelta(minutes=i), fields):
                return candidate.astimezone(tz)
        prev_wall = wall
        if _matches_cron(local, fields) and not (local.fold == 1 and names_specific_hours):
            return candidate.astimezone(tz)
        candidate += timedelta(minutes=1)
    raise ValueError("no matching fire time found within one year")


def due_fire_time(
    fields: dict[str, set[int]],
    now: datetime,
    tz: ZoneInfo,
    last_fire: datetime | None,
    window: timedelta = CATCHUP_WINDOW,
) -> datetime | None:
    """The UTC minute this job owes a run for, or None.

    Candidates are walked in UTC, not wall clock, which is what makes both
    DST transitions behave. On fall-back the repeated hour produces
    distinct instants instead of comparing equal and being suppressed; on
    spring-forward the wall-clock minutes that never occur are detected as
    a gap and matched anyway, so a reminder inside the lost hour still runs
    at the first real instant after it.

    A matched minute remains due within the catch-up window (eleven minutes by default)
    so a tick that runs late or a brief restart still runs the owed fire.
    """
    now_minute = now.astimezone(timezone.utc).replace(second=0, microsecond=0)
    earliest = now_minute - window
    if last_fire is not None:
        last_minute = last_fire.astimezone(timezone.utc).replace(second=0, microsecond=0)
        earliest = max(earliest, last_minute + timedelta(minutes=1))

    due: datetime | None = None
    prev_wall: datetime | None = None
    candidate = earliest
    while candidate <= now_minute:
        local = candidate.astimezone(tz)
        wall = local.replace(tzinfo=None)
        if prev_wall is not None:
            skipped = int((wall - prev_wall).total_seconds() // 60) - 1
            for i in range(1, skipped + 1):
                lost = prev_wall + timedelta(minutes=i)
                if _matches_cron(lost, fields):
                    due = candidate
        prev_wall = wall
        if _matches_cron(local, fields):
            # On fall-back the same wall-clock time happens twice, and
            # astimezone marks the second instance fold=1. An hourly job
            # should fire in both, because both really are that hour. A job
            # naming specific hours means once a day, so it takes the first
            # occurrence only.
            names_specific_hours = len(fields["hour"]) < 24
            if not (local.fold == 1 and names_specific_hours):
                due = candidate
        candidate += timedelta(minutes=1)
    return due


def next_one_shot_time(at_str: str, tz: ZoneInfo) -> datetime:
    naive = datetime.strptime(at_str, "%Y-%m-%d %H:%M")
    return naive.replace(tzinfo=tz)


# -- provider preflight --

_preflight_cache: dict[str, tuple[bool, float]] = {}
_preflight_lock = threading.Lock()


def _is_local_endpoint(base_url: str) -> bool:
    from urllib.parse import urlsplit
    from faffmonkey.config import LOCAL_HOSTS

    return (urlsplit(base_url).hostname or "") in LOCAL_HOSTS


def provider_preflight(base_url: str) -> bool:
    """Cheap liveness probe for a local provider before a cron run.

    Only local endpoints are probed, as documented: a remote provider is
    reachable or not on its own terms, and probing it unauthenticated makes
    a 401 look like an outage. For the same reason any HTTP status counts
    as reachable; only a transport error with no status means down.
    """
    if not _is_local_endpoint(base_url):
        return True

    now = time.monotonic()
    with _preflight_lock:
        cached = _preflight_cache.get(base_url)
        if cached is not None:
            ok, ts = cached
            ttl = PREFLIGHT_CACHE_SECONDS if ok else PREFLIGHT_NEGATIVE_CACHE_SECONDS
            if now - ts < ttl:
                return ok

    import urllib.request
    import urllib.error
    url = base_url.rstrip("/") + "/models"
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=10):
            pass
        with _preflight_lock:
            _preflight_cache[base_url] = (True, now)
        return True
    except urllib.error.HTTPError:
        with _preflight_lock:
            _preflight_cache[base_url] = (True, now)
        return True
    except (urllib.error.URLError, OSError) as e:
        logger.warning("preflight failed for %s: %s", url, e)
        with _preflight_lock:
            _preflight_cache[base_url] = (False, now)
        return False


def clear_preflight_cache() -> None:
    with _preflight_lock:
        _preflight_cache.clear()


# -- stale ack detection --

def _is_stale_ack(text: str) -> bool:
    if len(text) >= STALE_ACK_MAX_CHARS:
        return False
    lower = text.lower()
    return any(lower.startswith(p) for p in STALE_ACK_PATTERNS)


# -- session execution --

def _clean_cron_prompt(prompt: str, job_id: str) -> str | None:
    cleaned = strip_invisible(prompt)
    hit = scan_patterns(cleaned, path=f"<cron:{job_id}>")
    if hit is not None:
        logger.warning("cron job %s prompt blocked: %s", job_id, hit)
        return None
    return cleaned


def _complete_cron(
    model_config: ModelConfig,
    resolve_provider: Callable[[ModelConfig], object],
    messages: list[Message],
    reminder: str,
    fallback_models: list[ModelConfig],
    job_id: str,
) -> CompletionResponse:
    def complete(model: ModelConfig) -> CompletionResponse:
        provider = resolve_provider(model)
        request = CompletionRequest(
            messages=with_style_reminder(messages, reminder, model, provider),
            model=model.model,
        )
        return provider_complete_with_timeout(
            provider, request, timeout=model.timeout,
        )

    return retry_with_fallback(
        lambda: complete(model_config),
        [
            (lambda model=model: complete(model), model.retries, model.max_retry_wait)
            for model in fallback_models
        ],
        label=f"cron job {job_id}",
        primary_retries=model_config.retries,
        primary_max_retry_wait=model_config.max_retry_wait,
        on_fallback=lambda index: logger.warning(
            "cron job %s: answered by fallback model %s", job_id, fallback_models[index].model,
        ),
    )


def _has_tool_syntax(text: str) -> bool:
    return any(m in text for m in _TOOL_SYNTAX_MARKERS)


def _ensure_plain_text(
    resolve_provider: Callable[[ModelConfig], object],
    messages: list[Message],
    model_config: ModelConfig,
    fallback_models: list[ModelConfig],
    text: str,
    usage: TokenUsage,
    job_id: str,
    reminder: str = "",
) -> tuple[str, TokenUsage]:
    """One re-prompt if a no-tools completion emitted tool-call syntax;
    raises rather than delivering raw tool XML if it does it again."""
    if not _has_tool_syntax(text):
        return text, usage
    logger.warning(
        "job %s emitted tool-call syntax in a no-tools session, re-prompting",
        job_id,
    )
    retry_messages = [
        *messages,
        Message(role="assistant", content=text),
        Message(role="user", content=_NO_TOOLS_NOTICE),
    ]
    response = _complete_cron(
        model_config, resolve_provider, retry_messages, reminder, fallback_models, job_id,
    )
    usage = usage + response.usage
    if _has_tool_syntax(response.text):
        raise RuntimeError(
            f"cron job {job_id!r} kept emitting tool-call syntax in a no-tools session"
        )
    return response.text, usage


def _run_isolated(
    job: CronJob,
    config: Config,
    resolve_provider: Callable[[ModelConfig], object],
    workspace: Path,
) -> tuple[str, TokenUsage]:
    from faffmonkey.runtime.bootstrap import load_bootstrap

    prompt = _clean_cron_prompt(job.prompt or "", job.id)
    if prompt is None:
        raise RuntimeError(f"cron job {job.id!r} prompt blocked by injection scan")

    bootstrap = load_bootstrap(workspace, config, mode="cron")
    model_config = config.resolve_model("cron_default", override=job.model)

    system_prompt = f"{bootstrap.text}\n\n{_NO_TOOLS_NOTICE}".strip()
    messages = with_system_prompt([], system_prompt)
    messages.append(Message(role="user", content=prompt))

    response = _complete_cron(
        model_config, resolve_provider, messages, bootstrap.reminder,
        config.fallback_models, job.id,
    )
    text = response.text
    usage = response.usage

    if _is_stale_ack(text):
        logger.info("stale ack detected for job %s, re-prompting", job.id)
        messages.append(Message(role="assistant", content=text))
        messages.append(Message(role="user", content="Please provide the actual result, not just an acknowledgement."))
        response = _complete_cron(
            model_config, resolve_provider, messages, bootstrap.reminder,
            config.fallback_models, job.id,
        )
        text = response.text
        usage = usage + response.usage

    text, usage = _retry_if_empty(
        resolve_provider, messages, model_config, config.fallback_models, text, usage, job.id,
        reminder=bootstrap.reminder,
    )
    text, usage = _ensure_plain_text(
        resolve_provider, messages, model_config, config.fallback_models, text, usage, job.id,
        reminder=bootstrap.reminder,
    )
    return text, usage


def _retry_if_empty(
    resolve_provider: Callable[[ModelConfig], object],
    messages: list[Message],
    model_config: ModelConfig,
    fallback_models: list[ModelConfig],
    text: str,
    usage: TokenUsage,
    job_id: str,
    reminder: str = "",
) -> tuple[str, TokenUsage]:
    for attempt in range(EMPTY_RESPONSE_RETRIES):
        if text.strip():
            break
        logger.warning("empty response for job %s, attempt %d/%d", job_id, attempt + 1, EMPTY_RESPONSE_RETRIES)
        messages.append(Message(role="assistant", content=""))
        messages.append(Message(role="user", content="(continue)"))
        response = _complete_cron(
            model_config, resolve_provider, messages, reminder, fallback_models, job_id,
        )
        text = response.text
        usage = usage + response.usage
    return text, usage


def _redact_for_history(text: str, job_id: str) -> str:
    from faffmonkey.runtime.ingest import flag_response
    return flag_response(text, f"<cron:{job_id}>", "cron response")[0]


def _run_main(
    job: CronJob,
    config: Config,
    resolve_provider: Callable[[ModelConfig], object],
    workspace: Path,
    state_dir: Path,
) -> tuple[str, TokenUsage]:
    from faffmonkey.runtime.bootstrap import load_bootstrap
    from faffmonkey.runtime.loop import with_request_images
    from faffmonkey.runtime.session import SessionStore

    prompt = _clean_cron_prompt(job.prompt or "", job.id)
    if prompt is None:
        raise RuntimeError(f"cron job {job.id!r} prompt blocked by injection scan")

    model_config = config.resolve_model("cron_default", override=job.model)
    # The live conversation is one session whichever channel it came by,
    # so a main job runs there regardless of where its output is sent.
    channel_id = MAIN_SESSION_KEY

    with main_session_lock(state_dir):
        session_store = None
        try:
            session_store = SessionStore(state_dir / "sessions.db")
            session = session_store.get_or_create_main_session(channel_id)
            history = session_store.get_history(session.id)

            bootstrap = load_bootstrap(workspace, config, mode="full")
            system_prompt = f"{bootstrap.text}\n\n{_NO_TOOLS_NOTICE}".strip()
            messages = with_system_prompt(history, system_prompt)
            messages.append(Message(role="user", content=prompt))
            messages = with_request_images(messages, len(messages) - 1)

            response = _complete_cron(
                model_config, resolve_provider, messages, bootstrap.reminder,
                config.fallback_models, job.id,
            )
            text = response.text
            usage = response.usage

            # The exchange is written to the shared session only if the
            # final reply is non-empty: a blank assistant row is replayed
            # on every later chat turn, and nothing may enter the session
            # that a provider can refuse.
            exchange: list[tuple[str, str]] = [("user", prompt)]

            if _is_stale_ack(text):
                logger.info("stale ack detected for job %s (main session), re-prompting", job.id)
                reprompt = "Please provide the actual result, not just an acknowledgement."
                exchange.append(("assistant", _redact_for_history(text, job.id)))
                exchange.append(("user", reprompt))
                messages.append(Message(role="assistant", content=text))
                messages.append(Message(role="user", content=reprompt))
                response = _complete_cron(
                    model_config, resolve_provider, messages, bootstrap.reminder,
                    config.fallback_models, job.id,
                )
                text = response.text
                usage = usage + response.usage

            text, usage = _retry_if_empty(
                resolve_provider, messages, model_config, config.fallback_models, text, usage, job.id,
                reminder=bootstrap.reminder,
            )
            text, usage = _ensure_plain_text(
                resolve_provider, messages, model_config, config.fallback_models, text, usage, job.id,
                reminder=bootstrap.reminder,
            )
            if text.strip():
                exchange.append(("assistant", _redact_for_history(text, job.id)))
                for role, content in exchange:
                    session_store.append_message(session.id, role, content)
        finally:
            if session_store is not None:
                session_store.close()

    return text, usage


def _condense_prompt(prompt: str | None, limit: int = MAX_RECORDED_PROMPT_CHARS) -> str:
    if not prompt:
        return ""
    collapsed = " ".join(prompt.split())
    if len(collapsed) > limit:
        collapsed = collapsed[:limit].rstrip() + "..."
    return collapsed


def _cron_origin_marker(job_id: str, prompt: str | None = None) -> str:
    condensed = _condense_prompt(prompt)
    if condensed:
        return f"{CRON_DELIVERY_PREFIX}{job_id!r}, which asked: {condensed}]"
    return f"{CRON_DELIVERY_PREFIX}{job_id!r}]"


def _record_delivery(
    state_dir: Path, channel_id: str, job_id: str, text: str,
    prompt: str | None = None,
) -> None:
    """Put a delivered cron message into the channel's conversation.

    Without this the agent has no memory of the message it just sent, so
    replying to a morning briefing lands in a history containing no trace of
    the briefing. It has to happen here rather than inside a session mode:
    agent, isolated and none all deliver and none of them touches the store,
    and none has no LLM exchange to persist at all.

    The prompt goes in with it, so the agent can say why it sent the
    message and the operator can trace which instruction produced it. It
    is condensed rather than stored whole, because this line is replayed
    on every later turn.
    """
    from faffmonkey.runtime.session import SessionStore

    with main_session_lock(state_dir):
        store = SessionStore(state_dir / "sessions.db")
        try:
            session = store.get_or_create_main_session(channel_id)
            store.append_message(
                session.id,
                "assistant",
                f"{_cron_origin_marker(job_id, prompt)}\n{text}",
            )
        finally:
            store.close()


def _is_no_reply(text: str) -> bool:
    """NO_REPLY on the first line silences everything that follows, ignoring
    quotes, backticks, asterisks, trailing punctuation and case.

    A code fence around a standalone NO_REPLY also counts.
    """
    dressing = "`'\"*.!\t \n"
    first_line = text.strip().strip(dressing).partition("\n")[0]
    return first_line.strip(dressing).casefold() == "no_reply"


def write_trigger(workspace: Path, name: str, source: str, text: str) -> None:
    if not _TRIGGER_NAME_RE.fullmatch(name):
        raise ValueError(f"invalid trigger name: {name!r}")
    path = workspace / "triggers" / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "at": datetime.now(timezone.utc).isoformat(),
        "source": source, "kind": "alert", "text": text,
    }) + "\n", encoding="utf-8")


def _snapshot_triggers(workspace: Path, files: list[str]) -> dict[str, str]:
    snapshots = {}
    triggers_dir = workspace / "triggers"
    for name in files:
        digest = _hash_file(triggers_dir / name)
        if digest is not None:
            snapshots[name] = digest
    return snapshots


def _consume_triggers(workspace: Path, files: dict[str, str]) -> None:
    """Delete handed files only when their content still matches the wake."""
    triggers_dir = workspace / "triggers"
    for name, digest in files.items():
        if _snapshot_triggers(workspace, [name]).get(name) != digest:
            continue
        try:
            (triggers_dir / name).unlink()
        except FileNotFoundError:
            continue
        except OSError as e:
            logger.warning("could not remove trigger %s: %s", name, e)


def _filter_recent_deliveries(recent: list[dict]) -> list[dict]:
    cutoff = datetime.now(timezone.utc) - timedelta(hours=RECENT_DELIVERIES_HOURS)
    return [
        entry for entry in recent
        if (parse_timestamp(entry["at"], timezone.utc) or cutoff) > cutoff
    ]


def _format_recent(recent: list[dict], config: Config) -> str:
    lines = []
    for entry in recent:
        at = parse_timestamp(entry["at"], timezone.utc)
        when = at.astimezone(config.timezone).strftime("%a %H:%M")
        lines.append(f"- {when}: {entry.get('text', '')}")
    return "\n".join(lines)


def _age(at: str, now: datetime) -> str:
    try:
        then = datetime.fromisoformat(at)
    except ValueError:
        return "unknown age"
    if then.tzinfo is None:
        then = then.replace(tzinfo=now.tzinfo)
    minutes = int((now - then).total_seconds() // 60)
    if minutes < 1:
        return "just now"
    if minutes < 60:
        return f"{minutes}m ago"
    if minutes < 48 * 60:
        return f"{minutes // 60}h ago"
    return f"{minutes // (24 * 60)}d ago"


def _read_triggers(workspace: Path) -> tuple[list[str], list[str]]:
    trigger_lines: list[str] = []
    files: list[str] = []
    triggers_dir = workspace / "triggers"
    for path in sorted(triggers_dir.glob("*.json")):
        try:
            item = json.loads(path.read_text())
        except (OSError, UnicodeError, json.JSONDecodeError):
            logger.warning("unreadable trigger %s", path.name)
            continue
        text = item.get("text") if isinstance(item, dict) else None
        if not isinstance(text, str) or not text.strip():
            logger.warning("trigger %s has no text", path.name)
            continue
        source = item.get("source") if isinstance(item.get("source"), str) else path.stem
        kind = item.get("kind")
        kind = kind if isinstance(kind, str) and kind in ("alert", "occasion", "new") else "alert"
        trigger_lines.append(f"{source} ({kind}): {text.strip()}")
        files.append(path.name)

    return trigger_lines, files


def _run_heartbeat(
    job: CronJob,
    config: Config,
    resolve_provider: Callable[[ModelConfig], object],
    workspace: Path,
    state_dir: Path,
    recent: list[dict] | None = None,
    search_provider: SearchProvider | None = None,
    attachments: list[Path] | None = None,
) -> tuple[str, TokenUsage, str | None, dict[str, str]]:
    """Collect triggers and readings, then run an agent turn only for triggers.
    Returns (text, usage, skip_reason, trigger_snapshots)."""
    trigger_lines, files = _read_triggers(workspace)
    if not trigger_lines:
        logger.info("heartbeat: clean")
        return "", TokenUsage(), "clean", {}

    readings: list[str] = []
    now = datetime.now(config.timezone)
    for path in sorted((workspace / "readings").glob("*.jsonl")):
        try:
            raw = path.read_text().rstrip("\n").rsplit("\n", 1)[-1]
            item = json.loads(raw)
        except (OSError, UnicodeError, json.JSONDecodeError):
            logger.warning("unreadable reading %s", path.name)
            continue
        summary = item.get("summary") if isinstance(item, dict) else None
        if not isinstance(summary, str) or not summary.strip():
            logger.warning("reading %s has no summary", path.name)
            continue
        readings.append(f"{path.stem} ({_age(str(item.get('at', '')), now)}): {summary.strip()}")

    logger.info("heartbeat: attention (%s)", "; ".join(trigger_lines))
    trigger_snapshots = _snapshot_triggers(workspace, files)

    # The same symlink and case check the bootstrap applies to every
    # always-trusted file.
    heartbeat_read = read_and_check_trust("HEARTBEAT.md", workspace)
    if heartbeat_read is None:
        heartbeat_content = ""
    elif not heartbeat_read.trusted:
        logger.warning("HEARTBEAT.md failed trust check (symlink or case mismatch), ignoring")
        heartbeat_content = ""
    else:
        heartbeat_content = strip_html_comments(heartbeat_read.content).strip()

    sections = [job.prompt]
    sections.append("Triggers:\n" + "\n".join(
        ingest(f"- {t}", label="heartbeat trigger") for t in trigger_lines
    ))
    if readings:
        sections.append("Latest readings:\n" + ingest(
            "\n".join(f"- {r}" for r in readings), label="heartbeat readings",
        ))
    if heartbeat_content:
        sections.append(f"Standing instructions (HEARTBEAT.md):\n{heartbeat_content}")
    if recent:
        sections.append("Sent by the heartbeat recently:\n" + _format_recent(recent, config))

    text, usage = _run_agent(
        job, config, resolve_provider, workspace, state_dir,
        search_provider=search_provider,
        prompt="\n\n".join(sections),
        attachments=attachments,
    )
    logger.info("heartbeat answered %s", _describe_answer(text))
    return text, usage, None, trigger_snapshots


def _describe_answer(text: str) -> str:
    if _is_no_reply(text):
        return "NO_REPLY"
    return f"{len(text)} chars"


class MainSessionLock:
    """Use main_session_lock() so reentrant callers share one instance."""

    def __init__(self, state_dir: Path) -> None:
        self._lock = threading.RLock()
        self._path = state_dir / "main-session.lock"
        self._depth = 0
        self._fd: int | None = None

    def acquire(self, blocking: bool = True) -> bool:
        if not self._lock.acquire(blocking=blocking):
            return False
        try:
            if self._depth == 0:
                fd = os.open(self._path, os.O_CREAT | os.O_RDWR, 0o600)
                try:
                    flags = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
                    fcntl.flock(fd, flags)
                except BlockingIOError:
                    os.close(fd)
                    if blocking:
                        raise
                    self._lock.release()
                    return False
                except BaseException:
                    os.close(fd)
                    raise
                self._fd = fd
            self._depth += 1
            return True
        except BaseException:
            self._lock.release()
            raise

    def release(self) -> None:
        self._depth -= 1
        try:
            if self._depth == 0:
                fd = self._fd
                self._fd = None
                assert fd is not None
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)
        finally:
            self._lock.release()

    def __enter__(self) -> MainSessionLock:
        self.acquire()
        return self

    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> None:
        self.release()


_main_session_locks: dict[Path, MainSessionLock] = {}
_main_session_locks_guard = threading.Lock()


def main_session_lock(state_dir: Path) -> MainSessionLock:
    """Share one reentrant file lock per resolved state directory."""
    state_dir = state_dir.resolve()
    with _main_session_locks_guard:
        lock = _main_session_locks.get(state_dir)
        if lock is None:
            lock = MainSessionLock(state_dir)
            _main_session_locks[state_dir] = lock
        return lock


def _retire_main_session(
    store: SessionStore, channel_id: str, expected_session_id: str,
) -> Literal["rotated", "superseded"]:
    """Replace the expected active session atomically, under the main-session lock."""
    store.begin()
    try:
        active = store.get_or_create_main_session(channel_id)
        if active.id != expected_session_id:
            store.rollback()
            return "superseded"
        store.deactivate_session(active.id)
        store.get_or_create_main_session(channel_id)
        store.commit()
    except Exception:
        store.rollback()
        raise
    return "rotated"


def _run_agent(
    job: CronJob,
    config: Config,
    resolve_provider: Callable[[ModelConfig], object],
    workspace: Path,
    state_dir: Path,
    search_provider: SearchProvider | None = None,
    prompt: str | None = None,
    attachments: list[Path] | None = None,
) -> tuple[str, TokenUsage]:
    """One ephemeral tool-capable AgentLoop turn.

    Nothing is persisted: db_path=None keeps SessionStore untouched and the
    in-memory history dies with the turn. Ask-level tools are not offered
    without a human, except shell_exec limited to pre-approved commands.
    The loop's existing budgets (tool calls, LLM round-trips, inactivity
    timeout) bound the turn.

    `prompt` overrides the job's own; the heartbeat assembles its prompt
    from the collected triggers and readings.
    """
    from faffmonkey.runtime.bootstrap import load_bootstrap
    from faffmonkey.runtime.loop import AgentLoop
    from faffmonkey.runtime.tools import ToolRegistry
    from faffmonkey.seams.channel_noop import NoopChannel

    # The loop resolves the conversation route; cron picks its own slot, so
    # it is passed in rather than routed for.
    slot = job.model or config.routing.get("cron_default", "main")

    registry = ToolRegistry(
        workspace=workspace,
        permissions=config.tool_permissions,
        shell_preapproved=config.shell_preapproved,
        can_request_approval=False,
        tz=str(config.timezone),
        search_provider=search_provider,
        state_dir=state_dir,
        memory_limits=config.memory.limits,
        resolve_provider=resolve_provider,
        config=config,
    )
    bootstrap = load_bootstrap(
        workspace, config, mode="full",
        tools=registry.offered(),
    )
    loop = AgentLoop(
        resolve_provider=resolve_provider,
        config=config,
        channel=NoopChannel(),
        system_prompt=bootstrap.text,
        reminder=bootstrap.reminder,
        tool_registry=registry,
        workspace=workspace,
        allow_overflow=True,
        state_dir=state_dir,
        conversation_slot=slot,
        config_readonly=True,
    )
    cleaned = _clean_cron_prompt(prompt if prompt is not None else (job.prompt or ""), job.id)
    if cleaned is None:
        raise RuntimeError(f"cron job {job.id!r} prompt blocked by injection scan")
    text = loop.handle_message(cleaned)
    if loop.last_response_empty:
        raise RuntimeError("empty response after retries")

    if _is_stale_ack(text):
        logger.info("stale ack detected for job %s (agent session), re-prompting", job.id)
        text = loop.handle_message(
            "Please provide the actual result, not just an acknowledgement."
        )
        if loop.last_response_empty:
            raise RuntimeError("empty response after retries")

    if attachments is not None:
        attachments.extend(loop._turn_attachments)
    return text, loop.usage_total


def _run_none(
    job: CronJob,
    workspace: Path,
    tz: str,
    state_dir: Path | None = None,
    attachments: list[Path] | None = None,
    max_attachment_mib: int = DEFAULT_MAX_ATTACHMENT_MIB,
) -> tuple[str, TokenUsage]:
    """Run a skill with no LLM. Raises on skill failure, so a watchdog that
    exits 1 is logged as a failure and its stderr is not delivered as the
    answer.
    """
    from faffmonkey.runtime.skills import invoke as skill_invoke, _MAX_SKILL_TIMEOUT
    output, files, is_error = run_with_timeout(
        lambda: skill_invoke(
            workspace, job.skill, "run", tz=tz, state_dir=state_dir,
            max_attachment_mib=max_attachment_mib,
        ),
        _MAX_SKILL_TIMEOUT,
        f"skill {job.skill}",
    )
    if is_error:
        raise SkillFailed(f"skill {job.skill!r} failed: {output.strip()[:500]}")
    if attachments is not None:
        attachments.extend(files)
    return output, TokenUsage()


def _morning_has_nothing_to_report(workspace: Path) -> bool:
    config_path = workspace / "skills-data" / "morning-routine" / "config.json"
    try:
        config = json.loads(config_path.read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False
    if not isinstance(config, dict) or config.get("skills") != []:
        return False
    with _locked_queue(workspace) as (queue, queue_path):
        if queue is None:
            return not queue_path.exists()
        if not isinstance(queue, list) or not all(isinstance(item, dict) for item in queue):
            return False
        _promote_simmering(queue)
        return not any(
            item.get("status") == "pending" and item.get("priority") != "simmering"
            for item in queue
        )


# -- main scheduler --

def _hash_file(path: Path) -> str | None:
    try:
        data = path.read_bytes()
    except (OSError, FileNotFoundError):
        return None
    return hashlib.sha256(data).hexdigest()


def _diff_jobs(
    old: list[CronJob], new: list[CronJob],
) -> tuple[list[CronJob], list[CronJob], list[tuple[CronJob, CronJob]]]:
    old_by_id = {j.id: j for j in old}
    new_by_id = {j.id: j for j in new}

    added = [new_by_id[jid] for jid in new_by_id if jid not in old_by_id]
    removed = [old_by_id[jid] for jid in old_by_id if jid not in new_by_id]
    changed = []
    for jid in old_by_id:
        if jid in new_by_id and old_by_id[jid] != new_by_id[jid]:
            changed.append((old_by_id[jid], new_by_id[jid]))

    return added, removed, changed


def _describe_schedule(job: CronJob) -> str:
    if job.at:
        return f"at {job.at}"
    if job.schedule:
        return f"schedule {job.schedule}"
    return "no schedule"


def _build_change_summary(
    added: list[CronJob],
    removed: list[CronJob],
    changed: list[tuple[CronJob, CronJob]],
) -> str:
    parts: list[str] = []
    for j in added:
        parts.append(f"added '{j.id}' ({_describe_schedule(j)})")
    for j in removed:
        parts.append(f"removed '{j.id}'")
    for old_j, new_j in changed:
        details: list[str] = []
        if old_j.schedule != new_j.schedule:
            details.append(f"schedule: {old_j.schedule} → {new_j.schedule}")
        if old_j.at != new_j.at:
            details.append(f"at: {old_j.at} → {new_j.at}")
        if old_j.enabled != new_j.enabled:
            details.append(f"enabled: {old_j.enabled} → {new_j.enabled}")
        if old_j.prompt != new_j.prompt:
            details.append("prompt changed")
        if old_j.skill != new_j.skill:
            details.append(f"skill: {old_j.skill} → {new_j.skill}")
        if old_j.session != new_j.session:
            details.append(f"session: {old_j.session} → {new_j.session}")
        if old_j.deliver_mode != new_j.deliver_mode:
            details.append(f"deliver_mode: {old_j.deliver_mode} → {new_j.deliver_mode}")
        if old_j.deliver_channel != new_j.deliver_channel:
            details.append(f"deliver_channel: {old_j.deliver_channel} → {new_j.deliver_channel}")
        detail_str = ", ".join(details) if details else "config changed"
        parts.append(f"changed '{new_j.id}' ({detail_str})")
    return "Cron jobs modified: " + ", ".join(parts)


@dataclass
class Scheduler:
    config: Config
    workspace: Path
    state_dir: Path
    resolve_provider: Callable[[ModelConfig], object]
    channels: dict[str, Channel]
    search_provider: SearchProvider | None = None
    # False for a manual `faff cron run`: that builds a fresh Scheduler
    # holding only the one job it was asked about, so saving state would
    # write a cron-state.json containing that job alone and wipe every
    # other job's last-fire time and backoff. A debugging command must not
    # mutate the thing being debugged.
    persist_state: bool = True
    # False for a manual `faff cron run`, which has no channels: the output
    # is returned on the RunLog for the operator to read instead of being
    # recorded as a failed delivery to a channel that only exists in
    # `faff run`.
    deliver_output: bool = True
    _backoff: dict[str, BackoffState] = field(default_factory=dict)
    # Delivery retries reuse the composed message within this process.
    _pending_deliveries: dict[str, _PendingDelivery] = field(default_factory=dict)
    _failure_streaks: dict[str, _FailureStreak] = field(default_factory=dict)
    _last_fire: dict[str, datetime] = field(default_factory=dict)
    _catch_up: dict[str, _CatchUp] = field(default_factory=dict)
    _missed_fire: dict[str, datetime] = field(default_factory=dict)
    # None suspends missed-fire tracking; a timestamp starts a new enabled period.
    _missed_fire_since: dict[str, datetime | None] = field(default_factory=dict)
    _expected_fire: dict[str, _ExpectedFire] = field(default_factory=dict)
    _rejected_jobs: list[str] = field(default_factory=list)
    _rollover_pending: bool = False
    _rollover_settled_through: str | None = None
    _rollover_backup: str | None = None
    _rollover_warned_on: dict[str, date] = field(default_factory=dict)
    # Per job, the last few delivered messages: what a heartbeat wake is
    # told it already said.
    _recent: dict[str, list[dict]] = field(default_factory=dict)
    _running: bool = False
    _stop_event: threading.Event = field(default_factory=threading.Event)
    _run_lock: threading.Lock = field(default_factory=threading.Lock)
    _jobs_hash: str | None = field(default=None, init=False, repr=False)
    _jobs_snapshot: list[CronJob] = field(default_factory=list, init=False, repr=False)
    _last_channel: str | None = field(default=None, init=False, repr=False)

    def _get_backoff(self, job_id: str) -> BackoffState:
        if job_id not in self._backoff:
            self._backoff[job_id] = BackoffState()
        return self._backoff[job_id]

    @property
    def _state_path(self) -> Path:
        return self.state_dir / "cron-state.json"

    def prepare(self) -> None:
        """Restore state so a restart neither re-runs a job that fired in the
        current minute nor clears a job's backoff against a dead provider.
        Persist the first rollover's starting cursor.
        """
        try:
            raw = json.loads(self._state_path.read_text())
        except FileNotFoundError:
            raw = {}
        except (json.JSONDecodeError, OSError) as e:
            logger.warning("ignoring unreadable cron state: %s", e)
            raw = {}
        if not isinstance(raw, dict):
            raw = {}
        now_utc = datetime.now(timezone.utc)
        last_channel = raw.get("last_channel")
        if isinstance(last_channel, str) and _SAFE_NAME_RE.match(last_channel):
            self._last_channel = last_channel
        rejections = raw.get("rejected_jobs")
        if isinstance(rejections, list) and all(isinstance(r, str) for r in rejections):
            self._rejected_jobs = rejections
        for job_id, entry in (raw.get("jobs") or {}).items():
            if not isinstance(entry, dict):
                continue
            health = entry.get("failure_streak")
            if isinstance(health, dict):
                count = health.get("count")
                first = parse_timestamp(health.get("first_failure"), timezone.utc)
                last_alert = parse_timestamp(health.get("last_alert"), timezone.utc)
                if isinstance(count, int) and not isinstance(count, bool) and count > 0 and first is not None:
                    self._failure_streaks[job_id] = _FailureStreak(count, first, last_alert)
            if job_id == "rollover":
                self._rollover_pending = entry.get("pending") is True
                through = entry.get("settled_through")
                if isinstance(through, str) and parse_timestamp(through, timezone.utc) is not None:
                    self._rollover_settled_through = through
                backup = entry.get("backup")
                if isinstance(backup, str) and MEMORY_BACKUP_PATTERN.fullmatch(backup):
                    self._rollover_backup = backup
                warned_on = entry.get("warned_on")
                if isinstance(warned_on, dict):
                    for filename, stamp in warned_on.items():
                        if filename not in self.config.memory.limits or not isinstance(stamp, str):
                            continue
                        try:
                            warned_date = date.fromisoformat(stamp)
                        except ValueError:
                            continue
                        if warned_date.isoformat() == stamp:
                            self._rollover_warned_on[filename] = warned_date
            last = parse_timestamp(str(entry.get("last_fire", "")), timezone.utc)
            if last is not None:
                self._last_fire[job_id] = last
                if isinstance(entry.get("catch_up_error"), str):
                    self._catch_up[job_id] = _CatchUp(entry["catch_up_error"], entry.get("catch_up_retry") is not False)
            missed = parse_timestamp(str(entry.get("missed_fire", "")), timezone.utc)
            if missed is not None:
                self._missed_fire[job_id] = missed
            if "missed_fire_since" in entry:
                since = parse_timestamp(str(entry["missed_fire_since"]), timezone.utc)
                if entry["missed_fire_since"] is None or since is not None:
                    self._missed_fire_since[job_id] = since
            recent = entry.get("recent")
            if isinstance(recent, list):
                self._recent[job_id] = _filter_recent_deliveries([
                    r for r in recent
                    if isinstance(r, dict)
                    and isinstance(r.get("at"), str) and isinstance(r.get("text"), str)
                ])[-RECENT_DELIVERIES_KEEP:]
            failures = entry.get("failure_count", 0)
            if not isinstance(failures, int) or failures <= 0:
                continue
            state = self._get_backoff(job_id)
            state.failure_count = failures
            retry_at = parse_timestamp(str(entry.get("next_retry_at", "")), timezone.utc)
            if retry_at is None:
                continue
            state.next_retry_at = retry_at
            state.next_retry_after = time.monotonic() + max(
                0.0, (retry_at - now_utc).total_seconds(),
            )

        if self._rollover_settled_through is not None:
            return
        store = SessionStore(self.state_dir / "sessions.db")
        try:
            live = store.get_or_create_main_session(MAIN_SESSION_KEY)
            messages = store.get_history(live.id, include_compacted=True)
        finally:
            store.close()
        cursor = datetime.now(timezone.utc)
        if messages:
            # Session queries exclude the cursor itself, so include the first message.
            cursor = datetime.fromisoformat(messages[0].timestamp) - timedelta(microseconds=1)
        self._rollover_settled_through = cursor.isoformat()
        self._save_state()

    def _save_state(self) -> None:
        if not self.persist_state:
            return
        jobs: dict[str, dict] = {}
        for job_id, last in self._last_fire.items():
            jobs.setdefault(job_id, {})["last_fire"] = (
                last.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
            )
        for job_id, missed in self._missed_fire.items():
            jobs.setdefault(job_id, {})["missed_fire"] = (
                missed.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
            )
        for job_id, owed in self._catch_up.items():
            jobs.setdefault(job_id, {}).update(catch_up_error=owed.error, catch_up_retry=owed.retry)
        for job_id, since in self._missed_fire_since.items():
            jobs.setdefault(job_id, {})["missed_fire_since"] = (
                since.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
                if since is not None else None
            )
        for job_id, state in self._backoff.items():
            if state.failure_count == 0:
                continue
            entry = jobs.setdefault(job_id, {})
            entry["failure_count"] = state.failure_count
            if state.next_retry_at is not None:
                entry["next_retry_at"] = (
                    state.next_retry_at.isoformat(timespec="seconds").replace("+00:00", "Z")
                )
        if self._rollover_pending:
            jobs.setdefault("rollover", {})["pending"] = True
        if self._rollover_settled_through is not None:
            jobs.setdefault("rollover", {})["settled_through"] = self._rollover_settled_through
        if self._rollover_backup is not None:
            jobs.setdefault("rollover", {})["backup"] = self._rollover_backup
        if self._rollover_warned_on:
            jobs.setdefault("rollover", {})["warned_on"] = {
                filename: stamp.isoformat() for filename, stamp in self._rollover_warned_on.items()
            }
        for job_id, streak in self._failure_streaks.items():
            jobs.setdefault(job_id, {})["failure_streak"] = {
                "count": streak.count,
                "first_failure": streak.first_failure.isoformat(),
                "last_alert": streak.last_alert.isoformat() if streak.last_alert is not None else None,
            }
        for job_id, entries in self._recent.items():
            kept = _filter_recent_deliveries(entries)
            if kept:
                jobs.setdefault(job_id, {})["recent"] = kept
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            tmp = self._state_path.with_suffix(".json.tmp")
            state: dict = {"jobs": jobs, "rejected_jobs": self._rejected_jobs}
            if self._last_channel is not None:
                state["last_channel"] = self._last_channel
            tmp.write_text(json.dumps(state, indent=2) + "\n")
            os.replace(tmp, self._state_path)
        except OSError as e:
            logger.warning("failed to persist cron state: %s", e)

    def _check_jobs_changed(self) -> None:
        jobs_path = self.workspace / "config" / "jobs.json"
        new_hash = _hash_file(jobs_path)
        if new_hash == self._jobs_hash:
            return
        new_jobs = load_jobs(self.workspace, on_failure=self.config.on_failure)
        if self._jobs_hash is None:
            self._jobs_hash = new_hash
            self._jobs_snapshot = new_jobs
            return
        self._jobs_hash = new_hash
        added, removed, changed = _diff_jobs(self._jobs_snapshot, new_jobs)
        self._jobs_snapshot = new_jobs
        if not added and not removed and not changed:
            return
        summary = _build_change_summary(added, removed, changed)
        logger.info("jobs.json changed: %s", summary)
        from faffmonkey.runtime.redaction import redact
        for channel in self.channels.values():
            try:
                channel.send(OutboundMessage(text=redact(summary)))
            except Exception:
                logger.exception("failed to notify channel of jobs.json change")

    def _record_in_conversation(self, job: CronJob, delivered: str) -> None:
        """Persist a delivered message for the next conversation turn.

        session=main has already written the exchange to the store;
        every other mode records the delivered message here.
        """
        if job.session != "main":
            try:
                _record_delivery(
                    self.state_dir, MAIN_SESSION_KEY, job.id, delivered, job.prompt,
                )
            except sqlite3.Error:
                logger.exception(
                    "job %s delivered but could not be recorded in the"
                    " conversation, so a reply will have no context", job.id,
                )

    def _remember_delivery(self, job_id: str, text: str) -> None:
        entries = self._recent.setdefault(job_id, [])
        entries.append({"at": utc_now_iso(), "text": text[:RECENT_DELIVERY_CHARS]})
        del entries[:-RECENT_DELIVERIES_KEEP]
        self._save_state()

    def note_activity(self, channel: str) -> None:
        """Remember where the user last spoke, for deliver.channel "last"."""
        if channel != self._last_channel:
            self._last_channel = channel
            self._save_state()

    def _resolve_deliver_channel(self, job: CronJob) -> str | None:
        if job.deliver_channel != LAST_CHANNEL:
            return job.deliver_channel
        if self._last_channel in self.channels:
            return self._last_channel
        # Nothing said since the last restart that persisted it, or that
        # channel is not running: the first channel that is.
        return next(iter(sorted(self.channels)), None)

    def _drop_one_shot(self, job: CronJob) -> None:
        """Delete a fired one-shot without announcing it as a user edit.

        _delete_job changes jobs.json, so the hash and snapshot are updated
        here too; otherwise the next _check_jobs_changed would diff against
        a stale snapshot and announce the job as removed by a human.
        """
        if not _delete_job(
            self.workspace, job.id, expected=job, on_failure=self.config.on_failure,
        ):
            return
        jobs_path = self.workspace / "config" / "jobs.json"
        self._jobs_hash = _hash_file(jobs_path)
        self._jobs_snapshot = [j for j in self._jobs_snapshot if j.id != job.id]

    def run_job(self, job: CronJob, delete_one_shot: bool = True) -> RunLog:
        with self._run_lock:
            return self._run_job_locked(job, delete_one_shot=delete_one_shot)

    def _run_job_locked(self, job: CronJob, delete_one_shot: bool = True) -> RunLog:
        start = time.monotonic()
        now_str = utc_now_iso()
        backoff = self._get_backoff(job.id)
        one_shot = job.at is not None and delete_one_shot
        keep_delivery = delete_one_shot and job.context != "heartbeat"
        pending = self._pending_deliveries.get(job.id) if keep_delivery else None
        attachments: list[Path] = []
        trigger_snapshots: dict[str, str] = {}

        if job.context == "morning" and pending is None and _morning_has_nothing_to_report(self.workspace):
            backoff.record_success()
            self._save_state()
            run_log = RunLog(
                timestamp=now_str, job_id=job.id,
                status="skipped", duration_ms=int((time.monotonic() - start) * 1000),
                error="nothing to report",
            )
            _log_run(self.state_dir, run_log)
            return run_log

        needs_provider = job.session in ("isolated", "main", "agent") or job.context == "heartbeat"
        if needs_provider and pending is None:
            try:
                model_config = self.config.resolve_model("cron_default", override=job.model)
            except ConfigError as e:
                # A job naming a model or slot that does not resolve fails on
                # its own; raising out of run_job would kill the tick for every
                # job listed after it.
                logger.error("job %s names an unusable model: %s", job.id, e)
                backoff.record_failure()
                self._save_state()
                run_log = RunLog(
                    timestamp=now_str, job_id=job.id,
                    status="error", error=f"unusable model: {e}",
                )
                _log_run(self.state_dir, run_log)
                return run_log
            if not self.config.fallback_models and not provider_preflight(model_config.base_url):
                # Logging and backing off matter more here than anywhere
                # else: without them a dead provider leaves no run log, no
                # backoff, and every operator surface reporting nothing
                # wrong while cron has stopped entirely.
                backoff.record_failure()
                self._save_state()
                run_log = RunLog(
                    timestamp=now_str, job_id=job.id,
                    status="skipped", error="preflight failed",
                )
                _log_run(self.state_dir, run_log)
                return run_log

        try:
            execution_job = job
            if pending is None and job.context == "morning" and needs_provider:
                trigger_lines, files = _read_triggers(self.workspace)
                if trigger_lines:
                    trigger_snapshots = _snapshot_triggers(self.workspace, files)
                    execution_job = dataclasses.replace(
                        job, prompt=(job.prompt or "") + "\n\nTriggers:\n" + "\n".join(
                            ingest(f"- {t}", label="heartbeat trigger") for t in trigger_lines
                        ),
                    )
            if pending is not None:
                text, usage = pending.text, TokenUsage()
            elif job.context == "heartbeat":
                text, usage, skip_reason, trigger_snapshots = _run_heartbeat(
                    job, self.config, self.resolve_provider,
                    self.workspace, self.state_dir,
                    recent=_filter_recent_deliveries(self._recent.get(job.id, [])),
                    search_provider=self.search_provider,
                    attachments=attachments,
                )
                if skip_reason:
                    duration = int((time.monotonic() - start) * 1000)
                    # A clean tick is the normal case several times an hour;
                    # a row for each would bury the wakes in the history.
                    return RunLog(
                        timestamp=now_str, job_id=job.id,
                        status="skipped", duration_ms=duration,
                        error=skip_reason,
                    )
            elif job.session == "isolated":
                text, usage = _run_isolated(
                    execution_job, self.config, self.resolve_provider,
                    self.workspace,
                )
            elif job.session == "main":
                with main_session_lock(self.state_dir):
                    text, usage = _run_main(
                        execution_job, self.config, self.resolve_provider,
                        self.workspace, self.state_dir,
                    )
            elif job.session == "none":
                text, usage = _run_none(
                    job, self.workspace, state_dir=self.state_dir, attachments=attachments,
                    max_attachment_mib=self.config.max_attachment_mib,
                    tz=str(self.config.timezone),
                )
            elif job.session == "agent":
                text, usage = _run_agent(
                    execution_job, self.config, self.resolve_provider,
                    self.workspace, self.state_dir,
                    search_provider=self.search_provider,
                    attachments=attachments,
                )
            else:
                raise ValueError(f"unknown session mode: {job.session}")
        except Exception as e:
            duration = int((time.monotonic() - start) * 1000)
            backoff.record_failure()
            self._save_state()
            # A one-shot is NOT deleted here. cron-manager documents that
            # one-shots retry with backoff and are deleted only on success,
            # and a reminder destroyed by a single provider hiccup is the
            # worst failure this scheduler can have.
            run_log = RunLog(
                timestamp=now_str, job_id=job.id,
                status="error", duration_ms=duration,
                error=str(e),
            )
            _log_run(self.state_dir, run_log)
            return run_log

        duration = int((time.monotonic() - start) * 1000)

        if not text.strip() or (job.require_reply and _is_no_reply(text)):
            backoff.record_failure()
            self._save_state()
            run_log = RunLog(
                timestamp=now_str, job_id=job.id,
                status="error", duration_ms=duration,
                tokens=dataclasses.asdict(usage),
                error="NO_REPLY from job requiring a reply" if text.strip() else "empty response after retries",
            )
            _log_run(self.state_dir, run_log)
            return run_log

        send_error: str | None = None

        wants_delivery = (
            job.deliver_mode == "announce"
            and not _is_no_reply(text)
            and self.deliver_output
        )
        target = self._resolve_deliver_channel(job)
        if wants_delivery and not target:
            logger.error(
                "job %s is deliver_mode=announce with no deliver.channel, "
                "so its output goes nowhere", job.id,
            )
        elif wants_delivery and target not in self.channels:
            logger.error(
                "job %s cannot deliver: channel %r is not configured or "
                "failed to start (available: %s)",
                job.id, target, sorted(self.channels) or "none",
            )
        should_deliver = (
            wants_delivery
            and target
            and target in self.channels
        )
        if should_deliver:
            from faffmonkey.runtime.ingest import flag_response
            from faffmonkey.runtime.redaction import redact
            if pending is None:
                text, scan_hit = flag_response(text, f"<cron:{job.id}>", "cron response")
                if scan_hit is not None:
                    logger.warning("cron response flagged for job %s: %s", job.id, scan_hit)
                delivered = redact(text)
                delivery = _PendingDelivery(
                    job=job,
                    text=delivered,
                    remaining=OutboundMessage(text=delivered, attachments=attachments),
                    trigger_snapshots=trigger_snapshots,
                )
            else:
                delivery = pending
                delivered = delivery.text
            # Guard the send: an exception escaping here would leave the
            # jobs behind this one unrun, the one-shot in place to re-run
            # next tick, and no run log.
            try:
                self.channels[target].send(delivery.remaining)
            except Exception as e:
                logger.exception("job %s failed to deliver to %s", job.id, target)
                send_error = f"delivery to {target!r} failed: {e}"
                if keep_delivery:
                    self._pending_deliveries[job.id] = delivery
            else:
                if job.context == "morning":
                    _consume_triggers(self.workspace, delivery.trigger_snapshots)
                self._record_in_conversation(job, delivered)
                self._remember_delivery(job.id, delivered)

        # An announce job that produced output but could not deliver it has
        # not succeeded; recording it green hides an undelivered briefing.
        undelivered = wants_delivery and not should_deliver
        # A missing or unconfigured channel is a configuration error, not a
        # flaky network, and no amount of retrying will fix it; retrying would
        # run the model again on every attempt and never drop the one-shot.
        permanent = undelivered
        if undelivered:
            send_error = f"could not deliver to channel {target!r}"

        if job.context == "heartbeat" and self.deliver_output and (send_error is None or permanent):
            _consume_triggers(self.workspace, trigger_snapshots)

        if send_error is None or permanent:
            self._pending_deliveries.pop(job.id, None)
            if one_shot:
                self._drop_one_shot(job)

        if send_error is not None and not permanent:
            backoff.record_failure()
        else:
            backoff.record_success()
        self._save_state()
        run_log = RunLog(
            timestamp=now_str, job_id=job.id,
            status="error" if send_error is not None else "success",
            duration_ms=duration,
            tokens=dataclasses.asdict(usage),
            error=send_error,
            output=text,
        )
        _log_run(self.state_dir, run_log)
        return run_log

    def _run_rollover(self) -> RunLog:
        from faffmonkey.runtime.rollover import run_rollover

        def save_progress(through: str) -> None:
            self._rollover_settled_through = through
            self._save_state()

        with self._run_lock:
            start = time.monotonic()
            run = RunLog(timestamp=utc_now_iso(), job_id="rollover", status="success")
            backoff = self._get_backoff("rollover")
            try:
                if self._rollover_backup is None:
                    self._rollover_backup = datetime.now(timezone.utc).strftime("memory-%Y%m%dT%H%M%SZ")
                    self._save_state()
                model = self.config.resolve_model("memory")
                if not self.config.fallback_models and not provider_preflight(model.base_url):
                    run.status, run.error = "skipped", "preflight failed"
                else:
                    run_rollover(
                        self.config, self.resolve_provider, self.workspace, self.state_dir,
                        self._rollover_settled_through, save_progress, self._stop_event,
                        self.state_dir / "backups" / self._rollover_backup,
                        self._rollover_warned_on,
                    )
            except Exception as error:
                run.status, run.error = "error", str(error)
            if run.status == "success":
                self._rollover_pending = False
                self._rollover_backup = None
                backoff.record_success()
            else:
                backoff.record_failure()
            self._save_state()
            run.duration_ms = int((time.monotonic() - start) * 1000)
            _log_run(self.state_dir, run)
            return run

    def _check_failed_run(self, run: RunLog, policy: OnFailureConfig, now: datetime) -> None:
        # A skip other than a failed preflight neither ends nor extends a streak.
        if run.status == "skipped" and run.error != "preflight failed":
            return
        now = now.astimezone(timezone.utc)
        streak = self._failure_streaks.get(run.job_id)
        text = None
        if run.status == "success":
            if streak is None:
                return
            if policy.alert_after and streak.last_alert is not None:
                text = f"{run.job_id} working again after {streak.count} failed runs"
        else:
            if streak is None:
                streak = _FailureStreak(0, now)
                self._failure_streaks[run.job_id] = streak
            streak.count += 1
            if policy.alert_after:
                if streak.last_alert is None and streak.count >= policy.alert_after:
                    text = f"{run.job_id} failed: {run.error}"
                elif streak.last_alert is not None and policy.remind_every_hours and (
                    (now - streak.last_alert).total_seconds() >= policy.remind_every_hours * 3600
                ):
                    first = streak.first_failure.astimezone(self.config.timezone).strftime("%Y-%m-%d")
                    text = (
                        f"{run.job_id} still failing: {streak.count} runs since {first}: {run.error}"
                    )
        if text is not None:
            write_trigger(self.workspace, f"job-{run.job_id}", "cron", text)
            streak.last_alert = now
        if run.status == "success":
            del self._failure_streaks[run.job_id]
        self._save_state()

    def _check_missed_fire(
        self, job_id: str, schedule: str, fields: dict[str, set[int]], now: datetime,
        catch_up_minutes: int | None = None,
    ) -> None:
        last = self._last_fire.get(job_id)
        if last is None or self._get_backoff(job_id).failure_count != 0:
            return
        last = last.astimezone(timezone.utc)
        since = max(last, self._missed_fire_since.get(job_id) or last)
        expected = self._expected_fire.get(job_id)
        if expected is None or expected.schedule != schedule or expected.since != since:
            try:
                at = next_fire_time(fields, since, self.config.timezone).astimezone(timezone.utc)
            except ValueError:
                at = None
            expected = _ExpectedFire(schedule, since, at)
            self._expected_fire[job_id] = expected
        cutoff = now.astimezone(timezone.utc) - (
            timedelta(minutes=catch_up_minutes) if catch_up_minutes is not None else CATCHUP_WINDOW
        )
        if (expected.at is None or expected.at > cutoff
                or (catch_up_minutes is None and expected.at == cutoff)
                or self._missed_fire.get(job_id) == expected.at):
            return
        local = expected.at.astimezone(self.config.timezone).strftime("%Y-%m-%d %H:%M")
        write_trigger(
            self.workspace, f"job-{job_id}", "cron",
            f"{job_id} missed its run at {local}; faff was not running or a tick stalled",
        )
        self._missed_fire[job_id] = expected.at
        self._save_state()

    def tick(self, now: datetime | None = None) -> list[RunLog]:
        if now is None:
            now = datetime.now(self.config.timezone)

        self._check_jobs_changed()
        rejections: list[str] = []
        jobs = load_jobs(self.workspace, rejections, self.config.on_failure)
        self._pending_deliveries = {
            job_id: pending for job_id, pending in self._pending_deliveries.items()
            if pending.job in jobs
        }
        if rejections != self._rejected_jobs:
            if rejections:
                write_trigger(self.workspace, "jobs-rejected", "cron", "\n".join(rejections))
            self._rejected_jobs = rejections
            self._save_state()
        results: list[RunLog] = []

        for job in jobs:
            # A tick that started before shutdown must not keep spending
            # tokens on the jobs behind it: stop_and_wait only proves the
            # run lock is free, which is also true between two jobs.
            if self._stop_event.is_set():
                logger.info("tick interrupted by shutdown")
                break

            if not job.enabled:
                if job.id not in self._missed_fire_since or self._missed_fire_since[job.id] is not None:
                    self._missed_fire_since[job.id] = None
                    self._save_state()
                continue

            if job.id in self._missed_fire_since and self._missed_fire_since[job.id] is None:
                self._missed_fire_since[job.id] = now.astimezone(timezone.utc)
                self._save_state()

            backoff = self._get_backoff(job.id)
            pending = job.id in self._pending_deliveries
            window = timedelta(minutes=job.catch_up_minutes) if job.catch_up_minutes else CATCHUP_WINDOW
            retrying = job.catch_up_minutes is not None and job.id in self._catch_up
            if retrying and now.astimezone(timezone.utc) >= self._last_fire[job.id] + window:
                run = RunLog(utc_now_iso(), job.id, "error", error=self._catch_up.pop(job.id).error)
                self._check_failed_run(run, job.on_failure, now)
                continue
            if retrying and not self._catch_up[job.id].retry:
                continue
            if pending and job.schedule is not None and not retrying:
                # Fires passed while a message waits must not become catch-up
                # runs or missed-run alerts once delivery recovers.
                self._last_fire[job.id] = now.astimezone(timezone.utc)
                self._save_state()
            if backoff.is_backed_off():
                continue

            if job.at is not None:
                fire_time = next_one_shot_time(job.at, self.config.timezone)
                if now < fire_time:
                    continue
            elif job.schedule is not None and not pending and not retrying:
                fields = parse_cron(job.schedule)
                if job.context != "heartbeat":
                    self._check_missed_fire(job.id, job.schedule, fields, now, job.catch_up_minutes)
                due = due_fire_time(
                    fields, now, self.config.timezone,
                    self._last_fire.get(job.id),
                    window,
                )
                if due is None or (job.catch_up_minutes is not None and due + window <= now.astimezone(timezone.utc)):
                    continue
                self._last_fire[job.id] = due
                if job.catch_up_minutes is not None:
                    self._catch_up[job.id] = _CatchUp("run interrupted")
                self._save_state()
            elif not pending and not retrying:
                continue
            run = self.run_job(job)
            if job.catch_up_minutes is not None and run.status != "success" and run.error != "nothing to report":
                self._catch_up[job.id] = _CatchUp(
                    run.error or "run failed", run.output is None or job.id in self._pending_deliveries,
                )
                self._save_state()
            else:
                if self._catch_up.pop(job.id, None) is not None:
                    self._last_fire[job.id] = now.astimezone(timezone.utc)
                self._check_failed_run(run, job.on_failure, now)
                self._save_state()
            results.append(run)

        if not self._stop_event.is_set() and not self._get_backoff("rollover").is_backed_off():
            hour, minute = map(int, self.config.memory.rollover_at.split(":"))
            schedule = f"{minute} {hour} * * *"
            fields = parse_cron(schedule)
            self._check_missed_fire("rollover", schedule, fields, now)
            due = due_fire_time(
                fields, now,
                self.config.timezone, self._last_fire.get("rollover"),
            )
            if due is not None:
                self._last_fire["rollover"] = due
                self._rollover_pending = True
                self._save_state()
            if self._rollover_pending:
                run = self._run_rollover()
                self._check_failed_run(run, self.config.on_failure, now)
                results.append(run)

        return results

    def start(self) -> None:
        self._running = True
        self._stop_event.clear()
        prune_cron_logs(self.state_dir, {j.id for j in load_jobs(self.workspace)})
        logger.info("cron scheduler started")
        while self._running:
            try:
                self.tick()
            except Exception:
                logger.exception("scheduler tick error")
            self._stop_event.wait(30)

    def stop(self) -> None:
        self._running = False
        self._stop_event.set()
        logger.info("cron scheduler stopped")

    def stop_and_wait(self, timeout: float = 30.0) -> bool:
        self.stop()
        acquired = self._run_lock.acquire(timeout=timeout)
        if acquired:
            self._run_lock.release()
        return acquired
