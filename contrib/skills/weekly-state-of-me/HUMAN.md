# weekly-state-of-me: setup and configuration

A weekly written self-reflection: what the agent thinks is happening to it,
the relationship, and whether its SOUL.md still fits. Personality evolution
happens only through proposals you review; never by direct edits.

## After installation

- Required for automatic weekly reflections: a `weekly-state-of-me` cron
  job with an agent session and a capable model slot. The suggested
  schedule is Sundays at 08:00 in the agent's configured timezone.
- Ask your agent: "Schedule weekly-state-of-me for Sundays at 08:00 using
  a capable model slot; use cron-manager and reuse an existing job if present."
- Or add the job yourself using the setup instructions in HUMAN.md.
- Optional visual journal: off by default. Set `"journalImages": true` in
  `workspace/skills-data/weekly-state-of-me/state-of-me-config.json` and
  configure IMAGE_GEN_CMD in `state/commands.json`.

## Setup

Add the cron job to `workspace/config/jobs.json`:

```json
{
  "id": "weekly-state-of-me",
  "schedule": "0 8 * * 0",
  "session": "agent",
  "prompt": "Run the weekly-state-of-me skill: invoke its generate action, then follow skills/weekly-state-of-me/SKILL.md to fill the reflection.",
  "deliver": { "mode": "announce", "channel": "telegram" },
  "enabled": true
}
```

`session: "agent"` is required (the reflection reads and writes workspace
files). Delivery is effectively silent: the agent replies `NO_REPLY` unless
a soul proposal was written, and cron suppresses `NO_REPLY` messages.

Use a capable model slot; this needs reasoning, not just coherence. Add
`"model": "<slot>"` to route it.

## Soul evolution proposals

Proposals land in `memory/soul-proposals/YYYY-MM-DD.md` with exact
current/proposed/rollback text. The agent announces each new proposal for
your review. To apply one, edit SOUL.md yourself or explicitly tell the agent
to apply it in chat.

The velocity limit controls how often the agent asks you to review identity
changes. Using the scaffold's "Soul proposals in last 30 days" count:

- 0-2: propose freely if something meaningful changed.
- 3-4: propose only on a strong persistent signal (the same section flagged
  for 2+ weeks).
- 5+: write "Velocity limit reached" and skip proposing.

The count includes all proposal files modified within the last 30 days,
including accepted or rejected proposals. Acceptance is not tracked
automatically and does not reset the count. Editing a proposal file refreshes
its age in the count.

## Optional integrations

All soft; the skill skips whatever is absent:

- **dreams**: if you have a dreaming system, dream files should go in `memory/dreams/`
- **preconscious** built-in: buffer is read as an input
- **IMAGE_GEN_CMD** in `state/commands.json`: provides image generation
  (venice-ai-media or openrouter-image-simple provide it). The visual journal
  is off by default and also needs `"journalImages": true` in
  `workspace/skills-data/weekly-state-of-me/state-of-me-config.json`.

The first `image` call creates the config from the skill's `seed/` without
overwriting an existing file. To configure it before that call:

```bash
mkdir -p workspace/skills-data/weekly-state-of-me
cp -n workspace/skills/weekly-state-of-me/seed/state-of-me-config.json workspace/skills-data/weekly-state-of-me/
```

Then edit the copied config to enable images.

## Output

Reflections accumulate in `memory/state-of-me/`, one per week, with images
in `memory/state-of-me/images/`. They are the agent's files; read them when
you're curious, but they're written for the agent's own continuity.
