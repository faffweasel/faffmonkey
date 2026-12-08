"""faff backup — safe SQLite backup + tar of the whole data root."""

import os
import shutil
import sqlite3
import tarfile
from datetime import datetime, timezone
from pathlib import Path

# Top-level members of a data-root snapshot. requirements.extra.txt rides
# along because setup wizards write it and the Docker build reads it.
_ROOT_DIRS = ("workspace", "state", "extensions")
_ROOT_FILES = ("requirements.extra.txt",)


def snapshot_data(root: Path, backups_dir: Path, prefix: str = "") -> Path:
    """Stage the data root (safe SQLite copy for sessions.db), tar with
    0o600 perms, and return the tarball path.

    Directory members are prefixed state/, workspace/ and extensions/;
    requirements.extra.txt is at the top level.
    """
    try:
        backups_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(backups_dir, 0o700)
    except PermissionError:
        # A bind mount whose host directory did not exist is created by
        # Docker as root; the quickstart mkdir must include backups/.
        raise SystemExit(
            f"cannot use {backups_dir}: permission denied.\n"
            "It is owned by another user, usually because Docker created "
            "the mount directory as root. On the host:\n"
            f"  sudo chown $(id -u):$(id -g) {backups_dir}"
        )

    # Microseconds keep two snapshots of the same kind taken in one second
    # from sharing a name.
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    snapshot_name = f"{prefix}{timestamp}"
    staging = backups_dir / snapshot_name
    tar_path = backups_dir / f"{snapshot_name}.tar.gz"
    tar_created = False

    def _ignore(directory: str, names: list[str]) -> set[str]:
        parent = Path(directory)
        skip_cache = parent.is_relative_to(root / "workspace") or parent.is_relative_to(root / "extensions")
        ignored = set()
        for name in names:
            item = parent / name
            if item.is_symlink():
                print(f"  skipped symlink: {item.relative_to(root)}")
                ignored.add(name)
            elif not (item.is_file() or item.is_dir()):
                print(f"  skipped special file: {item.relative_to(root)}")
                ignored.add(name)
            elif skip_cache and name == "__pycache__":
                ignored.add(name)
        return ignored

    staging.mkdir(mode=0o700)
    try:
        state_dir = root / "state"
        (staging / "state").mkdir(mode=0o700)
        db_path = state_dir / "sessions.db"
        if db_path.exists():
            src = sqlite3.connect(str(db_path))
            dest = sqlite3.connect(str(staging / "state" / "sessions.db"))
            try:
                src.backup(dest)
            finally:
                dest.close()
                src.close()
            print("  backed up: state/sessions.db")

        # state/backups is skipped: it holds rollover's memory backups, which
        # snapshots leave out. The root backups/ directory is outside the
        # snapshotted paths. sessions.db is superseded by the safe copy above;
        # its rollback journal is skipped so restore cannot roll its pages
        # into the snapshot and corrupt it.
        skip_names = {"backups", "sessions.db", "sessions.db-journal"}
        for item in sorted(state_dir.iterdir()):
            if item.is_symlink():
                print(f"  skipped symlink: {item.relative_to(root)}")
                continue
            if not (item.is_file() or item.is_dir()):
                print(f"  skipped special file: {item.relative_to(root)}")
                continue
            if item.name in skip_names:
                continue
            if item.is_dir():
                shutil.copytree(item, staging / "state" / item.name, ignore=_ignore)
            else:
                shutil.copy2(item, staging / "state" / item.name)
            print(f"  backed up: state/{item.name}")

        for name in ("workspace", "extensions"):
            src_dir = root / name
            if src_dir.is_symlink():
                print(f"  skipped symlink: {name}")
            elif src_dir.is_dir():
                shutil.copytree(
                    src_dir, staging / name,
                    ignore=_ignore,
                )
                print(f"  backed up: {name}/")
        for name in _ROOT_FILES:
            f = root / name
            if f.is_symlink():
                print(f"  skipped symlink: {name}")
            elif f.is_file():
                shutil.copy2(f, staging / name)
                print(f"  backed up: {name}")

        fd = os.open(str(tar_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        tar_created = True
        os.close(fd)
        with tarfile.open(tar_path, "w:gz") as tar:
            for item in sorted(staging.iterdir()):
                tar.add(item, arcname=item.name)

        shutil.rmtree(staging)
    except BaseException:
        if tar_created:
            tar_path.unlink(missing_ok=True)
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return tar_path


def run_backup(base: Path) -> int:
    state_dir = base / "state"
    # base/backups is outside everything a snapshot covers, so a snapshot
    # never contains its predecessors.
    backups_dir = base / "backups"

    if not state_dir.is_dir():
        print("No state/ directory found. Nothing to back up.")
        return 1

    tar_path = snapshot_data(base, backups_dir)
    print(f"\n  Backup: {tar_path}")
    print(f"  With the agent stopped, restore with: ./bin/faff restore {tar_path.name}")
    print("  Copy it off this machine; an on-disk backup dies with the disk.")
    return 0


def run_restore(base: Path, name: str, force: bool = False) -> int:
    """Restore a snapshot over the data root.

    The existing data is snapshotted first unless force is given, so a
    restore of the wrong tarball is itself recoverable.
    """
    state_dir = base / "state"
    backups_dir = base / "backups"
    tar_path = Path(name)
    if not tar_path.is_absolute():
        tar_path = backups_dir / name

    if not tar_path.is_file():
        print(f"Not found: {tar_path}")
        available = sorted(p.name for p in backups_dir.glob("*.tar.gz"))
        if available:
            print("\nAvailable snapshots:")
            for entry in available:
                print(f"  {entry}")
        return 1

    allowed_tops = _ROOT_DIRS + _ROOT_FILES
    with tarfile.open(tar_path, "r:gz") as tar:
        members = tar.getmembers()
        for member in members:
            # Never write outside the target. A tarball is untrusted input
            # even when the operator believes they made it.
            member_path = (base / member.name).resolve()
            if not member_path.is_relative_to(base.resolve()):
                print(f"  refusing path outside the restore target: {member.name}")
                return 1
            if member.issym() or member.islnk():
                print(f"  refusing link in archive: {member.name}")
                return 1
            if not (member.isfile() or member.isdir()):
                print(f"  refusing special file in archive: {member.name}")
                return 1
            relative_parts = member_path.relative_to(base.resolve()).parts
            if not relative_parts or relative_parts[0] not in allowed_tops:
                print(f"  refusing unexpected member: {member.name}")
                return 1

        if state_dir.is_dir() and not force:
            safety = snapshot_data(base, backups_dir, prefix="pre-restore-")
            print(f"  current data saved to: {safety.name}")

        # Only once the archive is known good. Clear first: extracting over
        # the existing tree is a merge, so anything absent from the tarball
        # (cron-state.json, say) would survive. backups/ holds snapshots;
        # state/backups/ holds rollover's memory backups. Both are preserved
        # and excluded from snapshots.
        def _clear_state_contents(d: Path) -> None:
            for entry in d.iterdir():
                if entry.name == "backups":
                    continue
                if entry.is_dir() and not entry.is_symlink():
                    shutil.rmtree(entry)
                else:
                    entry.unlink()

        base.mkdir(parents=True, exist_ok=True)
        for top in allowed_tops:
            p = base / top
            if p.name == "state":
                if p.is_dir() and not p.is_symlink():
                    _clear_state_contents(p)
            elif p.is_dir() and not p.is_symlink():
                shutil.rmtree(p)
            elif p.exists() or p.is_symlink():
                p.unlink()
        tar.extractall(base, filter="data")

    print(f"\n  Restored {tar_path.name} into {base}")
    print("  Run: faff doctor")
    return 0
