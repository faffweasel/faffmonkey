# Installation

Getting from a clone to a running agent. Everything after that
(running, upgrading, backups, cron, heartbeat) is in
[operating.md](operating.md).

## Docker deployment

### Prerequisites

- Docker with BuildKit
- Docker Compose
- Python 3.14+ on the host, for the commands these docs run with
  `./bin/faff` (extension setup, update, update-extension, restore,
  skill install)

Clone the repository anywhere (`git clone https://github.com/faffweasel/faffmonkey.git`).
The checkout is only code: your data lives in the data root, `$FAFF_HOME`
(default `~/.faffmonkey`), which `faff init` populates.

### File ownership

The container runs as uid 1000, not root, so everything it writes to
the data root is owned by uid 1000 on the host. If your user is not
1000:1000, set `FAFF_UID` and `FAFF_GID` for every compose command,
either in the shell or, from the checkout, in the `.env` file next to
`docker-compose.yml`:

```bash
echo "FAFF_UID=$(id -u)" >> .env
echo "FAFF_GID=$(id -g)" >> .env
```

That file holds `FAFF_UID`, `FAFF_GID` and `FAFF_HOME`, is read by
compose and by `./bin/faff`, and is separate from `state/.env`. Files
you add to the data root as that user stay writable by the agent.

If an earlier run left root-owned files behind, repair them once with
`sudo chown -R $(id -u):$(id -g) ~/.faffmonkey`, or your `FAFF_HOME`.

### Build and initialise

To use another data root, set `FAFF_HOME=/absolute/path` in the
checkout's `.env` and use that path in place of `~/.faffmonkey` below.
A relative path resolves against the checkout, which is exactly where
data must not live.

Create the four data-root directories yourself. They are bind mounts,
and Docker creates a missing one as root, which the container cannot
write to.

If your LLM is Ollama on this machine, make it reachable from the
container before `faff setup provider`: it must listen on an address
the container reaches, never `0.0.0.0`
([Local Ollama](configuration.md#local-ollama)).

```bash
mkdir -p ~/.faffmonkey/{workspace,state,extensions,backups}
docker compose build
docker compose run --rm faffmonkey faff init
docker compose run --rm faffmonkey faff setup provider
```

`faff init` asks for the timezone (detected and confirmed; in the
container detection fails, so type a city or zone name), the
heartbeat's active hours (the window in which it may message you),
your name, the agent's name, its role, one thing the agent should
remember about you, and your city and country. Enter skips every other
question. A skipped name or memory answer leaves a placeholder to edit
later; a skipped role is written as "personal assistant". City and
country are asked only when `workspace/config/location.json` is
missing; skipping the city writes no location file, and skipping the
country leaves it out.

Re-running init offers the configured values as defaults and asks only
for identity files that are missing. It keeps every existing file,
except that built-in skills you have not changed are updated,
`state/config.json` gets the timezone and active hours you answer, and
an unreadable `config.json` is kept as `config.json.corrupt` and
replaced.

`faff setup provider` walks through LLM provider configuration and
writes the `main`, `cheap` and `vision` model slots
([Provider setup](configuration.md#provider-setup)).

### Terminal only

```bash
docker compose run --rm faffmonkey faff chat
```

The same agent and conversation as the channels, in your terminal.
Cron, the heartbeat and nightly rollover run only under `faff run`,
which needs a channel.

### Channels

`faff run` needs at least one channel. The wizards run on the host:
they install the extension into the data root's `extensions/`, which
the container mounts read-only, and refuse when run inside it.

```bash
./bin/faff setup telegram   # Telegram
./bin/faff setup discord    # Discord
docker compose build        # rebuild so the image installs the dependency
```

Each wizard walks through creating the bot, validates its token, asks
for your user id and configures access ([Telegram](extensions.md#telegram),
[Discord](extensions.md#discord)). It also adds any missing default
jobs (heartbeat, morning and preconscious-decay); see
[Cron](operating.md#cron).

### Web search (optional)

```bash
./bin/faff setup search
```

Enables the `web_search` tool via Brave Search; needs a Brave API key
(brave.com/search/api). No rebuild; if the agent is already running,
`docker compose up -d` applies it.

### Voice (optional)

```bash
./bin/faff setup voice
```

Voice notes on Telegram and Discord are transcribed before the agent
sees them, and replies to voice notes are spoken back, up to their
first 4,096 characters. Uses an OpenAI-compatible API (Whisper-style
transcription, TTS-style synthesis). OpenAI needs an API key; servers
that require no key can be used by leaving the key name blank. No rebuild;
if the agent is already running, `docker compose up -d` applies it.

### Embeddings (optional)

With embeddings, memory-search (the built-in skill the agent searches
its memory with) finds passages by meaning as well as by keyword. Run
setup in the container, where memory-search reaches the embedding
server from:

```bash
docker compose run --rm faffmonkey faff setup embeddings
```

Once the agent is running, use
`docker compose exec faffmonkey faff setup embeddings` instead. For
local Ollama, make it reachable as for the provider
([Local Ollama](configuration.md#local-ollama)) and pull an embedding
model, such as `nomic-embed-text`.

The wizard offers local Ollama, another OpenAI-compatible embeddings
server, or Off. It tests one embedding before saving anything, then
embeds your existing memory. If that stops at a failed call, the
vectors made so far stay, and memory-search fills in the rest each time
it refreshes its index (after daily notes, rollover and every search).
Changing the model replaces the old vectors. Off removes only the
`embedding` block from `state/config.json`.

If setup saved a new key, run `docker compose up -d` so the running agent
receives it. `docker compose restart` does not apply environment changes.

### Start and verify

```bash
docker compose up -d
docker compose exec faffmonkey faff doctor
```

`faff doctor` checks the install, prints a hint for the next step, and
exits non-zero if any check is red.

If the container keeps restarting, `faff run` is exiting because no
channel is configured or every channel failed to start; `docker compose
logs --tail=30 faffmonkey` shows the reason. For more, run
`docker compose stop faffmonkey`, then
`docker compose run --rm faffmonkey faff doctor`, fix the problem,
and run `docker compose up -d`.

Send the bot a message. From here, [operating.md](operating.md).

### Several agents on one machine

Each agent has its own checkout, data root and bot. For another agent,
clone into a directory with a different name (compose names the
container, image and network after it), and in that checkout's `.env`:

```bash
echo "FAFF_HOME=/absolute/path/to/agent2" >> .env
echo "FAFF_UID=$(id -u)" >> .env   # if your user is not 1000:1000
echo "FAFF_GID=$(id -g)" >> .env
```

Then, from that checkout, follow [Build and initialise](#build-and-initialise)
with that path, [Channels](#channels) with a new bot, and
[Start and verify](#start-and-verify).

Leave `FAFF_HOME` unset in your shell: an exported `FAFF_HOME`
overrides every checkout's `.env`. Run every command for an agent from
its own checkout. Each container then sees only its own data root, and
each `./bin/faff` writes only to it.

## Local development

Running without Docker is supported for local development. Run all
commands below from the checkout. First, create the project's Python
environment and run the automated tests:

```bash
python3.14 -m venv .venv
.venv/bin/python -m pip install pytest
.venv/bin/pytest tests/ -v --tb=short
```

The automated tests use their own temporary data. To try the agent
manually, create a separate data directory and set `FAFF_HOME` to it.
This example uses `~/faff-dev`; choose another name if that directory
already contains data. Keep the checkout as your working directory:

```bash
mkdir ~/faff-dev
export FAFF_HOME="$HOME/faff-dev"
.venv/bin/python bin/faff init
.venv/bin/python bin/faff setup provider
```

For Ollama on this machine, choose "Custom OpenAI-compatible" with the
base URL `http://localhost:11434/v1` and a blank key name: the
`ollama-local` preset's `host.docker.internal` is how a container
reaches the host.

There is no container here, so shell_exec and skill scripts run on
your machine as you. Host commands read API keys from their
environment, not `state/.env`, so load it before starting chat:

```bash
set -a; . "$FAFF_HOME/state/.env"; set +a
.venv/bin/python bin/faff chat
```

Keep `FAFF_HOME` set throughout the test. Remove the disposable data
directory when finished.

## What `faff init` creates

All paths are in the data root.

```
workspace/              The agent's world
workspace/memory/       Memory files
workspace/memory/daily/ Daily logs (YYYY-MM-DD.md)
workspace/skills/       Skills (SKILL.md per skill)
workspace/skills-data/  Persistent skill state
workspace/shared/       File exchange with you
workspace/shared/inbox/ Inbound media from channels
workspace/config/       Agent-facing config (jobs.json)
workspace/documents/    Files the agent writes for you, and files you give it; searchable
workspace/tmp/          Scratch space
state/                  Runtime config and secrets
state/backups/          Memory file backups from nightly rollover
extensions/             Extension modules
backups/                Snapshots from faff backup, faff update and restore
```

| File | Source | Content |
|---|---|---|
| `workspace/SOUL.md` | template | Values, personality, boundaries |
| `workspace/IDENTITY.md` | template | Name and role as `Label: value` lines; optional fields in a comment; longer content under its own `##` heading |
| `workspace/USER.md` | template | Your name as a `Label: value` line; optional facts in a comment; longer topics under their own `##` headings |
| `workspace/AGENTS.md` | template | Working rules: output style, tool use, memory, its own files |
| `workspace/HEARTBEAT.md` | template | How to weigh what wakes the heartbeat, and when to stay quiet |
| `workspace/skills/*` | template | Built-in skills |
| `workspace/MEMORY.md` | template | Index skeleton (key facts, projects, people); the memory question's answer goes under key facts |
| `workspace/memory/issues.md` | rollover | Issues and recurrence counts, created on the first issue; changes reported through the heartbeat |
| `workspace/config/jobs.json` | generated | `[]`; the first channel wizard adds the heartbeat, morning and preconscious-decay jobs |
| `state/config.json` | generated | Defaults with your timezone and active hours |
| `state/.env` | generated | API key template |
| `state/commands.json` | generated | `{}`; commands skills run, such as `IMAGE_GEN_CMD`, passed to skill scripts as environment variables; not for secrets, keys go in `state/.env` |
| `state/memory-rules.md` | template | What memory keeps, for rollover and capture |
| `state/summary-rules.md` | template | What a conversation summary keeps, and its sections |
| `extensions/.origin.json` | generated | `{}` |
| `requirements.extra.txt` | generated | Empty; extension pip dependencies, which the wizards copy into the checkout for `docker compose build` |
