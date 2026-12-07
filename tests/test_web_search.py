import re
from pathlib import Path

import pytest

from faffmonkey.runtime.tools import ToolRegistry
from faffmonkey.seams.search_provider import NoopSearchProvider, SearchProvider
from faffmonkey.types import SearchResult, ToolCall
from tests.fakes import FakeSearchProvider


def _make_registry(ws: Path, search_provider: SearchProvider | None = None) -> ToolRegistry:
    return ToolRegistry(
        workspace=ws,
        permissions={"web_search": "always"},
        shell_preapproved=[],
        search_provider=search_provider,
    )


class TestWebSearchWithProvider:
    @pytest.mark.parametrize("key", ["fake-api-key-value", "sk-" + "a1B2" * 6])
    def test_secret_query_refused(self, ws, monkeypatch, key):
        """A secret in a model-written query never reaches the search provider."""
        monkeypatch.setenv("FAKE_API_KEY", "fake-api-key-value")
        provider = FakeSearchProvider(results=[])
        registry = _make_registry(ws, search_provider=provider)
        result = registry.dispatch(ToolCall(
            id="tc1", name="web_search", arguments={"query": f"look up {key} documentation"},
        ))
        assert provider.queries == []
        assert result.is_error
        assert result.content == (
            "web_search refused: the query contains a secret (a key, token or password). Leave it out."
        )

    def test_no_provider_returns_error(self, ws):
        registry = _make_registry(ws, search_provider=None)
        result = registry.dispatch(ToolCall(id="tc1", name="web_search", arguments={"query": "test"}))
        assert result.is_error
        assert "No search provider is configured" in result.content
        assert "web_search" not in registry.offered()

    def test_noop_provider_reports_it_is_not_configured(self, ws):
        """An unconfigured provider must not imply a search ran and found nothing."""
        registry = _make_registry(ws, search_provider=NoopSearchProvider())
        result = registry.dispatch(ToolCall(id="tc1", name="web_search", arguments={"query": "test"}))
        assert result.is_error
        assert "not configured" in result.content
        assert "web_search" not in registry.offered()

    def test_provider_returns_formatted_results(self, ws):
        provider = FakeSearchProvider(results=[
            SearchResult(title="Python Docs", url="https://docs.python.org", snippet="Official docs"),
            SearchResult(title="PyPI", url="https://pypi.org", snippet="Package index"),
        ])
        registry = _make_registry(ws, search_provider=provider)
        result = registry.dispatch(ToolCall(id="tc1", name="web_search", arguments={"query": "python"}))
        assert not result.is_error
        blocks = re.findall(r'<untrusted nonce="([^"]+)">\n(.*?)\n</untrusted-\1>', result.content, re.S)
        assert [content for _, content in blocks] == [
            "**Python Docs**\nhttps://docs.python.org\nOfficial docs",
            "**PyPI**\nhttps://pypi.org\nPackage index",
        ]
        assert registry.offered()["web_search"] == "always"

    @pytest.mark.parametrize("arguments,expected_count", [
        ({"query": "faffmonkey agent", "max_results": 3}, 3),
        ({"query": "faffmonkey agent"}, 5),
        ({"query": "faffmonkey agent", "max_results": "not a number"}, 5),
        ({"query": "faffmonkey agent", "max_results": True}, 5),
    ], ids=["explicit", "default", "wrong-type", "boolean"])
    def test_provider_passes_query_and_max_results(self, ws, arguments, expected_count):
        provider = FakeSearchProvider(results=[])
        registry = _make_registry(ws, search_provider=provider)
        result = registry.dispatch(ToolCall(id="tc1", name="web_search", arguments=arguments))
        assert provider.queries == [("faffmonkey agent", expected_count)]
        assert not result.is_error
        assert result.content == "no results found"

    def test_provider_error_returns_error_result(self, ws, monkeypatch):
        provider = FakeSearchProvider(results=[])

        def fail(query: str, max_results: int = 5) -> list[SearchResult]:
            raise RuntimeError("API rate limited")

        monkeypatch.setattr(provider, "search", fail)
        registry = _make_registry(ws, search_provider=provider)
        result = registry.dispatch(ToolCall(id="tc1", name="web_search", arguments={"query": "test"}))
        assert result.is_error
        assert "API rate limited" in result.content

    def test_empty_query_returns_error(self, ws):
        provider = FakeSearchProvider(results=[])
        registry = _make_registry(ws, search_provider=provider)
        result = registry.dispatch(ToolCall(id="tc1", name="web_search", arguments={"query": ""}))
        assert result.is_error
        assert "query" in result.content
        assert provider.queries == []
