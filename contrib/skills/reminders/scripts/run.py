"""Cron entry point: session "none" jobs invoke the skill's run action.
Delegates to remind.py check."""
from remind import cmd_check

raise SystemExit(cmd_check())
