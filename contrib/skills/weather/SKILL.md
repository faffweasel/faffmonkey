---
name: weather
description: Current weather, today and tomorrow hour by hour, and a 7-day forecast from Open-Meteo, cross-checked against OpenWeatherMap when its key is set. Reads location from config/location.json. Use for weather, forecast, will-it-rain, temperature, what-to-wear, best-time-for-an-activity and travel weather questions. Its run action is the weather hazard sensor for the heartbeat.
metadata: '{"faffmonkey":{"requires":{"bins":["python3"]}}}'
actions: weather, run
---

## When to use

- "What's the weather?" / "temperature outside?" → `weather now`
- "Weather in [city]?" → `weather now <city>`
- "Will it rain today?" / "best time for a run today?" → `weather today`
- "What's tomorrow like?" → `weather tomorrow`
- "Will it rain this week?" / "forecast?" / "weather in [city] next week?" → `weather forecast [city]`
- "Should I bring a jacket / umbrella?" → `weather advice`, then advise from the data

For air quality questions, use the aqi skill, not this one.

## Commands

```
weather now [city]         current conditions (default city: config/location.json)
weather today [city]       the rest of today hour by hour, then the whole-day line
weather tomorrow [city]    tomorrow hour by hour, then the whole-day line
weather forecast [city]    seven whole days, starting today
weather advice [city]      current conditions, then today's and tomorrow's whole-day lines
```

An hourly line gives temperature, feels-like, rain chance, gusts, UV and conditions. A whole-day line gives the low and high, the feels-like range, the top rain chance, the precipitation total, the top gust, the top UV and the day's worst conditions (`worst:`). Times are the location's local time.

## Two sources

Open-Meteo answers every command. When `OPENWEATHERMAP_API_KEY` is set, OpenWeatherMap's forecast is compared with it, and each line naming both sources is a disagreement: one shows a hazard the other does not (rain or snow, thunderstorm, wind, heat, cold and ice), or a whole day's high or low differs by 3C or more. Where a disagreement touches the user's plans, say the forecast is uncertain there. A `Not cross-checked:` line means one source answered and says why. If Open-Meteo is down, OpenWeatherMap answers alone in three-hour periods.

## Location

Without a city, every command reads core location data from `config/location.json`, using `current`, or `home` when `current` is missing, and queries its `lat` and `lng` directly. Never write placeholders. If you do not know the coordinates, get them (`weather now <city>` geocodes the name and prints the point it used) or ask; leave the two fields out rather than guess.

Obtain real coordinates through geocoding or web search, then read and update `config/location.json`, preserving unrelated fields and entries. Save them as `lat` and `lng` on the entry for that place, then retry the query without a city.

## Giving advice

`advice` outputs data, not advice; the interpretation is yours. Ground it in:

- the `Observed:` line first: it names the time and the grid point the reading is for. If that point is far from the configured place, or the numbers contradict the season or what the user says they are feeling, say the reading is wrong and stop there; do not explain it away. Wrong weather advice before a long run is a health risk.
- feels-like vs actual temperature (wind chill: "12C but feels 8C, wear layers")
- the rain chance and its hours ("60% from 15:00, take an umbrella")
- wind speed and gusts (above ~8 m/s is genuinely windy)
- UV for time outside around midday
- any disagreement line that touches the plan

Keep the advice to a sentence or two grounded in the numbers, and keep the data credit lines when quoting output verbatim.

## Morning briefing

Run `weather today`. Give one short line: today's range and how it feels, plus rain timing or anything severe when there is some. Do not mention the two sources.

## Watching for bad weather

"Warn me before it rains" or "tell me if a storm is coming" is the sensor, not a HEARTBEAT.md line. Make sure a sensor job exists via cron-manager; reuse an existing sensor job:

```
add '{"id": "weather-sensor", "schedule": "*/15 * * * *", "skill": "weather", "session": "none", "deliver": {"mode": "none"}}'
```

The `run` action appends current conditions and the hazards ahead to `readings/weather.jsonl` and drops a heartbeat trigger when a hazard is first found within the next three hours: rain or snow at a 50% chance or more, any thunderstorm, gusts of 17 m/s or more, feels-like 40C or more, or 0C or below or freezing rain or drizzle. Each hazard warns once, naming its first hour and peak, and again only after it has cleared; the heartbeat wakes you with it. An alert notes when OpenWeatherMap disagrees or when nothing was cross-checked.

The lookahead and thresholds live in `skills-data/weather/config.json` (`lookahead_hours`, `precipitation_probability` as a percent, `gust_ms`, `heat_feels_like_c`, `cold_c`); the commands' disagreement lines use the same thresholds. To change one, read the file and merge that key into the existing JSON object, preserving the others; create the file only when it does not exist. Do not invoke `run` in conversation; the commands are the answers to questions.
