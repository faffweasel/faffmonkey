import io
import json
import urllib.error
from unittest.mock import MagicMock, patch

import pytest

from contrib.synthesiser_openai import OpenAISynthesiser


def _mock_response(body: bytes) -> MagicMock:
    mock_resp = MagicMock()
    mock_resp.read.side_effect = io.BytesIO(body).read
    mock_resp.__enter__.return_value = mock_resp
    return mock_resp


class TestOpenAISynthesiser:
    @patch("contrib.synthesiser_openai._no_redirect_opener.open")
    def test_empty_text_returns_none(self, send):
        s = OpenAISynthesiser(api_key="key")
        assert s.synthesise("") is None
        assert s.synthesise("   ") is None
        send.assert_not_called()

    @pytest.mark.parametrize("api_key,authorization", [("", None), ("key", "Bearer key")])
    @patch("contrib.synthesiser_openai._no_redirect_opener.open")
    def test_synthesises_audio(self, mock_urlopen, api_key, authorization):
        """A server result is returned with optional Bearer authentication."""
        response = _mock_response(b"OGGDATA")
        mock_urlopen.return_value = response
        s = OpenAISynthesiser(
            api_key=api_key, model="local-tts", voice="nova", base_url="https://voice.example/v1/",
        )

        result = s.synthesise("hello world")

        assert result == (b"OGGDATA", "audio/ogg")
        mock_urlopen.assert_called_once()
        response.read.assert_called_once_with(10 * 1024 * 1024 + 1)
        req = mock_urlopen.call_args[0][0]
        assert req.full_url == "https://voice.example/v1/audio/speech"
        assert req.get_method() == "POST"
        assert req.get_header("Content-type") == "application/json"
        assert req.get_header("Authorization") == authorization
        payload = json.loads(req.data.decode())
        assert payload == {
            "model": "local-tts",
            "voice": "nova",
            "input": "hello world",
            "response_format": "opus",
        }

    @patch("contrib.synthesiser_openai._no_redirect_opener.open")
    def test_truncates_long_input(self, mock_urlopen):
        mock_urlopen.return_value = _mock_response(b"OGGDATA")
        s = OpenAISynthesiser(api_key="key")

        s.synthesise("a" * 4095 + "z" + "TAIL")

        payload = json.loads(mock_urlopen.call_args[0][0].data.decode())
        assert payload["input"] == "a" * 4095 + "z"

    @patch("contrib.synthesiser_openai._no_redirect_opener.open")
    def test_empty_audio_returns_none(self, mock_urlopen):
        mock_urlopen.return_value = _mock_response(b"")
        s = OpenAISynthesiser(api_key="key")
        assert s.synthesise("hello") is None

    @patch("contrib.synthesiser_openai._no_redirect_opener.open")
    def test_http_error_raises_runtime_error(self, mock_urlopen):
        mock_urlopen.side_effect = urllib.error.HTTPError(
            "url", 429, "Too Many Requests", {}, io.BytesIO(b""),
        )
        s = OpenAISynthesiser(api_key="key")
        with pytest.raises(RuntimeError, match="HTTP 429"):
            s.synthesise("hello")

    @patch("contrib.synthesiser_openai._no_redirect_opener.open")
    def test_url_error_raises_runtime_error(self, mock_urlopen):
        mock_urlopen.side_effect = urllib.error.URLError("connection refused")
        s = OpenAISynthesiser(api_key="key")
        with pytest.raises(RuntimeError, match="synthesis API error"):
            s.synthesise("hello")

    @patch("contrib.synthesiser_openai._no_redirect_opener.open")
    def test_oversized_response_raises_runtime_error(self, mock_urlopen):
        mock_urlopen.return_value = _mock_response(b"x" * (10 * 1024 * 1024 + 1))
        s = OpenAISynthesiser(api_key="key")
        with pytest.raises(RuntimeError, match="size limit"):
            s.synthesise("hello")
