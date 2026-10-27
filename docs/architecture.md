# faffmonkey architecture

This document describes the current implementation. Where it disagrees
with the code, the code takes precedence.

A deliberately minimal, self-hosted personal AI agent. One agent, one
config directory, does the boring thing reliably.

## Principles

1. **Security first.** The container is the trust boundary. File tools
   are workspace-restricted; shell and skill subprocesses can access
   state and inherit API keys. Tool permissions have documented defaults
   (see [Configuration](configuration.md#tools)). The core runtime has
   zero external dependencies.
2. **Upgrades just work.** The data directory is the contract. Replace
   the container, data survives. Schema changes follow
   expand-migrate-contract.
3. **Extend via seams, not plugins.** Typed interfaces for every
   swappable concern, each with a noop default, wired from config. No
   runtime discovery, no plugin manifests.

Deliberate non-goals: no multi-agent orchestration, no MCP, no web UI,
no GUI config, no skill marketplace, no vector store in core, no wake
word, no conversation undo or versioning (the user has git).

## Directory layout and ownership

```
Checkout (git-tracked, disposable):
src/faffmonkey/     core code, stdlib-only
contrib/            reviewed reference extensions, skills, provider data
templates/          default workspace files and built-in skills

Data root ($FAFF_HOME, default ~/.faffmonkey; never in the checkout):
workspace/              agent workspace, bind-mounted read-write
state/                  runtime config and secrets; outside the file-tool boundary
extensions/             active extensions, user-controlled, mounted read-only
backups/                faff backup and faff update snapshots
requirements.extra.txt  extension pip deps (a build mirror stays in the checkout)
```

Runtime data lives outside the disposable checkout so replacing the
code preserves the data.
Inside the container the image pins FAFF_HOME=/app, where compose
mounts the host's data root, so container paths never change. On the
host, bin/faff reads FAFF_HOME from the .env beside docker-compose.yml
(config.apply_compose_env) when the shell has not set it, so the setup
wizards and compose always resolve the same data root; a second agent
is a second checkout with its own .env and data root.

- **workspace/** is the agent's filesystem: SOUL.md, IDENTITY.md,
  USER.md, AGENTS.md, HEARTBEAT.md, MEMORY.md, LEARNINGS.md, memory/,
  skills/, skills-data/, shared/ (file exchange, with inbox/ for
  inbound media), config/ (jobs.json, location.json), documents/.
- **state/** holds config.json, .env (secrets), commands.json,
  sessions.db, main-session.lock, trusted.json, cron-state.json, logs/,
  backups/ (memory backups). File tools cannot reach it; shell can,
  because the container, not the path check, is the security perimeter.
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

Redaction runs before synthesis so secrets are never spoken. Voice
replies are synthesised only when the inbound message was voice, and
the text reply always accompanies the audio. A transcript is marked
`[voice note, transcribed]` and the system prompt states both facts
when voice is configured, so the agent neither hunts for an audio file
nor denies being able to send voice. Inbound images route
through the `vision` model slot when configured. Access control is a
per-channel `allowed_users` list; unknown senders are dropped silently.

Inbound images land in `workspace/shared/inbox/` and the **path**, not
the bytes, travels with the message and into sessions.db. History stays
small, the file remains addressable by the agent's file tools, and the
bytes are read and base64-encoded only when a request is built. A turn
whose request carries any image resolves the `image_understanding`
route; if none is configured it falls back to `conversation` with a
warning. At most four images are expanded per request and older ones
degrade to a text reference, so a long photo conversation cannot grow
into a megabyte of base64 per turn.

### Agent loop

`runtime/loop.py`. Synchronous. One turn: sync history with the store,
slash-command dispatch, persist the user message, resolve the model
slot, then the completion loop: call the provider, dispatch any tool
calls through the registry, append results, repeat until a text-only
response. Guards: 50 tool calls per turn, 25 LLM round-trips per turn,
and two turn clocks: a 600s inactivity timeout that genuinely resets on
each provider response and each tool result, plus a 3600s absolute cap
so a turn that keeps making progress cannot run all day. Each provider
call times out after 120s by default (`timeout` on the model entry), so
a hung provider spends its 3 attempts inside one inactivity window and
fails over; messages queue behind a turn, so a long wait here stalls
every one of them. Empty responses retry up to 3 times with a nudge;
before that can trigger, the provider parser treats a response whose
content is empty but whose reasoning/reasoning_content field carries
text (reasoning models over OpenAI-compatible endpoints, e.g. Kimi via
Ollama Cloud) as that reasoning text, and logs the response shape whenever
content comes back empty so the failure is diagnosable. When a turn is cut short
mid-batch, every remaining tool call still gets an error result, since
an assistant message with unanswered tool calls is rejected by strict
providers on every later turn. On the wire every message carries a
`content` string, empty if need be, unless it is an assistant message
with tool calls: an empty string is valid on every OpenAI-compatible
endpoint, a missing key is rejected by Ollama's compat layer.

A failing turn does not take the channel with it. `run()` contains
errors per message, replies with the failure, and keeps listening, so
a provider outage is visible in the conversation rather than killing
a channel thread that Docker's restart policy cannot see.

An inbound voice message that cannot be transcribed is answered with a
note and starts no agent turn.

### Sessions

- **Main**: the one continuous conversation, persisted in sessions.db
  (WAL), resumed on restart. Under `faff run` every channel loop keys
  it on `MAIN_SESSION_KEY`, so Telegram and Discord share the same
  history. Turns are serialised by a shared reentrant session lock held
  for the whole turn. It also holds an flock on `state/main-session.lock`,
  excluding other processes using the same data root, including
  `faff cron run`. Each loop reloads its history from the store at the
  start of every turn, under the session lock, so writes from another
  loop or another process reach the next turn. It never reloads mid-turn,
  because a mid-turn reload replaces the session the current message
  was just persisted to. A group or guild message
  (`InboundMessage.group_id`, set by the channel)
  switches the loop to a `<channel>:<group>` session for that turn, so
  a reply the whole room reads never draws on the direct conversation.
  The reply carries the same `group_id` (`OutboundMessage.group_id`)
  and the channel sends it to that room; a message without one, which
  is every cron announcement, goes to the owner's direct chat, the
  only target a channel remembers across restarts. The group session
  isolates history only: the system prompt is the full bootstrap,
  memory files included, and AGENTS.md rather than code keeps it out
  of the room.
  `faff chat` joins the main session and takes the same lock. Cron
  deliveries recorded in the main session are in its history from its
  next turn but are not printed to the terminal. `deliver.channel: "last"`
  still means the last Telegram or Discord channel: `faff chat` cannot
  tell `faff run`'s scheduler where the user last spoke.
- **Isolated**: fresh context for completion-only cron runs, ephemeral.
- **Agent** (cron only): one ephemeral tool-capable AgentLoop turn.
  Its history stays in memory. Standard loop budgets apply, and `ask`
  permissions are denied with a "not available on this channel" result.
  `job.model` routes the turn, except that a request carrying an image goes to
  `image_understanding` whatever the override says (see cron modes
  below). The agent session's history is discarded. File tools and skill
  actions can leave workspace changes; the scheduler separately records
  run logs and appends delivered replies to the main conversation.

Rollover's retention deletes retired sessions and compacted messages after `memory.retain_days`.

### Model routing

Three model slots by default (`main`, `cheap`, `vision`), and routing
rules mapping tasks to slots: conversation, compaction, heartbeat,
cron_default, image_understanding, memory. `models` is an open map, so extra
slots can be added and named by a job's `model` override. Cron jobs can
override per job. On rate-limit, timeout, or connection errors the
provider layer retries with exponential backoff (honouring retry_after)
then walks `fallback_models`; auth errors skip retry and fall through
immediately.

Before cron, heartbeat and rollover runs, local provider endpoints receive a
preflight probe without credentials. Reachable results are cached for
five minutes and failures for one minute. Any HTTP status counts as
reachable; a transport failure skips the run with `preflight failed`.
Remote endpoints are not probed.

Cron jobs on `session: "agent"` resolve `cron_default` like every other
mode, so `"cron_default": "cheap"` covers every job without a `model`.

### Bootstrap (system prompt assembly)

`runtime/bootstrap.py` assembles, in order: SOUL.md, IDENTITY.md,
USER.md, AGENTS.md, tool summary, voice note (when a transcriber or
synthesiser is configured), skill catalog (names and descriptions
only), instruction-source policy, current time and location, MEMORY.md,
LEARNINGS.md, today and yesterday's daily logs (memory/daily/YYYY-MM-DD.md),
pending carry-over items, and the preconscious buffer. Isolated cron
sessions load a reduced subset: SOUL.md, IDENTITY.md, USER.md, AGENTS.md,
the time and MEMORY.md. Main and agent cron sessions use the full
bootstrap; main jobs include conversation history but have no tools.
The heartbeat runs the watchdog first. When triggered, it starts an
agent turn with the full bootstrap and adds the triggers, readings,
HEARTBEAT.md and recent announcements to the job prompt.

Bootstrap tokens are counted (len/3.5 heuristic) against a hard 60%
cap of the model's context window; overflow refuses to start with a
per-file breakdown (`--allow-overflow` overrides).

Carry-over is a shared to-do list, not an outbox. Items are read at
bootstrap into every session's prompt and stay pending until the
operator or the agent resolves one with the skill's `done` action. The
runtime never marks an item done on its own: a follow-up nobody has
got to must survive into the next prompt, which is the one case the
feature exists for. The cost is that an unresolved item is paid for on
every turn until somebody says it is finished.

Pending `simmering` items promote to `normal` once they are 3 days old.
This happens in `_load_carry_over`, under the queue lock it already
holds, so the priority sort in the same pass sees the new value. The
carry-over skill's `get` action applies the same rule for the agent's
own reads; bootstrap does not depend on the agent invoking it.

### Compaction

When the request (system prompt plus history) crosses the threshold
(default 0.5 of the context window), the uncompacted message count reaches the
hard limit (400), the user runs `/compact`, or the provider returns a
context-length error. The system prompt counts because it can be 60%
of the window on its own, and tool results count whole, as the
provider receives them, not at the 2,000-character cut the summariser
sees. The window is the turn model's: a cron job on another slot or a
`/model` switch mid-session is sized from its own model.

The summary request is chunked to the compaction model's window (half of
it per request, in characters through the same ratio `count_tokens`
uses), each chunk folded into the running summary with the re-summary
prompt. The compaction slot is normally `cheap`, whose window can be a
fraction of the conversation model's; a single request holding the whole
head is refused by exactly the pairings that need summarising most.
Pipeline: summarise via the compaction-routed model into structured sections,
then mark the summarised rows compacted and add the summary, so the prompt
holds the summary plus a protected tail
(`protect_last_n`, default 20, minimum 1; tool-call/result pairs never
split).
Compacted rows stay in sessions.db, out of the prompt; daily capture still
reads them. An orphaned tool result in the tail is marked compacted.

Summarisation tries the routed compaction model, then the `cheap` model
slot if it differs, then deterministic truncation. Model failures
therefore do not prevent context reduction.

A tool call that is still unanswered when its turn is compacted gets a
stub error result. Its timestamp keeps it beside the assistant message
that issued the call, preserving tool-call/result ordering when history
is reloaded.

### Daily note

Recording the day is the loop's job, not the model's. Capture runs only
in the main session; group and guild sessions never feed the daily log.
Capture also runs once at `/new`, before retiring the session, without
checking the thresholds. `/new` always starts a new session, even when
capture fails; the old messages stay in sessions.db.
After each reply in the main session, capture first catches up inactive
main sessions retired on the current local date in the configured
timezone, oldest first, whether or not the current session is due.
Sessions retired before local midnight are excluded. A failed capture
does not stop the remaining sessions or the current session's capture.
Sessions with nothing past their marker make no model call. Then
`daily_note_due` checks the user turns since the last note (the cursor
is `sessions.daily_note_at`, the timestamp of the last message noted,
so it survives restarts and is shared by every loop on the session).
When `every_turns` have accumulated or `every_minutes` have passed
since the last capture, whichever first, `daily_note` sends the user and
assistant text since the cursor with a single tool, `daily_note(content)`.
A capture requires at least one new user message; before the first
capture, elapsed time is measured from the first pending user message.
Entries carry the time of the latest message they cover, converted to
the configured timezone. The prompt, tool description and
`memory/daily/<date>.md` file use that message's local date, fixed before
the request so a response crossing midnight still goes to the named file.
It tries the compaction route first, then the conversation route.
The runtime appends the content, prefixed with the local time, to
the named file; the model never chooses the path and nothing is ever
overwritten. The marker advances after a saved note or an explicit
`NOTHING_TO_SAVE`. Any other answer is corrected once, then the next
route is tried. A model that answers wrongly twice is not asked again
under another route; a model whose call raises can be retried there.
If no route gives an accepted answer, the marker stays and the next
due turn retries the same messages. Nothing else changes:
no compaction, no new session,
history untouched. Idle sessions make no calls. The evening job's full
flush remains the detailed write-up; the note is what survives when it
fails.

`/clear` removes capture entries in the cleared main conversation's
local time window, from its earliest message (including compacted rows)
through the current minute, and refreshes the memory index when notes
changed. It then deletes the session and its messages and starts a new
session. A log-removal failure leaves the session available for retry.
Group conversations are deleted without touching the daily log. Anything
saved to a person, project or MEMORY.md at the user's request stays.

### Rollover

The scheduler runs the built-in `rollover` nightly at
`memory.rollover_at` in `config.timezone`. It uses the same due-fire
window and minute-zero stagger as cron jobs. The id is reserved and
rejected in jobs.json. A missed fire outside the window waits until the
next night; that run reads everything since the last settled chunk.
Once a fire is pending, failure leaves it pending in cron-state.json
and retries on later ticks after exponential backoff, including after
a restart. The memory model's endpoint receives the same preflight as
cron jobs; an unreachable endpoint records a skipped run with backoff
and keeps the fire pending. Shutdown prevents new runs and stops work
between chunks.

`runtime/rollover.py` takes `main_session_lock(state_dir)` without
blocking and holds it through reading, settlement, retirement and
retention. If busy, it reads nothing and fails with
`main session in active use; rollover deferred`, leaving the fire pending.
On the first run, with no settled-through timestamp, it reads only the
live main session. Later runs read messages strictly after that UTC
timestamp across live and retired main sessions, including compacted
rows. Only timestamped user and assistant text enters chunks, split at
local date boundaries and at 40% of the memory model's context window.
Messages stay whole; an oversized message is a chunk by itself.

Each chunk is settled in order through the `memory` route. The model
receives the chunk, its dated daily log, person and project filenames,
fixed rules and always-trusted standing instructions from `ROLLOVER.md`
when present. Only the operator writes this protected file. Four
tools are available: `read_file` reads MEMORY.md or memory/;
`edit_file` edits existing MEMORY.md or direct Markdown files in
memory/people/ and memory/projects/ by exact match; `convert_file`
converts an existing person or project file without `## Current`;
`write_log` replaces only the chunk's dated daily log. The fixed rules
require merging, deduplicating and correcting that log under 10 KB, reading person and
project files before updating them, keeping `## Current` accurate and
appending dated changes to `## History` without removing History lines.
When changing a person or project file that MEMORY.md does not list
under `## Active projects` or `## Key people`, the model must add one
line there with its path.
The latest user statement wins; forgotten information is omitted
without recording the request to forget it. Completion requires
`ROLLOVER_DONE`, with one correction for an unfinished prose answer and
at most 25 model rounds. Partial writes remain if settlement fails,
and the backup holds each file as it was before the fire.

An unconverted file is a `.md` file directly in memory/people/ or
memory/projects/ with no line exactly `## Current`, ignoring trailing
whitespace. `edit_file` refuses it before making a backup; MEMORY.md
edits are unaffected. `convert_file(path, current)` is the only way to
change it. The model supplies non-empty Current text with no `# ` or
`## ` heading lines. The runtime builds this shape:

```markdown
# Original first-line title, or the file stem

## Current
Current text, stripped

## History
Original text, excluding a first-line # title and leading blank lines
```

Every old line starting with `#` gets a `##` prefix, so `## Contact`
becomes `#### Contact` and cannot end History. All other History text,
including its line endings, is preserved. Conversion rejects converted,
missing, nested and out-of-scope files. It uses the same backup and
registry file-write path validation and symlink refusal as `write_log`,
overwrites the converted file, and counts it as changed for checks and
index refresh.

Memory backups live in `state/backups/memory-<UTC time>/`, for example
`memory-20261021T040012Z`. Before a run starts, the scheduler saves the
directory name as `backup` in rollover's cron-state.json entry. One
directory belongs to each pending fire, kept across retries, restarts
and subsequent nights until a success clears the name. Failed and
skipped runs keep it. A directory is created only on the first backup;
a night that changes nothing leaves no directory.

Before the fire first attempts to change a file, rollover copies it
with its metadata at its workspace-relative path, such as
`memory/people/Ana.md` or `MEMORY.md`. Only files it attempts to change
are backed up; files only read are omitted. A log that does not exist
is listed by relative path in `created.txt` instead of copied. Existing
copies and listed logs are left alone on subsequent writes, including
retries, so the backup always represents the file before the fire.
A backup failure fails the run before that write. Restoring a file
means copying it from the backup to its original workspace path.

On each `ROLLOVER_DONE`, runtime checks cover the chunk's changed person
and project files and its daily log, even when the log is unchanged.
For person and project files whose backup has both `## Current` and
`## History` heading lines, both headings must remain, Current first.
Every non-blank backup History line, through the next `## ` heading or
end of file, must remain under History; trailing whitespace is ignored.
When a changed file's backup has no `## Current` line, it was converted
during this fire. It must now have both headings, Current first. Every
non-blank line of the History text built from that backup by the same
conversion function must remain under History, ignoring trailing
whitespace. Later edits in the same fire therefore cannot drop old
text. These use the same layout and history failures, retry and restore;
restoration returns the unconverted original. Files without a backup,
or whose backup has Current but no History, are exempt.

The log must exist and have a non-empty body. Its body is the stripped
text below the first line if that line starts with `# `, otherwise all
the stripped text, measured in UTF-8 bytes. It must retain at least 40%
of its pre-fire body size. That baseline comes from its backup, is zero
for a log in `created.txt`, and is the current body size when neither
exists because the fire never changed it.

The first layout, history or log failures get one user message naming
each check, file and failure, asking the model to fix them with tools
and reply `ROLLOVER_DONE`. This continues the same conversation and keeps
edits already made. The retry is separate from the one prose correction;
both use the same 25-round cap. On the next completion, persistent failures
restore each failing file once with `shutil.copy2` when a backup copy
exists; logs without a copy are left as they are. A restore returns the
file to its state before the fire, losing any of that night's other edits
to it too. An OSError restoring fails the chunk. Otherwise the index is
refreshed when files changed, the chunk finishes and settled-through
advances, even with persistent check failures.

Each persistent failure writes an alert in
`workspace/skills-data/heartbeat/triggers.d/memory-<check>.json`, where
check is `layout`, `history` or `log`. The text names the file, failure
and whether it was restored from `state/backups/<name>/` or left as it is.
The JSON has a UTC ISO `at`, `source: "memory"`, `kind: "alert"` and
`text`. Existing text in an unconsumed trigger is appended to with `; `.
After any restores, a log file over 10,240 bytes gets a `memory-log-size.json`
alert only, with no retry or restore for size.

Accepted limitation: a failed fire retried after the user has talked
still compares against the backup from before its first attempt. A
History line deleted on a forget request in between reads as removed;
the retry message names it and a restore brings it back.

After each finished chunk, its `through` timestamp is saved immediately
as `settled_through` in rollover's cron-state.json entry. Every main
session contributing text to that chunk has its `daily_note_at` capture
marker advanced to the same timestamp, without moving a marker
backwards. This keeps daily capture from noting settled messages again
when it catches up sessions retired on the current local date,
including sessions retired by `/new` after midnight. An unfinished or
raising chunk, or shutdown between chunks, fails the run without
retiring main; retries start after the last finished chunk.

After all chunks finish and before retirement, every successful run
cleans MEMORY.md's `## Active projects` and `## Key people` lists,
including runs with no chunks. A failed chunk prevents cleanup. Each
list starts below its exact heading line, ignoring trailing whitespace,
and ends at the next `## ` heading or end of file. Other sections,
including Key facts and Lessons, are untouched.

A list line names a file when it contains a workspace-relative path
`memory/people/<name>.md` or `memory/projects/<name>.md`. The name cannot
contain `/`, whitespace, `<`, `>`, brackets, parentheses, quotes or
backticks; paths containing `..` are ignored. Template comments using
`<slug>` or `<Name>` therefore name no file. A line is removed only when
every file it names is missing or has an mtime more than 30 days old.
Lines naming no file stay, as do lines naming at least one current file.
Only when removing a line does rollover back up MEMORY.md with
`backup_memory_file` in the fire's existing backup directory, write the
remaining lines with every other byte and line ending preserved, and
refresh the memory index. An absent MEMORY.md or nothing to remove
means no write and no backup. An OSError fails the run before retirement;
settled chunks stay settled, so a retry can have no chunks and still
perform cleanup.

After cleanup, `count_tokens` checks MEMORY.md against a fixed 2,000-token
budget. Excess writes a `memory-budget.json` alert through the same
trigger mechanism, naming the count and limit and saying `left as it is`.
The budget check does not trim content or ask the model to retry.

Once cleanup and the budget check finish, a live main session containing
any messages is retired and replaced in one transaction, without a memory flush. A
successful run with no settled-through timestamp sets it to the current
UTC time in the same ISO format as stored messages, while still holding
the lock. This establishes a baseline even when the first live session
has no conversation text, so later runs include sessions retired after
that baseline. A run failing before this point leaves an unset timestamp
unset. An empty live session stays active; a run with no chunks preserves an existing
settled-through timestamp. Existing `rotate_session` jobs still flush
and rotate independently. Every rollover attempt writes a `RunLog`
under job id `rollover`, visible in `faff cron history rollover` and
`faff status`. Log pruning preserves it even though it is absent from
jobs.json. `faff cron run` runs configured jobs and cannot run rollover.

Retention is the last part of a successful rollover, after retirement
and saving any initial settled-through timestamp, with the main-session
lock still held and the store open. Earlier failures apply no retention,
so unsettled messages are never deleted. The cutoff is the current UTC
time minus `memory.retain_days` days, in the stored ISO format, compared
as strings. `0` keeps everything and skips retention entirely.

One database transaction deletes sessions retired before the cutoff,
using `sessions.updated_at` (the retirement time), and all their messages.
It also deletes compacted messages timestamped before the cutoff in any
session, including live main and group sessions. Uncompacted messages
in surviving sessions stay regardless of age. SessionStore enables
SQLite `secure_delete=ON` so deleted rows are overwritten, including
when `/clear` deletes a session. A deleted row's old page can remain in
`sessions.db` until SQLite's next checkpoint. Deleted session and
message counts are logged together.

In `state/backups`, retention removes only directories named exactly
`memory-<8 digits>T<6 digits>Z` whose UTC time from the name is before
the same cutoff. The fire's own backup directory always stays, even
when a long-pending fire has an old name and holds tonight's copies.
Other names and files are untouched; an absent backups directory needs
no work. A retention error fails the run. Settlement and retirement
already stand, so the retry can have no chunks or session to retire
and runs retention again.

Retention reaches only the live `sessions.db` and `state/backups`;
`faff backup` and `faff update` tarballs hold `sessions.db` as it was
when taken and retention never touches them.

### Goal loop

`/goal <text>` starts lightweight autonomous execution: each turn
re-injects the goal, a `GOAL_DONE` token stops the loop, a turn budget
(default 20) bounds it, and user input preempts.

## Seams and wiring

A seam is a typed `Protocol` in `src/faffmonkey/seams/` that abstracts
a swappable dependency. Every optional seam has a noop default, so the
agent runs with zero optional config. Unconfigured search and
transcription raise explicit errors rather than returning empty search
results or placeholder text.

| Seam | Built-in | Contrib implementations |
|---|---|---|
| Channel | CLI, noop | Telegram, Discord |
| Provider | OpenAI-compatible | (provider data JSON files) |
| Transcriber | noop | OpenAI-compatible STT (stdlib) |
| Synthesiser | noop | OpenAI-compatible TTS (stdlib) |
| SearchProvider | noop | Brave |

`channels.<name>.group_policy` (`mention`, `open`, `dm_only`) is parsed
and passed to any channel whose constructor takes it, which today means
Discord. `shell_exec` runs with the inherited environment plus `WORKSPACE`, `TZ`
and `state/commands.json` entries such as `IMAGE_GEN_CMD`; those command
strings are relative to `workspace/`, which is the working directory for
both. It is **not** identical to a skill's environment: `SKILL_DATA` is
derived from a skill's own name and its directory is created by
`invoke()`, and `shell_exec` has no skill name to derive it from. A
script that requires `SKILL_DATA` must be run through `skill_invoke`.

`wiring.py` is the single file that imports concrete **seam**
implementations from config. The CLI resolves channels through the same
`_import_class`/`_validate_protocol` helpers, and the runtime imports
its own built-in classes directly; the rule is about config-driven
implementation choice, not about every import in the tree.
It reads config.json, resolves built-ins from a lookup table and
extensions via importlib from a `module` field, validates the loaded
class against the Protocol (`runtime_checkable` isinstance), and
crashes at startup with a clear message if methods are missing or an
import fails (distinguishing missing file from missing dependency).
Users never edit wiring.py.

Providers that speak the OpenAI chat-completions API are configured
purely by data: a JSON file in `contrib/providers/openai-compatible/`
(name, base_url, api_key_env, default model). Adding one is dropping a
file.

Extension dependencies go in `requirements.extra.txt`; the Docker
image installs them if present. The core image has zero pip packages.

## Skills

A skill is a directory under `workspace/skills/`: `SKILL.md` (required)
plus optional `scripts/`, `references/`, `assets/`, and a `HUMAN.md`.

Runtime data lives separately in `workspace/skills-data/<name>/`, and so
does a skill's own configuration; `config/` holds only cross-skill files
(`location.json`) and the restricted `jobs.json`. `location.json`
coordinates are checked by `bootstrap.coordinate_problem` (a warning at
prompt assembly, and a `faff doctor` line): `0,0` and out-of-range values
are placeholders, and the weather and aqi skills refuse them rather than
query a real point under the configured city's name.

**Two documents per skill.** SKILL.md is LLM-facing runtime
instruction: when to invoke, actions, how to interpret output. HUMAN.md
is human-facing: setup, configuration, architecture, maintenance. It is
never loaded into context.

**Progressive disclosure.** Tier 1: every skill's name and description
(~50 tokens) in every system prompt. Tier 2: the full SKILL.md body,
loaded on invocation. Tier 3: scripts run via subprocess and references
read on demand; never loaded implicitly.

**Invocation.** Actions map to script filenames (`index` runs
`scripts/index.py`; no name translation, so action names must match
files exactly). Scripts run via `python3` subprocess with the parent
environment plus `WORKSPACE`, `SKILL_DATA`, `TZ`, and any command-seam
entries. stdout is the tool result; `MEDIA: <path>` lines become
outbound attachments. Frontmatter can gate a skill on required env vars
or binaries; unmet requirements exclude it from the catalog. Skills are
live on creation: no enable/disable, delete the directory to remove.

**Naming rules.** A skill run by `session: "none"` cron jobs must name
its entry script `run.py`; that is the only script such jobs execute.
Scripts must never share a name with a Python stdlib module (the script
directory is sys.path[0] in its own subprocess).

**Skill tiers.** Built-ins ship in `templates/workspace/skills/` and are
installed by default. Contrib skills live in `contrib/skills/` and are
opt-in installations. See [Skills](skills.md) for the complete inventory.

**Provenance and update.** Installs record source path and a directory
content hash in `workspace/skills/.origin.json`. Pristine built-ins
are updated automatically when their templates change; locally modified
copies are preserved. Contrib updates use an explicit `faff skill install`.
Installing a skill does not create cron jobs. See
[Installation](skills.md#installation) and
[Contrib skills](skills.md#contrib-skills) for update rules and setup steps.

**Command seam.** Skills that provide a capability to other skills
(image generation, image editing) are wired through named commands in
`state/commands.json`, injected into skill subprocess environments on
every invocation. Keys are env-var style; runtime-owned names
(WORKSPACE, PATH, LD_*, ...) are reserved. Consumers treat an unset
command as capability-not-available and skip gracefully. Media
commands take `--prompt`/`--output` (edit adds `--input`) and print
`MEDIA: <path>`. Those paths ride the `ToolResult` out to the reply as
channel attachments, so a generated image is sent rather than merely
named. Skills declaring a `requires` block (env vars, binaries) are
filtered out of the catalog when the host does not satisfy it, instead
of being offered and then failing. A required env var counts as
satisfied when either the process environment or `commands.json`
supplies it, since the latter is merged into every skill subprocess.

## Cron

An in-process scheduler reads `workspace/config/jobs.json`. Schedules
are written in the user's timezone; candidate minutes are walked in UTC.
That is what makes the transitions work: on fall-back the repeated hour
produces distinct instants rather than comparing equal and being
suppressed, and on spring-forward the wall-clock minutes that never
happen are detected as a gap, so a job inside the lost hour still runs
at the first real instant after it.

Job fields: `id`; `schedule` (5-field cron, day-of-week accepts 7 for
Sunday) or `at` (one-shot, deleted on success only); `prompt` or
`skill`; `session`; `model` slot override; `deliver` (`announce` to a
channel, or `none`); `enabled`; `rotate_session` (main only: flush
memory and rotate the session after the run); `context: "heartbeat"`
for the heartbeat tick (below).

Rotation requires a memory flush that reports saved or nothing to save.
A failed flush, including an exception, keeps the current session active,
leaves rotation events unset and records an error in the job's run log.
The scheduler retains the session id and redacted review output in
`state/cron-state.json`. Pending rotations retry on later ticks after
backoff, independently of the cron schedule and without repeating the
review completion. Retries use the memory-flush model routes, without
probing the review model first. Delivery waits for successful rotation.
Lock contention defers rotation through the same retry path.
Writing the review signals channel loops to reload history on their next
turn, even when rotation fails or delivery is disabled.

A retry checks that the original session is still active. If `/new` or
another rotation has replaced it, the pending work is cancelled with a
skipped run, without flushing or rotating the replacement or delivering
the old review. A cancelled one-shot is removed. Removing or disabling
the job, changing its session mode or turning rotation off cancels its
pending rotation on the next tick. Manual `faff cron run` calls report
failures but do not persist pending retries, like their other scheduler
state.

Jobs are validated as whole shapes, not field by field: `enabled` and
`rotate_session` must be real booleans (the string `"false"` is truthy
and is what LLM-written JSON produces), `rotate_session: true` is
rejected on any session but `main`, only `session: "none"` reads
`skill`, and every other mode needs a `prompt`. A rejected job is
logged and skipped.

Session modes: `agent` (ephemeral tool-capable turn, the default, and
the only mode that can invoke skills or write files), `isolated` (fresh
context, completion-only), `main` (in the live conversation,
completion-only), `none` (no LLM; runs the skill's `run` script
directly, zero tokens). A skill's `run` script is its unattended entry
point: it takes no arguments, keeps its settings and state in
`SKILL_DATA`, and prints either `NO_REPLY` or a message. With `announce`
the message is delivered as written and `NO_REPLY` sends nothing, which
makes a `none` job a zero-token watch; empty output is recorded as a
failed run.

Tool-capable cron runs use fresh `agent` sessions. Jobs that need live
conversation history use `main` without tools; the memory flush handles
file writes before rotation.

`agent` resolves its slot itself and passes it to the loop, rather than
routing for `conversation`. Image turns still route through
`image_understanding`, because a slot chosen for text cannot necessarily
read a picture. Like the completion-only modes it re-prompts once on a
stale ack, and a provider that returns nothing is recorded as a failed
run rather than delivering the loop's "empty response" message as the
job's answer.

Delivered output is appended to the main session as an assistant
message tagged with the job id, and the next turn of any loop reads it
from the store, so replying to a morning briefing includes the briefing
in its history. `session: "main"` has already written the exchange;
it writes the exchange only once the reply is non-empty, after the
same empty-reply retries as
`isolated`, since every row in the shared session is replayed on every
later turn. The store is the authority on which session is active:
each loop checks it at every turn boundary, which is how a rotation
done by `faff cron run` in another process is followed.
`deliver.channel` may be `"last"`: the channel the
user most recently sent a direct message on, remembered by the
scheduler in `cron-state.json`, falling back to the first running
channel. The wizard-created jobs use it, so nothing is tied to
whichever wizard ran first.

Behaviour: exponential backoff on failure (30s to 60m, reset on
success); a deterministic 0-5 minute stagger for top-of-hour jobs
(schedule at minute 1 to bypass), applied as a deadline the tick fires
past rather than a window it has to land inside; JSONL run logs per job
in `state/logs/cron/`, timestamped in UTC and rendered in the config
timezone at display time, kept for 14 days and at most 2000 lines per
job; output of a bare `NO_REPLY` (quotes, backticks and trailing
punctuation tolerated) suppresses delivery; a stale-ack guard re-prompts
once when the response looks like "on it" rather than a result;
`faff cron list|run|history` for operations. `faff cron run` has no
channels, so it prints the job's output and says which channel the
scheduler would deliver to, rather than recording a failed delivery.
Cron OR-semantics gotcha: day-of-month and day-of-week both set matches
either, not both.

A tick will look back for a fire it owes by a six-minute catch-up plus
the five-minute stagger allowance, eleven minutes in total. That covers
the stagger and a brief restart without replaying a morning's worth of
jobs after a long outage. Last-fire and backoff persist to
`state/cron-state.json`, so a restart neither re-runs a job that has
already fired nor clears an hour of backoff against a dead provider.

Failure posture: a failed run never deletes a one-shot, since
cron-manager promises they retry and a reminder destroyed by one
provider hiccup is unrecoverable. `faff cron run` never deletes one
either: testing a reminder is when you least expect to lose it. A
delivery that raises is caught, logged and recorded as a failed run,
not allowed to abort the rest of the tick. A scheduler-driven deletion
does not announce itself as a jobs.json edit. A tick stops at the next
job boundary once shutdown is signalled.

### Heartbeat

One cron job (`id: heartbeat`, `context: "heartbeat"`, every five
minutes by default) that costs nothing while nothing is happening:
scripts decide whether to wake the model, and the model decides what to
say. The first channel wizard (`faff setup telegram` or `discord`)
creates it, delivering to `last`, alongside the `morning` (07:05, agent
session, morning-routine skill) and `evening` (22:00, main session,
`rotate_session`) jobs, plus a silent `preconscious-decay` pass (06:01,
`session: "none"`, the skill's daily decay script), whichever of the
four are missing; `faff init` cannot, because there is no channel to
deliver to yet. The evening job's own turn has no tools: it leaves a
note of what mattered in the history, and the memory flush inside
rotation is what writes the files. A no-tools completion (isolated,
main) that emits tool-call syntax as text is re-prompted once and
errors rather than delivering raw XML to the channel.

A tick, in order:

1. Skipped when `heartbeat.enabled` is false or the hour is outside
   `heartbeat.active_hours`, recorded as a skipped run with the reason.
2. The watchdog runs: the heartbeat skill's `run` script, zero tokens.
   It performs its health checks (yesterday's daily file exists,
   otherwise it is created; the morning routine ran before its
   deadline; LEARNINGS.md is under its entry threshold; the last two
   raised once a day via `reported.json`), collects every trigger file
   in `skills-data/heartbeat/triggers.d/` and the last line of every
   `workspace/readings/*.jsonl`, and writes
   `skills-data/heartbeat/triggers.json`: `status` (`clean` or
   `attention`), `triggers` (one line each), `files` (the tray entries
   it included), `readings` (one line each: source, age, summary) and
   `fixed`. Its only decision is whether the trigger list is empty.
3. `clean`: the tick ends. No model call and no run-log row, so
   `faff cron history heartbeat` lists wakes and errors only; `faff
   status` reports the last tick from the scheduler's last-fire time.
4. `attention`: one agent turn (`_run_agent`: tools, fresh context,
   ask-level permissions denied) on the `heartbeat` route when one is
   configured, else `cron_default`, with the job's `model` overriding
   both. The prompt is the job's prompt (default `HEARTBEAT_PROMPT`),
   then the triggers, the readings, `HEARTBEAT.md` as standing
   instructions (read through the always-trusted check, so a symlink or
   a case mismatch is ignored with a warning), and the heartbeat's own
   recent deliveries. The answer is delivered unless it is `NO_REPLY`.
   The trigger files handed over are then deleted; a turn that raised
   keeps them for the retry, and file names outside the job-id
   character set are never touched.

`HEARTBEAT.md` is standing instructions, read only on a wake: how to
weigh what the sensors found and when to stay quiet. Nothing evaluates
it on its own, and an empty file changes nothing.

**Triggers.** A sensor drops
`skills-data/heartbeat/triggers.d/<source>-<key>.json` containing
`at`, `source`, `kind` and `text`. `kind` is `alert` (a line was
crossed), `occasion` (something is due) or `new` (something appeared);
`text` is the line the model reads and the only required field. The
file stem stands in for a missing `source` and an unknown `kind` reads
as `alert`. Writing the same key again replaces the earlier file. The
heartbeat skill's `poke` action drops an `occasion` trigger by hand.
Rollover also drops `memory-<check>.json` alert triggers for memory
checks, appending new text to any unconsumed flag of the same check.
Scheduling `poke` at fixed times provides a "look around" wake even
when no sensor has raised a trigger.

**Readings.** A sensor appends one JSON line per run to
`workspace/readings/<source>.jsonl`: `at`, `summary` (one line the
model reads as-is) and `data` (a few fields worth comparing). The last
line is the latest; sensors keep about seven days. The directory is
inside the workspace so the agent can `file_read` it for history. This
is the one place observations of the world live; a skill's own
`skills-data/` directory holds its state, not its readings.

**Sensors.** A sensor is a skill's `run` script on a `session: "none"`
job with `deliver: none`, on whatever cadence the thing deserves. It
fetches, appends a reading, applies a rule against its own state in
`skills-data/<skill>/` (a threshold from `config.json`, ids already
seen, the last known condition) and drops a trigger when the rule
fires, writing its state before the trigger so a failed wake cannot
re-alert every tick. The rules are deterministic on purpose: crossed a
number, not seen before, now due. Whether a finding matters is judged
on the wake, where the context is. The contrib `aqi` (threshold, once a
day) and `weather` (rain within the lookahead, once per dry-to-wet
transition) skills are the shipped sensors. `reminders` delivers each
reminder itself, on its own five-minute job, and also drops an
`occasion` trigger so the wake can add advice if the readings argue
with what was planned.

**Recent deliveries.** The scheduler keeps, per job in
`state/cron-state.json` (`recent`: `at`, `text` cut to 500 characters;
the last ten within two days), every message it delivered, recorded
after the send succeeded. The heartbeat's wake prompt includes its
own, so "already told them" is evidence in front of the model rather
than something it would have to remember across turns it never sees.

The watchdog runs inline rather than as its own cron job: it cannot
drift out of step with the tick that reads it, and a separate run would
consume that day's once-a-day health-check triggers before the tick
saw them.

## Memory

- **MEMORY.md**: condensed index with a 2,000-token budget, agent-written
  into the template's skeleton (key facts, active projects, key
  people, lessons). Rollover keeps the active projects and key people
  lists current and flags excess tokens. Not the source of truth.
- **Daily logs** (`memory/daily/YYYY-MM-DD.md`): the detailed record; today
  and yesterday auto-load into context. Written by the loop's daily
  note (see [Daily note](#daily-note)), nightly rollover and the memory
  flush; the agent writes to them directly only when asked.
- **Person and project files** (`memory/people/`, `memory/projects/`):
  created as needed, found via memory-search, not auto-loaded. The memory
  flush appends to existing ones; rollover edits them to settle changes.
  Their layout is a title, `## Current` for what is true now, then
  `## History` for preserved text and dated changes. Rollover converts
  an old file to this layout the first time it edits it.
- **Memory index** (`skills-data/memory-search/index.sqlite`): the
  memory-search skill's FTS5 index over `memory/`, `MEMORY.md` and
  `LEARNINGS.md`. The skill refreshes it before every search. The loop
  refreshes it after saved memory flushes, appended daily notes and
  rollover chunks that changed files and rollover list cleanup,
  invoking the skill's `index` action through `skills.invoke`.
  Refreshes are incremental and hash-based; failures are logged without
  failing the memory write. Absent when the skill is not installed.
  See the [memory-search guide](../templates/workspace/skills/memory-search/HUMAN.md#how-it-works)
  for query syntax and ranking.
- **sessions.db**: conversation history; disposable without losing
  identity.

The user's direct statement in conversation always beats memory files;
files are corrected, they do not arbitrate.

### Memory flush

Memory flushing runs during session rotation. It sends
history not yet saved to a model with one append-only `file_write` tool.
Images are replaced with omission counts so text-only models can process
the history. `NOTHING_TO_SAVE` explicitly records that no write is
needed.

Invalid responses receive one correction before falling back to the
compaction route. The outcome is saved, nothing to save, or failed. A
failed flush keeps scheduled rotation from replacing the
current session. A successful flush confirms the requested writes
completed, not that every useful fact was captured.

**Retry guarantees.** The session's `memory_flush` record stores the
accepted write batch, source-message timestamp and progress for each
write. Partial failures resume the remaining batch after a restart
without asking the model to recreate it. Newer messages form a later
batch; leading tool results retain their assistant calls for context.

Intended file hashes are recorded before writing, allowing retries to
recognise writes completed before an interrupted acknowledgement.
Partial writes or unexpected file changes keep the flush failed. Path
and overwrite guards apply on every attempt. Completed batches retain
their source timestamp so the same history is not flushed again.

## Security model

Defence in depth, from the outside in:

1. **Container boundary** is the primary perimeter; all tool execution
   happens inside it.
2. **Stdlib-only core**: the core runtime has no third-party Python
   dependencies. Optional seam implementations may add packages.
3. **Workspace restriction**: file tools resolve-then-prefix-check
   paths, reject traversal and symlinks (writes use O_NOFOLLOW).
4. **Shell controls**: default `ask`. Only `faff chat` can prompt for
   approval. Under `faff run` (Telegram, Discord) and in cron agent
   jobs there is no prompt, and an `ask` call is refused with a "not
   available on this channel" result. Commands matching the glob
   pre-approval list (`tools.shell_preapproved`) run without approval
   on every channel, cron included. An approval in `faff chat` is bound
   to the exact command hash with 300s expiry and TOCTOU hash
   verification of referenced files. A hardline blocklist is checked
   before pre-approval and approval, with no override. Commands are
   decomposed across pipes, chains, and substitutions before matching.
5. **Protected paths**: writes to `state/.env`, `state/config.json`,
   `config/jobs.json` and `ROLLOVER.md` are refused by the file tools,
   with a result naming the route instead: the cron-manager skill for jobs.json, the
   operator by hand for `state/` and `ROLLOVER.md`. ROLLOVER.md steers
   the nightly writer that can change every memory file. Injected
   content can steer the agent, so only the operator edits it by hand.
   The result states that there is no file-tool approval override.
   The identity files (SOUL.md,
   IDENTITY.md, USER.md, AGENTS.md, HEARTBEAT.md) and `skills/` are the
   agent's own and are writable: it creates skills with skill-writer
   and fills in what the scaffold leaves, and customises installed
   ones (a modified built-in is left alone by `faff update`, which
   says so). The rule about asking before rewriting SOUL.md or
   IDENTITY.md lives in AGENTS.md, not in code. Because identity files
   and SKILL.md are loaded unfiltered (item 6), the agent writing them
   is the one path by which injected content could persist; `chmod
   444` is the operator's opt-in if that trade is not wanted. The
   memory flush, which has no human in the loop, is separately barred
   from `skills/`, `config/` and `extensions/`.
6. **Trust system**: workspace files loaded into context are verified
   against SHA-256 hashes in `state/trusted.json` (`faff trust`).
   Identity files and `ROLLOVER.md` are always-trusted and loaded
   verbatim; everything else is untrusted by default and wrapped
   (item 7) until the operator trusts it. The agent and operator can
   write identity files under AGENTS.md's rules. `ROLLOVER.md` is
   protected (item 5), so only the operator writes it.
7. **Injection pipeline** (`runtime/ingest.py`): untrusted content is
   stripped of invisible characters, homoglyph-normalised, scanned for
   injection patterns (blocked with a reason on match), and wrapped in
   nonce-tagged `<untrusted>` blocks the agent is instructed to treat
   as data. The bootstrap injects an explicit instruction-source
   policy naming which sources may instruct the agent.
8. **SSRF protection** on web_fetch: scheme and port restrictions, DNS
   resolution with private/reserved range blocking, connection pinning
   against rebinding, redirects blocked, cloud metadata hostnames
   blocked.
9. **Outbound redaction** (`runtime/redaction.py`): known API key,
   token, and JWT patterns replaced with `[REDACTED]` on all channel
   output.
10. **Permissions and access control**: known tools omitted from config
    retain their built-in defaults. Calls to tools absent from the
    registry's permission map are denied. Unknown senders are dropped.

Skill and shell subprocesses deliberately inherit the full environment
including API keys: skills need the keys to function, and in-process
env partitioning cannot contain a hostile process that can read
`/proc`. The load-bearing controls are that secrets never land in
workspace-readable files and outbound content is redacted. The
container's egress is the real limit on exfiltration.

## Tools

| Tool | Default | Notes |
|---|---|---|
| file_read / file_list / file_write / file_edit | always | workspace-only; file_list is one directory, non-recursive, symlinks skipped; file_write has mode=append; post-write lint (.py/.json/.toml/.yaml, informational). Each path component reuses an unambiguous case-insensitive match to an existing non-symlink entry. file_write reports the actual written path |
| file_search / file_copy / file_move / file_delete | always | the grep/cp/mv/rm the agent would otherwise need a shell for, under the same workspace-only, symlink and protected-path guards; search is recursive, case-insensitive, capped at 100 matches and 5000 files; copy and move refuse an existing destination; delete needs recursive=true for a non-empty directory and refuses the workspace root or a directory holding a protected file |
| web_search | always | via SearchProvider seam; errors if unconfigured |
| web_fetch | always | 50KB cap, 30s timeout, SSRF-guarded, no redirects |
| shell_exec | ask | 600s timeout, cwd=workspace, blocklist first |
| skill_invoke | always | loads SKILL.md, optionally runs an action script |

## Configuration

Runtime configuration lives in `state/config.json`. Validation in
`config.py` rejects invalid types, insecure provider URLs and malformed
secret-variable names. See [Configuration](configuration.md) for
fields, defaults and model routing.

Secrets enter the runtime through environment variables. Compose loads
them from `state/.env` when creating the container.
`state/commands.json` supplies command-seam entries, and
`workspace/config/jobs.json` holds the scheduler's jobs.

`faff doctor` checks configuration and installation health. See
[Installation](installation.md#start-and-verify) for diagnostics and
[Operating](operating.md#upgrading) for the update procedure.

## Operational surface

See Operating for the [CLI reference](operating.md#command-reference)
and [slash commands](operating.md#slash-commands).

Slash commands are dispatched directly by the runtime. Their handlers
may call models for memory capture, compaction or goal execution.
Telegram registers them as the bot's command menu and strips the
`@botname` suffix used in groups.

`faff status` and `/status` read cron logs through
`scheduler.recent_cron_runs`. The CLI displays a recent-run table;
the slash command includes a one-line cron health summary.

Docker is required for production: multi-stage build, digest-pinned
base, tzdata, BuildKit, log rotation caps, and the bind mounts from the
data root (workspace rw, state rw, extensions read-only). The process
runs as an unprivileged user (uid 1000, overridable via `FAFF_UID`/`FAFF_GID`
in compose) so files it writes to the mounts belong to the operator,
not root. `faff` is on PATH in the image and there is no entrypoint, so
`docker compose run --rm` and `docker compose exec` both take the same
`faff <command>` the docs show. Use `exec` while the agent runs and
`run --rm` only when it does not, so one process uses the data at a time.
