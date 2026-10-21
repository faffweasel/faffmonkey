from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from faffmonkey.config import CompactionConfig, Config, HeartbeatConfig, ModelConfig
from faffmonkey.runtime.rollover import Chunk, build_chunks, main_session_chunks, settle_chunk
from faffmonkey.runtime.session import MAIN_SESSION_KEY, SessionStore
from faffmonkey.runtime.tokens import count_tokens
from faffmonkey.types import Message, ProviderUnavailableError, ToolCall
from tests.faux_provider import FauxProvider, faux_response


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


@pytest.fixture
def chunk():
    return Chunk("2026-10-19", "[2026-10-19 09:00] user: Alex moved to Hanoi.", "cursor")


@pytest.fixture
def rollover_config():
    return Config(
        models={
            "main": ModelConfig("faux", "conversation", "http://unused", ""),
            "memory": ModelConfig("faux", "memory-model", "http://unused", "", timeout=17),
        },
        routing={"conversation": "main", "memory": "memory"},
        fallback_models=[], timezone=ZoneInfo("Asia/Bangkok"),
        heartbeat=HeartbeatConfig(), compaction=CompactionConfig(), channels={},
        tool_permissions={},
    )


def test_memory_backups_capture_only_written_files(chunk, tmp_path, rollover_config):
    """Backups preserve old bytes, record new logs and omit files only read."""
    person_path = "memory/people/Ana.md"
    person = tmp_path / person_path
    person.parent.mkdir(parents=True)
    original = "Lives in London.\r\nLikes café.\r\n".encode()
    person.write_bytes(original)
    read_path = "memory/people/Ben.md"
    (tmp_path / read_path).write_text("Read only.")
    log_path = f"memory/daily/{chunk.date}.md"
    provider = FauxProvider([
        faux_response(tool_calls=[
            {"name": "read_file", "arguments": {"path": read_path}},
            {"name": "edit_file", "arguments": {"path": person_path, "edits": [
                {"old_text": "London", "new_text": "Hanoi"},
            ]}},
            {"name": "write_log", "arguments": {"content": "Ana moved to Hanoi."}},
        ]),
        faux_response(text="ROLLOVER_DONE"),
    ])
    assert settle_chunk(chunk, tmp_path, lambda _: provider, rollover_config, tmp_path / "backup") == {person_path, log_path}
    backup = tmp_path / "backup"
    assert (backup / person_path).read_bytes() == original
    assert (backup / "created.txt").read_text() == f"{log_path}\n"
    assert not (backup / log_path).exists()
    assert not (backup / read_path).exists()
    assert "Hanoi" in person.read_text()
    assert (tmp_path / log_path).read_text() == "Ana moved to Hanoi."
    provider.assert_exhausted()


@pytest.mark.parametrize("path", ["memory/people/Ana.md", "MEMORY.md"])
def test_memory_backup_is_shared_by_edits_and_chunks(chunk, tmp_path, rollover_config, path):
    """Repeated edits across chunks preserve the file from before the first edit."""
    target = tmp_path / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"original\r\n")
    provider = FauxProvider([
        faux_response(tool_calls=[
            {"name": "edit_file", "arguments": {"path": path, "edits": [
                {"old_text": old, "new_text": new},
            ]}} for old, new in [("original", "first"), ("first", "second")]
        ]),
        faux_response(text="ROLLOVER_DONE"),
        faux_response(tool_calls=[{"name": "edit_file", "arguments": {
            "path": path, "edits": [{"old_text": "second", "new_text": "third"}],
        }}]),
        faux_response(text="ROLLOVER_DONE"),
    ])
    assert settle_chunk(chunk, tmp_path, lambda _: provider, rollover_config, tmp_path / "backup") == {path}
    second = Chunk("2026-10-20", "A later change.", "next cursor")
    assert settle_chunk(second, tmp_path, lambda _: provider, rollover_config, tmp_path / "backup") == {path}
    assert target.read_text().strip() == "third"
    assert (tmp_path / "backup" / path).read_bytes() == b"original\r\n"
    provider.assert_exhausted()


def test_failed_edits_copy_existing_files_only(chunk, tmp_path, rollover_config):
    """A failed match can leave a backup, while editing a missing file cannot create one."""
    path = "memory/people/Ana.md"
    target = tmp_path / path
    target.parent.mkdir(parents=True)
    target.write_bytes(b"original")
    provider = FauxProvider([
        faux_response(tool_calls=[{"name": "edit_file", "arguments": {
            "path": path, "edits": [{"old_text": "absent", "new_text": "changed"}],
        }}, {"name": "edit_file", "arguments": {
            "path": "memory/people/missing.md",
            "edits": [{"old_text": "absent", "new_text": "changed"}],
        }}]),
        faux_response(text="ROLLOVER_DONE"),
    ])
    assert settle_chunk(chunk, tmp_path, lambda _: provider, rollover_config, tmp_path / "backup") == set()
    assert target.read_bytes() == b"original"
    backup = tmp_path / "backup"
    assert (backup / path).read_bytes() == b"original"
    assert not (backup / "created.txt").exists()
    assert not (backup / "memory/people/missing.md").exists()
    results = [m.content for m in provider.calls[-1].messages if m.role == "tool"]
    assert len(results) == 2 and all(r.startswith("Error:") for r in results)
    provider.assert_exhausted()


def test_settle_reads_edits_and_replaces_log(chunk, tmp_path, rollover_config):
    """A completed tool conversation saves both records and refreshes their index."""
    person = tmp_path / "memory/people/alex.md"
    person.parent.mkdir(parents=True)
    person.write_text("## Current\nLives in London.\n## History\n- 2025-01-01: Met Alex.\n")
    log = tmp_path / f"memory/daily/{chunk.date}.md"
    log.parent.mkdir()
    log.write_text("Duplicate notes.")
    provider = FauxProvider([
        faux_response(tool_calls=[{
            "id": "read", "name": "read_file", "arguments": {"path": "memory/people/alex.md"},
        }]),
        faux_response(tool_calls=[{
            "id": "edit", "name": "edit_file", "arguments": {
                "path": "memory/people/alex.md", "edits": [{
                    "old_text": "Lives in London.", "new_text": "Lives in Hanoi.",
                }],
            },
        }, {
            "id": "log", "name": "write_log", "arguments": {"content": "Alex moved to Hanoi."},
        }]),
        faux_response(text="ROLLOVER_DONE"),
    ])
    with patch("faffmonkey.runtime.rollover.refresh_memory_index") as refresh:
        changed = settle_chunk(chunk, tmp_path, lambda _: provider, rollover_config, tmp_path / "backup")
    assert changed == {"memory/people/alex.md", f"memory/daily/{chunk.date}.md"}
    assert person.read_text() == (
        "## Current\nLives in Hanoi.\n## History\n- 2025-01-01: Met Alex.\n"
    )
    assert log.read_text() == "Alex moved to Hanoi."
    assert (tmp_path / "backup/memory/people/alex.md").read_text() == (
        "## Current\nLives in London.\n## History\n- 2025-01-01: Met Alex.\n"
    )
    assert (tmp_path / "backup" / f"memory/daily/{chunk.date}.md").read_text() == "Duplicate notes."
    refresh.assert_called_once_with(tmp_path, "Asia/Bangkok")
    provider.assert_exhausted()
    assert [m.tool_call_id for m in provider.calls[-1].messages if m.role == "tool"] == [
        "read", "edit", "log",
    ]
    read_result = next(m for m in provider.calls[1].messages if m.role == "tool")
    assert "Lives in London." in read_result.content
    assert '<untrusted nonce="' in read_result.content


@pytest.mark.parametrize("standing", ["trusted", "symlink", "absent"])
def test_settle_request_uses_chunk_date_and_trusted_instructions(
    chunk, tmp_path, rollover_config, standing,
):
    """Requests use absolute dates, existing notes and direct file names only."""
    for path, content in {
        f"memory/daily/{chunk.date}.md": "Existing daily record.",
        "memory/people/alex.md": "Alex",
        "memory/projects/faff.md": "Faff",
        "memory/people/nested/hidden.md": "Hidden",
        "memory/projects/ignored.txt": "Ignored",
    }.items():
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    instructions = "Keep a concise record."
    if standing == "trusted":
        (tmp_path / "ROLLOVER.md").write_text(instructions)
    elif standing == "symlink":
        (tmp_path / "instructions.md").write_text(instructions)
        (tmp_path / "ROLLOVER.md").symlink_to(tmp_path / "instructions.md")
    provider = FauxProvider([faux_response(text="ROLLOVER_DONE")])
    assert settle_chunk(chunk, tmp_path, lambda _: provider, rollover_config, tmp_path / "backup") == set()
    provider.assert_exhausted()
    request = provider.calls[0]
    system = request.messages[0].content
    expected = (
        f"Below are messages between the user and their assistant from {chunk.date}, "
        f"the current content of memory/daily/{chunk.date}.md, and the names of the "
        f"person and project files. Make the log a correct, useful record of {chunk.date}: "
        "merge, dedupe and fix the notes already there and add what the messages show, "
        "staying under 10 KB. Then update each person and project file the messages touch. "
        "Read it first. Keep `## Current` to what is true now. When a change is worth "
        f"keeping, add `- {chunk.date}: what changed and why` under `## History`. "
        "Never remove a History line. The latest statement in the messages wins. "
        "If the user asked to forget something, leave it out everywhere and do not "
        "note that it was forgotten. When finished, reply with exactly ROLLOVER_DONE."
    )
    if standing == "trusted":
        expected += f"\n\nStanding instructions (ROLLOVER.md):\n{instructions}"
    assert system == expected
    assert "today" not in system.lower() and "yesterday" not in system.lower()
    user = request.messages[1].content
    for text in (chunk.text, "Existing daily record.", "memory/people/alex.md", "memory/projects/faff.md"):
        assert text in user
    assert "hidden.md" not in user and "ignored.txt" not in user
    assert request.model == "memory-model"
    schemas = {s["function"]["name"]: s["function"] for s in request.tools}
    assert set(schemas) == {"read_file", "edit_file", "write_log"}
    assert set(schemas["write_log"]["parameters"]["properties"]) == {"content"}


@pytest.mark.parametrize("name,path", [
    ("edit_file", "AGENTS.md"), ("edit_file", "ROLLOVER.md"),
    ("edit_file", "memory/daily/2026-10-18.md"),
    ("edit_file", "memory/people/a/b.md"),
    ("edit_file", "memory/people/../projects/faff.md"),
    ("edit_file", "memory/projects/faff.txt"),
    ("read_file", "SOUL.md"), ("read_file", "memory/../SOUL.md"),
])
def test_settle_rejects_paths_outside_tool_scope(
    chunk, tmp_path, rollover_config, name, path,
):
    """Forbidden paths return an error to the model and leave all files untouched."""
    for relative in (
        "AGENTS.md", "ROLLOVER.md", "SOUL.md", "memory/daily/2026-10-18.md",
        "memory/people/a/b.md", "memory/projects/faff.md", "memory/projects/faff.txt",
    ):
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("original")
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    provider = FauxProvider([
        faux_response(tool_calls=[{"id": "bad", "name": name, "arguments": {
            "path": path, "edits": [{"old_text": "original", "new_text": "changed"}],
        }}]),
        faux_response(text="ROLLOVER_DONE"),
    ])
    assert settle_chunk(chunk, tmp_path, lambda _: provider, rollover_config, tmp_path / "backup") == set()
    provider.assert_exhausted()
    result = next(m for m in provider.calls[-1].messages if m.role == "tool")
    assert result.tool_call_id == "bad" and "error" in result.content.lower()
    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before


def test_settle_write_log_owns_only_chunk_date(chunk, tmp_path, rollover_config):
    """Extra path and append arguments cannot redirect or append the dated log write."""
    other = tmp_path / "memory/daily/2026-10-20.md"
    other.parent.mkdir(parents=True)
    other.write_text("other date")
    log = other.with_name(f"{chunk.date}.md")
    log.write_text("replace this")
    provider = FauxProvider([
        faux_response(tool_calls=[{"name": "write_log", "arguments": {
            "path": "memory/daily/2026-10-20.md", "mode": "append", "content": "settled",
        }}]),
        faux_response(text="ROLLOVER_DONE"),
    ])
    assert settle_chunk(chunk, tmp_path, lambda _: provider, rollover_config, tmp_path / "backup") == {f"memory/daily/{chunk.date}.md"}
    assert log.read_text() == "settled" and other.read_text() == "other date"
    provider.assert_exhausted()


@pytest.mark.parametrize("finished", [True, False])
def test_settle_corrects_prose_once(chunk, tmp_path, rollover_config, finished):
    """One unfinished prose answer is corrected; a second fails the chunk."""
    provider = FauxProvider([
        faux_response(text="I have reviewed this."),
        faux_response(text="ROLLOVER_DONE" if finished else "All looks fine."),
    ])
    with patch("faffmonkey.runtime.rollover.refresh_memory_index") as refresh:
        assert settle_chunk(chunk, tmp_path, lambda _: provider, rollover_config, tmp_path / "backup") == (set() if finished else None)
    refresh.assert_not_called()
    provider.assert_exhausted()
    assert "does not exist yet" in provider.calls[0].messages[1].content
    assert provider.calls[1].messages[-1].content == (
        "You answered without finishing. Use read_file, edit_file and write_log as needed, "
        "then reply with exactly ROLLOVER_DONE."
    )


def test_settle_caps_rounds_and_preserves_partial_writes(chunk, tmp_path, rollover_config):
    """An endless tool loop stops after 25 rounds without undoing saved notes."""
    provider = FauxProvider([
        faux_response(text="ROLLOVER_DONE", tool_calls=[{
            "name": "write_log", "arguments": {"content": "partial record"},
        }]) for _ in range(25)
    ])
    with patch("faffmonkey.runtime.rollover.refresh_memory_index") as refresh:
        assert settle_chunk(chunk, tmp_path, lambda _: provider, rollover_config, tmp_path / "backup") is None
    provider.assert_exhausted()
    assert len(provider.calls) == 25
    assert (tmp_path / f"memory/daily/{chunk.date}.md").read_text() == "partial record"
    refresh.assert_not_called()


@pytest.mark.parametrize("fallback_works", [True, False])
def test_settle_uses_fallback_with_its_model_and_timeout(
    chunk, tmp_path, rollover_config, fallback_works,
):
    """Provider outages fall through to a fallback using that model's timeout."""
    rollover_config.fallback_models = [ModelConfig("faux", "backup", "http://unused", "", timeout=31)]
    primary = FauxProvider([])
    fallback = FauxProvider([faux_response(text="ROLLOVER_DONE")])
    providers = {"memory-model": primary, "backup": fallback}
    with patch.object(primary, "complete", side_effect=ProviderUnavailableError("offline")), patch(
        "faffmonkey.runtime.rollover._provider_complete_with_timeout",
    ) as complete:
        def answer(provider, request, timeout):
            if provider is fallback and not fallback_works:
                raise ProviderUnavailableError("also offline")
            return provider.complete(request)
        complete.side_effect = answer
        assert settle_chunk(chunk, tmp_path, lambda model: providers[model.model], rollover_config, tmp_path / "backup") == (
            set() if fallback_works else None
        )
    assert [(call.args[1].model, call.args[2]) for call in complete.call_args_list] == [
        ("memory-model", 17), ("backup", 31),
    ]
    if fallback_works:
        fallback.assert_exhausted()
