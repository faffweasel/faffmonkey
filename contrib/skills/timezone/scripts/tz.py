#!/usr/bin/env python3
"""
Timezone conversion for today or a specified source-zone date.

Abbreviations have fixed offsets all year; city and country names
follow IANA clock changes. Quote multi-word names such as "ho chi minh".
Missing source times are refused; repeated times are converted twice.
Dated diff compares noon in the first zone and reports clock and day
differences separately. Broken alias files are reported as errors.
"""
import argparse
import json
import os
import re
import sys
from datetime import date, datetime, time, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def _workspace() -> Path:
    ws = os.environ.get("WORKSPACE", "")
    if ws:
        return Path(ws)
    return Path(__file__).resolve().parent.parent.parent.parent

# Etc/GMT names use POSIX signs: Etc/GMT+5 means UTC-5.
DEFAULT_ALIASES = {
    "uk": "Europe/London",
    "london": "Europe/London",
    "cambridge": "Europe/London",
    "wales": "Europe/London",
    "gmt": "Etc/GMT",
    "bst": "Etc/GMT-1",
    "hanoi": "Asia/Bangkok",      # Vietnam uses ICT = Asia/Bangkok
    "vietnam": "Asia/Bangkok",
    "ict": "Asia/Bangkok",
    "saigon": "Asia/Bangkok",
    "hcmc": "Asia/Bangkok",
    "bangkok": "Asia/Bangkok",
    "tokyo": "Asia/Tokyo",
    "japan": "Asia/Tokyo",
    "jst": "Asia/Tokyo",
    "hk": "Asia/Hong_Kong",
    "hong kong": "Asia/Hong_Kong",
    "hongkong": "Asia/Hong_Kong",
    "hkt": "Asia/Hong_Kong",
    "taipei": "Asia/Taipei",
    "taiwan": "Asia/Taipei",
    "beijing": "Asia/Shanghai",
    "shanghai": "Asia/Shanghai",
    "china": "Asia/Shanghai",
    "cst-china": "Asia/Shanghai",
    "kl": "Asia/Kuala_Lumpur",
    "kuala lumpur": "Asia/Kuala_Lumpur",
    "malaysia": "Asia/Kuala_Lumpur",
    "phnom penh": "Asia/Phnom_Penh",
    "cambodia": "Asia/Phnom_Penh",
    "vientiane": "Asia/Vientiane",
    "laos": "Asia/Vientiane",
    "yangon": "Asia/Yangon",
    "myanmar": "Asia/Yangon",
    "seoul": "Asia/Seoul",
    "korea": "Asia/Seoul",
    "kst": "Asia/Seoul",
    "nyc": "America/New_York",
    "new york": "America/New_York",
    "est": "Etc/GMT+5",
    "edt": "Etc/GMT+4",
    "la": "America/Los_Angeles",
    "pst": "Etc/GMT+8",
    "pdt": "Etc/GMT+7",
    "sf": "America/Los_Angeles",
    "chicago": "America/Chicago",
    "cst": "Etc/GMT+6",
    "sydney": "Australia/Sydney",
    "aest": "Etc/GMT-10",
    "melbourne": "Australia/Sydney",
    "singapore": "Asia/Singapore",
    "sgt": "Asia/Singapore",
    "berlin": "Europe/Berlin",
    "cet": "Etc/GMT-1",
    "paris": "Europe/Paris",
    "amsterdam": "Europe/Amsterdam",
    "dublin": "Europe/Dublin",
    "utc": "UTC",
}


def load_aliases() -> dict[str, str]:
    """Merge custom aliases over defaults; only a missing file uses defaults alone."""
    config_path = _workspace() / "skills-data" / "timezone" / "aliases.json"
    aliases = DEFAULT_ALIASES.copy()
    try:
        with config_path.open(encoding="utf-8") as f:
            custom = json.load(f)
    except FileNotFoundError:
        return aliases
    except (ValueError, OSError) as exc:
        raise ValueError(f"Cannot read {config_path}: {exc}") from exc
    if not isinstance(custom, dict):
        raise ValueError(f"Invalid {config_path}: expected a JSON object")
    for key, val in custom.items():
        if not key.startswith("_") and isinstance(val, str):
            try:
                ZoneInfo(val)
            except (ZoneInfoNotFoundError, ValueError) as exc:
                raise ValueError(
                    f"Invalid {config_path}: alias {key!r} names an unknown or invalid timezone {val!r}"
                ) from exc
            aliases[key.lower()] = val
    return aliases


def local_tz_name():
    """The user's timezone: config/location.json current.timezone, else the
    TZ env var the runtime sets, else UTC."""
    location_path = _workspace() / "config" / "location.json"
    if location_path.exists():
        try:
            with open(location_path) as f:
                data = json.load(f)
            tz = (data.get("current") or {}).get("timezone", "")
            if tz:
                return tz
        except (json.JSONDecodeError, OSError):
            pass
    return os.environ.get("TZ", "") or "UTC"


def resolve_tz(name: str, aliases: dict[str, str]) -> ZoneInfo | None:
    lookup = name.lower().strip()

    if lookup in aliases:
        return ZoneInfo(aliases[lookup])

    name = name.strip().replace(" ", "_")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, KeyError):
        pass

    for prefix in ["Asia/", "Europe/", "America/", "Australia/", "Pacific/", "Africa/"]:
        try:
            return ZoneInfo(f"{prefix}{name.title()}")
        except (ZoneInfoNotFoundError, KeyError):
            pass

    return None


def parse_time(time_str):
    """
    Parse time string. Accepts:
      15:00, 15:30, 3pm, 3:30pm, 3:30PM, 3:30 pm, 15, 3p
    Returns (hour, minute) or None.
    """
    s = time_str.strip().lower()

    m = re.match(r'^(\d{1,2}):(\d{2})\s*(am|pm|a|p)?$', s)
    if m:
        hour, minute = int(m.group(1)), int(m.group(2))
        ampm = m.group(3)
        if ampm:
            if hour < 1 or hour > 12:
                return None
            if ampm.startswith('p') and hour != 12:
                hour += 12
            elif ampm.startswith('a') and hour == 12:
                hour = 0
        # Reject invalid ranges here so callers can report a parse error.
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            return None
        return hour, minute

    m = re.match(r'^(\d{1,2})\s*(am|pm|a|p)$', s)
    if m:
        hour = int(m.group(1))
        ampm = m.group(2)
        if hour < 1 or hour > 12:
            return None
        if ampm.startswith('p') and hour != 12:
            hour += 12
        elif ampm.startswith('a') and hour == 12:
            hour = 0
        return hour, 0

    m = re.match(r'^(\d{1,2})$', s)
    if m:
        hour = int(m.group(1))
        if 0 <= hour <= 23:
            return hour, 0

    return None


def format_time(dt, reference_date=None):
    """Format datetime with timezone abbreviation, UTC offset, and date-change indicator."""
    offset = dt.strftime("%z")
    offset_formatted = f"UTC{offset[:3]}:{offset[3:]}"
    abbr = dt.strftime("%Z")

    base = f"{dt.strftime('%H:%M %A %d %B')} ({abbr}, {offset_formatted})"

    if reference_date and dt.date() != reference_date:
        diff_days = (dt.date() - reference_date).days
        if diff_days == 1:
            base += " [+1 day]"
        elif diff_days == -1:
            base += " [-1 day]"
        elif diff_days != 0:
            base += f" [{diff_days:+d} days]"

    return base


def convert_time(
    time_str: str, from_tz_name: str, to_tz_names: list[str],
    aliases: dict[str, str], on_date: date | None = None,
) -> str:
    from_tz = resolve_tz(from_tz_name, aliases)
    if not from_tz:
        return f"Unknown timezone: {from_tz_name}"

    parsed = parse_time(time_str)
    if parsed is None:
        return f"Can't parse time: {time_str}. Use HH:MM, 3pm, or 15:30 format."
    hour, minute = parsed

    reference_date = on_date or datetime.now(from_tz).date()
    wall_time = datetime.combine(reference_date, time(hour, minute))
    sources = []
    # ZoneInfo accepts missing times; a UTC round trip checks whether they exist.
    for fold in (0, 1):
        candidate = wall_time.replace(tzinfo=from_tz, fold=fold)
        round_trip = candidate.astimezone(timezone.utc).astimezone(from_tz)
        if round_trip.replace(tzinfo=None) != wall_time:
            continue
        if not sources or candidate.utcoffset() != sources[0].utcoffset():
            sources.append(candidate)
    if not sources:
        raise ValueError(f"{time_str} does not exist on {reference_date} in {from_tz_name}")

    results = []
    for occurrence, source_dt in enumerate(sources, 1):
        if len(sources) > 1:
            results.append(f"Occurrence {occurrence} ({source_dt.tzname()}):")
        results.append(f"**{from_tz_name}:** {format_time(source_dt)}")
        for tz_name in to_tz_names:
            tz = resolve_tz(tz_name, aliases)
            if tz:
                converted = source_dt.astimezone(tz)
                results.append(f"**{tz_name}:** {format_time(converted, reference_date)}")
            else:
                results.append(f"**{tz_name}:** unknown timezone")

    return "\n".join(results)


def now_in(tz_names, aliases):
    results = []
    for tz_name in tz_names:
        tz = resolve_tz(tz_name, aliases)
        if tz:
            dt = datetime.now(tz)
            results.append(f"**{tz_name}:** {format_time(dt)}")
        else:
            results.append(f"**{tz_name}:** unknown timezone")
    return "\n".join(results)


def time_diff(
    tz1_name: str, tz2_name: str, aliases: dict[str, str], on_date: date | None = None,
) -> str:
    tz1 = resolve_tz(tz1_name, aliases)
    tz2 = resolve_tz(tz2_name, aliases)
    if not tz1:
        return f"Unknown timezone: {tz1_name}"
    if not tz2:
        return f"Unknown timezone: {tz2_name}"

    now1 = datetime.combine(on_date, time(12), tz1) if on_date else datetime.now(tz1)
    now2 = now1.astimezone(tz2)

    off1 = now1.utcoffset().total_seconds() / 3600
    off2 = now2.utcoffset().total_seconds() / 3600
    diff = (off2 - off1 + 12) % 24 - 12

    lines = [
        f"**{tz1_name}:** {format_time(now1)}",
        f"**{tz2_name}:** {format_time(now2, now1.date())}",
        "",
        f"Difference: {tz2_name} is {diff:+g}h from {tz1_name}",
    ]

    if abs(diff) <= 3:
        lines.append("Good overlap for calls/meetings.")
    elif abs(diff) <= 8:
        lines.append("Some overlap, schedule carefully.")
    else:
        lines.append("Minimal overlap, async communication preferred.")

    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='''Examples:
  tz.py now <tz1> <tz2> ...
  tz.py 15:00 <from_tz> <to_tz> ... [--date YYYY-MM-DD]
  tz.py 3pm <from_tz> <to_tz> ... [--date YYYY-MM-DD]
  tz.py diff <tz1> <tz2> [--date YYYY-MM-DD]

Pass --date for any day other than today. Quote multi-word names: "new york".
Abbreviations are fixed offsets; cities and countries follow clock changes.''',
    )
    parser.add_argument("command", metavar="TIME|now|diff")
    parser.add_argument("zones", nargs="*", metavar="ZONE")
    parser.add_argument("--date", metavar="YYYY-MM-DD", help="date in the source zone (default: today)")
    args = parser.parse_intermixed_args()
    on_date = None
    if args.date is not None:
        try:
            if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", args.date):
                raise ValueError
            on_date = date.fromisoformat(args.date)
        except ValueError:
            parser.error(f"invalid date: {args.date!r}; use YYYY-MM-DD")
    try:
        aliases = load_aliases()
        if args.command == "now":
            if on_date:
                parser.error("--date applies to conversion and diff")
            print(now_in(args.zones or [local_tz_name()], aliases))
        elif args.command == "diff":
            if len(args.zones) != 2:
                parser.error("diff requires two zones")
            print(time_diff(args.zones[0], args.zones[1], aliases, on_date))
        else:
            from_tz = args.zones[0] if args.zones else local_tz_name()
            to_tzs = args.zones[1:] or [local_tz_name()]
            print(convert_time(args.command, from_tz, to_tzs, aliases, on_date))
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
