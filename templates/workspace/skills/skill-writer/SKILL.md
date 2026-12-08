---
name: skill-writer
description: Write, change or fix a faffmonkey skill so it works the first time it is called. Use when the user asks for a skill, says to save a workflow as a skill, or reports that an existing skill does not work.
---

## Establish the outcome

Read the request, relevant conversation, existing skills and any files you will change. Reuse a suitable existing capability.

Identify the inputs, the result the user expects and an observable way to check that result. Use information already available and ask only for missing decisions that affect the work. When saving a successful workflow, capture the steps and evidence that made it work, rather than copying the conversation.

Create or change a skill when requested or approved. A recurring problem can justify proposing one. Add schedules or morning-routine entries only when requested; a request to create a skill alone does not choose its schedule.

## Choose how the work runs

Instructions guide the agent's decisions and use of tools. Python scripts perform calculations, fetching, parsing and state changes that need consistent execution. Use either or both as the task requires; an instruction-only skill is valid. Several calls can form one workflow, provided every step and handoff is specified.

Choose the execution route before implementing it. A cron job with `session: "agent"` runs an agent that follows the job's prompt with tools: use it when the work needs a tool or model judgement. A job with `session: "none"` runs only the skill's `run` script, with no model: that script must do the whole scheduled task itself.

Name who performs every step: obtaining input, processing it, saving state and producing the result. A script action does not execute surrounding Markdown instructions. Printing saved status does not perform a fresh check.

For scheduling, load cron-manager and use its actions; never edit `config/jobs.json` directly. A `none` job needs `scripts/run.py` and `run` in its declared actions. An announcing script prints `NO_REPLY` when there is nothing to send; empty output becomes `(no output)` and is delivered.

If the user wants the skill in their morning message, add a `## Morning briefing` section saying what to look up and report; morning-routine follows it.

### Sensors

A sensor measures something for the heartbeat. Its `run` script runs on a `none` job with delivery mode `none`. Each run appends one JSON line to `readings/<source>.jsonl`:

```json
{"at": "2026-08-29T15:00:00+00:00", "summary": "AQI 192 at Central Station, PM2.5", "data": {"aqi": 192}}
```

`at` is ISO 8601 with an offset, `summary` is one line the agent reads as written, `data` holds a few fields worth comparing. Only the last line is read; the script trims its own file.

When its rule fires, the script writes `triggers/<source>-<key>.json` and the heartbeat wakes the agent with it:

```json
{"at": "2026-08-29T15:00:00+00:00", "source": "aqi", "kind": "alert", "text": "AQI 192, above your 180 threshold"}
```

`text` is required. `kind` is `alert` (a line was crossed), `occasion` (something is due) or `new` (something appeared). Rewrite the same key rather than adding files. Keep the rule deterministic: crossed a number, not seen before, now due. Keep its state (threshold, last alerted) in `SKILL_DATA`, and save it before writing the trigger so a failed wake cannot alert again every run.

## Write the skill interface

File-tool paths are relative to the workspace root, with no `workspace/` prefix:

```text
skills/<name>/SKILL.md         instructions and frontmatter
skills/<name>/scripts/        Python actions, if needed
skills/<name>/HUMAN.md         operator setup and maintenance, if needed
skills-data/<name>/           settings and persistent state
```

### Frontmatter

Start SKILL.md with `---`, one unindented `key: value` per line, then a closing `---`. The parser is not YAML: values cannot span lines, and outer quotes are stripped.

| Field | How to write it |
|---|---|
| `name` | Use a lowercase, hyphenated name matching the directory, which is what invocation addresses. |
| `description` | Briefly state the capability and when to use it. This is what the agent sees in its skill catalog before loading the body. |
| `actions` | For scripted skills, list every entry script by action name, separated by commas, and nothing else. Each maps to its own script filename, with no hyphen-to-underscore translation. Omit for instruction-only skills. |
| `timeout` | Optional positive integer seconds for each script call. Default and maximum 600. |
| `metadata` | Optional single-line JSON declaring required environment variables and executables. |

Supply name and description for every skill you write. With a non-empty actions list, only listed actions can run. Without it, helper modules in `scripts/` are also reachable as actions, so declare the actual public actions.

A skill with scripts declares `"bins":["python3"]`. A skill that also needs an API key declares:

```text
metadata: '{"faffmonkey":{"requires":{"env":["SERVICE_API_KEY"],"bins":["python3"]}}}'
```

Missing requirements hide the skill from the catalog; they do not prevent a direct invocation. Scripts must still handle missing setup clearly.

### Calls and arguments

An action `check` runs `scripts/check.py` as `python3 scripts/check.py [arguments...]`. Do not name a script after a Python stdlib module, since its directory is first on the import path.

Load a skill's instructions before calling an action:

```json
{"name": "my-skill"}
```

If its `check.py` accepts `--config`, call it through `skill_invoke` like this:

```json
{"name": "my-skill", "args": ["check", "--config", "tmp/check-config.json"]}
```

`check` selects the script; `sys.argv[1:]` is `["--config", "tmp/check-config.json"]`. The actions list does not restrict flags. Alternatively, `input: "check --config tmp/check-config.json"` is split using shell quoting rules. Use `args` for quotes, apostrophes or JSON; send either `args` or `input`.

Use `skill_invoke` for every script call, including verification. It has no stdin payload field and does not interpret shell pipes or redirection. Pass input as arguments or write a workspace file and pass its path. Do not switch to shell_exec, change directories or reconstruct the runtime environment to make a skill work.

### Script environment and results

Scripts run with the workspace as their working directory. The runtime supplies:

| Variable | Meaning |
|---|---|
| `WORKSPACE` | Absolute workspace path. |
| `SKILL_DATA` | Absolute `skills-data/<name>/` path, created on invocation. |
| `TZ` | Configured timezone. |
| `MEDIA_PREFIX` | Attachment marker unique to this run. |

Scripts inherit the process environment and named commands from `state/commands.json`. Read the supplied paths rather than guessing a data root from the script's location or working directory. Keep all generated paths inside the workspace.

stdout is the result; stderr follows it. Exit zero on success and non-zero on failure; failures include an exit-code notice. No output becomes `(no output)`. Define the output's fields and how the agent should interpret them, including partial results and errors.

To attach a file, print the run's `MEDIA_PREFIX`, a space and the file path. The file must exist, be a regular file inside the workspace and fit the configured attachment limit. Attachments are sent without secret redaction; keep secrets out of generated files as well as output.

## Implement the complete workflow

Write the procedure, its exact calls, output interpretation and relevant limitations in SKILL.md. Include examples of the user's request and the steps that fulfil it. Explain which operations change state. Keep the instructions and scripts consistent as you edit either one.

Put user choices entirely in `skills-data/<name>/`, including what to track, sources, thresholds and preferences. Write the choices the user supplied during creation; do not leave them as hardcoded fallback settings or tell the user to create a file you can write. Preserve existing choices when modifying a skill. Document the configuration format and validate it before acting; missing or invalid configuration must produce a clear setup error.

HUMAN.md should explain setup, configuration and maintenance that the operator needs. `skill_invoke` does not load it, so runtime instructions must remain in SKILL.md. If installation needs follow-up, put those steps under `## After installation`; `faff skill install` prints that section.

## Changing a skill

Read its SKILL.md, scripts and `skills-data/<name>/` before editing. For a fix, reproduce the failure through `skill_invoke` and trace it to its cause first. Change only what the request or the fault needs; keep unrelated instructions, settings and state. A new or renamed action needs its script, its entry in `actions` and its call in SKILL.md. Then verify as below.

## Verify and finish

Read every generated file. Load the skill through `skill_invoke`, then follow its documented procedure on a representative request. Exercise every documented action and meaningful mode through that same tool, with arguments exactly as documented. Check the resulting answer, files and state against the requested outcome; a successful exit or valid frontmatter is insufficient.

Use disposable workspace test files and authorised effects, preserving existing user data. Check relevant invalid input and failure behaviour. Use controlled inputs where possible; do not depend on a live source happening to change.

For each supported route, trace how the request reaches the work and the result. Follow the morning procedure if provided. For a `none` job, invoke `run` with no arguments and verify that it actually does the scheduled work. For an agent job, perform the documented procedure with tools available to that job. Do not add a schedule just to test it, and do not claim scheduled execution or delivery was verified unless observed.

If verification fails, use the actual error to diagnose it. Do not invent a framework limitation or bypass the failing route. Repair the affected instructions or implementation within scope and repeat the affected checks. If setup, permissions or an external service block verification, report the blocker and what remains unverified.

Finish with what was created or changed, where its configuration lives, how to use it, what results you observed and any remaining setup or verification gaps. Tell the user to review the generated files. Do not call a skill working while its required workflow remains unverified.
