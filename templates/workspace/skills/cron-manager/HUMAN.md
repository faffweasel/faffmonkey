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
- `isolated` and `main` are single completions: normally one LLM call,
  no tools.
- `agent` is a full tool-capable turn: it can invoke skills and write
  files, so it costs the most. It is ephemeral by design: no session is
  stored, and anything that would normally ask for permission is denied.
  The job's `model` field routes the entire turn, so a dedicated model
  slot can serve a specific job.

## Failure messages

Put `on_failure` beside `deliver` in a job to override the agent default
in `state/config.json`.

"Never tell me if dreaming fails", the job field is:

```json
"on_failure": {"alert_after": 0}
```

"Tell me at once, remind hourly", the job field is:

```json
"on_failure": {"alert_after": 1, "remind_every_hours": 1}
```

An `update` replaces the whole `on_failure` object; setting it to `null`
removes the override.

Scheduling, retries and failure alerts are described in
`docs/operating.md` ("Cron") and `docs/configuration.md` ("on_failure")
in the faffmonkey repo.
