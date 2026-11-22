# Configuration

Runtime settings in `state/config.json`, secrets in `state/.env`, and
the provider setup that writes them. All paths are in the data root.

After editing `state/config.json`, run `docker compose restart`. After
editing `state/.env`, run `docker compose up -d`: `restart` does not
reload it.

Startup refuses a bad config with one line: a value of the wrong type,
an `api_key_env` name that breaks the rule under
[state/.env](#stateenv), or plain HTTP to a non-local host. A list or
string where an object belongs (`"heartbeat": []`) can give a Python
traceback instead. An unknown top-level key is only a warning at
startup, but the setup wizards refuse to save until you remove it.
`docker compose run --rm faffmonkey faff doctor` checks the whole file.

## Provider setup

The first time, before the agent has started:

```bash
docker compose run --rm faffmonkey faff setup provider
```

Once it is running, `docker compose exec faffmonkey faff setup provider`.
If Ollama runs on this machine, make it reachable first
([Local Ollama](#local-ollama)).

1. Lists the presets in `contrib/providers/openai-compatible/` plus
   "Custom OpenAI-compatible".
2. For a preset, fills in the base URL. For custom, asks for the base
   URL and the API key's variable name.
3. Asks for the API key (hidden) unless `state/.env` already gives that
   variable a value, or the preset needs no key. The key is saved only
   after the test in step 5 passes.
4. Asks for the model. For local Ollama it lists the models Ollama has.
5. Sends a one-word test request.
6. Asks whether `cheap` and `vision` use the same model; if not, asks
   for each.
7. Reads each model's context window from the provider. Where nothing
   reports one it asks: `128000` is the default shown for the first,
   and the number you typed last for any after it. A local Ollama
   reports the window the model was loaded with (the server's
   `num_ctx`), not the trained length.
8. Writes the `main`, `cheap` and `vision` slots, leaving any other
   slot alone.

Then `docker compose up -d` if it saved a new key, otherwise
`docker compose restart`.

### Bundled presets

| Key | Base URL | Default model | Key env |
|---|---|---|---|
| `ollama-local` | `http://host.docker.internal:11434/v1` | `llama3` | none |
| `ollama-cloud` | `https://ollama.com/v1` | `kimi-k3:cloud` | `OLLAMA_API_KEY` |
| `openrouter` | `https://openrouter.ai/api/v1` | `google/gemini-3.6-flash` | `OPENROUTER_API_KEY` |
| `venice` | `https://api.venice.ai/api/v1` | `qwen-3-8-27b` | `VENICE_API_KEY` |

A preset may also carry `cheap_model`, offered as the default for the
cheap slot (`ollama-cloud` suggests `kimi-k2.6:cloud`).

### Local Ollama

The container reaches the host as `host.docker.internal`, so Ollama must
listen on an address the container reaches. Never use `0.0.0.0`: Ollama
has no authentication, and every interface exposes it to the network.
Several agents on one machine can share one Ollama.

Ollama's default `127.0.0.1:11434` is out of the container's reach;
bind it to the Docker bridge address. For example, with Ollama as a
systemd service, the default `docker0` bridge and ufw. Find the bridge
address, usually `172.17.0.1`:

```bash
ip -4 addr show docker0
```

Run `sudo systemctl edit ollama.service` and add, with your bridge
address:

```ini
[Unit]
After=docker.service

[Service]
Environment="OLLAMA_HOST=172.17.0.1:11434"
```

```bash
sudo systemctl daemon-reload
sudo systemctl restart ollama.service
sudo ufw allow from 172.16.0.0/12 to 172.17.0.1 port 11434 proto tcp
```

The ufw rule lets Docker's networks through a firewall that drops
incoming traffic; substitute your bridge address and Docker subnets.
The host's `ollama` command needs the address too:

```bash
OLLAMA_HOST=172.17.0.1:11434 ollama pull <model>
```

To check the container reaches it (`200` means it does):

```bash
docker compose run --rm faffmonkey python3 -c "import urllib.request; print(urllib.request.urlopen('http://host.docker.internal:11434/api/tags').status)"
```

### Adding a preset

Any endpoint that speaks the OpenAI chat-completions API can be a JSON
file in the checkout's `contrib/providers/openai-compatible/`:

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

The container's wizard and `/model` read the presets built into the
image, so run `docker compose build` and `docker compose up -d` before
the new preset appears there. `provider_key` becomes the slot's
`provider`.

### A provider that is not OpenAI-compatible

Write a class satisfying `Provider`
([Writing your own](extensions.md#writing-your-own)), put it in
`$FAFF_HOME/extensions/`, and set the slot's `module`:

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
`allow_insecure` and `max_image_mib` if its constructor declares them.

## Switching models at runtime

`/model` in any session shows the slots and routing. `/model <slot>
<model>` changes the model within that slot's provider and base URL;
`/model <slot> <provider> <model>` moves the slot to another provider,
taking connection details from a slot already on it or from the preset
(whose key variable must already be in `state/.env`). Either form asks
the provider for the new model's context window, keeping the old value
when none is reported, and writes the change to `state/config.json`.
`/status` shows the window in play and the compaction threshold. New
slots are edits to the file.

## state/config.json

The values below are the defaults, except `timezone`, `models`,
`embedding`, `channels` and `search`, which show one install's choices.
Missing keys take their defaults.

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
      "WORLD.md": { "max_lines": 50, "max_line_chars": 150 },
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

IANA name. Every cron schedule, `at` time, active-hours window, skill
script and time faffmonkey shows you uses it. `faff init` detects it
and asks. A `TZ=` line in `state/.env` does not change it, and
`workspace/config/location.json` changes what location-aware skills
report, not when jobs run.

### log_level

Minimum level for `faff run`'s log: `DEBUG`, `INFO` (default),
`WARNING` or `ERROR`. Each line has the time, level and source.
`WARNING` hides INFO lines, including the one logged for each message
from a sender not in `allowed_users`. Telegram's request log stays at
`WARNING` even at `DEBUG`. Other commands ignore it and show only
warnings and errors.

### gap_marker_minutes

When you write after at least this many minutes, the model sees how
long it has been before your message: `[4 hours later] I'm back`. The
gap runs from the previous message, yours or the agent's, and the
marker is never stored. Default `30`; `0` turns it off.

### max_image_mib

Largest image sent to a model, in MiB, for chat images and `image_view`.
Default `10`. Anthropic models take 5 MB per image. A larger chat image
reaches the model as `[image unavailable: <path>]`; `image_view` returns
an error naming the limit.

### max_attachment_mib

Largest file attached to a reply, from a skill or `file_send`, in MiB.
Default `20`; raise it to suit your channel's upload limit. A file that
is over it, missing, not a regular file or outside the workspace is not
sent: `file_send` returns an error naming the reason, and a skill's
output gains `[attachment not sent: <path> (<reason>)]`. Files are sent
as they are, without a content scan. An upload that still fails in chat
gets a `Couldn't send: <names>` message.

### on_failure

When failed jobs and nightly rollover raise an alert.

| Field | Default | Description |
|---|---|---|
| `alert_after` | `1` | Consecutive failed runs before the first alert. `0` silences failure alerts, reminders and recovery messages |
| `remind_every_hours` | `24` | Minimum hours between a job's messages while it keeps failing; `0` sends no reminders |

A success after an alert reports the recovery. A job in
`workspace/config/jobs.json` can override either field with its own
`on_failure` object; rollover always uses these. Alerts come through
the heartbeat: outside active hours they wait for the next active tick,
and with the heartbeat disabled they wait until it is enabled. Alerts
for missed fires and rejected jobs are not governed by these settings.

### models

Named slots. `main` is required. Add any slot you like and name it from
a cron job's `model` or a `routing` entry; `faff doctor` goes red on a
name that is not a slot.

| Field | Default | Description |
|---|---|---|
| `provider` | required | A name for the provider: the preset key the wizard wrote, or your own. `base_url` and `module` decide how it is called |
| `model` | required | Model identifier |
| `base_url` | required | API endpoint: `https://`, or `http://` only for `localhost`, `127.0.0.1`, `::1` and `host.docker.internal`; no credentials in it |
| `api_key_env` | `""` | Variable in `state/.env` holding the key; empty for a keyless local server |
| `module` | `""` | A custom `Provider` class in `extensions/` |
| `timeout` | `120` | Request timeout, seconds |
| `retries` | `2` | Retries after the first try; `0` moves to the next model after one failure |
| `max_retry_wait` | `120` | Longest wait in seconds a rate-limited service may ask for; a longer one moves to the next model at once |
| `allow_insecure` | `false` | Allow `http://` to any host |
| `context_window` | `128000` | Tokens. At startup, the system prompt, tool definitions and SOUL.md's `## Reminder` together must fit in two thirds of `compaction.threshold` of this (50% at the default); otherwise faff refuses to start and lists each part. `faff doctor` warns when the conversation slot is on the default or differs from what the provider reports |
| `reminder_role` | `"user"` | How SOUL.md's `## Reminder` is sent. `user` adds it to your latest message and works on every model. `system` sends it as a final system message, read as an instruction, but a provider or chat template that rejects a system message after the first fails the whole request |

To start despite the startup check,
`docker compose run --rm faffmonkey faff chat --allow-overflow` skips
it for one chat. For the agent compose starts, put this in
`docker-compose.override.yml` and run `docker compose up -d`:

```yaml
services:
  faffmonkey:
    command: ["faff", "run", "--allow-overflow"]
```

### routing

Which slot each task uses. Missing entries take the defaults above.
Several tasks can share a slot.

| Task | Used for |
|---|---|
| `conversation` | Normal turns |
| `compaction` | Summarising the context, chunked to this model's window so a small model works; also tried first for daily-note capture |
| `heartbeat` | Agent turns the heartbeat starts |
| `cron_default` | Cron jobs without a `model` |
| `image_understanding` | Any turn that carries an image, and `image_view` |
| `memory` | Nightly rollover |

The heartbeat uses its job's `model`, else `routing.heartbeat`. The
wizard sets that job's `model` to `cheap`, so to change the heartbeat's
model, change or remove the `model` on the heartbeat job in
`workspace/config/jobs.json`.

### fallback_models

Slot-shaped objects tried in order when a request's model fails, for
chat, cron, rollover and `image_view` requests. Daily-note capture and
compaction do not use them.

Each model gets `1 + retries` tries. Between tries the wait starts at 1
second and doubles, up to 30. A rate limit (429) that says how long to
wait is waited out if that is within `max_retry_wait`; a longer wait
moves to the next model. Rate limits, server errors (500, 502, 503),
timeouts and connection errors retry. Auth errors (401, 403) and a
refused connection go straight to the next model. Any other HTTP error,
such as a 404 for an unknown model, fails the request with no fallback.

### heartbeat

| Field | Default | Description |
|---|---|---|
| `enabled` | `true` | `false` skips every heartbeat tick |
| `active_hours` | `[9, 22]` | `[start, end)` hours when it may message you; `[22, 7]` wraps past midnight |
| `ack_max_chars` | `300` | A scheduled job's reply shorter than this that looks like "on it" is asked once for the actual answer; applies to every cron job, heartbeat included |

The schedule is the heartbeat job's in `workspace/config/jobs.json`;
the wizard sets every five minutes. Each active tick runs the
heartbeat's check script, which calls no model. An agent turn, and a
model call, happens only when a trigger is waiting: a failed job, a
sensor reading over its threshold, or something the check script
found.

### compaction

| Field | Default | Description |
|---|---|---|
| `threshold` | `0.75` | Fraction of `context_window` the whole request may reach before compaction. It uses the provider's count for the last request, which includes tool definitions, images and SOUL.md's `## Reminder`; without one, an estimate of the system prompt and history |
| `protect_last_n` | `20` | Most recent messages kept as they are (minimum 1) |
| `hard_message_limit` | `400` | Uncompacted message count that triggers compaction regardless of tokens |

### daily_note

Daily-note capture: a model notes the conversation since the last note
in today's log in `workspace/memory/daily/`, following
`state/memory-rules.md`, on the `compaction` route, then
`conversation`.

| Field | Default | Description |
|---|---|---|
| `every_turns` | `10` | New user turns before capture is due |
| `every_minutes` | `60` | Minutes since the last capture before it is due |

Capture runs after a reply, when either is reached. An idle
conversation makes no calls.

### memory

| Field | Default | Description |
|---|---|---|
| `rollover_at` | `"04:00"` | When nightly rollover runs, `HH:MM` in `timezone` |
| `retain_days` | `7` | Days to keep retired sessions, compacted messages and memory backups; `0` keeps them |
| `limits` | below | Line limits for `MEMORY.md`, `WORLD.md`, `NOW.md` and `CORE.md`; no other file is accepted |
| `limits.<file>.max_lines` | below | Most non-blank lines, not counting `<!-- -->` comments |
| `limits.<file>.max_line_chars` | below | Most characters in any of those lines |
| `warn_every_days` | `1` | Fewest days between size warnings for each file; `0` turns them off |
| `daily_log_kb` | `10` | The size in KB rollover asks for when it rewrites each day's log; above it, the heartbeat warns |
| `list_cleanup_days` | `30` | Rollover removes a MEMORY.md `## Active projects` or `## Key people` line once every file it names is missing or untouched this long; `0` turns it off |
| `closed_issue_days` | `90` | Days before a closed line in `workspace/memory/issues.md` is removed; `0` keeps them |

| File | `max_lines` | `max_line_chars` |
|---|---|---|
| `MEMORY.md` | `50` | `150` |
| `WORLD.md` | `50` | `150` |
| `NOW.md` | `10` | `160` |
| `CORE.md` | `30` | `150` |

A file entry that sets one limit keeps the other's default. A file at
its limit is allowed. Over it, the heartbeat warns; nothing is trimmed.
The agent's `file_write` and `file_edit` refuse a change that takes one
of these files over its limits, or further over; rollover's own edits
are not limited. See
[Identity files and memory](operating.md#identity-files-and-memory).

### embedding

The server memory-search uses to find passages by meaning. It is set
here, in `state/`, so the agent cannot change where memory is sent.
Written by `faff setup embeddings`
([Embeddings](installation.md#embeddings-optional)), which refuses plain
HTTP to a non-local host; an edit by hand is not checked. Absent means
keyword search only.

| Field | Default | Description |
|---|---|---|
| `endpoint` | required | Full embedding URL, including the API path |
| `model` | required | Embedding model |
| `format` | required | `ollama` or `openai`, the response format |
| `api_key_env` | `""` | Variable in `state/.env` holding a Bearer key; omit for a keyless server. Named but unset or empty, no embedding call is made |

**Indexed memory and search queries are sent to `endpoint`.** Use a
local server unless you mean to send your memory to a remote provider.

### channels

Channel name to settings. The bot token is in `state/.env`:
`TELEGRAM_BOT_TOKEN` or `DISCORD_BOT_TOKEN`.

| Field | Default | Description |
|---|---|---|
| `enabled` | `false` | A JSON boolean; the string `"false"` is an error |
| `allowed_users` | `[]` | The people the agent answers. It cannot tell them apart: it is not told who sent a message, any of them can answer another's approval request, and scheduled messages go to whichever of them last sent a direct message. Empty means nobody |
| `group_policy` | `"mention"` | Discord only: in a server, `mention` answers when @mentioned, `open` answers every message from an allowed user, `dm_only` never answers. Telegram has no such setting ([Channels](operating.md#channels)) |
| `module` | `""` | Only for a custom channel; `telegram` and `discord` need none |

### tools

Permission per tool: `always`, `ask` or `never`. A tool left out keeps
its default; a name that is not a tool is ignored.

| Tool | Default |
|---|---|
| `file_read`, `file_list`, `file_write`, `file_edit` | `always` |
| `image_view`, `file_send` | `always` |
| `file_search`, `file_copy`, `file_move`, `file_delete`, `archive_extract` | `always` |
| `web_search`, `web_fetch` | `always` |
| `skill_invoke` | `always` |
| `shell_exec` | `ask` |

What each narrows:

- The file tools reach only the workspace, never `state/`.
- `web_fetch` refuses private network addresses; shell commands and
  skill scripts do not.
- `shell_exec` at `never` stops the agent's shell commands, but the
  agent can still write a script into a skill and run it with
  `skill_invoke`.
- `skill_invoke` at `never` turns off every skill, but the heartbeat's
  check script, `session: "none"` jobs, memory-search's index refresh
  and `/skill` run whatever these say, and the agent can edit their
  scripts. No setting stops the agent running code of its own; the
  container is the boundary.

`never` tools are not offered to the agent. In Telegram, Discord and
`faff chat`, an `ask` tool sends an approval request and ends the turn;
reply `/approve` or `/decline`. One request waits per conversation,
with no timeout. `/approve` is refused if the permission, the blocklist
or a workspace file the command names has changed since the request.
In a Discord server with `group_policy: "mention"`, mention the bot in
the reply.

Cron agent jobs, the heartbeat and rollover cannot ask. Their `ask`
tools are not offered, except `shell_exec` limited to
`shell_preapproved`, when it has patterns.

`shell_preapproved` is a list of glob patterns, each matched against
the whole command, that `shell_exec` runs without asking. A command
containing `;`, `&`, `|`, a backtick, `$(`, `>`, `<` or a newline never
matches. The blocklist applies first and cannot be overridden. The full
list of what the agent can reach is the
[Security model](architecture.md#security-model).

### search

`provider` (`brave`), `api_key_env`, optional `module`. Written by
`faff setup search`. Absent, the `web_search` tool reports "not
configured".

### voice

| Field | Default |
|---|---|
| `transcriber`, `transcriber_module`, `transcriber_model` | `""`, `""`, `"whisper-1"` |
| `synthesiser`, `synthesiser_module`, `synthesiser_model`, `synthesiser_voice` | `""`, `""`, `"tts-1"`, `"alloy"` |
| `api_key_env` | `""` |
| `base_url` | `"https://api.openai.com/v1"` |
| `allow_insecure` | `false` |

Written by `faff setup voice`. `"transcriber": "openai"` turns on
transcription and `"synthesiser": "openai"` synthesis; either works
alone. An empty `api_key_env` sends no key. `allow_insecure: true`
allows plain `http://` to any host, such as another compose service or
a LAN machine; otherwise only the local hosts listed under `base_url`
in [models](#models).

## Data root

All runtime data lives under `$FAFF_HOME` (default `~/.faffmonkey`):
`workspace/`, `state/`, `extensions/`, `backups/` and
`requirements.extra.txt` ([which copy to edit](extensions.md#writing-your-own)).
Set `FAFF_HOME` in the `.env` next to `docker-compose.yml` to move it;
compose and `./bin/faff` both read it there, and the shell wins if both
are set. Use an absolute path: a relative one in that `.env` resolves
against the checkout, and one in the shell against the current
directory.

## state/.env

Secrets only. Compose turns the file into the container's environment
when the container is created, so the runtime, skill scripts and shell
commands all see every key in it
([Security model](architecture.md#security-model)).

A variable named in an `api_key_env` must match
`[A-Z][A-Z0-9_]*_(API_KEY|TOKEN|SECRET)`, such as `OPENROUTER_API_KEY`
or `BRAVE_API_KEY`. An unset one is a startup error for model slots,
fallbacks, search and voice; for `embedding` it only stops embedding.

A `faff` command on the host does not see the file as its environment.
The provider, search, voice and embeddings wizards ask for a key unless
`state/.env` already gives it a value, and save it there; the Telegram
and Discord wizards always ask for the bot token. `faff skill install`
counts a skill's required variable as set only when `state/.env` or
`state/commands.json` gives it a value, never from the shell.

The `.env` next to `docker-compose.yml` is a different file, holding
`FAFF_UID`, `FAFF_GID` and `FAFF_HOME`.
