"""Silent exhaustion or coercion in the provider fake would hide suite defects."""

import pytest

from faffmonkey.types import CompletionRequest, CompletionResponse, ToolCall

from tests.faux_provider import FauxProvider, faux_response


def test_script_order_recording_and_exhaustion() -> None:
    fp = FauxProvider([
        faux_response(text="first"),
        faux_response(text="second"),
    ])
    req = CompletionRequest(messages=[], model="faux")
    second_req = CompletionRequest(messages=[], model="other")
    with pytest.raises(AssertionError, match="never consumed"):
        fp.assert_exhausted()
    assert fp.complete(req) == CompletionResponse(text="first", model="faux")
    with pytest.raises(AssertionError, match="never consumed"):
        fp.assert_exhausted()
    assert fp.complete(second_req).text == "second"
    assert fp.calls == [req, second_req]
    fp.assert_exhausted()
    with pytest.raises(StopIteration):
        fp.complete(req)


def test_with_tool_calls() -> None:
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
