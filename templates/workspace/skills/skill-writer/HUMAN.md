# skill-writer: setup and notes

Scaffolds and validates skills. No setup required.

## Use

Ask the agent to "make a skill for X" or "save this as a skill". It
scaffolds `workspace/skills/<name>/` with SKILL.md and HUMAN.md
templates, fills them in, and validates the result. Always review the
generated files before relying on them; the agent is told to remind you.

## How skills are organised

- `workspace/skills/`: your live skills, loaded at session start (each
  skill's description goes into the system prompt; the body is loaded
  only on invocation).
- Built-ins ship with faffmonkey and are installed by `faff init`;
  optional capabilities live in the repo's `contrib/skills/` and are
  installed with `faff skill install <name>`.
- Skill data (caches, indexes, queues) lives in
  `workspace/skills-data/<name>/`, kept out of the skill directory so
  skills stay copyable.
