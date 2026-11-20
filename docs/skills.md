# Skills

## What a skill is

A skill is a directory in `workspace/skills/` containing a `SKILL.md` file with YAML frontmatter and an optional `scripts/` directory. The agent sees skill names and descriptions in every system prompt and decides when to invoke them. Scripts run as subprocesses, not in the agent's process.

Directory structure:

```
workspace/skills/<name>/
  SKILL.md              Required. Frontmatter + instructions.
  scripts/              Optional. Python scripts, one per action.
  references/           Optional. Docs loaded on demand via file_read.
  assets/               Optional. Templates and data files.

workspace/skills-data/<name>/
                        Persistent data (indexes, queues, caches).
                        Created automatically on first invocation.
```

Skills can be used in three ways:

- **The agent decides to.** `skill_invoke` is the tool the agent calls; you never type it. Saying "remind me on Friday" or "what's the weather" is enough.
- **You run it directly** with `/skill <name> [action] [args]` in Telegram, Discord or `faff chat`, without a model call. A run sends the files its script attaches with the reply.
- **Cron** runs a skill's `run.py` on a schedule with `session: "none"`. `run.py` is the skill's unattended entry point: it takes no arguments, keeps its settings and state in `SKILL_DATA`, and prints either `NO_REPLY` or a message. With `deliver: announce` the message goes straight to the channel and `NO_REPLY` sends nothing, so a skill can watch something (a threshold, a change, a due reminder) at zero token cost. Empty output is recorded as a failed run, so print `NO_REPLY` rather than nothing. The contrib `reminders` skill is the worked example.

With `skill_invoke`, omitting the action returns `SKILL.md` without the
opening frontmatter block recognised by `parse_frontmatter`, unwrapped as
instructions. A file without that block is returned whole. `/skill <name>`
shows the operator the whole file, including frontmatter. Supplying an
action runs its matching script in `scripts/` and returns stdout and stderr.

## Built-in skills

These ship in `templates/workspace/skills/`. See [Installation](#installation)
for installation and update rules.

| Skill | Actions | Description |
|-------|---------|-------------|
| **carry-over** | add, list, get, done, clear | Shared to-do list across sessions. Pending follow-ups appear in context until marked done or cleared, ordered by priority (urgent, normal, curious, simmering) and age. |
| **document-search** | index, search, read | Full-text search (FTS5) over `workspace/documents/` and `workspace/shared/`, subfolders included (md, txt, csv, xlsx, pdf). Results use workspace paths; search and read update the index. Read returns indexed document text in parts, starting at the beginning or a result's location. |
| **cron-manager** | list, add, update, remove, disable, enable, history, status | Schedule, list, and manage recurring tasks and one-shot reminders. CRUD operations on `workspace/config/jobs.json`. Use `status` first to inspect recent runs across all jobs, heartbeat activity and model slots. |
| **heartbeat** | run, poke | The heartbeat's watchdog: health checks, then every trigger sensors dropped in `skills-data/heartbeat/triggers.d/` and the latest line of every `workspace/readings/*.jsonl`, written to `triggers.json`. The scheduler wakes the agent (an agent turn with tools) only when there is a trigger. `poke` drops a trigger by hand. |
| **memory-search** | index, search | Search `memory/`, including `memory/issues.md`, and `MEMORY.md` by default. FTS5 keyword search, optional vector semantic search, or hybrid (RRF merge). Index is incremental (SHA-256 content hashing), refreshed before every search and by the runtime after daily notes and rollover writes. |
| **morning-routine** | prepare, stamp | Daily startup: read carry-over, check preconscious buffer, gather overnight cron data, compose a greeting. Triggered by cron, not invoked directly. |
| **preconscious** | add, read, run, drop_lowest | Track what should be top-of-mind for the next few days. Scored buffer of max 5 items with Currency (freshness) and Importance scores. Items decay daily and fade naturally. |
| **skill-writer** | init_skill, quick_validate, package_skill | Create new skills from templates. Scaffolds directory structure, validates frontmatter, and packages skills for distribution. Issues in `memory/issues.md` seen at least three times can seed automation proposals, using the issue and its conversations. |

## Installation

Built-in skills are installed by `faff init` and kept current by `faff update`.

`faff init` and `faff update` record provenance for each installed built-in in `workspace/skills/.origin.json` (source path plus a content hash of what was installed), the same mechanism `faff skill install` uses for contrib skills. On each run, `faff update` reconciles built-ins against the templates:

- **Missing**: installed, with provenance recorded.
- **Unmodified since install, template changed**: replaced with the new template version. Your copy is byte-identical to what shipped, so this is always safe.
- **Modified locally**: left unchanged. If the template has also changed, update prints a warning.
- **No provenance**: adopted silently if identical to the current template, otherwise flagged as unverifiable and left alone.

```bash
faff update
```

To reset any built-in skill to its template version, delete its directory
from `workspace/skills/` and run `faff update`. This discards your local edits.

## Contrib skills

Optional skills live in `contrib/skills/`. None are installed by default; install the ones you want, one at a time, from the host's terminal:

```bash
docker compose exec faffmonkey faff skill list             # installed and available
docker compose exec faffmonkey faff skill install weather
```

| Skill | What it does | Needs |
|---|---|---|
| **weather** | Current weather and 5-day forecast (OpenWeatherMap); reads your location from `config/location.json` | `OPENWEATHERMAP_API_KEY` |
| **aqi** | Air quality by station, with per-pollutant breakdown | `AQICN_API_KEY` |
| **calendar** | Read-only view of ICS files and subscription URLs (Google, Outlook, Proton export) | |
| **reminders** | Natural-language one-shot and recurring reminders, delivered via cron | |
| **currency** | Currency conversion on ECB daily rates | |
| **timezone** | Multi-timezone conversion with DST handling | |
| **unit-converter** | Offline unit conversion, including cooking measures | |
| **digest-engine** | Multi-topic RSS/Atom digests with duplicate tracking across runs | |
| **github-deps** | Watch GitHub repos for new releases via their Atom feeds | |
| **word-daily** | One vocabulary word a day with spaced repetition, any language pair | |
| **weekly-state-of-me** | Weekly self-reflection over memory and issues, with optional images | |
| **dreaming** | Dreams in quiet hours from recent memory, written to `memory/dreams/`, with optional images | |
| **selfie** | Images of the character edited from reference photos, for chat and dream images that show the character | An image skill for `IMAGE_EDIT_CMD` |
| **openrouter-image-simple** | Generate, edit and analyse images via OpenRouter | `OPENROUTER_API_KEY` |
| **venice-ai-media** | Generate, edit and upscale images, image-to-video, via Venice AI | `VENICE_API_KEY` |

If a skill needs an API key, add it to `state/.env`, then run
`docker compose up -d` to apply the updated environment.
`docker compose restart` does not apply environment changes.

Install copies the directory to `workspace/skills/<name>/` and records provenance in `workspace/skills/.origin.json` with a directory content hash. Skills are live on creation and `workspace/` is a volume, so the installed skill needs no rebuild or restart. Contrib skills are stdlib-only; nothing is added to `requirements.extra.txt`.

The copy comes from wherever `faff` is running. Inside the container that is `/app/contrib`, a snapshot of the checkout taken when the image was last built; a `git pull` does not change it. So after pulling a contrib fix, either rebuild before installing, or install from the host, which reads the checkout directly:

```bash
docker compose build
docker compose up -d
docker compose exec faffmonkey faff skill install word-daily
# or, without a rebuild:
./bin/faff skill install word-daily
```

Rules: install refuses to overwrite a same-named skill that did not come from contrib; re-running on an unmodified install updates it; a locally modified install needs `--force`. `faff update` reports stale or modified contrib installs alongside stale extensions, but it compares against the same contrib it would install from, so inside a container built before the fix it reports the old install as current.

Each contrib skill ships two documents. `SKILL.md` contains runtime
instructions for the agent. `HUMAN.md` contains setup, API-key,
configuration and maintenance instructions for the operator. They are
separate so loading the skill's runtime instructions does not also load
its setup guide.

Installation reports declared dependencies and prints the
`## After installation` section of `HUMAN.md`, when present. Put concise
required setup, optional automation and suggested requests to the agent
in that section; keep detailed instructions in subsequent sections.

Installing makes the skill available subject to its dependencies; it does not create cron jobs or configure skill settings. Follow the printed steps yourself or ask the agent to help, using cron-manager for jobs. Required scheduling (such as reminder delivery and weekly reflections) is distinguished from optional automation (such as weather monitoring). The checklist does not inspect existing jobs or settings, so on reinstall check what is already configured before creating anything.

Read `HUMAN.md` for the full setup instructions. If an installed skill is
missing from the catalog, check [Load-time gating](#load-time-gating).

## Skill data directories

Each skill gets a persistent data directory at `workspace/skills-data/<name>/`. This directory is created automatically on first invocation by `skills.invoke()`. Single-consumer configuration (a skill's own repos, digests, calendars, aliases) lives here too; `workspace/config/` is reserved for cross-skill files the agent also treats as knowledge (`location.json`) and the restricted `jobs.json`.

The data directory is passed to scripts via the `SKILL_DATA` environment variable. Skills use it for indexes, queues, caches, config, and any state that should persist across invocations.

Observations of the world do not go there. A skill that measures something (a sensor: the contrib `aqi` and `weather` skills) appends one JSON line per run to `workspace/readings/<source>.jsonl` (`at`, `summary`, `data`; latest last; about seven days kept) and, when its rule fires, drops a trigger file in `skills-data/heartbeat/triggers.d/` for the heartbeat to wake the agent with. The skill's own state (threshold, last alerted, last condition) stays in its data directory. The heartbeat skill's SKILL.md gives both formats.

Examples:

| Skill | Data directory contents |
|-------|------------------------|
| carry-over | `queue.json` |
| heartbeat | `config.json`, `triggers.json`, `reported.json`, `triggers.d/` (the trigger tray sensors write into) |
| memory-search | `index.sqlite`, `config.json` |
| preconscious | `buffer.json` |

## Environment variables passed to scripts

Scripts run as a subprocess with the full parent environment. That includes every key in `state/.env`. Scripts also receive any `state/commands.json` entries (the command seam) and three additional variables:

| Variable | Value | Description |
|----------|-------|-------------|
| `WORKSPACE` | Absolute path to `workspace/` | The agent's working directory |
| `SKILL_DATA` | Absolute path to `workspace/skills-data/<name>/` | Persistent data for this skill |
| `TZ` | Timezone string (e.g. `Europe/London`) | User's configured timezone |

The working directory is set to `workspace/`.

Scripts are always invoked as `python3 <script> [args...]`. The runtime looks for a file matching the action name in `scripts/`, first without extension, then with `.py`.

### Timeout

Default: 600 seconds, which is also the maximum and matches the agent loop's inactivity timeout. A skill can declare a lower budget via the `timeout` frontmatter field; values above 600 are clamped.

## Load-time gating

The `metadata` frontmatter field supports a `requires` block for declaring dependencies:

```yaml
metadata: '{"faffmonkey":{"requires":{"bins":["python3"],"env":["OPENROUTER_API_KEY"]}}}'
```

Fields:

- `bins`: executables that must be available on `PATH`
- `env`: environment variables that must be set

At bootstrap, skills with missing required executables or environment
variables are omitted from the catalog shown to the agent. Check the log
for `skill <name> not offered: missing ...` if an installed skill does
not appear.

This filters discovery, not execution. A direct `/skill` or `skill_invoke`
call can still attempt an action by name; the action may fail if its
requirements are missing.

## SKILL.md frontmatter

| Field | Required | Description |
|-------|----------|-------------|
| `name` | Yes | Lowercase kebab-case, max 64 characters. Must match directory name. |
| `description` | Yes | 1-1024 characters. Appears in the system prompt. Front-load the capability and include trigger phrases such as "Use when..." so the agent can decide when to invoke. |
| `actions` | No | Comma-separated list of available script actions. |
| `timeout` | No | Script timeout in seconds (default and max 600). |
| `metadata` | No | Single-line JSON. Used for `requires` declarations. |

Cover when to use the skill, what its actions do, arguments and flags,
examples, and limitations. Choose headings that suit the skill; simple
skills can combine these topics.

## Creating a skill

### Using skill-writer

Ask the agent to write one, or run the scaffolder yourself from any chat:

```
/skill skill-writer init_skill my-skill
/skill skill-writer init_skill my-skill --resources scripts,references
```

This creates the directory structure and templates for `SKILL.md` and
`HUMAN.md`. Fill in runtime instructions in `SKILL.md`, and setup,
configuration and maintenance notes in `HUMAN.md`.

After editing, validate:

```
/skill skill-writer quick_validate my-skill
```

Checks: name format (kebab-case, no consecutive hyphens, max 64 chars),
description length (at most 1024 chars) and absence of angle brackets,
and no unexpected frontmatter keys. Warns if a non-empty description
lacks trigger language.

### Manually

Create the directory and SKILL.md:

```
workspace/skills/my-skill/
  SKILL.md
  scripts/
    my-action.py
```

Frontmatter:

```yaml
---
name: my-skill
description: One line describing when the agent should use this skill.
actions: my-action
---
```

Scripts receive action arguments as `sys.argv[1:]`. Read `WORKSPACE` and `SKILL_DATA` from environment variables. Write persistent state to `SKILL_DATA`. Print output to stdout. Exit 0 on success, non-zero on error.

To attach a file to the response, print its path after the `MEDIA_PREFIX` the runtime sets for the run:

```python
print(f"{os.environ.get('MEDIA_PREFIX', 'MEDIA:')} {path}")
```

`MEDIA_PREFIX` is new for every run, so text your script prints from a file or the web cannot attach anything: a line without this run's value, a plain `MEDIA:` one included, is ordinary text. Attaching works for `skill_invoke` and `/skill`, even when the script exits non-zero, and the line is left out of the reply text.

### Packaging for distribution

```
/skill skill-writer package_skill my-skill
```

Creates a `.skill` zip file. Validates the skill first, then bundles all files while skipping symlinks, `.git`, `__pycache__`, and `node_modules`. Rejects files that resolve outside the skill root.

By default, saves to `workspace/shared/<name>.skill`, creating `shared/` if missing. Give an output directory after the skill name to save elsewhere:

```
/skill skill-writer package_skill my-skill /path/to/output
```

## Removing a skill

Delete the skill directory from `workspace/skills/`:

```bash
rm -rf workspace/skills/my-skill
```

Optionally remove its data:

```bash
rm -rf workspace/skills-data/my-skill
```

For built-in skills, deleting the directory means `faff update` will re-copy the template version on next run. There is no clean way to opt out of a built-in: an empty directory in its place stops the re-copy, but `faff update` then reports it as "no provenance and differs from the template" on every run.
