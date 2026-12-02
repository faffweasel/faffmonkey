---
name: heartbeat
description: A zero-token script runs health checks, collects triggers dropped by sensor skills and the latest readings, and wakes you (an agent turn with tools) only when there is a trigger. A sensor skill makes the heartbeat notice something by dropping a trigger file.
actions: run
metadata: '{"faffmonkey":{"requires":{"bins":["python3"]}}}'
---

## When to use

When the user asks you to watch for something:

- **Needs a reading from the world** (air quality, weather, a price, an inbox, a feed): a sensor skill on a `session: "none"` cron job, via cron-manager. The sensor writes readings and drops a trigger when its rule fires; the heartbeat wakes you with it. If the skill has no `run` action, say so; do not put the watch in HEARTBEAT.md, the heartbeat cannot check anything itself.
- **How to weigh things, or when to stay quiet**: a line in `HEARTBEAT.md`.
- **At a fixed time**: cron-manager.

## Trigger files, for sensor skills

A sensor drops `skills-data/heartbeat/triggers.d/<source>-<key>.json`:

```json
{"at": "2026-08-29T15:00:00+07:00", "source": "aqi", "kind": "alert",
 "text": "AQI 192, above your 180 threshold"}
```

`kind` is `alert` (a line was crossed), `occasion` (something is due) or `new` (something appeared). Only `text` is required. Write the same key again rather than adding files. The scheduler deletes a trigger after the wake that handles it; the sensor's own state (last alerted, last condition, seen ids) decides when it drops the next one. Record that state before writing the trigger, so a failed wake cannot cause a re-alert loop.

## Readings, for sensor skills

A sensor appends one line per run to `workspace/readings/<source>.jsonl`:

```json
{"at": "2026-08-29T15:00:00+07:00", "summary": "AQI 192 at Hoan Kiem, PM2.5", "data": {"aqi": 192}}
```

The last line is the latest; keep about seven days. The watchdog puts the last line of every file into the wake prompt, so you see the state of the world without a tool call; `file_read` the file for history.
