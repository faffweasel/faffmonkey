"""Check whether to dream, pick a topic, gather memory seeds.

Checks quiet hours, nightly limit, and dream chance. On success prints JSON
with the topic, memory seeds, configured mediums and recent medium choices;
exits 1 (reason on stderr) when there is no dream tonight.

Usage: should-dream.py
"""
from __future__ import annotations

import json
import os
import random
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

WORKSPACE = Path(os.environ.get("WORKSPACE", ".")).resolve()
SKILL_DATA = Path(os.environ.get("SKILL_DATA", WORKSPACE / "skills-data" / "dreaming"))

CONFIG_FILE = SKILL_DATA / "dream-config.json"
TOPICS_FILE = SKILL_DATA / "dream-topics.json"
STATE_FILE = SKILL_DATA / "dream-state.json"

SEED_DIR = Path(__file__).resolve().parent.parent / "seed"


def load_seed(name: str) -> dict:
    """The shipped defaults are files in seed/, so what the operator can read
    and edit is what the first run copies into skills-data."""
    return json.loads((SEED_DIR / name).read_text(encoding="utf-8"))


def load_json(path: Path, default: dict) -> dict:
    if path.is_file():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            pass
    return json.loads(json.dumps(default))


def save_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def seed_defaults() -> None:
    for path in (CONFIG_FILE, TOPICS_FILE):
        if not path.is_file():
            save_json(path, load_seed(path.name))
            print(f"copied seed/{path.name} to {path}", file=sys.stderr)


def in_quiet_hours(hour: int, quiet_start: int, quiet_end: int) -> bool:
    if quiet_start > quiet_end:
        return hour >= quiet_start or hour < quiet_end
    return quiet_start <= hour < quiet_end


def recent_mediums() -> list[str]:
    """Read the five newest image mediums by dream date and order within each file."""
    mediums = []
    dreams_dir = WORKSPACE / "memory" / "dreams"
    for path in sorted(dreams_dir.glob("*.md"), reverse=True):
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            if not line.startswith("**Intensity:**"):
                continue
            medium = line.partition(" | **Medium:** ")[2].strip()
            if medium:
                mediums.append(medium)
                if len(mediums) == 5:
                    return mediums
    return mediums


def random_window(path: Path, size: int) -> str:
    if not path.is_file():
        return ""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    if not lines:
        return ""
    if len(lines) <= size:
        return "\n".join(lines)
    start = random.randint(0, len(lines) - size)
    return "\n".join(lines[start:start + size])


def read_preconscious() -> str:
    read_script = WORKSPACE / "skills" / "preconscious" / "scripts" / "read.py"
    if not read_script.is_file():
        return ""
    try:
        result = subprocess.run(
            ["python3", str(read_script)],
            capture_output=True, text=True, timeout=15, cwd=str(WORKSPACE),
            env={**os.environ, "SKILL_DATA": str(WORKSPACE / "skills-data" / "preconscious")},
        )
    except (subprocess.TimeoutExpired, OSError):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def gather_seeds(now: datetime) -> dict:
    memory_dir = WORKSPACE / "memory"
    yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    yesterday_log = memory_dir / "daily" / f"{yesterday}.md"

    archival = ""
    if memory_dir.is_dir():
        candidates = [
            p for p in memory_dir.rglob("*.md")
            if p.is_file() and p.resolve() != yesterday_log.resolve()
        ]
        if candidates:
            archival = random_window(random.choice(candidates), 5)

    return {
        "yesterday": random_window(yesterday_log, 30),
        "archival": archival,
        "preconscious": read_preconscious(),
        "keyMemories": random_window(WORKSPACE / "MEMORY.md", 15),
    }


def main() -> int:
    seed_defaults()
    config = load_json(CONFIG_FILE, load_seed("dream-config.json"))
    state = load_json(STATE_FILE, {"lastDreamDate": None, "dreamsTonight": 0})

    tz = os.environ.get("TZ", "UTC")
    try:
        now = datetime.now(ZoneInfo(tz))
    except (KeyError, ValueError):
        now = datetime.now()

    quiet_start = config.get("quietStart", 1)
    quiet_end = config.get("quietEnd", 6)
    if not in_quiet_hours(now.hour, quiet_start, quiet_end):
        print("Outside quiet hours", file=sys.stderr)
        return 1

    current_date = now.strftime("%Y-%m-%d")
    if state.get("lastDreamDate") != current_date:
        state["dreamsTonight"] = 0

    max_dreams = config.get("maxDreamsPerNight", 3)
    if state.get("dreamsTonight", 0) >= max_dreams:
        print("Nightly limit reached", file=sys.stderr)
        return 1

    if random.random() > config.get("dreamChance", 1.0):
        print("Dream chance failed", file=sys.stderr)
        return 1

    topics_data = load_json(TOPICS_FILE, load_seed("dream-topics.json"))
    topics = topics_data.get("topics", [])
    if not topics:
        print("No topics configured", file=sys.stderr)
        return 1

    topic = {
        "prompt": random.choice(topics),
        "dreamIndex": state.get("dreamsTonight", 0) + 1,
        "seeds": gather_seeds(now),
        "mediums": config.get("mediums", {}),
        "recentMediums": recent_mediums(),
    }
    print(json.dumps(topic))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
