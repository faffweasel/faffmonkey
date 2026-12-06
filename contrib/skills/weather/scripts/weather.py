#!/usr/bin/env python3
"""
Weather commands via Open-Meteo, optionally checked by OpenWeatherMap. Stdlib only.

Usage:
  weather.py now [city]        : current conditions
  weather.py today [city]      : remaining local hours and whole-day summary
  weather.py tomorrow [city]   : tomorrow's local hours and whole-day summary
  weather.py forecast [city]   : seven whole local days, starting today
  weather.py advice [city]     : current conditions and today/tomorrow summaries

Default city comes from workspace/config/location.json. run.py is the
sensor entry point for cron; it records current conditions and five hazard
outlooks, alerting once per onset. Open-Meteo decides alerts when available,
with OpenWeatherMap disagreement or missing cross-check notes. OpenWeatherMap
supplies current conditions and three-hour hazard slots when Open-Meteo fails.
"""
import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

from hazards import (
    _ForecastSlot,
    _combine_conditions,
    _cross_check,
    _forecast_slots,
    _local,
    _meteo_conditions,
)

SCRIPT_DIR = Path(__file__).absolute().parent
SKILL_DIR = SCRIPT_DIR.parent

WORKSPACE = Path(os.environ.get("WORKSPACE") or SKILL_DIR.parent.parent)

API_KEY = os.environ.get("OPENWEATHERMAP_API_KEY", "")
BASE = "https://api.openweathermap.org"
USER_AGENT = "faffmonkey"

_CURRENT_FIELDS = (
    "temperature_2m", "apparent_temperature", "relative_humidity_2m",
    "wind_speed_10m", "wind_gusts_10m", "weather_code",
)
_HOURLY_FIELDS = (
    "temperature_2m", "apparent_temperature", "precipitation_probability",
    "wind_gusts_10m", "uv_index", "weather_code",
)
_DAILY_FIELDS = (
    "temperature_2m_min", "temperature_2m_max", "apparent_temperature_min",
    "apparent_temperature_max", "precipitation_probability_max", "precipitation_sum",
    "wind_gusts_10m_max", "uv_index_max", "weather_code",
)
_WMO = {
    0: "clear sky", 1: "mainly clear", 2: "partly cloudy", 3: "overcast",
    45: "fog", 48: "depositing rime fog",
    51: "light drizzle", 53: "moderate drizzle", 55: "dense drizzle",
    56: "light freezing drizzle", 57: "dense freezing drizzle",
    61: "slight rain", 63: "moderate rain", 65: "heavy rain",
    66: "light freezing rain", 67: "heavy freezing rain",
    71: "slight snow", 73: "moderate snow", 75: "heavy snow", 77: "snow grains",
    80: "slight rain showers", 81: "moderate rain showers", 82: "violent rain showers",
    85: "slight snow showers", 86: "heavy snow showers",
    95: "thunderstorm", 96: "thunderstorm with slight hail",
    97: "heavy thunderstorm", 99: "thunderstorm with heavy hail",
}
_DATA_ERRORS = (KeyError, IndexError, TypeError, ValueError, AttributeError, OverflowError)


class _SourceError(Exception):
    """A weather source could not supply a usable response."""


def _load_location():
    """Return (lat, lon, city), with None coordinates if a named place lacks them."""
    path = WORKSPACE / "config" / "location.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    loc = data.get("current") or data.get("home") or {}
    lat, lng = loc.get("lat"), loc.get("lng")
    if lat is None or lng is None:
        return (None, None, loc["city"]) if loc.get("city") else None
    try:
        return float(lat), float(lng), loc.get("city", "configured location")
    except (TypeError, ValueError):
        return None


def _fetch(path: str, params: dict) -> dict:
    params = {**params, "appid": API_KEY}
    url = f"{BASE}{path}?{urllib.parse.urlencode(params)}"
    return _fetch_json(url, "OpenWeatherMap")


def _fetch_json(url: str, source: str) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        if e.code == 401 and source == "OpenWeatherMap":
            raise _SourceError("OpenWeatherMap API key rejected (HTTP 401)") from e
        raise _SourceError(f"HTTP {e.code} from {source}") from e
    except (http.client.HTTPException, OSError, ValueError) as e:
        raise _SourceError(f"unusable response from {source}: {e}") from e

    if not isinstance(data, dict):
        raise _SourceError(f"invalid response from {source}: expected an object")
    return data


def geocode(city: str) -> tuple[float, float, str]:
    """Resolve a city name to (lat, lon, label)."""
    query = urllib.parse.urlencode({"name": city, "count": 1})
    data = _fetch_json(f"https://geocoding-api.open-meteo.com/v1/search?{query}", "Open-Meteo")
    try:
        results = data.get("results", [])
        if not results:
            raise _SourceError(f"no location found by Open-Meteo for {city!r}")
        top = results[0]
        label = top.get("name", city)
        country = top.get("country", "")
        if country:
            label = f"{label}, {country}"
        return float(top["latitude"]), float(top["longitude"]), label
    except _DATA_ERRORS as error:
        raise _SourceError(f"invalid response from Open-Meteo geocoder: {error}") from error


def resolve_target(city_arg: str | None):
    if city_arg:
        return geocode(city_arg)
    loc = _load_location()
    if loc is None:
        print(
            "Error: no city given and no config/location.json configured",
            file=sys.stderr,
        )
        sys.exit(1)
    lat, lng, city = loc
    if lat is None or lng is None:
        print(
            f"Error: config/location.json for {city}: coordinates are missing; "
            "set the real lat and lng (see HUMAN.md)",
            file=sys.stderr,
        )
        sys.exit(1)
    return loc


def get_open_meteo(lat: float, lon: float, command: str) -> dict:
    params = {
        "latitude": lat, "longitude": lon, "timezone": "auto", "wind_speed_unit": "ms",
        "forecast_days": 7,
    }
    if command in ("now", "advice", "sensor"):
        params["current"] = ",".join(_CURRENT_FIELDS)
    if command in ("today", "tomorrow", "sensor") or (API_KEY and command in ("forecast", "advice")):
        params["hourly"] = ",".join(_HOURLY_FIELDS)
    if command not in ("now", "sensor"):
        params["daily"] = ",".join(_DAILY_FIELDS)
    query = urllib.parse.urlencode(params)
    return _fetch_json(f"https://api.open-meteo.com/v1/forecast?{query}", "Open-Meteo")


def format_current(data: dict, label: str) -> str:
    current = data["current"]
    lines = [
        f"Current weather: {label}",
        f"  Observed: {current['time']} local ({data['timezone']}) "
        f"at grid point ({data['latitude']}, {data['longitude']})",
        f"  Conditions: {_WMO.get(current['weather_code'], 'unknown')}",
        f"  Temperature: {current['temperature_2m']}C "
        f"(feels like {current['apparent_temperature']}C)",
        f"  Humidity: {current['relative_humidity_2m']}%",
        f"  Wind: {current['wind_speed_10m']} m/s, gusts {current['wind_gusts_10m']} m/s",
    ]
    return "\n".join(lines)


def format_day(daily: dict, index: int) -> str:
    return (
        f"  {daily['time'][index]}: {daily['temperature_2m_min'][index]} to "
        f"{daily['temperature_2m_max'][index]}C, feels like "
        f"{daily['apparent_temperature_min'][index]} to "
        f"{daily['apparent_temperature_max'][index]}C, "
        f"top rain chance {daily['precipitation_probability_max'][index]}%, "
        f"precipitation total {daily['precipitation_sum'][index]} mm, "
        f"top gust {daily['wind_gusts_10m_max'][index]} m/s, "
        f"top UV {daily['uv_index_max'][index]}, "
        f"worst: {_WMO.get(daily['weather_code'][index], 'unknown')}"
    )


def format_hours(hourly: dict, day: str, first_hour: int) -> str:
    lines = []
    for index, stamp in enumerate(hourly["time"]):
        local = datetime.fromisoformat(stamp)
        if local.date().isoformat() != day or local.hour < first_hour:
            continue
        lines.append(
            f"  {local:%H:%M}: {hourly['temperature_2m'][index]}C, "
            f"feels like {hourly['apparent_temperature'][index]}C, "
            f"rain chance {hourly['precipitation_probability'][index]}%, "
            f"gusts {hourly['wind_gusts_10m'][index]} m/s, "
            f"UV {hourly['uv_index'][index]}, "
            f"{_WMO.get(hourly['weather_code'][index], 'unknown')}"
        )
    if not lines:
        raise ValueError("no hourly weather for the requested period")
    return "\n".join(lines)


def _meteo_answer(lat: float, lon: float, label: str, cmd: str) -> list[str]:
    try:
        data = get_open_meteo(lat, lon, cmd)
        lines = []
        if cmd in ("now", "advice"):
            lines.append(format_current(data, label))
        if cmd != "now":
            now = _local(int(time.time()), data["utc_offset_seconds"])
            today = now.date()
            daily = data["daily"]
            first_hour = None
            if cmd in ("today", "tomorrow"):
                day_offset = 1 if cmd == "tomorrow" else 0
                day = (today + timedelta(days=day_offset)).isoformat()
                lines.append(f"Hourly weather (local, {data['timezone']}): {label}")
                first_hour = now.hour if cmd == "today" else 0
                lines.append(format_hours(data["hourly"], day, first_hour))
                lines.append("Whole day:")
                lines.append(format_day(daily, daily["time"].index(day)))
                days = [day]
            else:
                lines.append(f"Whole-day forecast: {label}")
                days = []
                for offset in range(7 if cmd == "forecast" else 2):
                    day = (today + timedelta(days=offset)).isoformat()
                    days.append(day)
                    lines.append(format_day(daily, daily["time"].index(day)))
            if API_KEY:
                hourly = data["hourly"]
                hours = [(datetime.fromisoformat(stamp), _meteo_conditions(hourly, index))
                         for index, stamp in enumerate(hourly["time"])]
    except _DATA_ERRORS as error:
        raise _SourceError(f"invalid response from Open-Meteo: {error}") from error
    if cmd != "now":
        if API_KEY:
            try:
                slots = _forecast_slots(_fetch(
                    "/data/2.5/forecast", {"lat": lat, "lon": lon, "units": "metric"},
                ))
            except (_SourceError, *_DATA_ERRORS):
                lines.append("Not cross-checked: OpenWeatherMap was unavailable.")
            else:
                lines.extend(_cross_check(hours, slots, days, first_hour, WORKSPACE))
                lines.append("Cross-check data by OpenWeatherMap")
        else:
            lines.append("Not cross-checked: OPENWEATHERMAP_API_KEY is not set.")
    lines.append("Weather data by Open-Meteo.com")
    return lines


def _format_owm_period(period: str, slots: list[_ForecastSlot]) -> str:
    conditions = _combine_conditions([slot.conditions for slot in slots])
    entries = [slot.entry for slot in slots]
    feels_low = min(entry["main"]["feels_like"] for entry in entries)
    parts = [
        f"  {period}: {conditions.low:g} to {conditions.high:g}C",
        f"feels like {feels_low:g} to {conditions.feels_like:g}C",
    ]
    if all("pop" in entry for entry in entries):
        parts.append(f"top precipitation chance {conditions.precipitation:g}%")
    if all("gust" in entry.get("wind", {}) for entry in entries):
        parts.append(f"top gust {conditions.gust:g} m/s")
    parts.append("; ".join(dict.fromkeys(entry["weather"][0]["description"] for entry in entries)))
    return ", ".join(parts)


def _owm_observation(current: dict) -> tuple[str, str]:
    coord = current.get("coord") or {}
    place = current.get("name") or "unnamed point"
    if coord.get("lat") is not None and coord.get("lon") is not None:
        place += f" ({coord['lat']}, {coord['lon']})"
    observed = _local(current["dt"], current["timezone"])
    return place, f"{observed:%Y-%m-%d %H:%M}"


def _owm_answer(lat: float, lon: float, label: str, cmd: str) -> list[str]:
    try:
        lines = []
        if cmd in ("now", "advice"):
            current = _fetch("/data/2.5/weather", {"lat": lat, "lon": lon, "units": "metric"})
            main = current["main"]
            wind = current["wind"]
            place, observed = _owm_observation(current)
            lines.extend([
                f"Current weather: {label}",
                f"  Observed: {observed} local at {place}",
                f"  Conditions: {current['weather'][0]['description']}",
                f"  Temperature: {main['temp']:g}C (feels like {main['feels_like']:g}C)",
                f"  Humidity: {main['humidity']:g}%",
                f"  Wind: {wind['speed']:g} m/s",
            ])
            if "gust" in wind:
                lines.append(f"  Gusts: {wind['gust']:g} m/s")
        if cmd != "now":
            forecast = _fetch("/data/2.5/forecast", {"lat": lat, "lon": lon, "units": "metric"})
            slots = _forecast_slots(forecast)
            now = _local(int(time.time()), forecast["city"]["timezone"]).replace(tzinfo=None)
            first_day = now.date() + timedelta(days=cmd == "tomorrow")
            count = 7 if cmd == "forecast" else 2 if cmd == "advice" else 1
            lines.append(f"Three-hour forecast (local): {label}")
            periods = 0
            for offset in range(count):
                day = first_day + timedelta(days=offset)
                if cmd == "today":
                    view_end = datetime.combine(day + timedelta(days=1), datetime.min.time())
                    day_slots = [slot for slot in slots if slot.end > now
                                 and slot.end - timedelta(hours=3) < view_end]
                else:
                    day_slots = [slot for slot in slots if slot.end.date() == day]
                if not day_slots:
                    continue
                start = day_slots[0].end - timedelta(hours=3)
                end = day_slots[-1].end
                period = f"{day} (covered {start:%Y-%m-%d %H:%M} to {end:%Y-%m-%d %H:%M})"
                lines.append(_format_owm_period(period, day_slots))
                periods += 1
                if cmd in ("today", "tomorrow"):
                    for slot in day_slots:
                        end = slot.end
                        start = end - timedelta(hours=3)
                        lines.append(_format_owm_period(
                            f"{start:%Y-%m-%d %H:%M} to {end:%Y-%m-%d %H:%M}", [slot],
                        ))
            if not periods:
                raise ValueError("no forecast slots for the requested days")
    except _DATA_ERRORS as error:
        raise _SourceError(f"invalid response from OpenWeatherMap: {error}") from error
    lines.extend([
        "Not cross-checked: Open-Meteo was unavailable.",
        "Weather data by OpenWeatherMap",
    ])
    return lines


def main() -> int:
    args = sys.argv[1:]
    if not args or args[0] not in ("now", "today", "tomorrow", "forecast", "advice"):
        print("Usage: weather.py [now|today|tomorrow|forecast|advice] [city]")
        return 1

    cmd = args[0]
    city_arg = " ".join(args[1:]) if len(args) > 1 else None
    try:
        lat, lon, label = resolve_target(city_arg)
    except _SourceError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    try:
        lines = _meteo_answer(lat, lon, label, cmd)
    except _SourceError as meteo_error:
        errors = [str(meteo_error)]
        if API_KEY:
            try:
                lines = _owm_answer(lat, lon, label, cmd)
            except _SourceError as owm_error:
                errors.append(str(owm_error))
            else:
                print("\n".join(lines))
                return 0
        for error in errors:
            print(f"Error: {error}", file=sys.stderr)
        return 1
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
