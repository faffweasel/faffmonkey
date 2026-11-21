import json
from pathlib import Path

import pytest

from faffmonkey.cli.status import run_status


def _make_config(state_dir: Path) -> None:
    config = {
        "timezone": "UTC",
        "models": {
            "main": {
                "provider": "openrouter", "model": "google/gemini-2.5-flash",
                "base_url": "http://localhost:11434/v1",
            }
        },
    }
    (state_dir / "config.json").write_text(json.dumps(config))


class TestStatus:
    def test_shows_model_config(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        _make_config(state_dir)

        run_status(state_dir, workspace)
        out = capsys.readouterr().out
        assert "openrouter" in out
        assert "gemini-2.5-flash" in out

    @pytest.mark.parametrize("leftover", [None, '{"goal": "Build the thing"}', '{broken'])
    def test_status_ignores_goal_leftovers(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], leftover: str | None,
    ) -> None:
        """Status has no goal output whether leftover state is absent, valid or malformed."""
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        goal_file = workspace / "skills-data" / "goal" / "current.json"
        if leftover is not None:
            goal_file.parent.mkdir(parents=True)
            goal_file.write_text(leftover)
        _make_config(state_dir)

        run_status(state_dir, workspace)
        out = capsys.readouterr().out
        assert "goal" not in out.lower()
        assert "Build the thing" not in out
        assert "Model config:" in out
        assert "Last heartbeat tick:" in out
        if leftover is not None:
            assert goal_file.read_text() == leftover

    def test_cron_runs(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        _make_config(state_dir)

        log_dir = state_dir / "logs" / "cron"
        log_dir.mkdir(parents=True)
        (log_dir / "morning.jsonl").write_text(json.dumps({
            "timestamp": "2026-05-14T07:00:00+07:00",
            "status": "success",
            "duration_ms": 1500,
        }) + "\n")

        run_status(state_dir, workspace)
        out = capsys.readouterr().out
        assert "morning" in out
        assert "success" in out

    def test_cron_status_redacted(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        _make_config(state_dir)

        log_dir = state_dir / "logs" / "cron"
        log_dir.mkdir(parents=True)
        (log_dir / "myjob.jsonl").write_text(json.dumps({
            "timestamp": "2026-05-14T07:00:00+07:00",
            "status": "error: sk-aaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "duration_ms": 500,
        }) + "\n")

        run_status(state_dir, workspace)
        out = capsys.readouterr().out
        assert "sk-aaaaaa" not in out
        assert "[REDACTED]" in out

    def test_heartbeat_status_redacted(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        _make_config(state_dir)

        log_dir = state_dir / "logs" / "cron"
        log_dir.mkdir(parents=True)
        (log_dir / "heartbeat.jsonl").write_text(json.dumps({
            "timestamp": "2026-05-14T07:00:00+07:00",
            "status": "leaked sk-bbbbbbbbbbbbbbbbbbbbbbbbbbb",
        }) + "\n")

        run_status(state_dir, workspace)
        out = capsys.readouterr().out
        assert "sk-bbbbb" not in out
        assert "[REDACTED]" in out

    def test_no_config(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        workspace = tmp_path / "workspace"
        workspace.mkdir()

        run_status(state_dir, workspace)
        assert "No config found" in capsys.readouterr().out
