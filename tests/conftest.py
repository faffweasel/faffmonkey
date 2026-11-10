"""Fixtures shared across the test suite.

The project-root conftest.py handles sys.path; this one holds fixtures.
"""

import json
from pathlib import Path

import pytest


@pytest.fixture
def ws(tmp_path):
    """An empty workspace directory under tmp_path."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    return workspace


@pytest.fixture
def state_and_base(tmp_path: Path) -> tuple[Path, Path]:
    base_dir = tmp_path / "base"
    base_dir.mkdir()
    state_dir = base_dir / "state"
    state_dir.mkdir()
    (state_dir / "config.json").write_text(json.dumps({"timezone": "UTC"}))
    return state_dir, base_dir
