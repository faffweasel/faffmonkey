import os
import socket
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

        assert list(backups_dir.iterdir()) == tarballs
        assert stat.S_IMODE(backups_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(tarballs[0].stat().st_mode) == 0o600
        with tarfile.open(tarballs[0], "r:gz") as tar:
            assert tar.extractfile("state/config.json").read() == b'{"test": true}'

    def test_includes_sqlite_backup(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "config.json").write_text("{}")

        db_path = state_dir / "sessions.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute("CREATE TABLE test_data (id INTEGER, value TEXT)")
        conn.execute("INSERT INTO test_data VALUES (1, 'hello')")
        conn.commit()
        conn.execute("UPDATE test_data SET value = 'pending' WHERE id = 1")

        try:
            assert (state_dir / "sessions.db-journal").is_file()
            assert run_backup(tmp_path) == 0

            tarballs = list((tmp_path / "backups").glob("*.tar.gz"))
            assert len(tarballs) == 1
            with tarfile.open(tarballs[0], "r:gz") as tar:
                assert "state/sessions.db-journal" not in tar.getnames()
                tar.extractall(tmp_path / "extract", filter="data")

            restored = sqlite3.connect(tmp_path / "extract" / "state" / "sessions.db")
            try:
                assert restored.execute("SELECT * FROM test_data").fetchall() == [(1, "hello")]
                assert restored.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            finally:
                restored.close()
        finally:
            conn.close()

    def test_no_state_dir(self, tmp_path, capsys):
        result = run_backup(tmp_path)
        assert result == 1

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
                dirs_created.append((self, stat.S_IMODE(self.stat().st_mode)))

        with patch.object(Path, "mkdir", capturing_mkdir):
            tar_path = snapshot_data(tmp_path, tmp_path / "backups", prefix=prefix)

        assert dirs_created, "staging dir mkdir was not captured"
        staging, mode = dirs_created[0]
        assert mode == 0o700
        assert staging.name == tar_path.name.removesuffix(".tar.gz")
        assert staging.name.startswith(prefix)


@pytest.mark.parametrize(
    ("link_name", "target_name"),
    [
        pytest.param("workspace/notes/deep/x", "host-only/secret.txt", id="workspace-file"),
        pytest.param("workspace/notes/deep/x", "host-only", id="workspace-directory"),
        pytest.param("state/logs/deep/x", "host-only/secret.txt", id="state-file"),
        pytest.param("extensions/package/deep/x", "host-only/secret.txt", id="extensions-file"),
        pytest.param("workspace/notes/deep/x", "host-only/missing", id="workspace-dangling"),
        pytest.param("workspace/notes/deep/x", "data/workspace/notes/deep", id="workspace-loop"),
    ],
)
def test_snapshot_skips_symlinks_and_restores(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], link_name: str, target_name: str,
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
    link.symlink_to(tmp_path / target_name)

    tar_path = snapshot_data(root, root / "backups")

    with tarfile.open(tar_path, "r:gz") as tar:
        members = tar.getmembers()
        assert all(member.isfile() or member.isdir() for member in members)
        assert not any(
            member.name == link_name or member.name.startswith(f"{link_name}/")
            for member in members
        )
        assert regular.relative_to(root).as_posix() in tar.getnames()
        assert "state/config.json" in tar.getnames()
        files = [member for member in members if member.isfile()]
        assert files
        for member in files:
            with tar.extractfile(member) as content:
                assert marker not in content.read()
    assert f"  skipped symlink: {link_name}" in capsys.readouterr().out.splitlines()

    assert run_restore(root, tar_path.name) == 0
    assert regular.read_text() == "inside the data root"
    assert not link.exists() and not link.is_symlink()
    assert secret.read_bytes() == marker


def test_snapshot_skips_special_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Snapshots preserve regular files and report omitted sockets and named pipes."""
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "config.json").write_text("{}")
    (tmp_path / "workspace").mkdir()
    (tmp_path / "workspace" / "regular.txt").write_text("workspace content")
    sockets = ("state/cli.sock", "state/logs/deep/cli.sock", "workspace/notes/deep/cli.sock")
    pipes = ("state/pipe", "extensions/package/deep/pipe")

    # Relative bind paths fit AF_UNIX limits even under a long pytest basetemp.
    monkeypatch.chdir(tmp_path)
    for name in sockets:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(name)
    for name in pipes:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        os.mkfifo(tmp_path / name)

    tar_path = snapshot_data(tmp_path, tmp_path / "backups")

    with tarfile.open(tar_path, "r:gz") as tar:
        assert tar.extractfile("state/config.json").read() == b"{}"
        assert tar.extractfile("workspace/regular.txt").read() == b"workspace content"
        assert set(tar.getnames()).isdisjoint(sockets + pipes)
        assert all(member.isfile() or member.isdir() for member in tar.getmembers())
    output = capsys.readouterr().out.splitlines()
    for name in sockets + pipes:
        assert f"  skipped special file: {name}" in output


def test_failed_snapshot_removes_staging_directory(tmp_path: Path) -> None:
    """An archive-write failure propagates and leaves nothing in backups/."""
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "config.json").write_text("{}")
    backups_dir = tmp_path / "backups"
    error = OSError("snapshot archive write failed")

    with patch("faffmonkey.cli.backup.tarfile.open", side_effect=error):
        with pytest.raises(OSError) as exc:
            snapshot_data(tmp_path, backups_dir)

    assert exc.value is error
    assert list(backups_dir.iterdir()) == []


@pytest.mark.parametrize(("directory", "included"), [
    ("state/logs", True), ("workspace/notes", False), ("extensions/package", False),
])
def test_snapshot_preserves_cache_exclusions(tmp_path: Path, directory: str, included: bool) -> None:
    """Only workspace and extension bytecode caches are excluded from snapshots."""
    (tmp_path / "state").mkdir()
    cache = tmp_path / directory / "__pycache__" / "module.pyc"
    cache.parent.mkdir(parents=True)
    cache.write_bytes(b"bytecode")

    tar_path = snapshot_data(tmp_path, tmp_path / "backups")

    with tarfile.open(tar_path, "r:gz") as tar:
        assert (cache.relative_to(tmp_path).as_posix() in tar.getnames()) is included


class TestUnownedBackupsDir:
    """A backups/ mount that Docker created as root makes os.chmod fail;
    that has to surface as a message, not a traceback."""

    def test_explains_ownership_and_the_fix(self, tmp_path):
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()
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

        with patch("faffmonkey.cli.backup.datetime") as clock:
            clock.now.side_effect = [
                datetime(2026, 5, 14, 12, 0, 0, 1, tzinfo=timezone.utc),
                datetime(2026, 5, 14, 12, 0, 0, 2, tzinfo=timezone.utc),
            ]
            first = snapshot_data(tmp_path, backups_dir)
            (state_dir / "config.json").write_text('{"second": true}')
            second = snapshot_data(tmp_path, backups_dir)

        assert set(backups_dir.iterdir()) == {first, second}
        with tarfile.open(first, "r:gz") as tar:
            assert tar.extractfile("state/config.json").read() == b"{}"
        with tarfile.open(second, "r:gz") as tar:
            assert tar.extractfile("state/config.json").read() == b'{"second": true}'


class TestRestore:
    """Restore replaces current data with the snapshot and preserves safety copies."""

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
        """Workspace, extensions and extra requirements return to their saved state."""
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "config.json").write_text("{}")
        workspace = tmp_path / "workspace"
        (workspace / "memory").mkdir(parents=True)
        (workspace / "memory" / "note.md").write_text("irreplaceable")
        (tmp_path / "extensions").mkdir()
        extension = tmp_path / "extensions" / "channel_x.py"
        extension.write_text("# saved extension\n")
        (tmp_path / "requirements.extra.txt").write_text("somepkg==1\n")
        name = self._snapshot(tmp_path)

        extension.write_text("# changed extension\n")
        (tmp_path / "extensions" / "stray.py").write_text("# extra\n")
        (workspace / "memory" / "note.md").unlink()
        (workspace / "stray.md").write_text("post-snapshot file")
        (tmp_path / "requirements.extra.txt").unlink()

        assert run_restore(tmp_path, name, force=True) == 0

        assert (workspace / "memory" / "note.md").read_text() == "irreplaceable"
        assert not (workspace / "stray.md").exists()
        assert extension.read_text() == "# saved extension\n"
        assert not (tmp_path / "extensions" / "stray.py").exists()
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

    @pytest.mark.parametrize(("member_name", "member_type"), [
        pytest.param("../escaped.json", tarfile.REGTYPE, id="path-traversal"),
        pytest.param("state/pipe", tarfile.FIFOTYPE, id="fifo"),
    ])
    def test_a_rejected_archive_leaves_state_alone(self, tmp_path, capsys, member_name, member_type):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "config.json").write_text('{"keep": true}')
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()

        hostile = backups_dir / "hostile.tar.gz"
        with tarfile.open(hostile, "w:gz") as tar:
            member = tarfile.TarInfo(member_name)
            member.type = member_type
            tar.addfile(member)

        assert run_restore(tmp_path, "hostile.tar.gz", force=True) == 1
        # The clear must not run before the archive is known good.
        assert (state_dir / "config.json").read_text() == '{"keep": true}'
        assert {entry.name for entry in tmp_path.iterdir()} == {"backups", "state"}
        assert {entry.name for entry in state_dir.iterdir()} == {"config.json"}

    @pytest.mark.parametrize("member_name", ["not-a-data-dir/file.txt", "state/../backups/x"])
    def test_unexpected_top_level_member_rejected(self, tmp_path, capsys, member_name):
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
            tar.add(payload, arcname=member_name)

        assert run_restore(tmp_path, "odd.tar.gz", force=True) == 1
        assert f"  refusing unexpected member: {member_name}" in capsys.readouterr().out.splitlines()
        assert (state_dir / "config.json").read_text() == '{"keep": true}'
        assert list(backups_dir.iterdir()) == [odd]
