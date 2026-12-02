import fcntl
import json
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

from faffmonkey.config import load_config
from faffmonkey.runtime.redaction import redact
from faffmonkey.runtime.scheduler import recent_cron_runs, render_timestamp


@dataclass
class ChannelState:
    state: str
    since: str = ""
    error: str = ""

    def detail(self, timezone: ZoneInfo) -> str:
        if self.state == "starting":
            return "starting"
        if self.state == "not loaded":
            return f"not loaded: {redact(self.error)}"
        text = f"{self.state} since {render_timestamp(self.since, timezone)}"
        if self.state == "down":
            text += ", retrying"
            if self.error:
                text += f": {redact(self.error)}"
        return text


def read_channel_state(state_dir: Path) -> dict[str, ChannelState] | None:
    """Read only the state owned by the process holding this data root's lock."""
    try:
        with (state_dir / "run.lock").open() as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                run_id = lock.read()
                raw = json.loads((state_dir / "run-channels.json").read_text())
                if not run_id or raw["run_id"] != run_id:
                    return None
                channels = raw["channels"]
                if not isinstance(channels, dict):
                    return None
                result = {}
                for name, entry in channels.items():
                    state, since, error = entry["state"], entry["since"], entry["error"]
                    if (
                        state not in ("starting", "up", "down", "not loaded")
                        or not isinstance(since, str) or not isinstance(error, str)
                    ):
                        return None
                    result[name] = ChannelState(state, since, error)
                return result
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def run_status(state_dir: Path, workspace_dir: Path) -> None:
    config_path = state_dir / "config.json"
    if not config_path.exists():
        print('No config found. Run "faff init" to get started.')
        return

    config = load_config(config_path)

    print("faffmonkey status\n")

    print("Model config:")
    for slot, mc in config.models.items():
        print(f"  {slot}: {mc.provider} ({mc.model})")
    print()

    channels = read_channel_state(state_dir)
    if channels is None:
        print("Channels: faff run is not running")
    elif not channels:
        print("Channels: none loaded")
    else:
        print("Channels:")
        for name, channel in channels.items():
            print(f"  {name}: {channel.detail(config.timezone)}")
    print()

    # Clean heartbeat ticks are not logged, so the log's last row is the
    # last wake; the tick itself is the scheduler's last-fire time.
    try:
        cron_state = json.loads((state_dir / "cron-state.json").read_text())
        last_tick = cron_state.get("jobs", {}).get("heartbeat", {}).get("last_fire")
    except (json.JSONDecodeError, OSError, AttributeError):
        last_tick = None
    if isinstance(last_tick, str):
        print(f"Last heartbeat tick: {render_timestamp(last_tick, config.timezone)}")
    else:
        print("Last heartbeat tick: none")
    heartbeat_log = state_dir / "logs" / "cron" / "heartbeat.jsonl"
    if heartbeat_log.exists():
        try:
            lines = heartbeat_log.read_text().strip().split("\n")
            if lines and lines[-1]:
                last = json.loads(lines[-1])
                ts = last.get("timestamp", "unknown")
                status = last.get("status", "unknown")
                print(f"Last heartbeat wake: {render_timestamp(ts, config.timezone)} [{redact(status)}]")
            else:
                print("Last heartbeat wake: none")
        except (json.JSONDecodeError, OSError):
            print("Last heartbeat wake: (error reading log)")
    else:
        print("Last heartbeat wake: none")
    print()

    runs = recent_cron_runs(state_dir, limit=10)
    if runs:
        print("Last 10 cron runs:")
        for run in runs:
            ts = render_timestamp(run.timestamp, config.timezone)
            print(f"  {ts}  {run.job_id:20s}  {redact(run.status)}  {run.duration_ms}ms")
    else:
        print("No cron runs recorded.")
