# Configuration

Runtime settings in `state/config.json`, secrets supplied through
environment variables, and the provider setup that configures them.

Validation is strict. Unknown top-level keys warn; `tool_permissions`
and `permissions` are hard errors (use `tools` instead); wrong types,
bad `api_key_env` names and insecure base URLs are errors. A config
error reaches you as one line and exit 1; `faff --debug` shows the
traceback. `faff doctor` validates the whole file.

## state/config.json

```json
{
  "timezone": "Asia/Ho_Chi_Minh",
  "gap_marker_minutes": 30,
  "max_image_mib": 10,
  "max_attachment_mib": 20,
  "log_level": "INFO",
  "models": { "main": {...}, "cheap": {...}, "vision": {...} },
  "routing": { "conversation": "main", "compaction": "cheap", "heartbeat": "cheap",
               "cron_default": "main", "image_understanding": "vision", "memory": "main" },
  "fallback_models": [],
  "heartbeat": { "enabled": true, "active_hours": [9, 22], "ack_max_chars": 300 },
  "compaction": { "threshold": 0.75, "protect_last_n": 20, "hard_message_limit": 400 },
  "daily_note": { "every_turns": 10, "every_minutes": 60 },
  "memory": {
    "rollover_at": "04:00",
    "retain_days": 7,
    "limits": {
      "MEMORY.md": { "max_lines": 50, "max_line_chars": 150 },
      "WORLD.md": { "max_lines": 30, "max_line_chars": 120 },
      "NOW.md": { "max_lines": 10, "max_line_chars": 160 },
      "CORE.md": { "max_lines": 30, "max_line_chars": 150 }
    },
    "daily_log_kb": 10,
    "list_cleanup_days": 30,
    "closed_issue_days": 90
  },
  "on_failure": { "alert_after": 1, "remind_every_hours": 24 },
  "embedding": { "endpoint": "http://host.docker.internal:11434/api/embed", "model": "nomic-embed-text", "format": "ollama" },
  "channels": { "telegram": { "enabled": true, "allowed_users": ["123456"] } },
  "tools": { "file_read": "always", "file_list": "always", "file_write": "always", "file_edit": "always",
             "image_view": "always", "file_send": "always",
             "file_search": "always", "file_copy": "always", "file_move": "always", "file_delete": "always",
             "archive_extract": "always",
             "web_search": "always", "web_fetch": "always", "shell_exec": "ask",
             "skill_invoke": "always", "shell_preapproved": [] },
  "search": { "provider": "brave", "api_key_env": "BRAVE_API_KEY" },
  "voice": { ... }
}
```

### timezone

IANA name. Every cron schedule, `at` time, active-hours window and
displayed timestamp uses it. `faff init` detects it and asks.

To change the scheduling timezone, edit `timezone` in `state/config.json`
and run `docker compose restart`. A `TZ=` entry in `state/.env` does not
select the scheduler's timezone. Updating `workspace/config/location.json`
changes location-aware skill behaviour, not cron timing.

### log_level

Minimum log level for `faff run`: `DEBUG`, `INFO`, `WARNING` or `ERROR`.
Defaults to `INFO` when missing; other values are config errors. Logs go
to stderr with the time, level and logger name. Set `WARNING` to hide
INFO lines, including dropped senders on Telegram and Discord. Telegram's
HTTP request logger stays at `WARNING` even at `DEBUG` to keep polling quiet.
Terminal chat, setup wizards and other commands do not configure logging.

### gap_marker_minutes

Minimum gap in minutes before a conversation request prefixes only its
latest user message, for example `[4 hours later] I'm back`. The marker
exists only in the request; stored messages and in-memory history are
unchanged. Defaults to `30` when missing; `0` turns markers off. The value
must be a non-negative integer; booleans, floats and strings are errors.

The gap runs from the timestamp of the preceding message in the request,
of any role, to the latest user message's arrival time. It stays the same
across provider calls within the turn. No marker is added without a
preceding timestamped message. Wording rounds down to whole minutes under
an hour, whole hours under a day, then whole days, using singular for one:
`[1 minute later]`, `[1 hour later]`, `[1 day later]`.

### max_image_mib

Maximum size per image sent to a model, in MiB (1 MiB = 1,048,576 bytes),
for both chat images and `image_view`. Defaults to `10` when missing.
The value must be a positive integer; zero, negative numbers, booleans,
floats and strings are config errors.

Set this to suit the provider: Anthropic models take 5 MB per image;
other providers allow more. Over-limit chat images become
`[image unavailable: <path>]`; `image_view` returns an error naming the
configured limit without calling a provider.

### max_attachment_mib

Maximum size per attachment from skills or `file_send`, in MiB
(1 MiB = 1,048,576 bytes).
Defaults to `20` when missing. The value must be a positive integer;
zero, negative numbers, booleans, floats and strings are config errors.
Operators can raise it to suit their channel's upload limit.

Files must exist, be regular files and resolve inside the workspace.
`file_send` takes a workspace-relative `path`, applies `file_read`'s path
validation and symlink refusal, and attaches the file to the reply in
chat, cron agent jobs and the heartbeat. A rejected `file_send` returns
a tool error naming the reason and attaches nothing. A rejected skill
attachment is dropped and the skill output gains
`[attachment not sent: <path> (<reason>)]`. Files are sent as they are,
without a content scan. If an upload still fails in chat, a short
`Couldn't send: <names>` notice names the files left unsent.

### on_failure

Agent-wide job-failure policy, also used by nightly rollover. Missing
settings default to `{"alert_after": 1, "remind_every_hours": 24}`.
Both values must be non-negative integers; booleans, floats and strings
are errors (`ConfigError`).

`alert_after` is the number of consecutive failed runs before the first
alert. `0` silences failure alerts, reminders and recovery messages.
After the first alert, `remind_every_hours` sets the minimum hours between
messages, with reminders emitted only on a later failed run. `0` disables
reminders. A success after an alerted streak reports recovery and the
number of failed runs; an unalerted streak ends silently.

Each job in `workspace/config/jobs.json` can override either setting with
its own `on_failure` object, beside `deliver`. Each missing key inherits
the agent default. Rollover always uses the agent default. Failure counts,
first-failure time and last-alert time persist across restarts. Messages
reach the heartbeat as `source: cron` triggers, subject to its enabled
setting and active hours. Missed-fire and rejected-job alerts are separate.

### models

A map of named slots. `main` is required; `faff setup provider`
creates `main`, `cheap` and `vision` and leaves every other slot as it
is. Add any other slot you like and name it from a cron job's `model`
field or a `routing` entry; `faff doctor` goes red on a route or job
that names a slot not in this map.

| Field | Default | Description |
|---|---|---|
| `provider` | required | Provider name (`openrouter`, `ollama-local`, ...) |
| `model` | required | Model identifier |
| `base_url` | required | API endpoint |
| `api_key_env` | `""` | Env var holding the key; empty for keyless local endpoints |
| `module` | `""` | Dotted path to a custom `Provider` class in `extensions/` |
| `timeout` | `120` | Request timeout, seconds |
| `retries` | `2` | Retries after the first try; non-negative integer, booleans refused. `0` tries once before moving to the next model |
| `max_retry_wait` | `120` | Maximum requested wait in seconds; positive integer, booleans refused. A wait at or below this cap is waited in full before each retry; a longer wait moves to the next model immediately. Each fallback entry has its own cap |
| `allow_insecure` | `false` | Permit `http://` to a non-local host |
| `context_window` | `128000` | Tokens. The startup budget for the system prompt, tool definitions and style reminder is two thirds of `compaction.threshold` times this window (50% of the window at the default). Overflow refuses to start with a breakdown; `--allow-overflow` overrides with a warning. `faff setup provider` reads the window from the provider where it can and asks otherwise; `faff doctor` warns when the conversation slot is running on the default or disagrees with what the provider reports |
| `reminder_role` | `"user"` | Where SOUL.md's `## Reminder` goes. `user` works on every model, but the model reads the line as part of the user's message, before tool calls and results in a tool round. `system` marks it as an instruction and always puts it last, but a provider or chat template that rejects a system message after the first fails the whole request. Only `user` and `system` are valid; fallback entries have their own setting |

### routing

Task to slot. Missing entries take the defaults shown above. Several
tasks can share a slot.

| Task | Used for |
|---|---|
| `conversation` | Normal turns |
| `compaction` | Summarising the context; the request is chunked to this model's window, so a small model here still works |
| `heartbeat` | Agent turns triggered by the heartbeat watchdog |
| `cron_default` | Cron jobs without a `model` override; fallback route for heartbeat |
| `image_understanding` | Any turn that carries an image, including a cron job's `agent` turn with its own `model` override |
| `memory` | Rollover: settling each day's daily logs, people, projects and MEMORY.md overnight |

Heartbeat model selection: the job's `model`, then `routing.heartbeat`,
then `routing.cron_default`. The wizard sets the job's `model` to `cheap`,
so changing `routing.heartbeat` alone does not change that job's model.
Change or remove its `model` override in `workspace/config/jobs.json`.

### fallback_models

Array of slot-shaped objects tried in order when the primary fails.
Applies to every request, whichever route chose the primary.

Per request: each model gets up to `1 + retries` tries, using its own
`retries` setting (default `2`, giving 3 tries). Between tries, backoff
starts at 1s and doubles, capped at 30s. A `Retry-After` header overrides
backoff before every retry: seconds or an HTTP date give the requested
wait, with a past date giving zero. Invalid headers use ordinary backoff.
A wait at or below that model's `max_retry_wait` (default `120` seconds)
is waited in full; a longer wait ends that model's tries immediately and
moves to the next fallback, or fails the request if none remains.
Rate limits (429), server errors (500, 502, 503), timeouts and connection
errors retry. Auth errors (401/403) and a refused connection skip
straight to the fallbacks without retrying. Any other HTTP error (a 404
for an unknown model, a 400 the provider rejects) fails the request at
once, with no fallback: it would fail the same way anywhere. Each
fallback gets `1 + retries` tries using that entry's setting. When
everything is exhausted the request fails.

### heartbeat

| Field | Default | Description |
|---|---|---|
| `enabled` | `true` | `false` skips every heartbeat tick |
| `active_hours` | `[9, 22]` | `[start, end)` hours in your timezone when it may message you; `[22, 7]` wraps past midnight |
| `ack_max_chars` | `300` | A cron response shorter than this that looks like "on it" is re-prompted once |

The schedule itself is the heartbeat job's cron expression in
`workspace/config/jobs.json`; there is no interval here. The wizard sets a five-minute
schedule. Each active tick runs the watchdog; only a trigger starts
an agent turn and calls a model.

### compaction

| Field | Default | Description |
|---|---|---|
| `threshold` | `0.75` | Fraction of `context_window` the whole request may reach before compaction. The provider's count includes the system prompt, history, tool definitions, images and style reminder; without it, the estimate counts the system prompt plus history |
| `protect_last_n` | `20` | Most recent messages kept verbatim (minimum 1) |
| `hard_message_limit` | `400` | Uncompacted message count that triggers compaction regardless of tokens |

### daily_note

| Field | Default | Description |
|---|---|---|
| `every_turns` | `10` | New user turns before daily-note capture becomes due |
| `every_minutes` | `60` | Elapsed minutes before daily-note capture becomes due |

Both are positive integers. After each reply, capture is due when either
`every_turns` new user turns have accumulated or `every_minutes` have
elapsed since the last capture, whichever comes first. Before the first
capture, elapsed time is measured from the first pending user message.
At least one new user message is required; idle sessions make no calls.
See [Daily note](architecture.md#daily-note) for model selection and
persistence.

### memory

| Field | Default | Description |
|---|---|---|
| `rollover_at` | `"04:00"` | When the nightly rollover runs: local time in `timezone`, zero-padded 24-hour `HH:MM` |
| `retain_days` | `7` | Days to keep retired sessions, compacted messages and memory backups; `0` never deletes them |
| `limits` | See below | Agent write limits and nightly size checks; only `MEMORY.md`, `WORLD.md`, `NOW.md` and `CORE.md` are accepted |
| `limits.<file>.max_lines` | See below | Maximum non-blank lines, not counting `<!-- -->` comments |
| `limits.<file>.max_line_chars` | See below | Maximum characters in any of those lines |
| `warn_every_days` | `1` | Minimum local calendar days between size warnings for each of the four files; `0` disables these warnings |
| `daily_log_kb` | `10` | Daily-log size allowance in KB (1 KB = 1,024 bytes), used in rollover's prompt and size alert |
| `list_cleanup_days` | `30` | Remove MEMORY.md Active projects and Key people list lines only when every referenced person/project file is missing or older than this many days; `0` disables cleanup |
| `closed_issue_days` | `90` | Remove closed issues older than this many days; `0` never removes them |

| File | `max_lines` | `max_line_chars` |
|---|---|---|
| `MEMORY.md` | `50` | `150` |
| `WORLD.md` | `30` | `120` |
| `NOW.md` | `10` | `160` |
| `CORE.md` | `30` | `150` |

Every key is optional. A partial file entry keeps the other limit's default;
omitted files keep both defaults. `limits` and each file entry must be JSON
objects. An unknown file name is a `ConfigError`. Line limits and
`daily_log_kb` must be positive integers; day settings must be non-negative
integers. Booleans and other types are rejected with the offending key named.

Each existing file is checked independently, including NOW.md and CORE.md
without WORLD.md. A count equal to its limit is allowed. Excess produces a
heartbeat alert in lines and characters, or KB for a daily log; size checks
never trim a file. The agent's `file_write` and `file_edit` also refuse a
change that takes one of these files over its limits, or further over;
rollover's writes are exempt. See
[Identity files and memory](operating.md#identity-files-and-memory).

### embedding

One server for memory-search's chunk and query embeddings, outside the
agent's file tools. Written by `faff setup embeddings`; see
[Embeddings](installation.md#embeddings-optional). Plain HTTP is allowed
only for the local hosts listed under [Base URL rules](#base-url-rules).
When absent, memory-search uses keyword search only.

| Field | Default | Description |
|---|---|---|
| `endpoint` | required | Full embedding URL, including the API path |
| `model` | required | Embedding model identifier |
| `format` | required | `ollama` (`/api/embed` response) or `openai` (OpenAI-compatible embeddings response) |
| `api_key_env` | `""` | Environment variable holding a Bearer API key; omit for a keyless server. If named but unset or empty, no embedding call is made |

**Indexed memory content is sent to `endpoint`, as are search queries.**
Use a local endpoint unless you deliberately choose to send that memory
to a remote provider.

### channels

Map of channel name to:

| Field | Default | Description |
|---|---|---|
| `enabled` | `false` | Must be a JSON boolean; the string `"false"` is an error, not a disabled channel |
| `allowed_users` | `[]` | Sender ids that get replies. Empty means nobody |
| `group_policy` | `"mention"` | `mention`, `open` or `dm_only`; honoured by Discord |
| `module` | `""` | Only for custom channels; `telegram` and `discord` resolve by name |

### tools

Permission per tool: `always`, `ask` or `never`. Tools you leave out
keep the defaults below; a tool the runtime does not know is ignored.
The agent is offered, and its system prompt lists, only the tools it
can use where it runs. `never` tools are never offered. In Telegram,
Discord and `faff chat`, `ask` sends an approval request and ends the
turn. Reply `/approve` to run the stored call and continue, or `/decline`
to discard it. A Discord room with `group_policy: "mention"` needs the
bot mentioned on `/approve` and `/decline`, like any other message.
There is one waiting request per conversation, saved across restarts
with no timeout. Direct conversations share their request across all
three interfaces; a group answers its own. Rollover's session retirement,
`/new` and `/clear` end the request. Approval checks current permissions,
the blocklist and the state of workspace files named by a shell command
against the request. `/retry` is refused until the request is answered.

Cron agent jobs and the heartbeat cannot request approval. Their `ask`
tools are not offered, except `shell_exec` when `shell_preapproved` has
patterns: it is offered limited to those commands, and the prompt names
them. Rollover cannot request approval either.

`shell_preapproved` inside the same block is a list of glob patterns
(`fnmatch` against the whole command) that `shell_exec` runs without
asking. After sanitisation, a command containing any of `;`, `&`, `|`,
a backtick, `$(`, `>`, `<`, or a newline never matches a pre-approval
pattern and needs approval. The hardline blocklist still applies first
and cannot be overridden.

<!-- Keep defaults aligned with DEFAULT_TOOL_PERMISSIONS in src/faffmonkey/config.py and the tools table in docs/architecture.md. -->

| Tool | Default |
|---|---|
| `file_read`, `file_list`, `file_write`, `file_edit` | `always` |
| `image_view` | `always` |
| `file_send` | `always` |
| `file_search`, `file_copy`, `file_move`, `file_delete`, `archive_extract` | `always` |
| `web_search`, `web_fetch` | `always` |
| `skill_invoke` | `always` |
| `shell_exec` | `ask` |

### search

`provider` (`brave`), `api_key_env`, optional `module`. Written by
`faff setup search`. Absent means the `web_search` tool errors with
"not configured".

### voice

| Field | Default |
|---|---|
| `transcriber`, `transcriber_module`, `transcriber_model` | `""`, `""`, `"whisper-1"` |
| `synthesiser`, `synthesiser_module`, `synthesiser_model`, `synthesiser_voice` | `""`, `""`, `"tts-1"`, `"alloy"` |
| `api_key_env` | `""` |
| `base_url` | `"https://api.openai.com/v1"` |
| `allow_insecure` | `false` |

Written by `faff setup voice`. Either side can be configured alone.
An empty or absent `api_key_env` sends no key (no `Authorization` header),
for servers that need none. A named variable with no value in the runtime
environment is a startup error.

`allow_insecure: true` permits a plain `http://` base URL to any host,
including another Compose service or a LAN machine. When absent or
`false`, HTTP is allowed only for `localhost`, `127.0.0.1`, `::1` and
`host.docker.internal`. String values are rejected; use a JSON boolean.

## Data root

All runtime data lives under `$FAFF_HOME` (default `~/.faffmonkey`):
`workspace/`, `state/`, `extensions/`, `backups/` and
`requirements.extra.txt`. Set `FAFF_HOME` in the shell or in the `.env`
file next to `docker-compose.yml` to relocate it. Both compose and the
host-side `./bin/faff` read that file, so every setup wizard writes to
the same data root the container mounts; the shell wins if both are set.
Use an absolute path: a relative one resolves against the checkout,
which puts the data where a deploy can delete it. Inside the container
the image pins `FAFF_HOME=/app`, where compose mounts the host's data
root.

Running several agents on one machine means one checkout and one data
root per agent, each checkout's `.env` naming its own `FAFF_HOME`.

## state/.env

Secrets only. The runtime reads keys from its environment, never from
the file; it is compose that turns the file into the container's
environment (see below). Skill scripts and shell commands
inherit that environment, every key included; see
[Security model](architecture.md#security-model). Env var names must match
`[A-Z][A-Z0-9_]*_(API_KEY|TOKEN|SECRET)`: `OPENROUTER_API_KEY`,
`TELEGRAM_BOT_TOKEN`, `BRAVE_API_KEY`. A configured `api_key_env` that
is not set at startup is a config error, not a runtime surprise. A
`faff` command run on the host outside compose does not see the file
either; the setup wizards ask for a key unless `state/.env` gives it a
value, and write it there. `faff skill install` counts a skill's required
var as set only when `state/.env` or `state/commands.json` supplies a
non-empty value. A var set only in the shell does not count for installation.

`state/.env` is separate from the `.env` next to `docker-compose.yml`,
which only holds `FAFF_UID`, `FAFF_GID` and `FAFF_HOME`.

Compose injects the file as the container's environment at creation time.
After changing `state/.env`, run `docker compose up -d` to apply the
updated environment. `docker compose restart` does not apply environment
changes.

## Provider setup

```bash
docker compose exec faffmonkey faff setup provider
```

The first setup, before the agent has ever started, uses
`docker compose run --rm faffmonkey faff setup provider` as shown in
[installation.md](installation.md).

1. Lists the presets in `contrib/providers/openai-compatible/` plus
   "Custom OpenAI-compatible".
2. For a preset, fills in the base URL. For custom, asks for the base
   URL and the API key env var name (pasting the key itself here is
   caught and asked again).
3. Asks for the API key (hidden input) unless `state/.env` already gives
   that variable a value. Skipped for keyless presets such as local
   Ollama. The key is written to `state/.env` only after the connection
   test in step 5 passes.
4. Asks for the model. For local Ollama it lists the models at the
   preset's base URL, using native `/api/tags` with the `/v1` suffix removed.
5. Sends a one-word test request to `{base_url}/chat/completions`.
6. Asks whether `cheap` and `vision` should use the same model; if
   not, asks for each.
7. Reads each model's context window from the provider: the `/models`
   list for OpenRouter, Venice and most OpenAI-compatible servers,
   then Ollama's native `/api/ps` and `/api/show`. Where nothing
   reports one it asks, showing `128000` as the default so the number
   is a choice rather than a silent fallback. A local Ollama reports
   the window the model was loaded with, which is the server's
   `num_ctx` rather than the trained length; the connection test in
   step 5 is what loads it.
8. Writes the `models` block.

### Bundled presets

| Key | Base URL | Default model | Key env |
|---|---|---|---|
| `ollama-local` | `http://host.docker.internal:11434/v1` | `llama3` | none |
| `ollama-cloud` | `https://ollama.com/v1` | `kimi-k3:cloud` | `OLLAMA_API_KEY` |
| `openrouter` | `https://openrouter.ai/api/v1` | `google/gemini-3.6-flash` | `OPENROUTER_API_KEY` |
| `venice` | `https://api.venice.ai/api/v1` | `qwen-3-8-27b` | `VENICE_API_KEY` |

A preset may also carry `cheap_model`: setup offers it as the default for
the cheap slot instead of asking whether to reuse the main model
(`ollama-cloud` suggests `kimi-k2.6:cloud` alongside `kimi-k3:cloud`).

### Local Ollama

Ollama runs on the host. The container reaches it as
`host.docker.internal`, mapped to the host gateway by Compose. Several
agents on one box can use the same Ollama server.

Ollama listens on `127.0.0.1:11434` by default, which the container cannot
reach. On Linux, bind it to the Docker bridge address. Find that address
on the host:

```bash
ip -4 addr show docker0
```

It is usually `172.17.0.1`. Run `sudo systemctl edit ollama.service` to
create a drop-in at `/etc/systemd/system/ollama.service.d/override.conf`:

```ini
[Unit]
After=docker.service

[Service]
Environment="OLLAMA_HOST=172.17.0.1:11434"
```

Use your bridge address if it differs, then reload and restart:

```bash
sudo systemctl daemon-reload
sudo systemctl restart ollama.service
```

Do not use `0.0.0.0`: Ollama has no authentication, and binding every
interface exposes it to the network.

A host firewall that drops incoming traffic, such as ufw's default,
also needs a rule allowing Docker's networks to reach that address:

```bash
sudo ufw allow from 172.16.0.0/12 to 172.17.0.1 port 11434 proto tcp
```

Substitute your bridge address and Docker subnets if they differ. The
host's `ollama` command needs the listen address too:

```bash
OLLAMA_HOST=172.17.0.1:11434 ollama pull <model>
```

For local Ollama embeddings, run `faff setup embeddings` after these
steps; see [Embeddings](installation.md#embeddings-optional).

### Adding a preset

Any endpoint that speaks the OpenAI chat-completions API is a JSON
file in `contrib/providers/openai-compatible/`:

```json
{
  "name": "My Provider",
  "provider_key": "my-provider",
  "base_url": "https://api.example.com/v1",
  "api_key_env": "MY_PROVIDER_API_KEY",
  "default_model": "some-model",
  "notes": "Sign up at example.com"
}
```

It appears in the wizard on the next run; `provider_key` becomes the
slot's `provider`.

### A provider that is not OpenAI-compatible

Write a class satisfying `Provider` (`src/faffmonkey/seams/provider.py`),
put it in `extensions/`, and set the slot's `module`:

```json
{
  "models": {
    "main": {
      "provider": "my-custom",
      "model": "the-model",
      "base_url": "https://api.example.com",
      "api_key_env": "MY_CUSTOM_API_KEY",
      "module": "extensions.my_provider.MyProvider"
    }
  }
}
```

The class is constructed with `base_url`, `api_key` and `timeout`, plus
`allow_insecure` if its constructor declares it. See
[extensions.md](extensions.md).

### Base URL rules

`https://` or `http://`, no embedded credentials. `http://` is only
accepted for `localhost`, `127.0.0.1`, `::1` and
`host.docker.internal` unless the slot sets `allow_insecure: true`.

## Switching models at runtime

`/model` in any session shows the slots and routing. `/model <slot>
<model>` changes the model name within that slot's existing provider
and base URL; `/model <slot> <provider> <model>` moves the slot to
another provider, taking connection details from a slot already on it
or from the contrib preset (the preset's API key env var must already
be in the environment). Either form asks the provider for the new
model's context window the same way setup does and writes the whole
change to `config.json`, so it survives a restart; when the provider
does not report a window the old value is kept and the reply says so.
`/status` shows the window in play and the compaction threshold. New
slots are edits to the file.
