import json
import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from faffmonkey.cli.setup_search import run_setup_search
from faffmonkey.config import read_compose_env


@pytest.fixture
def project_root(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    contrib = root / "contrib"
    contrib.mkdir()
    (contrib / "search_provider_brave.py").write_text("# brave stub")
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
    """Search prompts and persists a key unless the env file already supplies one."""
    state_dir, base_dir = state_and_base
    env_path = state_dir / ".env"
    contents = "EXISTING_API_KEY=keep\n"
    if file_value is not None:
        contents += f"BRAVE_API_KEY={file_value}\n"
    env_path.write_text(contents)
    monkeypatch.delenv("BRAVE_API_KEY", raising=False)
    if process_value is not None:
        monkeypatch.setenv("BRAVE_API_KEY", process_value)
    saved_key = file_value == "abc"

    with patch(
        "faffmonkey.cli.setup_provider._find_project_root", return_value=project_root,
    ), patch(
        "faffmonkey.cli.setup_search._read_input", side_effect=["1", "entered-key"],
    ) as read_input:
        run_setup_search(state_dir, base_dir=base_dir)

    prompts = [call.args[0] for call in read_input.call_args_list]
    if saved_key:
        assert prompts == ["Provider number"]
        assert env_path.read_text() == contents
    else:
        assert prompts == ["Provider number", "API key (BRAVE_API_KEY)"]
    assert read_compose_env(env_path, "BRAVE_API_KEY") == ("abc" if saved_key else "entered-key")
    assert read_compose_env(env_path, "EXISTING_API_KEY") == "keep"
    config = json.loads((state_dir / "config.json").read_text())
    assert config["search"]["api_key_env"] == "BRAVE_API_KEY"


def test_wizard_accepts_equals_in_key(
    state_and_base: tuple[Path, Path], project_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Search setup persists keys containing equals without rejecting them."""
    state_dir, base_dir = state_and_base
    monkeypatch.delenv("BRAVE_API_KEY", raising=False)
    with patch(
        "faffmonkey.cli.setup_provider._find_project_root", return_value=project_root,
    ), patch(
        "faffmonkey.cli.setup_search._read_input", side_effect=["1", "abc123=="],
    ):
        run_setup_search(state_dir, base_dir=base_dir)

    assert read_compose_env(state_dir / ".env", "BRAVE_API_KEY") == "abc123=="
    config = json.loads((state_dir / "config.json").read_text())
    assert config["search"]["provider"] == "brave"


class TestExtensionsDirUsesBaseDir:
    @patch("faffmonkey.cli.setup_provider._find_project_root")
    @patch("faffmonkey.cli.setup_search._read_input")
    def test_extensions_dir_derived_from_base_dir(
        self,
        mock_input: MagicMock,
        mock_root: MagicMock,
        project_root: Path,
        tmp_path: Path,
    ) -> None:
        mock_root.return_value = project_root

        base_dir = tmp_path / "deploy"
        base_dir.mkdir()
        state_dir = base_dir / "state"
        state_dir.mkdir()
        (state_dir / "config.json").write_text(json.dumps({"timezone": "UTC"}))

        mock_input.side_effect = ["1", "brave-api-key-123"]
        os.environ.pop("BRAVE_API_KEY", None)

        run_setup_search(state_dir, base_dir=base_dir)

        ext_dir = base_dir / "extensions"
        assert ext_dir.is_dir()
        assert (ext_dir / "search_provider_brave.py").exists()
        assert not (project_root / "extensions").exists()

    @patch("faffmonkey.cli.setup_provider._find_project_root")
    @patch("faffmonkey.cli.setup_search._read_input")
    def test_default_base_dir_is_state_parent(
        self,
        mock_input: MagicMock,
        mock_root: MagicMock,
        project_root: Path,
        state_and_base: tuple[Path, Path],
    ) -> None:
        state_dir, base_dir = state_and_base
        mock_root.return_value = project_root
        mock_input.side_effect = ["1", "brave-api-key-123"]
        os.environ.pop("BRAVE_API_KEY", None)

        run_setup_search(state_dir)

        ext_dir = base_dir / "extensions"
        assert ext_dir.is_dir()
        assert (ext_dir / "search_provider_brave.py").exists()


