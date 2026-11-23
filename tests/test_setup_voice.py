import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import pytest

from faffmonkey.cli.setup_voice import run_setup_voice
from faffmonkey.wiring import wire


@pytest.fixture
def project_root(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    contrib = root / "contrib"
    contrib.mkdir()
    (contrib / "transcriber_openai.py").write_text("# transcriber stub")
    (contrib / "synthesiser_openai.py").write_text("# synthesiser stub")
    return root


@pytest.mark.parametrize("contents,process_value,base_url,key_name,expected,hidden_calls", [
    pytest.param("", "process-key", "", "", "entered-key",
                 [call("API key (OPENAI_API_KEY): ")], id="process-only"),
    pytest.param('OPENAI_API_KEY=""\n', "process-key", "", "", "entered-key",
                 [call("API key (OPENAI_API_KEY): ")], id="empty-persisted"),
    pytest.param("OPENAI_API_KEY=saved-key\n", "stale-key", "", "", "saved-key", [],
                 id="persisted-over-process"),
    pytest.param("", "process-key", "http://localhost:8000/v1", "VOICE_API_KEY", "entered-key",
                 [call("API key (VOICE_API_KEY): ")], id="named-new"),
    pytest.param("VOICE_API_KEY=saved-key\n", "stale-key", "http://localhost:8000/v1",
                 "VOICE_API_KEY", "saved-key", [], id="named-persisted"),
])
def test_wizard_uses_only_persisted_keys(
    state_and_base: tuple[Path, Path], project_root: Path,
    monkeypatch: pytest.MonkeyPatch, contents: str, process_value: str,
    base_url: str, key_name: str, expected: str, hidden_calls: list,
) -> None:
    """Voice prompts and persists a key unless the env file already supplies one."""
    state_dir, base_dir = state_and_base
    env_path = state_dir / ".env"
    env_path.write_text("EXISTING_API_KEY=keep\n" + contents)
    monkeypatch.setenv("OPENAI_API_KEY", process_value)
    monkeypatch.setenv("VOICE_API_KEY", process_value)

    with patch(
        "faffmonkey.cli.setup_provider._find_project_root", return_value=project_root,
    ), patch("builtins.input", side_effect=["", "", base_url, key_name, "", "", ""]), patch(
        "faffmonkey.cli.setup_voice.getpass.getpass", return_value="entered-key",
    ) as hidden:
        run_setup_voice(state_dir, base_dir=base_dir)

    assert hidden.call_args_list == hidden_calls
    assert env_path.read_text() == f"EXISTING_API_KEY=keep\n{key_name or 'OPENAI_API_KEY'}={expected}\n"
    config = json.loads((state_dir / "config.json").read_text())
    assert config["voice"]["api_key_env"] == (key_name or "OPENAI_API_KEY")


@patch("faffmonkey.cli.setup_provider._find_project_root")
@patch("builtins.input")
class TestSetupVoice:
    @pytest.mark.parametrize("base_url_input", ["", "https://API.OPENAI.COM:443/v1"])
    def test_both_enabled(
        self, mock_input: MagicMock, mock_root: MagicMock,
        project_root: Path, state_and_base: tuple[Path, Path], monkeypatch,
        base_url_input: str,
    ) -> None:
        mock_root.return_value = project_root
        state_dir, base_dir = state_and_base
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        mock_input.side_effect = [
            "", "", base_url_input, "", "custom-stt", "custom-tts", "nova",
        ]
        with patch(
            "faffmonkey.cli.setup_voice.getpass.getpass", return_value="sk-test-123",
        ) as hidden:
            run_setup_voice(state_dir, base_dir=base_dir)

        hidden.assert_called_once_with("API key (OPENAI_API_KEY): ")
        ext_dir = base_dir / "extensions"
        assert (ext_dir / "transcriber_openai.py").read_text() == "# transcriber stub"
        assert (ext_dir / "synthesiser_openai.py").read_text() == "# synthesiser stub"
        origin = json.loads((ext_dir / ".origin.json").read_text())
        assert set(origin) == {"transcriber_openai.py", "synthesiser_openai.py"}
        assert (state_dir / ".env").read_text() == "OPENAI_API_KEY=sk-test-123\n"
        config = json.loads((state_dir / "config.json").read_text())
        assert config == {"timezone": "UTC", "voice": {
            "api_key_env": "OPENAI_API_KEY",
            "base_url": base_url_input or "https://api.openai.com/v1",
            "transcriber": "openai",
            "transcriber_module": "extensions.transcriber_openai.OpenAITranscriber",
            "transcriber_model": "custom-stt",
            "synthesiser": "openai",
            "synthesiser_module": "extensions.synthesiser_openai.OpenAISynthesiser",
            "synthesiser_model": "custom-tts",
            "synthesiser_voice": "nova",
        }}

    @pytest.mark.parametrize("base_url", [
        "http://localhost:8000/v1", "http://127.0.0.1:8000/v1",
        "http://[::1]:8000/v1", "http://host.docker.internal:8000/v1",
        "https://api.openai.com.example/v1",
    ])
    def test_non_openai_url_without_key_leaves_env_unchanged(
        self, mock_input: MagicMock, mock_root: MagicMock,
        project_root: Path, state_and_base: tuple[Path, Path],
        base_url: str,
    ) -> None:
        """Blank key names on other hosts omit authentication and preserve secrets."""
        mock_root.return_value = project_root
        state_dir, base_dir = state_and_base
        env_path = state_dir / ".env"
        env_contents = "EXISTING_API_KEY=keep\nOPENAI_API_KEY=saved\n"
        env_path.write_text(env_contents)
        mock_input.side_effect = ["y", "y", base_url, "", "whisper-1", "tts-1", "alloy"]

        with patch("faffmonkey.cli.setup_voice.getpass.getpass") as hidden:
            run_setup_voice(state_dir, base_dir=base_dir)

        hidden.assert_not_called()
        assert env_path.read_text() == env_contents
        config = json.loads((state_dir / "config.json").read_text())
        assert config["voice"] == {
            "base_url": base_url,
            "transcriber": "openai",
            "transcriber_module": "extensions.transcriber_openai.OpenAITranscriber",
            "transcriber_model": "whisper-1",
            "synthesiser": "openai",
            "synthesiser_module": "extensions.synthesiser_openai.OpenAISynthesiser",
            "synthesiser_model": "tts-1",
            "synthesiser_voice": "alloy",
        }

    def test_non_local_http_with_consent_loads_and_wires_both_seams(
        self, mock_input: MagicMock, mock_root: MagicMock,
        state_and_base: tuple[Path, Path],
    ) -> None:
        """Consent produces a config that starts both installed voice implementations."""
        mock_root.return_value = Path(__file__).resolve().parents[1]
        base_url = "http://speaches:8000/v1"
        state_dir, base_dir = state_and_base
        config_path = state_dir / "config.json"
        config_path.write_text(json.dumps({
            "timezone": "UTC",
            "models": {"main": {
                "provider": "ollama-local", "model": "llama3",
                "base_url": "http://localhost:11434/v1",
            }},
        }))
        mock_input.side_effect = ["y", "y", base_url, "yes", "", "", "", ""]

        with patch("faffmonkey.cli.setup_voice.getpass.getpass") as hidden:
            run_setup_voice(state_dir, base_dir=base_dir)

        hidden.assert_not_called()
        saved = json.loads(config_path.read_text())
        assert saved["voice"]["allow_insecure"] is True
        assert not (state_dir / ".env").exists()

        with patch.dict(sys.modules):
            for name in list(sys.modules):
                if name == "extensions" or name.startswith("extensions."):
                    del sys.modules[name]
            runtime = wire(state_dir, workspace=base_dir)

        assert type(runtime.transcriber).__name__ == "OpenAITranscriber"
        assert runtime.transcriber.base_url == base_url
        assert type(runtime.synthesiser).__name__ == "OpenAISynthesiser"
        assert runtime.synthesiser.base_url == base_url

    def test_non_local_http_declined_writes_nothing(
        self, mock_input: MagicMock, mock_root: MagicMock,
        project_root: Path, state_and_base: tuple[Path, Path],
    ) -> None:
        """Declining plain HTTP preserves config, secrets and installed extensions."""
        mock_root.return_value = project_root
        state_dir, base_dir = state_and_base
        (state_dir / ".env").write_text("EXISTING_API_KEY=keep\n")
        ext_dir = base_dir / "extensions"
        ext_dir.mkdir()
        (ext_dir / "transcriber_openai.py").write_text("# existing extension\n")
        before = {
            path.relative_to(base_dir): path.read_bytes()
            for path in base_dir.rglob("*") if path.is_file()
        }
        mock_input.side_effect = ["y", "y", "http://speaches:8000/v1", "no"]

        with patch("faffmonkey.cli.setup_voice.getpass.getpass") as hidden:
            with pytest.raises(SystemExit) as exc:
                run_setup_voice(state_dir, base_dir=base_dir)

        assert exc.value.code == 1
        hidden.assert_not_called()
        assert {
            path.relative_to(base_dir): path.read_bytes()
            for path in base_dir.rglob("*") if path.is_file()
        } == before

    @pytest.mark.parametrize("enable,models,filename,voice", [
        (["y", "n"], ["whisper-1"], "transcriber_openai.py", {
            "transcriber": "openai",
            "transcriber_module": "extensions.transcriber_openai.OpenAITranscriber",
            "transcriber_model": "whisper-1",
        }),
        (["n", "y"], ["tts-1", "alloy"], "synthesiser_openai.py", {
            "synthesiser": "openai",
            "synthesiser_module": "extensions.synthesiser_openai.OpenAISynthesiser",
            "synthesiser_model": "tts-1", "synthesiser_voice": "alloy",
        }),
    ], ids=["transcription-only", "synthesis-only"])
    def test_single_seam_enabled(
        self, mock_input: MagicMock, mock_root: MagicMock,
        project_root: Path, state_and_base: tuple[Path, Path],
        enable: list[str], models: list[str], filename: str, voice: dict,
    ) -> None:
        mock_root.return_value = project_root
        state_dir, base_dir = state_and_base
        (state_dir / ".env").write_text("OPENAI_API_KEY=already-set\n")
        mock_input.side_effect = [*enable, "", "", *models]

        run_setup_voice(state_dir, base_dir=base_dir)

        ext_dir = base_dir / "extensions"
        assert {path.name for path in ext_dir.iterdir()} == {filename, ".origin.json"}
        config = json.loads((state_dir / "config.json").read_text())
        assert config["voice"] == {
            "base_url": "https://api.openai.com/v1", "api_key_env": "OPENAI_API_KEY", **voice,
        }

    def test_both_disabled_does_nothing(
        self, mock_input: MagicMock, mock_root: MagicMock,
        project_root: Path, state_and_base: tuple[Path, Path],
    ) -> None:
        mock_root.return_value = project_root
        state_dir, base_dir = state_and_base
        before = (state_dir / "config.json").read_bytes()
        mock_input.side_effect = ["n", "n"]

        run_setup_voice(state_dir, base_dir=base_dir)

        assert not (base_dir / "extensions").exists()
        assert not (state_dir / ".env").exists()
        assert (state_dir / "config.json").read_bytes() == before

    def test_key_pasted_at_name_prompt_is_reprompted_not_echoed(
        self, mock_input: MagicMock, mock_root: MagicMock,
        project_root: Path, state_and_base: tuple[Path, Path], monkeypatch, capsys,
    ) -> None:
        """Invalid environment variable names prompt a retry without echoing
        input that may contain a secret."""
        mock_root.return_value = project_root
        state_dir, base_dir = state_and_base
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        mock_input.side_effect = [
            "y", "y", "https://api.openai.com/v1", "sk-proj-r4SECRET", "OPENAI_API_KEY",
            "whisper-1", "tts-1", "alloy",
        ]

        with patch("faffmonkey.cli.setup_voice.getpass.getpass", return_value="sk-proj-r4SECRET"):
            run_setup_voice(state_dir, base_dir=base_dir)

        out = capsys.readouterr().out
        assert "sk-proj-r4SECRET" not in out
        assert "wants the name" in out
        assert "OPENAI_API_KEY=sk-proj-r4SECRET" in (state_dir / ".env").read_text()

    @pytest.mark.parametrize("base_url", [
        "ftp://speaches:8000/v1", "http://user:pass@speaches:8000/v1",
    ])
    def test_invalid_base_url_exits(
        self, mock_input: MagicMock, mock_root: MagicMock,
        project_root: Path, state_and_base: tuple[Path, Path], base_url: str,
    ) -> None:
        mock_root.return_value = project_root
        state_dir, base_dir = state_and_base
        (state_dir / ".env").write_text("OPENAI_API_KEY=already-set\n")
        mock_input.side_effect = [
            "y", "y", base_url,
        ]

        before = {
            path.relative_to(base_dir): path.read_bytes()
            for path in base_dir.rglob("*") if path.is_file()
        }
        with pytest.raises(SystemExit) as exc:
            run_setup_voice(state_dir, base_dir=base_dir)
        assert exc.value.code == 1
        assert {
            path.relative_to(base_dir): path.read_bytes()
            for path in base_dir.rglob("*") if path.is_file()
        } == before
