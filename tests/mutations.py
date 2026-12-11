"""Run source mutations and report which changes the behavioural tests detect.

Run:  .venv/bin/python tests/mutations.py            # every mutation
      .venv/bin/python tests/mutations.py -k compact # matching ones
      .venv/bin/python tests/mutations.py --list

A mutation whose `old` text is absent is an error, preventing source
changes from silently retiring a check.
Mutation runs exclude the anchor test, which checks the unmutated source.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PYTEST = ROOT / ".venv" / "bin" / "pytest"


@dataclass
class Mutation:
    name: str
    path: str
    old: str
    new: str
    why: str
    tests: str = field(default="tests/")


MUTATIONS: list[Mutation] = [
    # -- compaction and delivery integration --
    Mutation(
        name="compaction-disconnected",
        path="src/faffmonkey/runtime/loop.py",
        old="    def _maybe_compact(self) -> None:\n",
        new="    def _maybe_compact(self) -> None:\n        return\n",
        why="Compaction never runs; context grows until the provider refuses.",
    ),
    Mutation(
        name="cron-delivery-not-recorded",
        path="src/faffmonkey/runtime/scheduler.py",
        old='    from faffmonkey.runtime.session import SessionStore\n\n    with main_session_lock(state_dir):\n        store = SessionStore(state_dir / "sessions.db")',
        new='    from faffmonkey.runtime.session import SessionStore\n\n    return\n    with main_session_lock(state_dir):\n        store = SessionStore(state_dir / "sessions.db")',
        why="The agent has no record of the briefing it just sent you.",
    ),
    # -- seam contracts --
    Mutation(
        name="channel-missing-receive",
        path="contrib/channel_telegram.py",
        old="    def receive(self)",
        new="    def _receive_disabled(self)",
        why="TelegramChannel lacks receive(); faff run skips Telegram with a warning and never reads its messages.",
    ),
    # -- security boundaries --
    Mutation(
        name="workspace-containment-off",
        path="src/faffmonkey/runtime/tools.py",
        old='    workspace_resolved = workspace.resolve()\n    if not str(resolved).startswith(str(workspace_resolved) + "/") and resolved != workspace_resolved:\n        return None\n    return resolved',
        new="    return resolved",
        why="File tools could reach state/, where .env lives.",
    ),
    Mutation(
        name="redaction-off",
        path="src/faffmonkey/runtime/redaction.py",
        old="def redact(text: str) -> str:\n",
        new="def redact(text: str) -> str:\n    return text\n",
        why="API keys reach the channel in plain text.",
    ),
    Mutation(
        name="instruction-policy-missing",
        path="src/faffmonkey/runtime/bootstrap.py",
        old="        sections.append(INSTRUCTION_SOURCE_POLICY)",
        new="        pass",
        why="Nothing tells the agent which sources may instruct it.",
    ),
    Mutation(
        name="tool-summary-missing",
        path="src/faffmonkey/runtime/bootstrap.py",
        old="            sections.append(tool_text)",
        new="            pass",
        why="The model is never told what tools it has.",
    ),
    # -- cron correctness --
    Mutation(
        name="agent-mode-no-stale-ack",
        path="src/faffmonkey/runtime/scheduler.py",
        old='    if _is_stale_ack(text):\n        logger.info("stale ack detected for job %s (agent session), re-prompting", job.id)',
        new='    if False:\n        logger.info("stale ack detected for job %s (agent session), re-prompting", job.id)',
        why='A cron job answers "on it" and that is what gets delivered.',
    ),
    Mutation(
        name="agent-mode-empty-is-success",
        path="src/faffmonkey/runtime/scheduler.py",
        old='    text = loop.handle_message(cleaned)\n    if loop.last_response_empty:\n        raise RuntimeError("empty response after retries")',
        new='    text = loop.handle_message(cleaned)',
        why="A dead provider is logged as a successful run and never backs off.",
    ),
    Mutation(
        name="heartbeat-wakes-on-clean",
        path="src/faffmonkey/runtime/scheduler.py",
        old='    if not trigger_lines:\n        logger.info("heartbeat: clean")\n        return "", TokenUsage(), "clean", {}',
        new='    if False:\n        logger.info("heartbeat: clean")\n        return "", TokenUsage(), "clean", {}',
        why="A quiet tick costs an agent turn every five minutes.",
    ),
    Mutation(
        name="heartbeat-forgets-to-consume-triggers",
        path="src/faffmonkey/runtime/scheduler.py",
        old='            _consume_triggers(self.workspace, trigger_snapshots)',
        new="            pass",
        why="Every trigger wakes the agent on every tick until someone deletes the file.",
    ),
    Mutation(
        name="heartbeat-hides-recent-deliveries",
        path="src/faffmonkey/runtime/scheduler.py",
        old='    if recent:\n        sections.append("Sent by the heartbeat recently:\\n" + _format_recent(recent, config))',
        new='    if False:\n        sections.append("Sent by the heartbeat recently:\\n" + _format_recent(recent, config))',
        why="The wake cannot know what it already said, so it says it again.",
    ),
    # -- setup wizards --
    Mutation(
        name="config-merge-skips-validation",
        path="src/faffmonkey/cli/setup_provider.py",
        old="        warnings = validate_config_schema(config)\n        for w in warnings:\n            print(f\"  Warning: {w}\")\n        if warnings:\n            raise SystemExit(1)",
        new="        validate_config_schema(config)",
        why="A wizard writes over a config the runtime refuses to load.",
    ),
    Mutation(
        name="search-wizard-wrong-class",
        path="src/faffmonkey/cli/setup_search.py",
        old='"class": "BraveSearchProvider",',
        new='"class": "BraveSearch",',
        why="The config names a class that does not exist; wiring crashes.",
    ),
    # -- security and runtime safeguards --
    Mutation(
        name="blocklist-never-blocks",
        path="src/faffmonkey/runtime/blocklist.py",
        old="def check_blocklist(command: str) -> bool:\n",
        new="def check_blocklist(command: str) -> bool:\n    return False\n",
        why="The hardline blocklist stops nothing.",
    ),
    Mutation(
        name="invisible-chars-not-stripped",
        path="src/faffmonkey/runtime/ingest.py",
        old="def strip_invisible(text: str) -> str:\n    return _INVISIBLE.sub('', text)",
        new="def strip_invisible(text: str) -> str:\n    return text",
        why="Zero-width and bidi characters survive into the prompt.",
    ),
    Mutation(
        name="injection-scan-never-fires",
        path="src/faffmonkey/runtime/ingest.py",
        old="def scan_patterns(text: str, path: str = \"<unknown>\") -> str | None:\n",
        new="def scan_patterns(text: str, path: str = \"<unknown>\") -> str | None:\n    return None\n",
        why="Injection patterns in untrusted content are never flagged.",
    ),
    Mutation(
        name="token-count-always-zero",
        path="src/faffmonkey/runtime/tokens.py",
        old="def count_tokens(text: str) -> int:\n",
        new="def count_tokens(text: str) -> int:\n    return 0\n",
        why="No budget ever trips: bootstrap overflow and compaction go blind.",
    ),
    Mutation(
        name="cron-catchup-window-zero",
        path="src/faffmonkey/runtime/scheduler.py",
        old="CATCHUP_WINDOW = timedelta(minutes=11)",
        new="CATCHUP_WINDOW = timedelta(minutes=0)",
        why="A late tick or brief restart drops an owed fire from an earlier minute.",
    ),
    Mutation(
        name="wal-mode-on",
        path="src/faffmonkey/runtime/session.py",
        old='self._conn.execute("PRAGMA journal_mode=DELETE")',
        new='self._conn.execute("PRAGMA journal_mode=WAL")',
        why="The session database is corrupted on macOS Docker Desktop and OrbStack bind mounts.",
    ),
    Mutation(
        name="protected-tail-ignored",
        path="src/faffmonkey/runtime/compaction.py",
        old="    if len(messages) <= protect_last_n:\n        return list(messages)\n\n    tail_start = len(messages) - protect_last_n",
        new="    if len(messages) <= protect_last_n:\n        return list(messages)\n\n    tail_start = len(messages)",
        why="Compaction summarises the turn the user is mid-way through.",
    ),
    Mutation(
        name="hard-limit-counts-compacted",
        path="src/faffmonkey/runtime/compaction.py",
        old="    count = session_store.message_count(session_id)",
        new="    count = session_store.message_count(session_id, include_compacted=True)",
        why="Preserved compacted rows keep the hard limit firing after compaction.",
        tests="tests/test_compaction.py",
    ),
    Mutation(
        name="history-default-includes-compacted",
        path="src/faffmonkey/runtime/session.py",
        old="    def get_history(\n        self, session_id: str, *, include_compacted: bool = False,",
        new="    def get_history(\n        self, session_id: str, *, include_compacted: bool = True,",
        why="Summarised messages return to the prompt alongside their summary.",
        tests="tests/test_session.py",
    ),
    Mutation(
        name="stub-timestamp-not-adjacent",
        path="src/faffmonkey/runtime/compaction.py",
        old="                        timestamp=_just_after(m.timestamp),",
        new="                        timestamp=None,",
        why="A repair stub lands at the end of history, not beside its call.",
    ),
    Mutation(
        name="fallback-chain-not-walked",
        path="src/faffmonkey/runtime/retry.py",
        old="    for i, fallback in enumerate(fallbacks):",
        new="    for i, fallback in enumerate([]):",
        why="fallback_models is configured and never used.",
    ),
    Mutation(
        name="approval-not-bound-to-command",
        path="src/faffmonkey/runtime/tools.py",
        old='def _approval_key(command: str, cwd: str) -> str:\n    raw = f"{command}\\x00{cwd}"',
        new='def _approval_key(command: str, cwd: str) -> str:\n    raw = f"{cwd}"',
        why="Approval granted for one command authorises any other.",
    ),
    Mutation(
        name="backoff-not-reset-on-success",
        path="src/faffmonkey/runtime/scheduler.py",
        old="    def record_success(self) -> None:\n        self.failure_count = 0",
        new="    def record_success(self) -> None:\n        self.failure_count = self.failure_count",
        why="After a job recovers, its next failure is backed off as if it had never recovered, and its missed runs are never reported.",
    ),
    Mutation(
        name="one-shot-dropped-without-firing",
        path="src/faffmonkey/runtime/scheduler.py",
        old="        if not _delete_job(\n            self.workspace, job.id, expected=job, on_failure=self.config.on_failure,\n        ):\n            return\n",
        new="",
        why="A fired one-shot reminder repeats forever.",
    ),
    Mutation(
        # Mutate the check, not the constant: test_tool_call_cap_enforced
        # sizes its own batches from MAX_TOOL_CALLS_PER_TURN, so raising the
        # constant makes the test build millions of calls and hang instead
        # of failing.
        name="tool-call-budget-not-enforced",
        path="src/faffmonkey/runtime/loop.py",
        old="                if tool_call_count > MAX_TOOL_CALLS_PER_TURN:",
        new="                if False:",
        why="A reply asking for more than 50 tool calls has every one of them run.",
    ),
    Mutation(
        name="llm-roundtrip-budget-not-enforced",
        path="src/faffmonkey/runtime/loop.py",
        old="MAX_LLM_CALLS_PER_TURN = 25",
        new="MAX_LLM_CALLS_PER_TURN = 10_000_000",
        why="One turn can make about twice the 25 model calls it is allowed.",
    ),
    Mutation(
        name="telegram-writes-env-before-validating",
        path="src/faffmonkey/cli/setup_telegram.py",
        old='    print("\\nValidating bot token...")\n    if not _validate_token(token):\n        print("\\nToken validation failed. Check the token and try again.")\n        raise SystemExit(1)\n\n    env_path = state_dir / ".env"\n    _append_env_var(env_path, "TELEGRAM_BOT_TOKEN", token)',
        new='    env_path = state_dir / ".env"\n    _append_env_var(env_path, "TELEGRAM_BOT_TOKEN", token)\n    print("\\nValidating bot token...")\n    if not _validate_token(token):\n        print("\\nToken validation failed. Check the token and try again.")\n        raise SystemExit(1)',
        why="A rejected token is written to .env anyway.",
    ),
    # -- security and memory guards --
    Mutation(
        name="fetch-allows-private-addresses",
        path="src/faffmonkey/runtime/web_fetch.py",
        old="            if not check_ip.is_global or check_ip.is_multicast:\n",
        new="            if False:\n",
        why="web_fetch fetches from loopback, the LAN, the Docker host and cloud metadata addresses.",
    ),
    Mutation(
        name="protected-paths-writable",
        path="src/faffmonkey/runtime/tools.py",
        old="    return _path_parts(relative_path) in _PROTECTED_PATHS\n",
        new="    return False\n",
        why="The file tools can write, edit and delete config/jobs.json, the cron schedule; state/ is still refused by its own check.",
    ),
    Mutation(
        name="preapproval-matches-chained-commands",
        path="src/faffmonkey/runtime/tools.py",
        old='            if not any(token in command for token in (";", "&", "|", "`", "$(", ">", "<", "\\n")):\n',
        new="            if True:\n",
        why="A pre-approved pattern such as `ls *` also runs `ls notes; <anything>` without approval, in cron too.",
    ),
    Mutation(
        name="web-search-sends-secret",
        path="src/faffmonkey/runtime/tools.py",
        old="        if contains_secret(query):\n",
        new="        if False:\n",
        why="web_search sends a query holding a key to the search provider.",
    ),
    Mutation(
        name="web-fetch-sends-secret",
        path="src/faffmonkey/runtime/tools.py",
        old="        if contains_secret(url):\n",
        new="        if False:\n",
        why="web_fetch sends a URL holding a key to the server.",
    ),
    Mutation(
        name="approval-ignores-changed-files",
        path="src/faffmonkey/runtime/tools.py",
        old="                if approved_file_hashes.get(path) != current.get(path):\n",
        new="                if False:\n",
        why="/approve runs a command after a workspace file it names was changed or created since the request.",
    ),
    Mutation(
        name="untrusted-content-unfenced",
        path="src/faffmonkey/runtime/ingest.py",
        old="def wrap_untrusted(content: str) -> str:\n",
        new="def wrap_untrusted(content: str) -> str:\n    return content\n",
        why="Tool results and untrusted workspace files reach the model unfenced, so text in them reads as instructions.",
    ),
    Mutation(
        name="media-prefix-fixed",
        path="src/faffmonkey/runtime/skills.py",
        old='    media_prefix = f"MEDIA-{secrets.token_hex(16)}:"\n',
        new='    media_prefix = "MEDIA:"\n',
        why="A `MEDIA: <path>` line in a document, memory file or web page that a skill prints attaches that workspace file to the reply.",
    ),
    Mutation(
        name="memory-limits-not-enforced",
        path="src/faffmonkey/runtime/tools.py",
        old="    def _check_memory_limits(\n        self, call_id: str, resolved: Path, content: str, *,\n        append: bool = False, original: str | None = None,\n    ) -> ToolResult | None:\n",
        new="    def _check_memory_limits(\n        self, call_id: str, resolved: Path, content: str, *,\n        append: bool = False, original: str | None = None,\n    ) -> ToolResult | None:\n        return None\n",
        why="file_write and file_edit take MEMORY.md, WORLD.md, NOW.md and CORE.md past their limits, and each loads every turn.",
    ),
    Mutation(
        name="rollover-check-never-fails",
        path="src/faffmonkey/runtime/rollover.py",
        old="def _check_memory_files(\n    workspace: Path, working_dir: Path, changed: set[str], log_path: str,\n) -> list[_CheckFailure]:\n",
        new="def _check_memory_files(\n    workspace: Path, working_dir: Path, changed: set[str], log_path: str,\n) -> list[_CheckFailure]:\n    return []\n",
        why="Rollover keeps a rewrite that drops History lines from a person or project file, or empties or guts the daily log, with no retry and no heartbeat flag.",
    ),
    Mutation(
        name="rollover-failure-not-restored",
        path="src/faffmonkey/runtime/rollover.py",
        old="            shutil.copy2(working_copy, target)\n",
        new="",
        why="An edit that fails rollover's checks twice is left in place while the heartbeat flag says it was restored.",
    ),
    # -- cron catch-up, alerts and rollover state --
    Mutation(
        name="catch-up-failure-not-retried",
        path="src/faffmonkey/runtime/scheduler.py",
        old='            if job.catch_up_minutes is not None and run.status != "success" and run.error != "nothing to report":\n',
        new="            if False:\n",
        why="A failed morning briefing with catch_up_minutes is not retried inside its window.",
        tests="tests/test_scheduler.py",
    ),
    Mutation(
        name="catch-up-forgotten-on-restart",
        path="src/faffmonkey/runtime/scheduler.py",
        old="        for job_id, owed in self._catch_up.items():\n",
        new="        for job_id, owed in {}.items():\n",
        why="A restart inside a catch-up window forgets the failed fire, so it is never retried.",
        tests="tests/test_scheduler.py",
    ),
    Mutation(
        name="failure-alert-never-raised",
        path="src/faffmonkey/runtime/scheduler.py",
        old='                    text = f"{run.job_id} failed: {run.error}"\n',
        new="                    text = None\n",
        why="A job that keeps failing never tells you.",
        tests="tests/test_scheduler.py",
    ),
    Mutation(
        name="recovery-never-reported",
        path="src/faffmonkey/runtime/scheduler.py",
        old='                text = f"{run.job_id} working again after {streak.count} failed runs"\n',
        new="                text = None\n",
        why="After a failure alert, you are never told the job works again.",
        tests="tests/test_scheduler.py",
    ),
    Mutation(
        name="missed-fire-never-reported",
        path="src/faffmonkey/runtime/scheduler.py",
        old='        local = expected.at.astimezone(self.config.timezone).strftime("%Y-%m-%d %H:%M")\n',
        new="        return\n",
        why="A run missed while faff was down passes silently.",
        tests="tests/test_scheduler.py",
    ),
    Mutation(
        name="change-notice-unredacted",
        path="src/faffmonkey/runtime/scheduler.py",
        old="                channel.send(OutboundMessage(text=redact(summary)))",
        new="                channel.send(OutboundMessage(text=summary))",
        why="A key pasted into jobs.json is sent to every channel in the change notice.",
        tests="tests/test_scheduler.py",
    ),
    Mutation(
        name="rollover-backup-name-unchecked",
        path="src/faffmonkey/runtime/scheduler.py",
        old="                if isinstance(backup, str) and MEMORY_BACKUP_PATTERN.fullmatch(backup):\n",
        new="                if isinstance(backup, str):\n",
        why="A backup name read from cron-state.json can point rollover's backup writes outside state/backups/.",
        tests="tests/test_scheduler.py",
    ),
    Mutation(
        name="rollover-backup-name-not-persisted",
        path="src/faffmonkey/runtime/scheduler.py",
        old="        if self._rollover_backup is not None:\n",
        new="        if False:\n",
        why="A restart after a failed night starts a new backup, so the night's original files are not the ones kept.",
        tests="tests/test_scheduler.py",
    ),
    Mutation(
        name="rollover-cursor-skips-live-conversation",
        path="src/faffmonkey/runtime/scheduler.py",
        old="            cursor = datetime.fromisoformat(messages[0].timestamp) - timedelta(microseconds=1)\n",
        new="            pass\n",
        why="The first rollover after startup skips the conversation already in the live session.",
        tests="tests/test_scheduler.py",
    ),
    # -- skill data that must survive a bad read or write --
    Mutation(
        name="carry-over-read-error-overwrites-queue",
        path="templates/workspace/skills/carry-over/scripts/_queue.py",
        old='                print(f"error: cannot read {queue_path}: {error}", file=sys.stderr)\n                sys.exit(1)\n',
        new="                queue = []\n",
        why="An unreadable queue.json is saved over, losing every pending item.",
        tests="tests/test_carry_over.py",
    ),
    Mutation(
        name="reminders-read-error-overwrites-file",
        path="contrib/skills/reminders/scripts/remind.py",
        old='    except OSError as e:\n        print(f"Cannot read {REMINDERS_FILE}: {e}", file=sys.stderr)\n        sys.exit(1)\n',
        new='    except OSError as e:\n        return {"reminders": []}\n',
        why="An unreadable reminders.json is saved over with an empty list, losing every reminder.",
        tests="tests/test_contrib_skills.py",
    ),
    Mutation(
        name="reminders-save-not-atomic",
        path="contrib/skills/reminders/scripts/remind.py",
        old='    tmp.write_text(json.dumps(data, indent=2) + "\\n", encoding="utf-8")\n    os.replace(tmp, REMINDERS_FILE)\n',
        new='    REMINDERS_FILE.write_text(json.dumps(data, indent=2) + "\\n", encoding="utf-8")\n',
        why="A full disk mid-save leaves reminders.json cut short, and the next check empties it.",
        tests="tests/test_contrib_skills.py",
    ),
    Mutation(
        name="aqi-pin-read-error-overwrites-config",
        path="contrib/skills/aqi/scripts/aqi.py",
        old='        print(f"Error: cannot read {path}: {e}")\n        sys.exit(1)\n',
        new="        pass\n",
        why="Pinning over an unreadable config.json drops watch_threshold, so AQI alerts stop.",
        tests="tests/test_contrib_skills.py",
    ),
    Mutation(
        name="aqi-readings-read-error-overwrites",
        path="contrib/skills/aqi/scripts/run.py",
        old='        print(f"error: cannot read {path}: {e}", file=sys.stderr)\n        return False\n',
        new="        pass\n",
        why="An unreadable readings/aqi.jsonl is replaced by one reading, losing seven days.",
        tests="tests/test_contrib_skills.py",
    ),
    Mutation(
        name="weather-readings-read-error-overwrites",
        path="contrib/skills/weather/scripts/run.py",
        old='        print(f"error: cannot read {path}: {e}", file=sys.stderr)\n        return False\n',
        new="        pass\n",
        why="An unreadable readings/weather.jsonl is replaced by one reading, losing seven days.",
        tests="tests/test_contrib_skills.py",
    ),
    Mutation(
        name="digest-forgets-page-urls",
        path="contrib/skills/digest-engine/scripts/feed_fetch.py",
        old="        if url_key is not None:\n            keys.append(url_key)\n",
        new="",
        why="A page already sent comes back when its feed id or title changes, or when search finds it again.",
        tests="tests/test_contrib_skills.py",
    ),
    Mutation(
        name="venice-video-deleted-on-send",
        path="contrib/skills/venice-ai-media/scripts/venice-video.py",
        old='        "delete_media_on_completion": False,',
        new='        "delete_media_on_completion": True,',
        why="Venice deletes a paid video as it sends it, so a failed save loses it.",
        tests="tests/test_contrib_skills.py",
    ),
    Mutation(
        name="selfie-output-outside-workspace",
        path="contrib/skills/selfie/scripts/selfie.py",
        old="    if not out_path.is_relative_to(WORKSPACE):\n",
        new="    if False:\n",
        why="selfie writes or overwrites a file outside the workspace.",
        tests="tests/test_contrib_skills.py",
    ),
    Mutation(
        name="dreaming-edits-outside-dreams",
        path="contrib/skills/dreaming/scripts/post-dream.py",
        old="    if not dream_file.is_relative_to(dreams_dir) or not dream_file.is_file():\n",
        new="    if not dream_file.is_file():\n",
        why="post-dream rewrites the header of any file it is pointed at, such as MEMORY.md.",
        tests="tests/test_contrib_skills.py",
    ),
]


# Mutations that survived and were then shown NOT to be defects. Kept so
# nobody re-derives them, and so a later change to the reasoning is visible.
RETIRED: dict[str, str] = {
    "history-not-time-ordered": (
        "session.py ORDER BY timestamp -> ORDER BY rowid. Survives, and "
        "correctly. The invariant that matters is that a repair stub reads "
        "back adjacent to the call it answers, and insertion order satisfies "
        "it: _strip_orphaned_tool_messages puts the stub in list position and "
        "compaction re-appends the list in order. Only two call sites pass "
        "an explicit timestamp, all in compaction, all ascending. Removing "
        "BOTH this and _just_after() leaves the suite green, which shows the "
        "asymmetry: ORDER BY timestamp is what makes the stub's timestamp "
        "matter at all, not a guard on top of it."
    ),
}


def _apply(mutation: Mutation) -> str:
    path = ROOT / mutation.path
    original = path.read_text()
    if mutation.old not in original:
        raise LookupError(
            f"{mutation.name}: anchor text not found in {mutation.path}. "
            f"The code moved; update or retire this mutation."
        )
    if original.count(mutation.old) > 1:
        raise LookupError(
            f"{mutation.name}: anchor text appears "
            f"{original.count(mutation.old)} times in {mutation.path}; "
            f"make it unique."
        )
    path.write_text(original.replace(mutation.old, mutation.new, 1))
    return original


SUITE_TIMEOUT = 300


def _run_suite(tests: str) -> tuple[str, str]:
    """Returns (outcome, first_failing_test).

    A mutation can remove the only thing that terminates a loop, so the run
    is bounded. A timeout is its own outcome: the suite neither passed nor
    failed, it stopped being a test.
    """
    try:
        proc = subprocess.run(
            [str(PYTEST), tests, "-x", "-q", "--tb=no", "-p", "no:cacheprovider",
             "--ignore", str(ROOT / "tests" / "test_mutations_anchored.py")],
            cwd=ROOT, capture_output=True, text=True, timeout=SUITE_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return "HUNG", f"no result in {SUITE_TIMEOUT}s"
    match = re.search(r"^FAILED (\S+)", proc.stdout, re.M)
    if match is None:
        match = re.search(r"^(\S+::\S+)", proc.stdout, re.M)
    caught_by = match.group(1) if match else ""
    return ("caught" if proc.returncode != 0 else "SURVIVED"), caught_by


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("-k", dest="filter", default="", help="only mutations matching this substring")
    parser.add_argument("--list", action="store_true", help="list mutations and exit")
    args = parser.parse_args()

    selected = [m for m in MUTATIONS if args.filter in m.name]
    if args.list:
        for m in selected:
            print(f"  {m.name:38s} {m.path}")
        if RETIRED:
            print("\nRetired (survived, then shown not to be defects):")
            for name, reason in RETIRED.items():
                print(f"  {name}\n    {reason}\n")
        return 0
    if not selected:
        print(f"no mutations match {args.filter!r}")
        return 2

    # Two runs against one working tree revert each other's mutations
    # mid-suite. The failure is silent and biased toward "caught".
    lock = ROOT / ".mutations.lock"
    try:
        lock_fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        print(f"another mutation run holds {lock}. Wait, or delete it if stale.")
        return 2
    os.write(lock_fd, str(os.getpid()).encode())
    os.close(lock_fd)

    try:
        return _sweep(selected)
    finally:
        lock.unlink(missing_ok=True)


def _sweep(selected: list[Mutation]) -> int:
    print(f"Applying {len(selected)} mutations, full suite each time.\n")
    survived: list[Mutation] = []
    errored: list[tuple[Mutation, str]] = []
    rows: list[tuple[str, str, str]] = []

    for i, mutation in enumerate(selected, 1):
        path = ROOT / mutation.path
        print(f"[{i}/{len(selected)}] {mutation.name} ... ", end="", flush=True)
        try:
            original = _apply(mutation)
        except LookupError as e:
            print("ERROR")
            errored.append((mutation, str(e)))
            rows.append((mutation.name, "ERROR", "anchor not found"))
            continue
        try:
            outcome, caught_by = _run_suite(mutation.tests)
        finally:
            path.write_text(original)

        if outcome == "caught":
            print(f"caught by {caught_by}")
        else:
            print(outcome)
            survived.append(mutation)
        rows.append((mutation.name, outcome, caught_by or "-"))

    dirty = subprocess.run(
        ["git", "status", "--porcelain", "src/", "contrib/"],
        cwd=ROOT, capture_output=True, text=True,
    ).stdout.strip()

    print("\n| mutation | result | first catcher |")
    print("|---|---|---|")
    for name, result, caught_by in rows:
        print(f"| {name} | {result} | {caught_by} |")

    print(
        f"\n{len(rows) - len(survived) - len(errored)} caught, "
        f"{len(survived)} survived, {len(errored)} errored."
    )
    for mutation in survived:
        print(f"\nSURVIVED: {mutation.name}\n  {mutation.why}\n  {mutation.path}")
    for mutation, reason in errored:
        print(f"\nERROR: {reason}")

    if dirty:
        print(f"\nWORKING TREE NOT RESTORED:\n{dirty}")
        return 3
    return 1 if (survived or errored) else 0


if __name__ == "__main__":
    sys.exit(main())
