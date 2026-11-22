# Operating faffmonkey

Day-to-day use once the install in [installation.md](installation.md)
is done: running it, talking to it, cron and heartbeat, upgrading,
backups, and what is yours versus the repo's.

While the agent is up, use `docker compose exec faffmonkey faff <command>`
inside its container; use `docker compose run --rm faffmonkey faff <command>`
only when it is not running, for the first `faff init` and `faff setup provider`
before `docker compose up -d`, or after `docker compose stop`.
Commands shown as `./bin/faff ...` run the checkout's code on the host,
outside the container, because `extensions/` is read-only in the
container. Use `./bin/faff` only for the commands these docs show with it.
Runtime commands (`chat`, `run`, `cron run`) go through
`docker compose exec`; started with `./bin/faff`, they run the agent's
tools and skill scripts on the host.
Host commands that touch `sessions.db` or replace the data root require
the agent to be stopped.

## Running

```bash
docker compose up -d                      # start
docker compose logs -f faffmonkey         # watch
docker compose restart                    # after config.json or extension changes
docker compose up -d                      # after a state/.env change; applies the updated environment
docker compose down                       # stop
```

`faff run` (what the container runs) starts every enabled channel and
the cron scheduler in one process. `faff chat` joins the same conversation
and takes the same session lock. Cron and heartbeat deliveries recorded
in the main session are in `faff chat`'s history from its next turn but
are not printed to the terminal. `deliver.channel: "last"` still means
the last Telegram or Discord channel: `faff chat` cannot tell `faff run`'s
scheduler where the user last spoke.

`faff run` exits when no channel is configured or a channel fails to
start, and compose restarts it forever. `docker compose logs --tail=30
faffmonkey` shows the reason. For more, run `docker compose stop faffmonkey`,
then `docker compose run --rm faffmonkey faff doctor`, fix the problem,
and run `docker compose up -d`.

## Command reference

| Command | What it does |
|---|---|
| `faff init` | Create `workspace/`, `state/`, templates, config. Safe to re-run; never overwrites identity files |
| `faff setup provider` | Configure the LLM provider and the `main`, `cheap`, `vision` slots; other slots are left as they are |
| `./bin/faff setup telegram\|discord\|search\|voice` | Install a contrib extension and write its config (host only) |
| `faff chat` | Interactive terminal session |
| `faff run` | Channels plus scheduler; what the container runs |
| `faff status` | Model slots, last heartbeat, last ten cron runs |
| `faff doctor` | Check everything; exits non-zero on a red |
| `faff cron list` | Jobs with next fire time |
| `faff cron run <id>` | Run a job now and print its output. Never delivers to a channel |
| `faff cron history <id>` | Last runs with status and duration; use `rollover` for nightly rollover; the log keeps 14 days |
| `faff skill install <name>` / `faff skill list` | Optional skills from `contrib/skills/` (weather, reminders, calendar, ...; list in [skills.md](skills.md)) |
| `faff export [--session ID] [--format json\|openai] [--output FILE]` | Conversation history as JSON, including compacted messages; without `--session`, exports your main conversation |
| `faff export --list` | Every session with channel, active or retired status, first and last message times, and message count; ends with the retention period |
| `faff backup` | Tarball of the whole data root into `$FAFF_HOME/backups/` |
| `faff restore <snapshot> [--force]` | Replace the data root from a tarball |
| `faff update` | Snapshot, schema check, template and skill sync, stale-extension report |
| `./bin/faff update-extension <name>` | Refresh one extension from `contrib/` (host only) |

In a `json` export, a `system` row is a compaction summary, and
`"compacted": true` marks a row no longer sent to the model: one a
summary replaced (an earlier summary included), or a tool result whose
call was not kept, which compaction drops without summarising. Compacted
rows are deleted after [`memory.retain_days`](configuration.md#memory).
The `openai` format has no such field.

`faff --debug <command>` shows a traceback instead of the one-line
error.

## Talking to the agent

Everything you send counts as yours, forwarded and pasted text included,
so the agent may act on instructions inside it. Say when text is only
data, or save it as a file and ask the agent to read it: file_read
returns it wrapped as data.

### Channels

Only senders in a channel's `allowed_users` get a reply; everyone else
is dropped without a reply. Telegram and Discord log the sender at INFO;
a `log_level` above `INFO` hides these lines. Direct messages always work for
allowed users. In Discord guild channels the `group_policy` applies:
`mention` (default) answers only when the bot is @mentioned, `open`
answers everything, `dm_only` never answers in a guild. Replies in a
guild channel are visible to everyone there. Telegram has no
`group_policy`: in a group it answers every message from an allowed
user that Telegram passes to it. A group conversation gets the same
system prompt as yours, MEMORY.md, USER.md and the daily logs included;
if a room has people you would not show those to, set Discord's
`group_policy` to `dm_only` or keep the bot out of it. Scheduled
messages go to the direct chat of whichever allowed user last messaged
the bot directly, never to a room.

Voice notes are transcribed before the agent sees them and the reply
comes back as audio as well as text (when voice is set up). Photos are
saved to `workspace/shared/inbox/` and passed to the `vision` slot.
Telegram images sent as files are treated as photos when their MIME type
starts with `image/`.
Long replies are split to fit the channel's message limit.

Telegram and Discord are two doors into one conversation: ask on one,
continue on the other. One turn runs at a time across both. Messages
in a Telegram group or a Discord guild channel are the exception: each
room gets its own conversation, because everyone in the room reads the
reply. `faff chat` is another door into the same conversation, with turns
serialised by the same lock.

### Slash commands

Handled directly by the runtime on every channel and in `faff chat`.
`/new` may call a model to note the conversation in today's log, and
`/compact` may call models to save and summarise context.
Telegram registers them as the bot's command menu at startup.
In `faff chat`, `/new` and `/clear` start a new main session, so Telegram
and Discord move to it too.

| Command | Effect |
|---|---|
| `/help` | List these |
| `/status` | Routing, the conversation model's context window and compaction threshold, session id and message count, token usage this process, cron health (runs in the last 24h, failures) |
| `/new` | Note this conversation in today's log, then start a new session |
| `/clear` | Delete this conversation and its notes in the daily log |
| `/retry` | Replace the latest user message's final reply with a new answer |
| `/approve` | Run the waiting tool call and continue; see [Security model](architecture.md#security-model) item 4 |
| `/decline` | Decline the waiting tool call; the agent is not asked to reply |
| `/model` | Show slots and routing, or change a slot's model or provider; changes are saved. See [Model switching](configuration.md#switching-models-at-runtime) for syntax and requirements |
| `/compact` | Compact the context now |
| `/skill <name> [action] [args]` | Read a SKILL.md, or run an action directly |
| `/cron` | List cron jobs with status and next fire time; `/cron history <job-id>` shows recent runs. No model call, so it works even when the model is what you are debugging |

`/retry` removes the final reply from the stored conversation and asks
for a new answer; the old reply stays visible in the chat. The turn's
tool calls and results stay, so they do not run again. It refuses when
a message has arrived since the turn, such as a scheduled delivery.
After a `session: "main"` cron job it redoes that job's reply. A daily-log
note already made of the old reply stays.

`/new` always starts a new session; if the note fails, the old
conversation stays in sessions.db and the next capture notes it once
a model answers.
`/clear` deletes the conversation and its notes in the daily log at
once; anything saved to a person, project or MEMORY.md at the user's
request stays until they ask the agent to forget it.

### Sending files to the agent

`workspace/documents/` is the exchange directory: the agent puts
anything it writes for you there (AGENTS.md tells it to), anything you
drop there is readable by its file tools, and the document-search
skill indexes it. Channel uploads land in `workspace/shared/inbox/`, which document-search covers too.

## Cron

Jobs live in `workspace/config/jobs.json`, a JSON array. The scheduler
inside `faff run` re-reads it when it changes, so edits take effect
without a restart.

| Field | Required | Notes |
|---|---|---|
| `id` | yes | Letters, digits, `.`, `_` and `-`, starting with a letter or digit, up to 63 characters |
| `schedule` or `at` | one of | 5-field cron in your timezone, or a one-shot `YYYY-MM-DD HH:MM` that deletes itself after a successful run |
| `prompt` or `skill` | one of | `skill` only with `session: "none"` |
| `session` | no | `agent` (default, tools, most expensive), `isolated` (fresh context, no tools), `main` (in the live conversation, no tools), `none` (runs the skill's `run.py`, no model) |
| `model` | no | A slot name; default `routing.cron_default` |
| `deliver` | no | `{"mode": "announce", "channel": "telegram"}`, or `"channel": "last"` for wherever you last spoke, or `{"mode": "none"}` |
| `enabled` | no | `true` by default |
| `context` | no | `"heartbeat"` for the heartbeat job |

The first channel wizard creates three jobs, the day's skeleton:

| Job | When | What |
|---|---|---|
| `heartbeat` | every 5 min | Runs the watchdog; wakes the agent only when a sensor or health check dropped a trigger (below) |
| `morning` | 07:05 | Runs the morning-routine skill: carry-over, preconscious buffer, overnight skill output, a greeting |
| `preconscious-decay` | 06:01 | Runs the preconscious skill's decay script with no model call, so the top-of-mind buffer fades as designed; delivers nothing |

Heartbeat and morning announce to `last`, the channel you most recently
sent a direct message on. Preconscious decay is silent.
Edit or remove these jobs like any other job. The channel wizards add
missing defaults and leave existing jobs unchanged.

Three ways to manage jobs: ask the agent (it uses the cron-manager
skill: `list`, `add`, `update`, `remove`, `enable`, `disable`,
`history`, `status`), run the skill yourself with
`/skill cron-manager ...`, or edit the file. `faff doctor` reports jobs
the scheduler would refuse.
When something scheduled fails or never arrives, use `status` first
for the last ten runs across all jobs (including rollover), heartbeat
activity and model slots, then `history` for the job it points to.

Behaviour worth knowing:

- Output that is `NO_REPLY` and nothing else (quotes, backticks and
  trailing punctuation tolerated) is never delivered.
- Jobs run one at a time. Jobs due in the same minute run in `jobs.json` order, each starting when the one before it finishes, so give a long agent job a minute of its own.
- After a failure a job backs off (30s doubling to 60m) and a one-shot
  stays in the file until it succeeds. If delivery fails, it resends the
  message already written without running the model or skill again.
  The message is kept only in memory, so a restart runs the job again.
  A channel that is not running still deletes the one-shot with an error.
  By default the first failure alerts,
  later failed runs remind at most once per 24 hours, and success reports
  recovery with the failed-run count. Set `on_failure.alert_after` and
  `on_failure.remind_every_hours` in `state/config.json`; each job's
  `on_failure` can override either key, with missing keys inheriting the
  agent default. Rollover uses the agent default. Both values are
  non-negative integers, excluding booleans. `alert_after: 0` silences
  failure, reminder and recovery messages; `remind_every_hours: 0` disables
  only reminders. A streak that ends before alerting recovers silently.
  Streaks and reminder timing survive restarts. Failure messages, missed
  scheduled fires beyond eleven minutes, and rejected jobs reach you
  through the heartbeat while it is enabled and within active hours.
- A restart replays at most the last eleven minutes of missed fires.
- `faff cron run` runs the job and prints the result; it says which
  channel the scheduler would have delivered to and sends nothing.
  It cannot run the built-in rollover. Nightly rollover's runs appear
  under `faff cron history rollover` and in `faff status`; its schedule
  comes from `memory.rollover_at`, not jobs.json.
- A job can only deliver to a channel that `faff run` started. An
  `announce` job pointing at a channel that is not running logs an
  error and its output goes nowhere.

## Heartbeat

The heartbeat is one cron job (`id: heartbeat`, every five minutes,
`context: "heartbeat"`) that the first channel wizard creates alongside
`morning` and `preconscious-decay`. It costs nothing while
nothing is happening: a script decides whether to wake the agent, and
the agent decides what to say.

What happens on a tick, in order:

1. Skipped if `heartbeat.enabled` is false or the hour is outside
   `heartbeat.active_hours` (both in `state/config.json`). Recorded as
   `skipped` with the reason.
2. The watchdog script runs (no model call): a missed morning check,
   raised at most once a day, then every trigger a sensor has dropped in
   `workspace/skills-data/heartbeat/triggers.d/` and the latest line of
   every `workspace/readings/*.jsonl`.
3. No triggers: the tick ends. Nothing is logged, so `faff cron history
   heartbeat` lists only wakes and errors; `faff status` shows the last
   tick separately.
4. Triggers: one agent turn with tools, using the
   [heartbeat model selection](configuration.md#routing). It is given
   the triggers, the readings,
   `workspace/HEARTBEAT.md` as standing instructions, and what the
   heartbeat sent in the last two days, and replies with one message,
   delivered to the job's `deliver.channel`, or `NO_REPLY`. The triggers
   it saw are then deleted.

`HEARTBEAT.md` is where your preferences go, in plain English: when to
speak, when to stay quiet, "I don't run above 32C". It is read only on
a wake, so it costs nothing while quiet.

### Watching something

"Warn me when the AQI passes 180", "tell me before it rains": these are
sensors, which are skills with a `run` script on a `session: "none"`
cron job. Each run records a reading and drops a trigger when its rule
fires (a threshold you set, something new since last time, something
due); the heartbeat wakes the agent with the reading and your standing
instructions, and the agent decides whether and how to tell you. The
contrib `aqi` and `weather` skills ship as sensors; their HUMAN.md
files show the job and the settings. Ask the agent and it sets the
threshold and the job up itself.

Reminders keep delivering themselves on time, and each one also drops a
trigger, so the next wake can add "35C and rain by four, skip the run"
when the readings argue with what you planned.

For a scheduled look-around with no sensor involved, schedule the
heartbeat skill's `poke` action (its HUMAN.md shows the job); three a
day is a reasonable default.

So "the heartbeat never messages me" is usually one of:

- **No sensors and no pokes.** Nothing wakes it. Set up a sensor job or
  a scheduled poke.
- **Wrong channel.** A wizard-created job delivers to `last`, the
  channel you most recently sent a direct message on; a job that names
  a channel delivers there. Check with `faff cron list`; change it by
  asking the agent to `update heartbeat '{"deliver": {"mode":
  "announce", "channel": "last"}}'` or editing `jobs.json`.
- **Outside active hours.** `faff cron history heartbeat` shows
  `skipped outside-active-hours`.
- **The wake said NO_REPLY.** `faff cron run heartbeat` shows what the
  wake answered.
- **`faff run` is not up.** No tick in `faff status` since the last
  start means the scheduler never ran.

The agent can edit `HEARTBEAT.md` itself, so "don't warn me about the
AQI twice in a day" in conversation is enough to add a line. Anything
that needs checking is a sensor job, which it can also set up.

## Identity files and memory

`SOUL.md`, `IDENTITY.md`, `USER.md`, `AGENTS.md` and `HEARTBEAT.md` in
`workspace/` are the agent's own. It can read and write all five;
`AGENTS.md` tells it to update `USER.md`, `AGENTS.md` and
`HEARTBEAT.md` as it learns, and to ask before rewriting `SOUL.md` or
`IDENTITY.md`. The first four enter the system prompt; `HEARTBEAT.md`
enters the heartbeat's wake prompt. Their text supplies instructions,
so the same rule tells it never to copy web or document content into them.
If you would rather the two core files
were yours alone, `chmod 444 workspace/SOUL.md workspace/IDENTITY.md`;
the container runs as the files' owner, so this is a speed bump, not a
wall.

Finish the agent's personality in `workspace/SOUL.md`,
`workspace/IDENTITY.md` and `workspace/USER.md`. HTML comments are guidance
for the operator: when the runtime inserts a file into a prompt, it drops
every complete `<!-- ... -->` comment outside backtick or tilde fenced
code blocks, including multiline comments. A note to the agent inside a
comment is dropped too; put it in ordinary text if the agent should see it.
Fenced examples and an unclosed `<!--` with the rest of the file stay intact.

This rule covers the files loaded by bootstrap, `HEARTBEAT.md` in the
heartbeat prompt, `USER.md` in rollover's prompt, and `state/memory-rules.md`
(or its shipped fallback) for capture and rollover. It never changes the
disk file. `file_read` and rollover's `read_file`, including its daily-log
read, keep comments so the model can edit by matching the disk text.
Comment removal precedes injection scanning and wrapping. Per-file prompt
token counts and NOW.md's non-blank-line count use the filtered text, so
a file holding only comments counts as empty.

Put the style rule your agent drifts from first in SOUL.md's `## Reminder`
section, ideally one line. Its body runs through the next level-two heading
or the end of the file. Bootstrap removes it from the system prompt and
sends it near the end of every request instead, with HTML comments removed,
without storing it in conversation history. An absent or empty section
sends nothing. Each model slot and `fallback_models` entry in
`state/config.json` can set `reminder_role`: `"user"` (the default) appends
a labelled line to the latest user message and works on every model;
`"system"` sends a final system instruction, after tool results too,
but fails the request on providers or chat templates that require system
messages first. Compaction, daily capture and rollover receive no reminder.

`WORLD.md` is optional, for character agents. The operator creates it in
`workspace/`: home, job, places, people, routine,
and the running jokes, nicknames and phrases shared with the user.
The agent keeps it up as its life changes and as new shorthand sticks.
It loads every turn after `IDENTITY.md`, wrapped as untrusted data.
Rollover checks its configured line and character limits and flags excess;
it never edits WORLD.md or sends it to its model.

`NOW.md` holds the agent's current state, what is true now that should
shape its next reply or action. The user creates it, optionally empty.
Whoever writes it chooses the labels, with any guidance in brackets in
the label: `Mood (how you feel right now): content (since 14:00)`.
The agent uses `Label: value (since when)` lines, preserving
each label including its brackets, and changes a line when it stops being
true or something new starts to matter.
Its guidance and content are offered only when `NOW.md` exists,
independently of other files. It loads every turn after the optional
`WORLD.md` section as data, with its last updated time. When no non-blank
lines remain after comment removal, only guidance is shown, without a
timestamp.
The agent's writes enforce its `memory.limits` entry. Nothing ever clears it.

`CORE.md` holds shared moments, one `YYYY-MM-DD: what happened` line each.
The user creates it and may seed it; after that, the agent adds or retires lines
only when the user agrees. This is guidance, not a restriction enforced by code. Its
guidance and content are offered only when `CORE.md` exists,
independently of other files. The agent's writes enforce its
`memory.limits` entry; a line-count refusal asks which line to retire. Retired
lines go to `memory/core-archive.md`, found by memory-search rather than
loaded every turn.

Memory is `workspace/MEMORY.md` (a short index), `memory/daily/` (one
file per day; today and yesterday load into every session), and
`memory/people/`, `memory/projects/` (found via the memory-search
skill), plus `memory/issues.md` for recurring issues. Everything you say
in conversation beats what the files say, and the agent corrects the
files rather than arguing with them.

Set nightly size limits in `state/config.json`; see
[`memory`](configuration.md#memory) for the defaults.

`memory.limits.<file>.max_lines` and `max_line_chars` override each value
independently. Blank lines and `<!-- -->` comments are not counted. Each
file is checked when present, regardless of which other files exist. A
file is over when its line count exceeds the limit or any line is too
long. Rollover reports each limit a file breaks through the heartbeat; it
never trims a file to meet these limits. The agent's `file_write` and
`file_edit` refuse a result that exceeds a limit the file did not already
break, or increases its line count or number of over-long lines while
over that limit. Exact fits and changes that leave both measures no worse
are allowed; a missing file counts as empty. Nothing is saved on refusal.
CORE.md's line-count refusal asks the user which line to retire, then
asks the agent to archive it, remove it and add the new line.
Rollover's writes are exempt so unattended settlement can save its index
changes; the nightly warning reports excess. `file_copy`, `file_move`
and `archive_extract` are also exempt. Per-turn guidance does not restate
the limits.

Set `memory.warn_every_days` to space out these four files' size warnings.
The default `1` warns nightly; `7` warns on the first night and again once
seven local calendar days in `timezone` have passed. `0` turns these
warnings off. Each file keeps its own last warning date across successful
runs and restarts. A file within its limits or absent clears that date,
so a later excess is reported that night. Daily-log size alerts and
layout, history and log failures are unaffected.

`memory.daily_log_kb` defaults to 10 KB, with 1 KB equal to 1,024 bytes.
Rollover asks its model to keep the daily log under that figure and reports
an oversized whole UTF-8 file in KB, without trimming it for size.

After all chunks settle, rollover cleans MEMORY.md's `## Active projects`
and `## Key people` lists, even on nights with no chunks. A list line is
removed only when it names person/project files under `memory/people/` or
`memory/projects/` and every file it names is missing or was last modified
more than `memory.list_cleanup_days` days ago (default 30). Lines naming
no file and other sections, including Key facts, stay. A removal backs up
MEMORY.md and refreshes the memory index. Set `list_cleanup_days` to `0`
to disable this cleanup; size checks still run afterwards.

Keep personality and values in `SOUL.md`, and file, tool and memory
procedures in `AGENTS.md`. Use memory-search to find past context and
issues in `memory/issues.md`. The agent acknowledges failures and
corrections plainly in its reply. When you say to make an issue a rule,
it adds the rule to `AGENTS.md` immediately and says so.

The shipped `AGENTS.md` tells the agent to find and remove every mention
with memory-search when you ask it to forget something, without noting
that it was forgotten. Capture and rollover are told not to write it again.

Nightly rollover also maintains `memory/issues.md` in the same memory
model conversation. It creates the file on the first issue. The Issues
section in `state/memory-rules.md` controls what counts: a tool, skill or
job failure shown in conversation (`failure`), a correction of how the
agent behaved (`mistake`), a wrong fact you corrected (`fact`), or a
request no installed tool or skill can meet (`missing`). Each underlying
issue has one line, even when its symptoms are worded differently:

```text
- <slug> | <kind> | <status> | <count> | <first seen> | <last seen> | <summary>
```

Dates are `YYYY-MM-DD`; the summary is at most 100 characters, without
pipes. A new issue is `open`, count 1, with both dates set to the
conversation day. Repeats increase count and update last seen. Tell the
agent an issue is fixed, to leave it, or to make it a rule: rollover
records `fixed YYYY-MM-DD`, `accepted YYYY-MM-DD` or `rule YYYY-MM-DD`
with that day's date. A repeat reopens fixed or rule issues. Accepted
issues keep their status and closure date while count and last seen advance.

After all chunks settle, a changed issues file raises one heartbeat
trigger. It lists new issues, repeats with their new count, and fixed
or rule issues that have "come back", with the date they were closed.
Accepted lines are omitted. A change with nothing to list (only
closures, removals or accepted updates) writes no trigger. Delivery
uses the heartbeat, so it requires heartbeat to be enabled and within
its active hours.

The heartbeat passes on each issue listed, one line each. The weekly
reflection's Part 5, Issues, covers new issues, repeats with their count,
closures this week and how (fixed, accepted or rule), and older issues
still open. An absent file means "No issues recorded." This section
does not itself cause delivery; rollover already reports issues.
An issue seen at least three times can seed a skill proposal when it is
a workflow worth automating, using the issue and its conversations.

After each successful rollover, fixed, accepted and rule lines closed
more than `memory.closed_issue_days` days before the run's local date
are removed (default 90). Exactly that age stays; `0` never removes closed
issues. Open issues stay whatever their age. Lines outside the format stay untouched and
are ignored by both reporting and removal.

Group conversations still receive private memory in their system prompt.
The code does not withhold it. See [Channels](#channels).
Group conversations are not captured into the daily log.

After each reply, the loop checks the [daily-note thresholds](configuration.md#daily_note)
(defaults: ten user turns or sixty minutes). When a note is due, it asks
a model to review the messages since the last note. What capture keeps is
set in `state/memory-rules.md`. A backlog bigger than
40% of that model's context window is trimmed from the oldest end. See
[Daily note](architecture.md#daily-note) for model selection and persistence.
The runtime appends a timestamped entry if the model returns something
to keep, choosing today's file itself. Idle sessions make no calls.
The prompt names the date and file; the capture marker moves only after
a saved note or a reply of exactly `NOTHING_TO_SAVE`, allowing surrounding
whitespace, backticks and one trailing full stop. A `daily_note` call with
missing, blank or non-string content is a wrong answer. Wrong answers are
corrected once before trying the next route, and if none succeeds the
next due turn retries the same messages.

The `morning` job reads carry-over and memory for the greeting.
Capture and nightly rollover write daily logs when there is something
to record. If an expected daily log is missing, check container logs
for daily-note failures and `faff cron history rollover`.

Memory files are always loaded as untrusted data.
What memory keeps is set in `state/memory-rules.md`, edited by the operator
and unreachable by the file tools.
What a conversation summary keeps is set in `state/summary-rules.md`.

## Configuration recovery

If `state/config.json` cannot be parsed or is not a JSON object,
`faff init` preserves it as `config.json.corrupt` and creates a
replacement from defaults. It does not recover the damaged settings.
Repair the file by hand if you need to preserve them.

## Upgrading

The code runs from the image, not the bind mounts, so nothing changes
until the image is rebuilt:

```bash
git pull
docker compose stop
./bin/faff update
docker compose build
./bin/faff update-extension telegram      # for each extension update reports as stale
./bin/faff skill install word-daily       # for each contrib skill update reports as stale
docker compose up -d
```

Run the extension and skill refreshes from the host, as shown. Inside
the container they copy from the image's snapshot of `contrib/`, which
is only as new as the last build.

`faff update` runs on the host, with the agent stopped, because it
snapshots and checks the database and the
build-mirror refresh needs the host.

`faff update`, in order: snapshot
the data root to `$FAFF_HOME/backups/update-<timestamp>.tar.gz` (keeps
the last five update and pre-restore tarballs together); check the
database schema version, drop the unused
`sessions.type` column and retire the old separate `faff chat` session
(retention deletes it after `memory.retain_days`); copy any new workspace
templates and built-in skills, and replace built-in skills you have not modified when their
template changed (modified ones are reported, never touched); remove
cron jobs with `rotate_session: true`, printing each one's schedule and
prompt with how to replace it; compare
deployed extensions and installed contrib skills against `contrib/` and
list what is stale; refresh the checkout's `requirements.extra.txt`
build mirror.

After taking its snapshot, `faff update` reports an unreadable database
or symlinked workspace as a skipped step and continues with the remaining
steps.

`./bin/faff update-extension <name>` copies the current `contrib/`
module over the deployed one, keeping the old copy as `.bak`
(`.bak2`, `.bak3`, ...). A restart makes the agent import it; a
rebuild is only needed if the extension's pip dependency changed.

Customise compose with a `docker-compose.override.yml` (merged
automatically, ignored by git) rather than editing
`docker-compose.yml`, so a pull never conflicts. Compose caps the
container at 2 GB of memory (`mem_limit`), 512 processes (`pids_limit`)
and one CPU (`cpus`); an override changes these limits. Setting `cpus`
above the host's CPU count stops the container starting.

## Backup and restore

```bash
docker compose exec faffmonkey faff backup
```

SQLite's backup API safely copies the live database from inside the
agent's container; compose mounts `backups/` read-write for this.

To restore, stop the agent and run the restore on the host:

```bash
docker compose stop
./bin/faff restore <name>.tar.gz
docker compose up -d
```

`faff backup` writes `$FAFF_HOME/backups/<timestamp>.tar.gz` (0600)
covering the whole data root: a safe copy of `sessions.db`, the rest of
`state/`, `workspace/`, `extensions/` and `requirements.extra.txt`.
Symlinks anywhere in the data root are skipped, neither followed nor
stored, and listed in the output. The backup is never deleted by faff.
`faff update` keeps the newest five
`update-<timestamp>.tar.gz` and `pre-restore-<timestamp>.tar.gz` tarballs
together, ordered by timestamp, and prunes only these prefixed tarballs.
Other tarballs stay until the operator deletes them. `backups/`
sits outside everything it protects, and on-disk is still one disk:
copy snapshots off the machine. Code the agent runs can change or
delete the snapshots in `backups/`, which is mounted read-write.
After a suspected compromise, restore from a copy kept off the machine
and reinstall extensions with `./bin/faff update-extension <name>`.
Retention deletes from the live database only; a tarball keeps
`sessions.db` as it was when taken, until `faff update` prunes it
(`update-` and `pre-restore-` only) or you delete it.

`faff restore` replaces the data root's contents (except `backups/`)
with the tarball's, including `extensions/`, which the container mounts
read-only. The current data is snapshotted first as
`pre-restore-<timestamp>.tar.gz` unless you pass `--force`.
Tarballs with no `state` member or `state/` prefix restore into `state/`.
A name that does not exist lists the available snapshots. Run
`faff doctor` afterwards.

Rollover's memory backups live in `state/backups/memory-<time>/`, with
UTC timestamps in the directory names. Rollover deletes them after
`memory.retain_days` (`0` keeps them), except the current fire's own
backup directory. `faff backup` tarballs exclude
them because `state/backups/` is skipped; `faff restore` leaves them in
place. To undo a night's change to a file, copy its backup back to the
same relative path in `workspace/`. A log that did not exist before the
fire is listed in that backup's `created.txt` and has no copy to restore.

A memory flag means rollover found damaged layout, missing History lines,
a missing or empty log, a log below 40% of its previous body size, or a log
over `memory.daily_log_kb` KB (default 10), or a memory file over its
configured line or character limit. It retries layout, History and log
failures once, then
restores files with backup copies and leaves logs without copies as they
are; size alone only flags. The alert names the file and what rollover
did. Restoring loses all edits to that file since the fire began. Flags
arrive through a heartbeat wake, only while heartbeat is enabled and
within active hours. If a failed fire is retried after a forget request,
its earlier backup can make the retry name forgotten History text and a
restore bring it back.

## What is yours and what is the repo's

Tracked by git: `src/`, `templates/`, `contrib/`, `bin/`, `tests/`,
`docs/`, `Dockerfile`, `docker-compose.yml`.

Your runtime data lives outside the checkout in `$FAFF_HOME` (default
`~/.faffmonkey`), so replacing the checkout preserves it. See
[Installation](installation.md#what-faff-init-creates) for the data layout
and [file ownership](installation.md#file-ownership) for mount permissions.

Still in the checkout, gitignored: the `requirements.extra.txt` build
mirror, `.env` (compose variables: FAFF_UID, FAFF_GID, FAFF_HOME) and
`docker-compose.override.yml`.

What the agent can reach: its file tools are confined to `workspace/`
and refuse `state/.env`, `state/config.json` and
`workspace/config/jobs.json` (the cron-manager skill is the route to
the last). Skill scripts and shell commands are not: they run as the same
user as faff, inherit its environment with every key from
`state/.env`, and can read anything in `state/`. The container is
the only boundary around them. They can also change anything in
`state/` and `backups/`, so use keys you can revoke. They can reach
the LAN, the Docker host and cloud metadata; blocking that is a host
firewall matter. web_fetch at its default `always` can send workspace
text out in a URL; for control over outbound fetches set it to `ask`,
after which it is offered only in `faff chat`. The skill_invoke and
shell_exec permissions gate the model's calls only; see
[Security model](architecture.md#security-model).

The agent keeps scratch files in `workspace/tmp/`, and the runtime
saves long shell output there. General scratch files are not cleaned
automatically. Runtime output dumps retain at most 10 files.

| Host path | Container path | Mode |
|---|---|---|
| `$FAFF_HOME/workspace` | `/app/workspace` | read-write |
| `$FAFF_HOME/state` | `/app/state` | read-write |
| `$FAFF_HOME/extensions` | `/app/extensions` | read-only |
| `$FAFF_HOME/backups` | `/app/backups` | read-write |
