import json
import logging
import math
import urllib.error
import urllib.request
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

from faffmonkey.config import ConfigError
from faffmonkey.types import (
    DEFAULT_MAX_IMAGE_MIB,
    AuthError,
    CompletionRequest,
    CompletionResponse,
    ContextLengthError,
    ProviderError,
    ProviderUnavailableError,
    RetryableError,
    ToolCall,
    message_to_dict,
    usage_from_dict,
)

logger = logging.getLogger(__name__)

_MAX_RESPONSE_BYTES = 10 * 1024 * 1024

from faffmonkey.config import LOCAL_HOSTS as _CLEARTEXT_SAFE_HOSTS


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            req.full_url, code,
            f"redirect to {newurl!r} blocked: Bearer token must not follow redirects",
            headers, fp,
        )


_no_redirect_opener = urllib.request.build_opener(_NoRedirectHandler)

_MAX_ERROR_DETAIL = 500


def _error_detail(e: urllib.error.HTTPError) -> str:
    """The provider's own reason for rejecting the request: the 400 body
    names the offending field, and the status line alone cannot be
    diagnosed from the log.
    """
    try:
        raw = e.read(_MAX_RESPONSE_BYTES + 1)
    except (OSError, AttributeError, ValueError):
        return str(e.reason)
    if len(raw) > _MAX_RESPONSE_BYTES:
        raise ProviderError(f"response exceeded {_MAX_RESPONSE_BYTES} byte limit")
    text = raw.decode("utf-8", "replace").strip()
    try:
        body = json.loads(text)
    except ValueError:
        return text[:_MAX_ERROR_DETAIL] or str(e.reason)
    err = body.get("error", body) if isinstance(body, dict) else None
    if isinstance(err, str) and err:
        return err[:_MAX_ERROR_DETAIL]
    if isinstance(err, dict):
        parts = [str(err[k]) for k in ("code", "param", "message") if err.get(k)]
        if parts:
            return ": ".join(parts)[:_MAX_ERROR_DETAIL]
    return text[:_MAX_ERROR_DETAIL] or str(e.reason)


class OpenAICompatProvider:
    def __init__(
        self, base_url: str, api_key: str = "", timeout: int = 120,
        allow_insecure: bool = False,
        max_image_mib: int = DEFAULT_MAX_IMAGE_MIB,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self.max_image_mib = max_image_mib
        # Must honour allow_insecure the same way validate_base_url does,
        # or a config that loads cleanly fails on every turn.
        self.allow_insecure = allow_insecure
        self._reject_unsafe_scheme()
        self._reject_cleartext_bearer()

    def _reject_unsafe_scheme(self) -> None:
        parsed = urlsplit(self.base_url)
        if parsed.scheme not in ("http", "https"):
            raise ConfigError(
                f"unsupported URL scheme {parsed.scheme!r}; "
                f"only http:// and https:// are allowed"
            )

    def _reject_cleartext_bearer(self) -> None:
        if not self.api_key or self.allow_insecure:
            return
        parsed = urlsplit(self.base_url)
        if parsed.scheme != "http":
            return
        host = parsed.hostname or ""
        if host not in _CLEARTEXT_SAFE_HOSTS:
            raise ConfigError(
                f"refusing to send Bearer token over http:// to {host}; "
                f"use https:// or a localhost address"
            )

    def _build_headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def complete(self, request: CompletionRequest) -> CompletionResponse:
        url = f"{self.base_url}/chat/completions"
        body: dict = {
            "model": request.model,
            "messages": [message_to_dict(m, self.max_image_mib) for m in request.messages],
        }
        if request.tools is not None:
            body["tools"] = request.tools
        if request.tool_choice is not None:
            body["tool_choice"] = request.tool_choice
        if request.max_tokens is not None:
            body["max_tokens"] = request.max_tokens
        if request.temperature is not None:
            body["temperature"] = request.temperature

        data = json.dumps(body).encode()
        req = urllib.request.Request(
            url, data=data, headers=self._build_headers(), method="POST"
        )

        try:
            with _no_redirect_opener.open(req, timeout=self.timeout) as resp:
                raw_bytes = resp.read(_MAX_RESPONSE_BYTES + 1)
                if len(raw_bytes) > _MAX_RESPONSE_BYTES:
                    raise ProviderError(f"response exceeded {_MAX_RESPONSE_BYTES} byte limit")
                try:
                    raw = json.loads(raw_bytes)
                except ValueError as e:
                    raise ProviderError("invalid provider response: body is not valid JSON") from e
        except urllib.error.HTTPError as e:
            status = e.code
            if status in (401, 403):
                raise AuthError(f"HTTP {status}: authentication failed") from e
            if status == 429:
                retry_after = e.headers.get("retry-after") if e.headers else None
                delay = None
                if retry_after is not None:
                    try:
                        parsed = float(retry_after)
                        if not math.isfinite(parsed):
                            parsed = 0.0
                        delay = max(0.0, parsed)
                    except (ValueError, OverflowError):
                        try:
                            deadline = parsedate_to_datetime(retry_after)
                            if deadline.tzinfo is None:
                                deadline = deadline.replace(tzinfo=timezone.utc)
                            delay = max(0.0, (deadline - datetime.now(timezone.utc)).total_seconds())
                        except (ValueError, TypeError, OverflowError):
                            pass
                raise RetryableError(
                    "HTTP 429: rate limited", retry_after=delay
                ) from e
            if status in (500, 502, 503):
                raise RetryableError(f"HTTP {status}: server error") from e
            detail = _error_detail(e)
            lowered = detail.lower()
            if status == 400 and ("context_length" in lowered or "context length" in lowered):
                raise ContextLengthError(detail) from e
            raise ProviderError(f"HTTP {status}: {detail}") from e
        except urllib.error.URLError as e:
            if "Connection refused" in str(e.reason):
                raise ProviderUnavailableError(
                    f"connection refused: {self.base_url}"
                ) from e
            raise RetryableError(f"connection error: {e.reason}") from e
        except TimeoutError as e:
            raise RetryableError(f"request timed out ({self.timeout}s)") from e
        except OSError as e:
            if "timed out" in str(e):
                raise RetryableError(f"request timed out ({self.timeout}s)") from e
            raise RetryableError(f"connection error: {e}") from e

        return self._parse_response(raw)

    @staticmethod
    def _coerce_content(content: object) -> str:
        if content is None:
            return ""
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts = []
            for part in content:
                if isinstance(part, dict):
                    text = part.get("text")
                    if isinstance(text, str):
                        parts.append(text)
                elif isinstance(part, str):
                    parts.append(part)
            return "".join(parts)
        return str(content)

    def _parse_response(self, raw: object) -> CompletionResponse:
        if not isinstance(raw, dict):
            raise ProviderError("invalid provider response: expected a JSON object")
        choices = raw.get("choices")
        if not isinstance(choices, list):
            raise ProviderError("invalid provider response: expected a choices list")
        usage = usage_from_dict(raw.get("usage") or {})
        if not choices:
            return CompletionResponse(text="", model=raw.get("model", ""), usage=usage)

        choice = choices[0]
        if not isinstance(choice, dict):
            return CompletionResponse(text="", model=raw.get("model", ""), usage=usage)
        message = choice.get("message")
        if not isinstance(message, dict):
            return CompletionResponse(text="", model=raw.get("model", ""), usage=usage)
        text = self._coerce_content(message.get("content"))
        # Thinking can leak into content with only its closing tag. With an
        # opening tag present, the reply may be writing about the tags.
        before, closing_tag, after = text.rpartition("</think>")
        if closing_tag and "<think>" not in before:
            text = after.lstrip()

        raw_tool_calls = message.get("tool_calls", [])
        if raw_tool_calls is not None and not isinstance(raw_tool_calls, list):
            logger.warning("ignoring non-list tool_calls: %r", raw_tool_calls)
            raw_tool_calls = []

        # Reasoning is private and must never become reply text. Leave empty
        # replies for the runtime's existing retry handling.
        if not text.strip() and not raw_tool_calls:
            reasoning = message.get("reasoning_content") or message.get("reasoning")
            finish_reason = choice.get("finish_reason")
            if isinstance(reasoning, str) and reasoning.strip():
                logger.warning(
                    "empty content with %d chars in the reasoning field "
                    "(finish_reason=%r)",
                    len(reasoning), finish_reason,
                )
            else:
                logger.warning(
                    "empty completion: finish_reason=%r, message keys=%s",
                    finish_reason, sorted(message.keys()),
                )

        tool_calls = None
        if raw_tool_calls:
            tool_calls = []
            for tc in raw_tool_calls:
                # Nothing here may raise. A call that is not an object or has
                # no function object is dropped, and non-object arguments
                # become {}, each with a warning, so the rest of the response
                # is kept.
                if not isinstance(tc, dict):
                    logger.warning("dropping non-object tool call: %r", tc)
                    continue
                func = tc.get("function")
                if not isinstance(func, dict):
                    logger.warning("dropping tool call with no function object: %r", tc)
                    continue
                call_id = tc.get("id", "")
                name = func.get("name", "")
                if not isinstance(call_id, str) or not isinstance(name, str):
                    logger.warning("dropping tool call with non-string id or name: %r", tc)
                    continue
                args_str = func.get("arguments", "{}")
                try:
                    arguments = json.loads(args_str) if isinstance(args_str, str) else args_str
                except ValueError:
                    arguments = None
                if not isinstance(arguments, dict):
                    logger.warning(
                        "tool call %r had non-object arguments %r, coercing to {}",
                        func.get("name", ""), args_str,
                    )
                    arguments = {}
                tool_calls.append(ToolCall(
                    id=call_id,
                    name=name,
                    arguments=arguments,
                ))

        return CompletionResponse(
            text=text,
            model=raw.get("model", ""),
            tool_calls=tool_calls if tool_calls else None,
            usage=usage,
        )
