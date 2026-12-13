"""Weather sensor for session "none" cron jobs.

Appends current conditions and rain or snow, thunderstorm, wind,
heat, and cold and ice outlooks to workspace/readings/weather.jsonl.
Open-Meteo decides alerts, with OpenWeatherMap disagreement notes when keyed,
or a reason when not cross-checked. If Open-Meteo is unavailable or incomplete,
OpenWeatherMap supplies current conditions and three-hour hazard outlooks.
Each hazard alerts once per onset across sources, naming its first local
hour or slot period and peak.
State in skills-data/weather/watch.json is written before separate triggers.
If neither source supplies usable data, nothing is saved.

skills-data/weather/config.json supplies the shared hazard thresholds and
lookahead_hours (default 3), including both ends from the current hour.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import weather
from hazards import (
    _HazardPeriod,
    _HazardThresholds,
    _combine_conditions,
    _forecast_slots,
    _hazard_outlooks,
    _hazards,
    _load_thresholds,
    _local,
    _meteo_conditions,
    _rain_disagrees,
)

READINGS_KEEP_DAYS = 7


def _workspace() -> Path:
    workspace = os.environ.get("WORKSPACE", "")
    if not workspace:
        script_dir = Path(__file__).absolute().parent
        workspace = script_dir.parents[2]
    return Path(workspace)


def _skill_data() -> Path:
    return Path(os.environ.get("SKILL_DATA") or _workspace() / "skills-data" / "weather")


def _load_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def append_reading(workspace: Path, source: str, reading: dict, now: datetime) -> bool:
    """Append and trim old lines; return False if existing readings cannot be read."""
    path = workspace / "readings" / f"{source}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    cutoff = (now - timedelta(days=READINGS_KEEP_DAYS)).isoformat()
    kept: list[str] = []
    try:
        for line in path.read_text().splitlines():
            try:
                if str(json.loads(line).get("at", "")) >= cutoff:
                    kept.append(line)
            except (json.JSONDecodeError, AttributeError):
                continue
    except FileNotFoundError:
        pass
    except OSError as e:
        print(f"error: cannot read {path}: {e}", file=sys.stderr)
        return False
    kept.append(json.dumps(reading))
    path.write_text("\n".join(kept) + "\n")
    return True


def write_trigger(workspace: Path, name: str, trigger: dict) -> None:
    tray = workspace / "triggers"
    tray.mkdir(parents=True, exist_ok=True)
    (tray / f"{name}.json").write_text(json.dumps(trigger, indent=2) + "\n")


def _meteo_periods(
    hourly: dict, start: datetime, thresholds: _HazardThresholds,
) -> list[_HazardPeriod]:
    horizon = start + timedelta(hours=thresholds.lookahead_hours)
    hours = []
    for index, stamp in enumerate(hourly["time"]):
        local = datetime.fromisoformat(stamp)
        if start <= local <= horizon:
            hours.append((local, _meteo_conditions(hourly, index), hourly["weather_code"][index]))
    hours.sort(key=lambda hour: hour[0])
    expected = {start + timedelta(hours=offset) for offset in range(thresholds.lookahead_hours + 1)}
    if not hours or {hour[0] for hour in hours} != expected:
        raise ValueError("incomplete hourly weather within the lookahead")

    return [_HazardPeriod(
        f"{local:%H:%M}", conditions, code in (71, 73, 75, 77, 85, 86),
    ) for local, conditions, code in hours]


def _owm_periods(
    lat: float, lon: float, now: datetime, thresholds: _HazardThresholds,
) -> list[_HazardPeriod]:
    forecast = weather._fetch("/data/2.5/forecast", {"lat": lat, "lon": lon, "units": "metric"})
    start = _local(now.timestamp(), forecast["city"]["timezone"]).replace(
        minute=0, second=0, microsecond=0, tzinfo=None,
    )
    hours = {start + timedelta(hours=offset) for offset in range(thresholds.lookahead_hours + 1)}
    slots = [slot for slot in _forecast_slots(forecast) if any(
        slot.end - timedelta(hours=3) < hour <= slot.end for hour in hours
    )]
    if not slots:
        raise ValueError("no OpenWeatherMap slots within the lookahead")
    if any("pop" not in slot.entry or "gust" not in slot.entry.get("wind", {}) for slot in slots):
        raise ValueError("missing OpenWeatherMap precipitation probability or gusts")
    return [_HazardPeriod(
        f"{slot.end - timedelta(hours=3):%H:%M} to {slot.end:%H:%M}",
        slot.conditions, 600 <= float(slot.entry["weather"][0]["id"]) <= 622,
    ) for slot in slots]


def main() -> int:
    now = datetime.now(ZoneInfo(os.environ.get("TZ", "UTC")))
    workspace = _workspace()
    skill_data = _skill_data()
    thresholds = _load_thresholds(workspace)

    lat, lon, label = weather.resolve_target(None)
    try:
        forecast = weather.get_open_meteo(lat, lon, "sensor")
        local_now = now.astimezone(ZoneInfo(forecast["timezone"]))
        start = local_now.replace(minute=0, second=0, microsecond=0, tzinfo=None)
        periods = _meteo_periods(forecast["hourly"], start, thresholds)
        outlooks = _hazard_outlooks(periods, thresholds)
        meteo_rain_peak = max(period.conditions.precipitation for period in periods)
        current = {field: float(forecast["current"][field]) for field in weather._CURRENT_FIELDS}
        conditions = weather._WMO.get(current["weather_code"], "unknown")
        observed = datetime.fromisoformat(forecast["current"]["time"]).strftime("%Y-%m-%d %H:%M")
        place = f"grid point ({float(forecast['latitude']):g}, {float(forecast['longitude']):g})"
    except (weather._SourceError, *weather._DATA_ERRORS) as meteo_error:
        if not weather.API_KEY:
            print(f"error: Open-Meteo sensor: {meteo_error}", file=sys.stderr)
            return 1
        try:
            periods = _owm_periods(lat, lon, now, thresholds)
            answer = weather._fetch("/data/2.5/weather", {"lat": lat, "lon": lon, "units": "metric"})
            current = {
                "temperature_2m": float(answer["main"]["temp"]),
                "apparent_temperature": float(answer["main"]["feels_like"]),
                "relative_humidity_2m": float(answer["main"]["humidity"]),
                "wind_speed_10m": float(answer["wind"]["speed"]),
            }
            conditions = answer["weather"][0]["description"]
            place, observed = weather._owm_observation(answer)
            outlooks = {hazard: f"{text}; Not cross-checked: Open-Meteo was unavailable."
                        for hazard, text in _hazard_outlooks(periods, thresholds).items()}
        except (weather._SourceError, *weather._DATA_ERRORS) as owm_error:
            print(f"error: Open-Meteo sensor: {meteo_error}", file=sys.stderr)
            print(f"error: OpenWeatherMap sensor: {owm_error}", file=sys.stderr)
            return 1
    else:
        note = "Not cross-checked: OPENWEATHERMAP_API_KEY is not set."
        comparison = None
        if weather.API_KEY:
            try:
                periods = _owm_periods(lat, lon, now, thresholds)
                owm_conditions = _combine_conditions([
                    period.conditions for period in periods
                ])
                comparison = _hazards(owm_conditions, thresholds)
            except (weather._SourceError, *weather._DATA_ERRORS):
                note = "Not cross-checked: OpenWeatherMap was unavailable."
        if comparison is None:
            outlooks = {hazard: f"{text}; {note}" for hazard, text in outlooks.items()}
        else:
            for hazard, active, figure in comparison:
                if hazard == "rain or snow" and not _rain_disagrees(
                    meteo_rain_peak, owm_conditions.precipitation,
                    thresholds.precipitation_probability,
                ):
                    continue
                if hazard in outlooks and not active:
                    outlooks[hazard] += f"; OpenWeatherMap disagrees: {figure}."
    outlook = "; ".join(outlooks.values()) or "no hazards"
    summary = (
        f"{conditions}, {current['temperature_2m']:g}C feels {current['apparent_temperature']:g}C, "
        f"humidity {current['relative_humidity_2m']:g}%, wind {current['wind_speed_10m']:g} m/s "
        f"at {label} (observed {observed} local at {place}); "
        f"next {thresholds.lookahead_hours}h: {outlook}"
    )
    if not append_reading(workspace, "weather", {
        "at": now.isoformat(timespec="seconds"),
        "summary": summary,
        "data": {
            **current,
            "conditions": conditions,
            "place": place,
            "observed": observed,
            "hazards": outlooks,
        },
    }, now):
        return 1

    state_path = skill_data / "watch.json"
    state = _load_json(state_path)
    previous = state.get("hazards", [])
    skill_data.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps({"hazards": list(outlooks)}, indent=2) + "\n")
    for hazard, text in outlooks.items():
        if hazard in previous:
            continue
        write_trigger(workspace, f"weather-{hazard.replace(' ', '-')}", {
            "at": now.isoformat(timespec="seconds"),
            "source": "weather",
            "kind": "alert",
            "text": text,
        })
    print(f"reading: {summary}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
