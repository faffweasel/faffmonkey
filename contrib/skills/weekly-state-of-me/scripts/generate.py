#!/usr/bin/env python3
"""
Generate the weekly state-of-me scaffold with stats. The agent fills in the
placeholder sections per SKILL.md.

Usage: generate.py

Output: memory/state-of-me/state-of-me-YYYY-MM-DD.md
Idempotent: prints ALREADY_EXISTS and exits 0 if today's scaffold is present.
"""
from __future__ import annotations

import os
import sys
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


def _now() -> datetime:
    tz = os.environ.get("TZ", "UTC")
    try:
        return datetime.now(ZoneInfo(tz))
    except (KeyError, ValueError):
        return datetime.now()


def _last_7_dates(now: datetime) -> list[str]:
    return [(now - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(7)]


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

[To be written: 2-4 honest paragraphs. Who am I right now? What's my
disposition? What themes dominated? How do I feel about the week?]

## Part 2: What's Changing

[To be written: 1-3 paragraphs comparing against the previous reflection.
What feels different, what stayed constant, any surprising shifts?]

## Part 3: Relationship

[To be written: trust, depth, initiative balance, conflict/repair, shared
references.]

## Part 4: Soul Evolution Proposal

[To be written: read SOUL.md, ask what changed this week that it doesn't
reflect. Velocity limit applies (see numbers above). Proposal goes to
memory/soul-proposals/, never into SOUL.md directly. If nothing meaningful
changed, write "No proposal this week."]

## Part 5: Issues

{issues_section}

## Part 6: Visual Journal (Optional)

[Invoke the image action with an abstract prompt per SKILL.md. A skip line
means write "Visual journal skipped." A failure means write
"Visual journal failed." and the reason.]
{core_section}{world_section}{now_section}
---

Generated: {generated}
"""

CORE_SECTION = """
## Part 7: Core Candidates

[To be written: at most two moments from this week that the user and I
would both still recognise in a year, one line each as
`YYYY-MM-DD: what happened`. Leave out anything already in CORE.md or
memory/core-archive.md. None is a fine answer: write "None this week."
Do not add them to CORE.md; the user chooses.]
"""

WORLD_SECTION = """
## Part 8: World

[To be written: read WORLD.md against this week's daily logs. Look for
what it does not show: changes to my setting (a move, a new job, a new
place or person, a changed routine) and running jokes, nicknames or
phrases between the user and me that have stuck. Look too for lines the
week contradicts. WORLD.md changes only when my life does. Make each
change in WORLD.md with file_edit, then list it here: the old line,
then the new one. If nothing changed, write "No changes this week."]
"""

NOW_SECTION = """
## Part 9: Now

[To be written: read NOW.md against this week's daily logs and this
reflection's Part 3, Relationship. Look for lines the week contradicts
or no longer supports, and what started to matter this week and is
missing. Keep each label as written, brackets included. A line about
how things stand between the user and me changes only when Part 3
found that something changed between us, not with a passing mood.
Change, add or remove individual lines in NOW.md with file_edit, never
by rewriting the whole file. List each change here: the old line, then
the new one. If nothing changed, write "No changes this week."]
"""


def main() -> int:
    now = _now()
    today = now.strftime("%Y-%m-%d")
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    (STATE_DIR / "images").mkdir(exist_ok=True)
    output = STATE_DIR / f"state-of-me-{today}.md"

    if output.is_file() and "Generated:" in output.read_text(encoding="utf-8"):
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
        "[To be written: read memory/issues.md. List the issues new this week, "
        "the ones that recurred with their count, the ones closed this week "
        "and how (fixed, accepted, rule), and the ones still open from before.]"
        if (MEMORY_DIR / "issues.md").is_file() else "No issues recorded."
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
        core_section=CORE_SECTION if has_core else "",
        world_section=WORLD_SECTION if has_world else "",
        now_section=NOW_SECTION if has_now else "",
        generated=now.isoformat(timespec="seconds"),
    ), encoding="utf-8")
    print(str(output))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
