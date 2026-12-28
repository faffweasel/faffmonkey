# aqi: setup and configuration

Air quality data from the World Air Quality Index project (aqicn.org).
Stdlib-only.

## After installation

- Configure your location with real coordinates for nearby readings, or
  pin a station for current readings.
- Optional automation: schedule the `aqi-sensor` cron job to record readings.
  Threshold alerts also need a watch_threshold setting and the heartbeat
  enabled during the hours you want alerts. On-demand queries need no job.
- Ask your agent: "Set up AQI monitoring for my location and chosen alert
  threshold; use cron-manager and reuse an existing sensor job if present."
- Or configure the location, threshold and optional job yourself using the
  Setup and Sensor sections of HUMAN.md.

## Setup

1. Get a free API key: https://aqicn.org/data-platform/token/
2. Add it to `state/.env`:

   ```
   AQICN_API_KEY=your-token
   ```

   Then run `docker compose up -d`.

3. Configure your location in `workspace/config/location.json`, core data
   that location-aware skills read:

   ```json
   {
     "current": { "city": "Lisbon", "lat": 38.722, "lng": -9.139 }
   }
   ```

   Without a station pin, `current` reads the nearest station to these
   coordinates. `multi` explicitly compares stations within roughly 5km.
   If you move cities, update this file; every location-aware skill adapts
   automatically. Preserve existing fields when updating it.

## Station pinning

`aqi current` reads one station: the pinned station, otherwise the nearest
station to the configured coordinates. `aqi <city>` lets the API choose a
station for that city. `aqi multi` compares nearby stations and returns an
average and range. Find nearby stations with `aqi search <area>` and pin
the one you trust:

```
aqi pin 1451
```

(or tell the agent "pin station 1451"). From then on `aqi current`, which is
what the agent uses for a plain "what's the air like" and for the morning
briefing, reads that station. When the configured location is more than
50 km from the pinned station, as on a trip, `aqi current` reads the
nearest station instead; the pin applies again when you are back. The pin
lives in `skills-data/aqi/config.json`; `aqi unpin` clears it and restores
nearest-station selection.

## Sensor: readings and a threshold alert

`scripts/run.py` is the sensor entry point. On a `session: "none"` cron
job it appends the current reading (the station `aqi current` reads) to
`workspace/readings/aqi.jsonl`, kept for seven days, and drops a
heartbeat trigger the first time each day the AQI is above your
threshold. The heartbeat then wakes the agent with the reading and
your standing instructions, and it decides what to say.

1. Set the threshold in `skills-data/aqi/config.json` (the same file as
   the station pin), or tell the agent "warn me if the AQI goes above
   180":

   ```json
   {"watch_threshold": 180}
   ```

   This example is a single setting. Merge it into the existing JSON
   object, preserving `pinned_station` and all other keys. Use the example
   as the whole file only when creating a new configuration.

   Without it the sensor only records readings, which still lets the
   agent answer "how has the air been this week" from the file.

2. Add the job to `workspace/config/jobs.json`, or ask the agent:

   ```json
   {"id": "aqi-sensor", "schedule": "0 * * * *", "skill": "aqi",
    "session": "none", "deliver": {"mode": "none"}}
   ```

Once-a-day is recorded in `skills-data/aqi/watch.json`; delete it to
re-arm. The morning briefing still runs `aqi current` itself.
