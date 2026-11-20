"""Read workspace files and check identity-file symlinks and exact names."""

import logging
import os
import posixpath
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)


def _exact_name_exists(directory: Path, name: str) -> bool:
    """Check that a file with exactly this name (case-sensitive) exists."""
    try:
        return name in os.listdir(directory)
    except OSError:
        return False

ALWAYS_TRUSTED = frozenset({
    "SOUL.md",
    "IDENTITY.md",
    "USER.md",
    "AGENTS.md",
    "HEARTBEAT.md",
})


@dataclass
class TrustedRead:
    content: str
    trusted: bool


def read_and_check_trust(
    filepath: str,
    workspace: Path,
) -> TrustedRead | None:
    filepath = posixpath.normpath(filepath)
    full = (workspace / filepath).resolve()
    if not str(full).startswith(str(workspace.resolve()) + "/") and full != workspace.resolve():
        logger.warning("path escapes workspace: %s", filepath)
        return None
    if not full.exists():
        return None
    try:
        data = full.read_bytes()
    except OSError:
        return None
    content = data.decode("utf-8", errors="replace")
    if filepath in ALWAYS_TRUSTED:
        if (workspace / filepath).is_symlink():
            return TrustedRead(content=content, trusted=False)
        if not _exact_name_exists(workspace, filepath):
            logger.warning("case mismatch for always-trusted file: %s", filepath)
            return TrustedRead(content=content, trusted=False)
        return TrustedRead(content=content, trusted=True)
    return TrustedRead(content=content, trusted=False)
