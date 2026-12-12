# Selfie: setup and configuration

Consistent character images via reference photo editing, for chat and
dreaming's character-style images.

Install from the host's terminal:

```bash
docker compose exec faffmonkey faff skill install selfie
```

## After installation

- Required: an image skill configured as `IMAGE_EDIT_CMD` in
  `state/commands.json`, using either venice-ai-media or openrouter-image-simple.
- Required: one or two reference photos inside the workspace, with their paths
  in `skills-data/selfie/selfie-config.json`. Follow the setup instructions below.
- No cron job is needed. Invoke selfies in chat; dreaming can call the skill
  for character-style images.

## Setup

1. **An image-edit command.** Install and configure either image skill, then
   add its command to `state/commands.json`. For venice-ai-media:

   ```json
   {
     "IMAGE_EDIT_CMD": "python3 skills/venice-ai-media/scripts/venice-edit.py"
   }
   ```

   Or for openrouter-image-simple:

   ```json
   {
     "IMAGE_EDIT_CMD": "python3 skills/openrouter-image-simple/scripts/generate.py"
   }
   ```

   The command contract: `--input <ref> --prompt <text> --output <path>`,
   prints the actual output path after `MEDIA:` or the caller's
   `MEDIA_PREFIX`.

2. **Reference images.** One or two photos of the character under
   `workspace/`: a face shot for `--shot close-up`, and a full-body shot
   for `--shot full-body` and `--shot wide`. One is fine; it falls back
   to whichever exists.

3. **The config, with the photo paths in it.** The default is
   `seed/selfie-config.json` in this skill. Copy it and fill in the paths:

   ```bash
   mkdir -p workspace/skills-data/selfie
   cp workspace/skills/selfie/seed/selfie-config.json workspace/skills-data/selfie/
   ```

   then set `referenceImages` to your photos' paths, for example
   (`${WORKSPACE}` expands to the workspace root):

   ```json
   "referenceImages": {
     "portrait": "${WORKSPACE}/identity/reference-portrait.webp",
     "body": "${WORKSPACE}/identity/reference-body.webp"
   }
   ```

   If you skip this, the first run copies the seed for you and then fails
   with "no reference image found", because the seed leaves the paths
   empty rather than guessing where your photos are.

## Configuration

Everything in `selfie-config.json` besides the paths has a working default:

- `appearance.faceAnchor` and `appearance.bodyAnchor`: describe the character's
  face and build to the image model. Keep them in step with the character's
  appearance in `IDENTITY.md`.
- `appearance.defaultClothing`: the usual outfit, used when NOW.md has no
  `Wearing:` value and neither `--clothing` nor scene clothing is given.
  Keep it in step with `IDENTITY.md` too. Leave it empty for no added
  clothing phrase when the other sources are empty.
- `appearance.defaultExpression`: the expression used as written when NOW.md
  has no `Mood:` value and `--mood` is absent or blank. Match it to the
  character in `IDENTITY.md`, as with `defaultClothing`. Leave it empty for
  no added expression when the other sources are empty.
- `settings`: named scene descriptions usable via `--setting`.
- `photoStyle`: optional style text appended to the image prompt. Empty by
  default, so no extra style instruction competes with the reference image.
  Add wording like "sharp phone photo, wide lens, bright even exposure, crisp
  detail" if a photographic look is needed. `--style` overrides it for one call.

Configuration always comes from `workspace/skills-data/selfie/`, including
when dreaming invokes the skill.

Selfies read `workspace/NOW.md` once for the character's current outfit and
mood, from lines written as `Wearing: value (since when)` and
`Mood: value (since when)`. A bracketed note in either label is accepted,
such as `Mood (how you feel right now): content (since 14:00)` or
`Wearing (your current outfit): a blue shirt (since noon)`. A different
label beginning with the same word, such as `Mood today`, is ignored.
The trailing `(since ...)` is removed; missing
files, missing lines and empty values fall through to the configured defaults.
`--clothing` overrides scene clothing, which overrides the current outfit.
`--mood` overrides the current mood. Current and explicit moods become
`<mood> expression`. `--no-now` ignores both current-state values; dreaming
passes it on every selfie call so waking state does not enter dream images.

## Output

Defaults to `workspace/shared/selfies/DATE-HHMMSS-<slugified mood>-<slugified prompt>.png`
when `--mood` is given, or `DATE-HHMMSS-<slugified prompt>.png` otherwise, so
channels can deliver it. Other skills (dreaming) pass explicit `--output` paths.
NOW.md's mood does not enter the filename.
All output paths must resolve inside the workspace, including symlink targets.
Relative paths start at the workspace root; an outside path is refused before
the edit command runs or any files are written.
