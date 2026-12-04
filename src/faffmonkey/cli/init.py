import json
import logging
import os
import shutil
import stat
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import NoReturn
from zoneinfo import ZoneInfo, available_timezones

from faffmonkey.config import (
    DEFAULT_ROUTING,
    DEFAULT_TOOL_PERMISSIONS,
    CompactionConfig,
    write_json_object,
)
from faffmonkey.runtime.scheduler import LAST_CHANNEL

log = logging.getLogger(__name__)


_PROJECT_ROOT: Path | None = None


def _find_project_root() -> Path:
    global _PROJECT_ROOT
    if _PROJECT_ROOT is not None:
        return _PROJECT_ROOT
    current = Path(__file__).resolve().parent
    while current != current.parent:
        if (current / "pyproject.toml").exists():
            _PROJECT_ROOT = current
            return current
        current = current.parent
    raise RuntimeError("cannot locate project root (no pyproject.toml found)")

DIRS = [
    "workspace",
    "workspace/memory",
    "workspace/memory/daily",
    "workspace/skills",
    "workspace/skills-data",
    "workspace/shared",
    "workspace/shared/inbox",
    "workspace/config",
    "workspace/documents",
    "workspace/tmp",
    "state",
    "state/backups",
    "extensions",
    "backups",
]

# Built from config.py's own defaults so the file faff init writes cannot
# drift from what load_config fills in.
DEFAULT_CONFIG = {
    "timezone": "UTC",
    "models": {},
    "routing": dict(DEFAULT_ROUTING),
    "fallback_models": [],
    "channels": {},
    "compaction": asdict(CompactionConfig()),
    "tools": dict(DEFAULT_TOOL_PERMISSIONS),
}

# Every five minutes because a quiet tick costs nothing (no model call)
# and the wake has to be prompt enough to comment on a reminder that
# just went out.
HEARTBEAT_JOB = {
    "id": "heartbeat",
    "schedule": "*/5 9-21 * * *",
    "prompt": (
        "The heartbeat woke you because something needs a decision. Below are "
        "the triggers that woke you, the latest sensor readings, your standing "
        "instructions from HEARTBEAT.md, and what you have already sent "
        "recently. Decide whether the user should hear anything now. If so, "
        "write it plainly as one message. If not, respond with exactly NO_REPLY."
    ),
    "context": "heartbeat",
    "session": "agent",
    "model": "cheap",
    "deliver": {"mode": "announce", "channel": LAST_CHANNEL},
}

MORNING_JOB = {
    "id": "morning",
    "schedule": "5 7 * * *",
    "catch_up_minutes": 120,
    "require_reply": True,
    "prompt": "Invoke the morning-routine skill and follow its procedure.",
    "session": "agent",
    "model": "cheap",
    "deliver": {"mode": "announce", "channel": LAST_CHANNEL},
}

# The preconscious buffer decays only by a daily run of its decay script,
# so faff init creates the job. No LLM, no delivery: its product is the
# updated buffer. 06:01 keeps the buffer fresh for the 07:05 morning
# routine.
PRECONSCIOUS_DECAY_JOB = {
    "id": "preconscious-decay",
    "schedule": "1 6 * * *",
    "skill": "preconscious",
    "session": "none",
    "deliver": {"mode": "none"},
}

DEFAULT_JOBS = (HEARTBEAT_JOB, MORNING_JOB, PRECONSCIOUS_DECAY_JOB)


ENV_TEMPLATE = """\
# faffmonkey — API keys and secrets
# Uncomment and fill in the keys for your provider.

# OPENROUTER_API_KEY=sk-or-...
# VENICE_API_KEY=...
# OLLAMA_API_KEY=...
# TELEGRAM_BOT_TOKEN=...
"""

_AGENT_NAME_PLACEHOLDER = "<!-- Your agent's name -->"
_AGENT_ROLE_PLACEHOLDER = (
    '<!-- e.g. "research aide", "chief of staff", "coach", "companion" -->'
)
_USER_NAME_PLACEHOLDER = "<!-- Your name -->"
_MEMORY_SEED_PLACEHOLDER = (
    "<!-- Persistent facts: timezone, critical preferences, recurring context -->"
)


def _prompt_line(prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    try:
        value = input(f"  {prompt}{suffix}: ").strip()
    except EOFError:
        print()
        return default
    except KeyboardInterrupt:
        _abort()
    return value or default


def _confirm(
    question: str, *, indent: str = "", exit_on_eof_or_interrupt: bool = True,
) -> bool:
    while True:
        try:
            answer = input(f"{indent}{question} [Y/n] ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            if not exit_on_eof_or_interrupt:
                raise
            print()
            raise SystemExit(1)
        if answer in ("", "y", "yes"):
            return True
        if answer in ("n", "no"):
            return False
        print(f"{indent}Please answer y or n.")


def _abort() -> NoReturn:
    # Only EOF skips a question (non-interactive init); Ctrl-C exits, as
    # in the other setup wizards.
    print("\nAborted.")
    raise SystemExit(1)


def _render_template(src: Path, values: dict[str, str]) -> str:
    text = src.read_text()
    for placeholder, value in values.items():
        if value:
            text = text.replace(placeholder, value)
    return text


def _detect_timezone() -> str:
    try:
        local_tz = datetime.now(timezone.utc).astimezone().tzinfo
        if local_tz is not None:
            name = str(local_tz)
            ZoneInfo(name)
            return name
    except (KeyError, ValueError):
        pass

    try:
        link = Path("/etc/localtime")
        if link.is_symlink():
            target = str(link.resolve())
            idx = target.find("zoneinfo/")
            if idx != -1:
                name = target[idx + len("zoneinfo/"):]
                ZoneInfo(name)
                return name
    except (KeyError, ValueError, OSError):
        pass

    return "UTC"


def _existing_timezone(config_path: Path) -> str | None:
    try:
        existing = json.loads(config_path.read_text())
    except (json.JSONDecodeError, OSError):
        return None
    if not isinstance(existing, dict):
        return None
    tz = existing.get("timezone")
    if not isinstance(tz, str) or not tz:
        return None
    try:
        ZoneInfo(tz)
    except (KeyError, ValueError):
        return None
    return tz


def _prompt_timezone(current: str | None = None) -> str:
    # The configured timezone is the default on a re-run, not the machine
    # one: inside the container detection always yields UTC, and accepting
    # it would shift every cron schedule and dated memory file by the offset.
    # For the same reason a detected UTC is never offered.
    detected = current or _detect_timezone()
    try:
        if current or detected != "UTC":
            label = "Configured" if current else "Detected"
            print(f"\n  {label} timezone: {detected}")
            try:
                if _confirm(f"Use {detected}?", indent="  ", exit_on_eof_or_interrupt=False):
                    return detected
            except EOFError:
                print()
                return detected
        else:
            print("\n  The timezone could not be detected. Enter a city or zone name.")

        zones = sorted(available_timezones())
        full_names = {zone.casefold(): zone for zone in zones}
        cities = {zone: zone.rsplit("/", 1)[-1].casefold() for zone in zones}
        while True:
            text = input("  Enter city or zone name (e.g. London or Asia/Tokyo): ").strip()
            if not text:
                print("  Please enter a city or zone name.")
                continue
            full_name = full_names.get(text.casefold())
            if full_name is not None:
                return full_name

            query = text.replace(" ", "_").casefold()
            matches = [zone for zone, city in cities.items() if city == query]
            if not matches:
                matches = [zone for zone, city in cities.items() if query in city]
            if not matches:
                print(f"  No timezone is named after that city: {text!r}.")
                print("  Try a nearby large city, or run timedatectl on the host to see its timezone.")
            elif len(matches) == 1:
                if _confirm(f"Use {matches[0]}?", indent="  ", exit_on_eof_or_interrupt=False):
                    return matches[0]
            elif len(matches) <= 10:
                for number, zone in enumerate(matches, 1):
                    print(f"  {number}. {zone}")
                choice = input("  Choose a timezone number: ").strip()
                selections = {str(number): zone for number, zone in enumerate(matches, 1)}
                if choice in selections:
                    return selections[choice]
                print("  Please enter a listed number; try the city or zone name again.")
            else:
                print(f"  {len(matches)} timezones match. Please enter more of the name.")
    except EOFError:
        print()
        return "UTC"
    except KeyboardInterrupt:
        _abort()


def _parse_active_hours(text: str) -> tuple[int, int] | None:
    """Accepts '9-22', '09:00-22:00' and overnight ranges like '22-7'.

    Whole hours only: the range becomes the hour field of a cron schedule.
    """
    parts = text.replace(" ", "").split("-")
    if len(parts) != 2:
        return None
    hours: list[int] = []
    for part in parts:
        head, _sep, minutes = part.partition(":")
        if not head.isdigit() or minutes not in ("", "00"):
            return None
        hour = int(head)
        if hour > 23:
            return None
        hours.append(hour)
    if hours[0] == hours[1]:
        return None
    return (hours[0], hours[1])


def _prompt_active_hours() -> tuple[int, int]:
    start, end = 9, 22
    default = f"{start:02d}:00-{end:02d}:00"
    print("\n  The heartbeat may message you between these hours (local time).")
    while True:
        try:
            raw = input(f"  Active hours [{default}]: ").strip()
        except EOFError:
            print()
            return (start, end)
        except KeyboardInterrupt:
            _abort()
        if not raw:
            return (start, end)
        hours = _parse_active_hours(raw)
        if hours is not None:
            return hours
        print("  Enter a range like 9-22 or 22:00-07:00 (whole hours, 0-23).")


def _check_no_symlink_components(path: Path, root: Path) -> None:
    try:
        relative = path.relative_to(root)
    except ValueError:
        raise ValueError(f"{path} is not under {root}")
    current = root
    for part in relative.parts[:-1]:
        current = current / part
        if current.is_symlink():
            raise RuntimeError(f"refusing to proceed: {current} is a symlink")


def _write_if_missing(path: Path, content: str, *, root: Path | None = None) -> bool:
    if root is not None:
        _check_no_symlink_components(path, root)
    if path.is_symlink():
        log.warning("refusing to write through symlink: %s", path)
        return False
    if path.exists():
        print(f"  exists, skipping: {path}")
        return False
    try:
        path.write_text(content)
    except OSError as e:
        print(f"  note: cannot write {path} ({e.strerror}), skipping")
        return False
    print(f"  created: {path}")
    return True


def _copy_if_missing(src: Path, dst: Path, *, root: Path) -> bool:
    _check_no_symlink_components(dst, root)
    if src.is_symlink():
        log.warning("refusing to copy symlink source: %s", src)
        return False
    if dst.is_symlink():
        log.warning("refusing to write through symlink: %s", dst)
        return False
    if dst.exists():
        print(f"  exists, skipping: {dst}")
        return False
    shutil.copy2(src, dst)
    print(f"  created: {dst}")
    return True


def ensure_extensions_writable(
    extensions_dir: Path,
    command: str = "setup <name>",
    then: str = "rebuild the image: docker compose build",
) -> None:
    if extensions_dir.is_dir() and not os.access(extensions_dir, os.W_OK):
        print(f"Cannot write to {extensions_dir}: it is read-only.")
        print("Docker mounts extensions/ read-only, so this command must run")
        print("on the host, where the directory is writable:")
        print(f"  ./bin/faff {command}")
        print(f"Then {then}")
        raise SystemExit(1)


def run_init(base_path: Path) -> None:
    print("Initialising faffmonkey project...")

    sensitive_dirs = {"state", "state/backups", "extensions", "backups"}
    for d in DIRS:
        p = base_path / d
        if d in sensitive_dirs:
            try:
                st = p.lstat()
                if stat.S_ISLNK(st.st_mode):
                    raise RuntimeError(f"refusing to proceed: {p} is a symlink")
            except FileNotFoundError:
                pass
        if not p.exists():
            try:
                if d in sensitive_dirs:
                    os.mkdir(p, 0o700)
                else:
                    p.mkdir(parents=True, exist_ok=True)
            except PermissionError:
                # A bind mount whose host directory did not exist is created
                # by Docker as root, and the container runs as FAFF_UID.
                raise SystemExit(
                    f"cannot create {p}: permission denied.\n"
                    "The data root is owned by another user, usually because "
                    "Docker created a missing mount directory as root. On the "
                    "host, delete it and create the data root as yourself:\n"
                    "  mkdir -p $FAFF_HOME/{workspace,state,extensions,backups}"
                )
            print(f"  created: {p}/")
        elif d in sensitive_dirs:
            try:
                os.chmod(p, 0o700)
            except OSError:
                print(f"  note: cannot chmod {p} (read-only mount?), skipping")

    workspace = base_path / "workspace"
    template_workspace = _find_project_root() / "templates" / "workspace"

    tz = _prompt_timezone(_existing_timezone(base_path / "state" / "config.json"))
    jobs_path = workspace / "config" / "jobs.json"
    active_hours = _prompt_active_hours() if not jobs_path.exists() else None

    identity_path = workspace / "IDENTITY.md"
    user_path = workspace / "USER.md"
    memory_path = workspace / "MEMORY.md"
    location_path = workspace / "config" / "location.json"

    user_name = agent_name = role = seed = city = country = ""
    if not all(path.exists() for path in (identity_path, user_path, memory_path, location_path)):
        print("\nAgent setup (press Enter to skip a question):")
    if not user_path.exists():
        user_name = _prompt_line("Your name")
    if not identity_path.exists():
        agent_name = _prompt_line("Agent's name")
        role = _prompt_line("Agent's role", "personal assistant")
    if not memory_path.exists():
        seed = _prompt_line("One thing the agent should remember about you")
    if not location_path.exists():
        city = _prompt_line("Your city")
        if city:
            country = _prompt_line("Your country")

    print("\nCopying workspace templates:")
    identity_src = template_workspace / "IDENTITY.md"
    if not identity_path.exists():
        _write_if_missing(identity_path, _render_template(identity_src, {
            _AGENT_NAME_PLACEHOLDER: agent_name,
            _AGENT_ROLE_PLACEHOLDER: role,
        }), root=base_path)
    user_src = template_workspace / "USER.md"
    if not user_path.exists():
        _write_if_missing(user_path, _render_template(user_src, {
            _USER_NAME_PLACEHOLDER: user_name,
        }), root=base_path)
    memory_src = template_workspace / "MEMORY.md"
    if not memory_path.exists():
        _write_if_missing(memory_path, _render_template(memory_src, {
            _MEMORY_SEED_PLACEHOLDER: f"- {seed}" if seed else "",
        }), root=base_path)

    from faffmonkey.cli.update import _sync_templates
    try:
        _sync_templates(workspace)
    except RuntimeError as e:
        print(f"  skipped template sync: {e}")

    print("\nGenerating config files:")

    if city:
        location = {"city": city, "timezone": tz}
        if country:
            location["country"] = country
        _write_if_missing(
            location_path,
            json.dumps({"current": location, "home": location}, indent=2) + "\n",
            root=base_path,
        )

    config_path = base_path / "state" / "config.json"
    existing: dict | None = None
    if config_path.exists():
        try:
            loaded = json.loads(config_path.read_text())
        except json.JSONDecodeError as e:
            # Say what is wrong and where: doctor sends the operator here
            # to find out which line broke the file.
            print(f"  {config_path} is not valid JSON: {e}")
            loaded = None
        except OSError as e:
            print(f"  cannot read {config_path}: {e.strerror}")
            loaded = None
        if isinstance(loaded, dict):
            existing = loaded
        else:
            # init is the repair both _check_provider_configured and doctor
            # recommend for a corrupt config, so it has to survive one.
            damaged = config_path.with_suffix(".json.corrupt")
            config_path.replace(damaged)
            print(f"  previous config was unreadable, kept as: {damaged}")

    if existing is not None:
        existing["timezone"] = tz
        write_json_object(config_path, existing)
        print(f"  timezone in {config_path}: {tz}")
    else:
        config = {
            **DEFAULT_CONFIG,
            "timezone": tz,
        }
        write_json_object(config_path, config)
        print(f"  created: {config_path}")

    env_path = base_path / "state" / ".env"
    if _write_if_missing(env_path, ENV_TEMPLATE, root=base_path):
        os.chmod(env_path, 0o600)
    _write_if_missing(base_path / "state" / "commands.json", "{}\n", root=base_path)
    for name in ("memory-rules.md", "summary-rules.md"):
        _write_if_missing(
            base_path / "state" / name,
            (template_workspace.parent / "state" / name).read_text(encoding="utf-8"),
            root=base_path,
        )
    if active_hours is not None:
        start, end = active_hours
        if start < end:
            hours = f"{start}-{end - 1}"
        else:
            hours = f"{start}-23"
            if end:
                hours += f",0-{end - 1}"
        jobs = [dict(job) for job in DEFAULT_JOBS]
        jobs[0]["schedule"] = f"*/5 {hours} * * *"
        if _write_if_missing(jobs_path, json.dumps(jobs, indent=2) + "\n", root=base_path):
            print(f"  heartbeat active hours: {start:02d}:00-{end:02d}:00")
    _write_if_missing(base_path / "requirements.extra.txt", "")
    _write_if_missing(base_path / "extensions" / ".origin.json", "{}\n", root=base_path)

    print(
        "\nFinish your agent's personality in workspace/SOUL.md, "
        "workspace/IDENTITY.md and workspace/USER.md."
    )
    print("The HTML comments in them are guidance for you, the operator, and never reach the agent.")
    print('\nRun "faff setup provider" to configure your LLM.')
