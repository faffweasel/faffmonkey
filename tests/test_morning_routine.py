"""Tests for the morning-routine skill scripts."""
import importlib.util
import json
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

SCRIPTS_DIR = (
    Path(__file__).resolve().parent.parent
    / "templates" / "workspace" / "skills" / "morning-routine" / "scripts"
)


def _run_script(workspace, script_name, tz="UTC"):
    env = {
        "WORKSPACE": str(workspace),
        "TZ": tz,
    }
    cmd = [sys.executable, str(SCRIPTS_DIR / script_name)]
    return subprocess.run(cmd, capture_output=True, text=True, env=env)


def _today(tz="UTC"):
    return datetime.now(ZoneInfo(tz)).date().isoformat()


def _write_stamp(workspace: Path, content: str) -> Path:
    path = workspace / "skills-data" / "morning-routine" / "stamp.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


@pytest.fixture
def workspace(ws):
    return ws


class TestPrepare:
    def test_creates_nothing_under_memory(self, workspace):
        result = _run_script(workspace, "prepare.py")
        assert result.returncode == 0
        assert not (workspace / "memory").exists()

    def test_ready_when_not_stamped(self, workspace):
        result = _run_script(workspace, "prepare.py")
        assert "READY" in result.stdout
        assert "ALREADY_RUN" not in result.stdout

    def test_already_run_when_stamped(self, workspace):
        _write_stamp(workspace, json.dumps({"date": _today(), "at": "07:05"}))
        result = _run_script(workspace, "prepare.py")
        assert result.returncode == 0
        assert result.stdout == "ALREADY_RUN\n"
        assert not (workspace / "memory").exists()

    def test_ready_when_stamp_is_yesterday(self, workspace):
        yesterday = (datetime.now(ZoneInfo("UTC")) - timedelta(days=1)).date().isoformat()
        _write_stamp(workspace, json.dumps({"date": yesterday, "at": "07:05"}))
        result = _run_script(workspace, "prepare.py")
        assert result.returncode == 0
        assert result.stdout == "READY\n"
        assert not (workspace / "memory").exists()

    def test_ready_when_stamp_is_unreadable(self, workspace):
        path = _write_stamp(workspace, "")
        path.unlink()
        path.mkdir()
        result = _run_script(workspace, "prepare.py")
        assert result.returncode == 0
        assert result.stdout == "READY\n"
        assert not (workspace / "memory").exists()

    @pytest.mark.parametrize("content", ["not json", "[]", "null", '"text"', "{}", '{"date": 42}'])
    def test_ready_when_stamp_is_malformed(self, workspace, content):
        _write_stamp(workspace, content)
        result = _run_script(workspace, "prepare.py")
        assert result.returncode == 0
        assert result.stdout == "READY\n"
        assert not (workspace / "memory").exists()

    def test_ready_when_only_daily_log_is_stamped(self, workspace):
        memory = workspace / "memory" / "daily"
        memory.mkdir(parents=True)
        (memory / f"{_today()}.md").write_text(
            f"# {_today()}\n\nMorning message sent 07:05\n"
        )
        result = _run_script(workspace, "prepare.py")
        assert result.returncode == 0
        assert result.stdout == "READY\n"

    def test_prints_pending_carry_over(self, workspace):
        queue_dir = workspace / "skills-data" / "carry-over"
        queue_dir.mkdir(parents=True)
        (queue_dir / "queue.json").write_text(json.dumps([
            {"message": "renew the visa", "priority": "urgent", "status": "pending"},
            {"message": "old news", "priority": "normal", "status": "delivered"},
        ]))
        result = _run_script(workspace, "prepare.py")
        assert "renew the visa" in result.stdout
        assert "[urgent]" in result.stdout
        assert "old news" not in result.stdout

    def test_prints_preconscious_buffer_sorted(self, workspace):
        buffer_dir = workspace / "skills-data" / "preconscious"
        buffer_dir.mkdir(parents=True)
        (buffer_dir / "buffer.json").write_text(json.dumps({"items": [
            {"description": "low item", "c": 1, "i": 1},
            {"description": "high item", "c": 5, "i": 4},
        ]}))
        result = _run_script(workspace, "prepare.py")
        assert result.stdout.index("high item") < result.stdout.index("low item")

    def test_skips_missing_and_corrupt_sources(self, workspace):
        queue_dir = workspace / "skills-data" / "carry-over"
        queue_dir.mkdir(parents=True)
        (queue_dir / "queue.json").write_text("not json")
        result = _run_script(workspace, "prepare.py")
        assert result.returncode == 0
        assert "READY" in result.stdout

    def test_requires_workspace_env(self, workspace):
        cmd = [sys.executable, str(SCRIPTS_DIR / "prepare.py")]
        result = subprocess.run(cmd, capture_output=True, text=True, env={"TZ": "UTC"})
        assert result.returncode == 1

    def test_respects_timezone(self, workspace):
        tz = "Pacific/Kiritimati"
        _write_stamp(workspace, json.dumps({"date": _today(tz)}))
        result = _run_script(workspace, "prepare.py", tz=tz)
        assert result.returncode == 0
        assert result.stdout == "ALREADY_RUN\n"
        assert not (workspace / "memory").exists()


class TestStamp:
    @pytest.mark.parametrize("tz", ["UTC", "Pacific/Kiritimati", "America/Adak"])
    def test_writes_stamp_in_timezone(self, workspace, tz):
        before = datetime.now(ZoneInfo(tz))
        result = _run_script(workspace, "stamp.py", tz=tz)
        after = datetime.now(ZoneInfo(tz))
        assert result.returncode == 0
        path = workspace / "skills-data" / "morning-routine" / "stamp.json"
        assert json.loads(path.read_text()) in [
            {"date": now.date().isoformat(), "at": now.strftime("%H:%M")}
            for now in (before, after)
        ]
        assert not (workspace / "memory").exists()

    def test_preserves_existing_daily_log(self, workspace):
        memory = workspace / "memory" / "daily"
        memory.mkdir(parents=True)
        log = memory / f"{_today()}.md"
        log.write_text("# The day\n\nA conversation to keep.\n")
        original = log.read_bytes()
        result = _run_script(workspace, "stamp.py")
        assert result.returncode == 0
        assert log.read_bytes() == original

    def test_idempotent(self, workspace):
        path = _write_stamp(workspace, f'{{ "date": "{_today()}", "at": "01:23" }}\n')
        original = path.read_bytes()
        modified_at = path.stat().st_mtime_ns
        result = _run_script(workspace, "stamp.py")
        assert result.returncode == 0
        assert result.stdout == "already stamped\n"
        assert path.read_bytes() == original
        assert path.stat().st_mtime_ns == modified_at

    def test_replaces_yesterday_stamp(self, workspace):
        yesterday = (datetime.now(ZoneInfo("UTC")) - timedelta(days=1)).date().isoformat()
        path = _write_stamp(workspace, json.dumps({"date": yesterday, "at": "07:05"}))
        result = _run_script(workspace, "stamp.py")
        assert result.returncode == 0
        assert json.loads(path.read_text())["date"] == _today()
        assert not (workspace / "memory").exists()

    @pytest.mark.parametrize("content", [b"not json", b"[]", b"{}", b'{"date": 42}', b"\xff"])
    def test_replaces_invalid_stamp(self, workspace, content):
        path = _write_stamp(workspace, "")
        path.write_bytes(content)
        result = _run_script(workspace, "stamp.py")
        assert result.returncode == 0
        assert json.loads(path.read_text())["date"] == _today()
        assert not (workspace / "memory").exists()


class TestRoundTrip:
    def test_prepare_stamp_prepare(self, workspace):
        first = _run_script(workspace, "prepare.py")
        assert "READY" in first.stdout
        _run_script(workspace, "stamp.py")
        second = _run_script(workspace, "prepare.py")
        assert "ALREADY_RUN" in second.stdout
        assert (workspace / "skills-data" / "morning-routine" / "stamp.json").exists()
        assert not (workspace / "memory").exists()

    def test_stamp_satisfies_watchdog_check(self, workspace):
        spec = importlib.util.spec_from_file_location(
            "watchdog", SCRIPTS_DIR.parent.parent / "heartbeat" / "scripts" / "run.py",
        )
        watchdog = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(watchdog)
        result = _run_script(workspace, "stamp.py")
        assert result.returncode == 0
        assert watchdog.check_morning_stamp(workspace, ZoneInfo("UTC"), deadline_hour=0) == []
        assert not (workspace / "memory").exists()
