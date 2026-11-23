import io
import json
import urllib.error
from email import policy
from email.parser import BytesParser
from unittest.mock import MagicMock, patch

import pytest

from contrib.transcriber_openai import OpenAITranscriber


def _mock_response(payload: object) -> MagicMock:
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    response = MagicMock()
    response.read.side_effect = io.BytesIO(body).read
    response.__enter__.return_value = response
    return response


class TestOpenAITranscriber:
    @patch("contrib.transcriber_openai._no_redirect_opener.open")
    def test_rejects_oversized_audio(self, send):
        with pytest.raises(RuntimeError, match="25MB"):
            OpenAITranscriber(api_key="key").transcribe(b"x" * (25 * 1024 * 1024 + 1), "audio/ogg")
        send.assert_not_called()

    @pytest.mark.parametrize("api_key,authorization,mime,extension,wire_mime", [
        ("", None, "audio/ogg", "ogg", "audio/ogg"),
        ("key", "Bearer key", "audio/mpeg", "mp3", "audio/mpeg"),
        ("key", "Bearer key", "audio/weird", "ogg", "audio/weird"),
        ("", None, "", "ogg", "audio/ogg"),
    ], ids=["keyless-ogg", "authenticated-mp3", "unknown-mime", "missing-mime"])
    @patch("contrib.transcriber_openai._no_redirect_opener.open")
    def test_transcribes_audio(self, send, api_key, authorization, mime, extension, wire_mime):
        """The multipart request preserves audio and model settings with optional authentication."""
        response = _mock_response({"text": "  hello world  "})
        send.return_value = response
        transcriber = OpenAITranscriber(
            api_key=api_key, model="local-whisper", base_url="https://voice.example/v1/",
        )
        assert transcriber.transcribe(b"AUDIO\x00\r\nbytes", mime) == "hello world"
        send.assert_called_once()
        response.read.assert_called_once_with(1024 * 1024 + 1)
        request = send.call_args.args[0]
        assert request.full_url == "https://voice.example/v1/audio/transcriptions"
        assert request.get_method() == "POST"
        assert request.get_header("Authorization") == authorization
        multipart = BytesParser(policy=policy.default).parsebytes(
            f"Content-Type: {request.get_header('Content-type')}\r\n\r\n".encode() + request.data,
        )
        assert multipart.get_content_type() == "multipart/form-data"
        assert multipart.defects == []
        assert [
            (part.get_param("name", header="content-disposition"), part.get_filename(),
             part.get_content_type(), part.get_payload(decode=True))
            for part in multipart.iter_parts()
        ] == [
            ("model", None, "text/plain", b"local-whisper"),
            ("file", f"voice.{extension}", wire_mime, b"AUDIO\x00\r\nbytes"),
        ]

    @patch("contrib.transcriber_openai._no_redirect_opener.open")
    def test_http_error_raises_runtime_error(self, send):
        send.side_effect = urllib.error.HTTPError("url", 401, "Unauthorized", {}, io.BytesIO(b""))
        with pytest.raises(RuntimeError, match="HTTP 401"):
            OpenAITranscriber(api_key="bad-key").transcribe(b"AUDIO", "audio/ogg")

    @patch("contrib.transcriber_openai._no_redirect_opener.open")
    def test_url_error_raises_runtime_error(self, send):
        send.side_effect = urllib.error.URLError("connection refused")
        with pytest.raises(RuntimeError, match="transcription API error"):
            OpenAITranscriber(api_key="key").transcribe(b"AUDIO", "audio/ogg")

    @patch("contrib.transcriber_openai._no_redirect_opener.open")
    def test_invalid_json_raises_runtime_error(self, send):
        send.return_value = _mock_response(b"not json")
        with pytest.raises(RuntimeError, match="invalid JSON"):
            OpenAITranscriber(api_key="key").transcribe(b"AUDIO", "audio/ogg")

    @patch("contrib.transcriber_openai._no_redirect_opener.open")
    def test_missing_text_field_raises_runtime_error(self, send):
        send.return_value = _mock_response({"error": "nope"})
        with pytest.raises(RuntimeError, match="unexpected response shape"):
            OpenAITranscriber(api_key="key").transcribe(b"AUDIO", "audio/ogg")

    @patch("contrib.transcriber_openai._no_redirect_opener.open")
    def test_oversized_response_raises_runtime_error(self, send):
        send.return_value = _mock_response(b"x" * (1024 * 1024 + 1))
        with pytest.raises(RuntimeError, match="size limit"):
            OpenAITranscriber(api_key="key").transcribe(b"AUDIO", "audio/ogg")
