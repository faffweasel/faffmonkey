# Dreaming: setup and configuration

A cron job dreams in the quiet hours and saves each dream in `memory/dreams/`,
where memory-search finds it. One script does all of it: it picks a topic, asks
the dream model for a dream, saves it, asks for its mood, score and strongest
image, and makes the image if one is due.
If you want the morning message to use them, ask the agent to add dreaming
to your morning message.

## Install

Install it like any contrib skill:

```bash
docker compose exec faffmonkey faff skill install dreaming
```

## After installation

- Required: a `dream` model slot (Dream model below). The job fails every night
  until it exists.
- Required for automatic dreams: a `dreaming` cron job with session `none`,
  skill `dreaming` and delivery mode `none`, scheduled after the nightly
  rollover and inside the quiet hours. The suggested schedule is daily at 05:00
  in the agent's configured timezone.
- Ask your agent: "Schedule dreaming daily at 05:00 after the nightly rollover,
  inside the quiet hours, with session none, skill dreaming and
  delivery mode none; use cron-manager and reuse an existing job if present."
- Or add the job yourself using the Cron job section of HUMAN.md.
- Optional dream images: configure an image provider and IMAGE_GEN_CMD.

## Dream model

The dream job runs on its own model slot, `dream`, so dreams can use a stranger,
wilder model than the one you talk to. Your conversations keep their own model.

Add `dream` beside your other slots under `"models"` in `state/config.json`,
with your own provider, model, URL and key variable:

```json
"models": {
  "main": { ... },
  "dream": {
    "provider": "openai-compatible",
    "model": "your-dream-model",
    "base_url": "https://api.example.com/v1",
    "api_key_env": "DREAM_API_KEY"
  }
}
```

Put the key in `state/.env` first: faff refuses to start when a slot's key
variable is not set. Then run `docker compose up -d` if you added a key,
otherwise `docker compose restart`. To dream on the model you already use,
copy your `main` entry as `dream`.

The script uses the slot's `model`, `base_url` and `api_key_env`. The slot's
other settings and `fallback_models` do not apply. `faff cron history` shows no
tokens for this job.

The model is given SOUL.md, IDENTITY.md, WORLD.md, CORE.md and USER.md where
they exist, yesterday's whole daily log, up to 15 lines of MEMORY.md, up to 5
lines of one other memory file, and the topic. Not NOW.md.

## Cron job

Add to `workspace/config/jobs.json` (or ask the agent to use cron-manager):

```json
{
  "id": "dreaming",
  "schedule": "0 5 * * *",
  "session": "none",
  "skill": "dreaming",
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

Each question to the model is asked twice before the job fails. A dream already
written is kept. The job also fails when an image is due and cannot be made.
Outside quiet hours, at the nightly limit, or when the dream chance says no, the
job succeeds without a dream.

## Configuration

The defaults are the two files in this skill's `seed/` directory. There is
nothing else to provide: no sample dreams, no other data. Dreams are saved to
`memory/dreams/YYYY-MM-DD.md`.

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
| `dream-topics.json` | A `topics` array of plain prompt strings, passed to the model as written. Grows over time; aim for 20+. |
| `dream-state.json` | Runtime state (nightly count, last date); written by the script once a dream exists, not by you |

Timing: `quietStart`/`quietEnd` (default 1-6, local hours), `maxDreamsPerNight`
(default 3), `dreamChance` (probability per attempt, default 1.0). Schedule the
cron inside the quiet window; the script does not dream outside it.

For example, `dream-topics.json` can contain:

```json
{
  "topics": [
    "An ordinary evening a year from now",
    "A doorway: the tide comes in through it"
  ]
}
```

## Dream images (optional)

Set `"dreamImages": true` in dream-config.json and configure the image
commands in `state/commands.json`:

```json
{
  "IMAGE_GEN_CMD": "python3 skills/venice-ai-media/scripts/venice-image.py",
  "IMAGE_EDIT_CMD": "python3 skills/venice-ai-media/scripts/venice-edit.py"
}
```

With `dreamImages` on (default false), every dream scored at or above
`dreamImageThreshold` (default 6) gets an image. The model describes it, picks
the medium, and says whether the character is in it. It is also given the
mediums of the last five images, newest first, so it can vary its choice.

Edit `mediums` in `skills-data/dreaming/dream-config.json` to choose the looks
available to the model. Each key is a name, each value the description passed
to the image model. The shipped descriptions name no studio or artist.

If your character is drawn, remove the photo mediums (`polaroid`, `iphone`,
`kodak`, `pentax110`, `bw35`) from `mediums`: a drawn character rendered as a
photo loses the likeness and can look under age.

Which command makes the image depends on whether the character is in it:

- With the character: the **selfie** skill receives the image description as
  `--prompt`, the medium's description as `--style`, the dream's mood as
  `--mood` and the model's choice of `--shot`. Selfie uses `IMAGE_EDIT_CMD` and
  configured reference photos to preserve the character's likeness. Every call
  also passes `--no-now`, so selfie ignores NOW.md: clothing comes from the
  dream scene or the usual outfit, and the mood comes from the dream. Framing
  defaults to `full-body`; `close-up` and `wide` are also available.
- Without the character: `IMAGE_GEN_CMD` receives the image and medium
  descriptions.
- With the character but no selfie skill installed: falls back to
  `IMAGE_GEN_CMD`; the character's likeness may vary.

Images keep their dated paths, `memory/dreams/images/YYYY-MM-DD-dreamN.png`.
When an image is due, the dream's score header includes the medium, even if
making it fails:

```markdown
**Intensity:** 6/7 | **Mood:** reflective | **Medium:** oil
```

Otherwise the header contains only intensity and mood.

## Dependencies

An optional image skill provides `IMAGE_GEN_CMD` (venice-ai-media or
openrouter-image-simple).
