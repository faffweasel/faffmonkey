"""Seam implementations and test fakes must match Protocol method signatures.

Runtime Protocol checks inspect member presence rather than signatures,
so a send() method with no arguments can still pass a Channel check.
This module compares method parameters for built-in, noop and contrib
implementations and the test fakes.
"""

from __future__ import annotations

import inspect
import sys
from unittest.mock import MagicMock

import pytest

for _mod in ("telegram", "telegram.ext", "discord"):
    if _mod not in sys.modules:
        sys.modules[_mod] = MagicMock()

from faffmonkey.seams.channel import Channel
from faffmonkey.seams.channel_cli import CLIChannel
from faffmonkey.seams.channel_noop import NoopChannel
from faffmonkey.seams.provider import Provider
from faffmonkey.seams.provider_openai_compat import OpenAICompatProvider
from faffmonkey.seams.search_provider import NoopSearchProvider, SearchProvider
from faffmonkey.seams.synthesiser import NoopSynthesiser, Synthesiser
from faffmonkey.seams.transcriber import NoopTranscriber, Transcriber
from faffmonkey.types import InboundMessage
from faffmonkey.wiring import _import_class, _validate_protocol

from tests.fakes import (
    FakeChannel,
    FakeSearchProvider,
    FakeSynthesiser,
    FakeTranscriber,
)
from tests.faux_provider import FauxProvider


def protocol_methods(protocol: type) -> list[str]:
    return sorted(
        name for name in dir(protocol)
        if not name.startswith("_")
        and callable(getattr(protocol, name, None))
    )


def _params(func: object) -> list[inspect.Parameter]:
    params = list(inspect.signature(func).parameters.values())
    if params and params[0].name in ("self", "cls"):
        params = params[1:]
    return params


def signature_problems(protocol: type, impl: type) -> list[str]:
    """Check positional and keyword calls, including omitted Protocol defaults."""
    problems: list[str] = []

    for name in protocol_methods(protocol):
        impl_attr = getattr(impl, name, None)
        if impl_attr is None or not callable(impl_attr):
            problems.append(f"{name}: missing")
            continue

        want = _params(getattr(protocol, name))
        got = inspect.Signature(_params(impl_attr))
        for omit_defaults in (False, True):
            params = [p for p in want if not omit_defaults or p.default is inspect.Parameter.empty]
            for keywords in (False, True):
                args = [None for p in params if p.kind is inspect.Parameter.POSITIONAL_ONLY
                        or (p.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD and not keywords)]
                kwargs = {p.name: None for p in params if p.kind is inspect.Parameter.KEYWORD_ONLY
                          or (p.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD and keywords)}
                try:
                    got.bind(*args, **kwargs)
                except TypeError as error:
                    problems.append(f"{name}: {error}")

    return problems


# (protocol, implementation, label)
CASES: list[tuple[type, type, str]] = [
    (Channel, CLIChannel, "CLIChannel"),
    (Channel, NoopChannel, "NoopChannel"),
    (Channel, FakeChannel, "FakeChannel (test fake)"),
    (Provider, OpenAICompatProvider, "OpenAICompatProvider"),
    (Provider, FauxProvider, "FauxProvider (test fake)"),
    (Transcriber, NoopTranscriber, "NoopTranscriber"),
    (Transcriber, FakeTranscriber, "FakeTranscriber (test fake)"),
    (Synthesiser, NoopSynthesiser, "NoopSynthesiser"),
    (Synthesiser, FakeSynthesiser, "FakeSynthesiser (test fake)"),
    (SearchProvider, NoopSearchProvider, "NoopSearchProvider"),
    (SearchProvider, FakeSearchProvider, "FakeSearchProvider (test fake)"),
]

CONTRIB_CASES: list[tuple[type, str, str]] = [
    (Channel, "contrib.channel_telegram.TelegramChannel", "TelegramChannel"),
    (Channel, "contrib.channel_discord.DiscordChannel", "DiscordChannel"),
    (Transcriber, "contrib.transcriber_openai.OpenAITranscriber", "OpenAITranscriber"),
    (Synthesiser, "contrib.synthesiser_openai.OpenAISynthesiser", "OpenAISynthesiser"),
    (SearchProvider, "contrib.search_provider_brave.BraveSearchProvider", "BraveSearchProvider"),
]


@pytest.mark.parametrize(
    "protocol,impl,label", CASES, ids=[c[2] for c in CASES],
)
def test_implementation_matches_its_protocol(protocol, impl, label):
    problems = signature_problems(protocol, impl)
    assert not problems, f"{label} does not satisfy {protocol.__name__}: {problems}"


@pytest.mark.parametrize(
    "protocol,path,label", CONTRIB_CASES, ids=[c[2] for c in CONTRIB_CASES],
)
def test_contrib_implementation_matches_its_protocol(protocol, path, label):
    """contrib/ is the source an extension install copies into extensions/."""
    impl = _import_class(path)
    problems = signature_problems(protocol, impl)
    assert not problems, f"{label} does not satisfy {protocol.__name__}: {problems}"


class TestChannelCompatibility:
    def test_channel_without_poll_is_accepted(self) -> None:
        """A channel needs only the current Protocol methods."""
        channel = FakeChannel()
        assert not hasattr(channel, "poll")
        _validate_protocol(channel, Channel, "channel(custom)")

    def test_channel_with_legacy_poll_is_accepted(self) -> None:
        """An extension may keep methods outside the current Protocol."""
        class LegacyChannel(FakeChannel):
            def poll(self) -> InboundMessage | None: ...

        _validate_protocol(LegacyChannel(), Channel, "channel(legacy)")
        assert not signature_problems(Channel, LegacyChannel)


class TestTheCheckActuallyCatchesThings:
    """Guards the guard. Each of these must be caught by signature_problems."""

    def test_missing_method_is_caught(self):
        class NoReceive(FakeChannel):
            receive = None

        assert any("receive" in p for p in signature_problems(Channel, NoReceive))

    def test_wrong_arity_is_caught(self):
        class SendTakesNothing(FakeChannel):
            def send(self) -> None: ...
        assert any("send" in p for p in signature_problems(Channel, SendTakesNothing))

    @pytest.mark.parametrize("method", [
        pytest.param(lambda self, query, max_results: [], id="dropped-default"),
        pytest.param(lambda self, query, **kwargs: [], id="kwargs-without-second-positional"),
        pytest.param(lambda self, *args: [], id="args-without-keywords"),
        pytest.param(lambda self, query, *, max_results=5: [], id="keyword-only"),
        pytest.param(lambda self, query, max_results=5, /: [], id="positional-only"),
        pytest.param(lambda self, query, max_results=5, *, extra: [], id="extra-required"),
    ])
    def test_incompatible_calls_are_caught(self, method):
        """An extension must accept every argument form its Protocol permits."""
        class Search:
            search = method

        assert any("search:" in p for p in signature_problems(SearchProvider, Search))

    @pytest.mark.parametrize("method", [
        pytest.param(lambda self, *args, **kwargs: [], id="variadic"),
        pytest.param(lambda self, query, max_results=5, extra=None: [], id="optional-extra"),
    ])
    def test_compatible_extra_arguments_are_accepted(self, method):
        """Additional optional arguments do not make an extension incompatible."""
        class Search:
            search = method

        assert signature_problems(SearchProvider, Search) == []
