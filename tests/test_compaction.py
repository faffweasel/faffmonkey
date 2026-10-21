from __future__ import annotations

import shutil
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from faffmonkey.config import CompactionConfig, Config, HeartbeatConfig, ModelConfig
from faffmonkey.runtime.compaction import (
    FLUSH_FAILED,
    FLUSH_NOTHING,
    FLUSH_SAVED,
    MAX_FLUSH_CONTENT_BYTES,
    _AGGRESSIVE_PROMPT,
    _SUMMARY_PROMPT,
    _determine_protected_tail,
    _deterministic_truncate,
    _execute_flush_writes,
    _find_existing_summary,
    _input_chunks,
    _serialize_messages,
    _strip_orphaned_tool_messages,
    _summarise,
    compact,
    memory_flush,
    should_compact,
)
from faffmonkey.runtime.session import SessionStore
from faffmonkey.runtime.tokens import count_tokens
from faffmonkey.types import (
    CompletionRequest,
    CompletionResponse,
    Message,
    ToolCall,
    message_to_dict,
)

from tests.faux_provider import FauxProvider, faux_response


def _flush_ok_response():
    return faux_response(tool_calls=[{
        "name": "file_write",
        "arguments": {"path": "MEMORY.md", "content": "flushed"},
    }])


def _make_config(**overrides) -> Config:
    defaults = {
        "models": {
            "main": ModelConfig(
                provider="faux", model="faux-main",
                base_url="http://localhost", api_key="",
            ),
            "cheap": ModelConfig(
                provider="faux", model="faux-cheap",
                base_url="http://localhost", api_key="",
            ),
        },
        "routing": {"conversation": "main", "compaction": "main"},
        "fallback_models": [],
        "timezone": ZoneInfo("UTC"),
        "heartbeat": HeartbeatConfig(),
        "compaction": CompactionConfig(),
        "channels": {},
        "tool_permissions": {},
    }
    defaults.update(overrides)
    return Config(**defaults)


def _make_store(tmp_path: Path) -> SessionStore:
    return SessionStore(tmp_path / "sessions.db")


def _populate_session(store: SessionStore, session_id: str, count: int) -> None:
    for i in range(count):
        role = "user" if i % 2 == 0 else "assistant"
        store.append_message(session_id, role, f"message {i}")


class TestShouldCompact:
    def test_hard_limit_counts_only_uncompacted_rows(self, tmp_path):
        """Compaction takes a session below the hard limit despite preserving its rows."""
        store = _make_store(tmp_path)
        session = store.get_or_create_main_session("test")
        _populate_session(store, session.id, 12)
        config = _make_config(compaction=CompactionConfig(
            protect_last_n=3, hard_message_limit=10,
        ))
        assert should_compact(store, session.id, config.compaction, 128000, system_tokens=0)
        provider = FauxProvider([faux_response(text="## Goal\nsummary")])
        compact(store, session.id, config, lambda mc: provider)
        provider.assert_exhausted()
        assert store.message_count(session.id, include_compacted=True) > 10
        assert not should_compact(store, session.id, config.compaction, 128000, system_tokens=0)

    def test_token_threshold_counts_only_uncompacted_rows(self, tmp_path):
        """Summarised text no longer consumes the prompt's token budget."""
        store = _make_store(tmp_path)
        session = store.get_or_create_main_session("test")
        store.append_message(session.id, "user", "x" * 10000)
        store.append_message(session.id, "assistant", "recent")
        config = _make_config(compaction=CompactionConfig(protect_last_n=1))
        assert should_compact(store, session.id, config.compaction, 1000, system_tokens=0)
        provider = FauxProvider([faux_response(text="## Goal\nsummary")])
        compact(store, session.id, config, lambda mc: provider)
        provider.assert_exhausted()
        assert not should_compact(store, session.id, config.compaction, 1000, system_tokens=0)

    def test_below_threshold_returns_false(self, tmp_path):
        store = _make_store(tmp_path)
        session = store.get_or_create_main_session("test")
        _populate_session(store, session.id, 4)
        config = CompactionConfig(threshold=0.5, hard_message_limit=400)
        assert not should_compact(store, session.id, config, 128000, system_tokens=0)

    def test_exceeds_message_limit(self, tmp_path):
        store = _make_store(tmp_path)
        session = store.get_or_create_main_session("test")
        config = CompactionConfig(hard_message_limit=10)
        _populate_session(store, session.id, 10)
        assert should_compact(store, session.id, config, 128000, system_tokens=0)

    def test_below_message_limit(self, tmp_path):
        store = _make_store(tmp_path)
        session = store.get_or_create_main_session("test")
        config = CompactionConfig(hard_message_limit=10)
        _populate_session(store, session.id, 5)
        assert not should_compact(store, session.id, config, 128000, system_tokens=0)

    def test_exceeds_token_threshold(self, tmp_path):
        store = _make_store(tmp_path)
        session = store.get_or_create_main_session("test")
        config = CompactionConfig(threshold=0.5)
        big_msg = "x" * 10000
        store.append_message(session.id, "user", big_msg)
        assert should_compact(store, session.id, config, 100, system_tokens=0)

    def test_empty_session_returns_false(self, tmp_path):
        store = _make_store(tmp_path)
        session = store.get_or_create_main_session("test")
        config = CompactionConfig()
        assert not should_compact(store, session.id, config, 128000, system_tokens=0)

    def test_tool_results_count_in_full_as_the_provider_receives_them(self, tmp_path):
        """The summariser sees tool results cut to 2000 characters; the
        request does not, so the trigger must not measure the cut version."""
        store = _make_store(tmp_path)
        session = store.get_or_create_main_session("test")
        store.append_message(session.id, "tool", "x" * 10000, None, "call_1")
        config = CompactionConfig(threshold=0.5)
        window = 4000
        limit = int(window * config.threshold)
        assert count_tokens(_serialize_messages(store.get_history(session.id))) < limit
        assert should_compact(store, session.id, config, window, system_tokens=0)

    def test_the_system_prompt_counts_towards_the_threshold(self, tmp_path):
        """The limit is on what the provider receives: a history under the
        threshold on its own compacts once the system prompt takes the
        request over it."""
        store = _make_store(tmp_path)
        session = store.get_or_create_main_session("test")
        store.append_message(session.id, "user", "x" * 350)
        config = CompactionConfig(threshold=0.5)
        window = 1000
        limit = int(window * config.threshold)
        history_tokens = count_tokens(_serialize_messages(store.get_history(session.id)))
        assert history_tokens < limit
        assert not should_compact(
            store, session.id, config, window, system_tokens=limit - history_tokens - 1,
        )
        assert should_compact(
            store, session.id, config, window, system_tokens=limit - history_tokens,
        )


class TestDetermineProtectedTail:
    def test_all_protected_when_fewer_than_n(self):
        messages = [Message(role="user", content=f"msg {i}") for i in range(5)]
        result = _determine_protected_tail(messages, 10)
        assert len(result) == 5

    def test_exact_n_returned(self):
        messages = [Message(role="user", content=f"msg {i}") for i in range(30)]
        result = _determine_protected_tail(messages, 20)
        assert len(result) == 20
        assert result[0].content == "msg 10"

    def test_tool_pair_not_split(self):
        messages = [
            Message(role="user", content="do something"),
            Message(role="assistant", content="ok", tool_calls=[
                ToolCall(id="tc1", name="file_read", arguments={}),
            ]),
            Message(role="tool", content="file contents", tool_call_id="tc1"),
            Message(role="assistant", content="here is the result"),
            Message(role="user", content="thanks"),
        ]
        result = _determine_protected_tail(messages, 3)
        assert len(result) >= 3
        for i, msg in enumerate(result):
            if msg.role == "tool" and msg.tool_call_id:
                assert i > 0, "tool result should not be first in protected tail"
                assert result[i - 1].role == "assistant"

    def test_multiple_tool_results_kept_together(self):
        messages = [
            Message(role="user", content="search"),
            Message(role="assistant", tool_calls=[
                ToolCall(id="tc1", name="web_search", arguments={}),
                ToolCall(id="tc2", name="file_read", arguments={}),
            ]),
            Message(role="tool", content="search result", tool_call_id="tc1"),
            Message(role="tool", content="file result", tool_call_id="tc2"),
            Message(role="assistant", content="found it"),
            Message(role="user", content="great"),
        ]
        result = _determine_protected_tail(messages, 3)
        assert result[0].role == "assistant"
        assert result[0].tool_calls is not None

    def test_tail_starts_on_tool_extends_backward(self):
        messages = [
            Message(role="user", content="a"),
            Message(role="user", content="b"),
            Message(role="assistant", tool_calls=[
                ToolCall(id="tc1", name="file_read", arguments={}),
            ]),
            Message(role="tool", content="data", tool_call_id="tc1"),
            Message(role="user", content="c"),
        ]
        result = _determine_protected_tail(messages, 2)
        assert len(result) == 3
        assert result[0].role == "assistant"


class TestDeterministicTruncate:
    def test_truncates_and_adds_marker(self):
        messages = [Message(role="user", content="hello " * 5000)]
        result = _deterministic_truncate(messages)
        assert "[Earlier conversation truncated" in result
        assert "[WARNING: conversation heavily truncated" in result
        assert len(result) < len("hello " * 5000) + 200

    def test_short_input_preserved(self):
        messages = [Message(role="user", content="short")]
        result = _deterministic_truncate(messages)
        assert "[user]: short" in result
        assert "[Earlier conversation truncated" in result
        assert "[WARNING: conversation heavily truncated" in result


class TestSerializeMessages:
    def test_basic_serialisation(self):
        messages = [
            Message(role="user", content="hello"),
            Message(role="assistant", content="hi"),
        ]
        result = _serialize_messages(messages)
        assert "[user]: hello" in result
        assert "[assistant]: hi" in result

    def test_tool_result_truncated(self):
        messages = [
            Message(role="tool", content="x" * 3000, tool_call_id="tc1"),
        ]
        result = _serialize_messages(messages)
        assert len(result) < 3000
        assert "..." in result

    def test_tool_calls_serialised(self):
        messages = [
            Message(role="assistant", tool_calls=[
                ToolCall(id="tc1", name="file_read", arguments={}),
            ]),
        ]
        result = _serialize_messages(messages)
        assert "(tool_call: file_read)" in result


class TestMemoryFlush:
    def test_writes_files_via_tool_calls(self, tmp_path):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        workspace = tmp_path / "workspace"
        workspace.mkdir()

        store = SessionStore(state_dir / "sessions.db")
        session = store.get_or_create_main_session("test")
        store.append_message(session.id, "user", "remember: project deadline is Friday")

        provider = FauxProvider([
            faux_response(tool_calls=[{
                "name": "file_write",
                "arguments": {"path": "MEMORY.md", "content": "deadline: Friday"},
            }]),
        ])
        config = _make_config()

        memory_flush(store, session.id, workspace, lambda mc: provider, config)

        assert (workspace / "MEMORY.md").exists()
        assert "Friday" in (workspace / "MEMORY.md").read_text()

    def test_history_images_are_not_sent_to_the_summariser(self, tmp_path):
        """No message in a flush request serialises to an image part.

        The flush is routed to cheap text-only slots. A request carrying an
        image_url part is rejected whole, so one photo anywhere in the
        retained history discards every memory the flush would have saved.
        """
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        photo = tmp_path / "photo.png"
        photo.write_bytes(b"\x89PNG\r\n\x1a\n")

        store = SessionStore(state_dir / "sessions.db")
        session = store.get_or_create_main_session("test")
        store.append_message(
            session.id, "user", "here is the whiteboard", images=[str(photo)],
        )

        provider = FauxProvider([_flush_ok_response()])
        memory_flush(store, session.id, workspace, lambda mc: provider, _make_config())

        sent = provider.calls[0].messages
        assert all(
            isinstance(message_to_dict(m).get("content", ""), str) for m in sent
        )
        assert any("image(s) omitted" in (m.content or "") for m in sent)

    def test_no_crash_on_empty_history(self, tmp_path):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        store = SessionStore(state_dir / "sessions.db")
        session = store.get_or_create_main_session("test")
        config = _make_config()

        # An empty history is nothing to save, not a failure.
        result = memory_flush(store, session.id, workspace, lambda mc: MagicMock(), config)
        assert result == FLUSH_NOTHING

    def test_falls_back_to_cheap_model(self, tmp_path):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        store = SessionStore(state_dir / "sessions.db")
        session = store.get_or_create_main_session("test")
        store.append_message(session.id, "user", "test message")

        call_count = [0]

        def provider_fn(mc):
            call_count[0] += 1
            if call_count[0] == 1:
                failing = MagicMock()
                failing.complete.side_effect = RuntimeError("main model down")
                return failing
            return FauxProvider([faux_response(text="flushed ok")])

        config = _make_config()
        memory_flush(store, session.id, workspace, provider_fn, config)
        assert call_count[0] == 2

    def test_survives_all_models_failing(self, tmp_path):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        store = SessionStore(state_dir / "sessions.db")
        session = store.get_or_create_main_session("test")
        store.append_message(session.id, "user", "test")

        failing = MagicMock()
        failing.complete.side_effect = RuntimeError("all down")
        config = _make_config()

        result = memory_flush(store, session.id, workspace, lambda mc: failing, config)
        # Provider failures report FLUSH_FAILED without writing any files.
        assert result == FLUSH_FAILED
        assert list(workspace.iterdir()) == []

    def test_rejects_traversal_path(self, tmp_path):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        store = SessionStore(state_dir / "sessions.db")
        session = store.get_or_create_main_session("test")
        store.append_message(session.id, "user", "test")

        provider = FauxProvider([
            faux_response(tool_calls=[{
                "name": "file_write",
                "arguments": {"path": "../escape.txt", "content": "bad"},
            }]),
        ])
        config = _make_config()
        memory_flush(store, session.id, workspace, lambda mc: provider, config)
        assert not (tmp_path / "escape.txt").exists()

    def _store_with_history(self, tmp_path):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        store = SessionStore(state_dir / "sessions.db")
        session = store.get_or_create_main_session("test")
        store.append_message(session.id, "user", "ping?")
        store.append_message(session.id, "assistant", "pong")
        return store, session, workspace

    def test_nothing_to_save_marker_is_not_a_failure(self, tmp_path):
        store, session, workspace = self._store_with_history(tmp_path)
        provider = FauxProvider([faux_response(text="NOTHING_TO_SAVE")])

        result = memory_flush(store, session.id, workspace, lambda mc: provider, _make_config())

        assert result == FLUSH_NOTHING
        assert list(workspace.iterdir()) == []

    def test_wrong_tool_is_corrected_once_by_name(self, tmp_path):
        # The model picks tools it saw in the history rather than the one
        # offered; the correction must name what it did so it can stop.
        store, session, workspace = self._store_with_history(tmp_path)
        provider = FauxProvider([
            faux_response(tool_calls=[{"name": "file_read", "arguments": {"path": "MEMORY.md"}}]),
            faux_response(tool_calls=[{
                "name": "file_write",
                "arguments": {"path": "MEMORY.md", "content": "user says ping"},
            }]),
        ])

        result = memory_flush(store, session.id, workspace, lambda mc: provider, _make_config())

        assert result == FLUSH_SAVED
        assert "ping" in (workspace / "MEMORY.md").read_text()
        nudge = provider.calls[1].messages[-1]
        assert nudge.role == "user"
        assert "file_read" in nudge.content
        assert "file_write" in nudge.content
        assert provider.calls[1].tools == provider.calls[0].tools

    def test_prose_then_marker_is_nothing_to_save(self, tmp_path):
        store, session, workspace = self._store_with_history(tmp_path)
        provider = FauxProvider([
            faux_response(text="There is nothing here worth keeping."),
            faux_response(text="NOTHING_TO_SAVE"),
        ])

        result = memory_flush(store, session.id, workspace, lambda mc: provider, _make_config())

        assert result == FLUSH_NOTHING
        provider.assert_exhausted()

    def test_second_model_gets_a_turn_after_the_first_answers_wrongly_twice(self, tmp_path):
        store, session, workspace = self._store_with_history(tmp_path)
        providers = {
            "faux-main": FauxProvider([
                faux_response(tool_calls=[{"name": "file_edit", "arguments": {}}]),
                faux_response(tool_calls=[{"name": "file_edit", "arguments": {}}]),
            ]),
            "faux-cheap": FauxProvider([_flush_ok_response()]),
        }
        config = _make_config(routing={"conversation": "main", "compaction": "cheap"})

        result = memory_flush(
            store, session.id, workspace, lambda mc: providers[mc.model], config,
        )

        assert result == FLUSH_SAVED
        for provider in providers.values():
            provider.assert_exhausted()

    def test_same_model_is_not_asked_a_third_time(self, tmp_path):
        store, session, workspace = self._store_with_history(tmp_path)
        provider = FauxProvider([
            faux_response(text="noted"),
            faux_response(text="noted again"),
        ])

        result = memory_flush(store, session.id, workspace, lambda mc: provider, _make_config())

        assert result == FLUSH_FAILED
        assert len(provider.calls) == 2


class TestThreeTierFallback:
    def _make_config_and_store(self, tmp_path):
        store = SessionStore(tmp_path / "sessions.db")
        session = store.get_or_create_main_session("test")
        for i in range(30):
            role = "user" if i % 2 == 0 else "assistant"
            store.append_message(session.id, role, f"message {i}")
        config = _make_config(compaction=CompactionConfig(protect_last_n=5))
        return store, session, config

    def test_tier1_succeeds(self, tmp_path):
        store, session, config = self._make_config_and_store(tmp_path)
        provider = FauxProvider([
            faux_response(text="## Goal\ntier 1 summary"),
        ])

        stats = compact(
            store, session.id, config,
            lambda mc: provider,
        )
        provider.assert_exhausted()
        assert not stats.get("aborted")
        history = store.get_history(session.id)
        assert history[0].role == "system"
        assert "tier 1 summary" in history[0].content

    def test_tier1_fails_tier2_succeeds(self, tmp_path):
        store, session, config = self._make_config_and_store(tmp_path)
        failing = MagicMock()
        failing.complete.side_effect = RuntimeError("tier 1 down")
        provider = FauxProvider([faux_response(text="cheap fallback summary")])

        def provider_fn(mc):
            if mc.model == "faux-main":
                return failing
            return provider

        stats = compact(
            store, session.id, config,
            provider_fn,
        )
        failing.complete.assert_called_once()
        provider.assert_exhausted()
        assert not stats.get("aborted")
        history = store.get_history(session.id)
        assert "cheap fallback summary" in history[0].content

    def test_all_tiers_fail_uses_truncation(self, tmp_path):
        store, session, config = self._make_config_and_store(tmp_path)
        failing = MagicMock()
        failing.complete.side_effect = RuntimeError("all tiers down")

        stats = compact(
            store, session.id, config,
            lambda mc: failing,
        )
        assert [call.args[0].model for call in failing.complete.call_args_list] == [
            "faux-main", "faux-cheap",
        ]
        assert not stats.get("aborted")
        history = store.get_history(session.id)
        assert "[Earlier conversation truncated" in history[0].content


class TestCompact:
    def test_every_original_row_survives_compaction(self, tmp_path):
        """Compaction preserves every stored row while the prompt holds summary and tail."""
        store = _make_store(tmp_path)
        session = store.get_or_create_main_session("test")
        _populate_session(store, session.id, 30)
        original = store.get_history(session.id)
        config = _make_config(compaction=CompactionConfig(protect_last_n=5))
        summary = "## Goal\nsummary"
        provider = FauxProvider([faux_response(text=summary)])

        stats = compact(store, session.id, config, lambda mc: provider)
        provider.assert_exhausted()

        prompt = store.get_history(session.id)
        assert [m.content for m in prompt] == [summary, *[m.content for m in original[-5:]]]
        assert [m.id for m in prompt[1:]] == [m.id for m in original[-5:]]
        assert stats["after_messages"] == len(prompt)
        stored = store.get_history(session.id, include_compacted=True)
        assert len(stored) == len(original) + 1
        by_id = {m.id: m for m in stored}
        for message in original:
            assert by_id[message.id] == message

    def test_recompaction_replaces_only_the_prompt_summary(self, tmp_path):
        """Only the newest summary reaches the prompt; earlier summaries remain stored."""
        store = _make_store(tmp_path)
        session = store.get_or_create_main_session("test")
        _populate_session(store, session.id, 10)
        original = store.get_history(session.id)
        config = _make_config(compaction=CompactionConfig(protect_last_n=3))
        provider = FauxProvider([
            faux_response(text="## Goal\nfirst summary"),
            faux_response(text="## Goal\nnewest summary"),
        ])
        compact(store, session.id, config, lambda mc: provider)
        first_summary = store.get_history(session.id)[0]
        for i in range(5):
            store.append_message(session.id, "user", f"new message {i}")
        tail = store.get_history(session.id)[-3:]

        stats = compact(store, session.id, config, lambda mc: provider)
        provider.assert_exhausted()

        prompt = store.get_history(session.id)
        assert [m.content for m in prompt] == ["## Goal\nnewest summary", *[m.content for m in tail]]
        assert [m.role for m in prompt].count("system") == 1
        assert [m.id for m in prompt[1:]] == [m.id for m in tail]
        assert stats["after_messages"] == len(prompt)
        stored = {m.id: m for m in store.get_history(session.id, include_compacted=True)}
        assert stored[first_summary.id] == first_summary
        for message in original:
            assert stored[message.id] == message

    def test_full_pipeline(self, tmp_path):
        store = SessionStore(tmp_path / "sessions.db")
        session = store.get_or_create_main_session("test")
        for i in range(40):
            role = "user" if i % 2 == 0 else "assistant"
            store.append_message(session.id, role, f"msg {i}")

        config = _make_config(compaction=CompactionConfig(protect_last_n=5))
        provider = FauxProvider([
            faux_response(text="## Goal\ntest goal\n## Progress\n### Done\nstuff"),
        ])

        stats = compact(
            store, session.id, config,
            lambda mc: provider,
        )
        provider.assert_exhausted()

        assert stats["before_messages"] == 40
        assert stats["after_messages"] == 6
        assert stats["after_tokens"] < stats["before_tokens"]

        history = store.get_history(session.id)
        assert history[0].role == "system"
        assert "test goal" in history[0].content
        assert len(history) == 6

    def test_tool_pairs_preserved_in_output(self, tmp_path):
        store = SessionStore(tmp_path / "sessions.db")
        session = store.get_or_create_main_session("test")

        for i in range(20):
            store.append_message(session.id, "user", f"padding {i}")

        tc = [ToolCall(id="tc1", name="file_read", arguments={})]
        store.append_message(session.id, "assistant", "let me check", tool_calls=tc)
        store.append_message(session.id, "tool", "file contents", tool_call_id="tc1")
        store.append_message(session.id, "assistant", "found it")
        store.append_message(session.id, "user", "thanks")
        store.append_message(session.id, "assistant", "welcome")

        config = _make_config(compaction=CompactionConfig(protect_last_n=4))
        provider = FauxProvider([
            faux_response(text="## Goal\nsummary"),
        ])

        compact(
            store, session.id, config,
            lambda mc: provider,
        )
        provider.assert_exhausted()

        history = store.get_history(session.id)
        for i, msg in enumerate(history):
            if msg.role == "tool" and msg.tool_call_id:
                assert i > 0
                assert history[i - 1].role == "assistant"

    def test_empty_head_is_noop(self, tmp_path):
        store = SessionStore(tmp_path / "sessions.db")
        session = store.get_or_create_main_session("test")
        for i in range(3):
            store.append_message(session.id, "user", f"msg {i}")

        config = _make_config(compaction=CompactionConfig(protect_last_n=20))
        stats = compact(
            store, session.id, config,
            lambda mc: MagicMock(),
        )

        assert stats["before_messages"] == 3
        assert stats["after_messages"] == 3
        assert stats.get("skipped") is True

    def test_protected_tail_exceeds_threshold_skips(self, tmp_path):
        store = SessionStore(tmp_path / "sessions.db")
        session = store.get_or_create_main_session("test")
        for i in range(10):
            store.append_message(session.id, "user", f"msg {i}")

        config = _make_config(compaction=CompactionConfig(protect_last_n=10))
        stats = compact(
            store, session.id, config,
            lambda mc: MagicMock(),
        )
        assert stats["before_messages"] == 10
        assert stats["after_messages"] == 10
        assert stats.get("skipped") is True
        history = store.get_history(session.id)
        assert len(history) == 10

    def test_failed_summary_append_leaves_every_row_uncompacted(self, tmp_path):
        """A failed summary write rolls back all marks and preserves the original prompt."""
        store = SessionStore(tmp_path / "sessions.db")
        session = store.get_or_create_main_session("test")
        for i in range(30):
            role = "user" if i % 2 == 0 else "assistant"
            store.append_message(session.id, role, f"message {i}")

        config = _make_config(compaction=CompactionConfig(protect_last_n=5))

        original = store.get_history(session.id)

        def crashing_append(*args, **kwargs):
            assert store.message_count(session.id) == 5
            assert store.message_count(session.id, include_compacted=True) == 30
            raise RuntimeError("simulated crash writing summary")

        provider = FauxProvider([
            faux_response(text="## Goal\nsummary"),
        ])

        with patch.object(store, "append_message", side_effect=crashing_append):
            with pytest.raises(RuntimeError, match="simulated crash"):
                compact(
                    store, session.id, config,
                    lambda mc: provider,
                )
        provider.assert_exhausted()

        history = store.get_history(session.id)
        assert len(history) == 30
        assert history == original
        assert [m.id for m in history] == [m.id for m in original]
        assert store.get_history(session.id, include_compacted=True) == original
        assert store._conn.execute(
            "SELECT COUNT(*) FROM messages WHERE session_id = ? AND compacted != 0",
            (session.id,),
        ).fetchone()[0] == 0

    def test_resummarisation_uses_previous_summary(self, tmp_path):
        store = SessionStore(tmp_path / "sessions.db")
        session = store.get_or_create_main_session("test")
        store.append_message(session.id, "system", "## Goal\nold summary content")
        for i in range(30):
            role = "user" if i % 2 == 0 else "assistant"
            store.append_message(session.id, role, f"msg {i}")

        config = _make_config(compaction=CompactionConfig(protect_last_n=5))

        captured_requests: list[CompletionRequest] = []

        def capturing_provider_fn(mc):
            provider = MagicMock()
            call_count = [0]

            def capture_complete(req):
                call_count[0] += 1
                captured_requests.append(req)
                return CompletionResponse(text="## Goal\nupdated summary", model="faux")

            provider.complete.side_effect = capture_complete
            return provider

        compact(
            store, session.id, config,
            capturing_provider_fn,
        )

        summary_req = captured_requests[-1]
        system_content = summary_req.messages[0].content
        assert "<previous-summary>" in system_content
        assert "old summary content" in system_content


class TestSessionStoreExtensions:
    def test_message_count(self, tmp_path):
        store = _make_store(tmp_path)
        session = store.get_or_create_main_session("test")
        assert store.message_count(session.id) == 0
        store.append_message(session.id, "user", "hello")
        assert store.message_count(session.id) == 1
        store.append_message(session.id, "assistant", "hi")
        assert store.message_count(session.id) == 2


class TestWorkspaceEscape:
    def test_rejects_symlink_escape_via_directory(self, tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        secret_dir = tmp_path / "workspace-secret"
        secret_dir.mkdir()

        (workspace / "escape").symlink_to(secret_dir)

        tool_calls = [
            ToolCall(id="tc1", name="file_write", arguments={
                "path": "escape/evil.txt",
                "content": "bad",
            }),
        ]
        _execute_flush_writes(tool_calls, workspace)
        assert not (secret_dir / "evil.txt").exists()

    def test_rejects_direct_symlink_to_outside(self, tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        outside_file = tmp_path / "outside.txt"
        outside_file.write_text("original")

        (workspace / "linked.txt").symlink_to(outside_file)

        tool_calls = [
            ToolCall(id="tc1", name="file_write", arguments={
                "path": "linked.txt",
                "content": "overwritten",
            }),
        ]
        _execute_flush_writes(tool_calls, workspace)
        assert outside_file.read_text() == "original"


class TestMemoryFlushEmptyToolCalls:
    def test_prose_twice_is_a_failure(self, tmp_path):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        store = SessionStore(state_dir / "sessions.db")
        session = store.get_or_create_main_session("test")
        store.append_message(session.id, "user", "remember this")

        provider = FauxProvider([
            faux_response(text="sure, noted"),
            faux_response(text="I have noted it."),
        ])
        config = _make_config()

        result = memory_flush(store, session.id, workspace, lambda mc: provider, config)
        assert result == FLUSH_FAILED
        provider.assert_exhausted()

    def test_returns_true_with_tool_calls(self, tmp_path):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        store = SessionStore(state_dir / "sessions.db")
        session = store.get_or_create_main_session("test")
        store.append_message(session.id, "user", "remember this")

        provider = FauxProvider([_flush_ok_response()])
        config = _make_config()

        result = memory_flush(store, session.id, workspace, lambda mc: provider, config)
        assert result == FLUSH_SAVED


class TestFlushRetries:
    @pytest.mark.parametrize("restart", [False, True])
    def test_partial_flush_resumes_without_repeating_saved_writes(self, tmp_path, restart):
        """A retry resumes its accepted batch, including after reopening the database."""
        store = SessionStore(tmp_path / "state" / "sessions.db")
        session = store.get_or_create_main_session("test")
        store.append_message(session.id, "user", "Keep this decision and note.")
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        daily = workspace / "memory/daily/2026-10-17.md"
        blocked = workspace / "notes.md"
        blocked.write_text("Existing note.")
        response = faux_response(tool_calls=[
            {"name": "file_write", "arguments": {
                "path": "memory/daily/2026-10-17.md", "content": "A decision worth keeping.",
            }},
            {"name": "file_write", "arguments": {
                "path": "notes.md", "content": "A note worth keeping.",
            }},
        ])
        provider = MagicMock()
        provider.complete.return_value = response
        config = _make_config()

        assert memory_flush(store, session.id, workspace, lambda mc: provider, config) == FLUSH_FAILED
        if restart:
            store.close()
            store = SessionStore(tmp_path / "state" / "sessions.db")
        assert memory_flush(store, session.id, workspace, lambda mc: provider, config) == FLUSH_FAILED
        assert daily.read_text().count("A decision worth keeping.") == 1
        assert blocked.read_text() == "Existing note."

        blocked.unlink()
        assert memory_flush(store, session.id, workspace, lambda mc: provider, config) == FLUSH_SAVED
        assert blocked.read_text() == "A note worth keeping."
        assert daily.read_text().count("A decision worth keeping.") == 1
        assert provider.complete.call_count == 1
        store.close()

    @pytest.mark.parametrize("path", ["memory/people/Sam.md", "memory/projects/garden.md"])
    def test_update_to_existing_person_or_project_is_appended(self, tmp_path, path):
        """The flush prompt asks for person and project updates, so an existing record accepts them."""
        store = SessionStore(tmp_path / "state" / "sessions.db")
        session = store.get_or_create_main_session("test")
        store.append_message(session.id, "user", "A new fact about an existing record.")
        workspace = tmp_path / "workspace"
        record = workspace / path
        record.parent.mkdir(parents=True)
        record.write_text("Existing record.\n")
        provider = FauxProvider([faux_response(tool_calls=[
            {"name": "file_write", "arguments": {"path": path, "content": "A new fact."}},
        ])])
        config = _make_config()

        assert memory_flush(store, session.id, workspace, lambda mc: provider, config) == FLUSH_SAVED
        assert record.read_text() == "Existing record.\n\nA new fact.\n"
        store.close()

    def test_nested_file_under_people_stays_create_only(self, tmp_path):
        """Appending is limited to records directly inside the person and project directories."""
        store = SessionStore(tmp_path / "state" / "sessions.db")
        session = store.get_or_create_main_session("test")
        store.append_message(session.id, "user", "A fact.")
        workspace = tmp_path / "workspace"
        nested = workspace / "memory/people/Sam/notes.md"
        nested.parent.mkdir(parents=True)
        nested.write_text("Existing.")
        provider = FauxProvider([faux_response(tool_calls=[
            {"name": "file_write", "arguments": {"path": "memory/people/Sam/notes.md", "content": "A fact."}},
        ])])
        config = _make_config()

        assert memory_flush(store, session.id, workspace, lambda mc: provider, config) == FLUSH_FAILED
        assert nested.read_text() == "Existing."
        store.close()

    def test_retry_also_saves_messages_added_after_its_batch(self, tmp_path):
        """Completing a pending batch does not acknowledge later conversation as saved."""
        store = SessionStore(tmp_path / "state" / "sessions.db")
        session = store.get_or_create_main_session("test")
        store.append_message(session.id, "user", "First decision.")
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        blocked = workspace / "blocked.md"
        blocked.write_text("Existing file.")
        provider = FauxProvider([
            faux_response(tool_calls=[
                {"name": "file_write", "arguments": {"path": "MEMORY.md", "content": "First decision."}},
                {"name": "file_write", "arguments": {"path": "blocked.md", "content": "First batch."}},
            ]),
            faux_response(tool_calls=[
                {"name": "file_write", "arguments": {"path": "MEMORY.md", "content": "Second decision."}},
            ]),
        ])
        config = _make_config()

        assert memory_flush(store, session.id, workspace, lambda mc: provider, config) == FLUSH_FAILED
        store.append_message(session.id, "user", "Second decision.")
        blocked.unlink()
        assert memory_flush(store, session.id, workspace, lambda mc: provider, config) == FLUSH_SAVED
        assert (workspace / "MEMORY.md").read_text().count("First decision.") == 1
        assert "Second decision." in (workspace / "MEMORY.md").read_text()
        assert [m.content for m in provider.calls[1].messages[1:]] == ["Second decision."]
        assert memory_flush(store, session.id, workspace, lambda mc: provider, config) == FLUSH_NOTHING
        provider.assert_exhausted()
        store.close()

    def test_new_tool_result_keeps_its_previously_flushed_call(self, tmp_path):
        """A flush cursor cannot leave a tool result orphaned in the provider request."""
        store = SessionStore(tmp_path / "state" / "sessions.db")
        session = store.get_or_create_main_session("test")
        store.append_message(session.id, "user", "Look up a fact.")
        store.append_message(session.id, "assistant", tool_calls=[
            ToolCall(id="lookup", name="web_search", arguments={"query": "a fact"}),
        ])
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        provider = FauxProvider([
            faux_response(text="NOTHING_TO_SAVE"),
            faux_response(tool_calls=[{
                "name": "file_write", "arguments": {"path": "MEMORY.md", "content": "The fact."},
            }]),
        ])
        config = _make_config()
        assert memory_flush(store, session.id, workspace, lambda mc: provider, config) == FLUSH_NOTHING
        store.append_message(session.id, "tool", "The fact.", tool_call_id="lookup")

        assert memory_flush(store, session.id, workspace, lambda mc: provider, config) == FLUSH_SAVED
        sent = provider.calls[1].messages[1:]
        assert [m.role for m in sent] == ["assistant", "tool"]
        assert sent[0].tool_calls[0].id == sent[1].tool_call_id == "lookup"
        provider.assert_exhausted()
        store.close()

    @pytest.mark.parametrize("path", ["MEMORY.md", "memory/people/Sam.md"])
    def test_retry_recognises_write_before_database_acknowledgement(self, tmp_path, path):
        """An interrupted acknowledgement cannot repeat an append or reject a created file."""
        store = SessionStore(tmp_path / "state" / "sessions.db")
        session = store.get_or_create_main_session("test")
        store.append_message(session.id, "user", "Remember a decision.")
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        if path == "MEMORY.md":
            (workspace / path).write_text("Existing facts.")
        provider = FauxProvider([faux_response(tool_calls=[
            {"name": "file_write", "arguments": {"path": path, "content": "A decision."}},
        ])])
        config = _make_config()
        persist = store.set_memory_flush_progress

        def interrupt_acknowledgement(session_id, progress):
            if any(write.saved for write in progress.writes):
                raise RuntimeError("interrupted acknowledgement")
            persist(session_id, progress)

        with patch.object(store, "set_memory_flush_progress", side_effect=interrupt_acknowledgement):
            with pytest.raises(RuntimeError, match="interrupted acknowledgement"):
                memory_flush(store, session.id, workspace, lambda mc: provider, config)
        store.close()
        store = SessionStore(tmp_path / "state" / "sessions.db")
        assert memory_flush(store, session.id, workspace, lambda mc: provider, config) == FLUSH_SAVED
        assert (workspace / path).read_text().count("A decision.") == 1
        assert len(provider.calls) == 1
        store.close()

    @pytest.mark.parametrize("changed", ["Operator correction.", "Existing facts.\nA dec"])
    def test_pending_write_refuses_unexpected_file_changes(self, tmp_path, changed):
        """A retry cannot write over an operator edit or replay a partly written append."""
        store = SessionStore(tmp_path / "state" / "sessions.db")
        session = store.get_or_create_main_session("test")
        store.append_message(session.id, "user", "Remember a decision.")
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        memory = workspace / "MEMORY.md"
        memory.write_text("Existing facts.")
        provider = FauxProvider([faux_response(tool_calls=[
            {"name": "file_write", "arguments": {"path": "MEMORY.md", "content": "A decision."}},
        ])])
        config = _make_config()
        original_open = Path.open

        def unavailable(target, mode="r", *args, **kwargs):
            if target == memory and mode == "a":
                raise OSError("disk unavailable")
            return original_open(target, mode, *args, **kwargs)

        with patch("pathlib.Path.open", new=unavailable):
            assert memory_flush(store, session.id, workspace, lambda mc: provider, config) == FLUSH_FAILED
        memory.write_text(changed)
        assert memory_flush(store, session.id, workspace, lambda mc: provider, config) == FLUSH_FAILED
        assert memory.read_text() == changed
        assert len(provider.calls) == 1
        store.close()


class TestFlushWriteCounts:
    def test_all_writes_fail_oserror(self, tmp_path):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        store = SessionStore(state_dir / "sessions.db")
        session = store.get_or_create_main_session("test")
        store.append_message(session.id, "user", "remember this")

        provider = FauxProvider([faux_response(tool_calls=[
            {"name": "file_write", "arguments": {"path": "notes.md", "content": "data"}},
            {"name": "file_write", "arguments": {"path": "log.md", "content": "entry"}},
        ])])
        config = _make_config()

        with patch("pathlib.Path.write_text", side_effect=OSError("disk full")):
            result = memory_flush(store, session.id, workspace, lambda mc: provider, config)

        assert result == FLUSH_FAILED

    def test_zero_file_write_in_tool_calls(self, tmp_path):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        store = SessionStore(state_dir / "sessions.db")
        session = store.get_or_create_main_session("test")
        store.append_message(session.id, "user", "remember this")

        provider = FauxProvider([
            faux_response(tool_calls=[
                {"name": "web_search", "arguments": {"query": "something"}},
            ]),
            faux_response(text="searching now"),
        ])
        config = _make_config()

        result = memory_flush(store, session.id, workspace, lambda mc: provider, config)
        assert result == FLUSH_FAILED
        provider.assert_exhausted()

    def test_mix_of_success_and_failure(self, tmp_path):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        store = SessionStore(state_dir / "sessions.db")
        session = store.get_or_create_main_session("test")
        store.append_message(session.id, "user", "remember this")

        provider = FauxProvider([faux_response(tool_calls=[
            {"name": "file_write", "arguments": {"path": "good.md", "content": "ok"}},
            {"name": "file_write", "arguments": {"path": "../escape.txt", "content": "bad"}},
        ])])
        config = _make_config()

        result = memory_flush(store, session.id, workspace, lambda mc: provider, config)
        assert result == FLUSH_FAILED
        assert (workspace / "good.md").read_text() == "ok"
        assert not (tmp_path / "escape.txt").exists()

    def test_happy_path_returns_true(self, tmp_path):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        store = SessionStore(state_dir / "sessions.db")
        session = store.get_or_create_main_session("test")
        store.append_message(session.id, "user", "remember this")

        provider = FauxProvider([faux_response(tool_calls=[
            {"name": "file_write", "arguments": {"path": "MEMORY.md", "content": "noted"}},
        ])])
        config = _make_config()

        result = memory_flush(store, session.id, workspace, lambda mc: provider, config)
        assert result == FLUSH_SAVED
        assert (workspace / "MEMORY.md").read_text() == "noted"

    def test_execute_flush_writes_returns_counts(self, tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        tool_calls = [
            ToolCall(id="tc1", name="file_write", arguments={"path": "a.md", "content": "a"}),
            ToolCall(id="tc2", name="file_write", arguments={"path": "../bad.md", "content": "b"}),
            ToolCall(id="tc3", name="web_search", arguments={"query": "x"}),
        ]
        attempted, succeeded = _execute_flush_writes(tool_calls, workspace)
        assert attempted == 2
        assert succeeded == 1

    def test_execute_flush_writes_empty_list(self, tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        attempted, succeeded = _execute_flush_writes([], workspace)
        assert attempted == 0
        assert succeeded == 0


class TestFindExistingSummaryNoneContent:
    def test_none_content_does_not_crash(self):
        messages = [
            Message(role="system", content=None),
            Message(role="system", content="## Goal\nreal summary"),
            Message(role="user", content=None),
        ]
        result = _find_existing_summary(messages)
        assert result == "## Goal\nreal summary"

    def test_all_none_content(self):
        messages = [
            Message(role="system", content=None),
            Message(role="user", content=None),
        ]
        result = _find_existing_summary(messages)
        assert result is None


class TestExecuteFlushWritesContentCap:
    def test_rejects_oversized_content(self, tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()

        big_content = "x" * (MAX_FLUSH_CONTENT_BYTES + 1)
        tool_calls = [
            ToolCall(id="tc1", name="file_write", arguments={
                "path": "big.md",
                "content": big_content,
            }),
        ]
        _execute_flush_writes(tool_calls, workspace)
        assert not (workspace / "big.md").exists()

    def test_accepts_content_at_limit(self, tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()

        content = "x" * MAX_FLUSH_CONTENT_BYTES
        tool_calls = [
            ToolCall(id="tc1", name="file_write", arguments={
                "path": "ok.md",
                "content": content,
            }),
        ]
        _execute_flush_writes(tool_calls, workspace)
        assert (workspace / "ok.md").exists()


class TestConcurrentWriteDuringSummarisation:
    def test_concurrent_write_not_blocked(self, tmp_path):
        import threading

        store = SessionStore(tmp_path / "sessions.db")
        session = store.get_or_create_main_session("test")
        for i in range(30):
            role = "user" if i % 2 == 0 else "assistant"
            store.append_message(session.id, role, f"message {i}")

        config = _make_config(compaction=CompactionConfig(protect_last_n=5))

        summarise_entered = threading.Event()
        write_completed = threading.Event()

        def slow_summarise(messages, pf, cfg):
            summarise_entered.set()
            assert write_completed.wait(timeout=2.0), (
                "concurrent write was blocked by summarisation"
            )
            return "## Goal\nsummary from slow summarise"

        def concurrent_writer():
            summarise_entered.wait(timeout=2.0)
            writer_store = SessionStore(tmp_path / "sessions.db")
            writer_store.append_message(session.id, "user", "concurrent msg")
            writer_store.close()
            write_completed.set()

        writer_thread = threading.Thread(target=concurrent_writer)
        writer_thread.start()
        provider = FauxProvider([])

        with patch("faffmonkey.runtime.compaction._summarise", side_effect=slow_summarise):
            stats = compact(
                store, session.id, config,
                lambda mc: provider,
            )
        provider.assert_exhausted()

        writer_thread.join(timeout=3.0)
        assert not writer_thread.is_alive()

        assert stats.get("aborted") is True
        assert stats["reason"] == "concurrent_modification"

        final_history = store.get_history(session.id)
        assert len(final_history) == 31


class TestDeterministicTruncateContextWindow:
    def test_small_context_window_uses_floor(self):
        messages = [Message(role="user", content="hello " * 5000)]
        result = _deterministic_truncate(messages, context_window=1000)
        assert "[WARNING:" in result
        truncated_body = result.split("\n", 1)[1].split("\n\n[Earlier")[0]
        assert len(truncated_body) <= 4096

    def test_large_context_window_uses_proportion(self):
        messages = [Message(role="user", content="hello " * 50000)]
        result_large = _deterministic_truncate(messages, context_window=200000)
        result_small = _deterministic_truncate(messages, context_window=50000)
        assert len(result_large) > len(result_small)


class TestCheapFallbackTier:
    def _messages(self):
        return [Message(role="user", content=f"msg {i}") for i in range(20)]

    def test_tier1_succeeds_cheap_never_called(self):
        config = _make_config()
        calls: list[str] = []

        def provider_fn(mc):
            calls.append(mc.model)
            return FauxProvider([faux_response(text="tier 1 result")])

        result = _summarise(self._messages(), provider_fn, config)
        assert result == "tier 1 result"
        assert calls == ["faux-main"]

    def test_tier1_fails_cheap_succeeds(self):
        config = _make_config()
        calls: list[str] = []

        def provider_fn(mc):
            calls.append(mc.model)
            if mc.model == "faux-main":
                raise RuntimeError("tier 1 down")
            return FauxProvider([faux_response(text="cheap result")])

        result = _summarise(self._messages(), provider_fn, config)
        assert result == "cheap result"
        assert "faux-main" in calls
        assert "faux-cheap" in calls

    def test_same_model_skips_cheap(self):
        same = ModelConfig(
            provider="faux", model="faux-main",
            base_url="http://localhost", api_key="",
        )
        config = _make_config(models={"main": same, "cheap": same})
        calls: list[str] = []

        def provider_fn(mc):
            calls.append(mc.model)
            raise RuntimeError("always fails")

        result = _summarise(self._messages(), provider_fn, config)
        assert result is None
        assert calls == ["faux-main"]

    def test_both_fail_returns_none(self):
        config = _make_config()

        def provider_fn(mc):
            raise RuntimeError("all down")

        result = _summarise(self._messages(), provider_fn, config)
        assert result is None


class TestSummaryFitsTheCompactionModel:
    """The compaction slot is normally the cheap model, whose window can be
    a fraction of the conversation model's. No single summary request may
    exceed it, whatever the size of the history being summarised."""

    _WINDOW = 1000
    _BUDGET_CHARS = int(_WINDOW * 0.5 * 3.5)

    def _config(self, cheap_window: int = 100000):
        return _make_config(models={
            "main": ModelConfig(
                provider="faux", model="faux-main",
                base_url="http://localhost", api_key="",
                context_window=self._WINDOW,
            ),
            "cheap": ModelConfig(
                provider="faux", model="faux-cheap",
                base_url="http://localhost", api_key="",
                context_window=cheap_window,
            ),
        })

    def _messages(self):
        return [Message(role="user", content=f"turn {i}: " + "words " * 40) for i in range(40)]

    def test_a_large_head_is_folded_in_chunks(self):
        provider = FauxProvider([faux_response(text=f"summary {i}") for i in range(1, 30)])
        result = _summarise(self._messages(), lambda mc: provider, self._config())

        assert len(provider.calls) > 1
        for req in provider.calls:
            assert len(req.messages[1].content) <= self._BUDGET_CHARS
        for previous, req in zip(provider.calls, provider.calls[1:]):
            assert "<previous-summary>" in req.messages[0].content
        assert provider.calls[0].messages[0].content == _SUMMARY_PROMPT
        assert provider.calls[1].messages[0].content.startswith(
            "<previous-summary>\nsummary 1\n"
        )
        assert result == f"summary {len(provider.calls)}"

    def test_nothing_of_the_head_is_dropped(self):
        provider = FauxProvider([faux_response(text="s")] * 30)
        _summarise(self._messages(), lambda mc: provider, self._config())
        sent = "\n".join(req.messages[1].content for req in provider.calls)
        for i in range(40):
            assert f"turn {i}:" in sent

    def test_the_cheap_tier_is_chunked_to_its_own_window(self):
        cheap = FauxProvider([faux_response(text=f"cheap {i}") for i in range(1, 30)])

        def provider_fn(mc):
            if mc.model == "faux-main":
                raise RuntimeError("tier 1 down")
            return cheap

        result = _summarise(self._messages(), provider_fn, self._config(cheap_window=self._WINDOW))
        assert len(cheap.calls) > 1
        for req in cheap.calls:
            assert len(req.messages[1].content) <= self._BUDGET_CHARS
        assert cheap.calls[0].messages[0].content == _AGGRESSIVE_PROMPT
        assert result == f"cheap {len(cheap.calls)}"

    def test_an_empty_reply_mid_way_fails_the_tier(self):
        provider = FauxProvider([faux_response(text="s1"), faux_response(text="")] + [faux_response(text="never")] * 30)
        config = self._config()

        def provider_fn(mc):
            if mc.model == "faux-cheap":
                raise RuntimeError("cheap down")
            return provider

        assert _summarise(self._messages(), provider_fn, config) is None

    def test_a_single_oversized_line_is_split(self):
        chunks = _input_chunks("a" * 10000, self._WINDOW)
        assert len(chunks) > 1
        assert all(len(c) <= self._BUDGET_CHARS for c in chunks)
        assert "".join(chunks) == "a" * 10000


class TestTimestampPreservation:
    def test_tail_keeps_its_original_timestamps(self, tmp_path):
        store = SessionStore(tmp_path / "sessions.db")
        session = store.get_or_create_main_session("test")
        for i in range(30):
            role = "user" if i % 2 == 0 else "assistant"
            store.append_message(session.id, role, f"message {i}")

        history_before = store.get_history(session.id)
        original_timestamps = [m.timestamp for m in history_before[-5:]]
        assert all(ts is not None for ts in original_timestamps)

        config = _make_config(compaction=CompactionConfig(protect_last_n=5))
        provider = FauxProvider([
            faux_response(text="## Goal\nsummary"),
        ])

        compact(
            store, session.id, config,
            lambda mc: provider,
        )
        provider.assert_exhausted()

        history_after = store.get_history(session.id)
        tail_after = history_after[1:]
        assert len(tail_after) == 5
        for msg, orig_ts in zip(tail_after, original_timestamps):
            assert msg.timestamp == orig_ts


class TestOrphanedToolMessages:
    def test_orphaned_tail_result_is_hidden_but_preserved(self, tmp_path):
        """An unmatched result is excluded from the prompt without losing its stored row."""
        store = _make_store(tmp_path)
        session = store.get_or_create_main_session("test")
        _populate_session(store, session.id, 10)
        store.append_message(session.id, "user", "query")
        orphan_id = store.append_message(
            session.id, "tool", "orphan result", tool_call_id="tc_orphan",
        )
        store.append_message(session.id, "assistant", "answer")
        store.append_message(session.id, "user", "thanks")
        config = _make_config(compaction=CompactionConfig(protect_last_n=4))
        provider = FauxProvider([faux_response(text="## Goal\nsummary")])

        stats = compact(store, session.id, config, lambda mc: provider)
        provider.assert_exhausted()

        prompt = store.get_history(session.id)
        assert [m.content for m in prompt] == ["## Goal\nsummary", "query", "answer", "thanks"]
        assert orphan_id not in {m.id for m in prompt}
        assert stats["after_messages"] == len(prompt)
        stored = store.get_history(session.id, include_compacted=True)
        assert [m.content for m in stored if m.id == orphan_id] == ["orphan result"]

    def test_orphaned_tool_messages_stripped(self):
        tail = [
            Message(role="user", content="query"),
            Message(role="tool", content="result", tool_call_id="tc_orphan"),
            Message(role="assistant", content="answer"),
            Message(role="user", content="thanks"),
        ]
        result = _strip_orphaned_tool_messages(tail)
        assert len(result) == 3
        assert not any(m.tool_call_id == "tc_orphan" for m in result)

    def test_matched_tool_messages_kept(self):
        tail = [
            Message(role="assistant", tool_calls=[
                ToolCall(id="tc1", name="search", arguments={}),
            ]),
            Message(role="tool", content="found it", tool_call_id="tc1"),
            Message(role="user", content="great"),
        ]
        result = _strip_orphaned_tool_messages(tail)
        assert len(result) == 3

    def test_mixed_orphaned_and_matched(self):
        tail = [
            Message(role="assistant", tool_calls=[
                ToolCall(id="tc1", name="search", arguments={}),
            ]),
            Message(role="tool", content="search result", tool_call_id="tc1"),
            Message(role="tool", content="orphan result", tool_call_id="tc_gone"),
            Message(role="assistant", content="done"),
        ]
        result = _strip_orphaned_tool_messages(tail)
        assert len(result) == 3
        assert any(m.tool_call_id == "tc1" for m in result)
        assert not any(m.tool_call_id == "tc_gone" for m in result)

    def test_no_tool_messages_unchanged(self):
        tail = [
            Message(role="user", content="hello"),
            Message(role="assistant", content="hi"),
        ]
        result = _strip_orphaned_tool_messages(tail)
        assert len(result) == 2


class TestFlushRefusesOverwrite:
    def test_memory_file_is_appended_never_replaced(self, tmp_path):
        """MEMORY.md must be updatable, and must not be destroyable.

        Refusing the write outright would let MEMORY.md be written once and
        never updated. Appending keeps the flush working while injected
        content still cannot erase what is there.
        """
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        (workspace / "MEMORY.md").write_text("original content")

        tool_calls = [
            ToolCall(id="tc1", name="file_write", arguments={
                "path": "MEMORY.md",
                "content": "newly learned fact",
            }),
        ]
        attempted, succeeded = _execute_flush_writes(tool_calls, workspace)
        assert attempted == 1
        assert succeeded == 1
        written = (workspace / "MEMORY.md").read_text()
        assert "original content" in written
        assert "newly learned fact" in written

    def test_unlisted_existing_file_still_refused(self, tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        (workspace / "notes.md").write_text("original content")

        tool_calls = [
            ToolCall(id="tc1", name="file_write", arguments={
                "path": "notes.md",
                "content": "attacker content",
            }),
        ]
        attempted, succeeded = _execute_flush_writes(tool_calls, workspace)
        assert attempted == 1
        assert succeeded == 0
        assert (workspace / "notes.md").read_text() == "original content"

    def test_new_file_created(self, tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()

        tool_calls = [
            ToolCall(id="tc1", name="file_write", arguments={
                "path": "new_note.md",
                "content": "fresh content",
            }),
        ]
        attempted, succeeded = _execute_flush_writes(tool_calls, workspace)
        assert attempted == 1
        assert succeeded == 1
        assert (workspace / "new_note.md").read_text() == "fresh content"

    def test_refused_write_counted_as_failure_in_flush(self, tmp_path):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        # Not one of the flush's own files, so still create-only.
        (workspace / "notes.md").write_text("existing")

        store = SessionStore(state_dir / "sessions.db")
        session = store.get_or_create_main_session("test")
        store.append_message(session.id, "user", "remember this")

        provider = FauxProvider([faux_response(tool_calls=[
            {"name": "file_write", "arguments": {"path": "notes.md", "content": "overwrite"}},
        ])])
        config = _make_config()

        result = memory_flush(store, session.id, workspace, lambda mc: provider, config)
        assert result == FLUSH_FAILED
        assert (workspace / "notes.md").read_text() == "existing"


class TestOrphanedToolCalls:
    def test_assistant_with_tool_calls_no_results_gets_stubs(self):
        tail = [
            Message(role="assistant", tool_calls=[
                ToolCall(id="tc1", name="file_read", arguments={}),
            ]),
            Message(role="user", content="thanks"),
        ]
        result = _strip_orphaned_tool_messages(tail)
        assert len(result) == 3
        synthetic = [m for m in result if m.role == "tool" and m.tool_call_id == "tc1"]
        assert len(synthetic) == 1
        assert "lost" in synthetic[0].content

    def test_partial_results_stubs_only_missing(self):
        tail = [
            Message(role="assistant", tool_calls=[
                ToolCall(id="tc1", name="file_read", arguments={}),
                ToolCall(id="tc2", name="web_search", arguments={}),
            ]),
            Message(role="tool", content="file contents", tool_call_id="tc1"),
            Message(role="user", content="ok"),
        ]
        result = _strip_orphaned_tool_messages(tail)
        assert len(result) == 4
        tc2_results = [m for m in result if m.role == "tool" and m.tool_call_id == "tc2"]
        assert len(tc2_results) == 1
        assert "lost" in tc2_results[0].content
        tc1_results = [m for m in result if m.role == "tool" and m.tool_call_id == "tc1"]
        assert len(tc1_results) == 1
        assert tc1_results[0].content == "file contents"

    def test_all_results_present_no_stubs(self):
        tail = [
            Message(role="assistant", tool_calls=[
                ToolCall(id="tc1", name="file_read", arguments={}),
            ]),
            Message(role="tool", content="data", tool_call_id="tc1"),
            Message(role="user", content="great"),
        ]
        result = _strip_orphaned_tool_messages(tail)
        assert len(result) == 3
        assert result[1].content == "data"

    def test_mixed_orphaned_results_and_orphaned_calls(self):
        tail = [
            Message(role="tool", content="orphan result", tool_call_id="tc_gone"),
            Message(role="assistant", tool_calls=[
                ToolCall(id="tc1", name="search", arguments={}),
            ]),
            Message(role="user", content="done"),
        ]
        result = _strip_orphaned_tool_messages(tail)
        assert not any(m.tool_call_id == "tc_gone" for m in result)
        tc1_results = [m for m in result if m.role == "tool" and m.tool_call_id == "tc1"]
        assert len(tc1_results) == 1
        assert "lost" in tc1_results[0].content

    def test_orphaned_tool_call_in_compact_produces_valid_session(self, tmp_path):
        store = SessionStore(tmp_path / "sessions.db")
        session = store.get_or_create_main_session("test")
        for i in range(20):
            store.append_message(session.id, "user", f"padding {i}")

        tc = [ToolCall(id="tc_crash", name="shell_exec", arguments={})]
        store.append_message(session.id, "assistant", "running", tool_calls=tc)
        store.append_message(session.id, "user", "what happened?")
        store.append_message(session.id, "assistant", "not sure")
        store.append_message(session.id, "user", "try again")

        config = _make_config(compaction=CompactionConfig(protect_last_n=4))
        provider = FauxProvider([
            faux_response(text="## Goal\nsummary"),
        ])

        compact(
            store, session.id, config,
            lambda mc: provider,
        )
        provider.assert_exhausted()

        history = store.get_history(session.id)
        for msg in history:
            if msg.role == "assistant" and msg.tool_calls:
                for tc in msg.tool_calls:
                    results = [m for m in history if m.tool_call_id == tc.id]
                    assert len(results) == 1, (
                        f"tool_call {tc.id} has {len(results)} results, expected 1"
                    )


class TestOrphanStubOrdering:
    """The repair must not produce the invalid sequence it exists to prevent."""

    def test_stub_stays_next_to_the_call_it_answers(self, tmp_path):
        store = _make_store(tmp_path)
        session = store.get_or_create_main_session("test")
        store.append_message(session.id, "user", "go")
        store.append_message(
            session.id, "assistant", "running",
            [ToolCall(id="tc_crash", name="shell_exec", arguments={})],
        )
        store.append_message(session.id, "user", "what happened?")
        store.append_message(session.id, "assistant", "not sure")
        store.append_message(session.id, "user", "try again")

        config = _make_config(compaction=CompactionConfig(protect_last_n=4))
        provider = FauxProvider([faux_response(text="## Goal\nsummary")])
        stats = compact(store, session.id, config, lambda mc: provider)
        provider.assert_exhausted()

        history = store.get_history(session.id)
        assert stats["after_messages"] == len(history)
        stub_index = next(
            i for i, m in enumerate(history) if m.tool_call_id == "tc_crash"
        )
        assert history[stub_index - 1].role == "assistant"
        assert history[stub_index - 1].tool_calls is not None
        assert stub_index < len(history) - 1
        store.close()

    def test_stub_without_a_timestamp_is_left_alone(self):
        tail = [
            Message(role="assistant", tool_calls=[
                ToolCall(id="tc", name="f", arguments={}),
            ]),
        ]
        result = _strip_orphaned_tool_messages(tail)
        assert result[1].timestamp is None


class TestCheapTierResolvesTheSlot:
    """"cheap" is a model slot, not a routing task, so it is read from config.models."""

    def test_tier_two_runs_on_the_cheap_slot(self):
        calls: list[str] = []

        def provider_fn(mc):
            calls.append(mc.model)
            if mc.model == "faux-main":
                raise RuntimeError("tier 1 down")
            provider = MagicMock()
            provider.complete.return_value = CompletionResponse(
                text="cheap summary", model=mc.model,
            )
            return provider

        config = _make_config()
        assert "cheap" not in config.routing

        result = _summarise(
            [Message(role="user", content="hello")], provider_fn, config,
        )

        assert result == "cheap summary"
        assert calls == ["faux-main", "faux-cheap"]

    def test_missing_cheap_slot_falls_through(self):
        config = _make_config(models={
            "main": ModelConfig(
                provider="faux", model="faux-main",
                base_url="http://localhost", api_key="",
            ),
        })

        def provider_fn(mc):
            raise RuntimeError("down")

        assert _summarise([Message(role="user", content="x")], provider_fn, config) is None


class TestDailyNote:
    """The loop owns daily-log recording. An agent asked by AGENTS.md to
    append as it goes does not; an evening job can fail on a provider
    error; a direct request can land in yesterday's file."""

    def _session(self, tmp_path):
        from faffmonkey.config import DailyNoteConfig
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        store = SessionStore(tmp_path / "state" / "sessions.db")
        session = store.get_or_create_main_session("test")
        config = _make_config(
            timezone=ZoneInfo("Asia/Bangkok"),
            routing={"conversation": "main", "compaction": "cheap"},
            daily_note=DailyNoteConfig(every_turns=3, every_minutes=60),
        )
        return workspace, store, session, config

    def _note_response(self, content):
        return faux_response(tool_calls=[{
            "name": "daily_note", "arguments": {"content": content},
        }])

    def test_capture_sees_conversation_compacted_before_the_note(self, tmp_path):
        """Compaction before capture preserves all pending conversation text for the note."""
        from faffmonkey.runtime.compaction import daily_note, daily_note_due
        workspace, store, session, config = self._session(tmp_path)
        _populate_session(store, session.id, 6)
        store.append_message(
            session.id, "assistant", "running",
            [ToolCall(id="tc_crash", name="shell_exec", arguments={})],
        )
        store.append_message(session.id, "user", "what happened?")
        store.append_message(session.id, "assistant", "not sure")
        original = store.get_history(session.id)
        config.compaction = CompactionConfig(protect_last_n=3)
        summariser = FauxProvider([faux_response(text="## Goal\nsummary")])
        compact(store, session.id, config, lambda mc: summariser)
        summariser.assert_exhausted()
        assert len([m for m in store.get_history(session.id) if m.role == "user"]) == 1
        assert daily_note_due(store, session.id, config.daily_note)
        provider = FauxProvider([self._note_response("Kept the conversation.")])

        assert daily_note(store, session.id, workspace, lambda mc: provider, config)
        provider.assert_exhausted()

        assert [(m.role, m.content) for m in provider.calls[0].messages[1:]] == [
            (m.role, m.content) for m in original
        ]
        assert store.daily_note_at(session.id) == original[-1].timestamp
        notes = list((workspace / "memory" / "daily").glob("*.md"))
        assert len(notes) == 1 and "Kept the conversation." in notes[0].read_text()

    def test_appends_to_the_latest_message_date_in_the_configured_timezone(self, tmp_path):
        from faffmonkey.runtime.compaction import daily_note
        workspace, store, session, config = self._session(tmp_path)
        store.append_message(
            session.id, "user", "the deadline moved to Friday",
            timestamp="2026-08-24T17:19:00+00:00",
        )
        store.append_message(
            session.id, "assistant", "noted", timestamp="2026-08-24T17:20:00+00:00",
        )
        provider = FauxProvider([self._note_response("Deadline moved to Friday.")])

        assert daily_note(store, session.id, workspace, lambda mc: provider, config)

        daily = workspace / "memory" / "daily"
        assert sorted(p.name for p in daily.iterdir()) == ["2026-08-25.md"]
        text = (daily / "2026-08-25.md").read_text()
        assert text.startswith("# 2026-08-25\n")
        assert "- 00:20 Deadline moved to Friday." in text
        assert provider.calls[0].model == "faux-cheap"

    def test_prompt_and_tool_name_the_file_date_before_midnight_passes(self, tmp_path):
        """The prompt, tool and saved file share the request's local date across midnight."""
        from faffmonkey.runtime.compaction import daily_note
        workspace, store, session, config = self._session(tmp_path)
        store.append_message(
            session.id, "user", "the deadline moved to Friday",
            timestamp="2026-08-24T16:59:00+00:00",
        )
        provider = MagicMock()

        def respond(request):
            store.append_message(
                session.id, "assistant", "noted", timestamp="2026-08-24T17:00:00+00:00",
            )
            return self._note_response("The user's deadline moved to Friday.")

        provider.complete.side_effect = respond
        assert daily_note(store, session.id, workspace, lambda mc: provider, config)
        request = provider.complete.call_args.args[0]
        for text in (
            request.messages[0].content, request.tools[0]["function"]["description"],
        ):
            assert "memory/daily/2026-08-24.md" in text
            assert "2026-08-25" not in text

        daily = workspace / "memory" / "daily"
        assert sorted(p.name for p in daily.iterdir()) == ["2026-08-24.md"]
        assert "- 23:59 The user's deadline moved to Friday." in (daily / "2026-08-24.md").read_text()

    def test_model_never_chooses_the_path(self, tmp_path):
        from faffmonkey.runtime.compaction import daily_note
        workspace, store, session, config = self._session(tmp_path)
        store.append_message(session.id, "user", "remember this")
        provider = FauxProvider([faux_response(tool_calls=[
            {"name": "file_write", "arguments": {"path": "MEMORY.md", "content": "x"}},
            {"name": "file_write", "arguments": {"path": "memory/daily/2026-08-24.md", "content": "x"}},
            {"name": "daily_note", "arguments": {"content": "kept"}},
        ])])

        assert daily_note(store, session.id, workspace, lambda mc: provider, config)

        assert not (workspace / "MEMORY.md").exists()
        assert not (workspace / "memory" / "daily" / "2026-08-24.md").exists()
        written = list((workspace / "memory" / "daily").iterdir())
        assert len(written) == 1 and "kept" in written[0].read_text()

    def test_existing_log_is_only_ever_appended_to(self, tmp_path):
        from faffmonkey.runtime.compaction import daily_note
        workspace, store, session, config = self._session(tmp_path)
        today = datetime.now(config.timezone).date().isoformat()
        log = workspace / "memory" / "daily" / f"{today}.md"
        log.parent.mkdir(parents=True)
        log.write_text(f"# {today}\n\nMorning message sent 07:30\n")
        store.append_message(session.id, "user", "hello")
        provider = FauxProvider([self._note_response("Said hello.")])

        daily_note(store, session.id, workspace, lambda mc: provider, config)

        text = log.read_text()
        assert text.startswith(f"# {today}\n\nMorning message sent 07:30\n")
        assert text.rstrip().endswith("Said hello.")

    def test_nothing_worth_keeping_advances_the_cursor_without_writing(self, tmp_path):
        from faffmonkey.runtime.compaction import daily_note, daily_note_due
        workspace, store, session, config = self._session(tmp_path)
        for i in range(3):
            store.append_message(session.id, "user", f"small talk {i}")
        assert daily_note_due(store, session.id, config.daily_note)
        provider = FauxProvider([faux_response(text="NOTHING_TO_SAVE")])

        assert daily_note(store, session.id, workspace, lambda mc: provider, config)

        assert not (workspace / "memory").exists()
        assert store.daily_note_at(session.id) is not None
        assert not daily_note_due(store, session.id, config.daily_note)

    @pytest.mark.parametrize("same_model", [False, True])
    def test_prose_on_every_route_leaves_the_cursor_for_a_retry(self, tmp_path, same_model):
        """Unconfirmed capture keeps pending messages, and each model gets one correction."""
        from faffmonkey.runtime.compaction import daily_note, daily_note_due
        workspace, store, session, config = self._session(tmp_path)
        store.append_message(session.id, "user", "already captured")
        cursor = store.get_history(session.id)[-1].timestamp
        store.set_daily_note_at(session.id, cursor)
        for i in range(3):
            store.append_message(session.id, "user", f"new plan {i}")
        if same_model:
            config.routing["conversation"] = "cheap"
        provider = MagicMock()
        provider.complete.return_value = faux_response(text="The user has new plans.")

        assert daily_note(store, session.id, workspace, lambda mc: provider, config) is False

        assert store.daily_note_at(session.id) == cursor
        assert not (workspace / "memory").exists()
        assert daily_note_due(store, session.id, config.daily_note)
        assert [call.args[0].model for call in provider.complete.call_args_list] == (
            ["faux-cheap"] * 2 if same_model else ["faux-cheap"] * 2 + ["faux-main"] * 2
        )

    @pytest.mark.parametrize("wrong_tool", [False, True])
    def test_correction_saves_the_note_and_advances_the_cursor(self, tmp_path, wrong_tool):
        """A valid note after one correction saves the pending conversation."""
        from faffmonkey.runtime.compaction import daily_note
        workspace, store, session, config = self._session(tmp_path)
        store.append_message(session.id, "user", "the deadline moved to Friday")
        first = faux_response(tool_calls=[{"name": "file_write", "arguments": {}}]) if wrong_tool else (
            faux_response(text="The user's deadline moved to Friday.")
        )
        provider = FauxProvider([
            first, self._note_response("The user's deadline moved to Friday."),
        ])

        assert daily_note(store, session.id, workspace, lambda mc: provider, config)
        provider.assert_exhausted()

        assert store.daily_note_at(session.id) == store.get_history(session.id)[-1].timestamp
        notes = list((workspace / "memory" / "daily").glob("*.md"))
        assert len(notes) == 1 and "The user's deadline moved to Friday." in notes[0].read_text()
        correction = provider.calls[1].messages[-1].content
        assert "daily_note" in correction
        assert "file_write is the only tool" not in correction

    def test_provider_failure_leaves_the_cursor_for_a_retry(self, tmp_path):
        from faffmonkey.runtime.compaction import daily_note
        workspace, store, session, config = self._session(tmp_path)
        store.append_message(session.id, "user", "hello")
        failing = MagicMock()
        failing.complete.side_effect = RuntimeError("connection error")

        assert daily_note(store, session.id, workspace, lambda mc: failing, config) is False
        assert store.daily_note_at(session.id) is None

    def test_idle_session_is_never_due(self, tmp_path):
        from faffmonkey.runtime.compaction import daily_note_due
        _, store, session, config = self._session(tmp_path)
        assert not daily_note_due(store, session.id, config.daily_note)
        store.append_message(session.id, "assistant", "cron delivery with no user turn")
        assert not daily_note_due(store, session.id, config.daily_note)

    def test_due_after_enough_turns_or_enough_time(self, tmp_path):
        from datetime import timezone as tz
        from faffmonkey.runtime.compaction import daily_note_due
        _, store, session, config = self._session(tmp_path)
        now = datetime(2026, 8, 25, 12, 0, tzinfo=tz.utc)

        store.append_message(
            session.id, "user", "one",
            timestamp=(now - timedelta(minutes=30)).isoformat(),
        )
        assert not daily_note_due(store, session.id, config.daily_note, now=now)
        assert daily_note_due(
            store, session.id, config.daily_note, now=now + timedelta(minutes=31),
        )

        store.append_message(session.id, "user", "two", timestamp=(now - timedelta(minutes=20)).isoformat())
        store.append_message(session.id, "user", "three", timestamp=(now - timedelta(minutes=10)).isoformat())
        assert daily_note_due(store, session.id, config.daily_note, now=now)

    def test_only_conversation_since_the_last_note_is_sent(self, tmp_path):
        from faffmonkey.runtime.compaction import daily_note
        workspace, store, session, config = self._session(tmp_path)
        store.append_message(session.id, "user", "first hour")
        provider = FauxProvider([
            faux_response(text="NOTHING_TO_SAVE"), faux_response(text="NOTHING_TO_SAVE"),
        ])
        daily_note(store, session.id, workspace, lambda mc: provider, config)
        store.append_message(session.id, "user", "second hour")
        store.append_message(
            session.id, "tool", "tool output", tool_call_id="c1",
        )

        daily_note(store, session.id, workspace, lambda mc: provider, config)

        sent = [m.content for m in provider.calls[1].messages if m.role != "system"]
        assert sent == ["second hour"]


_TEMPLATE_SKILLS = Path(__file__).parent.parent / "templates" / "workspace" / "skills"


class TestMemoryIndexRefresh:
    """The runtime refreshes index.sqlite after its own writes. Refreshing
    only on search leaves it stale for as long as the agent never
    searches, however many daily logs are written."""

    def _workspace(self, tmp_path, skill=True):
        workspace = tmp_path / "workspace"
        (workspace / "skills").mkdir(parents=True)
        if skill:
            shutil.copytree(
                _TEMPLATE_SKILLS / "memory-search", workspace / "skills" / "memory-search",
            )
        store = SessionStore(tmp_path / "state" / "sessions.db")
        session = store.get_or_create_main_session("test")
        return workspace, store, session

    def _indexed(self, workspace):
        db = workspace / "skills-data" / "memory-search" / "index.sqlite"
        if not db.exists():
            return None
        conn = sqlite3.connect(db)
        try:
            return {row[0] for row in conn.execute("SELECT file_path FROM file_hashes")}
        finally:
            conn.close()

    def _note(self, content):
        return faux_response(tool_calls=[{
            "name": "daily_note", "arguments": {"content": content},
        }])

    def test_daily_note_indexes_the_log_it_wrote(self, tmp_path):
        from faffmonkey.runtime.compaction import daily_note
        workspace, store, session = self._workspace(tmp_path)
        store.append_message(session.id, "user", "the deadline moved")
        provider = FauxProvider([self._note("Deadline moved to Friday.")])
        config = _make_config()

        assert daily_note(store, session.id, workspace, lambda mc: provider, config)

        today = datetime.now(config.timezone).date().isoformat()
        assert self._indexed(workspace) == {f"memory/daily/{today}.md"}

    def test_saved_flush_indexes_what_it_wrote(self, tmp_path):
        workspace, store, session = self._workspace(tmp_path)
        store.append_message(session.id, "user", "ping")
        provider = FauxProvider([_flush_ok_response()])

        result = memory_flush(store, session.id, workspace, lambda mc: provider, _make_config())

        assert result == FLUSH_SAVED
        assert self._indexed(workspace) == {"MEMORY.md"}

    def test_nothing_written_leaves_the_index_alone(self, tmp_path):
        from faffmonkey.runtime.compaction import daily_note
        workspace, store, session = self._workspace(tmp_path)
        store.append_message(session.id, "user", "small talk")
        provider = FauxProvider([faux_response(text="NOTHING_TO_SAVE")])

        assert daily_note(store, session.id, workspace, lambda mc: provider, _make_config())

        assert self._indexed(workspace) is None

    def test_skill_not_installed_is_not_an_error(self, tmp_path):
        from faffmonkey.runtime.compaction import daily_note
        workspace, store, session = self._workspace(tmp_path, skill=False)
        store.append_message(session.id, "user", "remember this")
        provider = FauxProvider([self._note("Remembered.")])

        assert daily_note(store, session.id, workspace, lambda mc: provider, _make_config())

        assert len(list((workspace / "memory" / "daily").iterdir())) == 1
        assert not (workspace / "skills-data").exists()

    def test_index_failure_does_not_fail_the_write(self, tmp_path, caplog):
        workspace, store, session = self._workspace(tmp_path, skill=False)
        skill = workspace / "skills" / "memory-search"
        (skill / "scripts").mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: memory-search\nactions: index, search\n---\n")
        (skill / "scripts" / "index.py").write_text("import sys\nsys.exit('index blew up')\n")
        store.append_message(session.id, "user", "ping")
        provider = FauxProvider([_flush_ok_response()])

        with caplog.at_level("WARNING"):
            result = memory_flush(store, session.id, workspace, lambda mc: provider, _make_config())

        assert result == FLUSH_SAVED
        assert (workspace / "MEMORY.md").read_text() == "flushed"
        assert "index blew up" in caplog.text


class TestRemoveDailyNotes:
    def test_only_capture_entries_in_the_inclusive_minute_window_are_removed(self, tmp_path):
        """Removal preserves every byte outside matching capture entries."""
        from faffmonkey.runtime.compaction import remove_daily_notes

        daily = tmp_path / "memory" / "daily"
        daily.mkdir(parents=True)
        path = daily / "2026-08-25.md"
        before = b"# 2026-08-25\r\n\r\n- 09:59 Earlier\r\n"
        removed = b"\n- 10:00 First\n\n- 10:30 Second\n  continuation\n"
        after = b"Handwritten line  \n\n- 07:00 Morning\n\n- 10:31 Later\n"
        path.write_bytes(before + removed + after)
        start = datetime(2026, 8, 25, 10, 0, 59, tzinfo=ZoneInfo("Asia/Bangkok"))
        end = start.replace(minute=30, second=0)

        assert remove_daily_notes(tmp_path, start, end)
        assert path.read_bytes() == before + after
        assert not remove_daily_notes(tmp_path, start, end)

    def test_window_across_midnight_removes_both_dates(self, tmp_path):
        """Each date uses its own inclusive portion of a multi-day window."""
        from faffmonkey.runtime.compaction import remove_daily_notes

        daily = tmp_path / "memory" / "daily"
        daily.mkdir(parents=True)
        first = daily / "2026-08-25.md"
        second = daily / "2026-08-26.md"
        kept = b"# 2026-08-25\n\n- 23:58 Earlier\n"
        first.write_bytes(kept + b"\n- 23:59 Before midnight\n")
        second.write_bytes(b"# 2026-08-26\n\n- 00:00 After midnight\n\n- 00:02 Later\n")

        assert remove_daily_notes(
            tmp_path,
            datetime(2026, 8, 25, 23, 59, tzinfo=timezone.utc),
            datetime(2026, 8, 26, 0, 1, tzinfo=timezone.utc),
        )
        assert first.read_bytes() == kept
        assert second.read_bytes() == b"# 2026-08-26\n\n- 00:02 Later\n"
