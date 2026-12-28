---
name: aqi
description: Air quality lookups with station selection, multi-station aggregation, and per-pollutant breakdown. Use for any question about air quality, AQI, pollution, or whether outdoor activity is advisable.
metadata: '{"faffmonkey":{"requires":{"bins":["python3"],"env":["AQICN_API_KEY"]}}}'
actions: aqi, run
---

## When to use

- "AQI", "air quality", "how's the air" → `aqi current`
- "AQI in [city]" → `aqi <city>`
- "Which station is worst?" → `aqi multi`
- "AQI near [coordinates/place]" → `aqi geo <lat> <lng>`
- "Should I run outside?" → `aqi current`, then advise from that station's reading
- "AQI forecast" → `aqi <city> forecast` using the configured city name

## Commands

```
aqi <city>              AQI for a city (API picks the station)
aqi <city> forecast     3-5 day forecast (PM2.5, PM10, O3)
aqi search <keyword>    find stations in an area (returns UIDs)
aqi station <uid>       AQI from a specific station without changing the pin
aqi geo <lat> <lng>     nearest station to coordinates
aqi multi               all stations near the configured location, with min/max/avg
aqi current             the pinned station, otherwise nearest to configured coordinates
aqi pin <uid>           make a station the default that current uses; aqi pin shows it
aqi unpin               clear the pin
```

**Use `aqi current` whenever the user asks about air quality without naming a place or station**, including outdoor-activity questions and the morning briefing. It returns one station: the pinned station if set and within 50 km of the configured coordinates, otherwise the nearest station to them. When the user is away from the pinned station, the output says so; report only the reading returned, not the pinned place. Name the station rather than presenting its reading as a citywide average. Use `multi` only when the user asks for a station comparison or area overview. When the user says which station they trust, `aqi pin <uid>` records it in this skill's data directory and it survives restarts. If the pinned station fails, report the error; do not silently replace it or average other stations.

Unpinned `current` and `multi` read core location data from `config/location.json`. If the location or its coordinates are missing, establish the user's current place from the conversation or existing workspace configuration; ask if it is unknown or ambiguous. Obtain real coordinates through geocoding or web search, then read and update `config/location.json`, preserving unrelated fields and entries. Use `current.lat` and `current.lng` for the current place; never guess or use `0,0` as a placeholder. Retry the AQI query after saving. If coordinates cannot be obtained, explain the blocker rather than inventing a reading.

`search` requires an explicit keyword; it has no default city.

## Watching the AQI

For "Tell me if the AQI goes above 180", configure the sensor:

1. Read `skills-data/aqi/config.json` with `file_read`. If it exists, preserve every key, including `pinned_station`, and set only `watch_threshold` to `180`. Use `file_edit`, or merge the change into the complete JSON object before using `file_write`, which overwrites by default. Create `{"watch_threshold": 180}` only when the file does not exist. If the existing file cannot be read or is not a valid JSON object, report the problem without replacing it. Do not append a second JSON object.
2. Make sure an hourly sensor job exists via cron-manager; reuse an existing sensor job:

```
add '{"id": "aqi-sensor", "schedule": "0 * * * *", "skill": "aqi", "session": "none", "deliver": {"mode": "none"}}'
```

The `run` action then appends each reading to `readings/aqi.jsonl` and drops a heartbeat trigger the first time a day the AQI is above the threshold; the heartbeat wakes you with it. Do not invoke `run` in conversation; `aqi current` is the answer to "what's the air like".

## Morning briefing

Run `aqi current`. Report it only if it matters: silent up to 100, a brief note above 100, a strong recommendation above 150.

## Interpreting output

Levels: 0-50 Good, 51-100 Moderate, 101-150 Unhealthy for sensitive groups, 151-200 Unhealthy, 201-300 Very unhealthy, 301+ Hazardous.

Interpret the output actually returned:

- A single-station result has one AQI value, a station name, measurement time and pollutant details. Use that AQI for advice; do not invent an average, range or worst station.
- A `multi` result can include an average, min/max range and best/worst stations. Mention those only when returned, label the average as an average of reporting stations, and note wide variation when the returned max minus min exceeds 50. Do not imply one station represents the whole city.
- Errors, missing values and "no numeric AQI readings" are unavailable data, not clean air.

Apply these thresholds to the single-station AQI, or to the returned average for an explicit `multi` query:

- AQI ≤ 100: fine for most people; mention sensitive groups above 50
- AQI > 100: advise limiting outdoor exertion
- AQI > 150: advise against outdoor exercise

Quote the dominant pollutant and measurement time when precision matters.
