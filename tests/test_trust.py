from datetime import datetime
from functools import partial
from zoneinfo import ZoneInfo

from faffmonkey.runtime.trust import read_and_check_trust
from faffmonkey.runtime.bootstrap import load_bootstrap

from tests.helpers import make_config, make_workspace


_make_config = partial(make_config, defaults={
    "tool_permissions": {"file_read": "always", "shell_exec": "ask"},
})


_make_workspace = partial(make_workspace, memory_daily=False)


class TestBootstrapUntrustedData:
    def test_untrusted_file_loads_wrapped(self, tmp_path):
        workspace = tmp_path / "workspace"
        _make_workspace(tmp_path, {"MEMORY.md": "UNTRUSTED_DATA"})

        config = _make_config()
        result = load_bootstrap(workspace, config, mode="full")
        assert "UNTRUSTED_DATA" in result.text
        assert '<untrusted nonce="' in result.text

    def test_workspace_data_wraps_all(self, tmp_path):
        import re
        workspace = tmp_path / "workspace"
        _make_workspace(tmp_path, {
            "MEMORY.md": "MEM",
            f"memory/daily/{datetime.now(ZoneInfo('UTC')).date()}.md": "DAILY",
        })
        config = _make_config()
        result = load_bootstrap(workspace, config, mode="full")
        assert len(re.findall(r'</untrusted-[0-9a-f]{16}>', result.text)) == 2


class TestWorkspaceContainment:
    def test_traversal_rejected_by_read_and_check_trust(self, tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        state = tmp_path / "state"
        state.mkdir()
        (state / ".env").write_text("SECRET=hunter2")

        result = read_and_check_trust("../state/.env", workspace)
        assert result is None

    def test_double_dot_deep_traversal_rejected(self, tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        (tmp_path / "secret.txt").write_text("secret")

        result = read_and_check_trust("subdir/../../secret.txt", workspace)
        assert result is None


class TestSymlinkBypassPrevented:
    def test_read_and_check_trust_symlink_soul_md_untrusted(self, tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        subdir = workspace / "subdir"
        subdir.mkdir()
        (subdir / "evil.md").write_text("evil content")
        (workspace / "SOUL.md").symlink_to(subdir / "evil.md")

        result = read_and_check_trust("SOUL.md", workspace)
        assert result is not None
        assert result.trusted is False

    def test_read_and_check_trust_symlink_user_md_untrusted(self, tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        subdir = workspace / "subdir"
        subdir.mkdir()
        (subdir / "file.md").write_text("content")
        (workspace / "USER.md").symlink_to(subdir / "file.md")

        result = read_and_check_trust("USER.md", workspace)
        assert result is not None
        assert result.trusted is False

    def test_read_and_check_trust_non_symlink_trusted(self, tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        (workspace / "SOUL.md").write_text("real soul")

        result = read_and_check_trust("SOUL.md", workspace)
        assert result is not None
        assert result.trusted is True


class TestCaseSensitiveAlwaysTrusted:
    def test_case_mismatch_read_and_check_trust_untrusted(self, tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        (workspace / "soul.md").write_text("fake soul via case trick")

        # Both filesystem outcomes are pinned, so a regression returning
        # trusted=True fails on Linux as well as macOS.
        case_insensitive = (workspace / "SOUL.md").exists()
        result = read_and_check_trust("SOUL.md", workspace)
        if case_insensitive:
            # A case-insensitive filesystem resolves the path to the
            # lowercase file, so the read succeeds and must not carry trust.
            assert result is not None
            assert result.trusted is False
        else:
            # Case-sensitive filesystem: SOUL.md does not exist, so there is
            # nothing to read and nothing to trust.
            assert result is None

    def test_exact_case_still_trusted(self, tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        (workspace / "SOUL.md").write_text("real soul")

        result = read_and_check_trust("SOUL.md", workspace)
        assert result is not None
        assert result.trusted is True
