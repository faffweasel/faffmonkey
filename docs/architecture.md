# faffmonkey architecture

This document describes the current implementation. Where it disagrees
with the code, the code takes precedence.

A deliberately minimal, self-hosted personal AI agent. One agent, one
data root, does the boring thing reliably.

## Principles

1. **Security first.** The container is the trust boundary, not the file
   tools' workspace restriction; [What the agent can
   reach](#what-the-agent-can-reach) says what that leaves open.
2. **Upgrades just work.** The data directory is the contract. Replace
   the container, data survives. A schema change first adds the new
   form, then migrates data to it, and only then removes the old one.
3. **Extend via seams, not plugins.** Typed interfaces for every
   swappable concern, wired from config. Every optional seam has a noop
   default. No runtime discovery, no plugin manifests.

Deliberate non-goals: no multi-agent orchestration, no MCP, no web UI,
no GUI config, no skill marketplace, no vector store in core, no wake
word, no versioning of workspace files (the user has git).

## Directory layout and ownership

```
Checkout (git-tracked, disposable):
src/faffmonkey/     core code, stdlib-only
contrib/            reviewed reference extensions, skills, provider data
templates/          default workspace files and built-in skills

Data root ($FAFF_HOME, default ~/.faffmonkey; never in the checkout):
workspace/              agent workspace
state/                  runtime config and secrets; outside the file-tool boundary
extensions/             active extensions, user-controlled
backups/                faff backup and faff update snapshots
requirements.extra.txt  extension pip dependencies (see Extensions)
```

Runtime data lives outside the disposable checkout so replacing the
code preserves the data. Inside the container the image sets
`FAFF_HOME=/app`, and compose mounts the data root's four directories
there, so container paths never change. On the host, `./bin/faff` reads
`FAFF_HOME` from the `.env` beside `docker-compose.yml` when the shell
has not set it, so the setup wizards and compose resolve the same data
root. A second agent is a second checkout with its own `.env` and data
root. [Extensions](extensions.md) says which `requirements.extra.txt` to
edit and how it reaches the image.

- **workspace/** is the agent's filesystem: the identity files (SOUL.md,
  IDENTITY.md, USER.md, AGENTS.md, HEARTBEAT.md), the optional character
  files (WORLD.md, NOW.md, CORE.md) and MEMORY.md in its root, then
  memory/, skills/, skills-data/, readings/, shared/ (file exchange,
  with inbox/ for inbound media), config/ (jobs.json, location.json, templates/),
  documents/ and tmp/ (scratch; the runtime saves long shell output
  there and keeps the latest 10 dumps; nothing else is cleaned).
- **state/** holds config.json, .env (secrets), commands.json (named
  commands for skills, see [Command seam](#command-seam)),
  memory-rules.md, summary-rules.md, sessions.db, main-session.lock,
  cron-state.json, run.lock and run-channels.json (live channel state),
  channel-telegram.json and channel-discord.json (the
  owner's direct chat, so announcements reach it after a restart),
  logs/, backups/ (memory backups) and rollover/ (chunk working copies).
  File tools cannot reach it; code the agent runs can
  ([What the agent can reach](#what-the-agent-can-reach)).
- **contrib/** supplies seam implementations and optional skills. Setup
  wizards copy seam modules into extensions/; `faff skill install <name>`
  copies skills into workspace/skills/. Both record provenance in
  `.origin.json`. Wiring also supports direct `contrib.` module imports;
  see [Extensions](extensions.md).

## Runtime

### Message pipeline

```
Inbound:   Channel -> Access Control -> Transcriber -> Agent
Outbound:  Agent -> Secret Redaction -> Synthesiser -> Channel
```

**Access control.** Each channel answers only its `allowed_users`;
anyone else is dropped silently. [Talking to the
agent](operating.md#talking-to-the-agent) says who reaches the agent in
each channel and room.

**Voice.** A transcript reaches the agent marked
`[voice note, transcribed]`. A voice message that cannot be transcribed
is answered with a note and starts no turn. Replies are synthesised only
when the inbound message was voice, and the text always accompanies the
audio. The system prompt says a message was transcribed when a
transcriber is configured, and that the agent can reply with voice when
a synthesiser is, so it neither hunts for an audio file nor denies
being able to speak. Redaction runs before synthesis so a redacted
secret is not spoken; see [Redaction](#redaction).

**Images.** Inbound images land in `workspace/shared/inbox/` and the
**path**, not the bytes, travels with the message and into sessions.db.
History stays small, the file stays addressable by the agent's file
tools, and the bytes are read and base64-encoded only when a request is
built. A turn whose request carries an image resolves the
`routing.image_understanding` route, falling back to `conversation` with
a warning. Only the latest user message's images are sent, at most four;
older ones become an `[earlier images, not resent: <paths>]` line, so a
long photo conversation does not resend megabytes of base64 every turn.
Main-session cron follows the same rule, and its latest user message is
the job's prompt, so it sends no images from chat history.

**Failed downloads.** A voice message, photo or file the channel cannot
download reaches the agent as a line naming it, such as `(sent a photo,
which could not be downloaded)`, after any text sent with it, so the
agent can say so.

### Agent loop

`runtime/loop.py`, synchronous. One turn: sync history with the store,
dispatch a slash command or persist the user message, resolve the model,
then call the provider, run any tool calls, append the results and
repeat until a reply with no tool calls.

**Limits.** 50 tool calls and 25 model calls per turn, five hung tools
per turn, a 600-second inactivity timeout and a 3,600-second cap on the
whole turn, so a turn that keeps making progress cannot run all day.
At the tool-call or model-call limit, one last completion with no tools
reports what the turn changed and what is unfinished.
Each provider call uses its model's `timeout` and `retries`. With the
defaults (`timeout: 120`, `retries: 2`) a hung provider uses its three
tries inside one inactivity window and fails over; with a higher timeout
or more retries it may not. Messages queue behind a turn, so a long wait
stalls every one of them.

**Empty replies.** A reply with no text and no tool calls is retried up
to three times. Each retry adds, in the request only, an empty assistant
message and the user message `[Runtime notice, not from the user: your
last turn had no visible response. Please continue.]`. A reasoning model
can return reasoning and nothing else. That text is never used as the
reply: it counts as empty, and the provider logs how much reasoning there
was, so the failure is diagnosable. Some models leak thinking into the
reply itself, ending it with `</think>`. With no `<think>` before it, the
provider keeps only the text after the last `</think>`.

**Silent replies.** In a stored conversation, a final reply that is only
`NO_REPLY`, or one line of at most 80 characters in round or square
brackets, such as `(no response needed)`, is not stored or sent if the
model wrote text beside a tool call that turn: the latest such text is
sent instead. With no such text, the model is asked once more, with the
same added messages as for an empty reply, and a second silent reply is
stored and sent as it is. Scheduled agent runs have no stored
conversation, so there `NO_REPLY` still sends nothing.

**Constraints for provider code.** When a turn is cut short mid-batch,
every remaining tool call still gets an error result, since strict
providers reject an assistant message with unanswered tool calls on
every later turn. A call cut off by a crash or restart gets one when
`faff run` next starts, before the scheduler and channels. A message
without images carries a `content` string, empty if need be, except an assistant message with tool calls and no
text, which omits it: an empty string is valid on every OpenAI-compatible
endpoint and a missing key is rejected by Ollama's compat layer. A
message with images carries a list of text and image parts.

**Style reminder.** Before a model's first request carrying SOUL.md's
`## Reminder`, a separate probe with no tools asks it to end its reply
with a quoted word named in a final system message. If the reply ends
with that word, reminders are sent as a final system message,
`Style reminder: <reminder>`; otherwise they go at the end of the system
prompt under `## Reminder`. The result is logged at INFO and kept until
the process ends, keyed by base URL and model name, shared by chat, cron
and heartbeat. Fallbacks and `/model` selections are probed only when
used with a reminder. If a probe raises, that request uses the system
prompt and the next request probes again. No reminder means no probe.
Reminders and probes never enter history or sessions.db. Compaction,
daily capture and rollover build their own prompts and get no reminder.

**Failure.** A failing turn does not take the channel with it: the loop
replies with the failure and keeps listening, so a provider outage shows
in the conversation instead of stopping the channel.

### Sessions

- **Main**: the one continuous conversation, persisted in sessions.db
  and resumed on restart. Telegram, Discord and the CLI channel share it.
  Turns are serialised by a session lock and by
  `state/main-session.lock`, which excludes other processes on the same
  data root, `faff cron run` included. Both are released while the reply
  is sent, then taken again for compaction and the daily note, which are
  skipped if the conversation ended in between. Each loop reloads its history
  from the store at the start of every turn, so writes from another loop
  or process reach the next turn. It never switches session mid-turn,
  because the current message was just persisted to it; the only
  mid-turn reload is after an emergency compaction, from the same
  session. `faff run` hosts the CLI channel on `state/cli.sock`, and
  `faff chat` is its client. Every open `faff chat` shows the whole CLI
  thread; a message sent while none is open is held in memory and shown
  to the next one, and a restart loses it.
- **Group**: a group or guild (Discord server) message runs in a
  `<channel>:<group>` session, so a reply the whole room reads never
  draws on the direct conversation's history. The system prompt is still
  the full one, private memory included, plus one line saying everyone
  in the group reads the reply. The reply goes back to that room; a
  message with no room, which includes every cron announcement, goes to
  the owner's direct chat.
- **Cron**: `agent` jobs run one tool-capable turn in a fresh session
  kept in memory, `isolated` jobs one completion in a fresh context, and
  `main` jobs one completion inside the main session. See [Session
  modes](#session-modes).

Rollover deletes retired sessions and compacted messages after
`memory.retain_days`; see [Retention](#retention).

### Model routing

Three model slots by default (`main`, `cheap`, `vision`), and
`routing` maps each task to a slot: conversation, compaction,
cron_default, image_understanding, memory. `models` is an open map, so
extra slots can be added and named by a job's `model`.

**Retries.** Chat, image_view, rollover and cron calls retry a failed
request, then try each of
[`fallback_models`](configuration.md#fallback_models) in order.
A fallback answer is logged with its configured model name. When a
fallback writes the reply to a Telegram, Discord or `faff chat` message,
a one-line notice follows it. Daily
capture and compaction make one call per route and fall back to their
next route instead.

**Preflight.** Before cron, heartbeat and rollover runs, a local endpoint
(`localhost`, `127.0.0.1`, `::1` or `host.docker.internal`) gets a quick
probe when no `fallback_models` are configured. A stopped local model
then shows as a skipped run, `preflight failed`, rather than a failed
model call after every retry. Remote endpoints are not probed: the probe
carries no credentials, so an auth error from a remote provider says
nothing about an outage, and any HTTP status counts as reachable. With
fallbacks configured the real request decides when to fail over.

### Bootstrap (system prompt assembly)

`runtime/bootstrap.py` assembles, in order: SOUL.md, IDENTITY.md, the
character files WORLD.md, NOW.md and CORE.md (each only when present,
fixed guidance then the file as data), USER.md, AGENTS.md, the tools
the loop offers with their permission levels, the voice line, the skill
catalog (names and descriptions), the instruction-source policy (which
sources may instruct the agent: the user, the identity files, cron job
prompts and a SKILL.md loaded with skill_invoke) and the rule for `<untrusted>`
blocks, workspace guidance (work in the workspace root and stay in it),
the current time and the user's location, MEMORY.md, yesterday's daily
log, today's unless the conversation already holds it, and pending
carry-over items.

Main and agent cron jobs and the heartbeat's wake use this full prompt.
`isolated` cron jobs get a reduced one: SOUL.md, IDENTITY.md, the
character files, USER.md, AGENTS.md, the rule for `<untrusted>` blocks,
the time and MEMORY.md, with no
tools, voice line, catalog, instruction-source policy, daily logs,
or carry-over. `isolated` and `main` jobs are told
they have no tools and must answer in plain text.

Every file the prompt loads has its complete HTML comments
(`<!-- ... -->`) removed outside fenced code blocks first, so an
operator note in a template never reaches the model; a note addressed to
the agent inside a comment is dropped too. Six places do this: the
files bootstrap loads, HEARTBEAT.md in the heartbeat's wake prompt,
USER.md before capture extracts its `Name:` value, USER.md in rollover's
prompt, `state/memory-rules.md` for capture and
rollover, and `state/summary-rules.md` for compaction. Files on disk are
unchanged, and `file_read` keeps comments so exact-match edits can use
the text on disk. Comments go before the injection scan, so a comment
cannot split a pattern past the scanner.

**Character files.** Each gets a fixed line of guidance before its
content. No file's handling
depends on another existing. The user creates them in the workspace
root; [Character files](operating.md#character-files) says how.

> Your setting (WORLD.md, yours to edit): your home, job, places, people, routine, and the running jokes, nicknames and phrases that have stuck between you and the user, written in the first person. Change it only when your life does or something new sticks.

> Your current state (NOW.md, yours to edit): one `Label: value` line each, written in the first person. Stay consistent with it, and mention it only when the conversation turns to it. Keep each label as written, brackets included, and put only what it asks for after it. Change a line when it stops being true or something new starts to matter.

> Your core memories (CORE.md): the moments you and the user would both still recognise in a year, one `YYYY-MM-DD: what happened` line each, written in the first person. Add or retire a line only when the user agrees.

When NOW.md or CORE.md has no lines left after comment removal, its
guidance is the same and no content follows. Per-turn guidance does not
restate size limits: `file_write` and `file_edit` enforce them (see
[Memory limits](#memory-limits)).

**Size cap.** The system prompt, the tool definitions as sent and the
style reminder are estimated (1 token per CJK character, 1 per 4 bytes
of other text) against two thirds of `compaction.threshold` times the
model's context window. Over the cap, `faff run` refuses to start and
prints a breakdown by file, tool definitions and reminder;
`--allow-overflow` starts with a warning, and cron always does.

**Carry-over.** A to-do list shared by the operator and the agent across
sessions, not an outbox. Every prompt except `isolated` cron lists the
pending items, and an item stays until the operator or the agent marks
it done with the carry-over skill. The runtime never marks one done
itself: a follow-up nobody has got to must survive into the next prompt,
which is the case the feature exists for. The cost is that an
unresolved item is paid for every turn. A `simmering` item becomes
`normal` once it is three days old, whether or not the agent reads the
list.

### Compaction

Compaction runs when the request reaches `compaction.threshold` of the
context window, when the uncompacted messages reach
`compaction.hard_message_limit`, on `/compact`, or when the provider returns a context-length error. The
first two are checked after the reply is sent. The
size comes from the provider's prompt count for the last request, which
includes tool definitions, images and the style reminder, plus an
estimate of what was stored since; without one, from an estimate of the
system prompt and history. The window is the turn model's, so a cron job
on another slot or a `/model` switch is sized from its own model. When
the system prompt, tool definitions and reminder alone reach the
threshold, a warning lists them and the largest files, and compaction
still runs.

The older part of the conversation is summarised by the
`routing.compaction` model following `state/summary-rules.md` (the
shipped template when absent), which sets what a summary keeps and its
sections. Its messages are sent in chunks of half that model's window,
each folded into the running summary, because the compaction slot is
normally `cheap`, whose window can be a fraction of the conversation
model's. The last `compaction.protect_last_n` messages stay as they are, and a tool call and its result are never split. If the
model fails, the `cheap` slot is tried, then a deterministic truncation,
so compaction always reduces the context.

Summarised rows are marked compacted: they leave the prompt but stay in
sessions.db, where daily capture and rollover still read them. The
summary is a system row; requests put it in the first system message
under `## Earlier in this conversation (summarised)`. A model-written
summary passes the injection check before it is stored. A truncation is
not a summary, so the next compaction summarises it like any other
conversation. A tool call still unanswered when its turn is compacted
gets an error result placed beside it.

### Daily note

Recording the day is the loop's job, not the model's. After a reply is
sent in the main session, when
[`daily_note.every_turns`](configuration.md#daily_note) user turns or
`daily_note.every_minutes` minutes have passed since the last note,
capture sends the user and assistant text since then to the
`routing.compaction` model, then the conversation model if that fails.
The model answers through one tool, `daily_note(content)`, or with
`NOTHING_TO_SAVE`. Group sessions never feed the daily log, and `/new`
captures once before starting a new
session, whether or not capture succeeds.

The request carries a fixed prompt, the user's name from USER.md's
`Name:` line after HTML comment removal, and the operator's rules from
`state/memory-rules.md` (the shipped default when absent). Only the name
is sent from USER.md; without one, the model is told to call the user
"the user" and capture still runs. The request stays
within 40% of the model's context window: the oldest messages wait for
rollover, and a single message still too big is cut in the middle.
Entries are appended to `memory/daily/<date>.md` with the local time of
the latest message they cover, in `config.timezone`; the model never
chooses the path and nothing is overwritten. A note is cut at 2,000
characters, and a note matching an injection pattern is stored with the
match redacted and a `[WARNING: daily note flagged: <reason>]` line.
Until an answer is accepted, the same messages are offered again on the
next due turn. Capture also catches up anything left uncaptured in main
sessions retired earlier the same local day.

When NOW.md exists, the same request carries it, the time it was last
changed and the latest message's local time, and the model may return a
whole new NOW.md in the tool's `now` argument. The runtime writes it only if every label of the current
file (the text before the first colon on each line) is still there, it
is within NOW.md's `memory.limits`, and the injection check passes;
otherwise NOW.md stays as it was and a warning is logged. The note is
saved either way. The daily note never creates NOW.md.

`/clear` removes the daily log entries covering the cleared
conversation, then deletes it and starts a new one. Anything saved to a
person, project or MEMORY.md at the user's request stays.

### Rollover

Nightly at [`memory.rollover_at`](configuration.md#memory), the
scheduler runs the built-in `rollover` job: the day's conversation is
settled into memory files, the main session is retired, and old data is
deleted. The id is reserved in jobs.json. Each run writes a run log
under `rollover`.

**Firing and retries.** A fire missed by more than the cron catch-up
window (eleven minutes) waits for the next night, which then reads
everything since the last settled chunk. A failed fire stays pending in
cron-state.json and retries with backoff, including after a restart. It
gets the same preflight as cron jobs. Rollover never waits for the
conversation: if the main session is in use it fails with
`main session in active use; rollover deferred` and retries later.

**Settlement.** Rollover reads the user and assistant text since the
last settled chunk, compacted rows included, across live and retired
main sessions. On first startup, the scheduler saves a starting cursor
just before the live main session's first message, or at the current
time if it is empty. The first rollover reads that live conversation in
full and conversations retired after startup. Rollover splits that text at
local midnight and at 40% of the `routing.memory` model's window,
cutting a single message that is too big in the middle. Each chunk goes
to the model with USER.md, the dated daily log and its size, the person and project
file names, the person and project templates from
`workspace/config/templates/`, and the operator's rules from
`state/memory-rules.md`. The model can read MEMORY.md, USER.md and
memory/, edit USER.md, `memory/issues.md` and person and project files by
exact match, and replace the chunk's daily log. One
edit with empty `old_text` and non-empty `new_text` appends to
`memory/issues.md` on its own line, creating it if needed, or creates a
missing `.md` file directly in `memory/people/` or `memory/projects/`
with `new_text` as its content. Person files are for other people; the
prompt forbids creating or editing one for the user, whose facts go in USER.md, or
for the agent, named by the `Name:` line of IDENTITY.md when it has one. The
rules ask it to merge and correct the log, using up to `memory.daily_log_kb` KB.
The prompt asks it to write person and project files only from what the
user said or asked for, read a file before changing it and keep its
sections, keep in person and project files only what stays true, with
what is true for days in the log, start a new file from the matching
template, add each event as
`- YYYY-MM-DD: what happened`, and move a line that stops being true
unchanged to `## Past` as `- until YYYY-MM-DD: <the line>`. In an existing
USER.md it adds lasting facts the user stated about themselves and
replaces a line that stops being true; it cannot create the file. A write matching an injection pattern is stored with
the match redacted and a `[WARNING: rollover write flagged: <reason>]`
line. When the model first stops using tools, the runtime checks in once: it
names the files changed so far and any failure of the checks below, and
asks the model to save anything still missing. The next stop ends the
chunk, whatever the reply says. Each chunk has at most 25 model calls.
Each finished chunk is saved at once, so a retry starts after the last
finished chunk. A chunk that does not settle (all 25 model calls used, or
the daily log still failing its check at the second stop) logs a WARNING with the chunk's date, the
reason, the number of model replies and the first 200 characters of the
last reply, redacted.

**Person and project files** keep the sections they have. `faff init`
and `faff update` copy `person.md` and `project.md` to
`workspace/config/templates/` when missing; an existing copy is never
replaced.

**Old USER.md lines.** When a chunk settles, the runtime adds each
non-blank line that has left USER.md to `memory/user-archive.md` as
`- until YYYY-MM-DD: <the line>`, creating the file if needed. The
archive is not loaded, but memory-search finds it.

**Checks.** After a chunk, the runtime checks every person and project
file it edited or created: every non-blank line from before the chunk,
headings aside, must still be there. A line counts as kept if only its dates changed, or
if it gained a leading `- YYYY-MM-DD: ` or `- until YYYY-MM-DD: `; a
leading `- ` is ignored. A file created in the chunk has no earlier lines
to preserve. The daily log must exist and keep at
least 40% of its size before the chunk. A failure goes to the model in the check-in, naming the file and check.
At the second stop, the runtime puts each line still lost under the
file's `## Past`, adding the section if needed: as
`- until YYYY-MM-DD: <the line>`, or unchanged if it already starts with a
date. If the daily log still fails, the chunk fails: every
file it changed is restored and every file it created is deleted. The
alert `memory-log.json` is dropped in the heartbeat's trigger tray
(see [Triggers](#triggers)). Progress stays
before the failed chunk, the run logs an error and stays pending, and
the next attempt sends that chunk's conversation to the model again.
A log over `memory.daily_log_kb` alone raises
`memory-log-size.json`, with no retry or restore, and the chunk settles.

**Backups.** Before the fire first changes a file, rollover copies it to
`state/backups/memory-<UTC time>/` at its workspace-relative path; a file
it creates is listed in `created.txt` there. One directory belongs to
each pending fire and always holds the files as they were before it.
These backups are kept for `memory.retain_days` for undo by hand.

Before each chunk first changes a file, it also copies it to
`state/rollover/working/` at its workspace-relative path, or records it
in `created.txt` there if it does not exist. Checks and automatic
restores use this working copy. A working copy left by a killed process
is restored at the next run, before model work.

**After the chunks.** A successful run then:

- adds `- <title>: <path>` under MEMORY.md's `## Key people` or
  `## Active projects` for each person or project file changed within
  `memory.list_cleanup_days` days that MEMORY.md does not list, when that
  heading exists, and removes lines there whose every named file is
  missing or unchanged for longer;
- checks MEMORY.md, WORLD.md, NOW.md, CORE.md and USER.md against
  `memory.limits` and raises `memory-budget.json` for a file over them, at most once per
  `memory.warn_every_days`; nothing is trimmed,
  and rollover never writes the character files or sends them to its
  model;
- removes closed issues older than `memory.closed_issue_days`;
- retires the live main session if it has messages and starts a new one;
- applies retention.

**Issues.** `memory/issues.md` holds one line per underlying problem the
user can fix in the agent's setup, maintained in the same chunk
conversation with no extra model call. The Issues section in
`state/memory-rules.md` guides rollover: a tool, skill or job failure
shown in conversation; a user correction of the agent's behaviour
(length, tone, language or habits); or a request no installed tool or
skill can meet. What a character does or says in a scene, a fact the
user corrected, a problem solved in the same conversation and a failure
of rollover itself are not issues. Each line is:

```text
- <slug> | <kind> | <status> | <count> | <first seen> | <last seen> | <summary>
```

`kind` is `failure`, `mistake` or `missing`. A new issue is always
`open`. Rollover refuses an edit that adds an issue with any other
status, leaving the file unchanged or absent. An issue is new when its
slug appears on no valid issue line before the call. An issue absent
from the file before the rollover began that the rollover then closes
is removed, not kept closed: a problem solved within the rollover is
not an issue. A rollover that resumes after a failed attempt counts
from its first attempt. Existing issues can change status. A repeat raises the count; a repeat of `fixed`
reopens the issue, while `accepted` stays. When the user says an
issue is fixed or to leave it, its status becomes
`fixed` or `accepted` with the date. Lines that do not match the
issue format are kept, including during expiry. The
`weekly-state-of-me` reflection reads the issues; rollover does not
push them to the user.

#### Retention

`memory.retain_days` applies at the end of a successful run. Retired sessions and their messages older than
that are deleted, as are older compacted messages in any session; uncompacted
messages in a live session stay whatever their age. Deleted rows are
overwritten in `sessions.db` when deletion is committed (SQLite
`secure_delete`). Memory backup directories older
than the cutoff are removed, except the current fire's. Nothing is
deleted after a failure, so unsettled messages are never lost.

Tarballs in `$FAFF_HOME/backups/` keep `sessions.db` as it was when
taken ([Backup and restore](operating.md#backup-and-restore)).

## Seams and wiring

A seam is a typed `Protocol` in `src/faffmonkey/seams/` that abstracts
a swappable dependency. Every optional seam has a noop default, so the
agent runs with no optional config. A provider is required (`models.main`);
`faff run` always hosts the CLI channel, beside any configured channel.
A noop that produced a result would mislead the model, so the search
and transcriber noops raise instead: an empty result list reads as "the
web has no answer", and a placeholder transcript would be stored as the
user's own words. The synthesiser noop returns no audio.

| Seam | Built-in | Contrib implementations |
|---|---|---|
| Channel | CLI, noop | Telegram, Discord |
| Provider | OpenAI-compatible | (provider data JSON files) |
| Transcriber | noop | OpenAI-compatible STT (stdlib) |
| Synthesiser | noop | OpenAI-compatible TTS (stdlib) |
| SearchProvider | noop | Brave |

`wiring.py` is the single file that imports concrete **seam**
implementations from config, channels included. The runtime imports
its own built-in classes directly; the rule is about config-driven
implementation choice, not about every import in the tree. A provider
or seam name maps to a module in `extensions.` or `contrib.`, or the
config names one in its `module` field; with neither, the built-in is
used. The loaded class is checked against its Protocol. A search or
voice module with a missing method or a failed import stops startup,
with a message that tells a missing file from a missing dependency; a
channel that fails is skipped with a warning, and a provider module
loads at its first request and fails that request. Users never edit
wiring.py. [Extensions](extensions.md#writing-your-own) covers writing
one.

A channel that cannot be loaded is not retried until restart. A loaded
channel whose start fails or whose agent loop ends is rebuilt and
started again after 10 seconds, doubling the wait on consecutive
failures up to 5 minutes.
Five minutes up resets the wait to 10 seconds; up means `start()` has
returned and `is_closed()` is false. Shutdown interrupts the wait.
A channel is starting until its first start finishes; doctor keeps its
module check while it is starting.
Loaded channels remain delivery targets while down, and retries replace
the instance used for delivery. `run-channels.json` records the CLI
channel's and each enabled channel's state, transition time and error.
Status and doctor share its reader, which accepts it only while
`faff run` holds `run.lock` with the matching run id, so a crash leaves
no apparently live channel state.

`channels.<name>.group_policy` (`mention`, `open`, `dm_only`) is passed
to any channel whose constructor takes it, which today means Discord.

Providers that speak the OpenAI chat-completions API are data: a preset
JSON file in `contrib/providers/openai-compatible/`, read by
`faff setup provider`; see [Adding a
preset](configuration.md#adding-a-preset).

## Skills

A skill is a directory under `workspace/skills/`: `SKILL.md` (required)
plus optional `scripts/`, `references/`, `assets/` and `HUMAN.md`. Its
data and settings live in `workspace/skills-data/<name>/`;
`workspace/config/` holds core data that skills read (`location.json`)
and `jobs.json`.
[Skills](skills.md) covers writing one and the full inventory.

**Two documents per skill.** SKILL.md is for the model: when to invoke,
actions, how to read the output. HUMAN.md is for people: setup,
configuration, maintenance. It is never loaded into context.

**Progressive disclosure.** Every full system prompt lists each skill's
name and description, one line each. A skill_invoke call without an
action returns the SKILL.md body. A call with an action runs only if
that skill's SKILL.md, loaded by skill_invoke, is in the messages sent
to the model; otherwise it returns SKILL.md and says the command did not
run. `/skill` and `session: "none"` jobs are not gated.
Scripts and references are read only on demand. A skill
whose frontmatter `requires` names an env var or binary the host lacks
is left out of the catalog rather than offered and then failing; a
required variable counts as present when the process environment or
`state/commands.json` supplies it. Skills are live on creation: no
enable or disable, delete the directory to remove one.

**Invocation.** An action is a script name: `index` runs `scripts/index.py`,
with no name translation. If SKILL.md lists
non-empty `actions`, only those run. The first part of skill_invoke's
input selects the action; the remaining arguments, including flags, are
passed to its script. When SKILL.md lists exactly one action and the
first part is not it, skill_invoke runs that action with every part as
an argument; `/skill` and cron jobs still need the action. Callers can supply an already split `args` list
instead. The tool has no stdin payload field and does not interpret
shell operators. Scripts run under `python3` in the workspace,
with the parent environment plus the variables
[Environment](skills.md#environment) lists. A
script must not share a name with a Python stdlib module, since its
directory is first on `sys.path`. The result is stdout, then stderr,
then `[exit code: N]` on failure, or `(no output)`. A cron
`session: "none"` job runs the `run` action.

**Attachments.** A stdout line starting with the run's `MEDIA_PREFIX`
names a workspace file to send with the reply and is left out of the
text; any other line, a plain `MEDIA:` one included, is text, so output
the script did not mean as an attachment cannot send a file. Each file
must resolve inside the workspace, exist, be a regular file and fit
[`max_attachment_mib`](configuration.md#max_attachment_mib); a rejected file is dropped and the output gains
`[attachment not sent: <path> (<reason>)]`. The same applies to
`/skill` and cron `none` jobs. `/skill` sends the files even when the
script fails. Cron jobs and the heartbeat send them only with a
delivered message. If a chat upload still fails, the loop sends one
`Couldn't send: <names>` notice.

#### Command seam

A skill that provides a capability to other skills (image generation,
image editing) is wired through a named command in `state/commands.json`,
which every skill subprocess and shell_exec receives as an environment
variable. Keys are env-var style. `WORKSPACE`, `SKILL_DATA`,
`MEDIA_PREFIX`, `TZ`, `PATH`, `HOME`, `PYTHONPATH`, `PYTHONHOME`,
`LD_PRELOAD`, `LD_LIBRARY_PATH`, `DYLD_INSERT_LIBRARIES` and
`DYLD_LIBRARY_PATH` are refused. A
consumer treats an unset command as capability not available and skips
it. Media commands take `--prompt` and `--output` (edit adds `--input`)
and print the output path after `MEDIA:` or the caller's prefix; the
calling skill prints its own line with its run's prefix, which is what
attaches the file.

shell_exec gets the same environment as a skill except `SKILL_DATA` and
`MEDIA_PREFIX`, since it has no skill name, so a script needing
`SKILL_DATA` must run through skill_invoke.

**Provenance and update.** Installs record their source and a content
hash in `workspace/skills/.origin.json`, which is how `faff update`
tells an unmodified built-in from a modified one. Contrib skills update
only through `faff skill install`. See
[Updating and resetting built-in
skills](skills.md#updating-and-resetting-built-in-skills).

## Cron

An in-process scheduler reads `workspace/config/jobs.json`. Schedules
are written in the user's timezone and candidate minutes are walked in
UTC, so the repeated hour on fall-back gives distinct instants and the
lost hour on spring-forward is seen as a gap. On fall-back a job naming
specific hours runs once, at the first occurrence; a job naming every
hour runs in both. A job inside the lost hour runs at the first real
minute after it. `faff cron list` and the missed-run check expect the
same fires as the scheduler.

**Job fields** are in [Cron](operating.md#cron). A `schedule`'s
day-of-week accepts 7 for Sunday, and with day-of-month and day-of-week
both set, either matches. A range runs forwards: `22-6` is rejected;
write `22-23,0-6`. Jobs are validated as whole shapes: `enabled` must be a
real boolean (the string `"false"` is truthy and is what LLM-written JSON
produces), only `session: "none"` reads `skill`, and every other mode
needs a `prompt`, which must be a string. A rejected job is logged,
skipped and raised as a heartbeat trigger.

#### Session modes

- `agent` (the default): one tool-capable turn in a fresh session. `ask`
  tools are not offered, since nobody can approve
  ([Approval](#approval) has the shell_exec exception). An
  image in the request still goes to `routing.image_understanding`,
  because a slot chosen for text cannot necessarily read a picture.
- `isolated`: one completion in a fresh context, no tools.
- `main`: one completion inside the live conversation, no tools. The
  exchange is written only once the reply is non-empty, since every row
  in the shared session is replayed on every later turn.
- `none`: no model. Runs the skill's `run` script directly, at zero
  tokens ([Scheduling a script](skills.md#scheduling-a-script)).

No mode is both tool-capable and in the live conversation, by design: a
tool-calling loop driven by the scheduler in the shared session would be
a second agent in the user's conversation. `agent` has tools and no
history; `main` has history and no tools.

A completion that comes back as tool-call syntax is asked once more for
plain text and fails rather than sending raw XML. Any mode re-prompts
once on a reply under 300 characters that only acknowledges the job. A
provider that returns nothing is a failed run, not a delivered "empty
response" message.

#### Delivery

With `announce`, the reply is sent unless its first line is `NO_REPLY`
on its own (quotes, backticks and trailing punctuation tolerated), which
sends neither text nor files. A delivered reply is appended to the main
session as an assistant message tagged with the job id, so replying to a
morning briefing has the briefing in its history. `deliver.channel:
"last"` is the channel the user last sent a direct message on, kept in
`cron-state.json`, falling back to the first loaded channel by name
(`discord` before `telegram`); the jobs `faff init` creates use it, so
none is tied to one channel. `faff cron run` has no channels: it prints
the output and says where the scheduler would deliver it.

**Failures.** Backoff runs from 30 seconds to 60 minutes and resets on
success. By default a tick looks back eleven minutes for a fire it owes,
covering a late tick and a brief restart without replaying a morning's
jobs after a long outage. Last fires and backoff persist in
`state/cron-state.json`, so a restart neither re-runs a job nor clears
an hour of backoff against a dead provider. Run logs are JSONL in
`state/logs/cron/`, stored in UTC and shown in the configured timezone,
kept 14 days and 2,000 lines per job.

`require_reply: true` makes a `NO_REPLY`, using the delivery check,
an error with no output or delivery, following normal backoff and failure alerts.
It therefore retries inside a `catch_up_minutes` window. The field accepts
booleans on scheduled non-heartbeat jobs only; omitted, `false` or `null`
keeps `NO_REPLY` successful.

`context: "morning"`, set on the morning job by `faff init`, skips before
provider preflight or any model call when
`skills-data/morning-routine/config.json` contains an empty `skills` list
and the carry-over queue has no pending items except simmering ones.
A simmering item old enough for bootstrap to promote counts as pending.
Missing or invalid morning config, or a `skills` value other than an empty
list, keeps the normal run. A skip sends nothing and logs `skipped` with
`nothing to report`; it settles the fire without backoff, failure alerts
or catch-up retries.

A run that is not skipped gets the waiting triggers after its prompt, as
untrusted data. Those it saw are deleted once its message is sent;
otherwise they stay for the heartbeat. `faff init` lists the job before
the heartbeat, at the first active hour, so it gets them first.

`catch_up_minutes` overrides the look-back for scheduled non-heartbeat jobs:
an integer 1–1440, never a boolean or string; omitted or `null` opts out.
Failures retry on backoff until that many minutes after the scheduled fire.
The owed fire and latest error persist in `cron-state.json`; expiry is checked
before backoff. Failure alerts wait until close, counting one failed run
per exhausted window. Closing leaves the last fire at the scheduled time,
so a fire due at the close still runs, and a kept message is still resent.
Restart inside the window runs one owed fire, rather than replaying every
missed fire. Retries cost model calls, so no job gets a window unless it
sets one.

A one-shot is deleted once it has run and been delivered. A failed
model or skill run never deletes it, since a reminder destroyed by one
provider hiccup is unrecoverable, and neither does `faff cron run`. A
send that raises keeps the job's message in memory, and the first tick
after the backoff sends only the parts that did not arrive, without
running the model again. A scheduled job does not run while its message
waits, and a fire that comes due meanwhile is skipped. The heartbeat
keeps its triggers instead (below). A restart loses the message: a
one-shot runs again, a scheduled job at its next fire or inside its catch-up
window. Editing a job
after its run started drops a kept message, and a one-shot edited so is
not deleted by that run; the edited job runs when it is next due. A
delivery channel that is not configured or not loaded is a
configuration error: the one-shot is deleted and the run logged as an
error. A scheduler-driven deletion is not reported to the agent as a
jobs.json edit.

### Heartbeat

One cron job (`id: heartbeat`, `context: "heartbeat"`, every five
minutes by default) that costs nothing while nothing is happening:
the scheduler decides whether to wake the model, and the model decides
what to say. `faff init` creates it with the other default jobs
([Cron](operating.md#cron)).

It is configured like any `agent` job: `enabled`, `schedule` (whose
hours are when it may message you), `model` and `prompt`.

A tick, in order:

1. The scheduler (no model) collects every trigger in
   `workspace/triggers/` and the last line of every
   `workspace/readings/*.jsonl`. Its only decision is whether there are
   triggers.
2. None: the tick ends with no model call and no run log, so
   `faff cron history heartbeat` shows wakes, errors and skipped runs.
3. Triggers: one agent turn, with the same tools and limits as an
   `agent` job. The
   prompt is the job's prompt, the triggers and readings as untrusted
   data, HEARTBEAT.md as standing instructions and the heartbeat's
   recent deliveries. The
   reply is sent unless it is `NO_REPLY`. The triggers it saw are deleted
   once the reply is sent or there is nothing to send (`NO_REPLY`,
   delivery `none`, no usable channel). A failed turn or send keeps them
   for the next wake, as does `faff cron run`, and a trigger file
   rewritten during the wake stays.

HEARTBEAT.md is read only on a wake, with the identity-file checks
([Layers](#layers)); a file that fails them is ignored with a warning.
Nothing evaluates it on its own, and an empty file changes nothing.

**Recent deliveries.** `cron-state.json` keeps each job's last ten
delivered messages from the past two days, cut to 500 characters. The
heartbeat's wake prompt includes its own, so "already told them" is in
front of the model rather than something it would have to remember.

#### Triggers

A sensor drops a trigger file in `workspace/triggers/`, in the format
[Sensor skills](skills.md#sensor-skills) gives. Rollover drops
`memory-*.json` alerts here, and the scheduler its job-health alerts.

#### Readings

A sensor appends one JSON line per run to
`workspace/readings/<source>.jsonl`: `at` (ISO 8601, with an offset),
`summary` (one line the model reads as-is) and `data` (a few fields
worth comparing). The last line is the latest. Each sensor trims its own
file; the shipped ones keep seven days. The directory is in the
workspace so the agent can `file_read` it for history. This is the one
place observations of the world live; a skill's `skills-data/` holds its
state, not its readings.

#### Sensors

A sensor is a skill's `run` script on a `session: "none"` job with
`deliver.mode: "none"`, on whatever cadence the thing deserves. It
fetches, appends a reading, applies a rule against its own state in
`skills-data/<skill>/` and drops a trigger when the rule fires, writing its state first so a failed wake cannot re-alert
every tick. The rules are deterministic on purpose: crossed a number,
not seen before, now due. Whether a finding matters is judged on the
wake, where the context is.

#### Job health

The scheduler raises job-health alerts as triggers with source `cron`,
rollover included, as [`on_failure`](configuration.md#on_failure) sets.

- The `alert_after`th failure in a row raises `<job> failed: <error>`;
  later failures raise `<job> still failing: ...` at most every
  `remind_every_hours`; success after an alert raises
  `<job> working again after <count> failed runs`. Preflight failures
  count as failures; other skipped runs do not.
- A scheduled fire missed at the close of its `catch_up_minutes` window
  (beyond eleven minutes without it) alerts once
  per expected time, for a job that has fired before and is not
  failing. One-shots and the heartbeat are excluded, since an outage
  already alerts.
- Rejected jobs alert when the list of reasons changes to a new
  non-empty one.

The streaks and markers persist in `cron-state.json`, so a restart keeps
them. Nothing is raised while faff is down; a missed fire is reported at
the first tick after restart. Manual runs never alert.

## Memory

- **WORLD.md**: the character's setting, written by the character and
  the operator. Optional; loaded every turn after IDENTITY.md as data.
- **NOW.md**: the agent's current state, one `Label: value` line each.
  Optional; the user creates it, and the agent and the daily
  note keep it true.
  The runtime never clears it.
- **CORE.md**: shared moments, one `YYYY-MM-DD: what happened` line each.
  Optional. Lines are added or retired only when the user agrees; the
  guidance asks for that, but code cannot enforce it. Retired lines go to
  `memory/core-archive.md`, which is not loaded but memory-search finds.
- **MEMORY.md**: a condensed index the agent writes into the template's
  sections (key facts, active projects, key people). Not the source of
  truth.
- **Daily logs** (`memory/daily/YYYY-MM-DD.md`): the detailed record;
  yesterday's loads into every full prompt. In the main conversation,
  today's loads only when another main conversation holds messages from
  today, as after `/new`. Every other full prompt gets it. Written by the
  [daily note](#daily-note) and [rollover](#rollover); the agent writes
  to them only when asked.
- **Person and project files** (`memory/people/`, `memory/projects/`):
  created as needed, found with memory-search, not loaded every turn.
  Rollover settles changes into them.
- **Issues** (`memory/issues.md`): one line per problem the user can fix
  in the agent's setup, kept by [rollover](#rollover) and read by the
  `weekly-state-of-me` reflection.
- **Memory index** (`skills-data/memory-search/index.sqlite`): the
  memory-search skill's FTS5 index over `memory/` and MEMORY.md. The
  skill refreshes it before every search. See the [memory-search
  guide](../templates/workspace/skills/memory-search/HUMAN.md#how-it-works).
- **sessions.db**: conversation history; disposable without losing
  identity.

[`memory`](configuration.md#memory) holds the limits and retention
settings. The user's direct statement in conversation always beats
memory files; files are corrected, they do not arbitrate.

## Security model

### What the agent can reach

- **Files.** The file tools reach only `workspace/`. They cannot touch
  `state/` or write `workspace/config/jobs.json`. Skill scripts and
  shell commands are not confined: they reach everything the container
  user can, `state/` and `backups/` included.
- **Commands.** At the defaults, skill_invoke (`always`) runs any skill
  script without approval, including one the agent has just written,
  and shell_exec (`ask`) asks first. The agent can also schedule its own
  jobs with the cron-manager skill; they run unattended with every
  `always` tool.
- **Secrets.** Skill scripts and shell commands inherit every key in
  `state/.env`, and can read the file, the process environment and the
  snapshots in `backups/`. Any code the agent runs can read every key,
  so use keys you can revoke.
- **Network.** web_fetch refuses private and metadata addresses and a
  URL containing a secret, but at its default `always` it can send
  workspace text out in a URL. Code the agent runs reaches the LAN, the
  Docker host and cloud metadata; blocking that is a host firewall
  matter.
- **User and mounts.** The process runs as uid and gid 1000 (`FAFF_UID`
  and `FAFF_GID` change it), with `workspace/`, `state/` and `backups/`
  mounted read-write and `extensions/` read-only. The image's code is
  owned by root and not writable by it.
- **Limits.** Compose caps the container at 2 GB of memory, 512
  processes and one CPU (change them in `docker-compose.override.yml`).
  The file tools refuse a write that would leave less than 1 GB free;
  code the agent runs is not checked.
- **On the host.** `./bin/faff run` and `cron run` run tools and
  skill scripts on the host, as the operator, outside the container.

[tools](configuration.md#tools) says which setting narrows what.

### Layers

1. **Container boundary.** The container is the perimeter for what
   runs inside it. `faff run` is its process; `faff chat` and
   `faff cron run` join it through `docker compose exec`.
2. **Stdlib-only core.** The core runtime has no third-party Python
   dependencies; optional seam implementations may add packages.
3. **Workspace restriction.** The file tools resolve a path and refuse
   one that lands outside the workspace (a `..` that stays inside is
   allowed). They refuse a symlink as the named file, and writes open it
   with `O_NOFOLLOW`; a symlinked directory is followed only when it
   resolves inside the workspace. A path component matches an existing
   entry differing only in case, because the model capitalises a name
   differently from the file on disk.
4. **Shell controls.** See [Approval](#approval).
5. **Protected paths.** The file tools refuse writes to
   `workspace/config/jobs.json`, naming the cron-manager skill as the
   route, with no approval override. A path starting `state/` is refused
   with a note that only the operator edits it. The identity files and
   `skills/` are the agent's own and writable: it creates skills with
   skill-writer and customises installed ones. The rule about asking
   before rewriting SOUL.md or IDENTITY.md is in the workspace
   AGENTS.md, not in code. `chmod 444` on an identity file stops
   file_write and file_edit, but the runtime user owns the file, so
   file_delete then file_write, or any code the agent runs, still
   replaces it.
6. **Context trust.** Workspace files loaded into context are wrapped as
   untrusted data (layer 7), except the five identity files, the skill
   catalog, the location line, and a SKILL.md loaded through
   skill_invoke, which arrives unwrapped as instructions. An identity
   file must have its exact-case name and not be a symlink, or it is
   skipped. Skill scripts are never trust-checked. So injected text the
   agent writes into an identity file or a SKILL.md is later read as
   instruction; written into memory files or logs it comes back as data;
   written into a skill script it runs.
7. **Injection pipeline** (`runtime/ingest.py`). Untrusted content has
   invisible characters removed and is scanned for injection patterns
   in a copy with lookalike characters normalised. A match blocks the
   content with a reason; otherwise it is wrapped in nonce-tagged
   `<untrusted>` blocks the agent is told to treat as data. The scan
   covers the first 64 KiB and the last 4 KiB of a text.
8. **SSRF protection** on web_fetch: scheme and port restrictions,
   private and reserved ranges blocked after DNS resolution, the
   connection pinned to the checked address, up to five redirects each
   checked the same way, cloud metadata hostnames blocked.
9. **Redaction.** See [Redaction](#redaction).
10. **Permissions and access control.** A call to a tool the registry
    does not know is denied. Senders outside `allowed_users` are dropped.

### Approval

In Telegram and Discord (direct and group)
and `faff chat`, a call needing approval is stored in `state/sessions.db`
and ends the turn; the batch's other calls do not run. Reply `/approve`
to run it once and continue, or `/decline` to discard it. Anyone the
channel accepts can answer. One request waits per conversation, with no
timeout, across restarts; direct chats share it, and a group answers
only its own. Rollover's session retirement, `/new` and `/clear` end it,
and `/retry` is refused while it waits. `/approve` rechecks the
blocklist, the current permission and the workspace files the command
names, and refuses if any changed. An approved command is cached by its
exact text for 300 seconds, unless it has a relative filename glob such
as `*.txt` or a `cd` whose target is not a literal, existing directory.
The files checked are those the command names, in the workspace and in
every directory it `cd`s to; files reached through `bash -c` or a script
are not checked.

Cron agent jobs and the heartbeat cannot ask. There `ask` tools are not
offered, except shell_exec when `tools.shell_preapproved` has patterns,
limited to them. A command matching a pre-approval glob
runs without approval everywhere, unless it contains `;`, `&`, `|`, a
backtick, `$(`, `>`, `<` or a newline once control characters (except tab
and newline) and the invisible characters defined by `runtime/ingest.py`
are removed. All other characters are preserved. The hardline blocklist
checks the sanitised command before permission checking, with no override.

When `tools.shell_commands` is not empty, shell_exec runs a command only
if the first word of each part is on it. Parts are split on `;`, `&&`,
`||`, `|`, `&` (not a redirect's) and newlines, inside quotes too.
Otherwise the model gets a refusal naming the list and up to ten of the
refused words. This happens after
the blocklist and before any permission or approval step. Command
substitution and `bash -c` are not inspected.

The permissions in `tools` do not govern rollover: its file tools always
run, limited by the runtime to the paths in [Rollover](#rollover).

At `always`, skill_invoke runs any script under `skills/<name>/scripts/`
with no approval and no blocklist; at `ask` each call needs approval, and
cron cannot use it. These permissions gate the model's calls only: the
`none` jobs and the
owner's `/skill` command run scripts whatever they say, and the agent
can edit those scripts, so `never` does not stop agent-written code from
running. The shell controls limit how the agent runs a command, not what
code it can run. The system prompt tells the agent to stay in the
workspace; that is guidance, not a boundary.

### Redaction

`runtime/redaction.py` redacts every tool result before it is stored or
sent to the model, every message before it reaches a channel, and
everything capture and rollover send to the memory model, so a key
pasted into chat does not reach memory files. It replaces with
`[REDACTED]` the value of every environment variable whose name ends in
`API_KEY`, `TOKEN`, `SECRET`, `PASSWORD` or `_KEY` (8 characters or
longer), known key, token and JWT formats, and passwords in URLs. It
ignores invisible characters, catches known formats broken across lines,
and normalises compatibility characters (fullwidth letters) and dash and
underscore lookalikes. web_fetch refuses a URL and web_search a query
containing anything it would remove; server-chosen redirect targets are
not checked.

It does not catch a key that is encoded or transformed, a variable's
value or URL password broken across lines, letters from another script
that look alike, a value under any other name or from
`state/commands.json`, or a key that code sends out itself. Files
attached by skills or `file_send` are sent as they are. Redaction keeps
keys out of what the model and the channels see; it does not stop code
the agent runs.

## Tools

| Tool | Notes |
|---|---|
| file_read | negative offset reads from the end |
| file_list | one directory, or with recursive=true the tree below it, returning at most 5,000 entries; optional name glob; size and modified time; sorted by name or newest first; symlinks skipped |
| file_write / file_edit | file_write overwrites or appends and reports the path actually written; file_edit replaces exact text; both lint .py, .json, .toml and .yaml afterwards (informational) |
| file_search | recursive, case-insensitive, exact text only; a search that finds nothing says so if it used `\|` or `.*`; 100 matches by default, at most 5,000 files |
| file_copy / file_move / file_delete | copy and move refuse an existing destination; delete needs recursive=true for a non-empty directory and refuses the workspace root or a directory holding a protected file |
| file_send | sends an existing workspace file with the reply in chat, cron agent jobs and the heartbeat, under file_read's path checks and the [attachment checks](#skills); files are sent as they are |
| image_view | answers a question about a workspace image through `routing.image_understanding`, with no tools in that request; only the answer text, wrapped as untrusted, reaches the conversation model, and its tokens count in the run's usage; images over [`max_image_mib`](configuration.md#max_image_mib) are refused |
| archive_extract | zip and tar (gz, bz2, xz); the destination must not exist; links and special files skipped; every member checked for traversal, duplicates and protected paths before anything is written; 5,000 entries and 100 MB; files 0644 |
| web_search | through the SearchProvider seam; offered only when configured; refuses a query containing a secret |
| web_fetch | refuses a URL containing a secret; up to 50 KiB of text inline, with readable HTML extraction under a separate 5 MiB download cap; save_to writes the raw response (100 MiB cap) under file_write's checks; 30-second socket timeout, within a 120-second limit on the call; SSRF-checked, up to five redirects |
| shell_exec | 600-second timeout, runs in the workspace, blocklist first; see [Approval](#approval) |
| skill_invoke | returns SKILL.md, or runs an action script with the full environment; see [Approval](#approval) |

`runtime/web_fetch.py` owns web_fetch's HTTP connections, SSRF checks,
redirects, bounded response reading and HTML extraction. `ToolRegistry` in `runtime/tools.py`
owns tool permissions and workspace writes.

HTML (`text/html`, `application/xhtml+xml`) is read up to 5 MiB and
reduced to readable text with stdlib `HTMLParser`: head, script, style,
template and SVG are dropped; headings, paragraphs, lists, table rows and
http(s) links are kept. The 50 KiB limit then applies to that text, and
each limit adds its own truncation notice. `save_to` saves the original
bytes.

The file tools' path checks are in [Layers](#layers). The writing tools (file_write, file_edit, file_copy, web_fetch
save_to, archive_extract) refuse a write that would leave less than 1 GB
free.

`file_write` (overwrite and append) and `file_edit` check the resulting
`config/location.json` before saving: valid JSON with an object at the
root, an object for each present `current` or `home` entry, and usable
coordinates wherever supplied. A refusal leaves the file unchanged.
The same coordinate check warns in bootstrap and doctor for both entries,
even without `current`; bootstrap still names only `current.city`.

#### Memory limits

The agent's `file_write` and `file_edit` check MEMORY.md, WORLD.md,
NOW.md, CORE.md and USER.md against [`memory.limits`](configuration.md#memory)
before saving. A write is refused only if it makes a file worse: more lines while over
`max_lines`, or more lines over `max_line_chars`. A file already over
can be trimmed or left no worse. A refusal saves nothing and says what
to shorten; for CORE.md it asks which line the user wants to retire to
`memory/core-archive.md`. Rollover's edits to USER.md are checked
the same way. Its MEMORY.md index changes are exempt, since
unattended settlement must save them, and so are
file_copy, file_move and archive_extract; the nightly check reports
what they leave.

## Configuration

Runtime configuration lives in `state/config.json`;
[Configuration](configuration.md) has its fields, defaults and model
routing.

`state/commands.json` supplies command-seam entries. Never put a key in
it: every skill receives its values and redaction does not cover them.
`workspace/config/jobs.json` holds the scheduler's jobs.

## Operational surface

See Operating for the [CLI reference](operating.md#command-reference)
and [slash commands](operating.md#slash-commands). Slash commands are
handled by the runtime, not the model, though `/new` and `/compact` call
one for capture and compaction.

Docker is required for production: a multi-stage build on a
digest-pinned base, tzdata, BuildKit and rotated logs. `faff` is on
PATH in the image and there is no entrypoint, so `docker compose run
--rm` and `docker compose exec` both take the same `faff <command>`. Use
`exec` while the agent runs and `run --rm` only when it does not, so
one process uses the data at a time.
