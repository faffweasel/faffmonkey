# faffmonkey architecture

This document describes the current implementation. Where it disagrees
with the code, the code takes precedence.

A deliberately minimal, self-hosted personal AI agent. One agent, one
data root, does the boring thing reliably.

## Principles

1. **Security first.** The container is the trust boundary. File tools
   are workspace-restricted; shell and skill subprocesses can access
   state and inherit API keys. Tool permissions have documented defaults
   (see [Configuration](configuration.md#tools)). The core runtime has
   zero external dependencies.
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
  with inbox/ for inbound media), config/ (jobs.json, location.json),
  documents/ and tmp/ (scratch; the runtime saves long shell output
  there and keeps the latest 10 dumps; nothing else is cleaned).
- **state/** holds config.json, .env (secrets), commands.json (named
  commands for skills, see [Command seam](#command-seam)),
  memory-rules.md, summary-rules.md, sessions.db, main-session.lock,
  cron-state.json, channel-telegram.json and channel-discord.json (the
  owner's direct chat, so announcements reach it after a restart),
  logs/ and backups/ (memory backups). File tools cannot reach it;
  shell_exec and skill scripts can, because the container, not the path
  check, is the security perimeter.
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

### Agent loop

`runtime/loop.py`, synchronous. One turn: sync history with the store,
dispatch a slash command or persist the user message, resolve the model,
then call the provider, run any tool calls, append the results and
repeat until a reply with no tool calls.

**Limits.** 50 tool calls and 25 model calls per turn, five hung tools
per turn, a 600-second inactivity timeout and a 3,600-second cap on the
whole turn, so a turn that keeps making progress cannot run all day.
Each provider call uses its model's `timeout` and `retries`. With the
defaults (`timeout: 120`, `retries: 2`) a hung provider uses its three
tries inside one inactivity window and fails over; with a higher timeout
or more retries it may not. Messages queue behind a turn, so a long wait
stalls every one of them.

**Empty replies.** A reply with no text and no tool calls is retried up
to three times. Each retry adds, in the request only, an empty assistant
message and the user message `[Runtime notice, not from the user: your
last turn had no visible response. Please continue.]`. A reasoning model
over an OpenAI-compatible endpoint can put its whole answer in a
`reasoning` or `reasoning_content` field; the provider uses that text when content is empty and
logs the response shape, so the failure is diagnosable.

**Constraints for provider code.** When a turn is cut short mid-batch,
every remaining tool call still gets an error result, since strict
providers reject an assistant message with unanswered tool calls on
every later turn. A message without images carries a `content` string,
empty if need be, except an assistant message with tool calls and no
text, which omits it: an empty string is valid on every OpenAI-compatible
endpoint and a missing key is rejected by Ollama's compat layer. A
message with images carries a list of text and image parts.

**Gap marker.** When the gap between the previous message and the
user's reaches [`gap_marker_minutes`](configuration.md#gap_marker_minutes)
(default 30), the turn's user message gets a prefix such as
`[4 hours later] ` in the request, so the model knows time has passed.
It is never stored.

**Style reminder.** SOUL.md's `## Reminder` section is left out of the
system prompt and sent with every request built from it instead, cron
and heartbeat included, in the form set by the model's `reminder_role`:
appended to the latest user message (`user`, the default) or as a final
system message (`system`). Like the gap marker it exists only in the
request. Compaction, daily capture and rollover build their own prompts
and get no reminder.

**Failure.** A failing turn does not take the channel with it: the loop
replies with the failure and keeps listening, so a provider outage shows
in the conversation instead of killing a channel thread that Docker's
restart policy cannot see.

### Sessions

- **Main**: the one continuous conversation, persisted in sessions.db
  and resumed on restart. Telegram, Discord and `faff chat` share it.
  Turns are serialised by a session lock held for the whole turn and by
  `state/main-session.lock`, which excludes other processes on the same
  data root, `faff cron run` included. Each loop reloads its history
  from the store at the start of every turn, so writes from another loop
  or process reach the next turn. It never switches session mid-turn,
  because the current message was just persisted to it; the only
  mid-turn reload is after an emergency compaction, from the same
  session. `faff chat` does not print cron deliveries, and
  `deliver.channel: "last"` still means the last Telegram or Discord
  chat.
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
`routing` maps each task to a slot: conversation, compaction, heartbeat,
cron_default, image_understanding, memory. `models` is an open map, so
extra slots can be added and named by a job's `model`. Every cron job
without a `model` uses `routing.cron_default`, except the heartbeat,
which uses `routing.heartbeat` (default `cheap`).

**Retries.** Chat, image_view, rollover and cron calls retry rate
limits, server errors, timeouts and connection errors with exponential
backoff, up to `1 + retries` tries per model, then try each of
`fallback_models` in order with its own settings. An auth error or a
refused connection moves to the next model at once. A 429's
`Retry-After` sets the wait; a wait longer than the model's
`max_retry_wait` (default 120 seconds) ends that model's tries. Daily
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
the current time and the user's location, MEMORY.md, today's and
yesterday's daily logs, pending carry-over items, and the preconscious
buffer (the preconscious skill's short list of what is on the agent's
mind).

Main and agent cron jobs and the heartbeat's wake use this full prompt.
`isolated` cron jobs get a reduced one: SOUL.md, IDENTITY.md, the
character files, USER.md, AGENTS.md, the time and MEMORY.md, with no
tools, voice line, catalog, instruction-source policy, daily logs,
carry-over or preconscious buffer. `isolated` and `main` jobs are told
they have no tools and must answer in plain text.

Every file the prompt loads has its complete HTML comments
(`<!-- ... -->`) removed outside fenced code blocks first, so an
operator note in a template never reaches the model; a note addressed to
the agent inside a comment is dropped too. Five places do this: the
files bootstrap loads, HEARTBEAT.md in the heartbeat's wake prompt,
USER.md in rollover's prompt, `state/memory-rules.md` for capture and
rollover, and `state/summary-rules.md` for compaction. Files on disk are
unchanged, and `file_read` keeps comments so exact-match edits can use
the text on disk. Comments go before the injection scan, so a comment
cannot split a pattern past the scanner.

**Character files.** Each gets a fixed line of guidance before its
content, which is wrapped as data like MEMORY.md. No file's handling
depends on another existing. The user creates them in the workspace
root; [Character files](operating.md#character-files) says how.

> Your setting (WORLD.md, yours to edit): your home, job, places, people, routine, and the running jokes, nicknames and phrases that have stuck between you and the user. Change it only when your life does or something new sticks.

> Your current state (NOW.md, yours to edit), last updated <when>: what is true now that should shape your next reply or action, one `Label: value (since when)` line each. Keep each label as written, brackets included. Change a line when it stops being true or something new starts to matter.

> Your core memories (CORE.md): the moments you and the user would both still recognise in a year, one `YYYY-MM-DD: what happened` line each. Add or retire a line only when the user agrees.

NOW.md's `<when>` is the file's modified time in `config.timezone`
(`today HH:MM`, `yesterday HH:MM` or `on YYYY-MM-DD HH:MM`). When NOW.md
has no lines left after comment removal, the guidance has no
`last updated` clause and no content follows; CORE.md's guidance is the
same either way. Whoever writes NOW.md chooses the labels, with any
label guidance in brackets, such as
`Mood (how you feel right now): content (since 14:00)`. Per-turn guidance
does not restate size limits: `file_write` and `file_edit` enforce them
(see [Memory limits](#memory-limits)).

**Size cap.** The system prompt, the tool definitions as sent and the
style reminder are estimated (1 token per CJK character, 1 per 4 bytes
of other text) against two thirds of `compaction.threshold` times the
model's context window, 50% at the default. Over the cap, `faff chat`
and `faff run` refuse to start and print a breakdown by file, tool
definitions and reminder; `--allow-overflow` starts with a warning, and
cron always does.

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

Compaction runs when the request reaches `compaction.threshold` (default
0.75) of the context window, when the uncompacted messages reach 400,
on `/compact`, or when the provider returns a context-length error. The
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
model's. The last `compaction.protect_last_n` messages (default 20) stay
as they are, and a tool call and its result are never split. If the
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

Recording the day is the loop's job, not the model's. After a reply in
the main session, when
[`daily_note.every_turns`](configuration.md#daily_note) user turns or
`daily_note.every_minutes` minutes have passed since the last note,
capture sends the user and assistant text since then to the
`routing.compaction` model, then the conversation model if that fails.
The model answers through one tool, `daily_note(content)`, or with
`NOTHING_TO_SAVE`. Group sessions never feed the daily log, an idle
session makes no calls, and `/new` captures once before starting a new
session, whether or not capture succeeds.

The request carries a fixed prompt and the operator's rules from
`state/memory-rules.md` (the shipped default when absent), and stays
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

`/clear` removes the daily log entries covering the cleared
conversation, then deletes it and starts a new one. Anything saved to a
person, project or MEMORY.md at the user's request stays.

### Rollover

Nightly at `memory.rollover_at` in `config.timezone`, the scheduler runs
the built-in `rollover` job: the day's conversation is settled into
memory files, the main session is retired, and old data is deleted. The
id is reserved in jobs.json, and `faff cron run` cannot run it. Each run
writes a run log under `rollover`, shown by `faff cron history rollover`
and `faff status`.

**Firing and retries.** A fire missed by more than the cron catch-up
window (eleven minutes) waits for the next night, which then reads
everything since the last settled chunk. A failed fire stays pending in
cron-state.json and retries with backoff, including after a restart. It
gets the same preflight as cron jobs. Rollover never waits for the
conversation: if the main session is in use it fails with
`main session in active use; rollover deferred` and retries later.

**Settlement.** Rollover reads the user and assistant text since the
last settled chunk, compacted rows included, across live and retired
main sessions. It splits that text at local midnight and at 40% of the
`routing.memory` model's window, cutting a single message that is too
big in the middle. Each chunk goes to the model with USER.md, the dated
daily log, the person and project file names, and the operator's rules
from `state/memory-rules.md`. Only the operator edits that file. The
model can read MEMORY.md and memory/, edit existing MEMORY.md,
`memory/issues.md` and person and project files by exact match, convert
an old person or project file, and replace the chunk's daily log. The
rules ask it to merge and correct the log under `memory.daily_log_kb` KB
(default 10), read a file before changing it, and keep `## Current`
true while adding dated changes to `## History`. A changed person or
project file that MEMORY.md does not list gets a line in its
`## Active projects` or `## Key people`. A write
matching an injection pattern is stored with the match redacted and a
`[WARNING: rollover write flagged: <reason>]` line. The model ends with
`ROLLOVER_DONE`, within 25 model calls per chunk. Each finished chunk
is saved at once, so a retry starts after the last finished chunk.

**Person and project files** have a title, `## Current` for what is true
now, then `## History` for older text and dated changes. The first time
rollover changes a file without `## Current`, it converts it: the model
writes the Current text and the runtime moves the old text under History,
demoting its headings so none can end History early.

**Checks.** After a chunk, the runtime checks every person and project
file it changed: both headings, Current first, and every History line
from before the fire still there. The daily log must exist and keep at
least 40% of its size before the fire. A failure goes back to the model
once, naming the file and check. If it persists, the file is restored
from its backup, losing that night's other edits to it, and the alert
`memory-<check>.json` is dropped in the heartbeat's trigger tray (see
[Triggers](#triggers)). A log over `memory.daily_log_kb` raises
`memory-log-size.json`, with no retry or restore. A fire retried after
the user has talked still compares against the backup from before its
first attempt, so a History line deleted on a forget request in between
reads as removed, and a restore brings it back.

**Backups.** Before the fire first changes a file, rollover copies it to
`state/backups/memory-<UTC time>/` at its workspace-relative path; a file
it creates is listed in `created.txt` there. One directory belongs to
each pending fire and always holds the files as they were before it.
Restoring a file means copying it back to its workspace path.

**After the chunks.** A successful run then:

- removes lines from MEMORY.md's `## Active projects` and `## Key people`
  whose every named file is missing or unchanged for more than
  `memory.list_cleanup_days` days (default 30; `0` disables this);
- checks MEMORY.md, WORLD.md, NOW.md and CORE.md against `memory.limits`
  and raises `memory-budget.json` for a file over them, at most once per
  `memory.warn_every_days` (default 1; `0` disables); nothing is trimmed,
  and rollover never writes the character files or sends them to its
  model;
- removes closed issues older than `memory.closed_issue_days` (default
  90; `0` keeps them) and raises one `memory-issues.json` alert listing
  new, repeated and reopened issues;
- retires the live main session if it has messages and starts a new one;
- applies retention.

**Issues.** `memory/issues.md` holds one line per underlying problem,
in the same chunk conversation, with no extra model call. The operator's
Issues section in `state/memory-rules.md` decides what counts: failures
shown in conversation, corrections of the agent's behaviour,
user-corrected facts, and requests nothing installed can meet. Each line
is:

```text
- <slug> | <kind> | <status> | <count> | <first seen> | <last seen> | <summary>
```

`kind` is `failure`, `mistake`, `fact` or `missing`. A repeat raises the
count; a repeat of `fixed` or `rule` reopens the issue, while `accepted`
stays. When the user says an issue is fixed, to leave it, or to make it
a rule, its status becomes `fixed`, `accepted` or `rule` with the date.

#### Retention

`memory.retain_days` (default 7; `0` keeps everything) applies at the
end of a successful run. Retired sessions and their messages older than
that are deleted, as are older compacted messages in any session; uncompacted
messages in a live session stay whatever their age. Deleted rows are
overwritten (SQLite `secure_delete`), though an old page can remain in
`sessions.db` until the next checkpoint. Memory backup directories older
than the cutoff are removed, except the current fire's. Nothing is
deleted after a failure, so unsettled messages are never lost.

Tarballs in `$FAFF_HOME/backups/` keep `sessions.db` as it was when
taken. `faff update` keeps the newest five `update-` and `pre-restore-`
tarballs; any other tarball stays until the operator deletes it.

## Seams and wiring

A seam is a typed `Protocol` in `src/faffmonkey/seams/` that abstracts
a swappable dependency. Every optional seam has a noop default, so the
agent runs with no optional config. A provider is required (`models.main`),
and `faff run` needs at least one channel. A noop that produced a result
would mislead the model, so the search and transcriber noops raise
instead: an empty result list reads as "the web has no answer", and a
placeholder transcript would be stored as the user's own words. The
synthesiser noop returns no audio.

| Seam | Built-in | Contrib implementations |
|---|---|---|
| Channel | CLI, noop | Telegram, Discord |
| Provider | OpenAI-compatible | (provider data JSON files) |
| Transcriber | noop | OpenAI-compatible STT (stdlib) |
| Synthesiser | noop | OpenAI-compatible TTS (stdlib) |
| SearchProvider | noop | Brave |

`wiring.py` is the single file that imports concrete **seam**
implementations from config. The CLI resolves channels through the same
`_import_class`/`_validate_protocol` helpers, and the runtime imports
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
`workspace/config/` holds only files shared across skills
(`location.json`) and `jobs.json`, which the file tools cannot write.
[Skills](skills.md) covers writing one and the full inventory.

**Two documents per skill.** SKILL.md is for the model: when to invoke,
actions, how to read the output. HUMAN.md is for people: setup,
configuration, maintenance. It is never loaded into context.

**Progressive disclosure.** Every full system prompt lists each skill's
name and description, one line each. A skill_invoke call without an
action returns the SKILL.md body; a call with an action runs the script
without it. Scripts and references are read only on demand. A skill
whose frontmatter `requires` names an env var or binary the host lacks
is left out of the catalog rather than offered and then failing; a
required variable counts as present when the process environment or
`state/commands.json` supplies it. Skills are live on creation: no
enable or disable, delete the directory to remove one.

**Invocation.** An action is a script name: `index` runs `scripts/index`
or `scripts/index.py`, with no name translation. If SKILL.md lists
`actions`, only those run. Scripts run under `python3` in the workspace,
with the parent environment plus `WORKSPACE`, `SKILL_DATA`, `TZ`, a
`MEDIA_PREFIX` made fresh for each run, and the command-seam entries. A
script must not share a name with a Python stdlib module, since its
directory is first on `sys.path`. The result is stdout, then stderr,
then `[exit code: N]` on failure, or `(no output)`. A cron
`session: "none"` job runs the `run` action.

**Attachments.** A stdout line starting with the run's `MEDIA_PREFIX`
names a workspace file to send with the reply and is left out of the
text; any other line, a plain `MEDIA:` one included, is text, so output
the script did not mean as an attachment cannot send a file. Each file
must resolve inside the workspace, exist, be a regular file and fit
[`max_attachment_mib`](configuration.md#max_attachment_mib) (default 20
MiB); a rejected file is dropped and the output gains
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
hash in `workspace/skills/.origin.json`. `faff update` replaces an
unmodified built-in when its template changes and leaves a locally
modified one alone. Contrib skills update only through
`faff skill install`. Installing a skill creates no cron jobs. See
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

**Job fields.** `id`; `schedule` (5-field cron, day-of-week accepts 7
for Sunday; with day-of-month and day-of-week both set, either matches)
or `at` (one-shot); `prompt` or `skill`; `session`; `model` (a slot
name); `deliver` (an object: `mode` `announce` or `none`, and
`channel`); `enabled`; `on_failure` (see [Job health](#job-health));
`context: "heartbeat"` for the heartbeat. Jobs are validated as whole
shapes: `enabled` must be a real boolean (the string `"false"` is truthy
and is what LLM-written JSON produces), only `session: "none"` reads
`skill`, and every other mode needs a `prompt`. A rejected job is logged,
skipped and raised as a heartbeat trigger.

#### Session modes

- `agent` (the default): one tool-capable turn in a fresh session. `ask`
  tools are not offered, since nobody can approve; shell_exec is offered
  only when `tools.shell_preapproved` has patterns, limited to them. An
  image in the request still goes to `routing.image_understanding`,
  because a slot chosen for text cannot necessarily read a picture.
- `isolated`: one completion in a fresh context, no tools.
- `main`: one completion inside the live conversation, no tools. The
  exchange is written only once the reply is non-empty, since every row
  in the shared session is replayed on every later turn.
- `none`: no model. Runs the skill's `run` script directly, at zero
  tokens. The script takes no arguments, keeps its state in
  `SKILL_DATA`, and prints `NO_REPLY` or a message; empty output is a
  failed run.

No mode is both tool-capable and in the live conversation, by design: a
tool-calling loop driven by the scheduler in the shared session would be
a second agent in the user's conversation. `agent` has tools and no
history; `main` has history and no tools.

A completion that comes back as tool-call syntax is asked once more for
plain text and fails rather than sending raw XML. Any mode re-prompts
once on a reply that only acknowledges the job ("on it") instead of
doing it. A provider that returns nothing is a failed run, not a
delivered "empty response" message; for the heartbeat it is logged as
a success, nothing is sent and its triggers are deleted.

#### Delivery

With `announce`, the reply is sent unless it is a bare `NO_REPLY`
(quotes, backticks and trailing punctuation tolerated), which sends
neither text nor files. A delivered reply is appended to the main
session as an assistant message tagged with the job id, so replying to a
morning briefing has the briefing in its history. `deliver.channel:
"last"` is the channel the user last sent a direct message on, kept in
`cron-state.json`, falling back to the first running channel by name
(`discord` before `telegram`); the
wizard-created jobs use it, so nothing is tied to whichever wizard ran
first. `faff cron run` has no channels: it prints the output and says
where the scheduler would deliver it.

**Failures.** Backoff runs from 30 seconds to 60 minutes and resets on
success. A tick looks back eleven minutes for a fire it owes, which
covers a late tick and a brief restart without replaying a morning's
jobs after a long outage. Last fires and backoff persist in
`state/cron-state.json`, so a restart neither re-runs a job nor clears
an hour of backoff against a dead provider. Run logs are JSONL in
`state/logs/cron/`, stored in UTC and shown in the configured timezone,
kept 14 days and 2,000 lines per job.

A one-shot is deleted once it has run and been delivered. A failed
model or skill run never deletes it, since a reminder destroyed by one
provider hiccup is unrecoverable, and neither does `faff cron run`. A
send that raises keeps the one-shot and its message in memory, and the
retry sends only the parts that did not arrive, without running the
model again; a restart runs the job again. A delivery channel that is
not configured or not running is a configuration error: the one-shot is
deleted and the run logged as an error. A scheduler-driven deletion is
not reported to the agent as a jobs.json edit.

### Heartbeat

One cron job (`id: heartbeat`, `context: "heartbeat"`, every five
minutes by default) that costs nothing while nothing is happening:
scripts decide whether to wake the model, and the model decides what to
say. The first channel wizard creates it, delivering to `last`, with the
`morning` job (07:05, agent, morning-routine skill) and the silent
`preconscious-decay` job (06:01, `none`), whichever are missing.
`faff init` cannot, because there is no channel to deliver to yet.

A tick, in order:

1. Skipped when `heartbeat.enabled` is false or the hour is outside
   `heartbeat.active_hours`, logged as a skipped run.
2. The watchdog (the heartbeat skill's `run` script, no model) checks
   that the morning routine ran by `morning_deadline_hour` (default 8,
   in `skills-data/heartbeat/config.json`, raised once a day), collects
   every trigger in `skills-data/heartbeat/triggers.d/` and the last line
   of every `workspace/readings/*.jsonl`, and writes
   `skills-data/heartbeat/triggers.json`. Its only decision is whether
   there are triggers.
3. None: the tick ends with no model call and no run log, so
   `faff cron history heartbeat` shows wakes, errors and skipped runs.
4. Triggers: one agent turn on `routing.heartbeat` (or the job's
   `model`), with the same tools and limits as an `agent` job. The
   prompt is the job's prompt, the triggers, the readings, HEARTBEAT.md
   as standing instructions and the heartbeat's recent deliveries. The
   reply is sent unless it is `NO_REPLY`, and the triggers it saw are
   deleted; a turn that raised keeps them for the retry.

HEARTBEAT.md is read only on a wake, with the identity-file checks (an
exact-case name, not a symlink); a file that fails them is ignored with
a warning. It says how to weigh what the sensors found and when to stay
quiet. Nothing evaluates it on its own, and an empty file changes
nothing.

The watchdog runs inside the tick rather than as its own job: it cannot
drift out of step with the tick that reads it, and a separate run would
consume the once-a-day checks before the tick saw them.

**Recent deliveries.** `cron-state.json` keeps each job's last ten
delivered messages from the past two days, cut to 500 characters. The
heartbeat's wake prompt includes its own, so "already told them" is in
front of the model rather than something it would have to remember.

#### Triggers

A sensor drops `skills-data/heartbeat/triggers.d/<source>-<key>.json`
with `at`, `source`, `kind` and `text`. `text` is the line the model
reads and the only required field; `kind` is `alert` (a line was
crossed), `occasion` (something is due) or `new` (something appeared),
and anything else reads as `alert`. The file stem stands in for a
missing `source`. Writing the same key again replaces the file. Only
names of letters, digits, `.`, `_` and `-`, starting with a letter or
digit, are deleted after a wake. The heartbeat skill's `poke` action
drops an `occasion` trigger; an `agent` job whose prompt invokes `poke`
gives a "look around" wake at a fixed time even when no sensor has
found anything. Rollover drops `memory-*.json` alerts here, and the
scheduler its job-health alerts.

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
`skills-data/<skill>/` (a threshold in that directory's `config.json`,
ids already seen, the last known condition) and drops a trigger when the
rule fires, writing its state first so a failed wake cannot re-alert
every tick. The rules are deterministic on purpose: crossed a number,
not seen before, now due. Whether a finding matters is judged on the
wake, where the context is. The contrib `aqi` and `weather` skills are
the shipped sensors. `reminders` delivers each reminder itself and also
drops an `occasion` trigger, so the wake can add advice if the readings
argue with the plan.

#### Job health

The scheduler raises job-health alerts as triggers with source `cron`,
rollover included. Top-level `on_failure` in `state/config.json`
defaults to `{"alert_after": 1, "remind_every_hours": 24}`; a job's own
`on_failure` overrides either key, and rollover uses the top-level one.
See [on_failure](configuration.md#on_failure).

- The `alert_after`th failure in a row raises `<job> failed: <error>`;
  later failures raise `<job> still failing: ...` at most every
  `remind_every_hours`; success after an alert raises
  `<job> working again after <count> failed runs`. `alert_after: 0`
  silences all three; `remind_every_hours: 0` only the reminders.
  Preflight failures count as failures; other skipped runs do not.
- A scheduled fire missed beyond the eleven-minute window alerts once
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
- **NOW.md**: the agent's current state, one `Label: value (since when)`
  line each. Optional; the user creates it and the agent keeps it true.
  The runtime never clears it.
- **CORE.md**: shared moments, one `YYYY-MM-DD: what happened` line each.
  Optional. Lines are added or retired only when the user agrees; the
  guidance asks for that, but code cannot enforce it. Retired lines go to
  `memory/core-archive.md`, which is not loaded but memory-search finds.
- **MEMORY.md**: a condensed index the agent writes into the template's
  sections (key facts, active projects, key people). Not the source of
  truth.
- **Daily logs** (`memory/daily/YYYY-MM-DD.md`): the detailed record;
  today's and yesterday's load into every full prompt. Written by the
  [daily note](#daily-note) and [rollover](#rollover); the agent writes
  to them only when asked.
- **Person and project files** (`memory/people/`, `memory/projects/`):
  created as needed, found with memory-search, not loaded every turn.
  Rollover settles changes into them.
- **Issues** (`memory/issues.md`): one line per recurring problem,
  kept by [rollover](#rollover). The heartbeat passes each alert on.
  When the user says to make an issue a rule, the agent adds it to the
  workspace AGENTS.md and says so. The weekly reflection skill reviews
  the file.
- **Memory index** (`skills-data/memory-search/index.sqlite`): the
  memory-search skill's FTS5 index over `memory/` and MEMORY.md. The
  skill refreshes it before every search, and the loop refreshes it after
  its own writes (a daily note, a rollover change), so it does not fall
  behind when the agent goes days without searching. A failed refresh is
  logged and never fails the write. See the [memory-search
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
- **On the host.** `./bin/faff chat`, `run` and `cron run` run tools and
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
   skill-writer and customises installed ones (a modified built-in is
   left alone by `faff update`, which says so). The rule about asking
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
10. **Permissions and access control.** Known tools missing from config
    keep their defaults; a call to a tool the registry does not know is
    denied. Senders outside `allowed_users` are dropped.

### Approval

shell_exec defaults to `ask`. In Telegram and Discord (direct and group)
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
as `*.txt`.

Cron agent jobs, the heartbeat and rollover cannot ask. There `ask`
tools are not offered, except shell_exec when `tools.shell_preapproved`
has patterns, limited to them. A command matching a pre-approval glob
runs without approval everywhere, unless it contains `;`, `&`, `|`, a
backtick, `$(`, `>`, `<` or a newline once every character other than
printable ASCII, tab and newline is removed. The hardline blocklist is checked first, with no override.

At `always`, skill_invoke runs any script under `skills/<name>/scripts/`
with no approval and no blocklist; at `ask` each call needs approval, and
cron cannot use it. These permissions gate the model's calls only: the
heartbeat watchdog, `none` jobs, the memory index refresh and the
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

| Tool | Default | Notes |
|---|---|---|
| file_read | always | negative offset reads from the end |
| file_list | always | one directory, or with recursive=true the tree below it, returning at most 5,000 entries; optional name glob; size and modified time; sorted by name or newest first; symlinks skipped |
| file_write / file_edit | always | file_write overwrites or appends and reports the path actually written; file_edit replaces exact text; both lint .py, .json, .toml and .yaml afterwards (informational) |
| file_search | always | recursive, case-insensitive; 100 matches by default, at most 5,000 files |
| file_copy / file_move / file_delete | always | copy and move refuse an existing destination; delete needs recursive=true for a non-empty directory and refuses the workspace root or a directory holding a protected file |
| file_send | always | sends an existing workspace file with the reply in chat, cron agent jobs and the heartbeat, under file_read's path checks and the [attachment checks](#skills); files are sent as they are |
| image_view | always | answers a question about a workspace image through `routing.image_understanding`, with no tools in that request; only the answer text, wrapped as untrusted, reaches the conversation model, and its tokens count in the run's usage; images over [`max_image_mib`](configuration.md#max_image_mib) (default 10 MiB) are refused |
| archive_extract | always | zip and tar (gz, bz2, xz); the destination must not exist; links and special files skipped; every member checked for traversal, duplicates and protected paths before anything is written; 5,000 entries and 100 MB; files 0644 |
| web_search | always | through the SearchProvider seam; fails if unconfigured; refuses a query containing a secret |
| web_fetch | always | refuses a URL containing a secret; up to 50 KB of text inline; save_to writes the raw response (100 MB cap) under file_write's checks; 30-second socket timeout, within a 120-second limit on the call; SSRF-checked, up to five redirects |
| shell_exec | ask | 600-second timeout, runs in the workspace, blocklist first; see [Approval](#approval) |
| skill_invoke | always | returns SKILL.md, or runs an action script with the full environment; see [Approval](#approval) |

Every file tool is workspace-only and refuses symlinks; the tools that
change files also refuse protected paths. The writing tools (file_write, file_edit, file_copy, web_fetch
save_to, archive_extract) refuse a write that would leave less than 1 GB
free.

#### Memory limits

The agent's `file_write` and `file_edit` check MEMORY.md, WORLD.md,
NOW.md and CORE.md against `memory.limits` before saving, counting
non-blank lines after comment removal and line length in characters. A
write is refused only if it makes a file worse: more lines while over
`max_lines`, or more lines over `max_line_chars`. A file already over
can be trimmed or left no worse. A refusal saves nothing and says what
to shorten; for CORE.md it asks which line the user wants to retire to
`memory/core-archive.md`. Rollover's own edits are exempt, since
unattended settlement must save its index changes, and so are
file_copy, file_move and archive_extract; the nightly check reports
what they leave.

## Configuration

Runtime configuration lives in `state/config.json`. Loading rejects
invalid types, plain `http://` to a provider that is not local, and
malformed secret-variable names. See [Configuration](configuration.md)
for fields, defaults and model routing.

Secrets enter the runtime through environment variables, which compose
loads from `state/.env` when it creates the container.
`state/commands.json` supplies command-seam entries. Never put a key in
it: every skill receives its values and redaction does not cover them.
`workspace/config/jobs.json` holds the scheduler's jobs.

## Operational surface

See Operating for the [CLI reference](operating.md#command-reference)
and [slash commands](operating.md#slash-commands). Slash commands are
handled by the runtime, not the model, though `/new` and `/compact` call
one for capture and compaction. Telegram registers them as the bot's
command menu.

Docker is required for production: a multi-stage build on a
digest-pinned base, tzdata, BuildKit and rotated logs. `faff` is on
PATH in the image and there is no entrypoint, so `docker compose run
--rm` and `docker compose exec` both take the same `faff <command>`. Use
`exec` while the agent runs and `run --rm` only when it does not, so
one process uses the data at a time.
