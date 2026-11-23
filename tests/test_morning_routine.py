import importlib.util
import json
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

SCRIPTS_DIR = (
    Path(__file__).resolve().parent.parent
    / "templates" / "workspace" / "skills" / "morning-routine" / "scripts"
)


def _run_script(ws, script_name, tz="UTC"):
    env = {
        "WORKSPACE": str(ws),
        "TZ": tz,
    }
    cmd = [sys.executable, "-B", str(SCRIPTS_DIR / script_name)]
    return subprocess.run(cmd, cwd=ws, capture_output=True, text=True, env=env, timeout=10)


def _load_script(path: Path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _today():
    return datetime.now(ZoneInfo("UTC")).date().isoformat()


def _write_stamp(ws: Path, content: str) -> Path:
    path = ws / "skills-data" / "morning-routine" / "stamp.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


class TestPrepare:
    def test_ready_when_stamp_is_yesterday(self, ws):
        yesterday = (datetime.now(ZoneInfo("UTC")) - timedelta(days=1)).date().isoformat()
        _write_stamp(ws, json.dumps({"date": yesterday, "at": "07:05"}))
        result = _run_script(ws, "prepare.py")
        assert result.returncode == 0
        assert result.stdout == "READY\n"
        assert not (ws / "memory").exists()

    def test_ready_when_stamp_is_unreadable(self, ws):
        path = _write_stamp(ws, "")
        path.unlink()
        path.mkdir()
        result = _run_script(ws, "prepare.py")
        assert result.returncode == 0
        assert result.stdout == "READY\n"
        assert not (ws / "memory").exists()

    @pytest.mark.parametrize("content", [b"not json", b"[]", b"null", b'"text"', b"{}", b'{"date": 42}', b"\xff"],
                             ids=["invalid-json", "list", "null", "string", "missing-date", "nonstring-date", "invalid-utf8"])
    def test_ready_when_stamp_is_malformed(self, ws, content):
        _write_stamp(ws, "").write_bytes(content)
        result = _run_script(ws, "prepare.py")
        assert result.returncode == 0
        assert result.stdout == "READY\n"
        assert not (ws / "memory").exists()

    def test_prints_pending_carry_over(self, ws):
        queue_dir = ws / "skills-data" / "carry-over"
        queue_dir.mkdir(parents=True)
        (queue_dir / "queue.json").write_text(json.dumps([
            {"message": "renew the visa", "priority": "urgent", "status": "pending"},
            {"message": "old news", "priority": "normal", "status": "delivered"},
        ]))
        original = (queue_dir / "queue.json").read_bytes()
        result = _run_script(ws, "prepare.py")
        assert result.returncode == 0
        assert result.stdout == "Carry-over items:\n- [urgent] renew the visa\nREADY\n"
        assert (queue_dir / "queue.json").read_bytes() == original

    def test_prints_preconscious_buffer_sorted(self, ws):
        buffer_dir = ws / "skills-data" / "preconscious"
        buffer_dir.mkdir(parents=True)
        (buffer_dir / "buffer.json").write_text(json.dumps({"items": [
            {"description": "mid item", "c": 5, "i": 1},
            {"description": "low item", "c": 3, "i": 2},
            {"description": "high item", "c": 2, "i": 5},
            42,
        ]}))
        result = _run_script(ws, "prepare.py")
        assert result.returncode == 0
        assert result.stdout == (
            "Preconscious buffer:\n"
            "- high item [C:2, I:5]\n- mid item [C:5, I:1]\n- low item [C:3, I:2]\nREADY\n"
        )

    @pytest.mark.parametrize("source", ["carry-over/queue.json", "preconscious/buffer.json"],
                             ids=["corrupt-queue", "corrupt-buffer"])
    def test_skips_missing_and_corrupt_sources(self, ws, source):
        path = ws / "skills-data" / source
        path.parent.mkdir(parents=True)
        path.write_text("not json")
        result = _run_script(ws, "prepare.py")
        assert result.returncode == 0
        assert result.stdout == "READY\n"

    @pytest.mark.parametrize("script", ["prepare.py", "stamp.py"], ids=["prepare", "stamp"])
    def test_requires_workspace_env(self, script, tmp_path):
        cmd = [sys.executable, "-B", str(SCRIPTS_DIR / script)]
        result = subprocess.run(cmd, cwd=tmp_path, capture_output=True, text=True, env={"TZ": "UTC"}, timeout=10)
        assert result.returncode == 1
        assert result.stderr == "error: WORKSPACE must be set\n"
        assert result.stdout == ""

    @pytest.mark.parametrize("tz, utc_hour, local_date", [
        pytest.param("Pacific/Kiritimati", 12, "2026-11-07", id="next-local-day"),
        pytest.param("America/Adak", 5, "2026-11-05", id="previous-local-day"),
    ])
    def test_respects_timezone(self, ws, monkeypatch, capsys, tz, utc_hour, local_date):
        prepare = _load_script(SCRIPTS_DIR / "prepare.py")
        _write_stamp(ws, json.dumps({"date": local_date}))
        monkeypatch.setenv("WORKSPACE", str(ws))
        monkeypatch.setenv("TZ", tz)
        instant = datetime(2026, 11, 6, utc_hour, tzinfo=ZoneInfo("UTC"))
        with patch.object(prepare, "datetime") as clock:
            clock.now.side_effect = lambda zone=ZoneInfo("UTC"): instant.astimezone(zone)
            prepare.main()
        assert capsys.readouterr().out == "ALREADY_RUN\n"
        assert not (ws / "memory").exists()


class TestStamp:
    @pytest.mark.parametrize("tz, date, at", [
        pytest.param("UTC", "2026-11-06", "12:34", id="utc"),
        pytest.param("Pacific/Kiritimati", "2026-11-07", "02:34", id="east"),
        pytest.param("America/Adak", "2026-11-06", "02:34", id="west"),
    ])
    def test_writes_stamp_in_timezone(self, ws, monkeypatch, tz, date, at):
        stamp = _load_script(SCRIPTS_DIR / "stamp.py")
        monkeypatch.setenv("WORKSPACE", str(ws))
        monkeypatch.setenv("TZ", tz)
        instant = datetime(2026, 11, 6, 12, 34, tzinfo=ZoneInfo("UTC"))
        with patch.object(stamp, "datetime") as clock:
            clock.now.side_effect = lambda zone=ZoneInfo("UTC"): instant.astimezone(zone)
            stamp.main()
        assert json.loads((ws / "skills-data/morning-routine/stamp.json").read_text()) == {
            "date": date, "at": at,
        }
        assert not (ws / "memory").exists()

    def test_idempotent(self, ws):
        path = _write_stamp(ws, f'{{ "date": "{_today()}", "at": "01:23" }}\n')
        original = path.read_bytes()
        modified_at = path.stat().st_mtime_ns
        result = _run_script(ws, "stamp.py")
        assert result.returncode == 0
        assert result.stdout == "already stamped\n"
        assert path.read_bytes() == original
        assert path.stat().st_mtime_ns == modified_at

    def test_replaces_yesterday_stamp(self, ws):
        yesterday = (datetime.now(ZoneInfo("UTC")) - timedelta(days=1)).date().isoformat()
        path = _write_stamp(ws, json.dumps({"date": yesterday, "at": "07:05"}))
        result = _run_script(ws, "stamp.py")
        assert result.returncode == 0
        assert json.loads(path.read_text())["date"] == _today()
        assert not (ws / "memory").exists()

    @pytest.mark.parametrize("content", [b"not json", b"[]", b"{}", b'{"date": 42}', b"\xff"],
                             ids=["invalid-json", "list", "missing-date", "nonstring-date", "invalid-utf8"])
    def test_replaces_invalid_stamp(self, ws, content):
        path = _write_stamp(ws, "")
        path.write_bytes(content)
        result = _run_script(ws, "stamp.py")
        assert result.returncode == 0
        assert json.loads(path.read_text())["date"] == _today()
        assert not (ws / "memory").exists()


class TestRoundTrip:
    def test_prepare_stamp_prepare(self, ws):
        """A real stamp suppresses another greeting and satisfies the heartbeat watchdog."""
        tz = ZoneInfo("Pacific/Kiritimati")
        first = _run_script(ws, "prepare.py", tz=str(tz))
        assert (first.returncode, first.stdout) == (0, "READY\n")
        before = datetime.now(tz)
        stamped = _run_script(ws, "stamp.py", tz=str(tz))
        after = datetime.now(tz)
        assert stamped.returncode == 0
        assert json.loads((ws / "skills-data/morning-routine/stamp.json").read_text()) in [
            {"date": now.date().isoformat(), "at": now.strftime("%H:%M")}
            for now in (before, after)
        ]
        second = _run_script(ws, "prepare.py", tz=str(tz))
        assert (second.returncode, second.stdout) == (0, "ALREADY_RUN\n")
        watchdog = _load_script(SCRIPTS_DIR.parent.parent / "heartbeat/scripts/run.py")
        assert watchdog.check_morning_stamp(ws, tz, deadline_hour=0) == []
        assert not (ws / "memory").exists()
