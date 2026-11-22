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
  USER.md, AGENTS.md, HEARTBEAT.md, MEMORY.md, memory/,
  skills/, skills-data/, shared/ (file exchange, with inbox/ for
  inbound media), config/ (jobs.json, location.json), documents/,
  tmp/ (scratch; the runtime saves long shell output there).
  General scratch files are not cleaned automatically. Runtime output
  dumps retain at most 10 files.
- **state/** holds config.json, .env (secrets), commands.json, memory-rules.md, summary-rules.md,
  sessions.db, main-session.lock, cron-state.json, logs/,
  backups/ (memory backups). File tools cannot reach it; shell_exec
  and skill scripts can, because the container, not the path check,
  is the security perimeter.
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

Redaction runs before synthesis so redacted secrets are not spoken;
see [Security model](#security-model) for its coverage and limits. Voice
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
warning. Chat sends only the latest user message's images, at most four;
older images become an `[earlier images, not resent: <paths>]` text
reference. Main-session cron uses the same rule: its latest user message
is the job's prompt, which carries no images, so it sends none from chat
history. Stored messages retain their image paths.

### Agent loop

`runtime/loop.py`. Synchronous. One turn: sync history with the store,
slash-command dispatch, persist the user message, resolve the model
slot, then the completion loop: call the provider, dispatch any tool
calls through the registry, append results, repeat until a text-only
response. Guards: 50 tool calls per turn, 25 LLM round-trips per turn,
five hung tools per turn, and two turn clocks: a 600s inactivity
timeout that genuinely resets on each provider response and each tool
result, plus a 3600s absolute cap so a turn that keeps making progress
cannot run all day. Each provider
call uses the model entry's `timeout` and `retries`. With the defaults
(`timeout: 120`, `retries: 2`), a hung provider spends its 3 tries inside
one inactivity window and fails over. With a higher timeout or more
retries it may not. Messages queue behind a turn, so a long wait here
stalls every one of them. Empty responses retry up to 3 times. Each retry
request ends with one empty assistant placeholder followed by the user message
`[Runtime notice, not from the user: your last turn had no visible response. Please continue.]`.
This pair exists only in the request, never in in-memory history or sessions.db,
and does not accumulate across retries. With `reminder_role: "user"`, the style
reminder attaches to the nudge. The provider parser first treats a response whose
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

Requests prefix only the latest user message with a marker such as
`[4 hours later] ` when the gap from the preceding message's timestamp
(any role) to the user's arrival reaches `gap_marker_minutes` (default
30; `0` disables it), omitting the marker without a preceding timestamp.
The gap stays fixed across provider calls in the turn, rounds down to
whole minutes under an hour, hours under a day, then days (singular for
one), and the marker is never stored or added to in-memory history.

Every request using bootstrap also carries SOUL.md's non-empty `## Reminder`
body, with comments removed, in the form chosen by that model's
`reminder_role`. The default `user` appends a blank line and
`[Style reminder, not from the user: <text>]` to the latest user message,
before any following tool calls and results. With `system`, the last
message is `Style reminder: <text>`, after tool results too. Each fallback
gets its own form. Like the gap marker, the reminder exists only in the
request, never in stored or in-memory history. This includes cron and
heartbeat requests and their follow-ups. Compaction, daily capture and
rollover build their own system prompts and receive no reminder.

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
  including private memory. A group turn's system prompt adds one line: everyone in
  the group reads the reply.
  `faff chat` joins the main session and takes the same lock. Cron
  deliveries recorded in the main session are in its history from its
  next turn but are not printed to the terminal. `deliver.channel: "last"`
  still means the last Telegram or Discord channel: `faff chat` cannot
  tell `faff run`'s scheduler where the user last spoke.
- **Isolated**: fresh context for completion-only cron runs, ephemeral.
- **Agent** (cron only): one ephemeral tool-capable AgentLoop turn.
  Its history stays in memory. Standard loop budgets apply, and `ask`
  tools are not offered, except shell_exec when `tools.shell_preapproved`
  has patterns, offered as limited to them.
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
provider layer retries with exponential backoff (1s doubling, capped at 30s)
then walks `fallback_models`. A `Retry-After` header, in seconds or as an
HTTP date, supplies the wait before every retry; a past date gives zero
and an invalid value uses ordinary backoff. Requested waits at or below
the model's `max_retry_wait` (default `120` seconds) are waited in full,
without another cap. A longer wait ends that model's tries immediately:
the next fallback uses its own settings, or the request fails if none
remains. Chat, rollover and cron give each model
up to `1 + retries` tries using that slot or fallback entry's setting
(default `2` retries). Auth errors and refused connections skip retry
and fall through immediately.

Before cron, heartbeat and rollover runs, local provider endpoints receive a
preflight probe without credentials only when no `fallback_models` are configured.
Reachable results are cached for five minutes and failures for one
minute. Any HTTP status counts as
reachable; a transport failure skips the run with `preflight failed`.
With fallbacks configured, the real request's timeout and retries decide
when to try a fallback. Remote endpoints are not probed.

Cron jobs on `session: "agent"` resolve `cron_default` like every other
mode, so `"cron_default": "cheap"` covers every job without a `model`.

### Bootstrap (system prompt assembly)

`runtime/bootstrap.py` assembles, in order: SOUL.md, IDENTITY.md,
WORLD.md (when present, fixed guidance then file content as data),
NOW.md (when present, state guidance then file content as data),
CORE.md (when present, core guidance then file content as data),
USER.md, AGENTS.md, tool summary (names and permission levels for exactly
the tools that loop offers the model), voice note (when a transcriber or
synthesiser is configured), skill catalog (names and descriptions
only), instruction-source policy, workspace guidance (the agent works
in the workspace root and stays in it), current time and the user's location, MEMORY.md,
today and yesterday's daily logs (memory/daily/YYYY-MM-DD.md),
pending carry-over items, and the preconscious buffer. Isolated cron
sessions load a reduced subset: SOUL.md, IDENTITY.md, WORLD.md (when
present, the same fixed guidance then file content as data), NOW.md (when
present, the same state guidance then file content as data),
CORE.md (when present, the same core guidance then file content as data),
USER.md, AGENTS.md, the time and MEMORY.md. Main and agent cron sessions use the full
bootstrap; main jobs include conversation history but have no tools.
Isolated and main jobs are told in the system prompt that they have no
tools and must answer in plain text.
The heartbeat runs the watchdog first. When triggered, it starts an
agent turn with the full bootstrap and adds the triggers, readings,
HEARTBEAT.md and recent announcements to the job prompt.

Tool descriptions are sent in the tool schemas; file_list's description
directs directory listing away from the shell. The instruction-source
policy includes a skill's SKILL.md loaded with skill_invoke. A separate
paragraph states the rule for nonce-wrapped untrusted blocks.

SOUL.md's level-two `## Reminder` section, through the next level-two
heading or the end of the file, is left out of the system prompt. Its
body is trimmed after the same HTML comment removal as the rest of the
file and passed separately to request assembly. Missing or empty sections
add nothing. If bootstrap skips SOUL.md, it supplies no reminder either.

Four places remove every complete HTML comment (`<!-- ... -->`),
including multiline comments, outside backtick or tilde fenced code
blocks, from a file's text before it goes into a prompt: the files
bootstrap loads, HEARTBEAT.md in the heartbeat prompt, USER.md in
rollover's prompt, and `state/memory-rules.md` (or its shipped fallback)
for capture and rollover. Text around a comment joins directly; fenced
examples and an unclosed `<!--` with everything after it stay intact. A note addressed to the agent inside
a comment is dropped too. Files on disk are unchanged. `file_read` and
rollover's `read_file`, including its initial daily-log read, keep comments
so exact-match edits can use the text on disk.

When WORLD.md exists, both modes insert this fixed line as its own
section immediately before the file, which uses the same untrusted
wrapping as MEMORY.md:

> Your setting (WORLD.md, yours to edit): your home, job, places, people, routine, and the running jokes, nicknames and phrases that have stuck between you and the user. Change it only when your life does or something new sticks.

When WORLD.md is absent, neither the line nor the file section is added.

After the WORLD.md section, if present, both modes add NOW.md's guidance
and content only when NOW.md exists. Its content uses the same untrusted
wrapping as MEMORY.md. With at least one non-blank
line after comment removal, the guidance is:

> Your current state (NOW.md, yours to edit), last updated <when>: what is true now that should shape your next reply or action, one `Label: value (since when)` line each. Keep each label as written, brackets included. Change a line when it stops being true or something new starts to matter.

The content is not trimmed. `<when>` is the file's modified time in `config.timezone`:
`today HH:MM` or `yesterday HH:MM` against the current local date,
otherwise `on YYYY-MM-DD HH:MM`.

When NOW.md has no non-blank lines after comment removal, the guidance is:

> Your current state (NOW.md, yours to edit): what is true now that should shape your next reply or action, one `Label: value (since when)` line each. Keep each label as written, brackets included. Change a line when it stops being true or something new starts to matter.

No content section is added. The user creates NOW.md; whoever writes it
chooses the labels, with any label guidance in brackets in the label,
such as `Mood (how you feel right now): content (since 14:00)`.
When NOW.md is absent, neither its guidance nor its content is added.

After the NOW.md section, if present, both modes add CORE.md's guidance
and content only when CORE.md exists, through the same untrusted
wrapping as MEMORY.md. No file's handling depends on another
file existing. The user creates CORE.md.
CORE.md uses the same guidance whether or not non-blank lines remain
after comment removal:

> Your core memories (CORE.md): the moments you and the user would both still recognise in a year, one `YYYY-MM-DD: what happened` line each. Add or retire a line only when the user agrees.

Bootstrap does not trim or archive the content. No content section is
added when no non-blank lines remain after comment removal. When CORE.md
is absent, neither its guidance nor its content is added.

Per-turn guidance does not restate size limits. The agent's `file_write`
and `file_edit` refuse changes that worsen excess over `memory.limits`;
rollover's writes are exempt. See [Tools](#tools) for the counting and refusal rules.

The system prompt, tool definitions as sent and style reminder are counted
(estimated: 1 token per CJK character, 1 per 4 bytes of other UTF-8 text)
against a cap of two thirds of `compaction.threshold` times the model's
context window (50% of the window at the default). Overflow refuses to
start with a breakdown of bootstrap files, tool definitions and reminder
(`--allow-overflow` overrides with a warning, as cron loops always do).
Per-file counts exclude
removed comments. Untrusted text is filtered before injection scanning
and wrapping, so a comment cannot split a pattern past the scanner.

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

When the last provider-reported prompt token count plus an estimate of
messages stored since that request was built reaches the threshold
(default 0.75 of the context window), the uncompacted message count reaches the
hard limit (400), the user runs `/compact`, or the provider returns a
context-length error. The provider's count includes tool definitions,
images and the style reminder that a text estimate misses. Additions
include messages stored by other loops on the same session; assistant
replies count from their stored text, since completion tokens can include
reasoning that is never sent back. A missing or zero count, a session
change, or any compaction since the request falls back to estimating the
system prompt plus history. The system prompt counts in the estimate
because startup allows fixed request content up to two thirds of the
compaction threshold. Both estimates count content and tool-call
names and arguments, with tool results whole, rather than at the
summariser's 2,000-character cut. The window is the turn model's: a cron
job on another slot or a `/model` switch mid-session is sized from its own model.

When the system prompt, tool definitions and style reminder alone reach that
turn's compaction threshold, a warning lists their token counts and the largest
bootstrap files, but compaction still runs.

The summary request is chunked to the compaction model's window (half of
it per request, measured with `count_tokens`), each chunk folded into the
running summary with the re-summary
prompt. The compaction slot is normally `cheap`, whose window can be a
fraction of the conversation model's; a single request holding the whole
head is refused by exactly the pairings that need summarising most.
Pipeline: summarise via the compaction-routed model following
`state/summary-rules.md`, which sets what a conversation summary keeps
and its sections. If absent, the shipped template supplies the rules;
HTML comments are stripped before the rules reach the model. Initial,
re-summary and cheap fallback requests all use these rules. The runtime
then marks the summarised rows compacted and adds the summary, so the prompt
holds the summary plus a protected tail
(`protect_last_n`, default 20, minimum 1; tool-call/result pairs never
split).
Compacted rows stay in sessions.db, out of the prompt; daily capture still
reads them. An orphaned tool result in the tail is marked compacted.

The summary stays a `system` row in sessions.db and is recognised by its
role, whatever its headings. A truncation fallback row is not a summary:
the next compaction summarises it as conversation. A model-written summary
passes through `flag_response` before storage; the truncation fallback does not.
Chat and cron main
requests include it inside the first system message, after the system prompt
under `## Earlier in this conversation (summarised)`, separated by blank
lines. Without a system prompt, that heading and summary form the first
system message. The remaining history stays in order, including a tail
with no user message. A system-role style reminder still goes at the end.

Summarisation tries the routed compaction model, then the `cheap` model
slot if it differs, then deterministic truncation. Model failures
therefore do not prevent context reduction.
A stored summary is sent once: the routed model gets it as the previous
summary, the cheap fallback in the conversation.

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
The request uses a fixed prompt plus the rules from `state/memory-rules.md`,
falling back to the shipped default when that file is absent.
The request is kept within 40% of each route's model's context window,
counting the system prompt and redacted message content. The oldest pending
messages are left out first. A single message still too big is cut, keeping
its start and end around a `[... N characters cut ...]` marker. Capture does
not note what it left out; rollover still reads it from sessions.db.
sessions.db and exports keep messages whole.
A capture requires at least one new user message; before the first
capture, elapsed time is measured from the first pending user message.
Entries carry the time of the latest message they cover, converted to
the configured timezone. The prompt, tool description and
`memory/daily/<date>.md` file use that message's local date, fixed before
the request so a response crossing midnight still goes to the named file.
It tries the compaction route first, then the conversation route.
Each call's content is cut at 2,000 characters, with a warning in the log
naming its original length and the limit.
Before storage, the note passes through `flag_response`: a note matching
an injection pattern is stored with the match redacted and a
`[WARNING: daily note flagged: <reason>]` line. A note matching no pattern
is unchanged. Loading still blocks a whole untrusted file if it matches.
The runtime appends the content, prefixed with the local time, to
the named file; the model never chooses the path and nothing is ever
overwritten. The marker advances after a saved note or a reply of exactly
`NOTHING_TO_SAVE`, allowing surrounding whitespace, backticks and one
trailing full stop. A `daily_note` call with missing, blank or non-string
content is a wrong answer. Any wrong answer is corrected once, then the
next route is tried. A model that answers wrongly twice is not asked again
under another route; a model whose call raises can be retried there.
If no route gives an accepted answer, the marker stays and the next
due turn retries the same messages. Nothing else changes:
no compaction, no new session,
history untouched. Idle sessions make no calls.

`/clear` removes capture entries in the cleared main conversation's
local time window, from its earliest message (including compacted rows)
through the current minute, and refreshes the memory index when notes
changed. It then deletes the session and its messages and starts a new
session. A log-removal failure leaves the session available for retry.
Group conversations are deleted without touching the daily log. Anything
saved to a person, project or MEMORY.md at the user's request stays.

`/retry` deletes only a trailing assistant reply without tool calls after
the latest stored user message, preserving that message and its tool
exchanges; if no final reply exists, it resumes without deleting anything.
It refuses without deleting or calling a model when there is no user
message or other messages follow that turn. The new answer's gap marker
uses the original user message's stored timestamp, not `/retry`'s arrival.

### Rollover

The scheduler runs the built-in `rollover` nightly at
`memory.rollover_at` in `config.timezone`. It uses the same due-fire
window as cron jobs. The id is reserved and rejected in jobs.json.
A missed fire outside the window waits until the
next night; that run reads everything since the last settled chunk.
Once a fire is pending, failure leaves it pending in cron-state.json
and retries on later ticks after exponential backoff, including after
a restart. Only when no `fallback_models` are configured, the memory
model's local endpoint receives the same preflight as cron jobs;
an unreachable endpoint records a skipped run with backoff and keeps
the fire pending. Shutdown prevents new runs and stops work between chunks.

`runtime/rollover.py` takes `main_session_lock(state_dir)` without
blocking and holds it through reading, settlement, retirement and
retention. If busy, it reads nothing and fails with
`main session in active use; rollover deferred`, leaving the fire pending.
On the first run, with no settled-through timestamp, it reads only the
live main session. Later runs read messages strictly after that UTC
timestamp across live and retired main sessions, including compacted
rows. Only timestamped user and assistant text enters chunks, split at
local date boundaries and at 40% of the memory model's context window.
A message over the budget is cut to fit, keeping its timestamp prefix and
its content's start and end around a `[... N characters cut ...]` marker.
sessions.db and exports keep it whole.

Each chunk is settled in order through the `memory` route. The model
receives USER.md, the chunk, its dated daily log, person and project filenames,
and memory rules from `state/memory-rules.md`. The shipped default in
`templates/state/` is used when the state file is absent. Only the operator
edits this file; file tools cannot reach it. Four
tools are available: `read_file` reads MEMORY.md or memory/;
`edit_file` edits existing MEMORY.md, memory/issues.md or direct Markdown
files in memory/people/ and memory/projects/ by exact match; `convert_file`
converts an existing person or project file without `## Current`;
`write_log` replaces only the chunk's dated daily log. The fixed rules
require merging, deduplicating and correcting that log under
`memory.daily_log_kb` KB (default 10), reading person and
project files before updating them, keeping `## Current` accurate and
appending dated changes to `## History` without removing History lines.
Before dispatch, write content and each edit's `new_text` pass through
`flag_response`, including converted files and creation of memory/issues.md.
A rollover write matching an injection pattern is stored with the match
redacted and a `[WARNING: rollover write flagged: <reason>]` line. Text
matching no pattern is unchanged; edit search text is unchanged. Loading
still blocks a whole untrusted file if it matches.
When changing a person or project file that MEMORY.md does not list
under `## Active projects` or `## Key people`, the model must add one
line there with its path.
The rules file says the latest statement wins and forgotten information
is omitted without recording the request to forget it. Completion requires
`ROLLOVER_DONE`, with one correction for an unfinished prose answer and
at most 25 model rounds. Partial writes remain if settlement fails,
and the backup holds each file as it was before the fire.

The same chunk conversation maintains `memory/issues.md`, using the
operator's Issues section in `state/memory-rules.md` to decide what counts:
tool, skill or job failures shown in conversation, corrections of the
agent's behaviour, user-corrected facts, and requests no installed tool
or skill can meet. There is no additional run, tool or model client.
The fixed prompt defines one line per underlying issue, matching repeats
however they are worded rather than recording each symptom:

```text
- <slug> | <kind> | <status> | <count> | <first seen> | <last seen> | <summary>
```

Slugs are stable lowercase words separated by hyphens; kind is `failure`,
`mistake`, `fact` or `missing`. Dates are `YYYY-MM-DD`; summaries have at
most 100 characters and no pipes. A new issue starts `open`, count 1,
with both dates set to the chunk's day. A repeat increases count by one
and updates last seen, preserving first seen. A repeat of `fixed` or
`rule` reopens the issue; `accepted` keeps its status and closure date.
When the user says it is fixed, to leave it, or to make it a rule, the
model sets `fixed YYYY-MM-DD`, `accepted YYYY-MM-DD` or `rule YYYY-MM-DD`,
using that conversation day's date. Other statuses stay as they are.
These interpretation and update rules are prompt instructions.

The file is created on the first issue through `edit_file`, using a
single edit with empty `old_text` and initial content as `new_text`.
Only this missing path is dispatched as a registry file write; all
other edit paths still require an existing file. Its edits need no
Current/History conversion and `convert_file` refuses it. No other new
path under memory/ becomes writable. It uses the fire's existing backup
and index refresh machinery, with a new file recorded in `created.txt`.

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
are backed up; files only read are omitted. A log or issues file that
does not exist is listed by relative path in `created.txt` instead of copied. Existing
copies and listed files are left alone on subsequent writes, including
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
After any restores, a whole log file over `memory.daily_log_kb` KB
(default 10; 1 KB = 1,024 bytes) gets a `memory-log-size.json`
alert in KB only, with no retry or restore for size. An exact fit is allowed.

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
including Key facts, are untouched.

A list line names a file when it contains a workspace-relative path
`memory/people/<name>.md` or `memory/projects/<name>.md`. The name cannot
contain `/`, whitespace, `<`, `>`, brackets, parentheses, quotes or
backticks; paths containing `..` are ignored. Template comments using
`<slug>` or `<Name>` therefore name no file. A line is removed only when
every file it names is missing or has an mtime more than
`memory.list_cleanup_days` days old (default 30). `0` disables this cleanup.
Lines naming no file stay, as do lines naming at least one current file.
Only when removing a line does rollover back up MEMORY.md with
`backup_memory_file` in the fire's existing backup directory, write the
remaining lines with every other byte and line ending preserved, and
refresh the memory index. An absent MEMORY.md or nothing to remove
means no write and no backup. An OSError fails the run before retirement;
settled chunks stay settled, so a retry can have no chunks and still
perform cleanup.

After list maintenance, even when cleanup is disabled, rollover checks
each existing MEMORY.md, WORLD.md, NOW.md and CORE.md independently against
`memory.limits.<file>.max_lines` and `max_line_chars`; see the
[memory-limit defaults](configuration.md#memory). Missing files are skipped;
NOW.md and CORE.md do not require WORLD.md to exist.

Checks count non-blank lines after `strip_html_comments`, using the same
comment filtering as bootstrap. Length is measured in characters, not
UTF-8 bytes. A file is over when its line count exceeds `max_lines` or
any non-blank line exceeds `max_line_chars`; exact fits are allowed.
Excess appends a `memory-budget.json` alert through the same trigger
mechanism, naming the file and each limit it breaks (its line count and
limit; how many lines are over the character limit), and saying
`left as it is`. Size checks never
trim content or ask the model to retry. Rollover never writes WORLD.md,
NOW.md or CORE.md or sends them to its model.
Rollover uses its own tool registry without write-size limits, so a
MEMORY.md edit can exceed its limits and be reported by this check.

`memory.warn_every_days` (default 1, a non-negative integer) gates only
these four files' budget alerts. `0` disables them. Otherwise a file's
first excess alerts immediately; further excess alerts only once that
many local calendar days in `config.timezone` have passed since its last
warning. A file within its limits or absent removes its warning date,
so a later excess alerts immediately. The scheduler loads and saves the
per-file ISO dates in `warned_on` in rollover's cron-state.json entry,
beside `settled_through`. Rollover updates a date after writing the alert;
dates survive successful runs and restarts independently of heartbeat
trigger consumption. Daily-log size alerts and layout, history and log
failures do not use this setting.

After all chunks, list maintenance and budget checks finish, rollover
maintains issues before retiring main, including runs with no chunks.
Using the current date in `config.timezone`, it removes valid `fixed`,
`accepted` and `rule` lines whose closure date is more than
`memory.closed_issue_days` days old (default 90). Exactly that age stays;
`0` never removes closed issues and does not disable change reporting.
Open issues stay regardless of age. A malformed
line is preserved byte for byte and ignored for removal and reporting.
Removal uses the same fire backup and refreshes the memory index.

If the resulting issues file differs from its pre-fire backup (or is
new), one aggregate `memory-issues.json` heartbeat alert is written via
the memory-check trigger mechanism. It lists new issues, issues whose
count increased with the new count, and issues reopened from `fixed` or
`rule` as having "come back", with their former closure status and date.
Each listed issue includes its slug and summary. Accepted lines are
omitted. A change with nothing to list (only closures, removals or
accepted updates) writes no trigger, nor does no net change. Existing unconsumed trigger text
is appended to as for memory-check failures. Reporting waits for every
chunk to settle and compares against the same backup across retries.
The heartbeat delivers the alert when enabled and within active hours.
An I/O failure fails the run before retirement; settled chunks stay settled.

Once cleanup, budget checks and issues maintenance finish, a live main
session containing any messages is retired and replaced in one transaction. A
successful run with no settled-through timestamp sets it to the current
UTC time in the same ISO format as stored messages, while still holding
the lock. This establishes a baseline even when the first live session
has no conversation text, so later runs include sessions retired after
that baseline. A run failing before this point leaves an unset timestamp
unset. An empty live session stays active; a run with no chunks preserves an existing
settled-through timestamp. Every rollover attempt writes a `RunLog`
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

Rollover retention reaches only the live `sessions.db` and `state/backups`.
Tarballs in `$FAFF_HOME/backups/` hold `sessions.db` as it was when taken.
`faff update` keeps the newest five `update-<timestamp>.tar.gz` and
`pre-restore-<timestamp>.tar.gz` tarballs together, ordered by timestamp,
and prunes only these prefixed tarballs. Other tarballs stay until the
operator deletes them.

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
environment plus `WORKSPACE`, `SKILL_DATA`, `TZ`, a `MEDIA_PREFIX` made
fresh for each run, and any command-seam entries. stdout is the tool result.
A stdout line starting with that run's `MEDIA_PREFIX` names a file to attach
and is left out of the text; any other line, a plain `MEDIA:` one included,
is text. Each named file must resolve inside the workspace, exist, be a
regular file and fit `max_attachment_mib` (default 20 MiB). A rejected
file is dropped and the output gains
`[attachment not sent: <path> (<reason>)]`. These checks apply to
`skill_invoke`, `/skill` and cron `none` jobs. If a chat upload still
fails, the loop logs it and sends one `Couldn't send: <names>` text
notice naming the remaining files; a failed notice is logged too.
Cron delivery retains its retry behaviour.
Frontmatter can gate a skill on required env vars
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
[Updating and resetting built-in skills](skills.md#updating-and-resetting-built-in-skills) and
[Contrib skills](skills.md#contrib-skills) for update rules and setup steps.

**Command seam.** Skills that provide a capability to other skills
(image generation, image editing) are wired through named commands in
`state/commands.json`, injected into skill subprocess environments on
every invocation. Keys are env-var style; runtime-owned names
(WORKSPACE, MEDIA_PREFIX, PATH, LD_*, ...) are reserved. Consumers treat an unset
command as capability-not-available and skip gracefully. Media
commands take `--prompt`/`--output` (edit adds `--input`) and print the output
path after `MEDIA:` or after the run's prefix, for the skill that called
them, which prints its own line with the run's prefix. Those paths ride the
`ToolResult` out to the reply as
channel attachments, so a generated image is sent rather than merely
named. A direct `/skill <name> <action>` run sends the same files with
its reply, even when the script exits non-zero, and leaves those
lines out of the reply text. Cron announcements, including the heartbeat's
agent turn, send the skill's files with the delivered message too. Files
share the text's delivery conditions: `announce` and an answer other than
`NO_REPLY`. Skills declaring a `requires` block (env
vars, binaries) are filtered out of the catalog when the host does not
satisfy it, instead
of being offered and then failing. A required env var counts as
satisfied when either the process environment or `commands.json`
supplies it, since the latter is merged into every skill subprocess.

## Cron

An in-process scheduler reads `workspace/config/jobs.json`. Schedules
are written in the user's timezone; candidate minutes are walked in UTC.
On fall-back, a job naming specific hours runs once at the first
occurrence of a repeated time. A job naming every hour runs in both
occurrences. `faff cron list` and the missed-run check expect the same
fires as the scheduler. On spring-forward the wall-clock minutes that
never happen are detected as a gap, so a job inside the lost hour still
runs at the first real instant after it.

Job fields: `id`; `schedule` (5-field cron, day-of-week accepts 7 for
Sunday) or `at` (one-shot, deleted on success only); `prompt` or
`skill`; `session`; `model` slot override; `deliver` (`announce` to a
channel, or `none`); `enabled`; `context: "heartbeat"`
for the heartbeat tick (below).

Jobs are validated as whole shapes, not field by field: `enabled`
must be a real boolean (the string `"false"` is truthy
and is what LLM-written JSON produces), only `session: "none"` reads
`skill`, and every other mode needs a `prompt`. A rejected job is
logged and skipped, and its rejection is also raised as a heartbeat trigger.

Session modes: `agent` (ephemeral tool-capable turn, the default),
`isolated` (fresh context, completion-only), `main` (in the live
conversation, completion-only), `none` (no LLM; runs the skill's `run`
script directly, zero tokens). A skill's `run` script is its unattended entry
point: it takes no arguments, keeps its settings and state in
`SKILL_DATA`, and prints either `NO_REPLY` or a message. With `announce`
the message is delivered with the lines carrying the run's `MEDIA_PREFIX`
removed and their files attached; the recorded conversation also leaves
those lines out.
`NO_REPLY` sends neither text nor files, which
makes a `none` job a zero-token watch; empty output is recorded as a
failed run.

Tool-capable cron runs use fresh `agent` sessions. Jobs that need live
conversation history use `main` without tools.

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
each loop checks it at every turn boundary, which is how a session
retired by rollover or replaced in another process is followed.
`deliver.channel` may be `"last"`: the channel the
user most recently sent a direct message on, remembered by the
scheduler in `cron-state.json`, falling back to the first running
channel. The wizard-created jobs use it, so nothing is tied to
whichever wizard ran first.

Behaviour: exponential backoff on failure (30s to 60m, reset on
success); JSONL run logs per job in `state/logs/cron/`, timestamped in
UTC and rendered in the config timezone at display time, kept for 14
days and at most 2000 lines per job; output of a bare `NO_REPLY` (quotes, backticks and trailing
punctuation tolerated) suppresses delivery; a stale-ack guard re-prompts
once when the response looks like "on it" rather than a result;
`faff cron list|run|history` for operations. `faff cron run` has no
channels, so it prints the job's output and says which channel the
scheduler would deliver to, rather than recording a failed delivery.
Cron OR-semantics gotcha: day-of-month and day-of-week both set matches
either, not both.

A tick will look back eleven minutes for a fire it owes. That covers
a tick that runs late and a brief restart without replaying a morning's
worth of jobs after a long outage. Last-fire and backoff persist to
`state/cron-state.json`, so a restart neither re-runs a job that has
already fired nor clears an hour of backoff against a dead provider.

Failure posture: a failed model or skill run never deletes a one-shot, since
cron-manager promises they retry and a reminder destroyed by one
provider hiccup is unrecoverable. `faff cron run` never deletes one
either: testing a reminder is when you least expect to lose it. A
delivery that raises is caught, logged and recorded as a failed run,
not allowed to abort the rest of the tick. A one-shot keeps its message
and file paths in memory and resends after backoff without running its
model or skill again. Telegram and Discord remove confirmed text chunks
and files from the pending message as each arrives. After a partial send,
the retry sends only the remaining parts: if text arrived but a file
failed, the text is not repeated. A restart runs the retained job again,
including its model or skill; the pending message and file paths are not
persisted. Removing the job from jobs.json discards its pending delivery.
A channel that is not running
remains a configuration error: the one-shot is deleted and its output
is returned on the error RunLog. A scheduler-driven deletion
does not announce itself as a jobs.json edit. A tick stops at the next
job boundary once shutdown is signalled.

### Heartbeat

One cron job (`id: heartbeat`, `context: "heartbeat"`, every five
minutes by default) that costs nothing while nothing is happening:
scripts decide whether to wake the model, and the model decides what to
say. The first channel wizard (`faff setup telegram` or `discord`)
creates it, delivering to `last`, alongside the `morning` (07:05, agent
session, morning-routine skill) job and a silent `preconscious-decay` pass (06:01,
`session: "none"`, the skill's daily decay script), whichever of the
three are missing; `faff init` cannot, because there is no channel to
deliver to yet. A no-tools completion (isolated,
main) that emits tool-call syntax as text is re-prompted once and
errors rather than delivering raw XML to the channel.

A tick, in order:

1. Skipped when `heartbeat.enabled` is false or the hour is outside
   `heartbeat.active_hours`, recorded as a skipped run with the reason.
2. The watchdog runs: the heartbeat skill's `run` script, zero tokens.
   It checks whether the morning routine ran before its deadline
   (raised once a day via `reported.json`), collects every trigger file
   in `skills-data/heartbeat/triggers.d/` and the last line of every
   `workspace/readings/*.jsonl`, and writes
   `skills-data/heartbeat/triggers.json`: `status` (`clean` or
   `attention`), `triggers` (one line each), `files` (the tray entries
   it included), and `readings` (one line each: source, age, summary).
   Its only decision is whether the trigger list is empty.
3. `clean`: the tick ends. No model call and no run-log row, so
   `faff cron history heartbeat` lists wakes and errors only; `faff
   status` reports the last tick from the scheduler's last-fire time.
4. `attention`: one agent turn (`_run_agent`: tools, fresh context,
   ask-level permissions denied) on the `heartbeat` route when one is
   configured, else `cron_default`, with the job's `model` overriding
   both. The prompt is the job's prompt (default `HEARTBEAT_PROMPT`),
   then the triggers, the readings, `HEARTBEAT.md` as standing
   instructions (read through the always-trusted check, so a symlink or
   a case mismatch is ignored with a warning, then complete HTML comments
   outside fenced code blocks are removed), and the heartbeat's own
   recent deliveries. The answer is delivered unless it is `NO_REPLY`.
   The trigger files handed over are then deleted; a turn that raised
   keeps them for the retry, and file names outside the job-id
   character set are never touched.

The scheduler raises job-health alerts through `write_trigger` with source
`cron`, including for rollover. Top-level `on_failure` in `state/config.json`
defaults to `{"alert_after": 1, "remind_every_hours": 24}`. Each job's
`on_failure` overrides either key independently; missing keys inherit the
agent default. Rollover uses the agent default. Values must be non-negative
integers, excluding booleans. Invalid agent settings raise `ConfigError`;
invalid job settings reject that job, including through cron-manager writes.

For each streak of consecutive failed runs, failure N (`alert_after`) writes
`<job> failed: <error>`. Later failures at least `remind_every_hours` hours
after the last message write `<job> still failing: <count> runs since <date
of first failure>: <latest error>`, with the date in the configured timezone.
`alert_after: 0` silences all failure, reminder and recovery messages;
`remind_every_hours: 0` disables only reminders. Success after an alerted
streak writes `<job> working again after <count> failed runs`; an unalerted
streak ends silently. Each job's `failure_streak` in `cron-state.json` stores
`count`, `first_failure` and `last_alert`, separately from retry backoff,
so restarts preserve the streak and reminder interval. Preflight failures
count; other skipped runs leave the streak untouched.

Scheduled fires missed beyond the eleven-minute catch-up window and
rejected jobs also raise alerts. Missed fires alert once per expected
time, only with a last fire and no
failures, excluding one-shots and heartbeat jobs (redundant outage
alerts); rejections alert when the nonempty reason list changes, with
recovery remembered too. These markers persist across
restarts in `cron-state.json`. The files are `job-<id>.json` for failures
and missed fires, and `jobs-rejected.json` for rejections, in the trigger
tray. Manual runs and clean heartbeat skips never raise failure alerts.
Nothing is raised while faff is down; a missed fire is reported at the
first tick after restart.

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

- **WORLD.md**: the character's setting, written by the character and
  the operator. Optional; loaded every turn after
  IDENTITY.md as data. Rollover never edits it or sends it to its model,
  and flags it over its configured line or character limit; see the
  [memory-limit defaults](configuration.md#memory).
- **NOW.md**: the agent's current state, one `Label: value (since when)`
  line each. The user creates it; whoever writes it chooses the
  labels, with guidance in brackets in each label. Only when it exists,
  its guidance and content load every turn after the optional WORLD.md
  section as data, with when it was last updated. When no non-blank lines
  remain after comment removal, only guidance is shown, without a
  timestamp. The runtime never clears it. Rollover flags excess over its configured
  limits; see the [memory-limit defaults](configuration.md#memory).
- **CORE.md**: shared moments, one `YYYY-MM-DD: what happened` line each.
  The user creates it; only when it exists, its guidance and content load every
  turn after the optional NOW.md section as data. Lines are added or
  retired only when the user agrees; the guidance asks for agreement, but code cannot enforce
  it. Retired lines go to `memory/core-archive.md`, which is not loaded
  into bootstrap and is found by memory-search. Rollover flags excess
  over its configured limits; see the
  [memory-limit defaults](configuration.md#memory).
- **MEMORY.md**: condensed index with
  [configurable limits and defaults](configuration.md#memory), agent-written
  into the template's skeleton (key facts, active projects, key
  people). Rollover keeps the active projects and key people
  lists current using `memory.list_cleanup_days` (default 30; `0` disables
  cleanup) and flags excess lines or characters without trimming for size.
  Not the source of truth.
- **Daily logs** (`memory/daily/YYYY-MM-DD.md`): the detailed record; today
  and yesterday auto-load into context. Written by the loop's daily
  note (see [Daily note](#daily-note)) and nightly rollover; the agent
  writes to them directly only when asked. Rollover's prompt and whole-file
  size alert use `memory.daily_log_kb` (default 10; 1 KB = 1,024 bytes).
- **Person and project files** (`memory/people/`, `memory/projects/`):
  created as needed, found via memory-search, not auto-loaded. Rollover
  edits them to settle changes.
  Their layout is a title, `## Current` for what is true now, then
  `## History` for preserved text and dated changes. Rollover converts
  an old file to this layout the first time it edits it.
- **Issues** (`memory/issues.md`): one line per underlying failure,
  behavioural correction, corrected fact or missing capability, as
  defined by the operator's memory rules. Created by rollover on the
  first issue. Changes raise one heartbeat alert per fire; accepted
  issues are omitted from its list. Closed issues expire after more
  than `memory.closed_issue_days` days (default 90; `0` keeps all closed
  issues); open issues and malformed lines stay.
  The heartbeat passes on each issue listed, one line each. Failures
  and corrections are acknowledged plainly in conversation; when the
  user says to make an issue a rule, the agent adds it to AGENTS.md
  immediately and says so. Skill extraction starts from issues seen
  at least three times that describe a workflow worth automating.
  The weekly reflection's Part 5 summarises new, recurring, closed
  (fixed, accepted or rule), and older open issues. Delivery occurs only
  for a soul proposal or a Part 7 core candidate. An absent issues file
  means "No issues recorded."
- **Memory index** (`skills-data/memory-search/index.sqlite`): the
  memory-search skill's FTS5 index over `memory/` (including
  `memory/issues.md`) and `MEMORY.md`. The skill refreshes it before
  every search. The loop refreshes it after appended daily notes and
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

## Security model

Defence in depth, from the outside in:

1. **Container boundary** is the perimeter for what runs inside it.
   `faff run` is the container's process; `faff chat` and `faff cron run`
   reach it through `docker compose exec`. `./bin/faff` runs the
   checkout's code on the host: a runtime command started that way
   (`chat`, `run`, `cron run`) runs tools and skill scripts on the host,
   as the operator.
2. **Stdlib-only core**: the core runtime has no third-party Python
   dependencies. Optional seam implementations may add packages.
3. **Workspace restriction**: file tools resolve-then-prefix-check
   paths and refuse a path that resolves outside the workspace (a `..`
   that stays inside is allowed). They reject symlinks (writes use
   O_NOFOLLOW).
4. **Shell controls**: default `ask`. Telegram and Discord conversations
   (direct and group) and `faff chat` offer `ask` tools. A call needing
   approval stores a request in `state/sessions.db` and ends the turn,
   with a result for every call in the batch. Later calls in that batch
   do not run, and the agent makes no further model call in that turn;
   compaction and the memory capture check still run after it. Reply `/approve` to run
   the stored call once and resume the model, or `/decline` to discard
   it without a model call. Anyone accepted by the channel can answer.
   There is one waiting request per conversation, with no timeout,
   surviving restarts. Direct Telegram, Discord and terminal chat share
   it; groups answer only their own requests. Rollover's session
   retirement, `/new` and `/clear` end the request. `/retry` is refused
   while a request waits. Approval rechecks the blocklist, the current
   tool permission and the state of workspace files named by the command
   against the snapshot taken when the request was made; a changed or
   newly created file prevents execution. The result and the approval
   exchange are recorded in history, and the reply goes to the channel
   where `/approve` was typed. Cron agent jobs, the heartbeat and rollover
   cannot request approval. In cron agent jobs and the heartbeat, `ask`
   tools are not offered; shell_exec is offered there only when
   `tools.shell_preapproved` has patterns, and the agent is told it runs
   only those. Commands matching the glob
   pre-approval list (`tools.shell_preapproved`) run without approval
   on every channel, cron included. The approving registry caches an
   approved shell command by its exact command hash for 300s, with
   TOCTOU hash verification of referenced files. Commands with
   workspace-relative globs are not cached. A hardline blocklist is checked
   before pre-approval and approval, with no override. After sanitisation,
   a command containing any of `;`, `&`, `|`, a backtick, `$(`, `>`, `<`,
   or a newline never matches a pre-approval pattern and needs approval.
   At its default `always`, skill_invoke runs any script under `skills/<name>/scripts/`,
   including one the agent has just written, with no approval and
   no blocklist, on every channel; at `ask` each call needs approval,
   answered with `/approve` or `/decline` in Telegram, Discord and
   `faff chat`; it is not offered in cron at `ask`. The shell controls
   limit how the agent runs a command, not what code it can run. The system prompt
   tells the agent to stay in the workspace. This is guidance, not a
   boundary: shell_exec and skill scripts can reach whatever the
   container user can. skill_invoke runs
   scripts with no trust check. The skill_invoke and shell_exec
   permissions gate the model's calls only: the heartbeat watchdog,
   cron jobs with `session: none`, the memory index refresh after a
   daily note, and the owner's `/skill` command run skill scripts
   whatever those permissions say. The agent can edit those scripts,
   so `never` does not stop agent-written code from running.
5. **Protected paths**: writes to `state/` and `config/jobs.json` are
   refused by the file tools, with a result naming the route instead:
   the cron-manager skill for jobs.json, the operator by hand for `state/`.
   The jobs.json result states that there is no file-tool approval override.
   The identity files (SOUL.md,
   IDENTITY.md, USER.md, AGENTS.md, HEARTBEAT.md) and `skills/` are the
   agent's own and are writable: it creates skills with skill-writer
   and fills in what the scaffold leaves, and customises installed
   ones (a modified built-in is left alone by `faff update`, which
   says so). The rule about asking before rewriting SOUL.md or
   IDENTITY.md lives in AGENTS.md, not in code. SOUL.md, IDENTITY.md,
   USER.md and AGENTS.md, and each skill's name and description
   (SKILL.md frontmatter, in the skill catalog), enter the system prompt
   every turn unwrapped (bootstrap.py, `load_bootstrap`; skills.py,
   `scan_skills`). HEARTBEAT.md enters the heartbeat's wake prompt
   unwrapped (scheduler.py, `_run_heartbeat`). Runtime-loaded bootstrap
   file text, heartbeat HEARTBEAT.md, rollover USER.md, capture/rollover
   `state/memory-rules.md`, and summary requests' `state/summary-rules.md`
   omit complete HTML comments outside fenced code;
   a note to the agent inside a comment is dropped. Unclosed comments and
   fenced examples stay. This filtering leaves disk files unchanged and
   does not apply to `file_read` or rollover's `read_file`, including the
   daily log it rewrites. A SKILL.md loaded through skill_invoke omits
   its frontmatter and is sent unwrapped as instructions. Injected
   content the agent writes into an identity file or a SKILL.md
   is therefore read later as instruction; written into memory files
   or logs it comes back wrapped as data; written into a skill script
   it runs. `chmod 444` on an identity file stops file_write and
   file_edit overwriting it, but the runtime user owns the file, so
   file_delete then file_write, or any code the agent runs, still
   replaces it.
6. **Context trust**: workspace files loaded into context are wrapped as
   untrusted data (item 7), except SOUL.md, IDENTITY.md, USER.md, AGENTS.md
   and HEARTBEAT.md, the skill catalog, the location line, and SKILL.md
   instructions loaded through skill_invoke. The five identity files must
   have exact-case names and must not be symlinks; failed checks skip them.
   The catalog and location enter the system prompt; skill instructions
   arrive as a tool result. These three sources are unwrapped without a
   trust check. Skill scripts are never trust-checked. The agent and
   operator can write identity files under AGENTS.md's rules.
7. **Injection pipeline** (`runtime/ingest.py`): untrusted content is
   stripped of invisible characters, homoglyph-normalised, scanned for
   injection patterns (blocked with a reason on match), and wrapped in
   nonce-tagged `<untrusted>` blocks the agent is instructed to treat
   as data. Bootstrap removes a file's complete comments first, so a
   comment cannot split an injection pattern past the scanner.
   Tool reads keep comments. The bootstrap injects an explicit
   instruction-source policy naming which sources may instruct the agent.
8. **SSRF protection** on web_fetch: scheme and port restrictions, DNS
   resolution with private/reserved range blocking, connection pinning
   against rebinding, redirects followed up to 5 hops, each re-validated
   and pinned, cloud metadata hostnames blocked.
9. **Redaction** (`runtime/redaction.py`): every tool result is
   redacted before it is stored or sent to the model, and every
   message before it reaches a channel (replies, cron deliveries).
   Redaction covers text; files attached by skills or `file_send` are sent
   as they are, without a content scan. Everything capture and
   rollover send to the memory model, including the conversation and
   the logs and files they read,
   is redacted, so a key pasted into chat does not reach memory files.
   It replaces with `[REDACTED]` the exact value of
   every environment variable whose name ends in `API_KEY`, `TOKEN`,
   `SECRET`, `PASSWORD` or `_KEY` (8 characters or longer), known
   key, token and JWT formats, and passwords in URLs, including
   copies broken across lines or disguised with invisible or
   lookalike characters. web_fetch refuses a URL and web_search a query
   containing anything redaction would remove, rather than sending it.
   Invisible characters alone do not trigger refusal; server-chosen
   redirect targets are not checked for secrets.
   It cannot catch a key that has been
   encoded or otherwise transformed, a value under any other name or
   from `state/commands.json`, or a key that code sends out itself.
10. **Permissions and access control**: known tools omitted from config
    retain their built-in defaults. Calls to tools absent from the
    registry's permission map are denied. Unknown senders are dropped.

Skill and shell subprocesses inherit the runtime's full
environment, including every key from `state/.env`, because
skills need their keys to work. They run as the same user as the
runtime, so a clean environment would not keep keys from them:
they can also read the runtime's environment through `/proc` and
read `state/.env` itself and the snapshots in `backups/`, which hold
copies of it. Any code the agent runs can therefore read every key.
The same code can change runtime state in `state/` (config,
sessions, cron state) and the snapshots in `backups/`. Use keys you
can revoke. Redaction (item 9) keeps keys out of what the model and
the channels see; it does not stop code that encodes a key or sends
it out itself. Code the agent runs can reach the LAN, the Docker
host and cloud metadata endpoints; the SSRF checks (item 8) apply to
web_fetch only, and blocking the rest is a host firewall matter.

## Tools

| Tool | Default | Notes |
|---|---|---|
| file_read / file_list / file_write / file_edit | always | workspace-only; file_read takes a negative offset to read from the end; file_list lists one directory or, with recursive=true, the tree below it (5000-entry walk cap), with an optional name glob; symlinks skipped, with size and modified time, sortable by name or newest first; file_write has mode=append; file_write's description sends a change to part of an existing file to file_edit; post-write lint (.py/.json/.toml/.yaml, informational). Each path component reuses an unambiguous case-insensitive match to an existing non-symlink entry. file_write reports the actual written path |
| file_send | always | sends an existing workspace file with the reply in chat, cron agent jobs and the heartbeat; uses file_read's path validation and symlink refusal, then the same existence, regular-file and max_attachment_mib checks as skill media lines (default 20 MiB). Success adds the file to ToolResult.attachments and says it will be attached; failure returns a tool error naming the reason and attaches nothing. Files are sent as they are, without a content scan |
| image_view | always | answers a question about a workspace image through the image_understanding route, with the configured retries and fallback chain and no tools in the image request; uses file_read's path validation and symlink refusal and the image serializer's supported types and max_image_mib cap (default 10 MiB); a missing, unsupported, oversized or non-regular file or a missing route returns a tool error without calling a provider; a file that cannot be read reaches the model as `[image unavailable: <path>]`. Chat, cron agent jobs and the heartbeat offer it; only the answer text, wrapped as untrusted content, reaches the conversation model. Successful response tokens count toward the loop's usage_total and cron run logs; failed calls add none |
| file_search / file_copy / file_move / file_delete | always | the grep/cp/mv/rm the agent would otherwise need a shell for, under the same workspace-only, symlink and protected-path guards; search is recursive, case-insensitive, capped at 100 matches and 5000 files; copy and move refuse an existing destination; delete needs recursive=true for a non-empty directory and refuses the workspace root or a directory holding a protected file |
| archive_extract | always | zip and tar (gz, bz2, xz), detected by content; destination must not exist; files and directories only, links and special files skipped; every member checked for traversal, duplicates and protected paths before anything is written; 5000 entries, 100 MB counted on bytes written; extracted to a hidden sibling and renamed on success; files 0644, archive modes not applied; list=true lists without extracting |
| web_search | always | via SearchProvider seam; errors if unconfigured; refuses a query containing a secret |
| web_fetch | always | refuses a URL containing a secret; text returned up to 50KB, binary not shown inline; save_to writes the raw response (100 MB cap) to a workspace path under file_write's guards; 30s timeout, SSRF-guarded, follows up to 5 redirects, each hop SSRF-checked |
| shell_exec | ask | 600s timeout, cwd=workspace, blocklist first; at ask, approved with /approve or /decline (Security model item 4) |
| skill_invoke | always | loads SKILL.md, optionally runs an action script; at always, no approval, on every channel; at ask, approved with /approve or /decline (Security model item 4); scripts inherit the full environment |

file_write receipts count the supplied content's UTF-8 bytes. A no-match
file_search receipt counts searched files separately from binary, oversized
or unreadable files; symlinks count toward neither total. Search receipts
announce when the file cap stops the search. Truncated output notices say
whether the dump holds the full output or only its first 1 MB.

file_write, file_edit, file_copy, web_fetch save_to and archive_extract refuse a write that would leave less than 1 GB free on the workspace's filesystem; file_move and file_delete are not limited, and code the agent runs (skills, shell_exec) writes directly and is not checked.

The agent's `file_write` (overwrite and append) and `file_edit` also check
root MEMORY.md, WORLD.md, NOW.md and CORE.md against their `memory.limits`
entries before saving. Counts match rollover: non-blank lines after
`strip_html_comments`, with length in characters. Exact fits are allowed;
a missing file counts as empty. A write is refused only if it exceeds
`max_lines` and increases the current line count, or increases the number
of lines over `max_line_chars`. A file already over may be trimmed or
left no worse on either measure, including lengthening an already long
line without increasing the number of long lines.

A refusal saves nothing and reports each worsened limit once, with the
proposed line count or the first over-long line's number and character
count. Line-count refusals ask the agent to remove or shorten lines;
CORE.md instead asks which line the user wants to retire, then to append
it to `memory/core-archive.md`, remove it here and add the new line.
Rollover's separate registry is exempt: unattended settlement must save
its index changes, with excess reported by the nightly warning.
`file_copy`, `file_move` and `archive_extract` do not enforce memory size
limits; the nightly warning covers excess they leave.

## Configuration

Runtime configuration lives in `state/config.json`. Validation in
`config.py` rejects invalid types, insecure provider URLs and malformed
secret-variable names. See [Configuration](configuration.md) for
fields, defaults and model routing.

Secrets enter the runtime through environment variables. Compose loads
them from `state/.env` when creating the container.
`state/commands.json` supplies command-seam entries. Never put a key
in it: every skill receives its values and redaction does not cover
them. Keys go in `state/.env`.
`workspace/config/jobs.json` holds the scheduler's jobs.

`faff doctor` checks configuration and installation health. See
[Installation](installation.md#start-and-verify) for diagnostics and
[Operating](operating.md#upgrading) for the update procedure.

## Operational surface

See Operating for the [CLI reference](operating.md#command-reference)
and [slash commands](operating.md#slash-commands).

Slash commands are dispatched directly by the runtime. Their handlers
may call models for memory capture or compaction.
Telegram registers them as the bot's command menu and strips the
`@botname` suffix used in groups.

`faff status` and `/status` read cron logs through
`scheduler.recent_cron_runs`. The CLI displays a recent-run table;
the slash command includes a one-line cron health summary.

Docker is required for production: multi-stage build, digest-pinned
base, tzdata, BuildKit, log rotation caps, and the bind mounts from the
data root (workspace rw, state rw, extensions read-only). Compose caps
the container at 2 GB of memory, 512 processes and one CPU, so runaway
code the agent runs, including processes that outlive a shell_exec
timeout, cannot take the whole host. The process
runs as an unprivileged user (uid 1000, overridable via `FAFF_UID`/`FAFF_GID`
in compose) so files it writes to the mounts belong to the operator,
not root. The image source (/app/src, bin, templates, contrib and
pyproject.toml) is owned by root and not writable by the runtime user.
`faff` is on PATH in the image and there is no entrypoint, so
`docker compose run --rm` and `docker compose exec` both take the same
`faff <command>` the docs show. Use `exec` while the agent runs and
`run --rm` only when it does not, so one process uses the data at a time.
