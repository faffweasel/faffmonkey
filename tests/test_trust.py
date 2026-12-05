from unittest.mock import patch

import pytest

from faffmonkey.runtime.trust import read_and_check_trust


@pytest.mark.parametrize("filepath,outside_directory", [
    ("../state/canary.txt", "state"),
    ("subdir/../../canary.txt", "."),
    ("../workspace-other/canary.txt", "workspace-other"),
], ids=["parent", "deep-parent", "sibling-prefix"])
def test_traversal_rejected_by_read_and_check_trust(ws, filepath, outside_directory):
    """Existing files outside the workspace stay unreadable, including prefix siblings."""
    outside = ws.parent / outside_directory
    outside.mkdir(exist_ok=True)
    (outside / "canary.txt").write_text("outside canary")

    assert read_and_check_trust(filepath, ws) is None


@pytest.mark.parametrize("filename", ["SOUL.md", "USER.md"])
def test_read_and_check_trust_symlink_identity_untrusted(ws, filename):
    """An identity symlink can return its target content but cannot grant it trust."""
    subdir = ws / "subdir"
    subdir.mkdir(parents=True)
    (subdir / "data.md").write_text("linked content")
    (ws / filename).symlink_to(subdir / "data.md")

    result = read_and_check_trust(filename, ws)
    assert result.content == "linked content"
    assert result.trusted is False


def test_case_mismatch_read_and_check_trust_untrusted(ws):
    """A readable identity file needs an exact directory-entry spelling to carry trust."""
    (ws / "SOUL.md").write_text("case-aliased soul")

    # Model a case-insensitive lookup while the directory reports its actual spelling.
    with patch("faffmonkey.runtime.trust.os.listdir", return_value=["soul.md"]):
        result = read_and_check_trust("SOUL.md", ws)

    assert result.content == "case-aliased soul"
    assert result.trusted is False


def test_exact_case_still_trusted(ws):
    """A regular identity file with its exact spelling preserves content and trust."""
    (ws / "SOUL.md").write_text("real soul")

    result = read_and_check_trust("SOUL.md", ws)
    assert result.content == "real soul"
    assert result.trusted is True


def test_missing_file_returns_no_content(ws):
    """A nonexistent identity file supplies neither content nor trust."""
    assert read_and_check_trust("SOUL.md", ws) is None
