"""Tests for faff export."""

import json
import sqlite3
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from faffmonkey.cli import export
from faffmonkey.cli.__main__ import build_parser, cmd_export
from faffmonkey.cli.export import run_export
from faffmonkey.runtime.session import MAIN_SESSION_KEY, SessionStore


def _init_db(db_path: Path) -> sqlite3.Connection:
    store = SessionStore(db_path)
    store.close()
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _seed_session(
    conn: sqlite3.Connection,
    session_id: str = "sess-1",
    active: int = 1,
    channel_id: str = MAIN_SESSION_KEY,
    updated_at: str = "2026-01-01T00:00:00Z",
    created_at: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO sessions (id, channel_id, active, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (session_id, channel_id, active, created_at or updated_at, updated_at),
    )
    conn.commit()


def _seed_messages(conn: sqlite3.Connection, session_id: str, messages: list[dict]) -> None:
    for i, msg in enumerate(messages):
        conn.execute(
            "INSERT INTO messages (id, session_id, role, content, tool_calls, tool_call_id, timestamp, images, compacted) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                f"msg-{session_id}-{i}",
                session_id,
                msg["role"],
                msg.get("content"),
                json.dumps(msg["tool_calls"]) if msg.get("tool_calls") else None,
                msg.get("tool_call_id"),
                msg.get("timestamp", f"2026-01-01T00:00:{i:02d}Z"),
                json.dumps(msg["images"]) if msg.get("images") else None,
                msg.get("compacted", 0),
            ),
        )
    conn.commit()


class TestExportOpenaiFormat:
    def test_exports_role_and_content(self, tmp_path):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        conn = _init_db(state_dir / "sessions.db")
        _seed_session(conn)
        _seed_messages(conn, "sess-1", [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi there"},
        ])
        conn.close()

        result = run_export(state_dir, "sess-1", "openai", None)
        assert result == 0

    def test_openai_format_structure(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        conn = _init_db(state_dir / "sessions.db")
        _seed_session(conn)
        _seed_messages(conn, "sess-1", [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi there"},
        ])
        conn.close()

        run_export(state_dir, "sess-1", "openai", None)
        captured = capsys.readouterr()
        data = json.loads(captured.out)

        assert isinstance(data, list)
        assert len(data) == 2
        assert data[0] == {"role": "user", "content": "hello"}
        assert data[1] == {"role": "assistant", "content": "hi there"}

    def test_openai_format_includes_tool_calls(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        conn = _init_db(state_dir / "sessions.db")
        _seed_session(conn)
        tc = [{"id": "tc-1", "name": "shell_exec", "arguments": {"cmd": "ls"}}]
        _seed_messages(conn, "sess-1", [
            {"role": "assistant", "content": "running", "tool_calls": tc},
            {"role": "tool", "content": "file.txt", "tool_call_id": "tc-1"},
        ])
        conn.close()

        run_export(state_dir, "sess-1", "openai", None)
        data = json.loads(capsys.readouterr().out)

        assert data[0]["tool_calls"] == tc
        assert data[1]["tool_call_id"] == "tc-1"

    def test_openai_format_null_content_becomes_empty_string(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        conn = _init_db(state_dir / "sessions.db")
        _seed_session(conn)
        _seed_messages(conn, "sess-1", [
            {"role": "assistant"},
        ])
        conn.close()

        run_export(state_dir, "sess-1", "openai", None)
        data = json.loads(capsys.readouterr().out)
        assert data[0]["content"] == ""


class TestExportJsonFormat:
    def test_json_format_preserves_raw_fields(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        conn = _init_db(state_dir / "sessions.db")
        _seed_session(conn)
        _seed_messages(conn, "sess-1", [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi"},
        ])
        conn.close()

        run_export(state_dir, "sess-1", "json", None)
        data = json.loads(capsys.readouterr().out)

        assert isinstance(data, list)
        assert len(data) == 2
        assert data[0]["role"] == "user"
        assert data[0]["content"] == "hello"
        assert data[0]["timestamp"] is not None

    def test_json_format_includes_null_fields(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        conn = _init_db(state_dir / "sessions.db")
        _seed_session(conn)
        _seed_messages(conn, "sess-1", [
            {"role": "user", "content": "hello"},
        ])
        conn.close()

        run_export(state_dir, "sess-1", "json", None)
        data = json.loads(capsys.readouterr().out)

        assert "tool_calls" in data[0]
        assert data[0]["tool_calls"] is None
        assert "tool_call_id" in data[0]
        assert data[0]["tool_call_id"] is None


class TestExportSessionSelection:
    def test_specific_session_by_id(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        conn = _init_db(state_dir / "sessions.db")
        _seed_session(conn, session_id="sess-1")
        _seed_session(conn, session_id="sess-2", updated_at="2026-01-02T00:00:00Z")
        _seed_messages(conn, "sess-1", [{"role": "user", "content": "from session 1"}])
        _seed_messages(conn, "sess-2", [{"role": "user", "content": "from session 2"}])
        conn.close()

        run_export(state_dir, "sess-1", "openai", None)
        data = json.loads(capsys.readouterr().out)

        assert len(data) == 1
        assert data[0]["content"] == "from session 1"

    def test_default_uses_active_main_session(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        conn = _init_db(state_dir / "sessions.db")
        _seed_session(conn, session_id="old", updated_at="2026-01-01T00:00:00Z")
        _seed_session(conn, session_id="new", updated_at="2026-01-02T00:00:00Z")
        _seed_messages(conn, "old", [{"role": "user", "content": "old msg"}])
        _seed_messages(conn, "new", [{"role": "user", "content": "new msg"}])
        conn.close()

        run_export(state_dir, None, "openai", None)
        data = json.loads(capsys.readouterr().out)

        assert len(data) == 1
        assert data[0]["content"] == "new msg"

    def test_default_ignores_inactive_sessions(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        conn = _init_db(state_dir / "sessions.db")
        _seed_session(conn, session_id="inactive", active=0, updated_at="2026-01-02T00:00:00Z")
        _seed_session(conn, session_id="active", active=1, updated_at="2026-01-01T00:00:00Z")
        _seed_messages(conn, "inactive", [{"role": "user", "content": "inactive"}])
        _seed_messages(conn, "active", [{"role": "user", "content": "active"}])
        conn.close()

        run_export(state_dir, None, "openai", None)
        data = json.loads(capsys.readouterr().out)

        assert data[0]["content"] == "active"

    def test_default_uses_main_session_despite_newer_group(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        conn = _init_db(state_dir / "sessions.db")
        _seed_session(conn, session_id="group", channel_id="telegram:12345", updated_at="2026-01-02T00:00:00Z")
        _seed_session(conn, session_id="main", channel_id="main", updated_at="2026-01-01T00:00:00Z")
        _seed_messages(conn, "group", [{"role": "user", "content": "group"}])
        _seed_messages(conn, "main", [{"role": "user", "content": "main"}])
        conn.close()

        result = run_export(state_dir, None, "openai", None)
        captured = capsys.readouterr()

        assert result == 0
        assert captured.err == ""
        assert json.loads(captured.out) == [{"role": "user", "content": "main"}]

    def test_default_fails_when_only_group_session_is_active(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        conn = _init_db(state_dir / "sessions.db")
        _seed_session(conn, session_id="group", channel_id="telegram:12345")
        _seed_messages(conn, "group", [{"role": "user", "content": "group"}])
        conn.close()

        result = run_export(state_dir, None, "openai", None)
        captured = capsys.readouterr()

        assert result == 1
        assert captured.out == ""
        assert captured.err == "No active main session found.\n"


class TestExportErrors:
    def test_no_active_session_exits_nonzero(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        conn = _init_db(state_dir / "sessions.db")
        conn.close()

        result = run_export(state_dir, None, "openai", None)
        assert result == 1
        assert "No active main session" in capsys.readouterr().err

    def test_missing_session_id_exits_nonzero(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        conn = _init_db(state_dir / "sessions.db")
        conn.close()

        result = run_export(state_dir, "nonexistent", "openai", None)
        assert result == 1
        assert "not found" in capsys.readouterr().err

    def test_missing_db_exits_nonzero(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()

        result = run_export(state_dir, None, "openai", None)
        assert result == 1
        assert "No sessions database" in capsys.readouterr().err


class TestExportOutput:
    def test_output_to_file(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        conn = _init_db(state_dir / "sessions.db")
        _seed_session(conn)
        _seed_messages(conn, "sess-1", [
            {"role": "user", "content": "hello"},
        ])
        conn.close()

        out_file = tmp_path / "out" / "export.json"
        result = run_export(state_dir, "sess-1", "openai", str(out_file))
        assert result == 0
        assert out_file.exists()

        data = json.loads(out_file.read_text())
        assert len(data) == 1
        assert data[0]["content"] == "hello"

        stderr = capsys.readouterr().err
        assert "Exported 1 messages" in stderr

    def test_stdout_when_no_output(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        conn = _init_db(state_dir / "sessions.db")
        _seed_session(conn)
        _seed_messages(conn, "sess-1", [
            {"role": "user", "content": "hello"},
        ])
        conn.close()

        result = run_export(state_dir, "sess-1", "openai", None)
        assert result == 0

        captured = capsys.readouterr()
        data = json.loads(captured.out)
        assert len(data) == 1
        assert captured.err == ""

    def test_output_is_valid_indented_json(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        conn = _init_db(state_dir / "sessions.db")
        _seed_session(conn)
        _seed_messages(conn, "sess-1", [
            {"role": "user", "content": "hello"},
        ])
        conn.close()

        run_export(state_dir, "sess-1", "openai", None)
        raw = capsys.readouterr().out
        assert "  " in raw
        assert raw.endswith("\n")
        json.loads(raw)


def test_list_sessions_with_config_timezone_and_retention(tmp_path, capsys):
    """All sessions and messages appear in creation order, including compacted rows."""
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "config.json").write_text(json.dumps({
        "models": {"main": {
            "provider": "ollama-local", "model": "llama3",
            "base_url": "http://localhost:11434/v1",
        }},
        "timezone": "Asia/Bangkok",
        "memory": {"retain_days": 7},
    }))
    conn = _init_db(state_dir / "sessions.db")
    _seed_session(conn, "active-main", channel_id="main",
                  created_at="2026-10-20T00:00:00Z", updated_at="2026-10-23T00:00:00Z")
    _seed_session(conn, "empty", channel_id="cron:empty",
                  created_at="2026-10-22T00:00:00Z")
    _seed_session(conn, "retired-main", active=0, channel_id="main",
                  created_at="2026-10-19T00:00:00Z", updated_at="2026-10-24T00:00:00Z")
    _seed_session(conn, "group", channel_id="telegram:12345",
                  created_at="2026-10-21T00:00:00Z")
    _seed_messages(conn, "retired-main", [
        {"role": "assistant", "content": "last", "timestamp": "2026-10-20T03:58:59Z"},
        {"role": "user", "content": "first", "timestamp": "2026-10-19T20:00:43Z", "compacted": 1},
    ])
    _seed_messages(conn, "active-main", [
        {"role": "user", "content": "hello", "timestamp": "2026-10-20T20:00:01Z"},
        {"role": "assistant", "content": "hi", "timestamp": "2026-10-21T01:02:03Z"},
    ])
    _seed_messages(conn, "group", [
        {"role": "user", "content": "group", "timestamp": "2026-10-21T20:00:00Z"},
    ])
    conn.close()

    args = build_parser().parse_args(["export", "--list", "--state-dir", str(state_dir)])
    with pytest.raises(SystemExit) as exc:
        cmd_export(args)
    assert exc.value.code == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out.splitlines() == [
        "retired-main  main  retired  2026-10-20 03:00  2026-10-20 10:58  2 messages",
        "active-main  main  active  2026-10-21 03:00  2026-10-21 08:02  2 messages",
        "group  telegram:12345  active  2026-10-22 03:00  2026-10-22 03:00  1 messages",
        "empty  cron:empty  active  -  -  0 messages",
        "Retired sessions and compacted messages are deleted after 7 days (retain_days).",
    ]


@pytest.mark.parametrize(("retain_days", "retention_line"), [
    (7, "Retired sessions and compacted messages are deleted after 7 days (retain_days)."),
    (0, "Retired sessions and compacted messages are kept (retain_days is 0)."),
])
def test_list_empty_database(tmp_path, capsys, retain_days, retention_line):
    """An empty database still reports the configured retention policy."""
    conn = _init_db(tmp_path / "sessions.db")
    conn.close()

    result = export.run_export_list(tmp_path, ZoneInfo("Asia/Bangkok"), retain_days)

    assert result == 0
    captured = capsys.readouterr()
    assert captured.out.splitlines() == ["No sessions.", retention_line]
    assert captured.err == ""


def test_list_missing_database(tmp_path, capsys):
    """Listing a missing database fails without creating it."""
    result = export.run_export_list(tmp_path, ZoneInfo("UTC"), 7)

    assert result == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "No sessions database found.\n"
    assert not (tmp_path / "sessions.db").exists()


def test_list_and_session_are_mutually_exclusive(capsys):
    """Listing sessions and selecting an export cannot be requested together."""
    with pytest.raises(SystemExit) as exc:
        build_parser().parse_args(["export", "--list", "--session", "sess-1"])

    assert exc.value.code == 2
    error = capsys.readouterr().err
    assert "not allowed with argument" in error
    assert "--session" in error
    assert "--list" in error


@pytest.mark.parametrize("fmt", ["json", "openai"])
def test_export_includes_compacted_messages(tmp_path, capsys, fmt):
    """Both formats preserve every row; only json exposes boolean compaction flags."""
    conn = _init_db(tmp_path / "sessions.db")
    _seed_session(conn, active=0)
    _seed_messages(conn, "sess-1", [
        {"role": "system", "content": "earlier summary", "compacted": 1},
        {"role": "user", "content": "compacted text", "compacted": 1},
        {"role": "tool", "content": "orphaned result", "tool_call_id": "missing-call", "compacted": 1},
        {"role": "system", "content": "current summary"},
        {"role": "user", "content": "later question"},
        {"role": "assistant", "content": "remaining text"},
    ])
    conn.close()

    assert run_export(tmp_path, "sess-1", fmt, None) == 0
    data = json.loads(capsys.readouterr().out)
    assert [msg["content"] for msg in data] == [
        "earlier summary", "compacted text", "orphaned result",
        "current summary", "later question", "remaining text",
    ]
    assert [msg["role"] for msg in data] == ["system", "user", "tool", "system", "user", "assistant"]
    if fmt == "json":
        for msg, compacted in zip(data, (True, True, True, False, False, False), strict=True):
            assert msg["compacted"] is compacted
    else:
        assert all("compacted" not in msg for msg in data)


def test_plain_export_needs_no_config(tmp_path, capsys):
    """The CLI can export the active session without a config file."""
    conn = _init_db(tmp_path / "sessions.db")
    _seed_session(conn)
    _seed_messages(conn, "sess-1", [{"role": "user", "content": "hello"}])
    conn.close()

    args = build_parser().parse_args(["export", "--state-dir", str(tmp_path)])
    with pytest.raises(SystemExit) as exc:
        cmd_export(args)

    assert exc.value.code == 0
    assert json.loads(capsys.readouterr().out) == [{"role": "user", "content": "hello"}]
    assert not (tmp_path / "config.json").exists()
