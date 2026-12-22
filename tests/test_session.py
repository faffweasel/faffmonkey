import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest

from faffmonkey.runtime.session import SessionStore
from faffmonkey.types import Message, ToolCall, message_to_dict


@pytest.fixture
def store(tmp_path):
    s = SessionStore(tmp_path / "test.db")
    yield s
    s.close()


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "test.db"


class TestDeleteMessages:
    def test_only_named_rows_in_the_named_session_are_deleted(
        self, store: SessionStore, db_path: Path,
    ) -> None:
        """Deletion preserves unnamed rows, foreign sessions and the session itself."""
        session = store.get_or_create_main_session("main")
        other = store.get_or_create_main_session("telegram:room")
        user = store.append_message(session.id, "user", "Keep this")
        compacted = store.append_message(session.id, "assistant", "Remove this too")
        reply = store.append_message(session.id, "assistant", "Remove this")
        foreign = store.append_message(other.id, "assistant", "Another conversation")
        store.mark_compacted(session.id, [compacted])

        store.delete_messages(session.id, [compacted, reply, foreign, "missing"])

        assert [m.id for m in store.get_history(session.id, include_compacted=True)] == [user]
        assert [m.id for m in store.get_history(other.id)] == [foreign]
        assert store.get_or_create_main_session("main").id == session.id
        with sqlite3.connect(db_path) as conn:
            assert {row[0] for row in conn.execute("SELECT id FROM messages")} == {user, foreign}

    def test_empty_selection_deletes_nothing(self, store: SessionStore) -> None:
        """An empty selection preserves all messages."""
        session = store.get_or_create_main_session("main")
        store.append_message(session.id, "user", "Keep this")
        before = store.get_history(session.id)

        store.delete_messages(session.id, [])

        assert store.get_history(session.id) == before

    def test_deletion_participates_in_the_callers_transaction(self, store: SessionStore) -> None:
        """Rolling back a caller's transaction restores its deleted messages."""
        session = store.get_or_create_main_session("main")
        message = store.append_message(session.id, "assistant", "Keep on rollback")
        before = store.get_history(session.id)
        store.begin()
        store.delete_messages(session.id, [message])
        assert store.get_history(session.id) == []

        store.rollback()

        assert store.get_history(session.id) == before


class TestRollbackJournalMode:
    def test_delete_journal_mode_enabled(self, db_path):
        store = SessionStore(db_path)
        conn = sqlite3.connect(str(db_path))
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        conn.close()
        store.close()
        assert mode == "delete"

class TestSchemaVersioning:
    def test_existing_database_preserves_history_and_session_lifecycle(
        self, db_path,
    ):
        """Session operations preserve history and lifecycle in an existing database."""
        conn = sqlite3.connect(str(db_path))
        conn.executescript("""\
            CREATE TABLE schema_version (version INTEGER NOT NULL);
            INSERT INTO schema_version (version) VALUES (1);
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY,
                channel_id TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                daily_note_at TEXT
            );
            CREATE TABLE messages (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL REFERENCES sessions(id),
                role TEXT NOT NULL,
                content TEXT,
                tool_calls TEXT,
                tool_call_id TEXT,
                timestamp TEXT NOT NULL,
                images TEXT,
                compacted INTEGER NOT NULL DEFAULT 0
            );
        """)
        timestamp = "2026-08-25T12:00:00+00:00"
        conn.execute(
            "INSERT INTO sessions (id, channel_id, created_at, updated_at) "
            "VALUES (?, ?, ?, ?)",
            ("session", "main", timestamp, timestamp),
        )
        conn.execute(
            "INSERT INTO messages (id, session_id, role, content, timestamp) "
            "VALUES (?, ?, ?, ?, ?)",
            ("message", "session", "user", "Keep this history.", timestamp),
        )
        conn.commit()
        conn.close()

        store = SessionStore(db_path)
        try:
            assert store.get_or_create_main_session("main").id == "session"
            assert store.get_history("session") == [Message(
                role="user", content="Keep this history.", timestamp=timestamp,
            )]
            store.append_message("session", "assistant", "New reply.")
            store.begin()
            store.deactivate_session("session")
            replacement = store.get_or_create_main_session("main")
            store.commit()
            assert replacement.id != "session"
            assert replacement.active
            assert store.get_history(replacement.id) == []
            assert store._conn.execute(
                "SELECT active FROM sessions WHERE id = ?", ("session",),
            ).fetchone()[0] == 0
            assert [m.content for m in store.get_history("session")] == [
                "Keep this history.", "New reply.",
            ]
        finally:
            store.close()

    def test_compacted_upgrade_preserves_existing_history(self, db_path):
        """Adding compaction state preserves conversations and defaults messages to zero."""
        conn = sqlite3.connect(str(db_path))
        conn.executescript("""\
            CREATE TABLE schema_version (version INTEGER NOT NULL);
            INSERT INTO schema_version (version) VALUES (1);
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY,
                channel_id TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                daily_note_at TEXT
            );
            CREATE INDEX idx_sessions_active ON sessions(channel_id, active);
            CREATE TABLE messages (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL REFERENCES sessions(id),
                role TEXT NOT NULL,
                content TEXT,
                tool_calls TEXT,
                tool_call_id TEXT,
                timestamp TEXT NOT NULL,
                images TEXT
            );
            CREATE INDEX idx_messages_session ON messages(session_id, timestamp);
        """)
        timestamp = "2026-08-25T12:00:00+00:00"
        conn.execute(
            "INSERT INTO sessions (id, channel_id, created_at, updated_at) "
            "VALUES (?, ?, ?, ?)",
            ("session", "main", timestamp, timestamp),
        )
        conn.execute(
            "INSERT INTO messages (id, session_id, role, content, timestamp, images) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("message", "session", "user", "Keep this history.", timestamp,
             '["shared/inbox/photo.png"]'),
        )
        conn.commit()
        conn.close()

        store = SessionStore(db_path)
        try:
            assert store.get_or_create_main_session("main").id == "session"
            assert store.get_history("session") == [Message(
                role="user", content="Keep this history.", timestamp=timestamp,
                images=["shared/inbox/photo.png"],
            )]
            row = store._conn.execute(
                "SELECT compacted FROM messages WHERE id = ?", ("message",),
            ).fetchone()
            assert row[0] == 0
        finally:
            store.close()

    def test_concurrent_openers_can_upgrade_compacted(self, db_path):
        """Channel and scheduler startup can add compaction state to the same database."""
        store = SessionStore(db_path)
        store.close()
        conn = sqlite3.connect(str(db_path))
        conn.execute("ALTER TABLE messages DROP COLUMN compacted")
        conn.commit()
        conn.close()
        ready = threading.Barrier(2)
        begin = SessionStore.begin

        def concurrent_begin(store):
            ready.wait(timeout=5)
            begin(store)

        def open_store():
            store = SessionStore(db_path)
            try:
                columns = store._conn.execute("PRAGMA table_info(messages)").fetchall()
                assert "compacted" in {row[1] for row in columns}
            finally:
                store.close()

        with patch.object(SessionStore, "begin", new=concurrent_begin):
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(open_store) for _ in range(2)]
                for future in futures:
                    future.result(timeout=10)


class TestSessionCRUD:
    def test_different_channels_get_different_sessions(self, store):
        """Each conversation key creates and resumes its own active session."""
        s1 = store.get_or_create_main_session("cli")
        s2 = store.get_or_create_main_session("telegram")
        assert (s1.channel_id, s2.channel_id) == ("cli", "telegram")
        assert s1.active is True and s2.active is True
        assert s1.id and s2.id
        assert s1.id != s2.id
        assert store.get_or_create_main_session("cli").id == s1.id
        assert store.get_or_create_main_session("telegram").id == s2.id


class TestMessagePersistence:
    def test_stored_id_does_not_change_equality_or_provider_payload(self, store):
        """Row identity is local metadata, not message content or provider input."""
        session = store.get_or_create_main_session("cli")
        message_id = store.append_message(session.id, "user", "hello")
        message = store.get_history(session.id)[0]
        unstored = Message(role="user", content="hello", timestamp=message.timestamp)
        assert message.id == message_id
        assert unstored.id is None
        assert message == unstored
        assert message_to_dict(message) == {"role": "user", "content": "hello"}

    def test_count_and_history_agree_for_each_view(self, store):
        """Counts and history describe the same session and compaction view."""
        session = store.get_or_create_main_session("cli")
        other = store.get_or_create_main_session("telegram")
        first = store.append_message(session.id, "user", "summarised")
        second = store.append_message(session.id, "assistant", "recent")
        foreign = store.append_message(other.id, "user", "another session")
        store.mark_compacted(session.id, [first, foreign])

        assert [m.id for m in store.get_history(session.id, include_compacted=True)] == [first, second]
        assert store.message_count(session.id, include_compacted=True) == 2
        assert [m.id for m in store.get_history(session.id, include_compacted=False)] == [second]
        assert store.message_count(session.id, include_compacted=False) == 1
        assert [m.id for m in store.get_history(session.id)] == [second]
        assert store.message_count(session.id) == 1
        assert [m.id for m in store.get_history(other.id)] == [foreign]
        assert [m.content for m in store.get_history(other.id)] == ["another session"]
        assert store.message_count(other.id, include_compacted=True) == 1

    def test_marking_is_not_limited_by_batch_size(self, store, tmp_path):
        """A head larger than SQLite's parameter limit is marked and committed in full."""
        session = store.get_or_create_main_session("cli")
        ids = [store.append_message(session.id, "user", f"message {i}") for i in range(10)]
        limit = store._conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 3)
        try:
            store.mark_compacted(session.id, ids)
        finally:
            store._conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, limit)
        assert store.get_history(session.id) == []
        with sqlite3.connect(tmp_path / "test.db") as conn:
            assert conn.execute(
                "SELECT COUNT(*) FROM messages WHERE session_id = ? AND compacted = 1",
                (session.id,),
            ).fetchone()[0] == len(ids)

    def test_append_with_tool_calls(self, store):
        """Every call and its result retain their content, arguments and linking IDs."""
        session = store.get_or_create_main_session("cli")
        calls = [
            ToolCall(id="tc1", name="shell_exec", arguments={"command": "ls"}),
            ToolCall(id="tc2", name="file_read", arguments={"path": "notes/日記.md"}),
        ]
        store.append_message(session.id, "assistant", "checking", tool_calls=calls,
                             timestamp="2026-10-19T10:00:00+00:00")
        store.append_message(session.id, "tool", "file listing", tool_call_id="tc1",
                             timestamp="2026-10-19T10:00:01+00:00")
        store.append_message(session.id, "tool", "日記", tool_call_id="tc2",
                             timestamp="2026-10-19T10:00:02+00:00")

        assert store.get_history(session.id) == [
            Message(role="assistant", content="checking", tool_calls=calls,
                    timestamp="2026-10-19T10:00:00+00:00"),
            Message(role="tool", content="file listing", tool_call_id="tc1",
                    timestamp="2026-10-19T10:00:01+00:00"),
            Message(role="tool", content="日記", tool_call_id="tc2",
                    timestamp="2026-10-19T10:00:02+00:00"),
        ]

    def test_history_ordered_by_timestamp(self, store):
        """History follows message time even when messages arrive out of order."""
        session = store.get_or_create_main_session("cli")
        store.append_message(session.id, "assistant", "second", timestamp="2026-10-19T10:00:01+00:00")
        store.append_message(session.id, "user", "third", timestamp="2026-10-19T10:00:02+00:00")
        store.append_message(session.id, "user", "first", timestamp="2026-10-19T10:00:00+00:00")

        history = store.get_history(session.id)
        contents = [m.content for m in history]
        assert contents == ["first", "second", "third"]


def test_interrupted_calls_are_answered_beside_the_call(store):
    """Each unanswered call gets one result before the next message, though ids repeat between turns."""
    session = store.get_or_create_main_session("main").id
    room = store.get_or_create_main_session("telegram:room").id
    retired = store.get_or_create_main_session("discord:room").id
    call_a, call_b = ToolCall("a", "file_read", {}), ToolCall("b", "shell_exec", {})
    store.append_message(session, "assistant", tool_calls=[call_a, call_b])
    store.append_message(session, "tool", "Read.", tool_call_id="a")
    store.append_message(session, "user", "Still there?")
    store.append_message(session, "assistant", tool_calls=[call_b])
    store.append_message(session, "tool", "Ran.", tool_call_id="b")
    store.append_message(room, "assistant", tool_calls=[call_a])
    store.append_message(retired, "assistant", tool_calls=[call_a])
    store.deactivate_session(retired)

    store.answer_interrupted_calls()
    store.answer_interrupted_calls()

    interrupted = "[error: faffmonkey stopped before this result was saved; the tool may have run]"
    assert [(m.role, m.tool_call_id, m.content) for m in store.get_history(session)] == [
        ("assistant", None, ""),
        ("tool", "b", interrupted),
        ("tool", "a", "Read."),
        ("user", None, "Still there?"),
        ("assistant", None, ""),
        ("tool", "b", "Ran."),
    ]
    assert [(m.role, m.tool_call_id) for m in store.get_history(room)] == [("assistant", None), ("tool", "a")]
    assert [m.role for m in store.get_history(retired)] == ["assistant"]


class TestRetiredSessions:
    def test_messages_since_span_sessions_and_preserve_all_rows(self, store):
        """A key's unsettled history includes retired and compacted rows in time order."""
        since = "2026-10-19T10:00:00+00:00"
        deleted = store.get_or_create_main_session("main")
        store.append_message(deleted.id, "user", "cleared", timestamp="2026-10-19T16:00:00+00:00")
        store.delete_session(deleted.id)

        retired = store.get_or_create_main_session("main")
        compacted = store.append_message(
            retired.id, "user", "compacted", timestamp="2026-10-19T12:00:00+00:00",
        )
        store.mark_compacted(retired.id, [compacted])
        store.append_message(retired.id, "user", "at cutoff", timestamp=since)
        store.append_message(
            retired.id, "user", "before cutoff", timestamp="2026-10-19T09:00:00+00:00",
        )
        summary = store.append_message(
            retired.id, "system", "summary", timestamp="2026-10-19T14:00:00+00:00",
        )
        store.deactivate_session(retired.id)

        another = store.get_or_create_main_session("main")
        calls = [ToolCall(id="call", name="file_read", arguments={"path": "note.md"})]
        assistant = store.append_message(
            another.id, "assistant", tool_calls=calls, timestamp="2026-10-19T13:00:00+00:00",
        )
        store.deactivate_session(another.id)
        live = store.get_or_create_main_session("main")
        tool = store.append_message(
            live.id, "tool", "note", tool_call_id="call", timestamp="2026-10-19T15:00:00+00:00",
        )
        user = store.append_message(
            live.id, "user", "live", images=["shared/inbox/photo.png"],
            timestamp="2026-10-19T11:00:00+00:00",
        )
        group = store.get_or_create_main_session("telegram:group")
        store.append_message(group.id, "user", "private group", timestamp="2026-10-19T12:30:00+00:00")

        messages = store.get_messages_since("main", since)
        assert [m.id for m in messages] == [user, compacted, assistant, summary, tool]
        assert messages == [
            Message(role="user", content="live", timestamp="2026-10-19T11:00:00+00:00",
                    images=["shared/inbox/photo.png"]),
            Message(role="user", content="compacted", timestamp="2026-10-19T12:00:00+00:00"),
            Message(role="assistant", tool_calls=calls, timestamp="2026-10-19T13:00:00+00:00"),
            Message(role="system", content="summary", timestamp="2026-10-19T14:00:00+00:00"),
            Message(role="tool", content="note", tool_call_id="call",
                    timestamp="2026-10-19T15:00:00+00:00"),
        ]
        assert [m.content for m in store.get_messages_since("telegram:group", since)] == [
            "private group",
        ]
        assert store.get_messages_since("missing", since) == []

    def test_retired_session_ids_filter_key_cutoff_and_order(self, store):
        """Catch-up returns only retired sessions for the key, oldest first, including midnight."""
        ids = []
        for timestamp in [
            "2026-10-20T02:00:00+00:00",
            "2026-10-19T23:59:59+00:00",
            "2026-10-20T00:00:00+00:00",
        ]:
            session = store.get_or_create_main_session("main")
            ids.append(session.id)
            with patch.object(store, "_now", return_value=timestamp):
                store.deactivate_session(session.id)
        other = store.get_or_create_main_session("telegram:group")
        store.deactivate_session(other.id)
        store.get_or_create_main_session("main")
        assert store.retired_session_ids("main", "2026-10-20T00:00:00+00:00") == [
            ids[2], ids[0],
        ]


class TestSessionResume:
    def test_resume_after_reopen(self, db_path):
        """Restart resumes the active session with both sides of its conversation intact."""
        s1 = SessionStore(db_path)
        session = s1.get_or_create_main_session("cli")
        s1.append_message(session.id, "user", "before restart", timestamp="2026-10-19T10:00:00+00:00")
        s1.append_message(session.id, "assistant", "noted", timestamp="2026-10-19T10:00:01+00:00")
        original_id = session.id
        s1.close()

        s2 = SessionStore(db_path)
        resumed = s2.get_or_create_main_session("cli")
        assert resumed.id == original_id
        assert s2.get_history(resumed.id) == [
            Message(role="user", content="before restart", timestamp="2026-10-19T10:00:00+00:00"),
            Message(role="assistant", content="noted", timestamp="2026-10-19T10:00:01+00:00"),
        ]
        s2.close()


class TestCallerManagedTransaction:
    def test_begin_commit_groups_operations(self, store, db_path):
        """Compaction marks and appended messages become visible together at commit."""
        session = store.get_or_create_main_session("cli")
        message_id = store.append_message(session.id, "user", "before")
        store.begin()
        store.mark_compacted(session.id, [message_id])
        store.append_message(session.id, "system", "summary")
        store.append_message(session.id, "user", "recent")
        with sqlite3.connect(db_path) as observer:
            assert observer.execute(
                "SELECT content, compacted FROM messages WHERE session_id = ? ORDER BY timestamp",
                (session.id,),
            ).fetchall() == [("before", 0)]
        store.commit()
        with sqlite3.connect(db_path) as observer:
            assert observer.execute(
                "SELECT content, compacted FROM messages WHERE session_id = ? ORDER BY timestamp",
                (session.id,),
            ).fetchall() == [("before", 1), ("summary", 0), ("recent", 0)]
        assert [m.content for m in store.get_history(session.id)] == ["summary", "recent"]

    def test_rollback_reverts_all(self, store):
        session = store.get_or_create_main_session("cli")
        message_id = store.append_message(session.id, "user", "keeper")
        store.begin()
        store.mark_compacted(session.id, [message_id])
        store.append_message(session.id, "system", "should vanish")
        store.rollback()
        history = store.get_history(session.id)
        assert len(history) == 1
        assert history[0].content == "keeper"
        assert store.get_history(session.id, include_compacted=True) == history


@pytest.mark.parametrize("method, error, match", [
    ("get_or_create_main_session", sqlite3.OperationalError, "commit failed"),
    ("take_approval", sqlite3.OperationalError, "commit failed"),
    ("mark_compacted", sqlite3.OperationalError, "commit failed"),
    ("delete_messages", sqlite3.OperationalError, "commit failed"),
    ("append_message", UnicodeEncodeError, "surrogates not allowed"),
])
def test_own_transaction_failure_restores_data_and_ends_transaction(store, method, error, match):
    """A failed write or commit restores data and leaves the store usable."""
    session = store.get_or_create_main_session("main")
    message = store.append_message(session.id, "user", "keep")
    store.request_approval(session.id, ToolCall(id="ask", name="shell_exec", arguments={}), {})
    arguments = {
        "get_or_create_main_session": ("new",),
        "take_approval": (session.id,),
        "mark_compacted": (session.id, [message]),
        "delete_messages": (session.id, [message]),
        "append_message": (session.id, "assistant", "\ud800"),
    }
    before = list(store._conn.iterdump())
    with patch.object(store, "commit", side_effect=sqlite3.OperationalError("commit failed")):
        with pytest.raises(error, match=match):
            getattr(store, method)(*arguments[method])
    assert not store._in_transaction
    assert not store._conn.in_transaction
    assert list(store._conn.iterdump()) == before
    store.append_message(session.id, "assistant", "recovered")
    assert [m.content for m in store.get_history(session.id)] == ["keep", "recovered"]


@pytest.mark.parametrize("method", ["take_approval", "delete_expired"])
def test_consumption_and_retention_defer_to_the_callers_transaction(store, method):
    """The caller's rollback restores a consumed request or expired messages."""
    session = store.get_or_create_main_session("main")
    message = store.append_message(session.id, "user", "keep")
    store.mark_compacted(session.id, [message])
    store.request_approval(session.id, ToolCall(id="ask", name="shell_exec", arguments={}), {})
    before = list(store._conn.iterdump())
    store.begin()
    getattr(store, method)(session.id if method == "take_approval" else "9999")
    assert store._in_transaction and store._conn.in_transaction
    assert list(store._conn.iterdump()) != before
    store.rollback()
    assert list(store._conn.iterdump()) == before


class _FailingConn:
    """Wraps a real sqlite3.Connection, raising on a target SQL statement."""

    def __init__(self, real_conn: sqlite3.Connection, fail_on: str) -> None:
        self._real = real_conn
        self._fail_on = fail_on

    def execute(self, sql, *args, **kwargs):
        if sql == self._fail_on:
            raise sqlite3.OperationalError("disk I/O error")
        return self._real.execute(sql, *args, **kwargs)


class TestTransactionFlagClearedOnFailure:
    def test_rollback_failure_clears_in_transaction(self, store):
        store.get_or_create_main_session("cli")
        store.begin()
        assert store._in_transaction is True

        real_conn = store._conn
        with patch.object(store, "_conn", _FailingConn(real_conn, "ROLLBACK")):
            with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
                store.rollback()

        assert store._in_transaction is False
        real_conn.execute("ROLLBACK")

    def test_autocommit_resumes_after_failed_commit(self, store, db_path):
        """After a failed commit is rolled back, later appends persist independently."""
        session = store.get_or_create_main_session("cli")
        store.append_message(session.id, "user", "before transaction")

        store.begin()
        store.append_message(session.id, "user", "in transaction")

        real_conn = store._conn
        with patch.object(store, "_conn", _FailingConn(real_conn, "COMMIT")):
            with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
                store.commit()
        real_conn.execute("ROLLBACK")

        store.append_message(session.id, "user", "after failed commit")

        with sqlite3.connect(db_path) as observer:
            assert observer.execute(
                "SELECT content FROM messages WHERE session_id = ? ORDER BY timestamp",
                (session.id,),
            ).fetchall() == [("before transaction",), ("after failed commit",)]


class TestCrossThreadSafety:
    def test_two_threads_persist_messages(self, db_path):
        """Concurrent per-thread stores preserve every message in its own conversation."""
        init_store = SessionStore(db_path)
        init_store.close()
        ready = threading.Barrier(2)

        def _writer(channel_id: str) -> None:
            s = SessionStore(db_path)
            try:
                ready.wait(timeout=5)
                session = s.get_or_create_main_session(channel_id)
                for i in range(20):
                    s.append_message(session.id, "user", f"{channel_id} msg {i}")
            finally:
                s.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(_writer, channel) for channel in ("telegram", "discord")]
            for future in futures:
                future.result(timeout=10)

        verify = SessionStore(db_path)
        try:
            for channel in ("telegram", "discord"):
                session = verify.get_or_create_main_session(channel)
                assert [m.content for m in verify.get_history(session.id)] == [
                    f"{channel} msg {i}" for i in range(20)
                ]
        finally:
            verify.close()

    def test_close_one_store_other_still_works(self, db_path):
        store_a = SessionStore(db_path)
        store_b = SessionStore(db_path)

        session_a = store_a.get_or_create_main_session("chan-a")
        session_b = store_b.get_or_create_main_session("chan-b")

        store_a.append_message(session_a.id, "user", "from a")
        store_a.close()

        store_b.append_message(session_b.id, "user", "from b")
        history = store_b.get_history(session_b.id)
        assert len(history) == 1
        assert history[0].content == "from b"
        store_b.close()


class TestDailyNoteCursor:
    def test_cursor_is_per_session(self, store, db_path):
        """A saved cursor survives retirement and reopen without leaking into a new session."""
        a = store.get_or_create_main_session("cli")
        store.set_daily_note_at(a.id, "2026-08-25T12:00:00+00:00")
        store.deactivate_session(a.id)
        b = store.get_or_create_main_session("cli")
        assert b.id != a.id
        reopened = SessionStore(db_path)
        try:
            assert reopened.daily_note_at(a.id) == "2026-08-25T12:00:00+00:00"
            assert reopened.daily_note_at(b.id) is None
        finally:
            reopened.close()


class TestDeleteSession:
    def test_deletes_session_and_all_messages_persistently(self, store, tmp_path):
        """Deletion removes compacted and live rows without affecting another session."""
        session = store.get_or_create_main_session("cli")
        old = store.append_message(session.id, "user", "old")
        store.mark_compacted(session.id, [old])
        store.append_message(session.id, "assistant", "recent")
        other = store.get_or_create_main_session("telegram:group")
        store.append_message(other.id, "user", "keep")

        store.delete_session(session.id)
        with sqlite3.connect(tmp_path / "test.db") as conn:
            assert conn.execute("SELECT id FROM sessions WHERE id = ?", (session.id,)).fetchone() is None
            assert conn.execute("SELECT id FROM messages WHERE session_id = ?", (session.id,)).fetchall() == []
        assert [m.content for m in store.get_history(other.id)] == ["keep"]

    def test_delete_defers_to_the_callers_transaction(self, store):
        """Rolling back a caller's transaction restores the session and its messages."""
        session = store.get_or_create_main_session("cli")
        store.append_message(session.id, "user", "keep")
        history = store.get_history(session.id)
        store.begin()
        store.delete_session(session.id)
        assert store._conn.execute("SELECT id FROM sessions WHERE id = ?", (session.id,)).fetchone() is None
        assert store.get_history(session.id) == []
        store.append_message(store.get_or_create_main_session("other").id, "user", "discard")
        store.rollback()

        assert store.get_or_create_main_session("cli").id == session.id
        assert store.get_history(session.id) == history
        assert store._conn.execute("SELECT id FROM sessions WHERE channel_id = 'other'").fetchall() == []

    def test_failure_deleting_session_rolls_back_message_deletion(self, store):
        """A failed session deletion cannot leave its messages missing."""
        session = store.get_or_create_main_session("cli")
        store.append_message(session.id, "user", "keep")
        history = store.get_history(session.id)
        store._conn.execute(
            "CREATE TRIGGER reject_delete BEFORE DELETE ON sessions "
            "BEGIN SELECT RAISE(ABORT, 'cannot delete session'); END"
        )
        with pytest.raises(sqlite3.IntegrityError, match="cannot delete session"):
            store.delete_session(session.id)
        assert not store._in_transaction
        assert not store._conn.in_transaction
        assert store.get_history(session.id) == history
        assert store.get_or_create_main_session("cli").id == session.id


def test_retention_uses_retirement_time_and_only_expires_compacted_messages(store):
    """Old retirement expires a session; surviving sessions lose only old compacted rows."""
    cutoff = "2026-10-20T04:00:00+00:00"
    old = "2026-09-27T04:00:00+00:00"
    recent = "2026-10-26T04:00:00+00:00"
    retired = store.get_or_create_main_session("main")
    store.append_message(retired.id, "user", "old retired", timestamp=old)
    store.append_message(retired.id, "assistant", "recent but retired", timestamp=recent)
    store.deactivate_session(retired.id)
    recently_retired = store.get_or_create_main_session("recent-retired")
    live = store.get_or_create_main_session("main")
    group = store.get_or_create_main_session("telegram:group")
    for session in (recently_retired, live, group):
        store.append_message(session.id, "user", "old uncompacted", timestamp=old)
        compacted = store.append_message(session.id, "assistant", "old compacted", timestamp=old)
        store.mark_compacted(session.id, [compacted])
    for stamp in (cutoff, recent):
        compacted = store.append_message(live.id, "assistant", stamp, timestamp=stamp)
        store.mark_compacted(live.id, [compacted])
    store.deactivate_session(recently_retired.id)
    boundary = store.get_or_create_main_session("boundary")
    store.append_message(boundary.id, "user", "boundary retirement", timestamp=old)
    store.deactivate_session(boundary.id)
    store._conn.executemany("UPDATE sessions SET updated_at = ? WHERE id = ?", [
        (old, retired.id), (recent, recently_retired.id), (cutoff, boundary.id),
    ])
    store._conn.commit()

    assert store.delete_expired(cutoff) == (1, 5)
    assert store._conn.execute("SELECT id FROM sessions WHERE id = ?", (retired.id,)).fetchone() is None
    assert store.get_history(retired.id, include_compacted=True) == []
    for session in (recently_retired, group):
        assert [m.content for m in store.get_history(session.id, include_compacted=True)] == ["old uncompacted"]
    assert [m.content for m in store.get_history(live.id, include_compacted=True)] == [
        "old uncompacted", cutoff, recent,
    ]
    assert [m.content for m in store.get_history(boundary.id)] == ["boundary retirement"]
    assert store.get_or_create_main_session("main").id == live.id
    assert store.delete_expired(cutoff) == (0, 0)


@pytest.mark.parametrize("operation", ["retention", "clear"])
def test_deleted_message_bytes_are_erased_after_commit(tmp_path, operation):
    """Deleted content is overwritten in the live database once deletion is committed."""
    path = tmp_path / "sessions.db"
    store = SessionStore(path)
    try:
        session = store.get_or_create_main_session("main")
        distinctive = "private-retention-canary-7bb8f0c9" * 100
        message = store.append_message(
            session.id, "user", distinctive, timestamp="2026-09-27T04:00:00+00:00",
        )
        store.mark_compacted(session.id, [message])
        assert distinctive.encode() in path.read_bytes()
        if operation == "retention":
            assert store.delete_expired("2026-10-20T04:00:00+00:00") == (0, 1)
        else:
            store.delete_session(session.id)
        assert distinctive.encode() not in path.read_bytes()
        assert store._conn.execute("PRAGMA secure_delete").fetchone()[0] == 1
    finally:
        store.close()


def test_retention_failure_rolls_back_all_deletions(store):
    """A failed retention transaction preserves sessions and every message it would delete."""
    retired = store.get_or_create_main_session("main")
    store.append_message(retired.id, "user", "retired")
    store.deactivate_session(retired.id)
    live = store.get_or_create_main_session("main")
    message = store.append_message(live.id, "user", "compacted", timestamp="2026-09-27T04:00:00+00:00")
    store.mark_compacted(live.id, [message])
    store._conn.execute("UPDATE sessions SET updated_at = '2026-09-27T04:00:00+00:00' WHERE id = ?", (retired.id,))
    store._conn.commit()
    store._conn.execute(
        "CREATE TRIGGER reject_retention BEFORE DELETE ON sessions "
        "BEGIN SELECT RAISE(ABORT, 'cannot delete session'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="cannot delete session"):
        store.delete_expired("2026-10-20T04:00:00+00:00")
    assert not store._in_transaction
    assert not store._conn.in_transaction
    assert [m.content for m in store.get_history(retired.id)] == ["retired"]
    assert [m.content for m in store.get_history(live.id, include_compacted=True)] == ["compacted"]
    assert store._conn.execute("SELECT active FROM sessions WHERE id = ?", (retired.id,)).fetchone()[0] == 0


def test_rollover_capture_markers_cover_only_chunk_sessions_without_regression(store):
    """Settling advances participating main sessions, preserving newer capture markers."""
    before, through, after = [f"2026-10-19T{hour}:00:00+00:00" for hour in ("17", "18", "19")]
    retired = store.get_or_create_main_session("main")
    store.append_message(retired.id, "user", "Retired", timestamp=through)
    store.deactivate_session(retired.id)
    newer = store.get_or_create_main_session("main")
    store.append_message(newer.id, "assistant", "Already captured", timestamp=through)
    store.set_daily_note_at(newer.id, after)
    store.deactivate_session(newer.id)
    group = store.get_or_create_main_session("telegram:group")
    store.append_message(group.id, "user", "Group", timestamp=through)
    outside = store.get_or_create_main_session("main")
    store.append_message(outside.id, "user", "Outside", timestamp=before)
    store.append_message(outside.id, "user", "Outside", timestamp=after)
    store.deactivate_session(outside.id)
    nontext = store.get_or_create_main_session("main")
    store.append_message(nontext.id, "tool", "Tool output", tool_call_id="call", timestamp=through)
    store.append_message(nontext.id, "system", "Summary", timestamp=through)
    store.append_message(nontext.id, "user", "", timestamp=through)
    store.append_message(nontext.id, "assistant", timestamp=through)
    store.deactivate_session(nontext.id)
    live = store.get_or_create_main_session("main")
    store.append_message(live.id, "assistant", "Live", timestamp=through)
    store.set_daily_note_at(live.id, before)

    store.advance_daily_note_at("main", before, through)

    assert store.daily_note_at(newer.id) == after
    assert store.daily_note_at(live.id) == through
    assert store.daily_note_at(retired.id) == through
    assert store.daily_note_at(group.id) is None
    assert store.daily_note_at(outside.id) is None
    assert store.daily_note_at(nontext.id) is None


class TestApprovalStorage:
    def test_request_is_unique_and_survives_other_connections_and_restart(self, db_path):
        """One durable request belongs to each active conversation."""
        first = SessionStore(db_path)
        second = SessionStore(db_path)
        session = first.get_or_create_main_session("main")
        call = ToolCall(id="original", name="shell_exec", arguments={"command": "bash script.sh"})
        hashes = {"script.sh": "hash", "missing.txt": "absent"}
        assert first.request_approval(session.id, call, hashes)
        other = ToolCall(id="other", name="file_write", arguments={"path": "new", "content": "no"})
        assert not second.request_approval(session.id, other, {})
        stored = second.get_approval(session.id)
        assert stored.call.name == call.name and stored.call.arguments == call.arguments
        assert stored.file_hashes == hashes
        first.close()
        second.close()
        reopened = SessionStore(db_path)
        request = reopened.take_approval(session.id)
        assert request.call.name == call.name
        assert request.call.arguments == call.arguments
        assert request.call.id != call.id
        assert request.file_hashes == hashes
        assert reopened.take_approval(session.id) is None
        reopened.close()

    def test_consumption_is_visible_to_another_store(self, db_path):
        """Concurrent consumers using separate connections receive one request between them."""
        first = SessionStore(db_path)
        session = first.get_or_create_main_session("main")
        call = ToolCall(id="ask", name="skill_invoke", arguments={"name": "probe", "action": "run"})
        first.request_approval(session.id, call, {})
        first.close()
        ready = threading.Barrier(2)

        def consume():
            store = SessionStore(db_path)
            try:
                ready.wait(timeout=5)
                return store.take_approval(session.id)
            finally:
                store.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(consume) for _ in range(2)]
            requests = [future.result(timeout=10) for future in futures]
        taken = [request for request in requests if request is not None]
        assert len(taken) == 1
        assert taken[0].call.name == call.name
        assert taken[0].call.arguments == call.arguments

    def test_retirement_deletes_request_in_the_callers_transaction(self, store):
        """Rolling back retirement restores the request; committed retirement ends it."""
        session = store.get_or_create_main_session("main")
        call = ToolCall(id="ask", name="shell_exec", arguments={"command": "echo pending"})
        store.request_approval(session.id, call, {})
        store.begin()
        store.deactivate_session(session.id)
        assert store.get_approval(session.id) is None
        store.rollback()
        assert store.get_approval(session.id).call.arguments == call.arguments
        store.deactivate_session(session.id)
        assert store.get_approval(session.id) is None
        assert not store.request_approval(session.id, call, {})
        assert store._conn.execute("SELECT COUNT(*) FROM approval_requests").fetchone()[0] == 0

    def test_clear_deletes_request_without_affecting_another_conversation(self, store):
        direct = store.get_or_create_main_session("main")
        group = store.get_or_create_main_session("discord:room")
        call = ToolCall(id="ask", name="shell_exec", arguments={"command": "echo pending"})
        assert store.request_approval(direct.id, call, {})
        assert store.request_approval(group.id, call, {})
        store.delete_session(direct.id)
        assert store.get_approval(direct.id) is None
        assert store.get_approval(group.id).call.arguments == call.arguments

    def test_adding_storage_preserves_existing_history(self, db_path):
        """Opening a database without the approval table preserves its conversations."""
        initial = SessionStore(db_path)
        session = initial.get_or_create_main_session("main")
        initial.append_message(session.id, "user", "keep this")
        initial._conn.execute("DROP TABLE approval_requests")
        initial._conn.commit()
        initial.close()
        upgraded = SessionStore(db_path)
        assert [m.content for m in upgraded.get_history(session.id)] == ["keep this"]
        call = ToolCall(id="ask", name="shell_exec", arguments={"command": "echo pending"})
        assert upgraded.request_approval(session.id, call, {})
        upgraded.close()

    def test_waiting_request_has_no_timeout(self, store):
        """Age alone never ends an active session's waiting request."""
        session = store.get_or_create_main_session("main")
        call = ToolCall(id="ask", name="shell_exec", arguments={"command": "echo pending"})
        store.request_approval(session.id, call, {})
        with patch.object(store, "_now", return_value="2099-01-01T00:00:00+00:00"):
            assert store.get_or_create_main_session("main").id == session.id
            assert store.get_approval(session.id).call.arguments == call.arguments
