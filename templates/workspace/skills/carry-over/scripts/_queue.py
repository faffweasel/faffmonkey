"""Priority order, pending-item sorting and locked updates for queue.json.

The runtime reads this same file under an fcntl lock during bootstrap
(runtime/bootstrap.py, _locked_queue), so a bootstrap and an add cannot
lose each other's write.
"""

import fcntl
import json
import os
import sys
from contextlib import contextmanager
from pathlib import Path

PRIORITY_ORDER = {"urgent": 0, "normal": 1, "curious": 2, "simmering": 3}


def sorted_pending(queue: list[dict]) -> list[dict]:
    """Return pending items by priority then timestamp, preserving ties."""
    pending = [item for item in queue if item.get("status") == "pending"]
    pending.sort(
        key=lambda x: (
            PRIORITY_ORDER.get(x.get("priority", "normal"), PRIORITY_ORDER["normal"]),
            x.get("timestamp", ""),
        )
    )
    return pending


@contextmanager
def locked_queue(queue_path: Path):
    """Yield the queue list, then a writer callback, under an exclusive lock.

    Yields (queue, write) where write(new_queue) persists atomically.
    The queue is [] when the file is missing or contains invalid JSON.
    A read error stops the script before any queue update.
    """
    lock_path = queue_path.with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        queue: list[dict] = []
        if queue_path.exists():
            try:
                loaded = json.loads(queue_path.read_text())
                if isinstance(loaded, list):
                    queue = [i for i in loaded if isinstance(i, dict)]
            except json.JSONDecodeError:
                queue = []
            except OSError as error:
                print(f"error: cannot read {queue_path}: {error}", file=sys.stderr)
                sys.exit(1)

        def write(new_queue: list[dict]) -> None:
            queue_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = queue_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(new_queue, indent=2) + "\n")
            os.replace(tmp, queue_path)

        yield queue, write
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)
