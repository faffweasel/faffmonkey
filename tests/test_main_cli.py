import argparse
import json
import logging
import re
from contextlib import nullcontext
from pathlib import Path
from threading import Timer
from unittest.mock import patch

import pytest

from faffmonkey.cli.__main__ import (
    _base_dir_arg,
    _state_dir_arg,
    _workspace_dir_arg,
    build_parser,
    cmd_chat,
    cmd_run,
)
from faffmonkey.config import apply_compose_env, data_root, load_config
from faffmonkey.runtime.scheduler import main_session_lock
from faffmonkey.runtime.session import MAIN_SESSION_KEY
from faffmonkey.types import ToolCall
from faffmonkey.wiring import Runtime
from tests.fakes import FakeChannel, FakeSearchProvider, FakeSynthesiser, FakeTranscriber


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


class TestArgResolution:
    def test_explicit_values_win(self, tmp_path, monkeypatch):
        monkeypatch.setenv("FAFF_HOME", str(tmp_path / "ignored"))
        assert _state_dir_arg(str(tmp_path / "s")) == (tmp_path / "s").resolve()
        assert _workspace_dir_arg(str(tmp_path / "w")) == (tmp_path / "w").resolve()
        assert _base_dir_arg(str(tmp_path / "b")) == (tmp_path / "b").resolve()

    def test_none_resolves_under_data_root(self, tmp_path, monkeypatch):
        monkeypatch.setenv("FAFF_HOME", str(tmp_path))
        assert _state_dir_arg(None) == tmp_path.resolve() / "state"
        assert _workspace_dir_arg(None) == tmp_path.resolve() / "workspace"
        assert _base_dir_arg(None) == tmp_path.resolve()


@pytest.mark.parametrize(("argv", "debug"), [
    (["--debug", "chat"], True),
    (["chat", "--debug"], True),
    (["chat"], False),
    (["--debug", "status"], True),
])
def test_parser_preserves_debug(argv: list[str], debug: bool) -> None:
    """Debug works before or after chat and stays off when omitted."""
    args = build_parser().parse_args(argv)
    assert args.debug is debug


def test_chat_joins_main_session_under_main_session_lock(tmp_path: Path) -> None:
    """Terminal chat shares the main conversation and its session lock."""
    state_dir = tmp_path / "state"
    workspace_dir = tmp_path / "workspace"
    state_dir.mkdir()
    workspace_dir.mkdir()
    (state_dir / "config.json").write_text(json.dumps({
        "models": {"main": {
            "provider": "ollama-local",
            "model": "llama3",
            "base_url": "http://localhost:11434/v1",
        }},
    }))
    args = argparse.Namespace(
        state_dir=str(state_dir), workspace_dir=str(workspace_dir),
        debug=False, allow_overflow=False,
    )

    with patch("faffmonkey.runtime.loop.AgentLoop") as agent_loop:
        cmd_chat(args)

    agent_loop.assert_called_once()
    kwargs = agent_loop.call_args.kwargs
    assert kwargs["session_key"] == MAIN_SESSION_KEY
    assert kwargs["session_lock"] is main_session_lock(state_dir)
    assert kwargs["tool_registry"].offered()["shell_exec"] == "ask"
    assert "shell_exec: ask" in kwargs["system_prompt"]


@pytest.mark.parametrize(("command", "loop_count", "completion"), [
    (cmd_chat, 1, nullcontext()), (cmd_run, 2, pytest.raises(SystemExit, match="1")),
])
def test_chat_and_channels_enforce_configured_memory_limits(tmp_path, command, loop_count, completion):
    """Terminal chat and every channel enforce the operator's memory limits."""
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
    args = argparse.Namespace(state_dir=str(state), workspace_dir=str(workspace), allow_overflow=False, debug=False)
    channels = [("telegram", FakeChannel()), ("discord", FakeChannel())]
    with patch("faffmonkey.runtime.loop.AgentLoop") as loops, patch(
        "faffmonkey.wiring._build_channels", return_value=channels,
    ), patch("faffmonkey.runtime.scheduler.Scheduler"), patch("threading.Thread") as thread, patch("signal.signal"):
        thread.return_value.is_alive.return_value = False
        with completion:
            command(args)
    assert loops.call_count == loop_count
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
def conversation_runtime(tmp_path: Path) -> Runtime:
    state = tmp_path / "state"
    workspace = tmp_path / "workspace"
    state.mkdir()
    workspace.mkdir()
    (state / "config.json").write_text(json.dumps({
        "models": {"main": {
            "provider": "ollama-local", "model": "llama3",
            "base_url": "http://localhost:11434/v1", "context_window": 16384,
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
    """An enabled channel's build failure points to its warning and exits 1."""
    state = tmp_path / "state"
    config_path = state / "config.json"
    raw = json.loads(config_path.read_text())
    raw["channels"] = {"telegram": {"enabled": True}}
    config_path.write_text(json.dumps(raw))
    args = argparse.Namespace(
        state_dir=str(state), workspace_dir=str(tmp_path / "workspace"),
        allow_overflow=False,
    )
    logging.getLogger().handlers.clear()

    with (
        patch("faffmonkey.wiring._import_class", side_effect=ImportError("missing telegram package")),
        pytest.raises(SystemExit) as exc,
    ):
        cmd_run(args)

    assert exc.value.code == 1
    captured = capsys.readouterr()
    assert captured.out == "No channel started. The warnings above say why.\n"
    assert "channel 'telegram' failed to start: missing telegram package" in captured.err


def test_run_exits_when_a_channel_stops_beside_an_open_channel(
    tmp_path: Path, conversation_runtime: Runtime, capsys: pytest.CaptureFixture[str],
) -> None:
    """faff run names a channel that stops and exits 1 while another channel is still open."""
    open_channel = FakeChannel(keep_open=True)
    closed_channel = FakeChannel()
    args = argparse.Namespace(
        state_dir=str(tmp_path / "state"), workspace_dir=str(tmp_path / "workspace"),
        allow_overflow=False,
    )
    logging.getLogger().handlers.clear()

    def stop_scheduler(timeout: float) -> None:
        assert not open_channel.is_closed()
        open_channel.stop()

    # Stops the open channel if faff run never exits, so a failing test cannot hang the suite.
    watchdog = Timer(5, open_channel.stop)
    watchdog.start()
    try:
        with (
            patch("faffmonkey.wiring.wire", return_value=conversation_runtime),
            patch("faffmonkey.wiring._build_channels", return_value=[
                ("discord", open_channel), ("telegram", closed_channel),
            ]),
            patch("faffmonkey.runtime.scheduler.Scheduler") as scheduler,
            patch("signal.signal"),
            pytest.raises(SystemExit) as exc,
        ):
            scheduler.return_value.stop_and_wait.side_effect = stop_scheduler
            cmd_run(args)
        assert exc.value.code == 1
        scheduler.return_value.stop_and_wait.assert_called_once()
        assert open_channel.started
        assert "ERROR faffmonkey.cli.__main__: channel 'telegram' stopped" in capsys.readouterr().err
    finally:
        watchdog.cancel()
        watchdog.join()
        open_channel.stop()


def test_run_reports_no_channels_configured_when_none_enabled(
    tmp_path: Path, conversation_runtime: Runtime, capsys: pytest.CaptureFixture[str],
) -> None:
    """Disabled channels retain the setup guidance and exit 1."""
    state = tmp_path / "state"
    config_path = state / "config.json"
    raw = json.loads(config_path.read_text())
    raw["channels"] = {
        "telegram": {"enabled": False}, "discord": {"enabled": False},
    }
    config_path.write_text(json.dumps(raw))
    args = argparse.Namespace(
        state_dir=str(state), workspace_dir=str(tmp_path / "workspace"),
        allow_overflow=False,
    )

    with pytest.raises(SystemExit) as exc:
        cmd_run(args)

    assert exc.value.code == 1
    assert capsys.readouterr().out == (
        "No channels configured. Run faff chat for CLI, or faff setup telegram.\n"
    )


@pytest.mark.parametrize(("log_config", "info_count", "debug_messages"), [
    ({}, 2, []),
    ({"log_level": "INFO"}, 2, []),
    ({"log_level": "DEBUG"}, 2, ["debug enabled"]),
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
    args = argparse.Namespace(
        state_dir=str(state), workspace_dir=str(tmp_path / "workspace"), allow_overflow=False,
    )
    root = logging.getLogger()
    root.handlers.clear()
    http_logger = logging.getLogger("httpx")
    http_logger.setLevel(logging.DEBUG)

    with (
        patch("faffmonkey.wiring._import_class", side_effect=[FakeChannel, RuntimeError("test failure")]),
        patch("faffmonkey.cli.__main__._build_agent_loop"),
        patch("faffmonkey.runtime.scheduler.Scheduler"),
        patch("threading.Thread") as thread,
        patch("signal.signal"),
    ):
        thread.return_value.is_alive.return_value = False
        with pytest.raises(SystemExit, match="1"):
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
    assert [line.split("INFO ", 1)[1] for line in info] == [
        "faffmonkey.cli.__main__: Cron scheduler: 1 active job(s)",
        "faffmonkey.cli.__main__: Starting channel: telegram",
    ][:info_count]
    assert [line.split(": ", 1)[1] for line in lines if " DEBUG " in line] == debug_messages
    warnings = [line for line in lines if " WARNING " in line]
    assert len(warnings) == 3
    assert warnings[0].endswith("WARNING faffmonkey.wiring: channel 'discord' failed to start: test failure")
    assert warnings[1].endswith("WARNING faffmonkey.wiring: no module for channel 'unknown', skipping")
    assert warnings[2].endswith("WARNING httpx: HTTP warning")
    assert "polling" not in captured.err


def test_run_bootstrap_uses_each_channels_own_live_registry(
    tmp_path: Path, conversation_runtime: Runtime,
) -> None:
    """Channel registries are separate and each prompt reflects its own current tools."""
    args = argparse.Namespace(
        state_dir=str(tmp_path / "state"), workspace_dir=str(tmp_path / "workspace"),
        allow_overflow=False,
    )
    channels = [("telegram", FakeChannel()), ("discord", FakeChannel())]
    with (
        patch("faffmonkey.wiring.wire", return_value=conversation_runtime),
        patch("faffmonkey.wiring._build_channels", return_value=channels),
        patch("faffmonkey.runtime.loop.AgentLoop") as loops,
        patch("faffmonkey.runtime.scheduler.Scheduler"),
        patch("threading.Thread") as thread, patch("signal.signal"),
    ):
        thread.return_value.is_alive.return_value = False
        with pytest.raises(SystemExit, match="1"):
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
