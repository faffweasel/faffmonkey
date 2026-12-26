import json
import logging
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from faffmonkey.types import Message, ToolCall, dict_to_message

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1


_SCHEMA_SQL = """\
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    channel_id TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    daily_note_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_sessions_active
    ON sessions(channel_id, active);

CREATE TABLE IF NOT EXISTS messages (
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

CREATE INDEX IF NOT EXISTS idx_messages_session
    ON messages(session_id, timestamp);
"""

_APPROVAL_SCHEMA_SQL = """\
CREATE TABLE IF NOT EXISTS approval_requests (
    session_id TEXT PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE,
    tool_name TEXT NOT NULL,
    arguments TEXT NOT NULL,
    file_hashes TEXT NOT NULL
);
"""


MAIN_SESSION_KEY = "main"


def _just_after(timestamp: str | None) -> str:
    """One microsecond after a stored timestamp.

    get_history orders by timestamp, so a stub result with no timestamp
    would take the current wall clock on insert and land at the end of
    the conversation, detached from the call it answers; strict providers
    reject that sequence on every subsequent turn.
    """
    try:
        dt = datetime.fromisoformat(timestamp)
    except ValueError:
        return timestamp
    return (dt + timedelta(microseconds=1)).isoformat()


@dataclass
class Session:
    id: str
    channel_id: str
    active: bool
    created_at: str
    updated_at: str


@dataclass
class ApprovalRequest:
    call: ToolCall
    file_hashes: dict[str, str]


class SessionStore:
    # Invariant: SessionStore is created per-thread. Do not share across threads.
    # See scheduler.py:_run_main which creates its own instance.
    def __init__(self, db_path: Path) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(db_path))
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=DELETE")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA secure_delete=ON")
        self._in_transaction = False
        self._init_schema()
        self._conn.executescript(_APPROVAL_SCHEMA_SQL)

    def _init_schema(self) -> None:
        cursor = self._conn.cursor()

        tables = {
            row[0]
            for row in cursor.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }

        if "schema_version" not in tables:
            cursor.executescript(_SCHEMA_SQL)
            cursor.execute(
                "INSERT INTO schema_version (version) VALUES (?)",
                (SCHEMA_VERSION,),
            )
            self._conn.commit()
            logger.info("initialised session database at schema v%d", SCHEMA_VERSION)
            return

        message_columns = {
            row[1] for row in cursor.execute("PRAGMA table_info(messages)").fetchall()
        }
        if "messages" in tables and "compacted" not in message_columns:
            self.begin()
            try:
                columns = {row[1] for row in cursor.execute("PRAGMA table_info(messages)")}
                if "compacted" not in columns:
                    cursor.execute(
                        "ALTER TABLE messages ADD COLUMN compacted INTEGER NOT NULL DEFAULT 0"
                    )
                    logger.info("added messages.compacted column")
                self.commit()
            except Exception:
                self.rollback()
                raise

    def _now(self) -> str:
        return datetime.now(timezone.utc).isoformat()

    def _touch_session(self, session_id: str) -> None:
        self._conn.execute(
            "UPDATE sessions SET updated_at = ? WHERE id = ?",
            (self._now(), session_id),
        )

    def get_or_create_main_session(self, channel_id: str) -> Session:
        """Return the active main session for a session key, creating it if needed.

        The channel_id column stores a session key. Direct conversations
        under `faff run` share MAIN_SESSION_KEY across channels, the CLI
        included. Group and guild rooms use `<channel>:<group_id>`.
        """
        # The lookup and the insert are one transaction: two processes opening
        # the same channel concurrently would otherwise both see no row and
        # both create a main session, splitting the conversation across two.
        with self._transaction():
            row = self._conn.execute(
                "SELECT * FROM sessions WHERE channel_id = ? AND active = 1 "
                "ORDER BY updated_at DESC LIMIT 1",
                (channel_id,),
            ).fetchone()

            if row is not None:
                logger.info("resuming main session %s for channel %s", row["id"], channel_id)
                self._touch_session(row["id"])
                session = Session(
                    id=row["id"],
                    channel_id=row["channel_id"],
                    active=bool(row["active"]),
                    created_at=row["created_at"],
                    updated_at=row["updated_at"],
                )
            else:
                session = self._create_session(channel_id)

            return session

    def is_session_active(self, session_id: str) -> bool:
        """Return whether the session exists and is active, without changing it."""
        return self._conn.execute(
            "SELECT 1 FROM sessions WHERE id = ? AND active = 1",
            (session_id,),
        ).fetchone() is not None

    def _create_session(self, channel_id: str) -> Session:
        now = self._now()
        session_id = uuid.uuid4().hex
        self._conn.execute(
            "INSERT INTO sessions (id, channel_id, active, created_at, updated_at) "
            "VALUES (?, ?, 1, ?, ?)",
            (session_id, channel_id, now, now),
        )
        if not self._in_transaction:
            self._conn.commit()
        logger.info("created session %s for %s", session_id, channel_id)
        return Session(
            id=session_id,
            channel_id=channel_id,
            active=True,
            created_at=now,
            updated_at=now,
        )

    def append_message(
        self,
        session_id: str,
        role: str,
        content: str | None = None,
        tool_calls: list[ToolCall] | None = None,
        tool_call_id: str | None = None,
        *,
        timestamp: str | None = None,
        images: list[str] | None = None,
    ) -> str:
        now = timestamp or self._now()
        msg_id = uuid.uuid4().hex
        images_json = json.dumps(images) if images else None
        tc_json = None
        if tool_calls is not None:
            tc_json = json.dumps([
                {"id": tc.id, "name": tc.name, "arguments": tc.arguments}
                for tc in tool_calls
            ])
        with self._transaction():
            self._conn.execute(
                "INSERT INTO messages (id, session_id, role, content, tool_calls, tool_call_id, timestamp, images) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    msg_id,
                    session_id,
                    role,
                    content,
                    tc_json,
                    tool_call_id,
                    now,
                    images_json,
                ),
            )
            self._touch_session(session_id)
        return msg_id

    def answer_interrupted_calls(self) -> None:
        """Give each unanswered tool call in an active session an error result.

        A call is stored before its tool runs, so a process that stops in
        between leaves it unanswered, and strict providers reject that
        history on every later turn. A call still running looks the same,
        so this is for start-up, before any turn.
        """
        with self._transaction():
            sessions = self._conn.execute("SELECT id FROM sessions WHERE active = 1").fetchall()
            for row in sessions:
                # Some providers reuse call ids, so a repeated id means the
                # earlier call was never answered.
                waiting: dict[str, str | None] = {}
                unanswered: list[tuple[str, str | None]] = []
                for message in self.get_history(row["id"]):
                    if message.tool_call_id is not None:
                        waiting.pop(message.tool_call_id, None)
                    for call_id in {call.id for call in message.tool_calls or []}:
                        if call_id in waiting:
                            unanswered.append((call_id, waiting[call_id]))
                        waiting[call_id] = message.timestamp
                unanswered.extend(waiting.items())
                for call_id, timestamp in unanswered:
                    self.append_message(
                        row["id"], "tool",
                        "[error: faffmonkey stopped before this result was saved; the tool may have run]",
                        tool_call_id=call_id, timestamp=_just_after(timestamp),
                    )
                if unanswered:
                    logger.warning(
                        "answered %d interrupted tool call(s) in session %s", len(unanswered), row["id"],
                    )

    def get_history(
        self, session_id: str, *, include_compacted: bool = False,
    ) -> list[Message]:
        compacted_filter = "" if include_compacted else " AND compacted = 0"
        rows = self._conn.execute(
            "SELECT id, role, content, tool_calls, tool_call_id, timestamp, images FROM messages "
            f"WHERE session_id = ?{compacted_filter} ORDER BY timestamp ASC",
            (session_id,),
        ).fetchall()
        return self._messages_from_rows(rows)

    def get_messages_since(self, channel_id: str, since: str) -> list[Message]:
        """All messages for a session key strictly after a UTC timestamp, oldest first.

        Includes compacted messages and inactive sessions.
        """
        rows = self._conn.execute(
            "SELECT messages.* FROM messages "
            "JOIN sessions ON sessions.id = messages.session_id "
            "WHERE sessions.channel_id = ? AND messages.timestamp > ? "
            "ORDER BY messages.timestamp ASC, messages.rowid ASC",
            (channel_id, since),
        ).fetchall()
        return self._messages_from_rows(rows)

    def has_other_main_messages(self, day: date, tz: ZoneInfo) -> bool:
        """Whether another main conversation holds messages on the local date.

        Include compacted rows and resolve the current session from the store,
        since a channel's cached session id can lag behind another channel.
        """
        rows = self._conn.execute(
            "SELECT messages.timestamp FROM messages "
            "JOIN sessions ON sessions.id = messages.session_id "
            "WHERE sessions.channel_id = ? AND sessions.id IS NOT "
            "(SELECT id FROM sessions WHERE channel_id = ? AND active = 1 "
            "ORDER BY updated_at DESC LIMIT 1)",
            (MAIN_SESSION_KEY, MAIN_SESSION_KEY),
        )
        return any(
            datetime.fromisoformat(row["timestamp"]).astimezone(tz).date() == day
            for row in rows
        )

    def _messages_from_rows(self, rows: list[sqlite3.Row]) -> list[Message]:
        result: list[Message] = []
        for row in rows:
            d: dict = {"role": row["role"]}
            if row["content"] is not None:
                d["content"] = row["content"]
            if row["tool_calls"] is not None:
                d["tool_calls"] = json.loads(row["tool_calls"])
            if row["tool_call_id"] is not None:
                d["tool_call_id"] = row["tool_call_id"]
            if row["images"] is not None:
                try:
                    d["images"] = json.loads(row["images"])
                except json.JSONDecodeError:
                    logger.warning("skipping unreadable images column on a message")
            msg = dict_to_message(d)
            if msg is None:
                continue
            msg.timestamp = row["timestamp"]
            msg.id = row["id"]
            result.append(msg)
        return result

    def deactivate_session(self, session_id: str) -> None:
        self._conn.execute("DELETE FROM approval_requests WHERE session_id = ?", (session_id,))
        self._conn.execute(
            "UPDATE sessions SET active = 0, updated_at = ? WHERE id = ?",
            (self._now(), session_id),
        )
        # Defer to the caller's transaction like every other mutating
        # method: an unconditional commit would end it early while
        # _in_transaction stayed True, leaving later writes in autocommit.
        if not self._in_transaction:
            self._conn.commit()
        logger.info("deactivated session %s", session_id)

    def request_approval(self, session_id: str, call: ToolCall, file_hashes: dict[str, str]) -> bool:
        """Save one request in the conversation's active session without replacing one."""
        cursor = self._conn.execute(
            "INSERT INTO approval_requests (session_id, tool_name, arguments, file_hashes) "
            "SELECT id, ?, ?, ? FROM sessions WHERE id = ? AND active = 1 "
            "AND id = (SELECT s.id FROM sessions s WHERE s.channel_id = sessions.channel_id "
            "AND s.active = 1 ORDER BY s.updated_at DESC LIMIT 1) "
            "ON CONFLICT(session_id) DO NOTHING",
            (call.name, json.dumps(call.arguments), json.dumps(file_hashes), session_id),
        )
        if not self._in_transaction:
            self._conn.commit()
        return cursor.rowcount == 1

    def get_approval(self, session_id: str) -> ApprovalRequest | None:
        """Only a request belonging to the conversation's active session counts."""
        row = self._conn.execute(
            "SELECT a.* FROM approval_requests a JOIN sessions s ON s.id = a.session_id "
            "WHERE s.id = ? AND s.active = 1 AND s.id = "
            "(SELECT id FROM sessions WHERE channel_id = s.channel_id "
            "AND active = 1 ORDER BY updated_at DESC LIMIT 1)",
            (session_id,),
        ).fetchone()
        if row is None:
            return None
        return ApprovalRequest(
            call=ToolCall(id=uuid.uuid4().hex, name=row["tool_name"], arguments=json.loads(row["arguments"])),
            file_hashes=json.loads(row["file_hashes"]),
        )

    def take_approval(self, session_id: str) -> ApprovalRequest | None:
        """Consume a request before running it, including across processes and restarts."""
        with self._transaction():
            request = self.get_approval(session_id)
            self._conn.execute("DELETE FROM approval_requests WHERE session_id = ?", (session_id,))
            return request

    def delete_session(self, session_id: str) -> None:
        """Delete a session and its messages together, within the caller's transaction if any."""
        with self._transaction():
            self._conn.execute("DELETE FROM messages WHERE session_id = ?", (session_id,))
            self._conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))

    def delete_expired(self, cutoff: str) -> tuple[int, int]:
        """Delete old retired sessions and old compacted rows; return session and message counts."""
        with self._transaction():
            messages = self._conn.execute(
                "DELETE FROM messages WHERE (compacted = 1 AND timestamp < ?) "
                "OR session_id IN (SELECT id FROM sessions WHERE active = 0 AND updated_at < ?)",
                (cutoff, cutoff),
            ).rowcount
            sessions = self._conn.execute(
                "DELETE FROM sessions WHERE active = 0 AND updated_at < ?", (cutoff,),
            ).rowcount
            return sessions, messages

    def retired_session_ids(self, channel_id: str, since: str) -> list[str]:
        """Inactive sessions for a key retired at or after a UTC timestamp, oldest first."""
        rows = self._conn.execute(
            "SELECT id FROM sessions WHERE channel_id = ? AND active = 0 "
            "AND updated_at >= ? ORDER BY updated_at ASC",
            (channel_id, since),
        ).fetchall()
        return [row["id"] for row in rows]

    def daily_note_at(self, session_id: str) -> str | None:
        """Timestamp of the last message covered by a daily note, or None
        when nothing in this session has been noted yet."""
        row = self._conn.execute(
            "SELECT daily_note_at FROM sessions WHERE id = ?", (session_id,),
        ).fetchone()
        return row[0] if row else None

    def set_daily_note_at(self, session_id: str, timestamp: str) -> None:
        self._conn.execute(
            "UPDATE sessions SET daily_note_at = ? WHERE id = ?",
            (timestamp, session_id),
        )
        if not self._in_transaction:
            self._conn.commit()

    def advance_daily_note_at(self, channel_id: str, since: str, through: str) -> None:
        """Mark a settled interval captured in its main sessions, without moving backwards."""
        self._conn.execute(
            "UPDATE sessions SET daily_note_at = ? "
            "WHERE channel_id = ? "
            "AND (daily_note_at IS NULL OR daily_note_at < ?) "
            "AND id IN (SELECT session_id FROM messages "
            "WHERE timestamp > ? AND timestamp <= ? "
            "AND role IN ('user', 'assistant') AND content IS NOT NULL AND content != '')",
            (through, channel_id, through, since, through),
        )
        if not self._in_transaction:
            self._conn.commit()

    def message_count(self, session_id: str, *, include_compacted: bool = False) -> int:
        compacted_filter = "" if include_compacted else " AND compacted = 0"
        row = self._conn.execute(
            f"SELECT COUNT(*) FROM messages WHERE session_id = ?{compacted_filter}",
            (session_id,),
        ).fetchone()
        return row[0]

    def mark_compacted(self, session_id: str, message_ids: list[str]) -> None:
        with self._transaction():
            self._conn.executemany(
                "UPDATE messages SET compacted = 1 WHERE session_id = ? AND id = ?",
                ((session_id, message_id) for message_id in message_ids),
            )

    def delete_messages(self, session_id: str, message_ids: list[str]) -> None:
        """Delete only the named rows in this session, within the caller's transaction if any."""
        with self._transaction():
            self._conn.executemany(
                "DELETE FROM messages WHERE session_id = ? AND id = ?",
                ((session_id, message_id) for message_id in message_ids),
            )

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        own_transaction = not self._in_transaction
        if own_transaction:
            self.begin()
        try:
            yield
            if own_transaction:
                self.commit()
        except Exception:
            if own_transaction:
                self.rollback()
            raise

    def begin(self) -> None:
        self._conn.execute("BEGIN IMMEDIATE")
        self._in_transaction = True

    def commit(self) -> None:
        try:
            self._conn.execute("COMMIT")
        finally:
            self._in_transaction = False

    def rollback(self) -> None:
        try:
            self._conn.execute("ROLLBACK")
        finally:
            self._in_transaction = False

    def close(self) -> None:
        self._conn.close()
