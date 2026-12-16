from __future__ import annotations

import re

from faffmonkey.types import CompletionRequest, CompletionResponse, ToolCall


class FauxProvider:
    def __init__(self, responses: list[CompletionResponse | Exception]) -> None:
        self._responses = list(responses)
        self._index = 0
        self.calls: list[CompletionRequest] = []

    def complete(self, request: CompletionRequest) -> CompletionResponse:
        self.calls.append(request)
        if self._index >= len(self._responses):
            raise StopIteration
        response = self._responses[self._index]
        self._index += 1
        if isinstance(response, Exception):
            raise response
        return response

    @property
    def remaining(self) -> int:
        return len(self._responses) - self._index

    def assert_exhausted(self) -> None:
        """Fail when the code under test made fewer provider calls than scripted.

        A test that queues three responses and consumes one is not testing
        what its name says: the control flow it assumes did not happen. A
        fake that stays silent about it lets an integration test pass with
        the feature under test removed.
        """
        if self.remaining:
            raise AssertionError(
                f"{self.remaining} of {len(self._responses)} scripted responses "
                f"were never consumed (only {self._index} provider calls made)"
            )


class TemplateProvider(FauxProvider):
    """Answer a word probe with the trailing system slot kept or discarded.

    The instruction names its word in quotes or as its final word. Real
    requests consume the script; probes never consume conversation replies.
    """

    def __init__(
        self, responses: list[CompletionResponse | Exception], *, keep: bool,
        probe_errors: list[Exception] | None = None,
    ) -> None:
        super().__init__(responses)
        self.keep = keep
        self._probe_errors = list(probe_errors or [])

    def complete(self, request: CompletionRequest) -> CompletionResponse:
        tail = request.messages[-1]
        if len(request.messages) > 1 and tail.role == "system" and not (tail.content or "").startswith("Style reminder:"):
            self.calls.append(request)
            if self._probe_errors:
                raise self._probe_errors.pop(0)
            instruction = tail.content or ""
            quoted = re.findall(r"[\"'`]([\w-]+)[\"'`]", instruction)
            word = quoted[-1] if quoted else instruction.split()[-1].strip(".:!\"'`")
            return faux_response(f"Ready. {word}" if self.keep else "Ready.")
        return super().complete(request)


def faux_response(
    text: str = "",
    tool_calls: list[dict] | None = None,
) -> CompletionResponse:
    formatted: list[ToolCall] | None = None
    if tool_calls is not None:
        formatted = [
            ToolCall(
                id=tc.get("id", f"call_{i}"),
                name=tc["name"],
                arguments=tc.get("arguments", {}),
            )
            for i, tc in enumerate(tool_calls)
        ]
    return CompletionResponse(
        text=text,
        model="faux",
        tool_calls=formatted,
    )
