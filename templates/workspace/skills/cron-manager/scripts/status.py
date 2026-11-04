import json
import os
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from history import _display_tz, _render


@dataclass
class _Run:
    instant: datetime
    timestamp: str
    job_id: str
    status: str
    duration_ms: int
    error: str | None


def _read_runs(path: Path, tz: ZoneInfo) -> list[_Run]:
    runs = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict):
            continue
        stamp = entry.get("timestamp")
        status = entry.get("status")
        duration = entry.get("duration_ms", 0)
        error = entry.get("error")
        if (not isinstance(stamp, str) or not isinstance(status, str)
                or type(duration) is not int or duration < 0
                or (error is not None and not isinstance(error, str))):
            continue
        try:
            instant = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            if instant.tzinfo is None:
                instant = instant.replace(tzinfo=tz)
            instant = instant.astimezone(timezone.utc)
        except (ValueError, OverflowError):
            continue
        runs.append(_Run(instant, stamp, path.stem, status, duration, error))
    return runs


def _show_runs(log_dir: Path, tz: ZoneInfo) -> None:
    print("Last 10 cron runs:")
    try:
        paths = sorted(log_dir.iterdir())
    except OSError as error:
        print(f"  error: cannot read run log directory: {error}")
        return
    runs = []
    unreadable = False
    for path in paths:
        if path.suffix != ".jsonl":
            continue
        try:
            runs.extend(_read_runs(path, tz))
        except (OSError, UnicodeError) as error:
            print(f"  error: cannot read run log {path.name}: {error}")
            unreadable = True
    if not runs and not unreadable:
        print("  No runs recorded.")
    for run in sorted(runs, key=lambda run: run.instant, reverse=True)[:10]:
        suffix = f"  {run.error}" if run.error else ""
        print(f"  {_render(run.timestamp, tz)}  {run.job_id}  {run.status}  {run.duration_ms}ms{suffix}")


def _show_heartbeat(state_dir: Path, tz: ZoneInfo) -> None:
    print("Heartbeat:")
    try:
        state = json.loads((state_dir / "cron-state.json").read_text(encoding="utf-8"))
        tick = state.get("jobs", {}).get("heartbeat", {}).get("last_fire")
        if tick is not None and not isinstance(tick, str):
            raise ValueError("last_fire must be a timestamp string")
    except (OSError, ValueError, AttributeError) as error:
        print(f"  Last heartbeat tick: none (cannot read cron-state.json: {error})")
    else:
        print(f"  Last heartbeat tick: {_render(tick, tz) if tick else 'none'}")
    try:
        runs = _read_runs(state_dir / "logs" / "cron" / "heartbeat.jsonl", tz)
    except FileNotFoundError:
        runs = []
    except (OSError, UnicodeError) as error:
        print(f"  Last heartbeat logged run: cannot read heartbeat run log: {error}")
        return
    if runs:
        last = runs[-1]
        print(f"  Last heartbeat logged run: {_render(last.timestamp, tz)} [{last.status}]")
    else:
        print("  Last heartbeat logged run: none")


def _show_models(state_dir: Path) -> None:
    print("Model slots:")
    try:
        config = json.loads((state_dir / "config.json").read_text(encoding="utf-8"))
        models = config.get("models")
        if not isinstance(models, dict):
            raise ValueError("models must be an object")
        for entry in models.values():
            if (not isinstance(entry, dict)
                    or not isinstance(entry.get("provider"), str)
                    or not isinstance(entry.get("model"), str)):
                raise ValueError("each model slot must name a provider and model")
    except (OSError, ValueError, AttributeError) as error:
        print(f"  error: cannot read config.json: {error}")
        return
    for slot, entry in models.items():
        print(f"  {slot}: {entry['provider']} ({entry['model']})")


def main() -> None:
    workspace_env = os.environ.get("WORKSPACE", "")
    if not workspace_env:
        print("error: WORKSPACE not set", file=sys.stderr)
        sys.exit(1)
    if len(sys.argv) != 1:
        print("error: status takes no arguments", file=sys.stderr)
        sys.exit(1)
    state_dir = Path(workspace_env).parent / "state"
    tz = _display_tz()
    _show_runs(state_dir / "logs" / "cron", tz)
    print()
    _show_heartbeat(state_dir, tz)
    print()
    _show_models(state_dir)


if __name__ == "__main__":
    main()
