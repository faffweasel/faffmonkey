import json
import urllib.error
from datetime import datetime, timezone
from io import BytesIO
from unittest.mock import MagicMock, patch

import pytest

from faffmonkey.config import ConfigError
from faffmonkey.seams.provider_openai_compat import (
    OpenAICompatProvider,
    _MAX_RESPONSE_BYTES,
)
from faffmonkey.types import (
    AuthError,
    CompletionRequest,
    CompletionResponse,
    ContextLengthError,
    Message,
    ProviderError,
    ProviderUnavailableError,
    TokenUsage,
    ToolCall,
    RetryableError,
)


def _make_response(body: dict) -> MagicMock:
    raw = json.dumps(body).encode()
    mock = MagicMock()
    mock.read.return_value = raw
    mock.__enter__ = lambda s: s
    mock.__exit__ = MagicMock(return_value=False)
    return mock


def _make_completion_body(
    text: str = "hello",
    model: str = "test-model",
    tool_calls: list | None = None,
) -> dict:
    message: dict = {"content": text, "role": "assistant"}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return {
        "model": model,
        "choices": [{"message": message, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }


def _make_request(**kwargs) -> CompletionRequest:
    defaults = {
        "messages": [Message(role="user", content="hi")],
        "model": "test-model",
    }
    defaults.update(kwargs)
    return CompletionRequest(**defaults)


class TestComplete:
    def test_success(self):
        provider = OpenAICompatProvider("http://localhost:8080/v1", "test-key")
        body = _make_completion_body(text="hello world")
        mock_resp = _make_response(body)

        with patch("faffmonkey.seams.provider_openai_compat._no_redirect_opener.open", return_value=mock_resp) as mock_open:
            result = provider.complete(_make_request())

        assert result == CompletionResponse(
            text="hello world", model="test-model",
            usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        )

        mock_open.assert_called_once()
        assert mock_open.call_args.kwargs == {"timeout": 120}
        call_args = mock_open.call_args
        req = call_args[0][0]
        assert req.full_url == "http://localhost:8080/v1/chat/completions"
        assert req.get_header("Authorization") == "Bearer test-key"
        assert req.get_header("Content-type") == "application/json"
        assert req.get_method() == "POST"
        assert json.loads(req.data) == {
            "model": "test-model", "messages": [{"role": "user", "content": "hi"}],
        }

    def test_usage_overflow_keeps_answer(self):
        """An overflowing usage counter cannot discard the provider's answer."""
        provider = OpenAICompatProvider("http://localhost:8080/v1")
        response = _make_response(_make_completion_body())
        response.read.return_value = (
            b'{"choices": [{"message": {"content": "hello"}}], '
            b'"usage": {"prompt_tokens": 1e309}}'
        )
        with patch("faffmonkey.seams.provider_openai_compat._no_redirect_opener.open", return_value=response):
            result = provider.complete(_make_request())
        assert result.text == "hello"
        assert result.usage == TokenUsage()

    def test_tool_calls_parsed(self):
        provider = OpenAICompatProvider("http://localhost:8080/v1")
        tool_calls = [
            {
                "id": "call_123",
                "type": "function",
                "function": {
                    "name": "file_read",
                    "arguments": '{"path": "workspace/test.md"}',
                },
            }
        ]
        body = _make_completion_body(text="", tool_calls=tool_calls)
        mock_resp = _make_response(body)

        with patch("faffmonkey.seams.provider_openai_compat._no_redirect_opener.open", return_value=mock_resp):
            result = provider.complete(_make_request())

        assert result.tool_calls == [ToolCall(
            id="call_123", name="file_read", arguments={"path": "workspace/test.md"},
        )]

    def test_sends_optional_fields(self):
        provider = OpenAICompatProvider("http://localhost:8080/v1")
        tools = [{"type": "function", "function": {"name": "test"}}]
        req = _make_request(tools=tools, tool_choice="auto", temperature=0.0, max_tokens=100)
        with patch("faffmonkey.seams.provider_openai_compat._no_redirect_opener.open", return_value=_make_response(_make_completion_body())) as send:
            provider.complete(req)
        assert json.loads(send.call_args.args[0].data) == {
            "model": "test-model", "messages": [{"role": "user", "content": "hi"}],
            "tools": tools, "tool_choice": "auto", "temperature": 0.0, "max_tokens": 100,
        }

    def test_omits_none_optional_fields_and_empty_auth(self):
        provider = OpenAICompatProvider("http://localhost:8080/v1")
        with patch("faffmonkey.seams.provider_openai_compat._no_redirect_opener.open", return_value=_make_response(_make_completion_body())) as send:
            provider.complete(_make_request())
        req = send.call_args.args[0]
        assert json.loads(req.data) == {
            "model": "test-model", "messages": [{"role": "user", "content": "hi"}],
        }
        assert req.get_header("Authorization") is None

    def test_empty_choices(self):
        provider = OpenAICompatProvider("http://localhost:8080/v1")
        body = {"model": "test", "choices": []}
        mock_resp = _make_response(body)

        with patch("faffmonkey.seams.provider_openai_compat._no_redirect_opener.open", return_value=mock_resp):
            result = provider.complete(_make_request())

        assert result.text == ""


class TestErrorHandling:
    def _make_http_error(self, code: int, headers: dict | None = None) -> urllib.error.HTTPError:
        err = urllib.error.HTTPError(
            url="http://test/v1/chat/completions",
            code=code,
            msg=f"HTTP {code}",
            hdrs=headers or {},
            fp=BytesIO(b"error"),
        )
        return err

    @pytest.mark.parametrize("status", [401, 403])
    def test_auth_status_raises_auth_error(self, status):
        provider = OpenAICompatProvider("http://localhost:8080/v1", "bad-key")
        with patch("faffmonkey.seams.provider_openai_compat._no_redirect_opener.open", side_effect=self._make_http_error(status)):
            with pytest.raises(AuthError, match=str(status)):
                provider.complete(_make_request())

    @pytest.mark.parametrize("body,cause", [
        pytest.param(b"not json", "not valid JSON", id="not-json"),
        pytest.param(b"[1, 2]", "expected a JSON object", id="non-object"),
        pytest.param(b'{"model": "m"}', "expected a choices list", id="missing-choices"),
    ])
    def test_malformed_success_body_raises_provider_error(self, body, cause):
        """Malformed successful responses fail with a provider-specific cause."""
        provider = OpenAICompatProvider("http://localhost:8080/v1")
        response = _make_response({})
        response.read.return_value = body
        with patch("faffmonkey.seams.provider_openai_compat._no_redirect_opener.open", return_value=response):
            with pytest.raises(ProviderError, match=cause):
                provider.complete(_make_request())

    @pytest.mark.parametrize("headers,expected", [
        pytest.param({}, None, id="absent"),
        pytest.param({"retry-after": "5"}, 5.0, id="seconds"),
        pytest.param({"retry-after": "-10"}, 0.0, id="negative"),
        pytest.param({"retry-after": "9999"}, 9999.0, id="large"),
        pytest.param({"retry-after": "nan"}, 0.0, id="nan"),
        pytest.param({"retry-after": "inf"}, 0.0, id="infinite"),
        pytest.param({"retry-after": "not-a-number"}, None, id="invalid-number"),
        pytest.param({"retry-after": "Thu, 99 Nov 2026 12:10:00 GMT"}, None, id="invalid-date"),
    ])
    def test_429_retry_after(self, headers, expected):
        provider = OpenAICompatProvider("http://localhost:8080/v1")
        err = self._make_http_error(429, headers=headers)
        with patch("faffmonkey.seams.provider_openai_compat._no_redirect_opener.open", side_effect=err):
            with pytest.raises(RetryableError) as exc_info:
                provider.complete(_make_request())
        assert exc_info.value.retry_after == expected

    @pytest.mark.parametrize("header,expected", [
        ("Thu, 12 Nov 2026 12:10:00 GMT", 600.0),
        ("Thu, 12 Nov 2026 12:00:00 GMT", 0.0),
        ("Thu, 12 Nov 2026 11:59:00 GMT", 0.0),
        ("Thu, 12 Nov 2026 14:01:00 +0200", 60.0),
        ("Thu, 12 Nov 2026 12:01:00 -0000", 60.0),
    ])
    def test_429_http_date_retry_after(self, header: str, expected: float) -> None:
        """HTTP dates give the remaining wait in seconds, with past dates yielding zero."""
        provider = OpenAICompatProvider("http://localhost:8080/v1")
        err = self._make_http_error(429, headers={"retry-after": header})
        with (
            patch("faffmonkey.seams.provider_openai_compat._no_redirect_opener.open", side_effect=err),
            patch("faffmonkey.seams.provider_openai_compat.datetime") as clock,
        ):
            clock.now.return_value = datetime(2026, 11, 12, 12, tzinfo=timezone.utc)
            with pytest.raises(RetryableError) as exc_info:
                provider.complete(_make_request())
        assert exc_info.value.retry_after == expected

    @pytest.mark.parametrize("status", [500, 502, 503])
    def test_server_status_raises_retryable(self, status):
        provider = OpenAICompatProvider("http://localhost:8080/v1")
        with patch("faffmonkey.seams.provider_openai_compat._no_redirect_opener.open", side_effect=self._make_http_error(status)):
            with pytest.raises(RetryableError, match=str(status)):
                provider.complete(_make_request())

    def test_timeout_raises_retryable(self):
        provider = OpenAICompatProvider("http://localhost:8080/v1")
        with patch("faffmonkey.seams.provider_openai_compat._no_redirect_opener.open", side_effect=TimeoutError("timed out")):
            with pytest.raises(RetryableError, match="timed out"):
                provider.complete(_make_request())

    def test_socket_timeout_raises_retryable(self):
        provider = OpenAICompatProvider("http://localhost:8080/v1")
        with patch("faffmonkey.seams.provider_openai_compat._no_redirect_opener.open", side_effect=OSError("timed out")):
            with pytest.raises(RetryableError, match="timed out"):
                provider.complete(_make_request())

    def test_connection_refused_raises_unavailable(self):
        provider = OpenAICompatProvider("http://localhost:8080/v1")
        err = urllib.error.URLError("Connection refused")
        with patch("faffmonkey.seams.provider_openai_compat._no_redirect_opener.open", side_effect=err):
            with pytest.raises(ProviderUnavailableError, match="connection refused"):
                provider.complete(_make_request())

    def test_other_url_error_raises_retryable(self):
        provider = OpenAICompatProvider("http://localhost:8080/v1")
        err = urllib.error.URLError("Name resolution failed")
        with patch("faffmonkey.seams.provider_openai_compat._no_redirect_opener.open", side_effect=err):
            with pytest.raises(RetryableError, match="Name resolution"):
                provider.complete(_make_request())


class TestCleartextBearerRejection:
    def test_http_remote_with_bearer_raises(self):
        with pytest.raises(ConfigError, match="refusing to send Bearer token over http://"):
            OpenAICompatProvider("http://example.com/v1", api_key="sk-test")

    @pytest.mark.parametrize("base_url", [
        "http://localhost:11434/v1", "http://127.0.0.1:11434/v1",
        "http://[::1]:11434/v1", "http://host.docker.internal:11434/v1",
        "https://api.example.com/v1",
    ])
    def test_allowed_bearer_endpoints(self, base_url):
        provider = OpenAICompatProvider(base_url, api_key="sk-test")
        with patch("faffmonkey.seams.provider_openai_compat._no_redirect_opener.open", return_value=_make_response(_make_completion_body())) as send:
            provider.complete(_make_request())
        req = send.call_args.args[0]
        assert req.full_url == f"{base_url}/chat/completions"
        assert req.get_header("Authorization") == "Bearer sk-test"

    def test_http_remote_without_bearer_allowed(self):
        p = OpenAICompatProvider("http://example.com/v1")
        assert p.api_key == ""


class TestResponseSizeLimit:
    def test_exact_limit_response_is_accepted(self):
        """A response at the cap is accepted, and reading is bounded to one extra byte."""
        provider = OpenAICompatProvider("http://localhost:8080/v1")
        raw = json.dumps(_make_completion_body()).encode().ljust(_MAX_RESPONSE_BYTES, b" ")
        response = MagicMock()
        response.__enter__.return_value.read.return_value = raw
        with patch("faffmonkey.seams.provider_openai_compat._no_redirect_opener.open", return_value=response):
            result = provider.complete(_make_request())
        assert result.text == "hello"
        response.__enter__.return_value.read.assert_called_once_with(_MAX_RESPONSE_BYTES + 1)

    def test_success_path_oversized_raises_provider_error(self):
        provider = OpenAICompatProvider("http://localhost:8080/v1")
        mock = MagicMock()
        mock.read.return_value = b"x" * (_MAX_RESPONSE_BYTES + 1)
        mock.__enter__ = lambda s: s
        mock.__exit__ = MagicMock(return_value=False)

        with patch("faffmonkey.seams.provider_openai_compat._no_redirect_opener.open", return_value=mock):
            with pytest.raises(ProviderError, match="byte limit"):
                provider.complete(_make_request())

    def test_error_path_oversized_raises_provider_error(self):
        provider = OpenAICompatProvider("http://localhost:8080/v1")
        err = urllib.error.HTTPError(
            url="http://test/v1/chat/completions",
            code=400,
            msg="HTTP 400",
            hdrs={},
            fp=BytesIO(b"x" * (_MAX_RESPONSE_BYTES + 1)),
        )

        with patch("faffmonkey.seams.provider_openai_compat._no_redirect_opener.open", side_effect=err):
            with pytest.raises(ProviderError, match="byte limit"):
                provider.complete(_make_request())


class TestContentPartsArray:
    def test_content_parts_array_joined(self):
        provider = OpenAICompatProvider("http://localhost:8080/v1")
        body = {
            "model": "test-model",
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "text", "text": "Hello "},
                        {"type": "text", "text": "world"},
                    ],
                },
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        }
        mock_resp = _make_response(body)
        with patch("faffmonkey.seams.provider_openai_compat._no_redirect_opener.open", return_value=mock_resp):
            result = provider.complete(_make_request())
        assert result.text == "Hello world"

    def test_non_dict_choice_returns_empty(self):
        provider = OpenAICompatProvider("http://localhost:8080/v1")
        body = {
            "model": "test-model",
            "choices": ["not a dict"],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        }
        mock_resp = _make_response(body)
        with patch("faffmonkey.seams.provider_openai_compat._no_redirect_opener.open", return_value=mock_resp):
            result = provider.complete(_make_request())
        assert result.text == ""
        assert result.model == "test-model"

    def test_non_dict_message_returns_empty(self):
        provider = OpenAICompatProvider("http://localhost:8080/v1")
        body = {
            "model": "test-model",
            "choices": [{"message": "not a dict", "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        }
        mock_resp = _make_response(body)
        with patch("faffmonkey.seams.provider_openai_compat._no_redirect_opener.open", return_value=mock_resp):
            result = provider.complete(_make_request())
        assert result.text == ""

    def test_content_none_returns_empty(self):
        provider = OpenAICompatProvider("http://localhost:8080/v1")
        body = {
            "model": "test-model",
            "choices": [{"message": {"role": "assistant", "content": None}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        }
        mock_resp = _make_response(body)
        with patch("faffmonkey.seams.provider_openai_compat._no_redirect_opener.open", return_value=mock_resp):
            result = provider.complete(_make_request())
        assert result.text == ""


class TestSchemeAllowlist:
    def test_file_scheme_rejected(self):
        with pytest.raises(ConfigError, match="unsupported URL scheme"):
            OpenAICompatProvider("file:///etc/passwd")

    def test_ftp_scheme_rejected(self):
        with pytest.raises(ConfigError, match="unsupported URL scheme"):
            OpenAICompatProvider("ftp://evil.example.com/v1")


class TestMalformedToolCalls:
    """Tool-call arguments that are not a dict become {} and the call is
    kept; a call that is not an object or has no function object is
    dropped."""

    def _parse(self, tool_calls):
        provider = OpenAICompatProvider("http://localhost:11434/v1")
        return provider._parse_response({
            "model": "test",
            "choices": [{"message": {"content": "", "tool_calls": tool_calls}}],
        })

    @pytest.mark.parametrize("arguments", ["null", "[1, 2]", '"hello"', "{not json"],
                             ids=["null", "array", "string", "malformed-json"])
    def test_non_object_arguments_keep_the_call(self, arguments):
        resp = self._parse([{"id": "a", "function": {"name": "file_read", "arguments": arguments}}])
        assert resp.tool_calls == [ToolCall(id="a", name="file_read", arguments={})]

    @pytest.mark.parametrize("bad_call", [
        pytest.param("nonsense", id="non-object"),
        pytest.param({"id": "missing"}, id="missing-function"),
        pytest.param({"function": "not an object"}, id="non-object-function"),
        pytest.param({"id": "bad", "function": {"name": 123}}, id="non-string-name"),
        pytest.param({"id": 123, "function": {"name": "file_read"}}, id="non-string-id"),
    ])
    def test_malformed_call_keeps_valid_neighbors(self, bad_call):
        """A malformed call cannot discard valid calls before or after it."""
        resp = self._parse([
            {"id": "a", "function": {"name": "first", "arguments": '{"path": "a"}'}},
            bad_call,
            {"id": "b", "function": {"name": "second", "arguments": '{"path": "b"}'}},
        ])
        assert resp.tool_calls == [
            ToolCall(id="a", name="first", arguments={"path": "a"}),
            ToolCall(id="b", name="second", arguments={"path": "b"}),
        ]

    def test_tool_call_without_a_function_object_is_dropped(self):
        assert self._parse([{"id": "a"}]).tool_calls is None


class TestReasoningNeverUsedAsReply:
    """Reasoning never becomes reply text, including when content is empty."""

    def _parse(self, message):
        provider = OpenAICompatProvider("http://localhost:11434/v1")
        choice = {"message": message}
        return provider._parse_response({"model": "test", "choices": [choice]})

    @pytest.mark.parametrize("message", [
        pytest.param({"content": "", "reasoning": "Good morning, AQI is 42."}, id="reasoning"),
        pytest.param({"content": None, "reasoning_content": "the answer"}, id="reasoning_content"),
    ])
    def test_reasoning_is_never_used_as_reply(self, message, caplog):
        resp = self._parse(message)
        assert resp.text == ""
        assert len(caplog.records) == 1
        assert caplog.records[0].levelname == "WARNING"
        assert "chars in the reasoning field" in caplog.records[0].getMessage()

    def test_tool_calls_keep_reasoning_out_of_text(self):
        resp = self._parse({
            "content": "",
            "reasoning": "thinking about which tool to call",
            "tool_calls": [{"id": "a", "function": {"name": "f", "arguments": "{}"}}],
        })
        assert resp.text == ""
        assert resp.tool_calls[0].name == "f"

    def test_normal_content_ignores_reasoning(self):
        resp = self._parse({"content": "hello", "reasoning": "hidden thoughts"})
        assert resp.text == "hello"

    @pytest.mark.parametrize("content,expected", [
        pytest.param("Hello you. </think> Hello you.", "Hello you.", id="reply-follows"),
        pytest.param("one</think>two</think>Hello.", "Hello.", id="last-tag-wins"),
        pytest.param("Only a plan.</think>\n", "", id="nothing-follows"),
        pytest.param("Use <think> and </think> tags.", "Use <think> and </think> tags.", id="both-tags"),
    ])
    def test_text_before_an_unopened_closing_tag_is_dropped(self, content, expected):
        """Thinking leaked into content ends at a closing tag that nothing opened."""
        assert self._parse({"content": content}).text == expected


class TestErrorBodySurfaced:
    """A rejected request must say why: the error body reaches the log,
    not just "HTTP Error 400: Bad Request"."""

    def _http_error(self, code: int, body: bytes) -> urllib.error.HTTPError:
        return urllib.error.HTTPError(
            url="http://test/v1/chat/completions",
            code=code,
            msg="Bad Request",
            hdrs={},
            fp=BytesIO(body),
        )

    def _complete_with(self, err: urllib.error.HTTPError):
        provider = OpenAICompatProvider("http://localhost:8080/v1")
        with patch("faffmonkey.seams.provider_openai_compat._no_redirect_opener.open", side_effect=err):
            provider.complete(_make_request())

    def test_400_openai_error_object_names_field_and_reason(self):
        body = json.dumps({"error": {
            "message": "Invalid content type. image_url is only supported by certain models.",
            "type": "invalid_request_error",
            "param": "messages.[1].content.[1].type",
            "code": None,
        }}).encode()
        with pytest.raises(ProviderError) as exc:
            self._complete_with(self._http_error(400, body))
        assert "HTTP 400" in str(exc.value)
        assert "image_url is only supported" in str(exc.value)
        assert "messages.[1].content.[1].type" in str(exc.value)

    def test_400_plain_text_body_is_kept(self):
        with pytest.raises(ProviderError, match="model 'nope' not found"):
            self._complete_with(self._http_error(400, b"model 'nope' not found"))

    def test_400_context_length_still_maps(self):
        body = json.dumps({"error": {
            "message": "This model's maximum context length is 8192 tokens.",
            "code": "context_length_exceeded",
        }}).encode()
        with pytest.raises(ContextLengthError, match="8192"):
            self._complete_with(self._http_error(400, body))

    def test_unmapped_status_is_a_provider_error_not_a_bare_httperror(self):
        body = json.dumps({"error": {"message": "The model does not exist"}}).encode()
        with pytest.raises(ProviderError, match="HTTP 404: The model does not exist"):
            self._complete_with(self._http_error(404, body))
