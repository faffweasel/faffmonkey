import json
from pathlib import Path
from unittest.mock import patch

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


@pytest.mark.parametrize("contents", ["EXISTING_API_KEY=keep\n", 'EXISTING_API_KEY=keep\nBRAVE_API_KEY=""\n'], ids=["missing", "blank"])
def test_wizard_uses_only_persisted_keys(state_and_base, project_root, monkeypatch, contents):
    """A process key cannot suppress saving a key for the next container start."""
    state_dir, base_dir = state_and_base
    env_path = state_dir / ".env"
    env_path.write_text(contents)
    monkeypatch.setenv("BRAVE_API_KEY", "process-only-key")
    with patch(
        "faffmonkey.cli.setup_provider._find_project_root", return_value=project_root,
    ), patch(
        "faffmonkey.cli.setup_search._read_input", side_effect=["1"],
    ) as read_input, patch("getpass.getpass", return_value="abc123==") as read_key:
        run_setup_search(state_dir)

    assert [call.args[0] for call in read_input.call_args_list] == ["Provider number"]
    read_key.assert_called_once_with("API key (BRAVE_API_KEY): ")
    assert env_path.read_text() == "EXISTING_API_KEY=keep\nBRAVE_API_KEY='abc123=='\n"
    assert read_compose_env(env_path, "BRAVE_API_KEY") == "abc123=="
    assert json.loads((state_dir / "config.json").read_text()) == {
        "timezone": "UTC",
        "search": {
            "provider": "brave", "module": "extensions.search_provider_brave.BraveSearchProvider",
            "api_key_env": "BRAVE_API_KEY",
        },
    }
    assert (base_dir / "extensions/search_provider_brave.py").read_text() == "# brave stub"
    assert not (project_root / "extensions").exists()


def test_wizard_keeps_persisted_key(state_and_base, project_root, monkeypatch):
    """The persisted key wins over a stale process value and needs no new prompt."""
    state_dir, base_dir = state_and_base
    contents = "# operator settings\nEXISTING_API_KEY=keep\nBRAVE_API_KEY=saved-key\n"
    env_path = state_dir / ".env"
    env_path.write_text(contents)
    monkeypatch.setenv("BRAVE_API_KEY", "stale-key")
    with patch(
        "faffmonkey.cli.setup_provider._find_project_root", return_value=project_root,
    ), patch(
        "faffmonkey.cli.setup_search._read_input", side_effect=["1"],
    ) as read_input, patch("getpass.getpass") as read_key:
        run_setup_search(state_dir)

    assert [call.args[0] for call in read_input.call_args_list] == ["Provider number"]
    read_key.assert_not_called()
    assert env_path.read_text() == contents
    assert (base_dir / "extensions/search_provider_brave.py").read_text() == "# brave stub"
    assert json.loads((state_dir / "config.json").read_text())["search"]["provider"] == "brave"
