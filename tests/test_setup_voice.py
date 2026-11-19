import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from faffmonkey.cli.setup_voice import run_setup_voice
from faffmonkey.config import read_compose_env


@pytest.fixture
def project_root(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    contrib = root / "contrib"
    contrib.mkdir()
    (contrib / "transcriber_openai.py").write_text("# transcriber stub")
    (contrib / "synthesiser_openai.py").write_text("# synthesiser stub")
    return root


@pytest.mark.parametrize(("file_value", "process_value"), [
    (None, "abc"),
    ("abc", None),
    ('""', "abc"),
    ("abc", "stale-key"),
])
def test_wizard_uses_only_persisted_keys(
    state_and_base: tuple[Path, Path], project_root: Path,
    monkeypatch: pytest.MonkeyPatch, file_value: str | None, process_value: str | None,
) -> None:
    """Voice prompts and persists a key unless the env file already supplies one."""
    state_dir, base_dir = state_and_base
    env_path = state_dir / ".env"
    contents = "EXISTING_API_KEY=keep\n"
    if file_value is not None:
        contents += f"OPENAI_API_KEY={file_value}\n"
    env_path.write_text(contents)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    if process_value is not None:
        monkeypatch.setenv("OPENAI_API_KEY", process_value)
    saved_key = file_value == "abc"

    with patch(
        "faffmonkey.cli.setup_provider._find_project_root", return_value=project_root,
    ), patch("builtins.input", return_value=""), patch(
        "faffmonkey.cli.setup_voice.getpass.getpass", return_value="entered-key",
    ) as hidden:
        run_setup_voice(state_dir, base_dir=base_dir)

    if saved_key:
        hidden.assert_not_called()
        assert env_path.read_text() == contents
    else:
        hidden.assert_called_once_with("API key (OPENAI_API_KEY): ")
    assert read_compose_env(env_path, "OPENAI_API_KEY") == ("abc" if saved_key else "entered-key")
    assert read_compose_env(env_path, "EXISTING_API_KEY") == "keep"
    config = json.loads((state_dir / "config.json").read_text())
    assert config["voice"]["api_key_env"] == "OPENAI_API_KEY"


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
            "", "", base_url_input, "", "whisper-1", "tts-1", "alloy",
        ]
        # The key is read with getpass, never the echoing prompt, as the
        # provider and channel wizards do.
        with patch(
            "faffmonkey.cli.setup_voice.getpass.getpass", return_value="sk-test-123",
        ) as hidden:
            run_setup_voice(state_dir, base_dir=base_dir)

        hidden.assert_called_once_with("API key (OPENAI_API_KEY): ")
        assert [call.args[0] for call in mock_input.call_args_list[:4]] == [
            "Enable transcription (speech-to-text)? [Y/n] ",
            "Enable synthesis (text-to-speech)? [Y/n] ",
            "API base URL [https://api.openai.com/v1]: ",
            "Environment variable name for the key (Enter for OPENAI_API_KEY) [OPENAI_API_KEY]: ",
        ]
        ext_dir = base_dir / "extensions"
        assert (ext_dir / "transcriber_openai.py").exists()
        assert (ext_dir / "synthesiser_openai.py").exists()
        origin = json.loads((ext_dir / ".origin.json").read_text())
        assert "transcriber_openai.py" in origin
        assert "synthesiser_openai.py" in origin
        assert "OPENAI_API_KEY=sk-test-123" in (state_dir / ".env").read_text()
        config = json.loads((state_dir / "config.json").read_text())
        assert config["voice"] == {
            "api_key_env": "OPENAI_API_KEY",
            "base_url": base_url_input or "https://api.openai.com/v1",
            "transcriber": "openai",
            "transcriber_module": "extensions.transcriber_openai.OpenAITranscriber",
            "transcriber_model": "whisper-1",
            "synthesiser": "openai",
            "synthesiser_module": "extensions.synthesiser_openai.OpenAISynthesiser",
            "synthesiser_model": "tts-1",
            "synthesiser_voice": "alloy",
        }

    @pytest.mark.parametrize("base_url", [
        "http://localhost:8000/v1", "https://api.openai.com.example/v1",
    ])
    @pytest.mark.parametrize("env_contents", [None, "EXISTING_API_KEY=keep\nOPENAI_API_KEY=saved\n"])
    def test_non_openai_url_without_key_leaves_env_unchanged(
        self, mock_input: MagicMock, mock_root: MagicMock,
        project_root: Path, state_and_base: tuple[Path, Path],
        base_url: str, env_contents: str | None,
    ) -> None:
        """Blank key names on other hosts omit authentication and preserve secrets."""
        mock_root.return_value = project_root
        state_dir, base_dir = state_and_base
        env_path = state_dir / ".env"
        if env_contents is not None:
            env_path.write_text(env_contents)
        mock_input.side_effect = ["y", "y", base_url, "", "whisper-1", "tts-1", "alloy"]

        with patch("faffmonkey.cli.setup_voice.getpass.getpass") as hidden:
            run_setup_voice(state_dir, base_dir=base_dir)

        hidden.assert_not_called()
        assert mock_input.call_args_list[3].args[0] == (
            "Environment variable name for the key (blank if none): "
        )
        assert mock_input.call_count == 7
        if env_contents is None:
            assert not env_path.exists()
        else:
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

    @pytest.mark.parametrize("persisted", [False, True])
    def test_non_openai_url_with_named_key(
        self, mock_input: MagicMock, mock_root: MagicMock,
        project_root: Path, state_and_base: tuple[Path, Path], persisted: bool,
    ) -> None:
        """Other hosts accept a named key, reusing its persisted value when present."""
        mock_root.return_value = project_root
        state_dir, base_dir = state_and_base
        env_path = state_dir / ".env"
        if persisted:
            env_path.write_text("VOICE_API_KEY=saved-key\n")
        mock_input.side_effect = [
            "y", "y", "http://localhost:8000/v1", "VOICE_API_KEY", "", "", "",
        ]

        with patch(
            "faffmonkey.cli.setup_voice.getpass.getpass", return_value="entered-key",
        ) as hidden:
            run_setup_voice(state_dir, base_dir=base_dir)

        if persisted:
            hidden.assert_not_called()
            assert env_path.read_text() == "VOICE_API_KEY=saved-key\n"
        else:
            hidden.assert_called_once_with("API key (VOICE_API_KEY): ")
        assert read_compose_env(env_path, "VOICE_API_KEY") == (
            "saved-key" if persisted else "entered-key"
        )
        config = json.loads((state_dir / "config.json").read_text())
        assert config["voice"]["api_key_env"] == "VOICE_API_KEY"

    def test_transcription_only(
        self, mock_input: MagicMock, mock_root: MagicMock,
        project_root: Path, state_and_base: tuple[Path, Path], monkeypatch,
    ) -> None:
        mock_root.return_value = project_root
        state_dir, base_dir = state_and_base
        (state_dir / ".env").write_text("OPENAI_API_KEY=already-set\n")
        mock_input.side_effect = [
            "y", "n", "https://api.openai.com/v1", "OPENAI_API_KEY", "whisper-1",
        ]

        run_setup_voice(state_dir, base_dir=base_dir)

        ext_dir = base_dir / "extensions"
        assert (ext_dir / "transcriber_openai.py").exists()
        assert not (ext_dir / "synthesiser_openai.py").exists()
        config = json.loads((state_dir / "config.json").read_text())
        assert config["voice"]["transcriber"] == "openai"
        assert "synthesiser" not in config["voice"]

    def test_both_disabled_does_nothing(
        self, mock_input: MagicMock, mock_root: MagicMock,
        project_root: Path, state_and_base: tuple[Path, Path],
    ) -> None:
        mock_root.return_value = project_root
        state_dir, base_dir = state_and_base
        mock_input.side_effect = ["n", "n"]

        run_setup_voice(state_dir, base_dir=base_dir)

        assert not (base_dir / "extensions").exists()
        config = json.loads((state_dir / "config.json").read_text())
        assert "voice" not in config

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

    def test_invalid_base_url_exits(
        self, mock_input: MagicMock, mock_root: MagicMock,
        project_root: Path, state_and_base: tuple[Path, Path], monkeypatch,
    ) -> None:
        mock_root.return_value = project_root
        state_dir, base_dir = state_and_base
        (state_dir / ".env").write_text("OPENAI_API_KEY=already-set\n")
        mock_input.side_effect = [
            "y", "y", "http://not-local.example.com/v1",
        ]

        with pytest.raises(SystemExit):
            run_setup_voice(state_dir, base_dir=base_dir)
