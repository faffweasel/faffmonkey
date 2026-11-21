import base64
import json
from pathlib import Path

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
    def test_basic_roundtrip(self):
        msg = Message(role="user", content="hello")
        d = message_to_dict(msg)
        assert d == {"role": "user", "content": "hello"}

    def test_tool_calls_serialised(self):
        msg = Message(
            role="assistant",
            tool_calls=[ToolCall(id="1", name="test", arguments={"a": 1})],
        )
        d = message_to_dict(msg)
        assert json.loads(d["tool_calls"][0]["function"]["arguments"]) == {"a": 1}

    def test_non_serialisable_arguments_falls_back(self):
        msg = Message(
            role="assistant",
            tool_calls=[ToolCall(
                id="1", name="test",
                arguments={"path": Path("/tmp/secret")},
            )],
        )
        d = message_to_dict(msg)
        assert d["tool_calls"][0]["function"]["arguments"] == "{}"

    def test_empty_content_is_sent_as_an_empty_string(self):
        # Wire rule: a message without tool_calls always has a content
        # key. Ollama's compat endpoint rejects a missing key and accepts
        # an empty string.
        for role in ("user", "assistant", "system"):
            assert message_to_dict(Message(role=role, content="")) == {
                "role": role, "content": "",
            }
        d = message_to_dict(Message(role="tool", content="", tool_call_id="c1"))
        assert d == {"role": "tool", "content": "", "tool_call_id": "c1"}

    def test_tool_call_message_may_still_omit_empty_content(self):
        msg = Message(
            role="assistant", content="",
            tool_calls=[ToolCall(id="1", name="f", arguments={})],
        )
        d = message_to_dict(msg)
        assert "content" not in d
        assert d["tool_calls"][0]["id"] == "1"


class TestDictToMessage:
    def test_basic(self):
        msg = dict_to_message({"role": "user", "content": "hi"})
        assert msg.role == "user"
        assert msg.content == "hi"

    def test_empty_role_returns_none(self):
        assert dict_to_message({"role": "", "content": "hi"}) is None

    def test_missing_role_returns_none(self):
        assert dict_to_message({"content": "hi"}) is None


class TestUsageFromDict:
    def test_basic(self):
        usage = usage_from_dict({"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30})
        assert usage.prompt_tokens == 10
        assert usage.completion_tokens == 20
        assert usage.total_tokens == 30

    def test_string_values_coerced(self):
        usage = usage_from_dict({"prompt_tokens": "10", "completion_tokens": "20", "total_tokens": "30"})
        assert usage.prompt_tokens == 10

    def test_non_numeric_string_returns_default(self):
        usage = usage_from_dict({"prompt_tokens": "not_a_number"})
        assert usage == TokenUsage()

    def test_none_value_returns_default(self):
        usage = usage_from_dict({"prompt_tokens": None})
        assert usage == TokenUsage()


class TestDefensiveDictToMessage:
    def test_none_tool_calls(self):
        msg = dict_to_message({"role": "assistant", "tool_calls": None})
        assert msg.tool_calls is None

    def test_string_tool_calls_ignored(self):
        msg = dict_to_message({"role": "assistant", "tool_calls": "not a list"})
        assert msg.tool_calls is None

    def test_non_dict_elements_skipped(self):
        d = {
            "role": "assistant",
            "tool_calls": [
                "garbage",
                42,
                {"id": "1", "name": "real", "arguments": {}},
            ],
        }
        msg = dict_to_message(d)
        assert msg.tool_calls is not None
        assert len(msg.tool_calls) == 1
        assert msg.tool_calls[0].name == "real"

    def test_null_content(self):
        msg = dict_to_message({"role": "assistant", "content": None})
        assert msg.content == ""


class TestDefensiveUsageFromDict:
    def test_none_input(self):
        assert usage_from_dict(None) == TokenUsage()

    def test_list_input(self):
        assert usage_from_dict([1, 2, 3]) == TokenUsage()

    def test_string_input(self):
        assert usage_from_dict("bad") == TokenUsage()


class TestFallbackBranchArgumentsCoerced:
    def test_list_arguments_coerced_to_empty_dict(self):
        d = {
            "role": "assistant",
            "tool_calls": [{"id": "1", "name": "f", "arguments": [1, 2]}],
        }
        msg = dict_to_message(d)
        assert msg.tool_calls is not None
        assert msg.tool_calls[0].arguments == {}

    def test_string_arguments_coerced_to_empty_dict(self):
        d = {
            "role": "assistant",
            "tool_calls": [{"id": "1", "name": "f", "arguments": "bad"}],
        }
        msg = dict_to_message(d)
        assert msg.tool_calls is not None
        assert msg.tool_calls[0].arguments == {}

    def test_int_arguments_coerced_to_empty_dict(self):
        d = {
            "role": "assistant",
            "tool_calls": [{"id": "1", "name": "f", "arguments": 42}],
        }
        msg = dict_to_message(d)
        assert msg.tool_calls is not None
        assert msg.tool_calls[0].arguments == {}

    def test_dict_arguments_preserved(self):
        d = {
            "role": "assistant",
            "tool_calls": [{"id": "1", "name": "f", "arguments": {"key": "val"}}],
        }
        msg = dict_to_message(d)
        assert msg.tool_calls is not None
        assert msg.tool_calls[0].arguments == {"key": "val"}

    def test_missing_arguments_defaults_to_empty_dict(self):
        d = {
            "role": "assistant",
            "tool_calls": [{"id": "1", "name": "f"}],
        }
        msg = dict_to_message(d)
        assert msg.tool_calls is not None
        assert msg.tool_calls[0].arguments == {}

    def test_none_arguments_coerced(self):
        d = {
            "role": "assistant",
            "tool_calls": [{"id": "1", "name": "f", "arguments": None}],
        }
        msg = dict_to_message(d)
        assert msg.tool_calls is not None
        assert msg.tool_calls[0].arguments == {}

    def test_logs_warning_on_coercion(self, caplog):
        import logging
        d = {
            "role": "assistant",
            "tool_calls": [{"id": "tc1", "name": "f", "arguments": [1]}],
        }
        with caplog.at_level(logging.WARNING):
            dict_to_message(d)
        assert any("arguments is list" in r.message for r in caplog.records)


class TestUnrecognisedRoleDropped:
    def test_unknown_role_returns_none(self):
        assert dict_to_message({"role": "function", "content": "hi"}) is None

    def test_arbitrary_role_returns_none(self):
        assert dict_to_message({"role": "admin", "content": "hi"}) is None

    def test_valid_roles_accepted(self):
        for role in ("system", "user", "assistant", "tool"):
            msg = dict_to_message({"role": role, "content": "hi"})
            assert msg is not None
            assert msg.role == role

    def test_logs_warning_on_unrecognised_role(self, caplog):
        import logging
        with caplog.at_level(logging.WARNING):
            dict_to_message({"role": "function", "content": "hi"})
        assert any("unrecognised role" in r.message for r in caplog.records)


class TestMalformedRoleLogsWarning:
    def test_missing_role_logs_warning(self, caplog):
        import logging
        with caplog.at_level(logging.WARNING):
            result = dict_to_message({"content": "orphan"})
        assert result is None
        assert any("missing 'role'" in r.message for r in caplog.records)

    def test_empty_role_logs_warning(self, caplog):
        import logging
        with caplog.at_level(logging.WARNING):
            result = dict_to_message({"role": "", "content": "orphan"})
        assert result is None
        assert any("missing 'role'" in r.message for r in caplog.records)


class TestMessageToDictLogsWarning:
    def test_unserializable_arguments_logs_warning(self, caplog):
        import logging
        msg = Message(
            role="assistant",
            tool_calls=[ToolCall(
                id="1", name="broken",
                arguments={"path": Path("/tmp/secret")},
            )],
        )
        with caplog.at_level(logging.WARNING):
            d = message_to_dict(msg)
        assert d["tool_calls"][0]["function"]["arguments"] == "{}"
        assert any("failed to serialize tool_call arguments for broken" in r.message for r in caplog.records)


class TestImageMessages:
    """Images travel as paths and expand to content parts."""

    def _png(self, tmp_path, name="shot.png"):
        path = tmp_path / name
        path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * 32)
        return path

    def test_image_expands_to_content_parts(self, tmp_path):
        path = self._png(tmp_path)
        d = message_to_dict(Message(role="user", content="what is this?", images=[str(path)]))

        assert d["content"][0] == {"type": "text", "text": "what is this?"}
        assert d["content"][1]["type"] == "image_url"
        assert d["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")

    def test_caption_free_image_still_serialises(self, tmp_path):
        d = message_to_dict(Message(role="user", images=[str(self._png(tmp_path))]))
        assert len(d["content"]) == 1
        assert d["content"][0]["type"] == "image_url"

    def test_missing_file_becomes_a_note_not_a_crash(self, tmp_path):
        d = message_to_dict(Message(role="user", content="hi", images=[str(tmp_path / "gone.png")]))
        assert d["content"][1]["type"] == "text"
        assert "image unavailable" in d["content"][1]["text"]

    def test_oversized_image_is_skipped(self, tmp_path):
        path = tmp_path / "huge.jpg"
        with path.open("wb") as image:
            image.truncate(10 * 1024 * 1024 + 1)
        d = message_to_dict(Message(role="user", images=[str(path)]))
        assert "image unavailable" in d["content"][0]["text"]

    @pytest.mark.parametrize("limit,size,accepted", [
        (None, 7 * 1024 * 1024, True),
        (5, 7 * 1024 * 1024, False),
        (5, 5 * 1024 * 1024, True),
        (5, 5 * 1024 * 1024 + 1, False),
        (12, 11 * 1024 * 1024, True),
    ])
    def test_image_limit_controls_serialized_content(
        self, tmp_path: Path, limit: int | None, size: int, accepted: bool,
    ) -> None:
        """Images within the selected cap are sent intact; larger images become path notes."""
        path = tmp_path / "photo.jpg"
        with path.open("wb") as image:
            image.truncate(size)
        message = Message(role="user", content="Describe this.", images=[str(path)])
        wire = message_to_dict(message) if limit is None else message_to_dict(message, limit)
        assert wire["content"][0] == {"type": "text", "text": "Describe this."}
        part = wire["content"][1]
        if accepted:
            assert part["type"] == "image_url"
            prefix, data = part["image_url"]["url"].split(",", 1)
            assert prefix == "data:image/jpeg;base64"
            assert base64.b64decode(data) == path.read_bytes()
        else:
            assert part == {"type": "text", "text": f"[image unavailable: {path}]"}

    def test_unsupported_extension_is_skipped(self, tmp_path):
        path = tmp_path / "notes.txt"
        path.write_text("hello")
        d = message_to_dict(Message(role="user", images=[str(path)]))
        assert "image unavailable" in d["content"][0]["text"]

    def test_images_round_trip_through_dict_to_message(self):
        msg = dict_to_message({"role": "user", "content": "x", "images": ["a.png", "b.png"]})
        assert msg.images == ["a.png", "b.png"]

    def test_non_list_images_are_ignored(self):
        assert dict_to_message({"role": "user", "content": "x", "images": "a.png"}).images == []
