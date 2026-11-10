"""Cron entry point: session "none" jobs invoke the skill's run action.
Delegates to remind.py check."""
import subprocess
import sys
from pathlib import Path

result = subprocess.run(
    [sys.executable, Path(__file__).parent / "remind.py", "check"],
    capture_output=True, text=True, timeout=60,
)
sys.stdout.write(result.stdout)
sys.stderr.write(result.stderr)
raise SystemExit(result.returncode)
