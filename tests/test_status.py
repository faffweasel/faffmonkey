import fcntl
import json
from pathlib import Path

import pytest

from faffmonkey.cli.status import run_status


def _make_config(state_dir: Path) -> None:
    config = {
        "timezone": "Asia/Ho_Chi_Minh",
        "models": {
            "main": {
                "provider": "openrouter", "model": "google/gemini-2.5-flash",
                "base_url": "http://localhost:11434/v1",
            },
            "cheap": {
                "provider": "local", "model": "small-model",
                "base_url": "http://localhost:11434/v1",
            },
        },
    }
    (state_dir / "config.json").write_text(json.dumps(config))


class TestStatus:
    def test_shows_model_config(self, state_and_base, capsys):
        """Status lists each configured model and explicit empty activity states."""
        state, base = state_and_base
        _make_config(state)

        run_status(state, base / "workspace")

        assert capsys.readouterr().out == (
            "faffmonkey status\n\n"
            "Model config:\n"
            "  main: openrouter (google/gemini-2.5-flash)\n"
            "  cheap: local (small-model)\n\n"
            "Channels: faff run is not running\n\n"
            "Last heartbeat tick: none\n"
            "Last heartbeat wake: none\n\n"
            "No cron runs recorded.\n"
        )

    def test_cron_runs(self, state_and_base, capsys):
        """The CLI shows the newest ten runs across jobs, rendered in local time."""
        state, base = state_and_base
        _make_config(state)
        logs = state / "logs/cron"
        logs.mkdir(parents=True)
        (logs / "morning.jsonl").write_text("".join(
            json.dumps({
                "timestamp": f"2026-05-14T00:{minute:02d}:00Z",
                "status": f"success-{minute}", "duration_ms": minute,
            }) + "\n"
            for minute in range(11)
        ))
        (logs / "evening.jsonl").write_text(json.dumps({
            "timestamp": "2026-05-14T07:12:00+07:00", "status": "success", "duration_ms": 1500,
        }) + "\n")

        run_status(state, base / "workspace")

        rows = capsys.readouterr().out.split("Last 10 cron runs:\n")[1].splitlines()
        assert [row.split() for row in rows] == [
            ["2026-05-14", "07:12:00", "evening", "success", "1500ms"],
            *[
                ["2026-05-14", f"07:{minute:02d}:00", "morning", f"success-{minute}", f"{minute}ms"]
                for minute in range(10, 1, -1)
            ],
        ]

    def test_cron_status_redacted(self, state_and_base, capsys):
        """Persisted cron errors reach the CLI with secret text removed."""
        state, base = state_and_base
        _make_config(state)
        logs = state / "logs/cron"
        logs.mkdir(parents=True)
        (logs / "myjob.jsonl").write_text(json.dumps({
            "timestamp": "2026-05-14T07:00:00+07:00",
            "status": "error: sk-aaaaaaaaaaaaaaaaaaaaaaaaaaa", "duration_ms": 500,
        }) + "\n")

        run_status(state, base / "workspace")

        rows = capsys.readouterr().out.split("Last 10 cron runs:\n")[1].splitlines()
        assert [row.split() for row in rows] == [
            ["2026-05-14", "07:00:00", "myjob", "error:", "[REDACTED]", "500ms"],
        ]

    def test_heartbeat_status_redacted(self, state_and_base, capsys):
        """The latest wake is redacted and remains independent of the scheduler's last tick."""
        state, base = state_and_base
        _make_config(state)
        (state / "cron-state.json").write_text(json.dumps({
            "jobs": {"heartbeat": {"last_fire": "2026-05-14T03:05:00Z"}},
        }))
        logs = state / "logs/cron"
        logs.mkdir(parents=True)
        (logs / "heartbeat.jsonl").write_text(
            json.dumps({"timestamp": "2026-05-13T00:00:00Z", "status": "earlier wake"}) + "\n"
            + json.dumps({
                "timestamp": "2026-05-14T07:00:00+07:00",
                "status": "leaked sk-bbbbbbbbbbbbbbbbbbbbbbbbbbb",
            }) + "\n"
        )

        run_status(state, base / "workspace")

        out = capsys.readouterr().out
        assert "Last heartbeat tick: 2026-05-14 10:05:00\n" in out
        assert "Last heartbeat wake: 2026-05-14 07:00:00 [leaked [REDACTED]]\n" in out
        assert "sk-bbbbb" not in out

    def test_no_config(self, state_and_base, capsys):
        state, base = state_and_base
        (state / "config.json").unlink()

        run_status(state, base / "workspace")

        assert capsys.readouterr().out == 'No config found. Run "faff init" to get started.\n'


@pytest.mark.parametrize(("channels", "expected"), [
    ({}, "Channels: none loaded"),
    ({"telegram": {"state": "starting", "since": "", "error": ""}},
     "Channels:\n  telegram: starting"),
    ({"telegram": {"state": "up", "since": "2026-12-01T21:01:10Z", "error": ""}},
     "Channels:\n  telegram: up since 2026-12-02 04:01:10"),
    ({"discord": {"state": "down", "since": "2026-12-01T21:01:10Z", "error": "network sk-aaaaaaaaaaaaaaaaaaaaaaaaaaa"}},
     "Channels:\n  discord: down since 2026-12-02 04:01:10, retrying: network [REDACTED]"),
    ({"discord": {"state": "down", "since": "2026-12-01T21:01:10Z", "error": ""}},
     "Channels:\n  discord: down since 2026-12-02 04:01:10, retrying"),
    ({"telegram": {"state": "not loaded", "since": "", "error": "token sk-bbbbbbbbbbbbbbbbbbbbbbbbbbb"}},
     "Channels:\n  telegram: not loaded: token [REDACTED]"),
])
def test_running_channel_state(state_and_base, capsys, channels, expected):
    """Live channel states render in local time with errors redacted."""
    state, base = state_and_base
    _make_config(state)
    (state / "run-channels.json").write_text(json.dumps({"run_id": "active", "channels": channels}))
    with (state / "run.lock").open("w+") as lock:
        lock.write("active")
        lock.flush()
        fcntl.flock(lock, fcntl.LOCK_EX)
        run_status(state, base / "workspace")
    out = capsys.readouterr().out
    assert out.split("Channels:", 1)[1].split("\n\n", 1)[0] == expected.removeprefix("Channels:")


def test_state_left_after_run_exits_is_not_live(state_and_base, capsys):
    """A released process lock invalidates state even when no cleanup ran."""
    state, base = state_and_base
    _make_config(state)
    with (state / "run.lock").open("w+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        lock.write("dead")
        (state / "run-channels.json").write_text(json.dumps({
            "run_id": "dead", "channels": {
                "telegram": {"state": "up", "since": "2026-12-01T21:01:10Z", "error": ""},
            },
        }))
        lock.flush()
        # Another status reader must not look like the running process.
        fcntl.flock(lock, fcntl.LOCK_SH)
        run_status(state, base / "workspace")
    run_status(state, base / "workspace")
    out = capsys.readouterr().out
    assert out.count("Channels: faff run is not running\n") == 2
    assert "telegram" not in out
