import io
import json
import os
import stat
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from faffmonkey.cli.setup_provider import (
    _append_env_var,
    _load_providers,
    _safe_url,
    _test_connection,
    _update_config_models,
    detect_context_window,
    run_setup_provider,
)
from faffmonkey.config import read_compose_env, validate_base_url


class _FakeResp:
    def __init__(self, data: bytes):
        self._data = data

    def read(self) -> bytes:
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass


def _fake_opener(routes: dict[str, object]) -> MagicMock:
    """An opener answering each URL suffix in routes with that JSON body
    and 404 for anything else, recording every URL it was asked for."""
    opener = MagicMock()
    opener.urls = []

    def open_(req, timeout=None):
        opener.urls.append(req.full_url)
        for suffix, body in routes.items():
            if req.full_url.endswith(suffix):
                return _FakeResp(json.dumps(body).encode())
        raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)

    opener.open.side_effect = open_
    return opener


@pytest.fixture
def provider_dir(tmp_path):
    d = tmp_path / "providers"
    d.mkdir()
    (d / "ollama-local.json").write_text(json.dumps({
        "name": "Ollama (local)",
        "provider_key": "ollama-local",
        "base_url": "http://host.docker.internal:11434/v1",
        "api_key_env": "",
        "default_model": "llama3",
        "notes": "Local Ollama instance.",
    }))
    (d / "openrouter.json").write_text(json.dumps({
        "name": "OpenRouter",
        "provider_key": "openrouter",
        "base_url": "https://openrouter.ai/api/v1",
        "api_key_env": "OPENROUTER_API_KEY",
        "default_model": "google/gemini-2.5-flash",
        "notes": "Get your API key at openrouter.ai/keys",
    }))
    return d


class TestAppendEnvVar:
    @pytest.mark.parametrize("existing,expected", [
        ("", "MY_KEY=new_value\n"),
        ("# MY_KEY=old\nOTHER=keep\nMY_KEY=first\nMY_KEY=second\n", "OTHER=keep\nMY_KEY=new_value\n"),
    ], ids=["empty", "replace-duplicates"])
    def test_append_or_replace_preserves_other_lines(self, tmp_path, existing, expected):
        env = tmp_path / ".env"
        env.write_text(existing)
        _append_env_var(env, "MY_KEY", "new_value")
        assert env.read_text() == expected
        assert stat.S_IMODE(env.stat().st_mode) == 0o600

    def test_append_to_nonexistent_file(self, tmp_path):
        env = tmp_path / ".env"
        _append_env_var(env, "MY_KEY", "my_value")
        assert env.read_text() == "MY_KEY=my_value\n"
        assert stat.S_IMODE(env.stat().st_mode) == 0o600

    @pytest.mark.parametrize(("value", "expected_line"), [
        ("ab$cd1234", "KEY='ab$cd1234'\n"),
        ("${HOME}x", "KEY='${HOME}x'\n"),
        ("abc123==", "KEY='abc123=='\n"),
        ("foo=bar", "KEY='foo=bar'\n"),
        ("a#b", "KEY='a#b'\n"),
        ("a #b", "KEY='a #b'\n"),
        ("a b", "KEY='a b'\n"),
        ("a'b", 'KEY="a\'b"\n'),
        ('a"b', 'KEY=\'a"b\'\n'),
        (r"a\b", "KEY='a\\b'\n"),
        ("ab\\", r'KEY="ab\\"' + "\n"),
        ("a'$b", r'''KEY="a'\$b"''' + "\n"),
        ("a'\"b", r'''KEY="a'\"b"''' + "\n"),
        (r"a'\b", r'''KEY="a'\\b"''' + "\n"),
        (r"a\'b", r'''KEY="a\\'b"''' + "\n"),
        ("$\\", r'KEY="\$\\"' + "\n"),
        ("\\\\", r'KEY="\\\\"' + "\n"),
        ("a\tb", "KEY='a\tb'\n"),
        ("", "KEY=''\n"),
    ])
    def test_compose_literal_values(self, tmp_path, value, expected_line):
        """Compose quoting preserves literals, including adjacent escape characters."""
        env = tmp_path / ".env"
        existing = "# keep this comment\nOTHER=ab$cd1234\nQUOTED=\"a #b\"\n\n"
        env.write_text(existing + "# KEY=placeholder\nKEY=old\n")

        _append_env_var(env, "KEY", value)

        # Inside single quotes only \' is an escape; double quotes escape
        # backslash, quote and dollar.
        assert env.read_text() == existing + expected_line
        assert read_compose_env(env, "KEY") == value


class TestLoadProviders:
    def test_shipped_ollama_preset_reaches_docker_host(self):
        """The bundled local preset reaches the host without allow_insecure."""
        provider_dir = Path(__file__).parents[1] / "contrib" / "providers" / "openai-compatible"
        providers = _load_providers(provider_dir)
        preset = next(p for p in providers if p["provider_key"] == "ollama-local")
        assert preset["base_url"] == "http://host.docker.internal:11434/v1"
        assert validate_base_url(preset["base_url"]) is None

    def test_loads_sorted_presets_then_custom(self, provider_dir):
        (provider_dir / "ollama-local.json").rename(provider_dir / "z-ollama.json")
        providers = _load_providers(provider_dir)
        assert [(p["provider_key"], p["name"]) for p in providers] == [
            ("openrouter", "OpenRouter"),
            ("ollama-local", "Ollama (local)"),
            ("custom", "Custom OpenAI-compatible"),
        ]

    def test_empty_directory(self, tmp_path):
        empty_dir = tmp_path / "empty"
        empty_dir.mkdir()
        providers = _load_providers(empty_dir)
        assert len(providers) == 1
        assert providers[0]["provider_key"] == "custom"


class TestDetectContextWindow:
    """Shapes come from the providers' own responses, not from the parser."""

    def test_openrouter_model_list(self):
        opener = _fake_opener({"/models": {"data": [{"id": "other-model", "context_length": 4096}, {
            "id": "moonshotai/kimi-k3",
            "context_length": 1048576,
            "top_provider": {"context_length": 1048576, "max_completion_tokens": 943718},
        }]}})
        with patch("faffmonkey.cli.setup_provider._no_redirect_opener", opener):
            assert detect_context_window(
                "https://openrouter.ai/api/v1", "key", "moonshotai/kimi-k3",
            ) == 1048576
        assert opener.urls == ["https://openrouter.ai/api/v1/models"]
        req = opener.open.call_args.args[0]
        assert req.get_method() == "GET"
        assert req.get_header("Authorization") == "Bearer key"

    def test_venice_model_spec(self):
        opener = _fake_opener({"/models": {"data": [{
            "id": "qwen-3-8-27b",
            "model_spec": {"availableContextTokens": 131072},
        }], "object": "list", "type": "text"}})
        with patch("faffmonkey.cli.setup_provider._no_redirect_opener", opener):
            assert detect_context_window(
                "https://api.venice.ai/api/v1", "key", "qwen-3-8-27b",
            ) == 131072

    @pytest.mark.parametrize("model_routes", [
        {"/v1/models": {"data": [{"id": "kimi-k3:cloud", "object": "model"}]}},
        {"/v1/models": {"data": None}},
        {"/api/ps": {"models": None}},
    ], ids=["no-length", "null-data", "null-models"])
    def test_ollama_show_when_the_openai_list_has_no_length(self, model_routes):
        opener = _fake_opener({
            **model_routes,
            "/api/show": {
                "model_info": {
                    "general.architecture": "kimi-k3",
                    "kimi-k3.context_length": 1048576,
                },
                "parameters": "",
            },
        })
        with patch("faffmonkey.cli.setup_provider._no_redirect_opener", opener):
            assert detect_context_window(
                "https://ollama.example/v1", "key", "kimi-k3:cloud",
            ) == 1048576
        # The native API sits above the /v1 prefix.
        assert "https://ollama.example/api/show" in opener.urls
        req = opener.open.call_args.args[0]
        assert req.full_url == "https://ollama.example/api/show"
        assert req.get_method() == "POST"
        assert req.get_header("Authorization") == "Bearer key"
        assert json.loads(req.data) == {"model": "kimi-k3:cloud"}

    def test_ollama_cloud_answers_show_but_not_ps(self):
        """ollama.com returns 401 for /api/ps; /api/show still has to be asked."""
        opener = _fake_opener({
            "/v1/models": {"data": [{"id": "kimi-k3", "object": "model"}]},
            "/api/show": {"model_info": {"kimi-k3.context_length": 1048576}},
        })
        with patch("faffmonkey.cli.setup_provider._no_redirect_opener", opener):
            assert detect_context_window(
                "https://ollama.example/v1", "key", "kimi-k3:cloud",
            ) == 1048576

    def test_ollama_prefers_the_window_a_loaded_model_runs_with(self):
        opener = _fake_opener({
            "/v1/models": {"data": [{"id": "llama3:latest"}]},
            "/api/ps": {"models": [{
                "name": "llama3:latest", "model": "llama3:latest",
                "context_length": 4096,
            }]},
            "/api/show": {"model_info": {"llama.context_length": 131072}},
        })
        with patch("faffmonkey.cli.setup_provider._no_redirect_opener", opener):
            assert detect_context_window(
                "http://localhost:11434/v1", "", "llama3:latest",
            ) == 4096
            assert detect_context_window(
                "http://localhost:11434/v1", "", "llama3",
            ) == 4096
            assert detect_context_window(
                "http://localhost:11434/v1", "", "llama3:8b",
            ) is None

    def test_ollama_num_ctx_caps_the_trained_length(self):
        opener = _fake_opener({
            "/v1/models": {"data": []},
            "/api/ps": {"models": []},
            "/api/show": {
                "model_info": {"llama.context_length": 131072},
                "parameters": "num_ctx                        8192\nstop    \"<|eot_id|>\"",
            },
        })
        with patch("faffmonkey.cli.setup_provider._no_redirect_opener", opener):
            assert detect_context_window(
                "http://localhost:11434/v1", "", "llama3:latest",
            ) == 8192

    def test_none_when_no_endpoint_reports_it(self):
        opener = _fake_opener({"/models": {"data": [{"id": "some-model"}]}})
        with patch("faffmonkey.cli.setup_provider._no_redirect_opener", opener):
            assert detect_context_window("https://api.example/v1", "key", "some-model") is None

    def test_none_when_the_provider_is_down(self):
        opener = MagicMock()
        opener.open.side_effect = urllib.error.URLError("refused")
        with patch("faffmonkey.cli.setup_provider._no_redirect_opener", opener):
            assert detect_context_window("http://localhost:1/v1", "", "m") is None

    def test_rejects_values_that_are_not_a_positive_count(self):
        opener = _fake_opener({"/models": {"data": [
            {"id": "a", "context_length": True},
            {"id": "b", "context_length": 0},
            {"id": "c", "context_length": "128000"},
        ]}})
        with patch("faffmonkey.cli.setup_provider._no_redirect_opener", opener):
            for model in ("a", "b", "c"):
                assert detect_context_window("https://api.example/v1", "key", model) is None


class TestUpdateConfigModels:
    """Provider reconfiguration preserves custom model slots and routing."""

    def _write(self, tmp_path, models):
        config_path = tmp_path / "config.json"
        config_path.write_text(json.dumps({
            "timezone": "UTC", "models": models,
            "routing": {"cron_default": "main"},
        }))
        return config_path

    def _run(self, config_path):
        _update_config_models(
            config_path, "ollama-local", "http://localhost:11434/v1",
            "llama", "llama", "llava", "", {"llama": 32000, "llava": 32000},
        )
        return json.loads(config_path.read_text())

    def test_other_slots_survive_and_wizard_slots_are_replaced(self, tmp_path):
        dream = {"provider": "venice", "model": "dreamer", "base_url": "https://v/api/v1",
                 "api_key_env": "VENICE_API_KEY", "context_window": 32768}
        config = self._run(self._write(tmp_path, {
            "main": {"provider": "old", "model": "old", "base_url": "http://old/v1",
                     "api_key_env": "OLD_KEY", "timeout": 300},
            "dream": dream,
        }))
        assert config == {
            "timezone": "UTC", "routing": {"cron_default": "main"},
            "models": {
                "dream": dream,
                "main": {"provider": "ollama-local", "model": "llama", "base_url": "http://localhost:11434/v1", "context_window": 32000},
                "cheap": {"provider": "ollama-local", "model": "llama", "base_url": "http://localhost:11434/v1", "context_window": 32000},
                "vision": {"provider": "ollama-local", "model": "llava", "base_url": "http://localhost:11434/v1", "context_window": 32000},
            },
        }

    def test_no_models_section_yet(self, tmp_path):
        config_path = tmp_path / "config.json"
        config_path.write_text(json.dumps({"timezone": "UTC"}))
        config = self._run(config_path)
        assert set(config["models"]) == {"main", "cheap", "vision"}


@pytest.mark.parametrize(("file_value", "process_value"), [
    (None, "abc"),
    ("abc", None),
    ('""', "abc"),
    ("abc", "stale-key"),
])
def test_wizard_uses_only_persisted_keys(
    state_and_base: tuple[Path, Path], provider_dir: Path,
    monkeypatch: pytest.MonkeyPatch, file_value: str | None, process_value: str | None,
) -> None:
    """Only a non-empty saved key skips input and authenticates both provider checks."""
    state_dir, _ = state_and_base
    env_path = state_dir / ".env"
    contents = "EXISTING_API_KEY=keep\n"
    if file_value is not None:
        contents += f"OPENROUTER_API_KEY={file_value}\n"
    env_path.write_text(contents)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    if process_value is not None:
        monkeypatch.setenv("OPENROUTER_API_KEY", process_value)
    saved_key = file_value == "abc"
    expected_key = "abc" if saved_key else "entered-key"

    def check_connection(base_url: str, api_key: str, model: str) -> bool:
        assert env_path.read_text() == contents
        assert api_key == expected_key
        return True

    with patch("builtins.input", side_effect=["2", "", "y"]), patch(
        "faffmonkey.cli.setup_provider.getpass.getpass", return_value="entered-key",
    ) as hidden, patch(
        "faffmonkey.cli.setup_provider._test_connection", side_effect=check_connection,
    ) as connection, patch(
        "faffmonkey.cli.setup_provider.detect_context_window", return_value=32000,
    ) as context:
        run_setup_provider(state_dir, provider_dir=provider_dir)

    if saved_key:
        hidden.assert_not_called()
        assert env_path.read_text() == contents
    else:
        hidden.assert_called_once_with("API key (OPENROUTER_API_KEY): ")
    connection.assert_called_once_with(
        "https://openrouter.ai/api/v1", expected_key, "google/gemini-2.5-flash",
    )
    context.assert_called_once_with(
        "https://openrouter.ai/api/v1", expected_key, "google/gemini-2.5-flash",
    )
    assert read_compose_env(env_path, "OPENROUTER_API_KEY") == expected_key
    assert read_compose_env(env_path, "EXISTING_API_KEY") == "keep"


class TestWizardWritesContextWindow:
    """Every slot the wizard writes carries an explicit context_window."""

    def _state(self, tmp_path):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "config.json").write_text(json.dumps({"timezone": "UTC"}))
        (state_dir / ".env").write_text("")
        return state_dir

    def test_reported_window_is_written_without_asking(self, tmp_path, provider_dir, monkeypatch):
        state_dir = self._state(tmp_path)
        (state_dir / ".env").write_text("OPENROUTER_API_KEY=k\n")
        inputs = iter([
            "2",   # OpenRouter
            "",    # default model
            "",    # Enter reuses the main model for cheap/vision
        ])
        monkeypatch.setattr("builtins.input", lambda prompt: next(inputs))
        with patch(
            "faffmonkey.cli.setup_provider._test_connection", return_value=True
        ), patch(
            "faffmonkey.cli.setup_provider.detect_context_window", return_value=1048576
        ):
            run_setup_provider(state_dir, provider_dir=provider_dir)

        models = json.loads((state_dir / "config.json").read_text())["models"]
        for slot in ("main", "cheap", "vision"):
            assert models[slot]["model"] == "google/gemini-2.5-flash"
            assert models[slot]["context_window"] == 1048576

    def test_asks_when_the_provider_does_not_report_one(self, tmp_path, provider_dir, monkeypatch, capsys):
        state_dir = self._state(tmp_path)
        (state_dir / ".env").write_text("OPENROUTER_API_KEY=k\n")
        inputs = iter([
            "2",       # OpenRouter
            "",        # default model
            "y",       # reuse for cheap/vision
            "lots",    # not a number
            "32000",   # context window
        ])
        monkeypatch.setattr("builtins.input", lambda prompt: next(inputs))
        with patch(
            "faffmonkey.cli.setup_provider._test_connection", return_value=True
        ), patch(
            "faffmonkey.cli.setup_provider.detect_context_window", return_value=None
        ):
            run_setup_provider(state_dir, provider_dir=provider_dir)

        models = json.loads((state_dir / "config.json").read_text())["models"]
        for slot in ("main", "cheap", "vision"):
            assert models[slot]["context_window"] == 32000
        assert "positive whole number" in capsys.readouterr().out

    def test_each_distinct_model_gets_its_own_window(self, tmp_path, provider_dir, monkeypatch):
        state_dir = self._state(tmp_path)
        (state_dir / ".env").write_text("OPENROUTER_API_KEY=k\n")
        inputs = iter([
            "2",           # OpenRouter
            "big-model",   # main
            "n",           # different cheap/vision
            "small-model", # cheap
            "big-model",   # vision
        ])
        monkeypatch.setattr("builtins.input", lambda prompt: next(inputs))
        windows = {"big-model": 1000000, "small-model": 32000}
        with patch(
            "faffmonkey.cli.setup_provider._test_connection", return_value=True
        ), patch(
            "faffmonkey.cli.setup_provider.detect_context_window",
            side_effect=lambda base_url, api_key, model: windows[model],
        ):
            run_setup_provider(state_dir, provider_dir=provider_dir)

        models = json.loads((state_dir / "config.json").read_text())["models"]
        assert models["main"]["context_window"] == 1000000
        assert models["cheap"]["context_window"] == 32000
        assert models["vision"]["context_window"] == 1000000


class TestOllamaModelListing:
    @pytest.mark.parametrize(("base_url", "tags_url"), [
        ("http://host.docker.internal:11434/v1", "http://host.docker.internal:11434/api/tags"),
        ("http://host.docker.internal:21434/ollama/v1/", "http://host.docker.internal:21434/ollama/api/tags"),
        ("http://host.docker.internal:11434", "http://host.docker.internal:11434/api/tags"),
    ])
    def test_lists_models_when_ollama_running(
        self, tmp_path, provider_dir, monkeypatch, capsys, base_url, tags_url,
    ):
        """Model discovery and selection use the chosen preset's server."""
        preset_path = provider_dir / "ollama-local.json"
        preset = json.loads(preset_path.read_text())
        preset["base_url"] = base_url
        preset_path.write_text(json.dumps(preset))
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "config.json").write_text(json.dumps({"timezone": "UTC"}))
        (state_dir / ".env").write_text("")

        tags_response = json.dumps({
            "models": [
                {"name": "llama3:latest"},
                {"name": "phi3:latest"},
                {"name": "llava:latest"},
            ]
        }).encode()

        inputs = iter([
            "1",    # Ollama (local)
            "2",    # pick phi3:latest from model list
            "y",    # reuse for cheap/vision
        ])
        monkeypatch.setattr("builtins.input", lambda prompt: next(inputs))

        def fake_urlopen(req, timeout=None):
            assert req.full_url == tags_url
            assert req.get_method() == "GET"
            return _FakeResp(tags_response)

        with patch(
            "faffmonkey.cli.setup_provider._test_connection", return_value=True
        ) as connection, patch(
            "faffmonkey.cli.setup_provider.urllib.request.urlopen", side_effect=fake_urlopen
        ), patch(
            "faffmonkey.cli.setup_provider.detect_context_window", return_value=8192
        ), patch("faffmonkey.cli.setup_provider.getpass.getpass") as hidden:
            run_setup_provider(state_dir, provider_dir=provider_dir)

        hidden.assert_not_called()
        output = capsys.readouterr().out
        for choice in ("1) llama3:latest", "2) phi3:latest", "3) llava:latest"):
            assert choice in output
        connection.assert_called_once_with(base_url, "", "phi3:latest")
        config = json.loads((state_dir / "config.json").read_text())
        assert config["models"]["main"]["model"] == "phi3:latest"
        assert config["models"]["main"]["base_url"] == base_url

    def test_fallback_when_ollama_not_running(self, tmp_path, provider_dir, monkeypatch):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "config.json").write_text(json.dumps({"timezone": "UTC"}))
        (state_dir / ".env").write_text("")

        inputs = iter([
            "1",       # Ollama (local)
            "llama3",  # manual model name
            "y",       # reuse
        ])
        monkeypatch.setattr("builtins.input", lambda prompt: next(inputs))

        import urllib.error

        def fail_urlopen(req, timeout=None):
            raise urllib.error.URLError("Connection refused")

        with patch(
            "faffmonkey.cli.setup_provider._test_connection", return_value=True
        ), patch(
            "faffmonkey.cli.setup_provider.urllib.request.urlopen", side_effect=fail_urlopen
        ), patch(
            "faffmonkey.cli.setup_provider.detect_context_window", return_value=8192
        ):
            run_setup_provider(state_dir, provider_dir=provider_dir)

        config = json.loads((state_dir / "config.json").read_text())
        assert config["models"]["main"]["model"] == "llama3"
        assert config["models"]["main"]["provider"] == "ollama-local"


class TestBaseUrlValidation:
    def test_rejects_http_remote_url(self, tmp_path, provider_dir, monkeypatch, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "config.json").write_text(json.dumps({"timezone": "UTC"}))
        (state_dir / ".env").write_text("")

        inputs = iter([
            "3",                            # Custom
            "http://evil.example.com/v1",   # non-HTTPS remote base URL
            "",                             # no API key env
            "custom",                       # provider name
            "some-model",                   # model name
        ])
        monkeypatch.setattr("builtins.input", lambda prompt: next(inputs))

        with patch("faffmonkey.cli.setup_provider._test_connection", side_effect=AssertionError("unsafe request sent")), pytest.raises(SystemExit):
            run_setup_provider(state_dir, provider_dir=provider_dir)

        out = capsys.readouterr().out
        assert "Invalid base URL" in out
        assert json.loads((state_dir / "config.json").read_text()) == {"timezone": "UTC"}
        assert (state_dir / ".env").read_bytes() == b""


class TestEnvValueValidation:
    @pytest.mark.parametrize("value", ["bad\nvalue", "bad\rvalue", "bad\x00value"],
                             ids=["newline", "carriage-return", "null"])
    def test_invalid_value_preserves_existing_file(self, tmp_path, value):
        env = tmp_path / ".env"
        original = "KEY=old\nOTHER=keep\n"
        env.write_text(original)
        with pytest.raises(ValueError, match="non-printable"):
            _append_env_var(env, "KEY", value)
        assert env.read_text() == original

    def test_strips_surrounding_whitespace(self, tmp_path):
        env = tmp_path / ".env"
        _append_env_var(env, "KEY", "  value  ")
        assert env.read_text() == "KEY=value\n"


class TestSymlinkRefusal:
    def test_refuses_symlinked_env(self, tmp_path):
        real = tmp_path / "real.env"
        real.write_text("OTHER=keep\n")
        link = tmp_path / ".env"
        link.symlink_to(real)
        with pytest.raises(ValueError, match="symlink"):
            _append_env_var(link, "KEY", "value")
        assert link.is_symlink()
        assert real.read_text() == "OTHER=keep\n"


class TestSafeUrl:
    def test_strips_user_and_password(self):
        assert _safe_url("http://user:pass@host.com:8080/v1") == "http://host.com:8080/v1"

    def test_no_credentials_unchanged(self):
        assert _safe_url("https://api.example.com/v1") == "https://api.example.com/v1"


class TestProviderResponseTruncated:
    def test_long_response_truncated(self, capsys):
        long_text = "x" * 3000
        body = json.dumps({"choices": [{"message": {"content": long_text}}]}).encode()

        mock_resp = MagicMock()
        mock_resp.read.return_value = body
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)

        with patch("faffmonkey.seams.provider_openai_compat._no_redirect_opener.open", return_value=mock_resp):
            result = _test_connection("http://localhost/v1", "", "model")

        assert result is True
        out = capsys.readouterr().out
        assert out == "  Response: " + "x" * 1024 + "\n"

    def test_response_with_secret_redacted(self, capsys):
        text = "Hello sk-aaaaaaaaaaaaaaaaaaaaaaaaaaaa world"
        body = json.dumps({"choices": [{"message": {"content": text}}]}).encode()

        mock_resp = MagicMock()
        mock_resp.read.return_value = body
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)

        with patch("faffmonkey.seams.provider_openai_compat._no_redirect_opener.open", return_value=mock_resp):
            _test_connection("http://localhost/v1", "", "model")

        out = capsys.readouterr().out
        assert out == "  Response: Hello [REDACTED] world\n"

    @pytest.mark.parametrize("body,expected_output,expected_result", [
        pytest.param(
            b'{"choices": [{"message": {"content": null}}]}',
            "  Warning: empty response from provider.\n", True, id="null-content",
        ),
        pytest.param(
            b'{"choices": [{"message": {"content": [{"type": "text", "text": " Hello "}, {"type": "text", "text": "world "}]}}]}',
            "  Response: Hello world\n", True, id="content-parts",
        ),
        pytest.param(
            b'{"error": {"message": "model not found"}}',
            "  Connection failed: invalid provider response: expected a choices list\n",
            False, id="error-without-choices",
        ),
        pytest.param(
            b"not JSON",
            "  Connection failed: invalid provider response: body is not valid JSON\n",
            False, id="non-json",
        ),
    ])
    def test_response_shapes(self, capsys, body, expected_output, expected_result):
        """The wizard accepts empty or multipart replies and explains malformed replies."""
        mock_resp = MagicMock()
        mock_resp.read.return_value = body
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)

        with patch("faffmonkey.seams.provider_openai_compat._no_redirect_opener.open", return_value=mock_resp):
            result = _test_connection("http://localhost/v1", "", "model")

        assert result is expected_result
        assert capsys.readouterr().out == expected_output

    def test_http_error_cause_is_redacted_and_sanitised(self, capsys):
        """A failed test prints the endpoint's reason without secrets or terminal escapes."""
        body = json.dumps({"error": {
            "message": "Invalid key \x1b[31msk-aaaaaaaaaaaaaaaaaaaaaaaaaaaa\x1b[0m",
        }}).encode()
        error = urllib.error.HTTPError(
            "http://localhost/v1/chat/completions", 400, "Bad Request", {}, io.BytesIO(body),
        )

        with patch(
            "faffmonkey.seams.provider_openai_compat._no_redirect_opener.open",
            side_effect=error,
        ):
            result = _test_connection("http://localhost/v1", "", "model")

        assert result is False
        assert capsys.readouterr().out == "  Connection failed: HTTP 400: Invalid key [REDACTED]\n"


class TestNoRedirectOnTestConnection:
    def test_redirect_does_not_follow(self, capsys):
        error = urllib.error.HTTPError(
            "http://evil.example.com/steal",
            302,
            "Found",
            {"Location": "http://evil.example.com/steal"},
            None,
        )

        with patch(
            "faffmonkey.seams.provider_openai_compat._no_redirect_opener.open",
            side_effect=error,
        ):
            result = _test_connection(
                "http://localhost:8080/v1", "sk-secret-key", "model",
            )

        assert result is False
        out = capsys.readouterr().out
        assert "302" in out

    def test_uses_no_redirect_opener(self):
        body = json.dumps({
            "choices": [{"message": {"content": "hello"}}],
        }).encode()

        mock_resp = MagicMock()
        mock_resp.read.return_value = body
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)

        with patch(
            "faffmonkey.seams.provider_openai_compat._no_redirect_opener.open",
            return_value=mock_resp,
        ) as mock_open:
            result = _test_connection(
                "http://localhost:8080/v1", "sk-key", "model",
            )

        assert result is True
        mock_open.assert_called_once()
        req = mock_open.call_args[0][0]
        assert req.get_header("Authorization") == "Bearer sk-key"

    def test_no_redirect_handler_returns_none(self):
        from faffmonkey.cli.setup_provider import _NoRedirectHandler
        handler = _NoRedirectHandler()
        result = handler.redirect_request(
            urllib.request.Request("http://a.com"),
            None, 302, "Found", {}, "http://evil.com/steal",
        )
        assert result is None


class TestTmpFilePermissions:
    def test_tmp_not_world_readable_during_write(self, tmp_path):
        env = tmp_path / ".env"
        observed_modes: list[int] = []
        original_replace = os.replace

        def spy_replace(src, dst):
            observed_modes.append(stat.S_IMODE(os.stat(src).st_mode))
            return original_replace(src, dst)

        with patch("faffmonkey.cli.setup_provider.os.replace", side_effect=spy_replace):
            _append_env_var(env, "KEY", "value")

        assert observed_modes == [0o600]


class TestEnsureDefaultJobs:
    """The wizard creates the jobs the design assumes: heartbeat, morning
    greeting, preconscious decay. Without them heartbeat is
    enabled in config with nothing to fire it, and doctor goes yellow."""

    def test_creates_the_daily_skeleton_the_scheduler_accepts(self, tmp_path, capsys):
        from faffmonkey.cli.setup_provider import ensure_default_jobs
        from faffmonkey.runtime.scheduler import HEARTBEAT_PROMPT, LAST_CHANNEL, load_jobs

        workspace = tmp_path / "workspace"
        (workspace / "config").mkdir(parents=True)
        (workspace / "config" / "jobs.json").write_text("[]\n")

        ensure_default_jobs(workspace)

        written = json.loads((workspace / "config" / "jobs.json").read_text())
        heartbeat = next(job for job in written if job["id"] == "heartbeat")
        assert heartbeat["session"] == "agent"
        assert heartbeat["prompt"] == HEARTBEAT_PROMPT
        jobs = {j.id: j for j in load_jobs(workspace)}
        assert set(jobs) == {"heartbeat", "morning", "preconscious-decay"}
        assert jobs["heartbeat"].context == "heartbeat"
        assert jobs["heartbeat"].deliver_channel == LAST_CHANNEL
        assert jobs["morning"].session == "agent"
        assert jobs["morning"].deliver_channel == LAST_CHANNEL
        assert "heartbeat, morning, preconscious-decay" in capsys.readouterr().out
        before = (workspace / "config" / "jobs.json").read_bytes()
        ensure_default_jobs(workspace)
        assert (workspace / "config" / "jobs.json").read_bytes() == before

    def test_operator_jobs_are_left_alone_and_the_rest_filled_in(self, tmp_path, capsys):
        from faffmonkey.cli.setup_provider import ensure_default_jobs

        workspace = tmp_path / "workspace"
        (workspace / "config").mkdir(parents=True)
        mine = [
            {"id": "my-hb", "schedule": "*/30 * * * *", "prompt": "x",
             "context": "heartbeat", "deliver": {"mode": "announce", "channel": "discord"}},
            {"id": "morning", "schedule": "0 8 * * *", "prompt": "mine", "session": "agent",
             "deliver": {"mode": "announce", "channel": "discord"}},
        ]
        (workspace / "config" / "jobs.json").write_text(json.dumps(mine))

        ensure_default_jobs(workspace)

        jobs = json.loads((workspace / "config" / "jobs.json").read_text())
        assert jobs[:2] == mine
        assert [j["id"] for j in jobs[2:]] == ["preconscious-decay"]
        out = capsys.readouterr().out
        assert "'my-hb' already present" in out and "'morning' already present" in out

    def test_partial_default_jobs_write_leaves_operator_jobs_intact(self, tmp_path):
        """A failed write while adding defaults preserves the original job bytes."""
        from faffmonkey.cli.setup_provider import ensure_default_jobs

        workspace = tmp_path / "workspace"
        (workspace / "config").mkdir(parents=True)
        jobs_path = workspace / "config" / "jobs.json"
        original = (
            b'[\r\n  {"id": "morning", "schedule": "0 8 * * *", "prompt": "mine"},\r\n'
            b'  {"id": "custom", "schedule": "0 12 * * *", "prompt": "mine too"}\r\n]\r\n'
        )
        jobs_path.write_bytes(original)
        open_file = io.open

        def failing_open(file, mode="r", *args, **kwargs):
            stream = open_file(file, mode, *args, **kwargs)
            if "w" in mode:
                write = stream.write

                def fail_midway(content):
                    write(content[:8])
                    stream.flush()
                    raise OSError("disk full during write")

                stream.write = fail_midway
            return stream

        with patch("io.open", side_effect=failing_open):
            with pytest.raises(OSError, match="disk full during write"):
                ensure_default_jobs(workspace)

        assert jobs_path.read_bytes() == original

    def test_existing_evening_job_is_left_unchanged(self, tmp_path):
        """Adding missing defaults preserves an existing evening rotation job."""
        from faffmonkey.cli.setup_provider import ensure_default_jobs

        workspace = tmp_path / "workspace"
        (workspace / "config").mkdir(parents=True)
        evening = {
            "id": "evening",
            "schedule": "0 22 * * *",
            "prompt": (
                "End of day. List briefly what from today's conversation is worth "
                "remembering: decisions, facts about the user, tasks done or "
                "promised, preferences. This note is for the memory flush that "
                "follows, not for the user."
            ),
            "session": "main",
            "model": "cheap",
            "deliver": {"mode": "none"},
            "rotate_session": True,
        }
        jobs_path = workspace / "config" / "jobs.json"
        jobs_path.write_text(json.dumps([evening]))

        ensure_default_jobs(workspace)

        jobs = json.loads(jobs_path.read_text())
        assert jobs[0] == evening
        assert [j["id"] for j in jobs[1:]] == ["heartbeat", "morning", "preconscious-decay"]

    def test_unreadable_jobs_file_is_not_clobbered(self, tmp_path, capsys):
        from faffmonkey.cli.setup_provider import ensure_default_jobs

        workspace = tmp_path / "workspace"
        (workspace / "config").mkdir(parents=True)
        (workspace / "config" / "jobs.json").write_text("[{not json")

        ensure_default_jobs(workspace)

        assert (workspace / "config" / "jobs.json").read_text() == "[{not json"
        assert "Not adding default jobs" in capsys.readouterr().out
