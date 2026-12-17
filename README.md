# faffmonkey

[![License: AGPL-3.0](https://img.shields.io/badge/License-AGPL--3.0-blue.svg)](LICENSE)

A minimal, self-hosted personal AI agent. One agent, stdlib-only
Python 3.14+ core, any OpenAI-compatible LLM, Docker-required
deployment. Talks to you on Telegram, Discord or the terminal,
remembers across sessions, and runs cron jobs. Its heartbeat
checks every five minutes by default and calls the model only when
triggered.

Extensions add channels, search, voice, or a provider that is not
OpenAI-compatible. Skills add what the agent can do: instructions,
often with scripts.

## Status

A personal project, maintained for my own use. It is published so it can
be cloned, read, and forked, not as a supported product: there is no
roadmap, and issues and pull requests may go unanswered.

## Quickstart

To use another data root, set `FAFF_HOME=/absolute/path` in the
checkout's `.env` and create the four directories there.

```bash
git clone https://github.com/faffweasel/faffmonkey.git
cd faffmonkey
echo "FAFF_UID=$(id -u)" >> .env
echo "FAFF_GID=$(id -g)" >> .env
mkdir -p ~/.faffmonkey/{workspace,state,extensions,backups}
docker compose build
docker compose run --rm faffmonkey faff init
docker compose run --rm faffmonkey faff setup provider
```

Terminal only:

```bash
docker compose up -d
docker compose exec faffmonkey faff chat
```

With a Telegram or Discord bot:

```bash
./bin/faff setup telegram   # or discord; runs on the host
docker compose build        # the image installs the channel's dependency
docker compose up -d
docker compose exec faffmonkey faff doctor
```

Then message your bot; scheduled messages go to that chat.

The checkout is only code. `faff init` creates `workspace/` (the
agent's world) and `state/` (config, secrets, sessions) under the data
root: `$FAFF_HOME`, default `~/.faffmonkey`. Delete or re-clone the
checkout freely, keeping your `.env` and `docker-compose.override.yml`,
and run `./bin/faff update` before building after a re-clone.

Code the agent runs can read every key in `state/.env` and change its
state and backups: the container is the boundary, so use keys you can
revoke ([security model](docs/architecture.md#security-model)).

## Docs

| | |
|---|---|
| [docs/installation.md](docs/installation.md) | From clone to first message |
| [docs/operating.md](docs/operating.md) | Running it, talking to it, cron and heartbeat, upgrading, backups |
| [docs/configuration.md](docs/configuration.md) | `state/config.json` key by key, providers and model routing |
| [docs/extensions.md](docs/extensions.md) | The channel, search and voice wizards, updating extensions, writing your own |
| [docs/skills.md](docs/skills.md) | Built-in and contrib skills, writing a skill |
| [docs/characters.md](docs/characters.md) | Sample personas and building a character agent |
| [docs/architecture.md](docs/architecture.md) | How it works and why, the security model |

[AGENTS.md](AGENTS.md) covers working on the code: stack, code rules and file layout.

## Troubleshooting

Paths are in the data root.

- **"No config found"**: `docker compose run --rm faffmonkey faff init`
- **"No LLM provider configured"**: `docker compose run --rm faffmonkey faff setup provider`
- **"env var not set"**, or a skill saying its key is not configured: fix the key in `state/.env`, then `docker compose up -d` (`restart` does not apply it)
- **Bootstrap exceeds context budget**: trim workspace files, or raise `context_window` for the conversation model's slot (default `models.main`) in `state/config.json`
- **Tool call denied**: check `tools` in `state/config.json`. `shell_exec` asks first; answer `/approve` or `/decline`. Scheduled work cannot ask.
- **Cron jobs not firing**: `docker compose exec faffmonkey faff cron list` for the id, then `docker compose exec faffmonkey faff cron history <id>`
- **"preflight failed"**: the model's `base_url` did not answer; in the container, `localhost` is the container ([Local Ollama](docs/configuration.md#local-ollama))
- **Container keeps restarting**: no channel is configured, every channel failed, or a channel stopped. `docker compose logs --tail=30 faffmonkey` says which.

## License

[AGPL-3.0-only](LICENSE)
