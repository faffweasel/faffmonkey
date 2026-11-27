import json
import os
import sys
from pathlib import Path

from _queue import sorted_pending


def main() -> None:
    skill_data_env = os.environ.get("SKILL_DATA", "")
    if not skill_data_env:
        print("error: SKILL_DATA not set", file=sys.stderr)
        sys.exit(1)
    skill_data = Path(skill_data_env)
    queue_path = skill_data / "queue.json"

    if not queue_path.exists():
        print("No carry-over items.")
        return

    try:
        queue = json.loads(queue_path.read_text())
    except json.JSONDecodeError:
        print("No carry-over items.")
        return
    except OSError as error:
        print(f"error: cannot read {queue_path}: {error}", file=sys.stderr)
        sys.exit(1)

    pending = sorted_pending(queue)
    if not pending:
        print("No pending carry-over items.")
        return

    # Numbered, because `done` takes these numbers and there is nothing
    # else to address an item by.
    print(f"{len(pending)} pending item(s):")
    for number, item in enumerate(pending, 1):
        ts = item.get("timestamp", "unknown")
        msg = item.get("message", "")
        pri = item.get("priority", "normal")
        print(f"  {number}. [{pri}] [{ts}] {msg}")


if __name__ == "__main__":
    main()
