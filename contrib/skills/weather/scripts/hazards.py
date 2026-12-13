"""Weather hazard rules and forecast cross-checking."""

import json
import math
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path


@dataclass
class _HazardThresholds:
    lookahead_hours: int = 3
    precipitation_probability: float = 50
    gust_ms: float = 17
    heat_feels_like_c: float = 40
    cold_c: float = 0


def _load_thresholds(workspace: Path) -> _HazardThresholds:
    skill_data = Path(os.environ.get("SKILL_DATA") or workspace / "skills-data" / "weather")
    defaults = _HazardThresholds()
    try:
        config = json.loads((skill_data / "config.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return defaults
    return _HazardThresholds(
        lookahead_hours=int(config.get("lookahead_hours", defaults.lookahead_hours)),
        precipitation_probability=float(config.get(
            "precipitation_probability", defaults.precipitation_probability,
        )),
        gust_ms=float(config.get("gust_ms", defaults.gust_ms)),
        heat_feels_like_c=float(config.get("heat_feels_like_c", defaults.heat_feels_like_c)),
        cold_c=float(config.get("cold_c", defaults.cold_c)),
    )


@dataclass
class _Conditions:
    low: float
    high: float
    feels_like: float
    precipitation: float
    gust: float
    thunderstorm: bool
    freezing: bool


@dataclass
class _ForecastSlot:
    end: datetime
    conditions: _Conditions
    entry: dict


@dataclass
class _HazardPeriod:
    label: str
    conditions: _Conditions
    snow: bool


def _hazard_outlooks(
    periods: list[_HazardPeriod], thresholds: _HazardThresholds,
) -> dict[str, str]:
    outlooks = {}
    for index, period in enumerate(periods):
        conditions = period.conditions
        for hazard, active, _ in _hazards(conditions, thresholds):
            if not active or hazard in outlooks:
                continue
            if hazard == "thunderstorm":
                outlooks[hazard] = f"Thunderstorm from {period.label} local"
                continue
            if hazard == "rain or snow":
                name = "Snow likely" if period.snow else "Rain likely"
                first = f"{conditions.precipitation:g}%"
                peak = max(periods, key=lambda item: item.conditions.precipitation)
                value = f"{peak.conditions.precipitation:g}%"
            elif hazard == "wind":
                name = "Wind"
                first = f"gusts {conditions.gust:g} m/s"
                peak = max(periods, key=lambda item: item.conditions.gust)
                value = f"{peak.conditions.gust:g} m/s"
            elif hazard == "heat":
                name = "Heat"
                first = f"feels like {conditions.feels_like:g}C"
                peak = max(periods, key=lambda item: item.conditions.feels_like)
                value = f"{peak.conditions.feels_like:g}C"
            else:
                name = "Cold and ice"
                first = f"{conditions.low:g}C"
                if conditions.freezing:
                    first += ", freezing precipitation"
                peak = min(periods[index:], key=lambda item: item.conditions.low)
                value = f"{peak.conditions.low:g}C"
            outlooks[hazard] = (
                f"{name} from {period.label} ({first}, peaking {value} at {peak.label}) local"
            )
    return outlooks


def _meteo_conditions(data: dict, index: int) -> _Conditions:
    temperature = float(data["temperature_2m"][index])
    code = float(data["weather_code"][index])
    return _Conditions(
        temperature, temperature, float(data["apparent_temperature"][index]),
        float(data["precipitation_probability"][index]), float(data["wind_gusts_10m"][index]),
        95 <= code <= 99, code in (56, 57, 66, 67),
    )


def _owm_conditions(entry: dict) -> _Conditions:
    code = float(entry["weather"][0]["id"])
    temperature = float(entry["main"]["temp"])
    return _Conditions(
        temperature, temperature, float(entry["main"]["feels_like"]),
        float(entry.get("pop", 0)) * 100, float(entry.get("wind", {}).get("gust", 0)),
        200 <= code <= 232, code == 511,
    )


def _combine_conditions(conditions: list[_Conditions]) -> _Conditions:
    return _Conditions(
        min(item.low for item in conditions), max(item.high for item in conditions),
        max(item.feels_like for item in conditions), max(item.precipitation for item in conditions),
        max(item.gust for item in conditions), any(item.thunderstorm for item in conditions),
        any(item.freezing for item in conditions),
    )


def _hazards(
    conditions: _Conditions, thresholds: _HazardThresholds,
) -> list[tuple[str, bool, str]]:
    return [
        ("rain or snow", conditions.precipitation >= thresholds.precipitation_probability,
         f"{conditions.precipitation:g}% chance"),
        ("thunderstorm", conditions.thunderstorm,
         "thunderstorm" if conditions.thunderstorm else "no thunderstorm"),
        ("wind", conditions.gust >= thresholds.gust_ms, f"gusts {conditions.gust:g} m/s"),
        ("heat", conditions.feels_like >= thresholds.heat_feels_like_c,
         f"feels like {conditions.feels_like:g}C"),
        ("cold and ice", conditions.low <= thresholds.cold_c or conditions.freezing,
         f"{conditions.low:g}C, "
         + ("freezing precipitation" if conditions.freezing else "no freezing precipitation")),
    ]


def _rain_disagrees(meteo: float, owm: float, threshold: float) -> bool:
    if (meteo >= threshold) == (owm >= threshold):
        return False
    gap = abs(meteo - owm)
    # Fraction-to-percent conversion can introduce floating-point noise at the boundary.
    return gap >= 30 or math.isclose(gap, 30)


def _disagreements(
    period: str, meteo: _Conditions, owm: _Conditions, thresholds: _HazardThresholds,
    *, complete_day: bool = False,
) -> list[str]:
    lines = []
    for (hazard, meteo_hazard, meteo_text), (_, owm_hazard, owm_text) in zip(
        _hazards(meteo, thresholds), _hazards(owm, thresholds), strict=True,
    ):
        disagrees = meteo_hazard != owm_hazard
        if hazard == "rain or snow":
            disagrees = _rain_disagrees(
                meteo.precipitation, owm.precipitation, thresholds.precipitation_probability,
            )
        if disagrees:
            lines.append(
                f"  {period}, {hazard}: Open-Meteo {meteo_text}; OpenWeatherMap {owm_text}"
            )
    if complete_day:
        for name, meteo_temp, owm_temp in [
            ("high", meteo.high, owm.high), ("low", meteo.low, owm.low),
        ]:
            if abs(meteo_temp - owm_temp) >= 3:
                lines.append(
                    f"  {period}, {name}: Open-Meteo {meteo_temp:g}C; "
                    f"OpenWeatherMap {owm_temp:g}C"
                )
    return lines


def _local(ts: int, offset_seconds: int) -> datetime:
    return datetime.fromtimestamp(ts, tz=timezone(timedelta(seconds=offset_seconds)))


def _forecast_slots(forecast: dict) -> list[_ForecastSlot]:
    slots = [_ForecastSlot(
        _local(entry["dt"], forecast["city"]["timezone"]).replace(tzinfo=None),
        _owm_conditions(entry), entry,
    ) for entry in forecast["list"]]
    if not slots:
        raise ValueError("no forecast slots")
    return sorted(slots, key=lambda slot: slot.end)


def _cross_check(
    hours: list[tuple[datetime, _Conditions]],
    slots: list[_ForecastSlot], days: list[str], first_hour: int | None,
    workspace: Path,
) -> list[str]:
    thresholds = _load_thresholds(workspace)
    lines = []
    if first_hour is not None:
        midnight = datetime.fromisoformat(days[0])
        view_start = midnight + timedelta(hours=first_hour)
        view_end = midnight + timedelta(days=1)
        for slot in slots:
            end = slot.end
            start = end - timedelta(hours=3)
            if end <= view_start or start >= view_end:
                continue
            conditions = [item for stamp, item in hours if start < stamp <= end]
            if not conditions:
                continue
            period = f"{start:%Y-%m-%d %H:%M} to {end:%Y-%m-%d %H:%M} local"
            lines.extend(_disagreements(
                period, _combine_conditions(conditions), slot.conditions, thresholds,
            ))
    for day in days:
        day_slots = [slot for slot in slots if slot.end.date().isoformat() == day]
        if not day_slots:
            continue
        complete_day = len(day_slots) == 8
        conditions = [item for stamp, item in hours if any(
            slot.end - timedelta(hours=3) < stamp <= slot.end for slot in day_slots
        )]
        if not conditions:
            continue
        start = day_slots[0].end - timedelta(hours=3)
        end = day_slots[-1].end
        period = f"{day} (covered {start:%Y-%m-%d %H:%M} to {end:%Y-%m-%d %H:%M})"
        lines.extend(_disagreements(
            period, _combine_conditions(conditions),
            _combine_conditions([slot.conditions for slot in day_slots]),
            thresholds,
            complete_day=complete_day,
        ))
    return lines
