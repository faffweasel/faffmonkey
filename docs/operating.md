# Operating faffmonkey

Day-to-day use once the install in [installation.md](installation.md)
is done: running it, talking to it, cron and heartbeat, memory,
upgrading, backups, and what is yours versus the repo's.

Commands run in one of two places:

- **In the container**, every command the
  [Command reference](#command-reference) does not mark host:
  `docker compose exec faffmonkey faff <command>` while the agent is up,
  `docker compose run --rm faffmonkey faff <command>` while it is
  stopped.
- **On the host**, from the checkout: `./bin/faff <command>`, for the
  commands marked host. They write `extensions/`, which is read-only in
  the container, or need the checkout. `./bin/faff update` and
  `./bin/faff restore` also need the agent stopped
  (`docker compose stop`).

`chat`, `run` and `cron run` started with `./bin/faff` run the agent's
tools and skill scripts on the host, outside the container.

## Running

```bash
docker compose up -d                      # start
docker compose logs -f faffmonkey         # watch
docker compose down                       # stop
```

To apply a change:

| You changed | Run |
|---|---|
| `state/config.json`, or a module in `extensions/` | `docker compose restart` |
| `state/.env` | `docker compose up -d`; `restart` keeps the old environment |
| A pip requirement ([extensions.md](extensions.md#writing-your-own)) | `docker compose stop`, `./bin/faff update`, `docker compose build`, `docker compose up -d` |

`faff run` is what the container runs: the CLI channel, every enabled
channel and the cron scheduler in one process. A channel that fails to
start or stops, such as Telegram when the network is not up at boot,
is started again after 10 seconds, then after a wait that doubles each
time up to 5 minutes. A channel that cannot be loaded, such as one
with no token set, is not tried again until the container restarts.
`docker compose exec faffmonkey faff status` shows whether each
channel is up, and `docker compose logs --tail=30 faffmonkey` shows
why one is not. Fix the problem and apply it as the table above says.
Without Telegram or Discord, chat through the CLI channel
([Terminal only](installation.md#terminal-only)).

`docker compose exec faffmonkey faff chat` connects to the CLI channel
`faff run` hosts, in the conversation Telegram and Discord use. Turns
from every channel run one at a time, so leaving it open blocks
nothing. Each open `faff chat` shows the whole CLI thread: what you
type in any of them and every reply. A job delivers there when its
`deliver.channel` is `cli`, or `last` after you last spoke there. A
message sent while no `faff chat` is open is shown the next time one
opens, unless `faff run` restarts first. Closing `faff chat` leaves
the channel running; without `faff run`, `faff chat` says so and
exits.

## Command reference

| Command | Where | What it does |
|---|---|---|
| `faff init` | container | Create `workspace/`, `state/`, templates, config. Safe to re-run; never overwrites identity files |
| `faff setup provider` | container | Configure the LLM provider and the `main`, `cheap`, `vision` slots; other slots are left as they are |
| `faff setup telegram\|discord\|search\|voice` | host | Install a contrib extension and write its config |
| `faff chat` | container | Terminal client of the CLI channel `faff run` hosts |
| `faff run` | container | Channels plus scheduler; what the container runs |
| `faff status` | container | Model slots, channels, last heartbeat, last ten cron runs |
| `faff doctor` | container | Check everything; exits non-zero on a red |
| `faff cron list` | container | Jobs with next fire time |
| `faff cron run <id>` | container | Run a job now and print its output. Never delivers to a channel |
| `faff cron history <id>` | container | Last 20 runs with status and duration; `rollover` for nightly rollover; the log keeps 14 days |
| `faff skill install <name>` / `faff skill list` | container | Optional skills from `contrib/skills/` ([skills.md](skills.md#contrib-skills)), and built-ins to reset or reinstall one; install from the host after a pull |
| `faff export [--session ID] [--format json\|openai] [--output FILE]` | container | Conversation history as JSON, including compacted messages; without `--session`, your main conversation |
| `faff export --list` | container | Every session with channel, active or retired status, first and last message times, and message count; ends with the retention period |
| `faff backup` | container | Tarball of the whole data root into `$FAFF_HOME/backups/` |
| `faff restore <snapshot> [--force]` | host, stopped | Replace the data root from a tarball |
| `faff update` | host, stopped | Snapshot, schema check, template and skill sync, stale-extension report |
| `faff update-extension <name>` | host | Refresh one extension from `contrib/` |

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
returns it wrapped as data. A file that looks like a prompt injection
is blocked, not passed on: the agent is told it was blocked and gets
none of it.

### Channels

Only senders in a channel's `allowed_users`
([channels](configuration.md#channels) in `state/config.json`) get a
reply; everyone else is dropped without one. Each dropped sender's id
is logged at INFO (`dropping telegram update from <id>`), which is
where to find an id to allow; a `log_level` above `INFO` hides these
lines. Direct messages always work for allowed users. In Discord guild
channels the `group_policy` applies:
`mention` (default) answers only when the bot is @mentioned, `open`
answers everything, `dm_only` never answers in a guild. Replies in a
guild channel are visible to everyone there. Telegram has no
`group_policy`: in a group it answers every message from an allowed
user that Telegram passes to it, except a command addressed to another
bot, such as `/clear@otherbot`. A group conversation gets the same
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
continue on the other. Messages in a Telegram group or a Discord guild
channel are the exception: each room gets its own conversation, because
everyone in the room reads the reply.

### Slash commands

Handled directly by the runtime on every channel and in `faff chat`.
`/new` may call a model to note the conversation in today's log, and
`/compact` may call models to save and summarise context.
Telegram registers them as the bot's command menu at startup.
`/new` and `/clear` in a direct chat or `faff chat` start a new session
for every door; in a group they act on that room only.

| Command | Effect |
|---|---|
| `/help` | List these |
| `/status` | Routing, the conversation model's context window and compaction threshold, session id and message count, tokens used in this session on this channel, cron health (runs in the last 24h, failures) |
| `/new` | Note this conversation in today's log, then start a new session |
| `/clear` | Delete this conversation and its notes in the daily log |
| `/retry [correction]` | Replace the latest user message's final reply, optionally correcting how it was read. The correction is not saved; type it again for another `/retry` |
| `/approve` | Run the waiting tool call and continue; see [Approval](architecture.md#approval) |
| `/decline` | Decline the waiting tool call; the agent is not asked to reply |
| `/model` | Show slots and routing. `/model <slot> <model>` changes a slot's model, `/model <slot> <provider> <model>` its provider too; saved to `state/config.json` ([details](configuration.md#switching-models-at-runtime)) |
| `/compact` | Compact the context now |
| `/skill <name> [action] [args]` | Read a SKILL.md, or run an action directly |
| `/cron` | List cron jobs with status and next fire time; `/cron history <job-id>` shows recent runs. No model call, so it works even when the model is what you are debugging |

`/retry` removes the final reply from the stored conversation and asks
for a new answer; the old reply stays visible in the chat. The turn's
tool calls and results stay, so they do not run again. Text after `/retry`
corrects how the model read your latest message, for example
`/retry I meant the stone bridge`. The correction is sent only in
requests for that retried turn and is never saved in the conversation.
Type it again if another `/retry` needs it. Bare `/retry` sends no
correction. It refuses when
a message has arrived since the turn, such as a scheduled delivery.
After a `session: "main"` cron job it redoes that job's reply. A daily-log
note already made of the old reply stays.

`/new` always starts a new session. If the note fails, the old
conversation stays in sessions.db: capture notes it once a model
answers later that day, and after midnight nightly rollover does.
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
| `session` | no | `agent` (default, tools, most expensive), `isolated` (fresh context, no tools), `main` (in the live conversation, no tools), `none` (runs the skill's `run` action, no model) |
| `model` | no | A slot name; default `routing.cron_default` |
| `deliver` | no | `{"mode": "announce", "channel": "telegram"}`, or `"channel": "last"` for the channel you last sent a direct message on, or `{"mode": "none"}` |
| `enabled` | no | `true` by default |
| `on_failure` | no | `alert_after` and `remind_every_hours` for this job ([on_failure](configuration.md#on_failure)); a key left out takes the agent default |
| `catch_up_minutes` | no | Integer 1–1440, never a boolean or string; scheduled non-heartbeat jobs only. Omitted or `null` means no window. |
| `require_reply` | no | Boolean, default `false`; `null` is the same as omitted. Scheduled non-heartbeat jobs only. With `true`, `NO_REPLY` is a failed run with no output. |
| `context` | no | `"heartbeat"` for the heartbeat job; `"morning"` for the morning job, which is skipped when there is nothing to report |

`faff init` creates two jobs, the day's skeleton:

| Job | When | What |
|---|---|---|
| `heartbeat` | every 5 min, in the hours you give `faff init` | Wakes the agent only when there are triggers (below) |
| `morning` | the start of the first of those hours (09:00 by default), before the heartbeat | Runs morning-routine: carry-over and the skills you ask for, saved in `skills-data/morning-routine/config.json`; includes any waiting triggers, which are deleted once it is sent; asks what to include on the first run without config; skipped, with nothing sent, when no skills are chosen and no carry-over item is pending except simmering ones |

Heartbeat and morning announce to `last`.
Edit or remove these jobs like any other job. `faff init` writes them
only when `workspace/config/jobs.json` does not exist.

Three ways to manage jobs: ask the agent (it uses the cron-manager
skill: `list`, `add`, `update`, `remove`, `enable`, `disable`,
`history`, `status`), run the skill yourself with
`/skill cron-manager ...`, or edit the file. `faff doctor` reports jobs
the scheduler would refuse.
When something scheduled fails or never arrives, run
`/skill cron-manager status` first: the last ten runs across all jobs
(including rollover), heartbeat activity and model slots. Then
`/skill cron-manager history <id>` for the job it points to.

Behaviour worth knowing:

- Output whose first line is `NO_REPLY` on its own (quotes, backticks and
  trailing punctuation tolerated) is never delivered, whatever follows it. With `require_reply: true`,
  it logs an error and follows normal failure alerts and catch-up retries;
  otherwise it succeeds. `faff init` sets this on `morning`, which must always reply.
- Jobs run one at a time. Jobs due in the same minute run in `jobs.json` order, each starting when the one before it finishes, so give a long agent job a minute of its own.
- After a failure a job waits 30s, then 1m, 5m, 15m, and 60m after
  every later failure, and a one-shot stays in the file until it
  succeeds. A job whose delivery fails resends the message already
  written after the wait, without running the model or skill again; a
  scheduled job does not run while its message waits, and a fire that
  comes due meanwhile is skipped. The heartbeat writes a fresh message
  instead. The message is kept only in memory: after a restart a
  one-shot runs again, and a scheduled job at its next fire or inside
  its catch-up window. Editing
  the job drops the kept message, and the edited job runs when it is
  next due.
- With `catch_up_minutes`, retries use the same backoff until the window
  closes, measured from the scheduled fire. Failure and missed-run alerts
  are held until then; an exhausted window counts as one failed run.
  The owed fire and last error survive restart, including a close while
  down. Restart inside the window runs once, not once per missed fire.
  `faff init` gives `morning` a 120-minute window. It is not a default
  for every job because each retry is a model call; the agent adds it
  when you say a job must not be missed, and offers it when a job's
  failure alert reaches it.
- Failure alerts, reminders and recovery messages follow
  [on_failure](configuration.md#on_failure). They, missed scheduled
  fires beyond their window (eleven minutes by default), and rejected
  jobs reach you through the heartbeat on its next tick.
- Without `catch_up_minutes`, a restart replays at most the last eleven
  minutes of missed scheduled fires. A one-shot whose time passed while `faff run` was
  down runs on the first tick after the restart.
- `faff cron run` runs the job and prints the result; it says which
  channel the scheduler would have delivered to and sends nothing.
  It cannot run the built-in rollover. Nightly rollover's runs appear
  under `faff cron history rollover` and in `faff status`; its schedule
  comes from `memory.rollover_at`, not jobs.json.
- A job can only deliver to a channel that `faff run` loaded. An
  `announce` job pointing at a channel that is not loaded logs an
  error and its output goes nowhere; a one-shot is deleted with an
  error. A delivery to a channel that is down fails as any send
  does, and is resent as above.

## Heartbeat

The heartbeat is one cron job (`id: heartbeat`, every five minutes,
`context: "heartbeat"`). It costs nothing while
nothing is happening: the scheduler decides whether to wake the agent, and
the agent decides what to say.

The hours in its schedule are when it may message you; `faff init`
asks for them. To change them, or to pause it, ask the agent or edit
the job.

`faff init` writes this job to `workspace/config/jobs.json`:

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

What happens on a tick, in order:

1. The scheduler collects every trigger in `workspace/triggers/`
   (dropped by a sensor, a failed or missed job, or rollover) and the
   latest line of every `workspace/readings/*.jsonl`. No model call.
2. No triggers: the tick ends unrecorded, so `faff cron history
   heartbeat` lists only wakes, skips and errors; `faff status` shows
   the last tick.
3. Triggers: one agent turn with tools, on the job's `model`, else
   `routing.cron_default`. It is given the job's `prompt`, the triggers,
   the readings, `workspace/HEARTBEAT.md` as standing instructions, and
   what the heartbeat sent in the last two days, and replies with one
   message, delivered to the job's `deliver.channel`, or `NO_REPLY`. The
   triggers it saw are then deleted.

`HEARTBEAT.md` is where your preferences go, in plain English: when to
speak, when to stay quiet, "don't warn me about rain at night". It is
read only on a wake, so it costs nothing while quiet. The agent can edit
it too, so saying "don't warn me about the air twice in a day" in
conversation is enough to add a line.

### Watching something

"Warn me when the air quality gets bad", "tell me before it rains":
these are sensors: skills that check something on a schedule and wake
the heartbeat when it matters ([Sensor skills](skills.md#sensor-skills)).
The contrib `aqi` and `weather` skills are
sensors. Install one first
(`docker compose exec faffmonkey faff skill install aqi`), then ask the
agent and it sets the threshold and the job up itself.

### When the heartbeat never messages you

- **No triggers.** It wakes only when something has dropped a trigger.
  To watch something, set up a sensor job.
- **Wrong channel.** A job `faff init` created delivers to `last`, the
  channel you most recently sent a direct message on; a job that names
  a channel delivers there. `/skill cron-manager list` shows where each
  job delivers; to change it, ask the agent, for example to deliver the
  heartbeat to `telegram`, or edit `jobs.json`.
- **Outside its hours.** The heartbeat job's `schedule` does not run at
  this hour.
- **The wake said NO_REPLY.** `docker compose logs faffmonkey` has a
  `heartbeat answered` line for each wake: `NO_REPLY`, or the length of
  what it sent.
- **`faff run` is not up.** No tick in `faff status` since the last
  start means the scheduler never ran.

## Identity files and memory

### Identity files

`SOUL.md`, `IDENTITY.md`, `USER.md`, `AGENTS.md` and `HEARTBEAT.md` in
`workspace/` are the agent's own. Finish the personality in `SOUL.md`,
`IDENTITY.md` and `USER.md`; keep personality and values in `SOUL.md`,
and file, tool and memory procedures in `AGENTS.md`. The agent can read
and write all five; `AGENTS.md` tells it to update `USER.md`,
`AGENTS.md` and `HEARTBEAT.md` as it learns, to ask before rewriting
`SOUL.md` or `IDENTITY.md`, and never to copy web or document content
into them. The first four enter the system prompt; `HEARTBEAT.md`
enters the heartbeat's wake prompt. If you would rather the two core
files were yours alone,
`chmod 444 workspace/SOUL.md workspace/IDENTITY.md`; the container runs
as the files' owner, so this is a speed bump, not a wall.

HTML comments (`<!-- ... -->`) are notes for you: the model never sees
them in these files, the memory files, `state/memory-rules.md` or
`state/summary-rules.md`. A note meant for the agent goes in ordinary
text. Comments inside fenced code blocks stay, and an unclosed `<!--`
hides nothing. The files on disk keep them.

Put the style rule your agent drifts from first in SOUL.md's
`## Reminder` section, ideally one line, up to the next level-two
heading. Before each model first receives a reminder, a separate probe
checks whether it follows a final system message by asking for a quoted
word at the end of its reply. A pass puts the reminder in a final system
message; a fail puts it at the end of the system prompt. The result is
logged at INFO and kept for that base URL and model name until restart,
shared by chat and cron. Fallbacks and `/model` selections are probed
only when used with a reminder. A probe that raises uses the system
prompt for that request and is tried again next time. Without a reminder
there is no probe. Neither the probe nor the reminder enters history.

### Character files

A character agent is one that plays a person with a life of its own
rather than an assistant. Three optional files give it that; each loads
every turn only when you create it in `workspace/`:

- `WORLD.md`: home, job, places, people, routine, and the running jokes,
  nicknames and phrases shared with the user. The agent keeps it up as
  its life changes and as new shorthand sticks.
- `NOW.md`: what is true now, as `Label: value` lines the agent stays
  consistent with. You choose the labels, with any guidance in brackets:
  `Wearing (your clothes, nothing else): dungarees`. It may start empty.
  The agent changes a line when it stops being true or something new
  starts to matter, and the daily note rewrites lines the conversation
  has made untrue; nothing clears it.
- `CORE.md`: shared moments, one `YYYY-MM-DD: what happened` line each.
  Seed it if you like; after that the agent adds or retires lines only
  when the user agrees. Retired lines go to `memory/core-archive.md`,
  which memory-search finds.

### Memory

Memory is `workspace/MEMORY.md` (a short index), `memory/daily/` (one
file per day; yesterday's loads into every conversation, and today's
when it holds something the conversation doesn't), and
`memory/people/`, `memory/projects/` (found via the memory-search
skill), plus `memory/issues.md` for problems you can fix in the agent's
setup. Memory files are loaded as untrusted data. Everything you say in conversation beats what
the files say, and the agent corrects the files rather than arguing
with them. Ask it to forget something and it removes every mention it
finds, without noting that it was forgotten; capture and rollover are
told not to write it again.

What memory keeps is set in `state/memory-rules.md`, and what a
conversation summary keeps in `state/summary-rules.md`; you edit both,
and the agent's file tools cannot reach them. New person and project
files start from `workspace/config/templates/person.md` and
`project.md`; edit them to change what new files look like.

Group conversations get your private memory in their system prompt
([Channels](#channels)) and are not captured into the daily log.

`MEMORY.md`, `WORLD.md`, `NOW.md`, `CORE.md` and `USER.md` have line limits, set
in [`memory.limits`](configuration.md#memory) with their defaults. The
agent's file tools refuse a change that takes one of them over, and
when it hits CORE.md's line limit it asks you which line to retire.
Nothing trims a file; an over-limit file is reported each night through
the heartbeat, or less often with `memory.warn_every_days`.

### Daily notes and nightly rollover

Capture writes the daily log as you talk: after a reply, once
[`daily_note`](configuration.md#daily_note)'s thresholds are reached, a
model notes what is worth keeping from the messages since the last note
in today's log. Idle conversations make no calls.

Nightly rollover, at [`memory.rollover_at`](configuration.md#memory),
settles the day: it rewrites the daily logs into
their final form, updates the person and project files and `USER.md`,
moves old `USER.md` lines to `memory/user-archive.md`, maintains
`memory/issues.md`, starts a new main session, and keeps `MEMORY.md`'s
`## Active projects` and `## Key people` in step with the files: it adds
a line for an unlisted file changed within `memory.list_cleanup_days`
and removes lines whose files have gone untouched that long. It backs up every
file it changes first (below). [Rollover](architecture.md#rollover)
has the detail.

The `morning` job reads carry-over and memory for the greeting. If an
expected daily log is missing, check the container logs for daily-note
failures and `faff cron history rollover`. A rollover chunk that does not
settle logs a WARNING in the container logs saying why, with the start of
the model's last reply.

A memory flag from rollover, delivered through a heartbeat wake, names
the file and what rollover did. It means a line lost from a person or
project file, a missing or empty log, a log below 40% of its previous
size, or a file over its size limit. A lost line or a daily log failure
gets one model retry. If it persists, the
chunk fails: rollover restores every file it changed to its pre-chunk
bytes and deletes every file it created. The run logs an error and stays
pending without advancing progress past that chunk. The next attempt
sends its conversation to the model again.
A daily log over its size limit alone only flags, and the chunk settles.

Rollover's backups are in `state/backups/memory-<time>/`, with UTC
timestamps in the directory names, kept for `memory.retain_days`. To
undo a night's change to a file, copy its backup back to the same
relative path in `workspace/`. A log that did not exist before the run
is listed in that backup's `created.txt` and has no copy.

### Issues

Rollover keeps `memory/issues.md`, one line per underlying problem you
can fix in the agent's setup: a tool, skill or job failure shown in
conversation, a correction of the agent's length, tone, language or
habits, or a request no installed tool or skill can meet. The Issues
section of `state/memory-rules.md` guides rollover. What a character
does or says in a scene, a fact you corrected, a problem solved in the
same conversation and a failure of rollover itself are not issues.

Issue kinds are `failure`, `mistake` and `missing`. A new issue is
always `open`; rollover refuses an edit that adds one with another
status and leaves the file unchanged or absent. A slug absent from all
valid issue lines before the call identifies a new issue. An issue
that a rollover adds and then closes is removed, not kept as closed.
Existing issues can change status.

Tell the agent an issue is fixed or to leave it.
A repeat reopens a fixed issue. Closed issues are removed after
[`memory.closed_issue_days`](configuration.md#memory); lines outside
the issue format are kept. When an issue has come up three times and
is a workflow worth automating, the agent
may propose a skill for it in conversation. The contrib
`weekly-state-of-me` skill reads the issues for its weekly reflection.
Rollover does not push them to you.

## Configuration recovery

If `state/config.json` cannot be parsed or is not a JSON object,
`faff init` keeps it as `config.json.corrupt` and writes a new one from
defaults, with no provider or channels. Copy your settings from
`config.json.corrupt` into the new `config.json`, or run
`faff setup provider` and the channel wizards again.

## Upgrading

The code runs from the image, not the bind mounts, so nothing changes
until the image is rebuilt:

```bash
git pull
docker compose stop
./bin/faff update
docker compose build
./bin/faff update-extension telegram      # for each extension update reports as stale
./bin/faff skill install weather          # for each contrib skill update reports as stale
docker compose up -d
```

Run `faff update` and the refreshes on the host, as shown. Inside the
container they compare against and copy from the image's snapshot of
`contrib/`, which is only as new as the last build, and update cannot
refresh the checkout's `requirements.extra.txt`.

`./bin/faff update`, in order:

1. Snapshots the data root to
   `$FAFF_HOME/backups/update-<timestamp>.tar.gz`.
2. Checks the database schema version.
3. Copies new workspace templates, built-in skills, the person and
   project templates in `workspace/config/templates/`, and
   `state/memory-rules.md` and `state/summary-rules.md` when missing.
   A built-in you have not modified is replaced when its template
   changed; a modified one is never touched, and is reported when its
   template changed ([skills.md](skills.md#updating-and-resetting-built-in-skills)).
   A built-in you deleted stays deleted.
4. Applies any one-time migrations, each printed; the release notes
   describe them.
5. Lists deployed extensions and installed contrib skills that are
   stale against `contrib/`.
6. Refreshes the checkout's `requirements.extra.txt` build mirror.

An unreadable database or a symlinked workspace is reported as a
skipped step, and the rest still runs.

`./bin/faff update-extension <name>` keeps the old copy as `.bak`; a
restart loads the new one ([Updating an extension](extensions.md#updating-an-extension)).

## Container limits

Compose caps the container at 2 GB of memory (`mem_limit`), 512
processes (`pids_limit`) and one CPU (`cpus`). Change them, or anything
else in compose, in a `docker-compose.override.yml` (merged
automatically, ignored by git) rather than editing
`docker-compose.yml`, so a pull never conflicts.

## Backup and restore

```bash
docker compose exec faffmonkey faff backup
```

Copy the tarball off the machine: `backups/` is on the same disk as
everything it protects, and code the agent runs can change or delete
it, since it is mounted read-write.

`faff backup` writes `$FAFF_HOME/backups/<timestamp>.tar.gz` (0600)
covering the whole data root: a safe copy of the live `sessions.db`,
the rest of `state/`, `workspace/`, `extensions/` and
`requirements.extra.txt`. Rollover's memory backups in
`state/backups/` are left out. Symlinks, sockets and named pipes are
skipped and listed in the output, except a symlinked `state/` or
`state/sessions.db`, which is followed. A snapshot that fails leaves
nothing in `backups/`. faff never deletes a backup; `faff update` keeps the newest
five `update-` and `pre-restore-` tarballs together and deletes older
ones. A tarball keeps `sessions.db` as it was when taken, retired
sessions included.

To restore, stop the agent and run the restore on the host:

```bash
docker compose stop
./bin/faff restore <name>.tar.gz
docker compose up -d
```

`<name>` is a file in `$FAFF_HOME/backups/`, or an absolute path to a
tarball elsewhere; a name that does not exist lists the available
snapshots. The restore replaces the data root's contents (except
`backups/` and `state/backups/`) with the tarball's, `extensions/`
included. The current data is snapshotted first as
`pre-restore-<timestamp>.tar.gz` unless you pass `--force`. A tarball
holding anything other than `workspace/`, `state/`, `extensions/` and
`requirements.extra.txt`, or a link, pipe or device file, is refused
before anything is written. Run `faff doctor` afterwards. After a
suspected compromise, restore from a copy kept off the machine and
reinstall extensions with `./bin/faff update-extension <name>`.

## What is yours and what is the repo's

Your runtime data lives outside the checkout in `$FAFF_HOME` (default
`~/.faffmonkey`), so replacing the checkout preserves it. See
[Installation](installation.md#what-faff-init-creates) for the data layout
and [file ownership](installation.md#file-ownership) for mount permissions.

| Host path | Container path | Mode |
|---|---|---|
| `$FAFF_HOME/workspace` | `/app/workspace` | read-write |
| `$FAFF_HOME/state` | `/app/state` | read-write |
| `$FAFF_HOME/extensions` | `/app/extensions` | read-only |
| `$FAFF_HOME/backups` | `/app/backups` | read-write |

Still in the checkout, gitignored: the `requirements.extra.txt` build
mirror, `.env` (compose variables: FAFF_UID, FAFF_GID, FAFF_HOME) and
`docker-compose.override.yml`.

The agent keeps scratch files in `workspace/tmp/`, and the runtime
saves long shell output there. Scratch files are not cleaned
automatically; saved shell output keeps the latest 10 files.

## What the agent can reach

See [What the agent can
reach](architecture.md#what-the-agent-can-reach); [tools](configuration.md#tools)
says which setting narrows what.
