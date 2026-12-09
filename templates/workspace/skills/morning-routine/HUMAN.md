# morning-routine: setup and notes

Composes a morning message from carry-over items and the skills you choose.

## How it works

- The agent works from the pending carry-over items in its system prompt.
- Ask the agent to add or remove skills from your morning message. It
  stores only their names in `skills-data/morning-routine/config.json`
  as `{"skills": []}`.
- Each listed skill is loaded first. Its optional `## Morning briefing`
  section says what to run and when to stay quiet; otherwise the agent
  uses its read-only lookup commands. Missing or failed skills are named
  in the message.
- With no config, the first morning asks what to include and creates an
  empty list so it asks only once.

## Cron configuration

The job needs `session: "agent"` so the agent can invoke skills and
read data files. Example `workspace/config/jobs.json` entry:

```json
{
  "id": "morning",
  "schedule": "5 9 * * *",
  "catch_up_minutes": 120,
  "require_reply": true,
  "prompt": "Invoke the morning-routine skill and follow its procedure.",
  "context": "morning",
  "session": "agent",
  "model": "cheap",
  "deliver": {"mode": "announce", "channel": "last"}
}
```

`faff init` uses this two-hour window: failed runs retry on backoff for
two hours after the scheduled time, holding failure alerts until the window closes. `catch_up_minutes`
accepts integers 1–1440; omit it or use `null` to disable the window.

If you delete this skill, remove the `morning` job from
`workspace/config/jobs.json` too; otherwise it keeps firing and asking
for a skill that is gone.
