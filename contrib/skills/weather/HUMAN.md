# weather: setup and configuration

Current weather and forecasts from Open-Meteo, which needs no key,
cross-checked against OpenWeatherMap's free plan when you add its key.
Stdlib only.

## After installation

- Configure your default location with real coordinates, or name a city
  when asking for weather.
- Optional: add an OpenWeatherMap key, so forecasts are cross-checked and
  the sensor still answers when Open-Meteo is down.
- Optional automation: schedule the `weather-sensor` cron job to record
  readings and warn of rain or snow, thunderstorms, wind, heat, and cold
  and ice. Alerts need the heartbeat enabled during the hours you want
  them. On-demand queries need no job.
- Ask your agent: "Set up weather monitoring and alerts for my location;
  use cron-manager and reuse an existing sensor job if present."
- Or configure the location and optional job yourself using the Setup and
  Sensor sections of HUMAN.md.

## Setup

1. Set your default location in `workspace/config/location.json`, core data
   that the weather, aqi and timezone skills read:

   ```json
   {
     "current": { "city": "Hanoi", "lat": 21.028, "lng": 105.854 }
   }
   ```

   Named cities in queries are geocoded, so the location file is only the
   default. `lat`/`lng` must be real; never write placeholders. The
   `Observed:` line in `now` output names the time and the grid point
   Open-Meteo used.

2. Optional: get a free OpenWeatherMap key at https://openweathermap.org/appid
   and add it to `state/.env`:

   ```
   OPENWEATHERMAP_API_KEY=...
   ```

   Then run `docker compose up -d`.

   Without it, every answer comes from Open-Meteo alone and says it was
   not cross-checked.

## Sensor: readings and hazard alerts

`scripts/run.py` is the sensor entry point. On a `session: "none"` cron
job it appends current conditions and the hazards in the next few hours
to `workspace/readings/weather.jsonl` (seven days kept), and drops a
heartbeat trigger, one file per hazard, when a hazard is first found.
Open-Meteo decides. With a key, an alert notes when OpenWeatherMap's
forecast disagrees, and when Open-Meteo is down OpenWeatherMap answers
alone. A hazard warns once when it starts and again only after a run that
no longer finds it, so a shower in the morning and another in the evening
are two warnings, and a showery afternoon is one. When no source answers,
nothing is saved.

```json
{"id": "weather-sensor", "schedule": "*/15 * * * *", "skill": "weather",
 "session": "none", "deliver": {"mode": "none"}}
```

Tuning, all optional, in `skills-data/weather/config.json`; these are the
defaults:

```json
{"lookahead_hours": 3, "precipitation_probability": 50, "gust_ms": 17,
 "heat_feels_like_c": 40, "cold_c": 0}
```

`precipitation_probability` is a percent. A thunderstorm and freezing rain
or drizzle always count, with no setting. The same thresholds decide the
disagreement lines in `today`, `tomorrow`, `forecast` and `advice`; for rain
or snow, there and in alerts, the two chances must also be at least 30
points apart. Without the file the defaults apply; a file that is not valid JSON, or a value that
is not a number, stops the sensor, and any command that cross-checks, with
an error. Which hazards have already
warned is in `skills-data/weather/watch.json`.

Every 15 minutes is 96 Open-Meteo calls a day, plus 96 OpenWeatherMap
forecast calls with a key. Open-Meteo's free API allows 10,000 calls a day
for non-commercial use; OpenWeatherMap's free plan allows 60 a minute and
1,000,000 a month. A command makes one Open-Meteo call, two with a city
name, and with a key one OpenWeatherMap call, except `now`.

## Notes

- Weather data by Open-Meteo.com (CC BY 4.0) and, when the key is set,
  OpenWeatherMap (ODbL).
