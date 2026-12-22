#!/usr/bin/env python3
"""
Read-only calendar viewer over ICS files and URLs. Stdlib only.

(Named cal.py, not calendar.py: the script directory is sys.path[0] in the
skill subprocess, and calendar.py would shadow the stdlib calendar module
that datetime.strptime depends on.)

Usage:
  cal.py today [--json]
  cal.py tomorrow [--json]
  cal.py week [--json]
  cal.py on 2026-05-20 [--json]
  cal.py next [--json]
  cal.py refresh          — re-fetch URL calendars
  cal.py list             — configured calendars

Config: workspace/skills-data/calendar/calendars.json. File calendars are read fresh from
workspace-relative paths; URL calendars cache in skills-data/calendar/cache/
with a per-calendar refresh_minutes TTL.

RRULE support: DAILY without BY parts; WEEKLY without BY parts or with plain
BYDAY weekdays; MONTHLY without BY parts, with ordinal BYDAY entries, with
plain BYDAY weekdays plus BYSETPOS, or with signed BYMONTHDAY values. YEARLY
supports no BY parts; BYMONTH alone on DTSTART's day in each listed month
(skipping months without that day); or BYMONTH plus one of those three
monthly BY forms. Ordinal BYDAY and BYMONTHDAY apply in each listed month,
and BYSETPOS selects from the matching days of the whole year. All forms
support INTERVAL, COUNT and UNTIL; WKST is accepted and has no effect. Any
other rule part or combination skips the event with a warning on stderr.
MONTHLY and YEARLY rules with COUNT that need more than 1000 periods of
counting, each INTERVAL months or years long, from DTSTART's period before
the requested dates are skipped with a warning.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from calendar import monthrange
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

SCRIPT_DIR = Path(__file__).absolute().parent
SKILL_DIR = SCRIPT_DIR.parent

WORKSPACE = os.environ.get("WORKSPACE", "")
if not WORKSPACE:
    WORKSPACE = str(SKILL_DIR.parent.parent)
SKILL_DATA = Path(os.environ.get(
    "SKILL_DATA", str(Path(WORKSPACE) / "skills-data" / "calendar"),
))
CACHE_DIR = SKILL_DATA / "cache"
CONFIG_FILE = SKILL_DATA / "calendars.json"

USER_AGENT = "faffmonkey"
_MAX_ICS_BYTES = 10 * 1024 * 1024
_MAX_COUNT_HISTORY_PERIODS = 1000

_ICS_WEEKDAYS = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}


def local_tz() -> ZoneInfo:
    location_path = Path(WORKSPACE) / "config" / "location.json"
    tz_name = ""
    if location_path.is_file():
        try:
            data = json.loads(location_path.read_text(encoding="utf-8"))
            tz_name = (data.get("current") or {}).get("timezone", "")
        except (json.JSONDecodeError, OSError):
            pass
    if not tz_name:
        tz_name = os.environ.get("TZ", "") or "UTC"
    try:
        return ZoneInfo(tz_name)
    except (KeyError, ValueError):
        return ZoneInfo("UTC")


# --- ICS parsing ---

def unfold_lines(text: str) -> list[str]:
    """RFC 5545 line unfolding: continuation lines start with space or tab."""
    lines: list[str] = []
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if raw[:1] in (" ", "\t") and lines:
            lines[-1] += raw[1:]
        else:
            lines.append(raw)
    return lines


def _parse_property(line: str) -> tuple[str, dict[str, str], str] | None:
    """Split 'NAME;PARAM=V;PARAM2=V2:value' into (name, params, value)."""
    m = re.match(r"^([A-Za-z0-9-]+)((?:;[^:]*)?):(.*)$", line)
    if not m:
        return None
    name = m.group(1).upper()
    params: dict[str, str] = {}
    for part in (m.group(2) or "").lstrip(";").split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            params[k.upper()] = v.strip('"')
    return name, params, m.group(3)


def _unescape(value: str) -> str:
    return (
        value.replace("\\n", "\n").replace("\\N", "\n")
        .replace("\\,", ",").replace("\\;", ";").replace("\\\\", "\\")
    )


def parse_dt(value: str, params: dict[str, str], default_tz: ZoneInfo):
    """Parse an ICS date or date-time. Returns (datetime|date, all_day)."""
    if params.get("VALUE") == "DATE" or re.fullmatch(r"\d{8}", value):
        return datetime.strptime(value, "%Y%m%d").date(), True
    utc = value.endswith("Z")
    core = value.rstrip("Z")
    dt = datetime.strptime(core, "%Y%m%dT%H%M%S")
    if utc:
        return dt.replace(tzinfo=timezone.utc), False
    tzid = params.get("TZID", "")
    if tzid:
        try:
            return dt.replace(tzinfo=ZoneInfo(tzid)), False
        except (KeyError, ValueError):
            print(f"warning: unknown TZID {tzid!r}, using local tz", file=sys.stderr)
    return dt.replace(tzinfo=default_tz), False


def parse_rrule(value: str) -> dict[str, str]:
    rule: dict[str, str] = {}
    for part in value.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            rule[k.upper()] = v
    return rule


def parse_ics(text: str, default_tz: ZoneInfo) -> list[dict]:
    """Parse VEVENT blocks. Returns raw event dicts (pre-expansion)."""
    events: list[dict] = []
    current: dict | None = None
    in_alarm = False
    for line in unfold_lines(text):
        stripped = line.strip()
        if stripped == "BEGIN:VEVENT":
            current = {}
            in_alarm = False
            continue
        if stripped == "END:VEVENT":
            if current is not None and "DTSTART" in current:
                events.append(current)
            current = None
            continue
        if current is None:
            continue
        if stripped == "BEGIN:VALARM":
            in_alarm = True
            continue
        if stripped == "END:VALARM":
            in_alarm = False
            continue
        if in_alarm:
            continue
        prop = _parse_property(line)
        if prop is None:
            continue
        name, params, value = prop
        if name in ("DTSTART", "DTEND", "RECURRENCE-ID"):
            try:
                current[name] = parse_dt(value, params, default_tz)
            except ValueError:
                print(f"warning: bad {name}: {value!r}", file=sys.stderr)
        elif name == "EXDATE":
            for item in value.split(","):
                try:
                    excluded, _ = parse_dt(item, params, default_tz)
                except ValueError:
                    print(f"warning: bad EXDATE: {item!r}", file=sys.stderr)
                    continue
                current.setdefault("EXDATE", []).append(excluded)
        elif name in ("UID", "SUMMARY", "LOCATION", "DESCRIPTION", "STATUS"):
            current[name] = _unescape(value)
        elif name == "RRULE":
            current["RRULE"] = parse_rrule(value)
    return events


# --- Recurrence expansion ---

def _occurrence_key(value: date | datetime) -> date | datetime:
    # UTC preserves distinct instants even during a timezone's repeated hour.
    return value.astimezone(timezone.utc) if isinstance(value, datetime) else value


def _rrule_numbers(value: str, limit: int, *, signed: bool = True) -> list[int]:
    parts = value.split(",")
    if not all(re.fullmatch(r"[+-]?\d+" if signed else r"\d+", part) for part in parts):
        raise ValueError("invalid recurrence number")
    numbers = [int(part) for part in parts]
    if any(n == 0 or abs(n) > limit for n in numbers):
        raise ValueError("recurrence number out of range")
    return numbers


def _validate_rrule(rule: dict[str, str]) -> None:
    freq = rule.get("FREQ")
    if freq not in ("DAILY", "WEEKLY", "MONTHLY", "YEARLY"):
        raise ValueError("unsupported frequency")
    parts = rule.keys() - {"FREQ", "INTERVAL", "COUNT", "UNTIL", "WKST"}
    if "WKST" in rule and rule["WKST"] not in _ICS_WEEKDAYS:
        raise ValueError("invalid week start")
    if not parts:
        return
    if freq == "DAILY":
        raise ValueError("daily BY parts")
    if freq == "YEARLY":
        if "BYMONTH" not in parts:
            raise ValueError("yearly BY parts need BYMONTH")
        _rrule_numbers(rule["BYMONTH"], 12, signed=False)
        parts = parts - {"BYMONTH"}
        if not parts:
            return
    if parts == {"BYDAY"} and freq == "WEEKLY":
        if all(day in _ICS_WEEKDAYS for day in rule["BYDAY"].split(",")):
            return
    elif freq in ("MONTHLY", "YEARLY"):
        if parts == {"BYMONTHDAY"}:
            _rrule_numbers(rule["BYMONTHDAY"], 31)
            return
        if parts == {"BYDAY"}:
            for day in rule["BYDAY"].split(","):
                if day[-2:] not in _ICS_WEEKDAYS:
                    raise ValueError("invalid weekday")
                _rrule_numbers(day[:-2], 53)
            return
        if parts == {"BYDAY", "BYSETPOS"}:
            if all(day in _ICS_WEEKDAYS for day in rule["BYDAY"].split(",")):
                _rrule_numbers(rule["BYSETPOS"], 366)
                return
    raise ValueError("unsupported rule parts or combination")


def _month_candidates(
    start: date | datetime, year: int, month: int, rule: dict[str, str],
) -> list[date | datetime]:
    last_day = monthrange(year, month)[1]
    if "BYMONTHDAY" in rule:
        days = {
            n if n > 0 else last_day + n + 1
            for n in _rrule_numbers(rule["BYMONTHDAY"], 31)
        }
    elif "BYDAY" in rule:
        days = set()
        for entry in rule["BYDAY"].split(","):
            weekday = _ICS_WEEKDAYS[entry[-2:]]
            first = 1 + (weekday - date(year, month, 1).weekday()) % 7
            matches = list(range(first, last_day + 1, 7))
            if entry[:-2]:
                ordinal = int(entry[:-2])
                if abs(ordinal) <= len(matches):
                    days.add(matches[ordinal - 1 if ordinal > 0 else ordinal])
            else:
                days.update(matches)
    else:
        days = {start.day}
    return [
        start.replace(year=year, month=month, day=day)
        for day in sorted(days) if 1 <= day <= last_day
    ]


def _advance(start: date | datetime, rule_freq: str, interval: int) -> date | datetime | None:
    try:
        if rule_freq == "DAILY":
            return start + timedelta(days=interval)
        if rule_freq == "WEEKLY":
            return start + timedelta(weeks=interval)
        if rule_freq == "MONTHLY":
            month = start.month - 1 + interval
            year = start.year + month // 12
            month = month % 12 + 1
            return start.replace(year=year, month=month)
        if rule_freq == "YEARLY":
            return start.replace(year=start.year + interval)
    except (ValueError, OverflowError):
        return None
    return None


def expand_event(event: dict, window_start, window_end, default_tz: ZoneInfo) -> list[dict]:
    """Expand an event (with or without RRULE) into every occurrence that
    overlaps the window, including one that started before window_start
    and is still running. window_start/window_end are timezone-aware
    datetimes."""
    start, all_day = event["DTSTART"]
    dtend = event.get("DTEND")
    arithmetic_tz = default_tz if all_day else timezone.utc
    if dtend:
        duration = (
            _as_dt(dtend[0], default_tz).astimezone(arithmetic_tz)
            - _as_dt(start, default_tz).astimezone(arithmetic_tz)
        )
    else:
        duration = timedelta(days=1) if all_day else timedelta(hours=1)

    rule = event.get("RRULE")
    occurrences: list = []

    if not rule:
        occurrences.append(start)
    else:
        freq = rule.get("FREQ", "")
        try:
            _validate_rrule(rule)
            interval = int(rule.get("INTERVAL", "1"))
            count = int(rule["COUNT"]) if "COUNT" in rule else None
            until = parse_dt(rule["UNTIL"], {}, default_tz)[0] if "UNTIL" in rule else None
            if interval < 1 or (count is not None and count < 1):
                raise ValueError("interval and count must be positive")
        except ValueError:
            rule_text = ";".join(f"{name}={value}" for name, value in rule.items())
            print(
                f"warning: unsupported RRULE {rule_text} for "
                f"{event.get('SUMMARY', '?')!r}, skipping",
                file=sys.stderr,
            )
            return []
        bydays = []
        if freq == "WEEKLY" and rule.get("BYDAY"):
            bydays = sorted({_ICS_WEEKDAYS[d] for d in rule["BYDAY"].split(",")})

        current = start
        # Periods use their first day so an empty month or year cannot shift the anchor.
        if freq == "MONTHLY":
            current = start.replace(day=1)
        elif freq == "YEARLY":
            current = start.replace(month=1, day=1)
        elif bydays:
            current = start - timedelta(days=start.weekday())
        emitted = 0
        if count is None or freq in ("DAILY", "WEEKLY"):
            try:
                cutoff = window_start.astimezone(arithmetic_tz) - duration
                if isinstance(start, datetime):
                    cutoff = cutoff.astimezone(start.tzinfo)
            except OverflowError:
                cutoff = start
            if freq in ("DAILY", "WEEKLY"):
                days = 7 if freq == "WEEKLY" else 1
                periods = (cutoff.toordinal() - current.toordinal()) // (days * interval)
            elif freq == "MONTHLY":
                months = (cutoff.year - current.year) * 12 + cutoff.month - current.month
                periods = months // interval
            else:
                periods = (cutoff.year - current.year) // interval
            # Keep a preceding period to cover offset changes at the overlap boundary.
            periods = max(0, periods - 1)
            if periods:
                if freq in ("DAILY", "WEEKLY"):
                    emitted = periods * (len(bydays) or 1)
                    if bydays:
                        emitted -= sum(day < start.weekday() for day in bydays)
                nxt = _advance(current, freq, periods * interval)
                if nxt is None:
                    return []
                current = nxt
        window_period = None
        if count is not None and freq in ("MONTHLY", "YEARLY"):
            recurrence_tz = start.tzinfo if isinstance(start, datetime) else default_tz
            window_period = window_start.astimezone(recurrence_tz).replace(
                day=1, hour=0, minute=0, second=0, microsecond=0,
            )
            if freq == "YEARLY":
                window_period = window_period.replace(month=1)
        history_periods = 0
        while _as_dt(current, default_tz) < window_end:
            if count is not None and emitted >= count:
                break
            if window_period is not None and _as_dt(current, default_tz) < window_period:
                if history_periods >= _MAX_COUNT_HISTORY_PERIODS:
                    rule_text = ";".join(f"{name}={value}" for name, value in rule.items())
                    print(
                        f"warning: RRULE {rule_text} for {event.get('SUMMARY', '?')!r} "
                        f"needs more than {_MAX_COUNT_HISTORY_PERIODS} periods of "
                        "counting before the window, skipping",
                        file=sys.stderr,
                    )
                    return []
                history_periods += 1
            candidates = [current]
            if freq == "MONTHLY":
                candidates = _month_candidates(start, current.year, current.month, rule)
            elif freq == "YEARLY":
                months = (
                    sorted(set(_rrule_numbers(rule["BYMONTH"], 12, signed=False)))
                    if "BYMONTH" in rule else [start.month]
                )
                candidates = [
                    occ for month in months
                    for occ in _month_candidates(start, current.year, month, rule)
                ]
            elif bydays:
                candidates = [current + timedelta(days=d) for d in bydays]
            if "BYSETPOS" in rule:
                candidates = sorted({
                    candidates[n - 1 if n > 0 else n]
                    for n in _rrule_numbers(rule["BYSETPOS"], 366)
                    if abs(n) <= len(candidates)
                })
            stop = False
            for occ in candidates:
                if occ < start:
                    continue
                if count is not None and emitted >= count:
                    break
                occ_start = _as_dt(occ, default_tz)
                if occ_start >= window_end:
                    stop = True
                    break
                if until is not None and _cmp_after(occ, until, default_tz):
                    stop = True
                    break
                emitted += 1
                # COUNT includes history, even when its occurrences cannot overlap the window.
                if occ_start.astimezone(arithmetic_tz) + duration > window_start:
                    occurrences.append(occ)
            if stop:
                break
            nxt = _advance(current, freq, interval)
            if nxt is None:
                break
            current = nxt

    excluded = {_occurrence_key(value) for value in event.get("EXDATE", [])}
    results = []
    for occ in occurrences:
        if _occurrence_key(occ) in excluded:
            continue
        occ_start = _as_dt(occ, default_tz)
        occ_end = (occ_start.astimezone(arithmetic_tz) + duration).astimezone(default_tz)
        if occ_end <= window_start or occ_start >= window_end:
            continue
        results.append({
            "summary": event.get("SUMMARY", "(no title)"),
            "location": event.get("LOCATION", ""),
            "description": event.get("DESCRIPTION", ""),
            "start": occ_start,
            "end": occ_end,
            "all_day": all_day,
        })
    return results


def _as_dt(value, tz: ZoneInfo) -> datetime:
    if isinstance(value, datetime):
        return value.astimezone(tz)
    return datetime(value.year, value.month, value.day, tzinfo=tz)


def _cmp_after(occ, until, tz: ZoneInfo) -> bool:
    if isinstance(until, date) and not isinstance(until, datetime):
        until = datetime(until.year, until.month, until.day, 23, 59, tzinfo=tz)
    return _as_dt(occ, tz) > _as_dt(until, tz)


# --- Calendar sources ---

def load_config() -> list[dict]:
    if not CONFIG_FILE.is_file():
        return []
    try:
        data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as e:
        print(f"warning: calendars.json unreadable: {e}", file=sys.stderr)
        return []
    return data.get("calendars", [])


def _cache_path(name: str) -> Path:
    safe = re.sub(r"[^a-zA-Z0-9_-]", "_", name.lower())
    return CACHE_DIR / f"{safe}.ics"


def fetch_calendar(cal: dict, force: bool = False) -> str | None:
    """Return ICS text for a configured calendar, or None on failure."""
    if cal.get("type") == "file":
        path = Path(WORKSPACE) / cal.get("path", "")
        try:
            return path.read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            print(f"warning: {cal.get('name', '?')}: {e}", file=sys.stderr)
            return None

    if cal.get("type") == "url":
        cache = _cache_path(cal.get("name", "unnamed"))
        ttl = int(cal.get("refresh_minutes", 30)) * 60
        if not force and cache.is_file() and time.time() - cache.stat().st_mtime < ttl:
            return cache.read_text(encoding="utf-8", errors="replace")
        url = cal.get("url", "")
        if not url.startswith(("http://", "https://")):
            print(f"warning: {cal.get('name', '?')}: invalid url", file=sys.stderr)
            return None
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read(_MAX_ICS_BYTES)
        except (urllib.error.URLError, OSError) as e:
            print(f"warning: {cal.get('name', '?')}: fetch failed: {e}", file=sys.stderr)
            if cache.is_file():
                return cache.read_text(encoding="utf-8", errors="replace")
            return None
        text = raw.decode("utf-8", errors="replace")
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(text, encoding="utf-8")
        return text

    print(f"warning: {cal.get('name', '?')}: unknown type", file=sys.stderr)
    return None


def events_in_window(window_start: datetime, window_end: datetime) -> list[dict]:
    tz = local_tz()
    results: list[dict] = []
    for cal in load_config():
        text = fetch_calendar(cal)
        if text is None:
            continue
        raw_events = parse_ics(text, tz)
        replacements: dict[str, list[date | datetime]] = {}
        for event in raw_events:
            uid = event.get("UID")
            recurrence_id = event.get("RECURRENCE-ID")
            if uid and recurrence_id:
                replacements.setdefault(uid, []).append(recurrence_id[0])
        for raw_event in raw_events:
            if raw_event.get("STATUS") == "CANCELLED":
                continue
            if raw_event.get("RRULE") and "RECURRENCE-ID" not in raw_event:
                # Collect replacements before window filtering: a move can cross its edges.
                raw_event.setdefault("EXDATE", []).extend(
                    replacements.get(raw_event.get("UID"), []),
                )
            for occ in expand_event(raw_event, window_start, window_end, tz):
                occ["calendar"] = cal.get("name", "unnamed")
                results.append(occ)
    results.sort(key=lambda e: e["start"])
    return results


# --- Output ---

def _json_event(event: dict) -> dict:
    return {**event, "start": event["start"].isoformat(), "end": event["end"].isoformat()}


def format_events(
    events: list[dict], as_json: bool, window_start: datetime | None = None,
) -> str:
    if as_json:
        return json.dumps([_json_event(e) for e in events], indent=2)
    if not events:
        return "No events."
    lines: list[str] = []
    current_day = None
    for e in events:
        display_start = max(e["start"], window_start) if window_start is not None else e["start"]
        day = display_start.strftime("%A %d %B")
        if day != current_day:
            lines.append(f"{day}:")
            current_day = day
        if e["all_day"]:
            when = "[all day]"
            last_day = e["end"].date() - timedelta(days=1)
            if last_day > e["start"].date():
                when = f"[all day, to {last_day:%a %d}]"
        else:
            when = f"[{e['start']:%H:%M}-{e['end']:%H:%M}]"
        lines.append(f"  {when} {e['summary']} ({e['calendar']})")
        if e["location"]:
            lines.append(f"    Location: {e['location']}")
    return "\n".join(lines)


def _day_window(day: date, tz: ZoneInfo) -> tuple[datetime, datetime]:
    start = datetime(day.year, day.month, day.day, tzinfo=tz)
    return start, start + timedelta(days=1)


def main() -> int:
    args = [a for a in sys.argv[1:]]
    as_json = "--json" in args
    args = [a for a in args if a != "--json"]

    if not args:
        print("Usage: cal.py [today|tomorrow|week|on DATE|next|refresh|list] [--json]")
        return 1

    cmd = args[0]
    tz = local_tz()
    now = datetime.now(tz)

    if cmd == "refresh":
        for cal in load_config():
            if cal.get("type") == "url":
                ok = fetch_calendar(cal, force=True) is not None
                print(f"  {cal.get('name', '?')}: {'refreshed' if ok else 'failed'}")
        return 0

    if cmd == "list":
        cals = load_config()
        if not cals:
            print("No calendars configured (workspace/skills-data/calendar/calendars.json).")
            return 0
        for cal in cals:
            text = fetch_calendar(cal)
            count = "?"
            if text is not None:
                raw = parse_ics(text, tz)
                count = str(len(raw))
            source = cal.get("path") or cal.get("url", "")
            print(f"  {cal.get('name', '?')} ({cal.get('type', '?')}): {count} event(s) — {source}")
        return 0

    if cmd == "today":
        start, end = _day_window(now.date(), tz)
    elif cmd == "tomorrow":
        start, end = _day_window(now.date() + timedelta(days=1), tz)
    elif cmd == "week":
        start, _ = _day_window(now.date(), tz)
        end = start + timedelta(days=7)
    elif cmd == "on":
        if len(args) < 2:
            print("Usage: cal.py on YYYY-MM-DD")
            return 1
        try:
            target = datetime.strptime(args[1], "%Y-%m-%d").date()
        except ValueError:
            print(f"Invalid date: {args[1]}")
            return 1
        start, end = _day_window(target, tz)
    elif cmd == "next":
        start, end = now, now + timedelta(days=90)
        now_events = []
        next_event = None
        for event in events_in_window(start, end):
            if (
                event["all_day"] and event["start"].date() <= now.date() < event["end"].date()
                or not event["all_day"] and event["start"] <= now < event["end"]
            ):
                now_events.append(event)
            elif event["start"] >= now and next_event is None:
                next_event = event
        if as_json:
            print(json.dumps({
                "now": [_json_event(e) for e in now_events],
                "next": _json_event(next_event) if next_event is not None else None,
            }, indent=2))
        else:
            parts = []
            if now_events:
                parts.append(f"Now:\n{format_events(now_events, False, window_start=now)}")
            if next_event is not None:
                parts.append(f"Next:\n{format_events([next_event], False)}")
            print("\n".join(parts) if parts else "No upcoming events.")
        return 0
    else:
        print(f"Unknown command: {cmd}")
        return 1

    print(format_events(events_in_window(start, end), as_json, window_start=start))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
