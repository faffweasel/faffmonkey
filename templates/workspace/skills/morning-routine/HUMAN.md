# morning-routine: setup and notes

Composes a short morning greeting from carry-over items and whatever
morning-relevant skills are installed.

## How it works

- The agent works from the pending carry-over items in its system prompt.
- The briefing content is discovery-based: the agent uses whichever
  installed skills produce morning data and skips absent ones, so
  installing or removing a contrib skill changes the briefing without
  any edits here.

## Cron configuration

The job needs `session: "agent"` so the agent can invoke skills and
read data files. Example `workspace/config/jobs.json` entry:

```json
{
  "id": "morning",
  "schedule": "5 7 * * *",
  "catch_up_minutes": 120,
  "require_reply": true,
  "prompt": "Invoke the morning-routine skill and follow its procedure.",
  "session": "agent",
  "model": "cheap",
  "deliver": {"mode": "announce", "channel": "last"}
}
```

`faff init` uses this two-hour window: failed runs retry on backoff until
09:05, holding failure alerts until the window closes. `catch_up_minutes`
accepts integers 1–1440; omit it or use `null` to disable the window.

If you delete this skill, remove the `morning` job from
`workspace/config/jobs.json` too; otherwise it keeps firing and asking
for a skill that is gone.

Schedule data-collection jobs a few minutes earlier so their output is
ready when the routine runs, e.g. a `session: "none"` job on a skill
with a `run` script at `0 7 * * *`.

## Customisation

Edit Step 2 of SKILL.md to add your own morning checks: project status,
specific files to glance at, anything the discovery pass would not find.
Contrib skills that produce morning data describe their cron setup in
their own HUMAN.md; install the skill and schedule its collection job,
and the briefing picks it up.
