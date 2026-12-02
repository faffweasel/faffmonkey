# heartbeat: setup and notes

One cron job that costs nothing while nothing is happening. Scripts
decide whether to wake the agent; the agent decides what to say.

## How it works

Every tick of the `heartbeat` job (every five minutes by default):

1. **Watchdog** (this skill's `run` action, no model call). Runs its
   health check (the morning routine ran before its deadline),
   then reads every trigger in `skills-data/heartbeat/triggers.d/` and
   the last line of every `workspace/readings/*.jsonl`. Writes
   `triggers.json` with status `clean` or `attention`.
2. **Clean**: the tick ends. No model, no log row.
3. **Attention**: one agent turn with tools, on the job's `model`
   (`routing.cron_default` if it has none). Its prompt is the job's
   prompt, the triggers, the latest readings, `HEARTBEAT.md`, and what
   the heartbeat has sent in the last two days. It replies with
   one message or `NO_REPLY`. The triggers it saw are then deleted.

Health-check triggers are raised once per day (`reported.json`).
Rollover reports changes to `memory/issues.md` through the same trigger
tray: new issues, repeats with their count, and reopened issues. The
heartbeat passes on each issue listed, one line each.
Sensor triggers are raised whenever a sensor drops one; the sensor's
own state decides how often that is.

## Setup

`workspace/HEARTBEAT.md` is standing instructions: how to weigh what
the heartbeat finds and when to stay quiet. It is read only on a wake,
so it costs nothing while quiet. The template is a reasonable start;
add your own preferences ("I don't run above 32C", "never message me
about the AQI twice in a day") in plain English.

The deadline for the health check lives in
`skills-data/heartbeat/config.json` (all optional, defaults shown):

```json
{
  "morning_deadline_hour": 8
}
```

The job, in `workspace/config/jobs.json`. `faff init` writes it alongside
the morning and preconscious-decay jobs; this is what it writes:

```json
{
  "id": "heartbeat",
  "schedule": "*/5 9-21 * * *",
  "prompt": "The heartbeat woke you because something needs a decision. Below are the triggers that woke you, the latest sensor readings, your standing instructions from HEARTBEAT.md, and what you have already sent recently. Decide whether the user should hear anything now. If so, write it plainly as one message. If not, respond with exactly NO_REPLY.",
  "context": "heartbeat",
  "session": "agent",
  "model": "cheap",
  "deliver": {"mode": "announce", "channel": "last"}
}
```

The hours in its schedule (`9-21` above) are when it may message you;
`faff init` asks for them. To pause it, disable the job.

## Writing a sensor

To write your own sensor, see `docs/skills.md`, Sensor skills, in the
faffmonkey repo. The contrib `aqi` and `weather` skills are worked
examples.

## Notes

- The watchdog never sends anything; it only writes `triggers.json`.
  The tick runs it, so it needs no job of its own.
- Messages the heartbeat delivers are remembered in
  `state/cron-state.json` (last ten, two days) and shown to the next
  wake, so "already said" is evidence rather than memory.
- A failed wake or send keeps its triggers, and the next wake writes a
  fresh message; so does `faff cron run heartbeat`. A wake whose announce
  channel is missing or not configured loses its message; the sensor
  drops a fresh trigger when its rule next fires.
