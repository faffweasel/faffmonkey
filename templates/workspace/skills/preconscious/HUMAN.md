# preconscious: setup and notes

A small scored buffer of things the agent keeps top-of-mind across
sessions: not facts, not reminders, just ambient awareness that fades
naturally.

## How it works

- The buffer lives at `workspace/skills-data/preconscious/buffer.json`,
  capped at 5 items.
- Each item has a Currency score (C, decays by 1 daily) and an
  Importance score (I, does not decay). Items rank by C + I. Adding the
  same description again replaces both scores.
- Items are dropped when expired and unimportant (C at or below 0 AND I
  at or below 2), or displaced by a higher-scoring item when the buffer
  is full. High-I items survive until displaced or manually dropped.
  Decay keeps lowering C below 0, so an old item ranks below newer ones.
- Before every message, bootstrap reads the buffer into the system
  prompt (as untrusted content), so the agent sees its own top-of-mind
  notes without invoking the skill.

## Setup

The channel setup wizards create a `preconscious-decay` job at 06:01
in the configured timezone. Check `faff cron list` before adding one.
If the job is missing, add this to `workspace/config/jobs.json`:

```json
{
  "id": "preconscious-decay",
  "schedule": "1 6 * * *",
  "skill": "preconscious",
  "session": "none",
  "deliver": {"mode": "none"}
}
```

`session: "none"` runs the skill's `run` script (the decay pass) with no
LLM call: zero tokens.

## Maintenance

The buffer is disposable. Delete buffer.json to clear it, or ask the
agent to run `drop_lowest` to free a slot. If an old high-importance
item is stuck, ask the agent to drop it.
