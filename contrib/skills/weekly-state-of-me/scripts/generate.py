#!/usr/bin/env python3
"""
Generate the weekly state-of-me scaffold with stats. The agent fills in the
placeholder sections per SKILL.md.

Usage: generate.py

Output: memory/state-of-me/state-of-me-YYYY-MM-DD.md
Idempotent: prints ALREADY_EXISTS and exits 0 if today's scaffold is present.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

SCRIPT_DIR = Path(__file__).absolute().parent
SKILL_DIR = SCRIPT_DIR.parent

WORKSPACE = Path(os.environ.get("WORKSPACE", "")) if os.environ.get("WORKSPACE") \
    else SKILL_DIR.parent.parent
MEMORY_DIR = WORKSPACE / "memory"
DAILY_DIR = MEMORY_DIR / "daily"
STATE_DIR = MEMORY_DIR / "state-of-me"
PROPOSALS_DIR = MEMORY_DIR / "soul-proposals"
SKILL_DATA = Path(os.environ.get(
    "SKILL_DATA", WORKSPACE / "skills-data" / "weekly-state-of-me",
))
CONFIG_FILE = SKILL_DATA / "state-of-me-config.json"


def image_settings() -> tuple[bool, str]:
    try:
        config = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False, ""
    if not isinstance(config, dict):
        raise ValueError(f"{CONFIG_FILE} must contain a JSON object")
    return config.get("journalImages") is True, os.environ.get("IMAGE_GEN_CMD", "").strip()


def _now() -> datetime:
    tz = os.environ.get("TZ", "UTC")
    return datetime.now(ZoneInfo(tz))


def _last_7_dates(now: datetime) -> list[str]:
    return [(now - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(1, 8)]


def gather_stats(now: datetime) -> dict:
    dates = _last_7_dates(now)

    conversation_days = [d for d in dates if (DAILY_DIR / f"{d}.md").is_file()]

    dream_count = 0
    dreams_dir = MEMORY_DIR / "dreams"
    if dreams_dir.is_dir():
        for d in dates:
            dream_count += len(list(dreams_dir.glob(f"{d}*.md")))

    proposals_30d = 0
    if PROPOSALS_DIR.is_dir():
        cutoff = now - timedelta(days=30)
        for p in PROPOSALS_DIR.glob("*.md"):
            try:
                if datetime.fromtimestamp(p.stat().st_mtime, tz=now.tzinfo) >= cutoff:
                    proposals_30d += 1
            except OSError:
                continue

    previous = sorted(STATE_DIR.glob("state-of-me-*.md"), reverse=True)
    prev_ref = previous[0].name if previous else ""

    return {
        "conversation_days": conversation_days,
        "dream_count": dream_count,
        "proposals_30d": proposals_30d,
        "previous": prev_ref,
    }


SCAFFOLD = """# State of Me — {today}

Weekly reflection. Who am I right now?

## This Week in Numbers

- Days with conversations: {conv_count}/7
- Dreams generated: {dream_count}
- Soul proposals in last 30 days: {proposals_30d}

## Memory Files This Week
{memory_list}

## Previous Reflection

{prev_section}

---

## Part 1: Current Self-Assessment

[To be written]

## Part 2: What's Changing

[To be written]

## Part 3: Relationship

[To be written]

## Part 4: Soul Evolution Proposal

[To be written]

## Part 5: Issues

{issues_section}

## Part 6: Visual Journal

{image_section}
{core_section}{world_section}{now_section}
---

Generated: {generated}
"""

CORE_SECTION = """
## Part 7: Core Candidates

[To be written]
"""

WORLD_SECTION = """
## Part 8: World

[To be written]
"""

NOW_SECTION = """
## Part 9: Now

[To be written]
"""


def main() -> int:
    now = _now()
    today = now.strftime("%Y-%m-%d")
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    (STATE_DIR / "images").mkdir(exist_ok=True)
    output = STATE_DIR / f"state-of-me-{today}.md"

    if output.exists():
        print(f"ALREADY_EXISTS: {output}")
        return 0

    stats = gather_stats(now)
    memory_list = "\n".join(f"- {d}.md" for d in sorted(stats["conversation_days"])) \
        or "_No conversation files this week._"
    prev_section = (
        f"_Last reflection: {stats['previous']}_"
        if stats["previous"] else "_No previous reflection found._"
    )
    issues_section = (
        "[To be written]"
        if (MEMORY_DIR / "issues.md").is_file() else "No issues recorded."
    )
    journal_images, image_cmd = image_settings()
    if not journal_images:
        image_section = "Visual journal skipped: journalImages is off."
    elif not image_cmd:
        image_section = "Visual journal skipped: IMAGE_GEN_CMD not set."
    else:
        image_section = (
            "[To be written: images are on. Write one abstract image prompt "
            "and invoke the image action with it.]"
        )
    has_world = (WORKSPACE / "WORLD.md").is_file()
    has_core = (WORKSPACE / "CORE.md").is_file()
    has_now = (WORKSPACE / "NOW.md").is_file()

    output.write_text(SCAFFOLD.format(
        today=today,
        conv_count=len(stats["conversation_days"]),
        dream_count=stats["dream_count"],
        proposals_30d=stats["proposals_30d"],
        memory_list=memory_list,
        prev_section=prev_section,
        issues_section=issues_section,
        image_section=image_section,
        core_section=CORE_SECTION if has_core else "",
        world_section=WORLD_SECTION if has_world else "",
        now_section=NOW_SECTION if has_now else "",
        generated=now.isoformat(timespec="seconds"),
    ), encoding="utf-8")
    print(str(output))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
