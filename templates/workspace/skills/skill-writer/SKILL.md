---
name: skill-writer
description: Create a new skill when the user asks for one or approves a proposed skill. When you identify a repeated task worth automating, propose it with a one-line description before creating anything. Also use when the user says 'save this as a skill' or 'make a skill for this'. Creates the full directory structure and a SKILL.md template. Always tell the user to review the generated files.
metadata: '{"faffmonkey":{"requires":{"bins":["python3"]}}}'
actions: init_skill, quick_validate
---

## Core principles

Include only task-specific instructions the agent needs to perform the skill.

Use prose where judgement is needed. Use scripts where fragile operations need consistent execution.

Every skill gets SKILL.md for runtime instructions and HUMAN.md for setup, API key configuration, architecture and maintenance. HUMAN.md is never loaded into context. Do not add auxiliary documentation such as README.md, INSTALLATION_GUIDE.md or CHANGELOG.md.

## Anatomy of a skill

```
skill-name/
  SKILL.md          <- required: frontmatter + Markdown body, agent-facing
  HUMAN.md          <- human-facing: setup, configuration, maintenance
  scripts/          <- optional: executable code (Python)
  references/       <- optional: docs loaded on demand via file_read
  assets/           <- optional: templates, data files used in output
```

Companion data directory (the user's settings, indexes, caches, queues): `workspace/skills-data/<name>/`. What the user chose to track goes there, not in a script.

### Frontmatter

Use one `key: value` per line, not YAML. Keep `description` and `metadata` each on one line.

| Field | Required | Notes |
|---|---|---|
| `name` | Yes | Lowercase kebab-case, max 64 chars. Must match directory name. |
| `description` | Yes | 1-1024 chars. Appears in every system prompt (Tier 1). Must be good enough for the agent to decide whether to invoke. Keep it short. |
| `actions` | No | Comma-separated list of available script actions. Each must match a script filename in scripts/ exactly (`decay` runs `decay.py`; hyphens are not translated to underscores). |
| `metadata` | No | JSON. Use `metadata: {"faffmonkey": {"requires": {"env": ["KEY"], "bins": ["ffmpeg"]}}}` for load-time gating. |
| `timeout` | No | Seconds the harness allows an action to run (default 600, capped at 600). Set a lower timeout when appropriate, leaving headroom above any subprocess timeout inside the script. |

### Body conventions

Cover **When to use**, **What it does**, **Arguments and flags**, **Examples**, and **Limitations**. Combine sections where useful, but cover all five topics. Keep SKILL.md under ~500 lines; put detailed material in `references/`.

A skill may add an optional `## Morning briefing` section saying what to run and when to stay quiet; morning-routine follows it for each skill the user lists.

### Script naming rules

- A skill meant to run from a `session: "none"` cron job MUST name its entry script `run.py` (or `run`); that is the only script a none-session job executes. If `actions` lists actions, it must include `run` or the job's call is refused. `run` gets no arguments; read its settings from `SKILL_DATA`. In an announce job, print `NO_REPLY` when there is nothing to say: empty output becomes `(no output)` and is delivered to the user. A sensor's job uses `"deliver": {"mode": "none"}` instead.
- Never name a script after a Python stdlib module (`calendar.py`, `email.py`): the script directory is sys.path[0] in its own subprocess, so the script shadows the stdlib module for itself.

### Script environment

`WORKSPACE` and `SKILL_DATA` are set to the workspace and the skill's data directory. The working directory is the workspace. `TZ` is the configured timezone. stdout goes back to the model; a nonzero exit is an error.

To attach a file, use `print(f"{os.environ['MEDIA_PREFIX']} {path}")`. The file must exist inside the workspace and fit the configured `max_attachment_mib` size cap.

### When to use scripts/ vs references/ vs assets/

**scripts/** when determinism matters: the same code keeps getting rewritten, operations are fragile, or you need guaranteed output format. Scripts run via subprocess; they can be executed without loading into context.

**references/** for on-demand documentation: API schemas, domain knowledge, detailed guides. The agent loads these via file_read only when it decides it needs them. If a reference exceeds ~10K words, include grep patterns in SKILL.md so the agent can search it.

**assets/** for output templates and data files not loaded into context: slide templates, font files, boilerplate project directories, sample data. The agent copies or uses these in its output.

Not every skill needs all three. Most need only scripts/.

## Structural patterns

Organise independent operations by action and sequential work as ordered steps. Organise reference guidance by topic and group tightly related capabilities together. Combine these layouts when needed.

## Sensor skills

A sensor watches something for the heartbeat: its `run.py` runs on a `session: "none"` cron job (cron-manager has a sensor example). Each run:

1. Appends one JSON line to `readings/<source>.jsonl` under `WORKSPACE`, latest last, trimmed to about seven days:
   `{"at": "2026-08-29T15:00:00+00:00", "summary": "AQI 192 at Central Station, PM2.5", "data": {"aqi": 192}}`
2. When its rule fires, saves its own state in `SKILL_DATA` first, then writes `triggers/<source>-<key>.json` under `WORKSPACE`; the heartbeat wakes you with it:
   `{"at": "2026-08-29T15:00:00+00:00", "source": "aqi", "kind": "alert", "text": "AQI 192, above your 180 threshold"}`

Only `text` is required. `kind` is `alert` (a line was crossed), `occasion` (something is due) or `new` (something appeared). Write the same key again rather than adding files. The heartbeat deletes a trigger once its wake has handled it.

## Description-writing checklist

1. **Front-load capability keywords.** "Schedule, list, and manage recurring tasks" not "A tool for managing tasks."
2. **Include both what and when.** "Use when the user says 'every morning', 'remind me', 'check daily'."
3. **Trigger-based, not implementation-based.** Describe what the user says, not how the code works.
4. **Respect creation approval.** A repeated task can justify proposing a skill. Create it only when the user requests it or approves the proposal.
5. **Negative boundaries.** "Do NOT use for running jobs manually. Use `faff cron run` for that."

## Process

Run these actions, and each action of the new skill, with skill_invoke, never shell_exec.

Add a job or a morning-routine entry for the new skill only when the user asks; once the skill works, offer them.

### 1. init_skill.py: scaffold

Creates the directory structure, SKILL.md and HUMAN.md templates, and the skills-data directory.

```
init_skill my-new-skill
init_skill my-api-helper --resources scripts,references
init_skill my-tool --resources scripts --examples
```

Default output: `workspace/skills/<name>/`. Name is normalized to kebab-case.

After init, fill in all TODO sections in both SKILL.md and HUMAN.md, update the description, and set the actions field.

### 2. quick_validate.py: check

Checks the frontmatter only; an untouched scaffold passes. Run each action before telling the user the skill works, and check its output does what the skill is for, not only that it runs.

```
quick_validate my-new-skill
```

Checks: name is kebab-case without consecutive hyphens (max 64 chars), description under 1024 chars with no angle brackets, no unexpected frontmatter keys, indented frontmatter lines are refused, and warns if description lacks trigger language ("Use when..." or "Use for...").

## Skill extraction from issues

When an issue in `memory/issues.md` has been seen 3 or more times and is a workflow worth automating, check existing skills before proposing a new one with a one-line description and its expected benefit. Extraction criteria:

- **Recurring:** the issue's count is 3 or more for the same task or workflow.
- **Verified:** the approach has been successfully used, with observed results confirming that it works.
- **Non-obvious:** the pattern requires domain knowledge the agent wouldn't have.
- **Broadly applicable:** the pattern applies across conversations, not just one context.

Create the skill only when the user requests it or approves the proposal. An explicit request such as "save this as a skill" already authorises creation.

When extracting: the issue and the conversations it came from become the seed content for the SKILL.md body. The recurring corrections become the "Limitations" or "When to use" contrast blocks.

## Cross-skill references

When two skills have overlapping triggers (e.g. cron-manager and a reminders skill), add disambiguation blocks in both:

- In descriptions: "Use reminders for simple one-shot or recurring reminders, including requests with specific times. Use cron-manager for scheduled agent tasks involving prompts, tools, model selection or delivery configuration."
- In "When to use" sections: explicit contrast blocks explaining when to choose one over the other.
