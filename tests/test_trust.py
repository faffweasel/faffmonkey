from unittest.mock import patch

import pytest

from faffmonkey.runtime.trust import read_and_check_trust


class TestWorkspaceContainment:
    @pytest.mark.parametrize("filepath,outside_directory", [
        ("../state/canary.txt", "state"),
        ("subdir/../../canary.txt", "."),
        ("../workspace-other/canary.txt", "workspace-other"),
    ], ids=["parent", "deep-parent", "sibling-prefix"])
    def test_traversal_rejected_by_read_and_check_trust(self, tmp_path, filepath, outside_directory):
        """Existing files outside the workspace stay unreadable, including prefix siblings."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        outside = tmp_path / outside_directory
        outside.mkdir(exist_ok=True)
        (outside / "canary.txt").write_text("outside canary")

        assert read_and_check_trust(filepath, workspace) is None


class TestSymlinkBypassPrevented:
    @pytest.mark.parametrize("filename", ["SOUL.md", "USER.md"])
    def test_read_and_check_trust_symlink_identity_untrusted(self, tmp_path, filename):
        """An identity symlink can return its target content but cannot grant it trust."""
        workspace = tmp_path / "workspace"
        subdir = workspace / "subdir"
        subdir.mkdir(parents=True)
        (subdir / "data.md").write_text("linked content")
        (workspace / filename).symlink_to(subdir / "data.md")

        result = read_and_check_trust(filename, workspace)
        assert result.content == "linked content"
        assert result.trusted is False


class TestCaseSensitiveAlwaysTrusted:
    def test_case_mismatch_read_and_check_trust_untrusted(self, tmp_path):
        """A readable identity file needs an exact directory-entry spelling to carry trust."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        (workspace / "SOUL.md").write_text("case-aliased soul")

        # Model a case-insensitive lookup while the directory reports its actual spelling.
        with patch("faffmonkey.runtime.trust.os.listdir", return_value=["soul.md"]):
            result = read_and_check_trust("SOUL.md", workspace)

        assert result.content == "case-aliased soul"
        assert result.trusted is False

    def test_exact_case_still_trusted(self, tmp_path):
        """A regular identity file with its exact spelling preserves content and trust."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        (workspace / "SOUL.md").write_text("real soul")

        result = read_and_check_trust("SOUL.md", workspace)
        assert result.content == "real soul"
        assert result.trusted is True

    def test_missing_file_returns_no_content(self, tmp_path):
        """A nonexistent identity file supplies neither content nor trust."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()

        assert read_and_check_trust("SOUL.md", workspace) is None
