# skill-writer

Instruction-only guidance for creating, changing and repairing faffmonkey
skills. It has no actions, scripts, dependencies or configuration.

## Use

Ask the agent to create a skill, save a working procedure as a skill, or
repair an existing one. Include the result you expect and any settings
you already know. The agent sends you a spec first and writes no files
until you confirm it. The writer guides the agent through choosing an
execution route, writing the files and checking the complete workflow.

Skill files live in `workspace/skills/<name>/`. User choices and
persistent state live in `workspace/skills-data/<name>/`. New skills are
discovered without a restart; scripts run through `skill_invoke`.

The agent should report the files it changed, the configuration it
saved, observed verification results and anything still unverified.
Review the generated instructions and code before relying on them.

## Setup and automation

The writer itself needs no setup. A generated skill's HUMAN.md explains
its own setup.
The agent gives you any required edits to operator-owned `state/`
files rather than making them itself.

Creating a skill does not add a schedule or a morning-routine entry
unless requested. Scheduled procedures using model judgement or agent
tools need an `agent` session. A `none` session runs only the skill's
`run` script, with no model interpreting its instructions.
