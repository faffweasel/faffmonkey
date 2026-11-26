import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from faffmonkey.cli.setup_discord import _validate_token, run_setup_discord


class TestValidateToken:
    @patch("faffmonkey.cli.setup_discord.urllib.request.urlopen")
    def test_sends_a_user_agent(self, mock_urlopen: MagicMock) -> None:
        """Token validation sends bot authorisation and a faffmonkey User-Agent."""
        resp = MagicMock()
        resp.read.return_value = b'{"username": "bot"}'
        mock_urlopen.return_value.__enter__.return_value = resp

        assert _validate_token("a.b.c") is True
        req = mock_urlopen.call_args.args[0]
        assert req.get_header("User-agent", "").startswith("faffmonkey/")
        assert req.get_header("Authorization") == "Bot a.b.c"


class TestSetupDiscordAbort:
    @patch("builtins.input", return_value="n")
    @patch("faffmonkey.cli.setup_provider._find_project_root")
    def test_abort_on_deny(
        self,
        mock_root: MagicMock,
        mock_input: MagicMock,
        tmp_path: Path,
    ) -> None:
        project_root = tmp_path / "project"
        project_root.mkdir()
        (project_root / "contrib").mkdir()
        (project_root / "contrib" / "channel_discord.py").write_text("# stub")
        mock_root.return_value = project_root

        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "config.json").write_text("{}")

        with pytest.raises(SystemExit) as exc:
            run_setup_discord(state_dir, base_dir=tmp_path)
        assert exc.value.code == 0
        assert (state_dir / "config.json").read_text() == "{}"
        assert not (tmp_path / "extensions").exists()
        assert not (tmp_path / "requirements.extra.txt").exists()


class TestSetupDiscordEmptyToken:
    @patch("faffmonkey.cli.setup_discord.getpass.getpass", return_value="")
    @patch("builtins.input", return_value="")
    @patch("faffmonkey.cli.setup_provider._find_project_root")
    def test_exits_on_empty_token(
        self,
        mock_root: MagicMock,
        mock_input: MagicMock,
        mock_getpass: MagicMock,
        tmp_path: Path,
    ) -> None:
        project_root = tmp_path / "project"
        project_root.mkdir()
        (project_root / "contrib").mkdir()
        (project_root / "contrib" / "channel_discord.py").write_text("# stub")
        mock_root.return_value = project_root

        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "config.json").write_text("{}")

        base_dir = tmp_path / "base"
        base_dir.mkdir()
        (base_dir / "extensions").mkdir()

        with pytest.raises(SystemExit) as exc:
            run_setup_discord(state_dir, base_dir=base_dir)

        assert exc.value.code == 1
        assert not (state_dir / ".env").exists()
        assert (state_dir / "config.json").read_text() == "{}"
        assert (base_dir / "extensions" / "channel_discord.py").read_text() == "# stub"
        assert "discord.py>=2,<3" in (base_dir / "requirements.extra.txt").read_text()


class TestSetupDiscordExtensionExists:
    @patch("faffmonkey.cli.setup_discord.getpass.getpass", return_value="token123")
    @patch("faffmonkey.cli.setup_discord._read_input")
    @patch("faffmonkey.cli.setup_provider._find_project_root")
    def test_aborts_without_clobbering_a_file_we_did_not_install(
        self,
        mock_root: MagicMock,
        mock_input: MagicMock,
        mock_getpass: MagicMock,
        tmp_path: Path,
        capsys,
    ) -> None:
        project_root = tmp_path / "project"
        project_root.mkdir()
        (project_root / "contrib").mkdir()
        (project_root / "contrib" / "channel_discord.py").write_text("# contrib version")
        mock_root.return_value = project_root

        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "config.json").write_text(json.dumps(
            {"models": {"main": {"provider": "t", "model": "m", "base_url": "http://x"}}}
        ))

        base_dir = tmp_path / "base"
        base_dir.mkdir()
        extensions_dir = base_dir / "extensions"
        extensions_dir.mkdir()
        existing = extensions_dir / "channel_discord.py"
        existing.write_text("# hand-written version")

        mock_input.side_effect = ["111222333"]

        with pytest.raises(SystemExit):
            run_setup_discord(state_dir, base_dir=base_dir)

        assert "did not come from contrib" in capsys.readouterr().out
        assert existing.read_text() == "# hand-written version"

    @patch("faffmonkey.cli.setup_discord._validate_token", return_value=True)
    @patch("faffmonkey.cli.setup_discord.getpass.getpass", return_value="token123")
    @patch("faffmonkey.cli.setup_discord._read_input")
    @patch("faffmonkey.cli.setup_provider._find_project_root")
    def test_refreshes_an_extension_we_installed(
        self,
        mock_root: MagicMock,
        mock_input: MagicMock,
        mock_getpass: MagicMock,
        mock_validate: MagicMock,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A re-run refreshes a module with no recorded hash or one that still
        matches it, and refuses one edited since it was installed, leaving it as
        it is."""
        project_root = tmp_path / "project"
        project_root.mkdir()
        (project_root / "contrib").mkdir()
        contrib_src = project_root / "contrib" / "channel_discord.py"
        contrib_src.write_text("# new contrib version")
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

        extensions_dir = base_dir / "extensions"
        extensions_dir.mkdir()
        existing = extensions_dir / "channel_discord.py"
        existing.write_text("# stale installed version")
        (extensions_dir / ".origin.json").write_text(json.dumps({
            "channel_discord.py": {"source": "contrib/channel_discord.py"},
        }))

        mock_input.side_effect = ["111222333"]

        run_setup_discord(state_dir, base_dir=base_dir)

        assert existing.read_text() == "# new contrib version"
        jobs = json.loads((base_dir / "workspace" / "config" / "jobs.json").read_text())
        assert [j["id"] for j in jobs] == ["heartbeat", "morning", "preconscious-decay"]
        assert jobs[0]["deliver"] == {"mode": "announce", "channel": "last"}

        contrib_src.write_text("# newest contrib version")
        mock_input.side_effect = ["111222333"]

        run_setup_discord(state_dir, base_dir=base_dir)

        assert existing.read_text() == "# newest contrib version"

        existing.write_text("# locally edited version")
        capsys.readouterr()

        with pytest.raises(SystemExit) as exc:
            run_setup_discord(state_dir, base_dir=base_dir)

        assert exc.value.code == 1
        assert capsys.readouterr().out == (
            f"  {existing} was edited since it was installed. "
            "Rename it first to keep your edits.\n"
        )
        assert existing.read_text() == "# locally edited version"


class TestSetupDiscordDispatcher:
    def test_cmd_setup_dispatches_discord(self, tmp_path: Path) -> None:
        from faffmonkey.cli.__main__ import build_parser, cmd_setup

        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "config.json").write_text("{}")

        parser = build_parser()
        args = parser.parse_args(["setup", "discord", "--state-dir", str(state_dir)])
        with patch("faffmonkey.cli.setup_discord.run_setup_discord") as mock_run:
            cmd_setup(args)
            mock_run.assert_called_once_with(state_dir)
