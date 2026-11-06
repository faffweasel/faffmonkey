# cron-manager: setup and notes

Lets the agent schedule and manage its own recurring jobs and one-shot
reminders. No setup required; jobs live in `workspace/config/jobs.json`
and the scheduler picks up changes automatically.

## Managing jobs from the host

- `docker compose exec faffmonkey faff cron list`: all jobs with next fire times
- `docker compose exec faffmonkey faff cron run <jobId>`: run a job immediately
- `docker compose exec faffmonkey faff cron history <jobId>`: recent runs with outcomes

You can also edit `workspace/config/jobs.json` directly; `faff doctor`
validates it.

## Session modes and cost

- `none` runs a skill script with no LLM call: zero tokens. Use it for
  data collection and watchdogs.
- `isolated` and `main` are single completions: one LLM call, no tools.
- `agent` is a full tool-capable turn: it can invoke skills and write
  files, so it costs the most. It is ephemeral by design: no session is
  stored, and anything that would normally ask for permission is denied.
  The job's `model` field routes the entire turn, so a dedicated model
  slot can serve a specific job.

## Scheduling behaviour

- All times (cron expressions and `at` datetimes) are interpreted in your
  configured timezone with correct DST handling. A `0 2 * * *` job fires
  at 2am local year-round; if a spring-forward skips the target minute,
  the job fires at the next valid minute after the transition.
- Jobs scheduled at minute 0 of any hour get a deterministic offset of
  0–299 seconds, derived from the job ID, to avoid hammering the provider
  at the top of the hour. Schedule at minute 1 to bypass the stagger.
- Failed jobs retry with exponential backoff. One-shot (`at`) jobs are
  removed only after a successful run; check `faff cron history` if one
  appears stuck.

## Failure messages

Top-level `on_failure` in `state/config.json` defaults to
`{"alert_after": 1, "remind_every_hours": 24}`. In each job in
`workspace/config/jobs.json`, put `on_failure` beside `deliver` to override
either key. Missing keys inherit the agent default; nightly rollover
always uses the agent default. Values must be non-negative integers,
excluding booleans. Both `add` and `update` validate them.

"Never tell me if dreaming fails", the job field is:

```json
"on_failure": {"alert_after": 0}
```

"Tell me at once, remind hourly", the job field is:

```json
"on_failure": {"alert_after": 1, "remind_every_hours": 1}
```

The first message follows `alert_after` consecutive failures. Reminders
occur only on a later failure at least `remind_every_hours` hours since the last
message. `alert_after: 0` silences failure, reminder and recovery messages;
`remind_every_hours: 0` disables only reminders. Success after an alerted
streak reports recovery and the failed-run count. Shorter streaks end
silently. Counts and reminder timing survive restarts.

Messages go through the heartbeat while it is enabled and within active
hours. These settings do not affect job-output delivery, missed-fire
alerts or rejected-job alerts. An `update` replaces the whole `on_failure`
object; setting it to `null` removes the override.
