# Skills

## What a skill is

A skill is a directory in `workspace/skills/` holding a `SKILL.md` (frontmatter, then instructions for the agent) and usually a `scripts/` directory. The agent sees each skill's name and description in its system prompt and decides when to use one. Scripts run as subprocesses, not in the agent's process.

On the host, `workspace/` is under the data root: `~/.faffmonkey/workspace/` by default, or `$FAFF_HOME/workspace/`. Every `workspace/` path on this page is there.

Skills can be used in three ways:

- **The agent decides to.** It calls the `skill_invoke` tool; you never type it. Saying "remind me on Friday" or "what's the weather" is enough.
- **You run it directly** with `/skill <name> [action] [args]` in Telegram, Discord or `faff chat`, without a model call. The reply carries any files the script attaches.
- **Cron** runs a skill's `run.py` on a schedule with `session: "none"`, no model call. See [Scheduling a script](#scheduling-a-script).

A call without an action returns the skill's instructions: `skill_invoke` gives the agent `SKILL.md` without its frontmatter, and `/skill <name>` shows you the whole file. A call with an action runs the matching script in `scripts/` and returns its output, then its stderr, then `[exit code: N]` if it failed.

## Built-in skills

These ship in `templates/workspace/skills/` and are installed by `faff init`.

| Skill | Actions | Description |
|-------|---------|-------------|
| **carry-over** | add, list, get, done, clear | Shared to-do list across sessions. Pending follow-ups appear in context until marked done or cleared, ordered by priority (urgent, normal, curious, simmering) and age. |
| **document-search** | index, search, read | Full-text search (FTS5) over `workspace/documents/` and `workspace/shared/`, subfolders included (md, txt, csv, xlsx, pdf). Results use workspace paths; search and read update the index. Read returns indexed document text in parts, starting at the beginning or a result's location. |
| **cron-manager** | list, add, update, remove, disable, enable, history, status | Schedule, list and manage recurring tasks and one-shot reminders in `workspace/config/jobs.json`. `status` shows recent runs across all jobs, heartbeat activity and model slots. |
| **heartbeat** | run | Wakes the agent when a sensor or a job has something for it ([Heartbeat](operating.md#heartbeat), [Sensor skills](#sensor-skills)). |
| **memory-search** | index, search | Search `memory/`, including `memory/issues.md`, and `MEMORY.md`. FTS5 keyword search, plus search by meaning once embeddings are set up ([Embeddings](installation.md#embeddings-optional)). The index is refreshed before every search. |
| **morning-routine** | prepare, stamp | Daily startup: read carry-over, check the preconscious buffer, gather overnight cron output, compose a greeting. Run by the `morning` job (07:05) that `faff init` creates. |
| **preconscious** | add, read, run, drop_lowest | What should be top-of-mind for the next few days: at most five items scored for freshness and importance, decaying daily. |
| **skill-writer** | init_skill, quick_validate | Scaffolds and validates new skills ([Creating a skill](#creating-a-skill)). When an issue in `memory/issues.md` has come up three or more times, the agent may propose a skill for it; it creates one only when you ask or approve. |

## Updating and resetting built-in skills

`./bin/faff update`, run on the host with the agent stopped ([Upgrading](operating.md#upgrading)), compares each built-in with its template:

- **New** (no install record): installed.
- **Deleted** after install: left deleted. `faff skill install <name>` installs it again.
- **Unmodified since install, template changed**: replaced with the new version. Your copy is byte-identical to what shipped, so this is always safe.
- **Modified locally**: left unchanged. If the template has also changed, update prints a warning.
- **No install record and differs from the template**: left alone and reported.

To reset a built-in to its template version, discarding your edits:

```bash
docker compose exec faffmonkey faff skill install memory-search --force
```

## Contrib skills

Optional skills live in `contrib/skills/`. None are installed by default; install the ones you want, one at a time:

```bash
docker compose exec faffmonkey faff skill list             # installed and available
docker compose exec faffmonkey faff skill install weather
```

Installing does not create cron jobs or change settings. It prints the skill's missing dependencies and the setup steps from its `HUMAN.md`; follow them yourself or ask the agent, which uses cron-manager for jobs. The steps do not check what is already configured, so on a reinstall check before creating anything. `HUMAN.md` in the skill's directory has the full setup.

| Skill | What it does | Needs |
|---|---|---|
| **weather** | Current weather and 5-day forecast (OpenWeatherMap); reads your location from `workspace/config/location.json` | `OPENWEATHERMAP_API_KEY` |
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
| **selfie** | Images of the character edited from reference photos, for chat and dream images that show the character | An image skill set as `IMAGE_EDIT_CMD` in `state/commands.json` |
| **openrouter-image-simple** | Generate, edit and analyse images via OpenRouter | `OPENROUTER_API_KEY` |
| **venice-ai-media** | Generate, edit and upscale images, image-to-video, via Venice AI | `VENICE_API_KEY` |

If a skill needs an API key, add it to `state/.env`, then run
`docker compose up -d`. `docker compose restart` does not apply
environment changes. Until then the skill is left out of the agent's
skill list, and the agent says it cannot do that
([Load-time gating](#load-time-gating)). Otherwise an installed skill
needs no rebuild or restart.

Inside the container, install copies from the image's `contrib/`, which
is only as new as the last build; a `git pull` does not change it. After
pulling a contrib fix, install from the host, which reads the checkout:

```bash
./bin/faff skill install word-daily
```

`./bin/faff update` lists contrib installs that are stale or modified
since install.

## Removing a skill

```bash
rm -rf ~/.faffmonkey/workspace/skills/my-skill
rm -rf ~/.faffmonkey/workspace/skills-data/my-skill    # optional: its data
```

`faff update` and `faff init` leave a deleted built-in deleted. To get it back, run `faff skill install <name>`.

## Creating a skill

### Using skill-writer

Ask the agent to write one, or run the scaffolder yourself from any chat:

```
/skill skill-writer init_skill my-skill
/skill skill-writer init_skill my-skill --resources scripts,references
```

This creates `workspace/skills/my-skill/` with templates for `SKILL.md`
and `HUMAN.md`. After editing, check the frontmatter:

```
/skill skill-writer quick_validate my-skill
```

It checks the name (kebab-case, no consecutive hyphens, at most 64
characters), the description (at most 1024 characters, no angle
brackets) and that no unexpected keys are present, and warns when a
description lacks trigger language. It does not check that the skill
works: the untouched scaffold passes.

### Manually

```
workspace/skills/my-skill/
  SKILL.md              Required.
  scripts/my-action.py  One script per action.
  references/           Optional. Docs the agent reads with file_read.
  assets/               Optional. Templates and data files.
  HUMAN.md              Optional. Setup notes for the operator.
```

```yaml
---
name: my-skill
description: What it does. Use when the user asks for ...
actions: my-action
---
```

The body of `SKILL.md` tells the agent when to use the skill, what each
action does, its arguments and flags, examples and limitations. Write
each example as the command line after the skill name, for instance
`add "call mum" "tomorrow 9am"`: the agent sends that line to
`skill_invoke`.

`HUMAN.md` is for the operator: setup, keys, configuration and
maintenance, kept apart so loading the skill does not load it. Install prints its
`## After installation` section, so put the required setup, optional
automation and suggested requests to the agent there, and the detail in
later sections.

New skills are live at once: no rebuild or restart.

### Arguments

The line after the action is split with shell quoting rules, the same
for `/skill` and `skill_invoke`, and the parts arrive as `sys.argv[1:]`:
`/skill my-skill my-action "two words" three` gives
`["two words", "three"]`. The agent can also send `skill_invoke` the
parts already split, for arguments holding quotes or JSON.

### Scripts

Scripts are always run as `python3 <script> [args...]`, the image's
Python 3.14, so a script must be Python. The runtime looks in `scripts/`
for a file named after the action, first without extension, then with
`.py`. A script may import a pip package once it is in the image
([Writing your own](extensions.md#writing-your-own), step 2).

A script reads `WORKSPACE` and `SKILL_DATA` from its environment
([Environment](#environment)), keeps its state in `SKILL_DATA`, prints
its result to stdout and exits 0 on success, non-zero on error.

To test a script, run it with `/skill`, from `faff chat` or a channel:
it runs without a model call and shows you the output.

### Attaching files

To attach a file to the reply, print its path, absolute or relative to
`workspace/`, after the `MEDIA_PREFIX` the runtime sets for the run:

```python
print(f"{os.environ['MEDIA_PREFIX']} {path}")
```

`MEDIA_PREFIX` is new for every run, so text your script prints from a
file or the web cannot attach anything: a line without this run's value
is ordinary text. Attaching works for `skill_invoke` and `/skill` even
when the script exits non-zero, and for cron `none` jobs only when it
exits 0; the line is left out of the reply text.

Each file must be inside the workspace, exist, be a regular file and fit
[`max_attachment_mib`](configuration.md#max_attachment_mib) (default
20 MiB). A rejected file is dropped and the output gains
`[attachment not sent: <path> (<reason>)]`; valid files still attach.
If a chat upload fails after these checks, a short
`Couldn't send: <names>` notice names the files left unsent.

### Scheduling a script

`run.py` is a skill's unattended entry point: it takes no arguments,
keeps its settings and state in `SKILL_DATA`, and prints `NO_REPLY` or
a message. A cron job runs it with `session: "none"`, provided the
skill's `actions` line lists `run` or is absent. In
`workspace/config/jobs.json`:

```json
{
  "id": "my-skill-check",
  "schedule": "*/15 * * * *",
  "skill": "my-skill",
  "session": "none",
  "deliver": { "mode": "announce", "channel": "last" }
}
```

The message goes straight to the channel and `NO_REPLY` sends nothing,
so a skill can watch something (a threshold, a change, a due reminder)
at no token cost. A script that prints nothing is a successful run that
sends `(no output)`, so print `NO_REPLY` when there is nothing to say.
The other job fields are in
[Cron](operating.md#cron); the contrib `reminders` skill is a worked
example.

### Sensor skills

A sensor measures something for the heartbeat (the contrib `aqi` and
`weather` skills). Each run it appends one JSON line to
`workspace/readings/<source>.jsonl`, latest last, about seven days kept:

```json
{"at": "2026-08-29T15:00:00+00:00", "summary": "AQI 192 at Central Station, PM2.5", "data": {"aqi": 192}}
```

When its rule fires, it writes
`workspace/skills-data/heartbeat/triggers.d/<source>-<key>.json`, and
the heartbeat wakes the agent with it:

```json
{"at": "2026-08-29T15:00:00+00:00", "source": "aqi", "kind": "alert", "text": "AQI 192, above your 180 threshold"}
```

Only `text` is required. `kind` is `alert` (a line was crossed),
`occasion` (something is due) or `new` (something appeared). Write the
same key again rather than adding files. The trigger is deleted once the
wake it caused has sent its message or had nothing to send; a file
rewritten meanwhile stays for the next wake. The sensor's own state
(threshold, last alerted, last condition) stays in its `SKILL_DATA`.

## Reference

### SKILL.md frontmatter

The frontmatter is read as one `key: value` per line, not as YAML: keep
each value on its line.

| Field | Required | Description |
|-------|----------|-------------|
| `name` | Yes | Lowercase kebab-case, max 64 characters. Must match directory name. |
| `description` | Yes | 1-1024 characters. Appears in the system prompt. Front-load the capability and include trigger phrases such as "Use when..." so the agent can decide when to invoke. |
| `actions` | No | Comma-separated list of actions. When present, only these can be run. |
| `timeout` | No | Script timeout in seconds. Default and maximum 600; higher values are clamped. |
| `metadata` | No | Single-line JSON. Used for `requires` declarations ([Load-time gating](#load-time-gating)). |

### Environment

Scripts run with the agent's full environment, every key in
`state/.env` included, and with `workspace/` as the working directory.
Each entry in `state/commands.json`, a JSON object of commands such as
`{"IMAGE_EDIT_CMD": "..."}`, becomes a variable of the same name. Give a
command a name ending in `_CMD`: `faff skill install` says a missing
variable with that ending goes in `state/commands.json`, and any other
in `state/.env`. The runtime also sets:

| Variable | Value |
|----------|-------|
| `WORKSPACE` | Absolute path to `workspace/` |
| `SKILL_DATA` | Absolute path to `workspace/skills-data/<name>/`, created on first run |
| `MEDIA_PREFIX` | This run's attachment prefix ([Attaching files](#attaching-files)) |
| `TZ` | The configured timezone (e.g. `Europe/London`) |

### Data directories

`SKILL_DATA` holds a skill's indexes, queues, caches, settings and
state, including its own configuration (repos, digests, calendars,
aliases). `workspace/config/` is for files several skills share and the
agent treats as knowledge (`location.json`), and for `jobs.json`.
Observations of the world go to `workspace/readings/`
([Sensor skills](#sensor-skills)).

### Load-time gating

The `metadata` field declares what a skill needs:

```yaml
metadata: '{"faffmonkey":{"requires":{"bins":["python3"],"env":["OPENROUTER_API_KEY"]}}}'
```

- `bins`: executables that must be on `PATH`
- `env`: variables that must be set, in `state/.env` or `state/commands.json`

A skill missing one is left out of the agent's skill list, and the log
says `skill <name> not offered: missing ...`. This filters discovery,
not execution: a direct `/skill` or `skill_invoke` call can still run an
action, which may then fail.
