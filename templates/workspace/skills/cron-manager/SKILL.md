---
name: cron-manager
description: Schedule, list, and manage recurring tasks, one-shot reminders and watches. Use when the user says 'every morning', 'remind me on Tuesday', 'check X daily', 'tell me if X goes above Y', or wants to automate any periodic task. When the reminders skill is installed, simple reminders go there. Also use to list, change, disable, re-enable, or remove existing jobs, and to check whether a job has been running.
metadata: '{"faffmonkey":{"requires":{"bins":["python3"]}}}'
actions: list, add, update, remove, disable, enable, history, status
---

## When to use

Do not use for running jobs manually; the user runs `docker compose exec faffmonkey faff cron run <jobId>`.

**Cron vs heartbeat:** tasks at a fixed time ("7am briefing", "Friday wrap-up", "remind me at 4") are cron jobs. Watches ("tell me if the AQI goes above 180", "warn me before it rains") are sensor jobs: a `session: "none"` job on a skill with a `run` script that records readings and drops a trigger for the heartbeat when its rule fires; the heartbeat then wakes you with the reading to decide what to say. Set the sensor's threshold in its own config (its SKILL.md says where) and add the job (see the sensor example below). How to weigh things and when to stay quiet go in HEARTBEAT.md, not here.

## Actions

Call this skill with `skill_invoke`'s `args` list rather than `input`.
Only `add` and `update` take JSON payloads. Structured arguments preserve
each payload as one string without shell quoting; `input` is split with
shell quoting rules, which can reject or strip apostrophes in prompts
such as "today's word".

**list**, show all jobs with id, schedule, session mode, enabled status, delivery channel, and prompt/skill summary:

```
args: ["list"]
```

**add**, validate a job JSON object and append it to the schedule. Rejects duplicate ids, bad cron expressions, and invalid field combinations:

```
args: ["add", "{\"id\": \"...\", \"schedule\": \"...\", \"prompt\": \"...\"}"]
```

**update**, change fields on an existing job in place. Pass the id and a JSON object with only the fields to change; a `null` value removes a field. The result is validated like `add`. The id cannot be changed. Use this to change a schedule, prompt, model or delivery channel; never disable-and-add:

```
args: ["update", "heartbeat", "{\"schedule\": \"*/30 * * * *\"}"]
args: ["update", "heartbeat", "{\"deliver\": {\"mode\": \"announce\", \"channel\": \"telegram\"}}"]
```

**remove**, delete a job by id:

```
args: ["remove", "old-reminder"]
```

**disable** / **enable**, toggle a job by id without deleting it:

```
args: ["disable", "daily-summary"]
args: ["enable", "daily-summary"]
```

**history**, the last recorded runs of a job, newest first, with status, duration and the reason for any skip or error. Optional limit, default 10, max 50. Logs retain up to 14 days and at most 2,000 rows per job. No rows means no recorded runs, not proof the job never came due: older logs expire, and heartbeat ticks with nothing to wake for write no row. `skipped` rows name the cause. A `success` row does not prove a message was delivered; check the delivery settings and whether the job answered NO_REPLY:

```
args: ["history", "heartbeat"]
args: ["history", "heartbeat", "25"]
```

**status**, what has been happening across all jobs: the last 10 runs of any job, newest first, with status, duration and the reason for any skip or error; when the heartbeat last ticked and its last logged run; and the provider and model of each model slot. Use it first when something scheduled failed or never arrived; then `history` for the job it points to. Nightly rollover's runs appear under the id `rollover`. It reads the same logs as `history`:

```
args: ["status"]
```

## Job fields

| Field | Required | Default | Description |
|---|---|---|---|
| `id` | Yes | | Unique, 1–63 ASCII characters: start with a letter or digit, followed by letters, digits, dots, underscores or hyphens. |
| `schedule` | One of `schedule`/`at` | | Cron expression (5 fields: min hour dom month dow), user timezone. |
| `at` | One of `schedule`/`at` | | One-shot datetime (`YYYY-MM-DD HH:MM`), user timezone. Auto-deletes on success. |
| `prompt` | One of `prompt`/`skill` | | Instruction for the agent. Required for `isolated`, `main`, and `agent` sessions. |
| `skill` | One of `prompt`/`skill` | | Skill to run directly. Required for `none` sessions. The skill must have a `run` script; that is what a `none` session executes. |
| `session` | No | `agent` | See session modes below. Set it explicitly: the default is tool-capable and costs more than `isolated`. The `main` session is the one live conversation shared by every channel. |
| `context` | No | (none) | `"heartbeat"` for the heartbeat job: wakes the agent (an `agent` turn) only when there are triggers. One such job exists; do not add another. |
| `model` | No | `routing.cron_default` | Any model slot configured in `state/config.json`, commonly `main` or `cheap`. Slots are user-defined, so this is not a fixed list. Ignored for `none`. |
| `deliver` | No | `{"mode": "announce"}` | See delivery modes below. |
| `on_failure` | No | Agent default | Object with `alert_after` and/or `remind_every_hours`, non-negative integers, never booleans. Each missing key inherits top-level `on_failure` in `state/config.json`, defaulting to `1` and `24`. |
| `catch_up_minutes` | No | (none) | Integer 1–1440, never a boolean or string. Scheduled non-heartbeat jobs only. Omit or set `null` for no window; a null update removes the key. |
| `require_reply` | No | `false` | Boolean; `null` is the same as omitted. Scheduled non-heartbeat jobs only. With `true`, `NO_REPLY` fails with no output, following normal failure alerts and catch-up retries. |
| `enabled` | No | `true` | Set `false` to disable without deleting. |

Set `require_reply: true` on a job that must always say something, such as the morning briefing. Never set it on a job that may rightly have nothing to report, such as digests, word-daily or reminders.

With `catch_up_minutes`, failed runs retry on backoff until the window closes,
measured from the scheduled fire. Failure and missed-run alerts wait until
then; one exhausted window counts as one failure for `on_failure`. The owed
fire and last error survive restarts. A transient send failure resends kept
text without rerunning the model, after the window closes too. A missing
channel is a permanent delivery error. Without the field, behaviour is
unchanged.

Every retry costs a model call, so the field is not a default. Add it when
the user says a job must not be missed, and to a repeating reminder job.
When a job's failure alert reaches you, offer to add it.

**Session modes:**

| Mode | Behaviour | When to use |
|---|---|---|
| `isolated` | Fresh context, cron bootstrap, single completion. No tools. | Independent runs: summaries, checks, reminders. |
| `main` | Runs in the active main session with full conversation context. No tools. Output appears in the conversation. | Jobs that must reference the ongoing conversation. |
| `agent` | Ephemeral tool-capable session: can invoke skills, read and write files, run shell. Fresh context, nothing persisted, permission prompts auto-denied, standard loop budgets apply. `model` routes the whole turn. | Default. Any job that needs tools or skill invocation: composing from skill output, writing files, multi-step work. |
| `none` | No agent, no LLM call. Runs the skill's `run` script directly via subprocess. Zero tokens. Fails if the skill has no `run` script. With `announce`, the script's output is the message, with its attachment lines removed and their files attached; `NO_REPLY` sends neither text nor files. | Sensors, reminders, decay and indexing scripts. |

Only `agent` can use tools. If the prompt asks the agent to invoke a skill or touch files, the session must be `agent`; in `isolated` or `main` it will have no tools and can only answer from context.

**Delivery modes:**

| Mode | Behaviour |
|---|---|
| `announce` | Send output to a channel. Requires `deliver.channel`: a channel name (`"telegram"`) or `"last"`, the channel the user most recently spoke on. Prefer `"last"` unless the user names a channel. |
| `none` | Internal only; output is logged, nothing sent. |

If the user is meant to read what the job produces (a reminder, a daily word, a briefing, a report), it must be `announce`. `none` is for jobs whose product is a file or a data update: watchdogs, indexers. A job that ran "successfully" with `none` and a user asking why nothing arrived is the sign you picked wrong; `update` the deliver block.

If the agent's output is exactly `NO_REPLY`, delivery is suppressed even in announce mode. Use for conditional delivery: "Only respond if something needs attention, otherwise reply with NO_REPLY."

**Failure messages:** `alert_after` consecutive failures sends the first
alert. Later failed runs send reminders only after `remind_every_hours` hours
since the last message. Success reports recovery with the failed-run count
only if the streak alerted. `alert_after: 0` silences all three kinds of
message; `remind_every_hours: 0` disables only reminders. Timing and counts
survive restarts. These are heartbeat triggers, separate from delivery of
the job's output. Missed-fire and rejected-job alerts are unaffected.
Rollover uses the agent default and is not a configurable job here.
`update` replaces the whole `on_failure` object; `null` removes it to
restore agent defaults.

## Examples

"Never tell me if dreaming fails" (update the existing job):

```
args: ["update", "dreaming", "{\"on_failure\": {\"alert_after\": 0}}"]
```

"Tell me at once if backup fails, remind hourly":

```
args: ["update", "backup", "{\"on_failure\": {\"alert_after\": 1, \"remind_every_hours\": 1}}"]
```

Daily summary (agent session for live lookups, cheap model, announced):

```
args: ["add", "{\"id\": \"daily-summary\", \"schedule\": \"0 7 * * *\", \"prompt\": \"Check AQI for Hanoi and summarise top posts on r/LocalLLaMA.\", \"session\": \"agent\", \"model\": \"cheap\", \"deliver\": {\"mode\": \"announce\", \"channel\": \"last\"}}"]
```

One-shot reminder (auto-deletes after success):

```
args: ["add", "{\"id\": \"visa-reminder\", \"at\": \"2026-05-15 09:00\", \"prompt\": \"Remind me about the visa appointment tomorrow.\", \"session\": \"isolated\", \"deliver\": {\"mode\": \"announce\", \"channel\": \"last\"}}"]
```

Tool-capable job (agent session, invokes skills):

```
args: ["add", "{\"id\": \"morning-weather\", \"schedule\": \"0 7 * * *\", \"prompt\": \"Run weather advice and fold anything notable into a short greeting.\", \"session\": \"agent\", \"model\": \"cheap\", \"deliver\": {\"mode\": \"announce\", \"channel\": \"last\"}}"]
```

Sensor (no LLM; the skill's `run` script records a reading and drops a heartbeat trigger when its rule fires; the heartbeat does the talking):

```
args: ["add", "{\"id\": \"aqi-sensor\", \"schedule\": \"0 * * * *\", \"skill\": \"aqi\", \"session\": \"none\", \"deliver\": {\"mode\": \"none\"}}"]
```

Reminders (no LLM; the script prints `NO_REPLY` or the reminder, and only the reminder is delivered):

```
args: ["add", "{\"id\": \"reminder-check\", \"schedule\": \"*/5 * * * *\", \"skill\": \"reminders\", \"session\": \"none\", \"deliver\": {\"mode\": \"announce\", \"channel\": \"last\"}}"]
```

## Limitations

- **Cron OR-semantics gotcha:** when both day-of-month and day-of-week are non-wildcard, standard cron matches either, not both. `0 9 15 * 1` fires on the 15th AND every Monday. Keep one of the two fields as `*`.
- **Same-minute jobs:** jobs due in the same minute run one after another, so a long agent job starts late behind another. Give it a minute of its own.
- **One-shot retry:** a failed `at` job stays in the schedule and retries with backoff; it only auto-deletes on success.
- All times are interpreted in the user's timezone with DST handled correctly.
