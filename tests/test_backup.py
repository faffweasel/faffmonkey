"""Tests for faff backup."""

import os
import sqlite3
import stat
import tarfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from faffmonkey.cli.backup import run_backup, run_restore, snapshot_data


class TestBackup:
    def test_creates_tarball(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "config.json").write_text('{"test": true}')

        with patch("faffmonkey.cli.backup.datetime") as clock:
            clock.now.return_value = datetime(2026, 5, 14, 12, 34, 56, 123456, tzinfo=timezone.utc)
            result = run_backup(tmp_path)
        assert result == 0

        backups_dir = tmp_path / "backups"
        tarballs = list(backups_dir.glob("*.tar.gz"))
        assert len(tarballs) == 1
        assert tarballs[0].name == "20260514T123456.123456Z.tar.gz"

        with tarfile.open(tarballs[0], "r:gz") as tar:
            names = tar.getnames()
            assert "state/config.json" in names

    def test_includes_sqlite_backup(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "config.json").write_text("{}")

        db_path = state_dir / "sessions.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute("CREATE TABLE test_data (id INTEGER, value TEXT)")
        conn.execute("INSERT INTO test_data VALUES (1, 'hello')")
        conn.commit()
        conn.close()

        result = run_backup(tmp_path)
        assert result == 0

        tarballs = list((tmp_path / "backups").glob("*.tar.gz"))
        with tarfile.open(tarballs[0], "r:gz") as tar:
            assert "state/sessions.db" in tar.getnames()
            tar.extractall(tmp_path / "extract")

        restored = sqlite3.connect(str(tmp_path / "extract" / "state" / "sessions.db"))
        row = restored.execute("SELECT value FROM test_data WHERE id = 1").fetchone()
        restored.close()
        assert row[0] == "hello"

    def test_covers_the_whole_data_root(self, tmp_path, capsys):
        """A backup of state/ alone restores config and history and none of
        the agent's memory."""
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "config.json").write_text("{}")
        workspace = tmp_path / "workspace"
        (workspace / "memory").mkdir(parents=True)
        (workspace / "memory" / "note.md").write_text("irreplaceable")
        (tmp_path / "extensions").mkdir()
        (tmp_path / "extensions" / "channel_x.py").write_text("# ext")
        (tmp_path / "requirements.extra.txt").write_text("somepkg==1\n")

        assert run_backup(tmp_path) == 0

        tarballs = list((tmp_path / "backups").glob("*.tar.gz"))
        with tarfile.open(tarballs[0], "r:gz") as tar:
            names = tar.getnames()
        assert "workspace/memory/note.md" in names
        assert "extensions/channel_x.py" in names
        assert "requirements.extra.txt" in names

    def test_no_state_dir(self, tmp_path, capsys):
        result = run_backup(tmp_path)
        assert result == 1

    def test_tarball_permissions(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "config.json").write_text("{}")

        run_backup(tmp_path)

        backups_dir = tmp_path / "backups"
        tarballs = list(backups_dir.glob("*.tar.gz"))
        assert len(tarballs) == 1
        mode = tarballs[0].stat().st_mode & 0o777
        assert mode == 0o600

        dir_mode = backups_dir.stat().st_mode & 0o777
        assert dir_mode == 0o700

    def test_tarball_created_with_0600_no_window(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "config.json").write_text("{}")

        original_open = tarfile.open
        permissions_during_write: list[int] = []

        def capturing_tarfile_open(name, mode="r", **kwargs):
            if mode == "w:gz" and name is not None:
                file_mode = stat.S_IMODE(os.stat(name).st_mode)
                permissions_during_write.append(file_mode)
            return original_open(name, mode, **kwargs)

        with patch("faffmonkey.cli.backup.tarfile.open", side_effect=capturing_tarfile_open):
            run_backup(tmp_path)

        assert permissions_during_write, "tarfile.open was not called"
        assert permissions_during_write[0] == 0o600

    @pytest.mark.parametrize("prefix", ["", "update-", "pre-restore-"])
    def test_staging_dir_created_with_0700(self, tmp_path, capsys, prefix):
        """Staging and tarball names share the caller's prefix and timestamp."""
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "config.json").write_text("{}")

        dirs_created: list[tuple[Path, int]] = []
        original_mkdir = Path.mkdir

        def capturing_mkdir(self, *args, **kwargs):
            original_mkdir(self, *args, **kwargs)
            backups_dir = tmp_path / "backups"
            if self.parent == backups_dir:
                dirs_created.append((self, kwargs.get("mode", None)))

        with patch.object(Path, "mkdir", capturing_mkdir):
            tar_path = snapshot_data(tmp_path, tmp_path / "backups", prefix=prefix)

        assert dirs_created, "staging dir mkdir was not captured"
        staging, mode = dirs_created[0]
        assert mode == 0o700
        assert staging.name == tar_path.name.removesuffix(".tar.gz")
        assert staging.name.startswith(prefix)

    def test_no_staging_dir_left(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "config.json").write_text("{}")

        run_backup(tmp_path)

        backups_dir = tmp_path / "backups"
        # only .tar.gz files, no staging directories
        entries = list(backups_dir.iterdir())
        for entry in entries:
            assert entry.suffix == ".gz"


@pytest.mark.parametrize(
    ("link_name", "target_kind"),
    [
        pytest.param("workspace/notes/deep/x", "file", id="workspace-file"),
        pytest.param("workspace/notes/deep/x", "directory", id="workspace-directory"),
        pytest.param("state/logs/deep/x", "file", id="state-file"),
        pytest.param("extensions/package/deep/x", "file", id="extensions-file"),
        pytest.param("workspace/notes/deep/x", "dangling", id="workspace-dangling"),
        pytest.param("workspace/notes/deep/x", "loop", id="workspace-loop"),
    ],
)
def test_snapshot_skips_symlinks_and_restores(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], link_name: str, target_kind: str,
) -> None:
    """Snapshots contain only files and directories inside the data root and restore."""
    root = tmp_path / "data"
    state_dir = root / "state"
    state_dir.mkdir(parents=True)
    (state_dir / "config.json").write_text("{}")
    outside = tmp_path / "host-only"
    outside.mkdir()
    secret = outside / "secret.txt"
    marker = b"host-only-secret-must-not-enter-snapshots"
    secret.write_bytes(marker)

    link = root / link_name
    link.parent.mkdir(parents=True)
    regular = link.with_name("regular.txt")
    regular.write_text("inside the data root")
    target = secret
    if target_kind == "directory":
        target = outside
    elif target_kind == "dangling":
        target = outside / "missing"
    elif target_kind == "loop":
        target = link.parent
    link.symlink_to(target, target_is_directory=target_kind in {"directory", "loop"})

    tar_path = snapshot_data(root, root / "backups")

    with tarfile.open(tar_path, "r:gz") as tar:
        members = tar.getmembers()
        assert all(member.isfile() or member.isdir() for member in members)
        assert not any(member.issym() or member.islnk() for member in members)
        assert not any(
            member.name == link_name or member.name.startswith(f"{link_name}/")
            for member in members
        )
        assert regular.relative_to(root).as_posix() in tar.getnames()
        assert "state/config.json" in tar.getnames()
        for member in members:
            if member.isfile():
                with tar.extractfile(member) as content:
                    assert marker not in content.read()
    assert f"  skipped symlink: {link_name}" in capsys.readouterr().out.splitlines()

    assert run_restore(root, tar_path.name) == 0
    assert regular.read_text() == "inside the data root"
    assert not link.exists() and not link.is_symlink()
    assert secret.read_bytes() == marker


@pytest.mark.parametrize("directory", ["state/logs", "workspace/notes", "extensions/package"])
def test_snapshot_preserves_cache_exclusions(tmp_path: Path, directory: str) -> None:
    """Only workspace and extension bytecode caches are excluded from snapshots."""
    (tmp_path / "state").mkdir()
    cache = tmp_path / directory / "__pycache__" / "module.pyc"
    cache.parent.mkdir(parents=True)
    cache.write_bytes(b"bytecode")

    tar_path = snapshot_data(tmp_path, tmp_path / "backups")

    with tarfile.open(tar_path, "r:gz") as tar:
        assert (cache.relative_to(tmp_path).as_posix() in tar.getnames()) == directory.startswith("state/")


class TestUnownedBackupsDir:
    """A backups/ mount that Docker created as root makes os.chmod fail;
    that has to surface as a message, not a traceback."""

    def test_explains_ownership_and_the_fix(self, tmp_path):
        import pytest
        if os.geteuid() == 0:
            pytest.skip("root ignores directory modes")
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir(mode=0o500)
        # A mode we can change is not the failure; make chmod itself fail
        # the way it does on a directory another user owns.
        with patch("faffmonkey.cli.backup.os.chmod", side_effect=PermissionError(1, "Operation not permitted")):
            with pytest.raises(SystemExit) as exc:
                snapshot_data(tmp_path, backups_dir)
        message = str(exc.value)
        assert "permission denied" in message
        assert "chown" in message and str(backups_dir) in message


class TestSnapshotCollision:
    """Two snapshots taken in the same second must not truncate each other."""

    def test_two_snapshots_in_quick_succession_both_survive(self, tmp_path):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "config.json").write_text("{}")
        backups_dir = tmp_path / "backups"

        first = snapshot_data(tmp_path, backups_dir)
        second = snapshot_data(tmp_path, backups_dir)

        assert first != second
        assert len(list(backups_dir.glob("*.tar.gz"))) == 2


class TestRestore:
    """A restore has to return the data root to the backed-up point in time.

    extractall over the existing tree would make it a merge: anything absent
    from the tarball survives, so a pre-cron backup leaves cron-state.json
    in place and the scheduler honours backoff for jobs the restored config
    does not contain.
    """

    def _snapshot(self, tmp_path) -> str:
        assert run_backup(tmp_path) == 0
        tarballs = list((tmp_path / "backups").glob("*.tar.gz"))
        assert len(tarballs) == 1
        return tarballs[0].name

    def test_files_absent_from_the_snapshot_do_not_survive(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "config.json").write_text('{"timezone": "UTC"}')
        name = self._snapshot(tmp_path)

        (state_dir / "cron-state.json").write_text('{"backoff": {}}')
        (state_dir / "logs").mkdir()
        (state_dir / "logs" / "cron.jsonl").write_text("{}\n")
        (state_dir / "config.json").write_text('{"timezone": "Asia/Bangkok"}')

        assert run_restore(tmp_path, name, force=True) == 0

        assert (state_dir / "config.json").read_text() == '{"timezone": "UTC"}'
        assert not (state_dir / "cron-state.json").exists()
        assert not (state_dir / "logs").exists()

    def test_workspace_round_trips(self, tmp_path, capsys):
        """Memory files are the irreplaceable loss, so the backup must
        contain them."""
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "config.json").write_text("{}")
        workspace = tmp_path / "workspace"
        (workspace / "memory").mkdir(parents=True)
        (workspace / "memory" / "note.md").write_text("irreplaceable")
        (tmp_path / "requirements.extra.txt").write_text("somepkg==1\n")
        name = self._snapshot(tmp_path)

        (workspace / "memory" / "note.md").unlink()
        (workspace / "stray.md").write_text("post-snapshot file")
        (tmp_path / "requirements.extra.txt").unlink()

        assert run_restore(tmp_path, name, force=True) == 0

        assert (workspace / "memory" / "note.md").read_text() == "irreplaceable"
        assert not (workspace / "stray.md").exists()
        assert (tmp_path / "requirements.extra.txt").read_text() == "somepkg==1\n"

    @pytest.mark.parametrize("prefix", ["", "update-", "pre-restore-"])
    def test_backups_dir_survives_the_clear(self, tmp_path, capsys, prefix):
        """Every snapshot kind restores by name and preserves a named safety copy."""
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "config.json").write_text("{}")
        name = self._snapshot(tmp_path)
        archive = tmp_path / "backups" / name
        name = f"{prefix}{name}"
        archive.rename(archive.with_name(name))
        (state_dir / "config.json").write_text('{"before_restore": true}')

        # Without force a safety snapshot is taken first, and it lands in
        # backups/. Clearing that would destroy the escape route.
        with patch("faffmonkey.cli.backup.datetime") as clock:
            clock.now.return_value = datetime(2026, 5, 14, 12, 34, 56, 123456, tzinfo=timezone.utc)
            assert run_restore(tmp_path, name) == 0
        assert (tmp_path / "backups" / name).is_file()
        assert len(list((tmp_path / "backups").glob("*.tar.gz"))) == 2
        assert (state_dir / "config.json").read_text() == "{}"
        safety = tmp_path / "backups" / "pre-restore-20260514T123456.123456Z.tar.gz"
        with tarfile.open(safety, "r:gz") as tar:
            assert tar.extractfile("state/config.json").read() == b'{"before_restore": true}'

    def test_missing_name_lists_all_snapshot_kinds(self, tmp_path, capsys):
        """Restore discovery includes managed snapshots and unprefixed backups."""
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()
        names = [
            f"{prefix}20260514T123456.123456Z.tar.gz"
            for prefix in ("", "update-", "pre-restore-")
        ]
        for name in names:
            (backups_dir / name).write_bytes(b"snapshot")

        assert run_restore(tmp_path, "missing.tar.gz") == 1

        output = capsys.readouterr().out
        assert "Available snapshots:" in output
        assert output.split("Available snapshots:\n", 1)[1].splitlines() == [
            f"  {name}" for name in sorted(names)
        ]

    def test_a_rejected_archive_leaves_state_alone(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "config.json").write_text('{"keep": true}')
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()

        hostile = backups_dir / "hostile.tar.gz"
        payload = tmp_path / "payload"
        payload.write_text("x")
        with tarfile.open(hostile, "w:gz") as tar:
            tar.add(payload, arcname="../escaped.json")

        assert run_restore(tmp_path, "hostile.tar.gz", force=True) == 1
        # The clear must not run before the archive is known good.
        assert (state_dir / "config.json").read_text() == '{"keep": true}'

    def test_unexpected_top_level_member_rejected(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "config.json").write_text('{"keep": true}')
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()

        odd = backups_dir / "odd.tar.gz"
        payload = tmp_path / "payload2"
        payload.write_text("x")
        with tarfile.open(odd, "w:gz") as tar:
            tar.add(payload, arcname="state/config.json")
            tar.add(payload, arcname="not-a-data-dir/file.txt")

        assert run_restore(tmp_path, "odd.tar.gz", force=True) == 1
        assert (state_dir / "config.json").read_text() == '{"keep": true}'


class TestLegacyRestore:
    """Old snapshots hold state/ contents at the top level. They must keep
    restoring, into state/, or every backup made before the data root
    existed is dead."""

    def test_state_only_tarball_restores_into_state(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "config.json").write_text('{"timezone": "Asia/Bangkok"}')
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()

        old_config = tmp_path / "old_config.json"
        old_config.write_text('{"timezone": "UTC"}')
        legacy = backups_dir / "legacy.tar.gz"
        with tarfile.open(legacy, "w:gz") as tar:
            tar.add(old_config, arcname="config.json")

        assert run_restore(tmp_path, "legacy.tar.gz", force=True) == 0
        assert (state_dir / "config.json").read_text() == '{"timezone": "UTC"}'

    def test_legacy_backups_location_still_searched(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "config.json").write_text("{}")
        legacy_dir = state_dir / "backups"
        legacy_dir.mkdir()

        old_config = tmp_path / "old_config.json"
        old_config.write_text('{"from": "legacy"}')
        with tarfile.open(legacy_dir / "old.tar.gz", "w:gz") as tar:
            tar.add(old_config, arcname="config.json")

        assert run_restore(tmp_path, "old.tar.gz", force=True) == 0
        assert (state_dir / "config.json").read_text() == '{"from": "legacy"}'
