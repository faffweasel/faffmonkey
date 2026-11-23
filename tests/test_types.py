import base64
import json
import logging

import pytest

from faffmonkey.types import (
    Message,
    TokenUsage,
    ToolCall,
    dict_to_message,
    message_to_dict,
    usage_from_dict,
)


class TestMessageToDict:
    def test_tool_calls_serialised(self):
        msg = Message(role="assistant", tool_calls=[
            ToolCall(id="1", name="read", arguments={"path": "日記.md"}),
            ToolCall(id="2", name="search", arguments={"query": "hello"}),
        ])
        wire = message_to_dict(msg)
        for call in wire["tool_calls"]:
            call["function"]["arguments"] = json.loads(call["function"]["arguments"])
        assert wire == {"role": "assistant", "tool_calls": [
            {"id": "1", "type": "function", "function": {"name": "read", "arguments": {"path": "日記.md"}}},
            {"id": "2", "type": "function", "function": {"name": "search", "arguments": {"query": "hello"}}},
        ]}

    def test_non_serialisable_arguments_fall_back_with_warning(self, tmp_path, caplog):
        msg = Message(role="assistant", tool_calls=[ToolCall(
            id="1", name="broken", arguments={"path": tmp_path / "note.md"},
        )])
        with caplog.at_level(logging.WARNING):
            wire = message_to_dict(msg)
        assert wire["tool_calls"][0]["function"]["arguments"] == "{}"
        assert "failed to serialize tool_call arguments for broken" in caplog.text

    def test_empty_content_is_sent_as_an_empty_string(self):
        """Endpoints require content unless an assistant message carries tool calls."""
        for role in ("user", "assistant", "system"):
            assert message_to_dict(Message(role=role)) == {"role": role, "content": ""}
        assert message_to_dict(Message(role="tool", tool_call_id="c1")) == {
            "role": "tool", "content": "", "tool_call_id": "c1",
        }


class TestDictToMessage:
    @pytest.mark.parametrize("role", ["system", "user", "assistant", "tool"])
    def test_valid_roles_keep_content(self, role):
        assert dict_to_message({"role": role, "content": "hi"}) == Message(role=role, content="hi")

    @pytest.mark.parametrize("data,warning", [
        ({"content": "orphan"}, "missing 'role'"),
        ({"role": "", "content": "orphan"}, "missing 'role'"),
        ({"role": "function", "content": "orphan"}, "unrecognised role"),
    ], ids=["missing", "empty", "unknown"])
    def test_invalid_role_is_dropped_with_warning(self, data, warning, caplog):
        with caplog.at_level(logging.WARNING):
            assert dict_to_message(data) is None
        assert warning in caplog.text

    @pytest.mark.parametrize("tool_calls", [None, "not a list"])
    def test_non_list_tool_calls_are_ignored(self, tool_calls):
        assert dict_to_message({"role": "assistant", "tool_calls": tool_calls}) == Message(role="assistant")

    def test_non_dict_calls_are_skipped_without_losing_valid_neighbors(self):
        data = {"role": "assistant", "tool_calls": [
            "garbage", 42, {"id": "1", "name": "real", "arguments": {"key": "val"}},
        ]}
        assert dict_to_message(data) == Message(role="assistant", tool_calls=[
            ToolCall(id="1", name="real", arguments={"key": "val"}),
        ])

    def test_null_content(self):
        assert dict_to_message({"role": "assistant", "content": None}) == Message(role="assistant")

    @pytest.mark.parametrize("arguments", [[1, 2], "bad", 42, None])
    def test_non_object_arguments_become_empty_with_warning(self, arguments, caplog):
        data = {"role": "assistant", "tool_calls": [
            {"id": "tc1", "name": "f", "arguments": arguments},
        ]}
        with caplog.at_level(logging.WARNING):
            assert dict_to_message(data) == Message(role="assistant", tool_calls=[
                ToolCall(id="tc1", name="f", arguments={}),
            ])
        assert "arguments" in caplog.text

    def test_missing_arguments_default_to_empty(self):
        assert dict_to_message({"role": "assistant", "tool_calls": [{"id": "1", "name": "f"}]}) == Message(
            role="assistant", tool_calls=[ToolCall(id="1", name="f", arguments={})],
        )


class TestUsageFromDict:
    @pytest.mark.parametrize("values", [(10, 20, 30), ("10", "20", "30")], ids=["numbers", "strings"])
    def test_numeric_fields_are_preserved(self, values):
        assert usage_from_dict(dict(zip(
            ("prompt_tokens", "completion_tokens", "total_tokens"), values,
        ))) == TokenUsage(prompt_tokens=10, completion_tokens=20, total_tokens=30)

    @pytest.mark.parametrize("value", ["not_a_number", None])
    def test_invalid_counter_returns_default(self, value):
        assert usage_from_dict({"prompt_tokens": value}) == TokenUsage()

    @pytest.mark.parametrize("value", [None, [1, 2, 3], "bad"])
    def test_non_object_usage_returns_default(self, value):
        assert usage_from_dict(value) == TokenUsage()


class TestImageMessages:
    """Images travel as paths and expand to content parts."""

    def test_image_expands_to_content_parts(self, tmp_path):
        path = tmp_path / "shot.png"
        image = b"\x89PNG\r\n\x1a\n" + b"image payload"
        path.write_bytes(image)
        wire = message_to_dict(Message(role="user", content="what is this?", images=[str(path)]))
        assert wire == {"role": "user", "content": [
            {"type": "text", "text": "what is this?"},
            {"type": "image_url", "image_url": {
                "url": "data:image/png;base64," + base64.b64encode(image).decode(),
            }},
        ]}

    def test_caption_free_image_still_serialises(self, tmp_path):
        path = tmp_path / "shot.png"
        path.write_bytes(b"image payload")
        wire = message_to_dict(Message(role="user", images=[str(path)]))
        assert wire == {"role": "user", "content": [{
            "type": "image_url", "image_url": {
                "url": "data:image/png;base64," + base64.b64encode(b"image payload").decode(),
            },
        }]}

    @pytest.mark.parametrize("options,size", [
        ({}, 10 * 1024 * 1024), ({"max_image_mib": 5}, 5 * 1024 * 1024),
    ], ids=["default-cap", "smaller-cap"])
    def test_image_at_selected_cap_is_sent_intact(self, tmp_path, options, size):
        path = tmp_path / "photo.jpg"
        with path.open("wb") as image:
            image.truncate(size)
        wire = message_to_dict(Message(role="user", images=[str(path)]), **options)
        assert wire == {"role": "user", "content": [{
            "type": "image_url", "image_url": {
                "url": "data:image/jpeg;base64," + base64.b64encode(path.read_bytes()).decode(),
            },
        }]}

    @pytest.mark.parametrize("options,size", [
        ({}, 10 * 1024 * 1024 + 1), ({"max_image_mib": 5}, 5 * 1024 * 1024 + 1),
    ], ids=["default-cap", "smaller-cap"])
    def test_image_over_selected_cap_becomes_a_path_note(self, tmp_path, options, size):
        path = tmp_path / "photo.jpg"
        with path.open("wb") as image:
            image.truncate(size)
        assert message_to_dict(Message(role="user", images=[str(path)]), **options) == {
            "role": "user", "content": [{"type": "text", "text": f"[image unavailable: {path}]"}],
        }

    def test_missing_file_becomes_a_note_not_a_crash(self, tmp_path):
        path = tmp_path / "gone.png"
        assert message_to_dict(Message(role="user", content="hi", images=[str(path)])) == {
            "role": "user", "content": [
                {"type": "text", "text": "hi"},
                {"type": "text", "text": f"[image unavailable: {path}]"},
            ],
        }

    def test_unsupported_extension_is_skipped(self, tmp_path):
        path = tmp_path / "notes.txt"
        path.write_text("hello")
        assert message_to_dict(Message(role="user", images=[str(path)])) == {
            "role": "user", "content": [{"type": "text", "text": f"[image unavailable: {path}]"}],
        }

    def test_images_round_trip_through_dict_to_message(self):
        assert dict_to_message({"role": "user", "content": "x", "images": ["a.png", "b.png"]}) == Message(
            role="user", content="x", images=["a.png", "b.png"],
        )

    def test_non_list_images_are_ignored(self):
        assert dict_to_message({"role": "user", "content": "x", "images": "a.png"}) == Message(role="user", content="x")
