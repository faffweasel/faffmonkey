import argparse
import json
import logging
import re
import signal
import time
from contextlib import closing
from pathlib import Path
from queue import Queue
from threading import Event
from unittest.mock import patch

import pytest

from faffmonkey.cli.__main__ import build_parser, cmd_run
from faffmonkey.config import apply_compose_env, data_root, load_config
from faffmonkey.runtime.scheduler import main_session_lock
from faffmonkey.runtime.session import MAIN_SESSION_KEY, SessionStore
from faffmonkey.types import ToolCall
from faffmonkey.wiring import Runtime
from tests.fakes import FakeChannel, FakeSearchProvider, FakeSynthesiser, FakeTranscriber
from tests.faux_provider import FauxProvider, TemplateProvider, faux_response
from tests.test_channel_cli import ChatClient, cli_home


@pytest.fixture(autouse=True)
def restore_logging(monkeypatch):
    """CLI invocations must not leave logging state attached to another test's stderr."""
    root = logging.getLogger()
    original_handlers = root.handlers[:]
    original_level = root.level
    monkeypatch.setattr(root, "handlers", original_handlers[:])
    http_logger = logging.getLogger("httpx")
    original_http_level = http_logger.level
    yield
    for handler in root.handlers:
        if handler not in original_handlers:
            handler.close()
    root.setLevel(original_level)
    http_logger.setLevel(original_http_level)


class TestDataRoot:
    """The default data root lives outside the checkout, so replacing or
    deleting the checkout cannot delete it."""

    def test_env_override_wins(self, tmp_path, monkeypatch):
        monkeypatch.setenv("FAFF_HOME", str(tmp_path / "custom"))
        assert data_root() == (tmp_path / "custom").resolve()

    def test_defaults_to_dot_faffmonkey_in_home(self, tmp_path, monkeypatch):
        monkeypatch.delenv("FAFF_HOME", raising=False)
        monkeypatch.setenv("HOME", str(tmp_path))
        assert data_root() == (tmp_path / ".faffmonkey").resolve()

    def test_empty_env_falls_back_to_default(self, tmp_path, monkeypatch):
        monkeypatch.setenv("FAFF_HOME", "")
        monkeypatch.setenv("HOME", str(tmp_path))
        assert data_root() == (tmp_path / ".faffmonkey").resolve()


class TestComposeEnv:
    """The CLI honours FAFF_HOME from the compose .env, not only the
    environment, so a wizard run from one checkout writes into that
    checkout's data root and never another agent's."""

    def test_reads_faff_home_from_checkout_env(self, tmp_path, monkeypatch):
        monkeypatch.delenv("FAFF_HOME", raising=False)
        (tmp_path / ".env").write_text(
            "FAFF_UID=1000\n# comment\nFAFF_HOME=/srv/second\n"
        )
        apply_compose_env(tmp_path)
        assert data_root() == Path("/srv/second").resolve()

    def test_shell_wins_over_env_file(self, tmp_path, monkeypatch):
        monkeypatch.setenv("FAFF_HOME", str(tmp_path / "shell"))
        (tmp_path / ".env").write_text("FAFF_HOME=/srv/second\n")
        apply_compose_env(tmp_path)
        assert data_root() == (tmp_path / "shell").resolve()

    def test_last_faff_home_assignment_wins(self, tmp_path, monkeypatch):
        """The host CLI uses the final FAFF_HOME assignment, matching Compose."""
        monkeypatch.delenv("FAFF_HOME", raising=False)
        (tmp_path / ".env").write_text("FAFF_HOME=first\nFAFF_HOME=last\n")
        apply_compose_env(tmp_path)
        assert data_root() == (tmp_path / "last").resolve()

    def test_relative_path_resolves_against_checkout_like_compose(
        self, tmp_path, monkeypatch,
    ):
        monkeypatch.delenv("FAFF_HOME", raising=False)
        (tmp_path / ".env").write_text("FAFF_HOME=.faffmonkey-second\n")
        apply_compose_env(tmp_path)
        assert data_root() == (tmp_path / ".faffmonkey-second").resolve()

    def test_tilde_and_quotes(self, tmp_path, monkeypatch):
        monkeypatch.delenv("FAFF_HOME", raising=False)
        monkeypatch.setenv("HOME", str(tmp_path))
        (tmp_path / ".env").write_text('FAFF_HOME="~/.faffmonkey-second"\n')
        apply_compose_env(tmp_path)
        assert data_root() == (tmp_path / ".faffmonkey-second").resolve()

    def test_missing_file_or_key_keeps_default(self, tmp_path, monkeypatch):
        monkeypatch.delenv("FAFF_HOME", raising=False)
        monkeypatch.setenv("HOME", str(tmp_path))
        apply_compose_env(tmp_path)
        assert data_root() == (tmp_path / ".faffmonkey").resolve()
        (tmp_path / ".env").write_text("FAFF_UID=1000\nFAFF_HOME=\n")
        apply_compose_env(tmp_path)
        assert data_root() == (tmp_path / ".faffmonkey").resolve()


@pytest.mark.parametrize(("argv", "debug"), [
    (["--debug", "chat"], True),
    (["chat"], False),
    (["--debug", "status"], True),
])
def test_parser_preserves_debug(argv: list[str], debug: bool) -> None:
    """Global debug works before the command and stays off when omitted."""
    args = build_parser().parse_args(argv)
    assert args.debug is debug


def test_channels_enforce_configured_memory_limits(tmp_path, monkeypatch):
    """Every hosted channel enforces the operator's memory limits."""
    state = tmp_path / "state"
    workspace = tmp_path / "workspace"
    state.mkdir()
    workspace.mkdir()
    (state / "config.json").write_text(json.dumps({
        "models": {"main": {
            "provider": "ollama-local", "model": "llama3", "base_url": "http://localhost:11434/v1",
        }},
        "memory": {"limits": {"MEMORY.md": {"max_lines": 1, "max_line_chars": 4}}},
    }))
    (workspace / "MEMORY.md").write_bytes(b"old\r\n")
    monkeypatch.setenv("FAFF_HOME", str(tmp_path))
    args = argparse.Namespace(allow_overflow=False)
    channels = [("telegram", FakeChannel()), ("discord", FakeChannel())]
    with patch("faffmonkey.runtime.loop.AgentLoop") as loops, patch(
        "faffmonkey.wiring._build_channels", return_value=channels,
    ), patch("faffmonkey.runtime.scheduler.Scheduler"), patch("threading.Thread"), patch("signal.signal"), patch("threading.Event.wait", return_value=True):
        cmd_run(args)
    assert loops.call_count == 2
    for call in loops.call_args_list:
        registry = call.kwargs["tool_registry"]
        for name, arguments in [
            ("file_write", {"content": "old\nnew"}),
            ("file_edit", {"edits": [{"old_text": "old", "new_text": "abcde"}]}),
        ]:
            result = registry.dispatch(ToolCall("limit", name, {"path": "MEMORY.md", **arguments}))
            assert result.is_error
            assert result.content.startswith("Not saved:")
            assert (workspace / "MEMORY.md").read_bytes() == b"old\r\n"


@pytest.fixture
def conversation_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Runtime:
    monkeypatch.setenv("FAFF_HOME", str(tmp_path))
    state = tmp_path / "state"
    workspace = tmp_path / "workspace"
    state.mkdir()
    workspace.mkdir()
    (state / "config.json").write_text(json.dumps({
        "models": {"main": {
            "provider": "ollama-local", "model": "llama3",
            "base_url": f"https://cli.invalid/{tmp_path.name}", "context_window": 16384,
        }},
        "timezone": "Asia/Ho_Chi_Minh",
        "tools": {
            "shell_exec": "ask", "skill_invoke": "ask", "web_fetch": "never",
            "shell_preapproved": ["printf *", "ls *"],
        },
        "memory": {"limits": {"MEMORY.md": {"max_lines": 2, "max_line_chars": 40}}},
    }))
    (workspace / "SOUL.md").write_text("Be helpful.\n\n## Reminder\nBe brief.\n")
    return Runtime(
        config=load_config(state / "config.json"),
        search_provider=FakeSearchProvider([]),
        transcriber=FakeTranscriber(), synthesiser=FakeSynthesiser(),
        workspace=tmp_path,
    )


def test_run_reports_when_every_enabled_channel_fails_to_build(
    tmp_path: Path, conversation_runtime: Runtime, capsys: pytest.CaptureFixture[str],
) -> None:
    """A load failure leaves the scheduler running and is visible in live status."""
    from faffmonkey.cli.status import run_status

    state = tmp_path / "state"
    path = state / "config.json"
    raw = json.loads(path.read_text())
    raw["channels"] = {"telegram": {"enabled": True}}
    path.write_text(json.dumps(raw))
    args = argparse.Namespace(allow_overflow=False)
    logging.getLogger().handlers.clear()
    def inspect_live(timeout=None):
        assert scheduler.return_value.start in [call.kwargs["target"] for call in thread.call_args_list]
        run_status(state)
        return True

    with (
        patch("faffmonkey.wiring._import_class", side_effect=ImportError("missing telegram package")) as load,
        patch("faffmonkey.runtime.scheduler.Scheduler") as scheduler,
        patch("threading.Thread") as thread,
        patch("signal.signal"),
        patch("threading.Event.wait", side_effect=inspect_live),
    ):
        cmd_run(args)
        load.assert_called_once()
    captured = capsys.readouterr()
    assert "telegram: not loaded: missing telegram package" in captured.out
    assert "channel 'telegram' failed to start: missing telegram package" in captured.err
    assert "cli: starting" in captured.out
    assert "Starting channel: cli" in captured.err
    assert "No channel loaded." not in captured.err


@pytest.mark.parametrize(("initial", "expected_error"), [
    ({}, ""),
    ({"inbound_queue": [None]}, ""),
    ({"start_error": RuntimeError("network unavailable")}, "network unavailable"),
], ids=["closed-at-start", "stops-later", "raises-at-start"])
def test_run_restarts_a_channel_beside_an_open_channel(
    tmp_path, conversation_runtime, capsys, initial, expected_error,
):
    """A failed channel recovers without stopping another channel or losing a reminder."""
    from faffmonkey.cli.status import read_channel_state
    from faffmonkey.runtime.scheduler import Scheduler, load_jobs

    state, workspace = tmp_path / "state", tmp_path / "workspace"
    raw = json.loads((state / "config.json").read_text())
    raw["channels"] = {"discord": {"enabled": True}, "telegram": {"enabled": True}}
    (state / "config.json").write_text(json.dumps(raw))
    open_channel = FakeChannel(keep_open=True)
    failed = FakeChannel(**initial)
    recovered = FakeChannel(keep_open=True)
    stopping = Event()
    recovered_ready = Event()
    retry_allowed = Event()
    updates = Queue()
    deliveries = Queue()
    delays = []
    scheduler_instances = []
    args = argparse.Namespace(allow_overflow=False)
    jobs_path = workspace / "config/jobs.json"
    jobs_path.parent.mkdir()
    jobs_path.write_text(json.dumps([{
        "id": "reminder", "at": "2026-12-02 07:00", "prompt": "A reminder",
        "session": "isolated", "deliver": {"mode": "announce", "channel": "last"},
    }]))
    job = load_jobs(workspace)[0]
    logging.getLogger().handlers.clear()

    def scheduler_start(scheduler):
        scheduler_instances.append(scheduler)
        scheduler.note_activity("telegram")

    def controlled_wait(timeout=None):
        if timeout is None:
            assert updates.get(timeout=3) == "down"
            assert len(scheduler_instances) == 1
            scheduler = scheduler_instances[0]
            assert open_channel.started
            live = read_channel_state(state)
            assert live is not None and live["telegram"].state == "down"
            assert live["telegram"].error == expected_error
            result = scheduler.run_job(job)
            assert result.status == "error"
            assert [j.id for j in load_jobs(workspace)] == ["reminder"]
            retry_allowed.set()
            assert recovered_ready.wait(3), "recovered channel did not become ready"
            assert deliveries.get_nowait().status == "success"
            assert load_jobs(workspace) == []
            assert failed.sent == []
            assert not open_channel.is_closed()
            signal.raise_signal(signal.SIGTERM)
            return True
        delays.append(timeout)
        updates.put("down")
        assert retry_allowed.wait(3)
        return False

    # Start readiness is published after start() returns. The receive hook
    # observes that state before checking the retained scheduler delivery.
    def receive_recovered():
        recovered.on_receive = None
        try:
            deliveries.put(scheduler_instances[0].run_job(job))
        finally:
            recovered_ready.set()

    recovered.on_receive = receive_recovered
    provider = TemplateProvider([faux_response(text="A reminder")], keep=True)
    with (
        patch("faffmonkey.wiring._build_channels", return_value=[("discord", open_channel), ("telegram", failed)]),
        patch("faffmonkey.wiring._build_channel", return_value=recovered),
        patch("faffmonkey.cli.__main__.Event", return_value=stopping),
        patch.object(stopping, "wait", side_effect=controlled_wait),
        patch.object(Scheduler, "start", scheduler_start),
        patch("faffmonkey.wiring.Runtime.resolve_provider", return_value=provider),
        patch("faffmonkey.runtime.scheduler.provider_preflight", return_value=True),
    ):
        cmd_run(args)
    assert delays == [10]
    assert recovered.started
    assert recovered.sent_text == ["A reminder"]
    assert "channel 'telegram' is up" in capsys.readouterr().err


def test_run_hosts_cli_and_delivers_a_job_when_no_configured_channel_is_enabled(
    tmp_path: Path, conversation_runtime: Runtime, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A terminal-only host exposes cli in status and delivers scheduled output to its client."""
    from faffmonkey.cli.status import run_status
    from faffmonkey.runtime.scheduler import Scheduler, load_jobs

    raw = json.loads((tmp_path / "state/config.json").read_text())
    raw["channels"] = {"telegram": {"enabled": False}, "discord": {"enabled": False}}
    logging.getLogger().handlers.clear()
    schedulers = Queue()
    stopping = Event()
    provider = FauxProvider([faux_response(text="hi there"), faux_response(text="job reminder")])
    with cli_home() as home:
        state, workspace = home / "state", home / "workspace"
        (state / "config.json").write_text(json.dumps(raw))
        (workspace / "config").mkdir()
        (workspace / "config/jobs.json").write_text(json.dumps([{
            "id": "reminder", "at": "2030-01-01 07:00", "prompt": "Remind me",
            "session": "isolated", "deliver": {"mode": "announce", "channel": "cli"},
        }]))
        monkeypatch.setenv("FAFF_HOME", str(home))
        args = argparse.Namespace(allow_overflow=False)

        def inspect_live(timeout=None):
            scheduler = schedulers.get(timeout=3)
            _wait_for_cli_up(state)
            run_status(state)
            with ChatClient(home) as client:
                client.expect("you> ")
                client.type("hello\r")
                client.expect("you> hello", "agent> hi there", "you> ")
                jobs = load_jobs(workspace)
                assert [job.id for job in jobs] == ["reminder"]
                assert scheduler.run_job(jobs[0]).status == "success"
                client.expect("you> hello", "agent> hi there", "agent> job reminder", "you> ")
            return True

        with (
            patch.object(Scheduler, "start", lambda scheduler: schedulers.put(scheduler)),
            patch("faffmonkey.cli.__main__.Event", return_value=stopping),
            patch.object(stopping, "wait", side_effect=inspect_live),
            patch("faffmonkey.wiring.Runtime.resolve_provider", return_value=provider),
            patch("faffmonkey.runtime.scheduler.provider_preflight", return_value=True),
        ):
            cmd_run(args)
    captured = capsys.readouterr()
    assert "cli: up since" in captured.out
    assert "Starting channel: cli" in captured.err
    assert "No channel loaded." not in captured.err


def _wait_for_cli_up(state: Path) -> None:
    from faffmonkey.cli.status import read_channel_state

    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        live = read_channel_state(state)
        if live is not None and live.get("cli") is not None and live["cli"].state == "up":
            return
        time.sleep(0.01)
    pytest.fail("cli never became up in live state")


def test_run_retries_cli_after_start_fails(tmp_path, conversation_runtime, monkeypatch):
    """A CLI start failure is retried until a listener can serve a terminal client."""
    from faffmonkey.runtime.scheduler import Scheduler
    from faffmonkey.seams.channel_cli import CLIChannel

    raw = json.loads((tmp_path / "state/config.json").read_text())
    starts, schedulers, delays = Queue(), Queue(), Queue()
    stopping, retry_allowed = Event(), Event()
    real_start = CLIChannel.start

    def unavailable(channel):
        raise OSError("CLI listener unavailable")

    attempts = iter([unavailable, real_start])
    provider = FauxProvider([faux_response(text="started reply")])
    with cli_home() as home:
        state = home / "state"
        (state / "config.json").write_text(json.dumps(raw))
        monkeypatch.setenv("FAFF_HOME", str(home))
        args = argparse.Namespace(allow_overflow=False)

        def start(channel):
            next(attempts)(channel)
            starts.put(channel)

        def wait(timeout=None):
            if timeout is not None:
                delays.put(timeout)
                assert retry_allowed.wait(3), "test did not release the CLI retry"
                return stopping.is_set()
            scheduler = schedulers.get(timeout=3)
            assert "cli" in scheduler.channels, "faff run did not host the CLI channel"
            delays.get(timeout=3)
            retry_allowed.set()
            starts.get(timeout=3)
            _wait_for_cli_up(state)
            with ChatClient(home) as client:
                client.expect("you> ")
                client.type("hello\r")
                client.expect("you> hello", "agent> started reply", "you> ")
            return True

        with (
            patch.object(CLIChannel, "start", start),
            patch.object(Scheduler, "start", lambda scheduler: schedulers.put(scheduler)),
            patch("faffmonkey.cli.__main__.Event", return_value=stopping),
            patch.object(stopping, "wait", side_effect=wait),
            patch("faffmonkey.wiring.Runtime.resolve_provider", return_value=provider),
        ):
            try:
                cmd_run(args)
            finally:
                retry_allowed.set()


@pytest.mark.parametrize(("uptime", "last_delay"), [
    (299, 300), (300, 10),
])
def test_run_caps_retry_wait_and_resets_after_five_minutes_up(
    tmp_path, conversation_runtime, uptime, last_delay,
):
    """Consecutive failures back off to five minutes; five minutes up restores ten seconds."""
    args = argparse.Namespace(allow_overflow=False)
    clock = [0]
    stable = FakeChannel(inbound_queue=[None])
    stopping = Event()
    waits = []
    finish = [lambda: None] * 7 + [lambda: signal.raise_signal(signal.SIGTERM)]

    def end_uptime():
        clock[0] += uptime

    def wait(timeout=None):
        if timeout is None:
            return stopping.is_set()
        waits.append(timeout)
        clock[0] += timeout
        finish.pop(0)()
        return stopping.is_set()

    def start_thread():
        call = thread.call_args.kwargs
        call["target"](*call.get("args", ()))

    stable.on_receive = end_uptime
    with (
        patch("faffmonkey.wiring.wire", return_value=conversation_runtime),
        patch("faffmonkey.wiring._build_channels", return_value=[("telegram", FakeChannel())]),
        patch("faffmonkey.wiring._build_channel", side_effect=[FakeChannel() for _ in range(6)] + [stable]),
        patch("faffmonkey.runtime.scheduler.Scheduler"),
        patch("faffmonkey.cli.__main__.Event", return_value=stopping),
        patch.object(stopping, "wait", side_effect=wait),
        patch("faffmonkey.cli.__main__.time.monotonic", side_effect=lambda: clock[0]),
        patch("threading.Thread") as thread,
    ):
        thread.return_value.start.side_effect = start_thread
        cmd_run(args)
    assert waits == [10, 20, 40, 80, 160, 300, 300, last_delay]


def test_sigterm_interrupts_channel_retry_wait(tmp_path, conversation_runtime):
    """SIGTERM wakes a retry wait and shuts the scheduler down without another start."""
    args = argparse.Namespace(allow_overflow=False)
    stopping = Event()
    actual_wait = stopping.wait
    waiting = Event()
    waits = []

    def wait(timeout=None):
        if timeout is None:
            assert waiting.wait(3)
            signal.raise_signal(signal.SIGTERM)
            assert actual_wait(0)
            return True
        waits.append(timeout)
        waiting.set()
        return actual_wait(timeout)

    with (
        patch("faffmonkey.wiring.wire", return_value=conversation_runtime),
        patch("faffmonkey.wiring._build_channels", return_value=[("telegram", FakeChannel())]),
        patch("faffmonkey.wiring._build_channel") as retry,
        patch("faffmonkey.runtime.scheduler.Scheduler") as scheduler,
        patch("faffmonkey.cli.__main__.Event", return_value=stopping),
        patch.object(stopping, "wait", side_effect=wait),
    ):
        cmd_run(args)
        retry.assert_not_called()
        scheduler.return_value.stop_and_wait.assert_called_once()
    assert waits == [10]


@pytest.mark.parametrize(("log_config", "info_count", "debug_messages"), [
    ({}, 4, []),
    ({"log_level": "INFO"}, 4, []),
    ({"log_level": "DEBUG"}, 4, ["debug enabled"]),
    ({"log_level": "WARNING"}, 0, []),
], ids=["default", "info", "debug", "warning"])
def test_run_logs_startup_and_channel_warnings_to_stderr(
    tmp_path: Path, conversation_runtime: Runtime, capsys, log_config, info_count, debug_messages,
) -> None:
    """Run timestamps startup and warnings, honours verbosity and suppresses HTTP polling."""
    state = tmp_path / "state"
    config_path = state / "config.json"
    raw = json.loads(config_path.read_text())
    raw["channels"] = {
        "telegram": {"enabled": True},
        "discord": {"enabled": True},
        "unknown": {"enabled": True},
    }
    raw.update(log_config)
    config_path.write_text(json.dumps(raw))
    jobs_path = tmp_path / "workspace/config/jobs.json"
    jobs_path.parent.mkdir()
    jobs_path.write_text(json.dumps([
        {"id": "active", "schedule": "0 7 * * *", "prompt": "hello"},
        {"id": "disabled", "schedule": "0 8 * * *", "prompt": "later", "enabled": False},
    ]))
    args = argparse.Namespace(allow_overflow=False)
    root = logging.getLogger()
    root.handlers.clear()
    http_logger = logging.getLogger("httpx")
    http_logger.setLevel(logging.DEBUG)

    with (
        patch("faffmonkey.wiring._import_class", side_effect=[FakeChannel, RuntimeError("test failure")]),
        patch("faffmonkey.cli.__main__._build_agent_loop"),
        patch("faffmonkey.runtime.scheduler.Scheduler"),
        patch("threading.Thread"),
        patch("signal.signal"),
    ):
        with patch("threading.Event.wait", return_value=True):
            cmd_run(args)
    logging.getLogger("faffmonkey.cli.__main__").debug("debug enabled")
    http_logger.info("polling request")
    http_logger.debug("polling details")
    http_logger.warning("HTTP warning")

    captured = capsys.readouterr()
    assert captured.out == ""
    lines = captured.err.splitlines()
    for line in lines:
        assert re.fullmatch(
            r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} (DEBUG|INFO|WARNING|ERROR) [\w.]+: .+", line,
        ), line
    info = [line for line in lines if " INFO " in line]
    assert sorted(line.split("INFO ", 1)[1] for line in info) == sorted([
        "faffmonkey.cli.__main__: Cron scheduler: 1 active job(s)",
        "faffmonkey.cli.__main__: Starting channel: cli",
        "faffmonkey.cli.__main__: Starting channel: telegram",
        "faffmonkey.runtime.session: initialised session database at schema v1",
    ][:info_count])
    assert [line.split(": ", 1)[1] for line in lines if " DEBUG " in line] == debug_messages
    warnings = [line for line in lines if " WARNING " in line]
    assert len(warnings) == 3
    assert warnings[0].endswith("WARNING faffmonkey.wiring: channel 'discord' failed to start: test failure")
    assert warnings[1].endswith("WARNING faffmonkey.wiring: no module for channel 'unknown', skipping")
    assert warnings[2].endswith("WARNING httpx: HTTP warning")
    assert "polling" not in captured.err


def test_run_answers_interrupted_calls_before_any_thread_starts(
    tmp_path: Path, conversation_runtime: Runtime,
) -> None:
    """The scheduler and channels never see a tool call the last run left unanswered."""
    seen = []
    with closing(SessionStore(tmp_path / "state/sessions.db")) as store:
        session = store.get_or_create_main_session(MAIN_SESSION_KEY).id
        store.append_message(session, "assistant", tool_calls=[ToolCall("cut-off", "file_read", {})])
        with (
            patch("faffmonkey.wiring.wire", return_value=conversation_runtime),
            patch("faffmonkey.wiring._build_channels", return_value=[("telegram", FakeChannel())]),
            patch("faffmonkey.runtime.scheduler.Scheduler"),
            patch("threading.Thread") as thread, patch("signal.signal"),
            patch("threading.Event.wait", return_value=True),
        ):
            thread.return_value.start.side_effect = lambda: seen.append(
                [m.tool_call_id for m in store.get_history(session)]
            )
            cmd_run(argparse.Namespace(allow_overflow=False))
    assert seen == [[None, "cut-off"], [None, "cut-off"]]


def test_run_bootstrap_uses_each_channels_own_live_registry(
    tmp_path: Path, conversation_runtime: Runtime,
) -> None:
    """Channel registries are separate and each prompt reflects its own current tools."""
    args = argparse.Namespace(allow_overflow=False)
    channels = [("telegram", FakeChannel()), ("discord", FakeChannel())]
    with (
        patch("faffmonkey.wiring.wire", return_value=conversation_runtime),
        patch("faffmonkey.wiring._build_channels", return_value=channels),
        patch("faffmonkey.runtime.loop.AgentLoop") as loops,
        patch("faffmonkey.runtime.scheduler.Scheduler"),
        patch("threading.Thread"), patch("signal.signal"),
    ):
        with patch("threading.Event.wait", return_value=True):
            cmd_run(args)
        assert loops.call_count == 2
        first, second = [call.kwargs for call in loops.call_args_list]
        assert first["tool_registry"] is not second["tool_registry"]
        assert first["session_key"] == second["session_key"] == MAIN_SESSION_KEY
        assert first["session_lock"] is second["session_lock"] is main_session_lock(tmp_path / "state")
        with (
            patch.object(first["tool_registry"], "offered", return_value={"file_read": "ask"}),
            patch.object(second["tool_registry"], "offered", return_value={"file_write": "always"}),
        ):
            first_prompt = first["system_prompt_fn"]()
            second_prompt = second["system_prompt_fn"]()
        assert "file_read: ask" in first_prompt.text
        assert "file_write: always" not in first_prompt.text
        assert "file_write: always" in second_prompt.text
        assert "file_read: ask" not in second_prompt.text
        assert first_prompt.reminder == second_prompt.reminder == "Be brief."
