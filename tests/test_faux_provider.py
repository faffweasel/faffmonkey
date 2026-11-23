"""The shared provider fake must preserve scripts, requests and tool calls.

Silent exhaustion or coercion would hide defects in the suites using it.
Protocol compatibility is checked in test_seam_conformance.py.
"""

from __future__ import annotations

import pytest

from faffmonkey.types import CompletionRequest, CompletionResponse, ToolCall

from tests.faux_provider import FauxProvider, faux_response


class TestFauxProvider:
    def test_script_order_recording_and_exhaustion(self):
        fp = FauxProvider([
            faux_response(text="first"),
            faux_response(text="second"),
        ])
        req = CompletionRequest(messages=[], model="faux")
        second_req = CompletionRequest(messages=[], model="other")
        with pytest.raises(AssertionError, match="never consumed"):
            fp.assert_exhausted()
        assert fp.complete(req).text == "first"
        with pytest.raises(AssertionError, match="never consumed"):
            fp.assert_exhausted()
        assert fp.complete(second_req).text == "second"
        assert fp.calls == [req, second_req]
        fp.assert_exhausted()
        with pytest.raises(StopIteration):
            fp.complete(req)


class TestFauxResponse:
    def test_text_only(self):
        assert faux_response(text="hello") == CompletionResponse(text="hello", model="faux")

    def test_with_tool_calls(self):
        r = faux_response(tool_calls=[
            {"name": "file_write", "arguments": {"path": "test.txt", "content": "x"}},
            {"name": "file_read"},
            {"id": "my_id", "name": "file_read", "arguments": {"path": "test.txt"}},
        ])
        assert r.tool_calls == [
            ToolCall(id="call_0", name="file_write", arguments={"path": "test.txt", "content": "x"}),
            ToolCall(id="call_1", name="file_read", arguments={}),
            ToolCall(id="my_id", name="file_read", arguments={"path": "test.txt"}),
        ]
