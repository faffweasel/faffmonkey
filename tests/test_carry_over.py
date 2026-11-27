import importlib.util
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

SCRIPTS_DIR = (
    Path(__file__).resolve().parent.parent
    / "templates" / "workspace" / "skills" / "carry-over" / "scripts"
)


def _run_script(skill_data, script_name, args=None):
    env = {
        "WORKSPACE": str(skill_data.parent.parent),
        "SKILL_DATA": str(skill_data),
        "TZ": "UTC",
    }
    cmd = [sys.executable, "-B", str(SCRIPTS_DIR / script_name)]
    if args:
        cmd.extend(args)
    return subprocess.run(cmd, capture_output=True, text=True, env=env)


@pytest.fixture
def skill_data(tmp_path):
    sd = tmp_path / "skills-data" / "carry-over"
    sd.mkdir(parents=True)
    return sd


class TestAdd:
    def test_adds_item(self, skill_data):
        result = _run_script(skill_data, "add.py", ["hello from the past"])
        assert result.returncode == 0
        assert "1 pending" in result.stdout

        queue = json.loads((skill_data / "queue.json").read_text())
        assert len(queue) == 1
        assert queue[0]["message"] == "hello from the past"
        assert queue[0]["status"] == "pending"
        assert queue[0]["priority"] == "normal"
        assert "timestamp" in queue[0]

    def test_adds_multiple_items(self, skill_data):
        _run_script(skill_data, "add.py", ["first message"])
        result = _run_script(skill_data, "add.py", ["second message"])
        assert result.returncode == 0
        assert "2 pending" in result.stdout

        queue = json.loads((skill_data / "queue.json").read_text())
        assert len(queue) == 2
        assert queue[0]["message"] == "first message"
        assert queue[1]["message"] == "second message"

    def test_joins_multiple_args(self, skill_data):
        result = _run_script(skill_data, "add.py", ["hello", "world", "test"])
        assert result.returncode == 0

        queue = json.loads((skill_data / "queue.json").read_text())
        assert queue[0]["message"] == "hello world test"

    def test_rejects_empty_message(self, skill_data):
        result = _run_script(skill_data, "add.py", ["  "])
        assert result.returncode != 0
        assert "empty" in result.stderr

    def test_rejects_no_args(self, skill_data):
        result = _run_script(skill_data, "add.py")
        assert result.returncode != 0
        assert "message required" in result.stderr

    def test_handles_corrupt_queue(self, skill_data):
        (skill_data / "queue.json").write_text("not json")
        result = _run_script(skill_data, "add.py", ["recovery"])
        assert result.returncode == 0
        queue = json.loads((skill_data / "queue.json").read_text())
        assert len(queue) == 1
        assert queue[0]["message"] == "recovery"

    def test_read_error_preserves_queue(self, skill_data):
        """Add refuses an unreadable queue without losing pending items."""
        queue_path = skill_data / "queue.json"
        original = json.dumps([{"message": "keep me", "status": "pending"}])
        queue_path.write_text(original)
        original_mode = queue_path.stat().st_mode
        queue_path.chmod(0o000)
        try:
            result = _run_script(skill_data, "add.py", ["new item"])
        finally:
            queue_path.chmod(original_mode)

        assert result.returncode == 1
        assert result.stderr.startswith(f"error: cannot read {queue_path}: ")
        assert queue_path.read_bytes() == original.encode()

    @pytest.mark.parametrize("priority", ["critical", "", "Normal", "urgent "])
    def test_invalid_priority(self, skill_data, priority):
        result = _run_script(skill_data, "add.py", ["--priority", priority, "nope"])
        assert result.returncode == 1
        assert result.stdout == ""
        assert result.stderr == (
            f"error: invalid priority '{priority}' "
            "(use urgent, normal, curious, simmering)\n"
        )
        assert not (skill_data / "queue.json").exists()

    def test_priority_flag_position(self, skill_data):
        result = _run_script(skill_data, "add.py", ["message first", "--priority", "urgent"])
        assert result.returncode == 0
        queue = json.loads((skill_data / "queue.json").read_text())
        assert queue[0]["priority"] == "urgent"
        assert queue[0]["message"] == "message first"


class TestList:
    def test_empty_queue(self, skill_data):
        result = _run_script(skill_data, "list.py")
        assert result.returncode == 0
        assert "No carry-over items" in result.stdout

    def test_all_delivered(self, skill_data):
        queue = [
            {"message": "done", "timestamp": "2026-01-01T00:00:00+00:00", "status": "delivered", "priority": "normal"},
        ]
        (skill_data / "queue.json").write_text(json.dumps(queue))
        result = _run_script(skill_data, "list.py")
        assert "No pending" in result.stdout

    def test_does_not_consume(self, skill_data):
        """Listing is read-only, even for a simmering item eligible for promotion."""
        queue = [
            {"message": "old idea", "timestamp": "2020-01-01T00:00:00+00:00",
             "status": "pending", "priority": "simmering"},
            {"message": "settled", "status": "done", "priority": "urgent"},
        ]
        queue_path = skill_data / "queue.json"
        queue_path.write_text(json.dumps(queue))
        for _ in range(2):
            result = _run_script(skill_data, "list.py")
            assert result.returncode == 0
            assert "1 pending" in result.stdout
            assert json.loads(queue_path.read_text()) == queue


class TestGet:
    def test_get_empty_no_output(self, skill_data):
        result = _run_script(skill_data, "get.py")
        assert result.returncode == 0
        assert result.stdout.strip() == ""

    def test_get_all_delivered_no_output(self, skill_data):
        queue = [
            {"message": "done", "timestamp": "2026-01-01T00:00:00+00:00", "status": "delivered", "priority": "normal"},
        ]
        (skill_data / "queue.json").write_text(json.dumps(queue))
        result = _run_script(skill_data, "get.py")
        assert result.returncode == 0
        assert result.stdout.strip() == ""


class TestSimmering:
    @pytest.mark.parametrize(("age", "priority"), [
        (timedelta(days=3) - timedelta(seconds=1), "simmering"),
        (timedelta(days=3), "normal"),
    ], ids=["one-second-before", "exact-boundary"])
    def test_promotion_boundary(self, skill_data, monkeypatch, age, priority):
        """Get saves a promotion only once three complete days have elapsed."""
        monkeypatch.syspath_prepend(str(SCRIPTS_DIR))
        spec = importlib.util.spec_from_file_location("carry_get", SCRIPTS_DIR / "get.py")
        module = importlib.util.module_from_spec(spec)
        # The skill helper shares a name with Python's queue extension.
        with patch.dict(sys.modules):
            sys.modules.pop("_queue", None)
            spec.loader.exec_module(module)
        monkeypatch.setenv("SKILL_DATA", str(skill_data))
        now = datetime(2026, 11, 23, 12, tzinfo=timezone.utc)
        queue = [{"message": "idea", "timestamp": (now - age).isoformat(),
                  "status": "pending", "priority": "simmering"}]
        queue_path = skill_data / "queue.json"
        queue_path.write_text(json.dumps(queue))

        with patch.object(module, "datetime") as clock:
            clock.now.return_value = now
            clock.fromisoformat.side_effect = datetime.fromisoformat
            module.main()

        assert json.loads(queue_path.read_text()) == [{**queue[0], "priority": priority}]

    def test_promoted_simmering_sorts_as_normal(self, skill_data):
        old_ts = (datetime.now(timezone.utc) - timedelta(days=4)).isoformat()
        queue = [
            {"message": "curious thing", "timestamp": "2026-01-01T00:00:00+00:00", "status": "pending", "priority": "curious"},
            {"message": "promoted idea", "timestamp": old_ts, "status": "pending", "priority": "simmering"},
        ]
        (skill_data / "queue.json").write_text(json.dumps(queue))
        result = _run_script(skill_data, "get.py")
        lines = [l for l in result.stdout.splitlines() if l.startswith("- ")]
        assert "promoted idea" in lines[0]
        assert "curious thing" in lines[1]


class TestClear:
    def test_clear_empty(self, skill_data):
        result = _run_script(skill_data, "clear.py")
        assert result.returncode == 0
        assert "No carry-over items to clear" in result.stdout

    def test_clear_already_delivered(self, skill_data):
        queue = [
            {"message": "done", "timestamp": "2026-01-01T00:00:00+00:00", "status": "delivered", "priority": "normal"},
        ]
        (skill_data / "queue.json").write_text(json.dumps(queue))
        result = _run_script(skill_data, "clear.py")
        assert "No pending" in result.stdout

    def test_clear_all_removes_everything(self, skill_data):
        queue = [
            {"message": "pending one", "timestamp": "2026-01-01T00:00:00+00:00", "status": "pending", "priority": "normal"},
            {"message": "delivered one", "timestamp": "2026-01-01T00:00:00+00:00", "status": "delivered", "priority": "normal"},
        ]
        (skill_data / "queue.json").write_text(json.dumps(queue))
        result = _run_script(skill_data, "clear.py", ["--all"])
        assert result.returncode == 0
        assert "Cleared all 2" in result.stdout

        queue = json.loads((skill_data / "queue.json").read_text())
        assert queue == []

    def test_clear_all_empty_queue(self, skill_data):
        (skill_data / "queue.json").write_text("[]")
        result = _run_script(skill_data, "clear.py", ["--all"])
        assert "No carry-over items to clear" in result.stdout

    def test_clear_preserves_delivered(self, skill_data):
        queue = [
            {"message": "already done", "timestamp": "2026-01-01T00:00:00+00:00", "status": "delivered", "priority": "normal"},
            {"message": "still pending", "timestamp": "2026-01-02T00:00:00+00:00", "status": "pending", "priority": "normal"},
        ]
        (skill_data / "queue.json").write_text(json.dumps(queue))
        _run_script(skill_data, "clear.py")
        queue = json.loads((skill_data / "queue.json").read_text())
        # The legacy status still counts as resolved: only "pending" shows.
        assert [item["status"] for item in queue] == ["delivered", "done"]


class TestDone:
    """Only done and clear resolve an item.

    Clearing items after the agent's first successful reply would empty
    the list whether or not anything had been done about them.
    """

    def _queue(self, skill_data, messages):
        queue = [
            {"message": m, "timestamp": f"2026-01-{i + 1:02d}T00:00:00+00:00",
             "status": "pending", "priority": "normal"}
            for i, m in enumerate(messages)
        ]
        (skill_data / "queue.json").write_text(json.dumps(queue))

    def _statuses(self, skill_data):
        queue = json.loads((skill_data / "queue.json").read_text())
        return {item["message"]: item["status"] for item in queue}

    def test_marks_several_items(self, skill_data):
        self._queue(skill_data, ["first", "second", "third"])
        assert _run_script(skill_data, "done.py", ["1", "3"]).returncode == 0
        assert self._statuses(skill_data) == {
            "first": "done", "second": "pending", "third": "done",
        }

    def test_list_get_and_done_share_pending_order(self, skill_data):
        """Every list number selects the same item in done; get agrees on order."""
        recent_ts = datetime.now(timezone.utc).isoformat()
        older_ts = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        queue = [
            {"message": "curious item", "timestamp": recent_ts,
             "status": "pending", "priority": "curious"},
            {"message": "newer normal", "timestamp": recent_ts,
             "status": "pending", "priority": "normal"},
            {"message": "simmering item", "timestamp": recent_ts,
             "status": "pending", "priority": "simmering"},
            {"message": "urgent item", "timestamp": recent_ts,
             "status": "pending", "priority": "urgent"},
            {"message": "older normal", "timestamp": older_ts,
             "status": "pending", "priority": "normal"},
            {"message": "tied normal", "timestamp": older_ts,
             "status": "pending", "priority": "normal"},
            {"message": "resolved item", "timestamp": older_ts,
             "status": "done", "priority": "urgent"},
            {"message": "legacy resolved item", "timestamp": older_ts,
             "status": "delivered", "priority": "urgent"},
        ]
        queue_path = skill_data / "queue.json"
        queue_path.write_text(json.dumps(queue))
        listed = _run_script(skill_data, "list.py")
        assert listed.returncode == 0
        assert listed.stderr == ""
        assert listed.stdout.splitlines()[0] == "6 pending item(s):"
        lines = listed.stdout.splitlines()[1:]
        messages = [line.rsplit("] ", 1)[1] for line in lines]
        assert messages == [
            "urgent item", "older normal", "tied normal", "newer normal",
            "curious item", "simmering item",
        ]
        for number, line in enumerate(lines, 1):
            assert line.startswith(f"  {number}. ")

        assert "[urgent]" in lines[0]

        fetched = _run_script(skill_data, "get.py")
        assert fetched.returncode == 0
        assert fetched.stderr == ""
        assert fetched.stdout.splitlines()[1].startswith("- [urgent] ")
        assert fetched.stdout.splitlines()[0] == "Carry-over from previous sessions:"
        assert [line.rsplit("] ", 1)[1] for line in fetched.stdout.splitlines()[1:]] == messages

        for number, message in enumerate(messages, 1):
            queue_path.write_text(json.dumps(queue))
            result = _run_script(skill_data, "done.py", [str(number)])
            assert result.returncode == 0
            assert result.stderr == ""
            assert result.stdout == f"Done: {message}\n5 pending item(s) left.\n"
            expected = {item["message"]: item["status"] for item in queue}
            expected[message] = "done"
            assert self._statuses(skill_data) == expected

    def test_an_out_of_range_number_changes_nothing(self, skill_data):
        """Partial application would be worse than refusing the whole request."""
        self._queue(skill_data, ["first", "second"])
        result = _run_script(skill_data, "done.py", ["1", "9"])
        assert result.returncode != 0
        assert "no item 9" in result.stderr
        assert self._statuses(skill_data) == {
            "first": "pending", "second": "pending",
        }

    def test_rejects_a_non_number(self, skill_data):
        self._queue(skill_data, ["first"])
        result = _run_script(skill_data, "done.py", ["second"])
        assert result.returncode != 0
        assert "not a number" in result.stderr
        assert self._statuses(skill_data) == {"first": "pending"}

    def test_rejects_zero_and_negative(self, skill_data):
        self._queue(skill_data, ["first"])
        for arg in ("0", "-1"):
            result = _run_script(skill_data, "done.py", [arg])
            assert result.returncode != 0
            assert "start at 1" in result.stderr
        assert self._statuses(skill_data) == {"first": "pending"}

    def test_requires_an_argument(self, skill_data):
        self._queue(skill_data, ["first"])
        result = _run_script(skill_data, "done.py")
        assert result.returncode != 0
        assert "at least one item number" in result.stderr
        assert self._statuses(skill_data) == {"first": "pending"}

    def test_repeated_number_is_not_counted_twice(self, skill_data):
        self._queue(skill_data, ["first", "second"])
        result = _run_script(skill_data, "done.py", ["1", "1"])
        assert result.returncode == 0
        assert result.stdout.count("Done:") == 1
        assert self._statuses(skill_data) == {"first": "done", "second": "pending"}

    def test_no_queue_file(self, skill_data):
        result = _run_script(skill_data, "done.py", ["1"])
        assert result.returncode == 0
        assert "No carry-over items." in result.stdout

    def test_nothing_pending(self, skill_data):
        queue = [
            {"message": "old", "timestamp": "2026-01-01T00:00:00+00:00",
             "status": "done", "priority": "normal"},
        ]
        (skill_data / "queue.json").write_text(json.dumps(queue))
        result = _run_script(skill_data, "done.py", ["1"])
        assert result.returncode == 0
        assert "No pending carry-over items." in result.stdout


class TestItemsPersistUntilDone:
    """Items stay pending across turns until done resolves them."""

    def test_get_repeated_across_sessions_keeps_returning_the_item(self, skill_data):
        _run_script(skill_data, "add.py", ["chase the invoice"])
        for _ in range(3):
            result = _run_script(skill_data, "get.py")
            assert result.returncode == 0
            assert "chase the invoice" in result.stdout

        assert _run_script(skill_data, "done.py", ["1"]).returncode == 0
        result = _run_script(skill_data, "get.py")
        assert result.returncode == 0
        assert result.stdout == ""


class TestLifecycle:
    def test_add_list_get_clear_cycle(self, skill_data):
        _run_script(skill_data, "add.py", ["message one"])
        _run_script(skill_data, "add.py", ["--priority", "urgent", "message two"])

        list_result = _run_script(skill_data, "list.py")
        assert "2 pending" in list_result.stdout

        get_result = _run_script(skill_data, "get.py")
        assert "message one" in get_result.stdout
        assert "message two" in get_result.stdout

        queue = json.loads((skill_data / "queue.json").read_text())
        assert [(item["message"], item["status"]) for item in queue] == [
            ("message one", "pending"), ("message two", "pending"),
        ]

        clear_result = _run_script(skill_data, "clear.py")
        assert "Marked all 2 pending item(s) done." in clear_result.stdout

        list_final = _run_script(skill_data, "list.py")
        assert "No pending" in list_final.stdout
