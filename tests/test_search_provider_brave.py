import io
import json
import urllib.error
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import pytest

from contrib.search_provider_brave import BraveSearchProvider
from faffmonkey.types import SearchResult


class TestBraveSearchProvider:
    def test_requires_api_key(self, monkeypatch):
        monkeypatch.delenv("BRAVE_API_KEY", raising=False)
        provider = BraveSearchProvider(api_key="")
        with pytest.raises(RuntimeError, match="BRAVE_API_KEY"):
            provider.search("test query")

    @pytest.mark.parametrize("explicit_key,expected_key", [
        ("", "env-key"), ("explicit-key", "explicit-key"),
    ], ids=["environment", "explicit-overrides-environment"])
    def test_search_sends_correct_headers(self, monkeypatch, explicit_key, expected_key):
        """The selected key authenticates the request and the query survives URL encoding."""
        monkeypatch.setenv("BRAVE_API_KEY", "env-key")
        with patch("contrib.search_provider_brave.urllib.request.urlopen", return_value=io.BytesIO(b'{}')) as urlopen:
            BraveSearchProvider(api_key=explicit_key).search("café & python+docs?", max_results=3)
        urlopen.assert_called_once()
        request = urlopen.call_args.args[0]
        url = urlsplit(request.full_url)
        assert (url.scheme, url.netloc, url.path) == ("https", "api.search.brave.com", "/res/v1/web/search")
        assert parse_qs(url.query) == {"q": ["café & python+docs?"], "count": ["3"]}
        assert request.get_header("X-subscription-token") == expected_key
        assert request.get_header("Accept") == "application/json"
        assert request.get_header("Accept-encoding") == "identity"
        assert urlopen.call_args.kwargs["timeout"] == 15

    @patch("contrib.search_provider_brave.urllib.request.urlopen")
    def test_search_returns_results(self, urlopen):
        urlopen.return_value = io.BytesIO(json.dumps({"web": {"results": [
            {"title": "Result 1", "url": "https://example.com/1", "description": "First result"},
            {"title": "Result 2", "url": "http://example.com/2", "description": "Second result"},
        ]}}).encode())
        assert BraveSearchProvider(api_key="test-key").search("test query") == [
            SearchResult("Result 1", "https://example.com/1", "First result"),
            SearchResult("Result 2", "http://example.com/2", "Second result"),
        ]

    @pytest.mark.parametrize("requested,count", [(3, 3), (50, 10), (0, 1), (-5, 1)])
    @patch("contrib.search_provider_brave.urllib.request.urlopen")
    def test_search_respects_max_results(self, urlopen, requested, count):
        urlopen.return_value = io.BytesIO(json.dumps({"web": {"results": [
            {"title": f"R{i}", "url": f"https://example.com/{i}", "description": f"Desc {i}"}
            for i in range(12)
        ]}}).encode())
        results = BraveSearchProvider(api_key="test-key").search("test", max_results=requested)
        assert results == [SearchResult(f"R{i}", f"https://example.com/{i}", f"Desc {i}") for i in range(count)]
        assert parse_qs(urlsplit(urlopen.call_args.args[0].full_url).query)["count"] == [str(count)]

    @pytest.mark.parametrize("data", [
        {"web": {"results": []}}, {"query": {"original": "test"}},
        {"web": ["not", "a", "dict"]}, {"web": {"results": "not-a-list"}},
        [{"url": "https://example.com"}], "just a string",
    ], ids=["empty-results", "missing-web", "wrong-web-type", "wrong-results-type", "array", "scalar"])
    @patch("contrib.search_provider_brave.urllib.request.urlopen")
    def test_empty_or_malformed_response_returns_empty(self, urlopen, data):
        urlopen.return_value = io.BytesIO(json.dumps(data).encode())
        assert BraveSearchProvider(api_key="test-key").search("test") == []

    @patch("contrib.search_provider_brave.urllib.request.urlopen")
    def test_search_handles_missing_fields(self, urlopen):
        urlopen.return_value = io.BytesIO(b'{"web":{"results":[{"url":"https://example.com/1"}]}}')
        assert BraveSearchProvider(api_key="test-key").search("test") == [
            SearchResult("", "https://example.com/1", ""),
        ]

    @patch("contrib.search_provider_brave.urllib.request.urlopen")
    def test_non_string_title_coerced(self, urlopen):
        urlopen.return_value = io.BytesIO(json.dumps({"web": {"results": [
            {"title": ["nested", "list"], "url": "https://example.com/1", "description": {"key": "val"}},
        ]}}).encode())
        result, = BraveSearchProvider(api_key="test-key").search("test")
        assert isinstance(result.title, str)
        assert isinstance(result.snippet, str)

    @patch("contrib.search_provider_brave.urllib.request.urlopen")
    def test_invalid_results_skipped(self, urlopen):
        """Invalid entries do not consume the limit or hide later HTTP and HTTPS results."""
        urlopen.return_value = io.BytesIO(json.dumps({"web": {"results": [
            "not an object", {"title": "Missing URL"}, {"url": None}, {"url": 123},
            {"url": "javascript:alert(1)"}, {"url": "data:text/html,<h1>hi</h1>"},
            {"url": "ftp://files.example.com/doc.pdf"}, {"url": "http://[invalid"},
            {"title": "One", "url": "https://example.com/1", "description": "First"},
            {"title": "Two", "url": "http://example.com/2", "description": "Second"},
        ]}}).encode())
        assert BraveSearchProvider(api_key="test-key").search("test", max_results=2) == [
            SearchResult("One", "https://example.com/1", "First"),
            SearchResult("Two", "http://example.com/2", "Second"),
        ]

    @pytest.mark.parametrize("error,detail", [
        (urllib.error.HTTPError("", 401, "Unauthorized", None, None), "HTTP 401"),
        (TimeoutError("timed out"), "timed out"),
    ], ids=["http", "timeout"])
    @patch("contrib.search_provider_brave.urllib.request.urlopen")
    def test_network_error_raises_runtime_error(self, urlopen, error, detail):
        urlopen.side_effect = error
        with pytest.raises(RuntimeError, match=detail):
            BraveSearchProvider(api_key="test-key").search("test")

    @patch("contrib.search_provider_brave.urllib.request.urlopen")
    def test_oversized_response_raises(self, urlopen):
        response = MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = b"x" * (512 * 1024 + 1)
        urlopen.return_value = response
        with pytest.raises(RuntimeError, match="size limit"):
            BraveSearchProvider(api_key="test-key").search("test")
        response.read.assert_called_once_with(512 * 1024 + 1)

    @patch("contrib.search_provider_brave.urllib.request.urlopen")
    def test_title_and_snippet_truncated(self, urlopen):
        urlopen.return_value = io.BytesIO(json.dumps({"web": {"results": [{
            "title": "T" * 756, "url": "https://example.com/1", "description": "S" * 2548,
        }]}}).encode())
        assert BraveSearchProvider(api_key="test-key").search("test") == [
            SearchResult("T" * 256, "https://example.com/1", "S" * 2048),
        ]
