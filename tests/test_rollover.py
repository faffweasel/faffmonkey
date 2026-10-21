from zoneinfo import ZoneInfo

import pytest

from faffmonkey.runtime.rollover import Chunk, build_chunks, main_session_chunks
from faffmonkey.runtime.session import MAIN_SESSION_KEY, SessionStore
from faffmonkey.runtime.tokens import count_tokens
from faffmonkey.types import Message, ToolCall


def test_local_midnight_splits_one_sessions_messages(tmp_path):
    """Local calendar dates split history even inside one session and one UTC date."""
    store = SessionStore(tmp_path / "sessions.db")
    try:
        session = store.get_or_create_main_session(MAIN_SESSION_KEY)
        store.append_message(
            session.id, "user", "  first line\nsecond line  ",
            timestamp="2026-10-19T16:40:00.123456+00:00",
        )
        store.append_message(
            session.id, "assistant", "next day", timestamp="2026-10-19T17:30:00+00:00",
        )
        store.append_message(
            session.id, "user", "another turn", timestamp="2026-10-19T17:31:00.000001+00:00",
        )

        assert main_session_chunks(
            store, "2026-10-19T00:00:00+00:00", ZoneInfo("Asia/Bangkok"), 1000,
        ) == [
            Chunk(
                date="2026-10-19",
                text="[2026-10-19 23:40] user:   first line\nsecond line  ",
                through="2026-10-19T16:40:00.123456+00:00",
            ),
            Chunk(
                date="2026-10-20",
                text="[2026-10-20 00:30] assistant: next day\n"
                     "[2026-10-20 00:31] user: another turn",
                through="2026-10-19T17:31:00.000001+00:00",
            ),
        ]
    finally:
        store.close()


def test_only_timestamped_user_and_assistant_content_is_used():
    """Tool results, system summaries and empty messages never enter chunks or cursors."""
    calls = [ToolCall(id="call", name="file_read", arguments={"path": "note.md"})]
    messages = [
        Message(role="system", content="compaction summary", timestamp="2026-10-19T09:00:00+00:00"),
        Message(role="user", content="hello", timestamp="2026-10-19T09:01:00+00:00"),
        Message(role="assistant", tool_calls=calls, timestamp="2026-10-19T09:02:00+00:00"),
        Message(role="tool", content="tool output", tool_call_id="call",
                timestamp="2026-10-19T09:03:00+00:00"),
        Message(role="assistant", content="here is the note", tool_calls=calls,
                timestamp="2026-10-19T09:04:00+00:00"),
        Message(role="user", timestamp="2026-10-19T09:05:00+00:00"),
        Message(role="system", content="later summary", timestamp="2026-10-19T09:06:00+00:00"),
        Message(role="user", content="no stored timestamp"),
    ]
    assert build_chunks(messages, ZoneInfo("UTC"), 1000) == [Chunk(
        date="2026-10-19",
        text="[2026-10-19 09:01] user: hello\n"
             "[2026-10-19 09:04] assistant: here is the note",
        through="2026-10-19T09:04:00+00:00",
    )]


def test_budget_splits_at_message_boundaries_and_isolates_oversized_message():
    """Budgeted chunks preserve every message in order, with an oversized message alone."""
    contents = [f"message {i:02}" for i in range(7)]
    contents.insert(4, "oversized " * 100)
    messages = [
        Message(role="user", content=content, timestamp=f"2026-10-19T09:{i:02}:00+00:00")
        for i, content in enumerate(contents)
    ]
    chunks = build_chunks(messages, ZoneInfo("UTC"), 40)
    expected_groups = [messages[:2], messages[2:4], messages[4:5], messages[5:7], messages[7:]]
    assert len(chunks) == len(expected_groups)
    for chunk, group in zip(chunks, expected_groups, strict=True):
        assert chunk.date == "2026-10-19"
        assert chunk.text == "\n".join(
            f"[2026-10-19 09:{messages.index(message):02}] user: {message.content}"
            for message in group
        )
        assert chunk.through == group[-1].timestamp
        if group == messages[4:5]:
            assert count_tokens(chunk.text) > 40
        else:
            assert count_tokens(chunk.text) <= 40


def test_text_exactly_at_budget_fits_in_one_chunk():
    """The budget includes labels and separators and permits an exact fit."""
    text = "[2026-10-19 09:00] user: hello\n[2026-10-19 09:01] assistant: hi"
    messages = [
        Message(role="user", content="hello", timestamp="2026-10-19T09:00:00+00:00"),
        Message(role="assistant", content="hi", timestamp="2026-10-19T09:01:00+00:00"),
    ]
    assert build_chunks(messages, ZoneInfo("UTC"), count_tokens(text)) == [
        Chunk(date="2026-10-19", text=text, through=messages[-1].timestamp),
    ]
    assert len(build_chunks(messages, ZoneInfo("UTC"), count_tokens(text) - 1)) == 2


@pytest.mark.parametrize("messages", [
    [],
    [Message(role="system", content="summary", timestamp="2026-10-19T09:00:00+00:00")],
    [Message(role="user", timestamp="2026-10-19T09:00:00+00:00")],
])
def test_no_conversation_text_gives_no_chunks(messages):
    """An empty or entirely filtered conversation produces no chunks."""
    assert build_chunks(messages, ZoneInfo("Asia/Bangkok"), 1000) == []


def test_main_session_chunks_include_retired_compacted_text_and_apply_cutoff(tmp_path):
    """Main rollover spans rotations and compaction while excluding cleared and group history."""
    store = SessionStore(tmp_path / "sessions.db")
    try:
        since = "2026-10-19T09:00:00+00:00"
        assert main_session_chunks(store, since, ZoneInfo("UTC"), 1000) == []
        cleared = store.get_or_create_main_session(MAIN_SESSION_KEY)
        store.append_message(cleared.id, "user", "cleared", timestamp="2026-10-19T09:01:00+00:00")
        store.delete_session(cleared.id)
        retired = store.get_or_create_main_session(MAIN_SESSION_KEY)
        store.append_message(retired.id, "user", "settled", timestamp=since)
        message_id = store.append_message(
            retired.id, "user", "retired", timestamp="2026-10-19T09:02:00+00:00",
        )
        store.mark_compacted(retired.id, [message_id])
        store.deactivate_session(retired.id)
        live = store.get_or_create_main_session(MAIN_SESSION_KEY)
        store.append_message(live.id, "assistant", "live", timestamp="2026-10-19T09:03:00+00:00")
        group = store.get_or_create_main_session("telegram:group")
        store.append_message(group.id, "user", "group", timestamp="2026-10-19T09:04:00+00:00")

        chunks = main_session_chunks(store, since, ZoneInfo("UTC"), 1000)
        assert chunks == [Chunk(
            date="2026-10-19",
            text="[2026-10-19 09:02] user: retired\n[2026-10-19 09:03] assistant: live",
            through="2026-10-19T09:03:00+00:00",
        )]
        assert main_session_chunks(store, chunks[-1].through, ZoneInfo("UTC"), 1000) == []
    finally:
        store.close()
