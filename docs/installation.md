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
the `workspace/` and `state/` bind mounts is owned by uid 1000 on the
host. If your user is not 1000:1000, set `FAFF_UID` and `FAFF_GID` for
every compose command, either in the shell or in a `.env` file next to
`docker-compose.yml` (that file holds `FAFF_UID`, `FAFF_GID` and
`FAFF_HOME`, is read by compose and by `./bin/faff`, and is separate
from `state/.env`):

```bash
echo "FAFF_UID=$(id -u)" >> .env
echo "FAFF_GID=$(id -g)" >> .env
```

Create the data-root directories before the first compose command (the
`mkdir -p` in the quickstart), so compose never has to create them as
root. If an older run already left root-owned files behind, repair them
once with `sudo chown -R $(id -u):$(id -g) ~/.faffmonkey`.

### Build and initialise

Configure file ownership as described above before running these commands.
Create the data-root directories yourself so Docker does not create
them as root.

To use another data root, set `FAFF_HOME=/absolute/path` in the checkout's
`.env` before running these commands. Replace `~/.faffmonkey` in the
directory-creation command with that path. All four are bind mounts;
one you have not created is created by Docker as root and the container
cannot write to it. Both compose and `./bin/faff` read the file. A
relative path resolves against the checkout, which is exactly where
data must not live.

```bash
mkdir -p ~/.faffmonkey/{workspace,state,extensions,backups}
docker compose build
docker compose run --rm faffmonkey faff init
docker compose run --rm faffmonkey faff setup provider
```

### Several agents on one machine

One checkout and one data root per agent. Clone into directories with
different names (compose names the container, image and network after
the directory), give each checkout's `.env` its own absolute
`FAFF_HOME`, and run every command for that agent from its own
checkout. Nothing is shared: each container sees only its own four
mounts, and each `./bin/faff` writes only to its own data root.

`faff init` asks a short setup: timezone (detected and confirmed),
the heartbeat's active hours (the window in which it may
message you), your name, the agent's name, its role, one thing the
agent should remember about you, and your city and country. The city and
country questions are asked only when `workspace/config/location.json`
is missing. Enter skips them; skipping the city writes no location file,
and skipping the country leaves it out. Every question can be skipped with
Enter except the timezone when detection fails, as in the container:
you must type a city or zone name. Skipped identity answers leave template placeholders to
edit later. Re-running init offers the
configured values as defaults and never touches identity files that
already exist.

`faff setup provider` walks through LLM provider configuration and
writes the `main`, `cheap` and `vision` model slots. See
[configuration.md](configuration.md) for what it writes and how to
change it.

### Channels

`faff run` needs at least one channel. The wizards run on the host, not
in the container: they copy the extension module into
`$FAFF_HOME/extensions/` (which the container mounts read-only) and add
its pip dependency to `$FAFF_HOME/requirements.extra.txt`, mirroring it
into the checkout for `docker compose build` to pick up. Run inside the container they detect the read-only
mount and refuse with this guidance.

```bash
./bin/faff setup telegram   # Telegram
./bin/faff setup discord    # Discord
docker compose build        # rebuild so the image installs the dependency
```

Each wizard walks through creating the bot, validates its token, asks
for your user id and configures access. It also adds any missing default
jobs; see [Cron](operating.md#cron) for their schedules and behaviour.
Discord replies in guild channels are visible to everyone in the channel.
See [Extensions](extensions.md) for the wizard steps.

### Web search (optional)

```bash
./bin/faff setup search
```

Enables the `web_search` tool via Brave Search; needs a Brave API key
(brave.com/search/api) but no extra pip packages.

After setup, run `docker compose up -d` to reload
the agent with the updated configuration and API key. No rebuild is needed.

### Voice (optional)

```bash
./bin/faff setup voice
```

Voice notes on Telegram and Discord are transcribed before the agent
sees them, and replies to voice notes are spoken back. Uses an
OpenAI-compatible API (Whisper-style transcription, TTS-style
synthesis); needs an API key but no extra pip packages.

After setup, run `docker compose up -d` to reload
the agent with the updated configuration and API key. No rebuild is needed.

### Embeddings (optional)

Run setup in the container, where memory-search reaches the embedding
server from:

```bash
docker compose exec faffmonkey faff setup embeddings
```

Before the first start, use
`docker compose run --rm faffmonkey faff setup embeddings` instead.
For local Ollama, first follow [Local Ollama](configuration.md#local-ollama)
to make the host server reachable from the container and pull an embedding
model, such as `nomic-embed-text`.

The wizard offers local Ollama, another OpenAI-compatible embeddings
server, or Off. It tests one embedding before saving any settings or key,
then updates the memory index and fills all missing vectors with progress.
There is no total time budget for this fill. It stops at the first failed
call; completed vectors stay saved and later refreshes fill the rest.
Changing the model replaces the old vectors. If memory-search is absent
from the workspace, setup saves the settings and skips the fill.

If setup saved a new key, run `docker compose up -d` so the running agent
receives it. `docker compose restart` does not apply environment changes.
Off removes only the `embedding` block from `state/config.json`.

### Start and verify

```bash
docker compose up -d
docker compose exec faffmonkey faff doctor
```

`faff doctor` checks: directory structure, config validity, provider
configuration (local endpoints are contacted, remote hosts are only
validated, not called), the conversation model's context window against
what the provider reports, channel module loading, extension integrity,
`state/commands.json` validity, heartbeat config and job, bootstrap
files (SOUL.md, IDENTITY.md, USER.md, AGENTS.md), skills, database
schema version, cron jobs the scheduler would reject, and timezone. It
prints a next-step hint based on what is missing and exits non-zero if
any check is red.

It also repairs a `schema_version` table left without a row by an
interrupted first run.

If the container keeps restarting, `faff run` is exiting because no
channel is configured or every channel failed to start; `docker compose
logs --tail=30 faffmonkey` shows the reason. For more, run
`docker compose stop faffmonkey`, then
`docker compose run --rm faffmonkey faff doctor`, fix the problem,
and run `docker compose up -d`.

Send the bot a message. From here, [operating.md](operating.md).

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

Host commands read API keys from their environment, not `state/.env`.
Before starting chat, securely supply the variables required by your
provider; see [Configuration](configuration.md#stateenv).

There is no container here, so shell_exec and skill scripts run on
your machine as you.

```bash
.venv/bin/python bin/faff chat
```

`faff chat` is an interactive terminal session with the same agent
loop and workspace as the channels. Type `/help` for commands, Ctrl+C
to exit.

Keep `FAFF_HOME` set throughout the test. Remove the disposable data
directory when finished.

## What `faff init` creates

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
state/                  Runtime config and secrets (0700)
state/backups/          Memory file backups from nightly rollover (0700)
extensions/             Extension modules (0700)
backups/                Snapshots from faff backup, faff update and restore (0700)
```

| File | Source | Content |
|---|---|---|
| `workspace/SOUL.md` | template | Values, personality, boundaries |
| `workspace/IDENTITY.md` | template | Name and role as `Label: value` lines; optional fields in a comment; longer content under its own `##` heading |
| `workspace/USER.md` | template | Your name as a `Label: value` line; optional facts in a comment; longer topics under their own `##` headings |
| `workspace/AGENTS.md` | template | Working rules: output style, tool use, memory, its own files |
| `workspace/HEARTBEAT.md` | template | What the heartbeat watches for |
| `workspace/skills/*` | template | Built-in skills |
| `workspace/MEMORY.md` | template | Index skeleton (key facts, projects, people); the memory question's answer goes under key facts |
| `workspace/memory/issues.md` | rollover | Issues and recurrence counts, created on the first issue; changes reported through the heartbeat |
| `workspace/config/jobs.json` | generated | `[]`; the first channel wizard adds the heartbeat, morning and preconscious-decay jobs |
| `state/config.json` | generated | Defaults with your timezone and active hours |
| `state/.env` | generated | API key template (0600) |
| `state/commands.json` | generated | `{}`, the command seam between skills; not for secrets, keys go in `state/.env` |
| `state/memory-rules.md` | template | What memory keeps, for rollover and capture |
| `extensions/.origin.json` | generated | `{}` |
| `requirements.extra.txt` | generated | Empty, for extension pip dependencies |

Template files are only copied if the destination does not exist.
Existing files are never overwritten. All paths in the table are
relative to the data root (`$FAFF_HOME`, default `~/.faffmonkey`),
except the `requirements.extra.txt` build mirror the checkout keeps.
