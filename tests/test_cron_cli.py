import json
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest


from faffmonkey.cli.__main__ import build_parser, cmd_cron
from faffmonkey.cli.cron import run_cron_history, run_cron_list, run_cron_run
from faffmonkey.types import CompletionResponse
from tests.faux_provider import FauxProvider


def _make_config_file(state_dir: Path) -> None:
    config = {
        "timezone": "Asia/Bangkok",
        "models": {
            "main": {
                "provider": "test", "model": "test-model",
                "base_url": "http://localhost:11434/v1",
            }
        },
    }
    (state_dir / "config.json").write_text(json.dumps(config))


class TestCronList:
    def test_lists_jobs_with_next_fire(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        _make_config_file(state_dir)

        workspace = tmp_path / "workspace"
        (workspace / "config").mkdir(parents=True)
        jobs = [
            {"id": "morning", "schedule": "0 7 * * *", "prompt": "Good morning",
             "session": "isolated", "enabled": True},
            {"id": "disabled-job", "schedule": "0 12 * * *", "prompt": "noon",
             "enabled": False},
        ]
        (workspace / "config" / "jobs.json").write_text(json.dumps(jobs))

        with patch("faffmonkey.cli.cron.datetime") as clock:
            clock.now.return_value = datetime(2026, 5, 14, 6, 55, tzinfo=ZoneInfo("Asia/Bangkok"))
            run_cron_list(state_dir, workspace)
        out = capsys.readouterr().out
        assert [" ".join(line.split()) for line in out.splitlines()] == [
            "morning 0 7 * * * [enabled] session=isolated",
            "next: 2026-05-14 07:00 +07",
            "disabled-job 0 12 * * * [disabled] session=agent",
        ]

    @pytest.mark.parametrize("hour, minute", [(0, 30), (0, 45), (1, 15)])
    def test_fall_back_lists_the_following_day_after_first_occurrence(self, tmp_path, capsys, hour, minute):
        """Cron list omits a specific-hour job's repeated occurrence after its first run."""
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        _make_config_file(state_dir)
        config_path = state_dir / "config.json"
        config = json.loads(config_path.read_text())
        config["timezone"] = "Europe/London"
        config_path.write_text(json.dumps(config))
        workspace = tmp_path / "workspace"
        (workspace / "config").mkdir(parents=True)
        (workspace / "config/jobs.json").write_text(json.dumps([{
            "id": "nightly", "schedule": "30 1 * * *", "skill": "preconscious",
            "session": "none", "deliver": {"mode": "none"},
        }]))
        now = datetime(2026, 10, 25, hour, minute, tzinfo=timezone.utc)
        with patch("faffmonkey.cli.cron.datetime") as clock:
            clock.now.return_value = now.astimezone(ZoneInfo("Europe/London"))
            run_cron_list(state_dir, workspace)
        out = capsys.readouterr().out
        assert "nightly" in out
        assert "next: 2026-10-26 01:30 GMT" in out
        assert "next: 2026-10-25" not in out

    def test_no_jobs(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        _make_config_file(state_dir)

        workspace = tmp_path / "workspace"
        (workspace / "config").mkdir(parents=True)
        (workspace / "config" / "jobs.json").write_text("[]")

        run_cron_list(state_dir, workspace)
        assert "No cron jobs" in capsys.readouterr().out

    def test_one_shot_job(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        _make_config_file(state_dir)

        workspace = tmp_path / "workspace"
        (workspace / "config").mkdir(parents=True)
        jobs = [
            {"id": "reminder", "at": "2099-12-31 23:59", "prompt": "New Year!",
             "enabled": True},
        ]
        (workspace / "config" / "jobs.json").write_text(json.dumps(jobs))

        run_cron_list(state_dir, workspace)
        out = capsys.readouterr().out
        assert "reminder" in out
        assert "at 2099-12-31 23:59" in out


class TestCronHistory:
    def test_shows_last_20(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        log_dir = state_dir / "logs" / "cron"
        log_dir.mkdir(parents=True)
        _make_config_file(state_dir)

        log_path = log_dir / "test-job.jsonl"
        lines = []
        for i in range(25):
            lines.append(json.dumps({
                "timestamp": f"2026-05-14T00:{i:02d}:00+00:00",
                "status": "success",
                "duration_ms": 100 + i,
            }))
        log_path.write_text("\n".join(lines) + "\n")

        args = build_parser().parse_args([
            "cron", "--state-dir", str(state_dir),
            "--workspace-dir", str(tmp_path / "workspace"), "history", "test-job",
        ])
        cmd_cron(args)
        out = capsys.readouterr().out
        assert out.splitlines() == [
            f"  2026-05-14 07:{i:02d}:00  success   {100 + i}ms"
            for i in range(5, 25)
        ]

    def test_no_history(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        run_cron_history(state_dir, "nonexistent")
        assert "No history" in capsys.readouterr().out

    def test_shows_errors(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        log_dir = state_dir / "logs" / "cron"
        log_dir.mkdir(parents=True)

        log_path = log_dir / "failing-job.jsonl"
        log_path.write_text(json.dumps({
            "timestamp": "2026-05-14T10:00:00+07:00",
            "status": "error",
            "duration_ms": 50,
            "error": "connection refused",
        }) + "\n")

        run_cron_history(state_dir, "failing-job")
        out = capsys.readouterr().out
        assert "error" in out
        assert "connection refused" in out


class TestCronRunKeepsOneShots:
    """Manual runs preserve one-shot reminders and heartbeat triggers."""

    def test_manual_run_does_not_delete_a_one_shot(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        _make_config_file(state_dir)
        workspace = tmp_path / "workspace"
        (workspace / "config").mkdir(parents=True)
        (workspace / "SOUL.md").write_text("agent")
        jobs_path = workspace / "config" / "jobs.json"
        jobs_path.write_text(json.dumps([
            {"id": "reminder", "at": "2030-01-01 09:00", "prompt": "remind me",
             "deliver": {"mode": "none"}, "enabled": True},
        ]))

        provider = FauxProvider([
            CompletionResponse(text="here is your reminder", model="test"),
        ])

        with patch("faffmonkey.wiring.Runtime.resolve_provider", return_value=provider), \
             patch("faffmonkey.runtime.scheduler.provider_preflight", return_value=True):
            code = run_cron_run(state_dir, workspace, "reminder")

        assert code == 0
        assert json.loads(jobs_path.read_text()) == [{
            "id": "reminder", "at": "2030-01-01 09:00", "prompt": "remind me",
            "deliver": {"mode": "none"}, "enabled": True,
        }]
        assert "kept" in capsys.readouterr().out

    def test_manual_heartbeat_keeps_its_triggers(self, tmp_path):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        _make_config_file(state_dir)
        config_path = state_dir / "config.json"
        config = json.loads(config_path.read_text())
        config["heartbeat"] = {"active_hours": [0, 24]}
        config_path.write_text(json.dumps(config))
        workspace = tmp_path / "workspace"
        (workspace / "config").mkdir(parents=True)
        (workspace / "SOUL.md").write_text("agent")
        (workspace / "config/jobs.json").write_text(json.dumps([
            {"id": "heartbeat", "schedule": "*/5 * * * *", "context": "heartbeat",
             "session": "agent", "model": "main", "deliver": {"mode": "announce", "channel": "telegram"}},
        ]))
        data = workspace / "skills-data/heartbeat"
        (data / "triggers.d").mkdir(parents=True)
        trigger = data / "triggers.d/aqi-high.json"
        trigger.write_text('{"text": "AQI 192"}')
        (data / "triggers.json").write_text(json.dumps({
            "status": "attention", "triggers": ["aqi (alert): AQI 192"],
            "files": [trigger.name],
        }))
        provider = FauxProvider([CompletionResponse(text="AQI is 192, stay in.", model="test")])

        with (
            patch("faffmonkey.wiring.Runtime.resolve_provider", return_value=provider),
            patch("faffmonkey.runtime.scheduler.provider_preflight", return_value=True),
        ):
            code = run_cron_run(state_dir, workspace, "heartbeat")

        assert code == 0
        provider.assert_exhausted()
        assert trigger.read_text() == '{"text": "AQI 192"}'


class TestCronListReportsRejects:
    """A broken jobs.json must not print the same line as an empty one."""

    def _setup(self, tmp_path, jobs_text):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        _make_config_file(state_dir)
        workspace = tmp_path / "workspace"
        (workspace / "config").mkdir(parents=True)
        (workspace / "config" / "jobs.json").write_text(jobs_text)
        return state_dir, workspace

    def test_unparseable_file_is_reported(self, tmp_path, capsys):
        state_dir, workspace = self._setup(tmp_path, "{not json")
        run_cron_list(state_dir, workspace)
        assert "unreadable" in capsys.readouterr().out

    def test_rejected_entries_are_counted(self, tmp_path, capsys):
        state_dir, workspace = self._setup(tmp_path, json.dumps([
            {"id": "good", "schedule": "0 7 * * *", "prompt": "hi"},
            {"id": "bad hour", "schedule": "0 25 * * *", "prompt": "hi"},
        ]))
        run_cron_list(state_dir, workspace)
        out = capsys.readouterr().out
        assert "1 job(s) in jobs.json were rejected" in out
        assert "good" in out

class TestCronRunPrintsOutput:
    """Manual cron runs print redacted output without requiring a live
    delivery channel."""

    def test_announce_job_prints_output_and_succeeds(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        _make_config_file(state_dir)
        workspace = tmp_path / "workspace"
        (workspace / "config").mkdir(parents=True)
        (workspace / "SOUL.md").write_text("agent")
        (workspace / "config" / "jobs.json").write_text(json.dumps([
            {"id": "briefing", "schedule": "0 7 * * *", "prompt": "brief me",
             "session": "isolated",
             "deliver": {"mode": "announce", "channel": "discord"}, "enabled": True},
        ]))

        provider = FauxProvider([CompletionResponse(
            text="the briefing sk-abcdefghijklmnopqrstuvwxyz123456", model="test",
        )])

        with patch("faffmonkey.wiring.Runtime.resolve_provider", return_value=provider), \
             patch("faffmonkey.runtime.scheduler.provider_preflight", return_value=True):
            code = run_cron_run(state_dir, workspace, "briefing")

        out = capsys.readouterr().out
        assert code == 0
        assert "briefing: success" in out
        assert "the briefing [REDACTED]" in out
        assert "sk-abcdefghijklmnopqrstuvwxyz123456" not in out
        assert "Not delivered" in out and "'discord'" in out
        history = (state_dir / "logs" / "cron" / "briefing.jsonl").read_text()
        assert "could not deliver" not in history
