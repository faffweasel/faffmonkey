"""Record the morning greeting in skills-data/morning-routine/stamp.json.
The date and time use TZ; prepare.py and the heartbeat watchdog read it.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo


def main() -> None:
    workspace_env = os.environ.get("WORKSPACE", "")
    if not workspace_env:
        print("error: WORKSPACE must be set", file=sys.stderr)
        sys.exit(1)
    workspace = Path(workspace_env)
    tz = ZoneInfo(os.environ.get("TZ", "UTC"))
    now = datetime.now(tz)
    today = now.date().isoformat()
    stamp_path = workspace / "skills-data" / "morning-routine" / "stamp.json"
    try:
        stamp = json.loads(stamp_path.read_text())
    except (OSError, UnicodeError, json.JSONDecodeError):
        stamp = None
    if isinstance(stamp, dict) and isinstance(stamp.get("date"), str) and stamp["date"] == today:
        print("already stamped")
        return
    stamp_path.parent.mkdir(parents=True, exist_ok=True)
    stamp_path.write_text(json.dumps({"date": today, "at": now.strftime("%H:%M")}) + "\n")
    print(f"stamped: {today} {now.strftime('%H:%M')}")


if __name__ == "__main__":
    main()
