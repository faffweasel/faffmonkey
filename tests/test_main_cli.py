"""Tests for CLI data-root resolution (FAFF_HOME) and chat wiring."""

import argparse
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from faffmonkey.cli.__main__ import (
    _base_dir_arg,
    _state_dir_arg,
    _workspace_dir_arg,
    build_parser,
    cmd_chat,
    cmd_run,
)
from faffmonkey.config import apply_compose_env, data_root
from faffmonkey.runtime.scheduler import main_session_lock
from faffmonkey.runtime.session import MAIN_SESSION_KEY
from faffmonkey.types import ToolCall


class TestDataRoot:
    """The default data root lives outside the checkout, so a deploy rsync
    of the checkout cannot delete it."""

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

    def test_parser_defaults_are_unset(self):
        """The parser must not bake in cwd-relative paths; resolution
        happens at command time so $FAFF_HOME applies."""
        parser = build_parser()
        args = parser.parse_args(["chat"])
        assert args.state_dir is None
        assert args.workspace_dir is None
        args = parser.parse_args(["update"])
        assert args.base_dir is None
        args = parser.parse_args(["init"])
        assert args.path is None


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


@pytest.mark.parametrize("command", [cmd_chat, cmd_run])
def test_chat_and_channels_enforce_configured_memory_limits(tmp_path, command):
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
    channels = [("telegram", MagicMock()), ("discord", MagicMock())]
    with patch("faffmonkey.runtime.loop.AgentLoop") as loops, patch(
        "faffmonkey.cli.__main__._build_channels", return_value=channels,
    ), patch("faffmonkey.runtime.scheduler.Scheduler"), patch("threading.Thread"), patch("signal.signal"):
        command(args)
    assert loops.call_count == (1 if command is cmd_chat else 2)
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
