import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from faffmonkey.cli.setup_provider import _sanitise_display
from faffmonkey.cli.setup_telegram import _validate_token, run_setup_telegram


@pytest.mark.parametrize("text,expected", [
    pytest.param("\x1b[1;32m\x07Evil\x1b[0m\x08Bot\x00", "EvilBot", id="ansi-and-controls"),
    pytest.param("TestBot", "TestBot", id="plain"),
    pytest.param("", "", id="empty"),
])
def test_sanitise_display(text, expected):
    assert _sanitise_display(text) == expected


class TestValidateTokenSanitisation:
    @patch("faffmonkey.cli.setup_telegram.urllib.request.urlopen")
    def test_ansi_in_bot_name_stripped(self, mock_urlopen, capsys):
        resp = MagicMock()
        resp.read.return_value = json.dumps({
            "ok": True,
            "result": {
                "first_name": "\x1b[31mEvil\x1b[0m",
                "username": "evil\x07bot",
            },
        }).encode()
        resp.__enter__ = lambda s: s
        resp.__exit__ = MagicMock(return_value=False)
        mock_urlopen.return_value = resp
        assert _validate_token("123:ABC") is True
        out = capsys.readouterr().out
        assert "\x1b[" not in out
        assert "\x07" not in out
        assert "Evil" in out
        assert "evilbot" in out


class TestValidateToken:
    @patch("faffmonkey.cli.setup_telegram.urllib.request.urlopen")
    def test_invalid_token_api_false(self, mock_urlopen: MagicMock) -> None:
        resp = MagicMock()
        resp.read.return_value = json.dumps({"ok": False}).encode()
        resp.__enter__ = lambda s: s
        resp.__exit__ = MagicMock(return_value=False)
        mock_urlopen.return_value = resp
        assert _validate_token("bad") is False


class TestSetupTelegramRun:
    @patch("faffmonkey.cli.setup_telegram._validate_token", return_value=True)
    @patch("faffmonkey.cli.setup_telegram.getpass.getpass", return_value="token123")
    @patch("builtins.input")
    @patch("faffmonkey.cli.setup_provider._find_project_root")
    def test_adds_the_heartbeat_job_for_telegram(
        self,
        mock_root: MagicMock,
        mock_input: MagicMock,
        mock_getpass: MagicMock,
        mock_validate: MagicMock,
        tmp_path: Path,
    ) -> None:
        project_root = tmp_path / "project"
        (project_root / "contrib").mkdir(parents=True)
        (project_root / "contrib" / "channel_telegram.py").write_text("# contrib")
        mock_root.return_value = project_root

        base_dir = tmp_path / "base"
        state_dir = base_dir / "state"
        state_dir.mkdir(parents=True)
        (state_dir / "config.json").write_text(json.dumps(
            {"models": {"main": {"provider": "t", "model": "m", "base_url": "http://x"}}}
        ))
        workspace_config = base_dir / "workspace" / "config"
        workspace_config.mkdir(parents=True)
        (workspace_config / "jobs.json").write_text("[]\n")
        requirements_path = base_dir / "requirements.extra.txt"
        requirements_path.write_text("somepkg==1")
        mock_input.side_effect = ["", "111222333"]

        run_setup_telegram(state_dir, base_dir=base_dir)

        assert (base_dir / "extensions" / "channel_telegram.py").read_text() == "# contrib"
        assert requirements_path.read_text() == "somepkg==1\npython-telegram-bot>=21,<22\n"
        origin = json.loads((base_dir / "extensions" / ".origin.json").read_text())
        assert origin["channel_telegram.py"]["source"] == "contrib/channel_telegram.py"
        jobs = json.loads((base_dir / "workspace" / "config" / "jobs.json").read_text())
        assert [j["id"] for j in jobs] == ["heartbeat", "morning", "preconscious-decay"]
        assert jobs[0]["context"] == "heartbeat"
        assert jobs[0]["deliver"] == {"mode": "announce", "channel": "last"}


class TestSetupTelegramDispatcher:
    def test_cmd_setup_dispatches_telegram(self, tmp_path: Path) -> None:
        from faffmonkey.cli.__main__ import build_parser, cmd_setup

        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "config.json").write_text("{}")

        parser = build_parser()
        args = parser.parse_args(["setup", "telegram", "--state-dir", str(state_dir)])
        with patch("faffmonkey.cli.setup_telegram.run_setup_telegram") as mock_run:
            cmd_setup(args)
            mock_run.assert_called_once_with(state_dir)


class TestRequirementsMirror:
    """The build reads the checkout's requirements.extra.txt while the data
    root holds the source of truth; without the mirror a re-clone silently
    builds an image with no extension dependencies."""

    def test_mirror_copies_into_project_root(self, tmp_path):
        from faffmonkey.cli.setup_provider import _mirror_requirements

        data_root = tmp_path / "data"
        data_root.mkdir()
        src = data_root / "requirements.extra.txt"
        src.write_text("python-telegram-bot>=21,<22\n")
        project = tmp_path / "checkout"
        project.mkdir()

        _mirror_requirements(src, project)
        assert (project / "requirements.extra.txt").read_text() == src.read_text()

    def test_same_path_is_a_no_op(self, tmp_path):
        from faffmonkey.cli.setup_provider import _mirror_requirements

        src = tmp_path / "requirements.extra.txt"
        src.write_text("dep==1\n")
        _mirror_requirements(src, tmp_path)
        assert src.read_text() == "dep==1\n"
