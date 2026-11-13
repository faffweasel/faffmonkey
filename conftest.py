import sys
from pathlib import Path

import pytest

_root = Path(__file__).parent
sys.path.insert(0, str(_root / "src"))
sys.path.insert(0, str(_root))


@pytest.fixture(autouse=True)
def _isolated_import_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test sees another test's import roots. Wiring appends a workspace
    to sys.path and never removes it, which is right for one process with
    one workspace, but a test suite runs many workspaces in one process."""
    monkeypatch.setattr(sys, "path", list(sys.path))
