# Dreaming: setup and configuration

Creative exploration during quiet hours. The agent dreams on a cron schedule,
writes the dreams to `memory/dreams/`, where memory-search finds them.
If you want the morning greeting to use them, add `memory/dreams/` to your
morning routine.

## Install

Install it like any contrib skill (docs/skills.md, "Contrib skills"):

```bash
docker compose exec faffmonkey faff skill install dreaming
```

## After installation

- Required for automatic dreams: a `dreaming` cron job with an agent session
  and delivery mode `none`, scheduled after the nightly rollover and inside
  the quiet hours. The suggested schedule is daily at 05:00 in the agent's
  configured timezone.
- Ask your agent: "Schedule dreaming daily at 05:00 after the nightly rollover,
  inside the quiet hours, with an agent session and delivery mode none;
  use cron-manager and reuse an existing job if present."
- Or add the job yourself using the setup instructions in HUMAN.md.
- Optional dream images: configure an image provider and IMAGE_GEN_CMD.

## Cron job

Add to `workspace/config/jobs.json` (or ask the agent to use cron-manager):

```json
{
  "id": "dreaming",
  "schedule": "0 5 * * *",
  "session": "agent",
  "prompt": "Invoke the dreaming skill's should-dream action. If it produces a topic, follow skills/dreaming/SKILL.md to dream, score, and run post-dream. Reply with one line saying what happened.",
  "model": "dream",
  "deliver": { "mode": "none" },
  "enabled": true
}
```

The example runs at 05:00 because the dream reads yesterday's daily log.
The nightly rollover (`memory.rollover_at` in `state/config.json`, default
04:00) rewrites that log from the whole conversation; before it runs, the
log holds only the notes taken during the day. If you change the rollover
time, schedule dreaming after it and inside the quiet hours.

One fire a night makes at most one dream. More dreams, up to
`maxDreamsPerNight`, need more fires inside the quiet hours.

`session: "agent"` gives the cron turn tool access (skill invocation, file
writes) with nothing persisted. Set `model` to a dedicated slot to dream on a
different model from everything else, e.g. in `state/config.json`:

```json
"dream": {
  "provider": "openai-compatible",
  "model": "your-dream-model",
  "base_url": "https://api.example.com/v1",
  "api_key_env": "DREAM_API_KEY"
}
```

Only this job uses that slot. Everything the LLM does (the dream itself and the scoring) runs in this one
bounded turn. The scripts make no LLM calls; optional image generation runs
through the configured image commands.

## Configuration

The defaults are the two files in this skill's `seed/` directory. There is
nothing else to provide: no sample dreams, no other data. Dreams are what
the agent writes, to `memory/dreams/YYYY-MM-DD.md`, each time the job runs.

Either do nothing, and the first run creates `workspace/skills-data/dreaming/`
and copies both seed files into it; or set them up first:

```bash
mkdir -p workspace/skills-data/dreaming
cp workspace/skills/dreaming/seed/*.json workspace/skills-data/dreaming/
```

then edit. The first run never overwrites a file that is already there.

| File | Purpose |
|---|---|
| `dream-config.json` | Timing, limits, image settings and the `mediums` map of name to description |
| `dream-topics.json` | A `topics` array of plain prompt strings, passed to the agent as written. Grows over time; aim for 20+. |
| `dream-state.json` | Runtime state (nightly count, last date); written by post-dream once a dream exists, not by you |

Timing: `quietStart`/`quietEnd` (default 1-6, local hours), `maxDreamsPerNight`
(default 3), `dreamChance` (probability per attempt, default 1.0). Schedule the
cron inside the quiet window; should-dream refuses outside it.

For example, `dream-topics.json` can contain:

```json
{
  "topics": [
    "An ordinary evening a year from now",
    "A doorway: the tide comes in through it"
  ]
}
```

The agent writes a summary of what each dream was about for preconscious,
separately from any image prompt.

## Dream images (optional)

Set `"dreamImages": true` in dream-config.json and configure the image
commands in `state/commands.json`:

```json
{
  "IMAGE_GEN_CMD": "python3 skills/venice-ai-media/scripts/venice-image.py",
  "IMAGE_EDIT_CMD": "python3 skills/venice-ai-media/scripts/venice-edit.py"
}
```

Images need all of: `dreamImages` enabled (default false), intensity at or
above `dreamImageThreshold` (default 4), an agent-written `--image-prompt`,
and a `--medium` name from `mediums`. A missing or unknown medium skips
the image with a stderr note listing the valid names. No medium is special.

Edit `mediums` in `skills-data/dreaming/dream-config.json` to choose the looks
available to the agent. Each key is a name, each value the description passed
to the image model. The shipped descriptions name no studio or artist.

Most nights the agent makes no image. When it finds an image worth making,
it describes the dream's strongest image in prose, decides whether the
character belongs in it, and picks the medium that fits. A vivid chaotic
dream is never a photo; a funny dream is never black and white. `should-dream`
reports the configured `mediums` and `recentMediums`, the mediums in the five
newest dream headers that carry one, newest first. The agent uses that history
only to choose between mediums that fit equally.

If your character is drawn, remove the photo mediums (`polaroid`, `iphone`,
`kodak`, `pentax110`, `bw35`) from `mediums`: a drawn character rendered as a
photo loses the likeness and can look under age.

Routing follows the agent's `--with-character` choice:

- With it: the **selfie** skill receives the image prompt as `--prompt`, the
  medium's description as `--style`, the dream's mood as `--mood` and the chosen
  `--shot`. Selfie uses `IMAGE_EDIT_CMD` and configured reference photos to
  preserve the character's likeness. Every call also passes `--no-now`, so
  selfie ignores NOW.md: clothing comes from the dream scene or the usual
  outfit, and the mood comes from the dream. Framing defaults to `full-body`;
  `close-up` and `wide` are also available.
- Without it: `IMAGE_GEN_CMD` receives the image prompt and medium description.
- With the character but no selfie skill installed: falls back to
  `IMAGE_GEN_CMD` with a stderr note; the character's likeness may vary.

If generation needs `IMAGE_GEN_CMD` and it is unset, the image is skipped with
a stderr note. The script never guesses an image scene from the dream text.
Images keep their dated paths, `memory/dreams/images/YYYY-MM-DD-dreamN.png`.
When an image command is attempted, the dream's score header includes the
medium, even if the command fails:

```markdown
**Intensity:** 6/7 | **Mood:** reflective | **Medium:** oil
```

Otherwise the header contains only intensity and mood.

## Dependencies

Both optional, both skipped gracefully when absent:

- **preconscious** skill: receives high-intensity dreams (intensity 5+)
- an image skill providing `IMAGE_GEN_CMD` (venice-ai-media or openrouter-image-simple)
