# venice-ai-media: setup and configuration

Image generation, editing, upscaling, and image-to-video via Venice AI.
Stdlib only, no pip packages.

## After installation

- Check the models available to your account with `--list-models` on the
  image, edit or video action and choose models your account supports.
- Review `image.safe_mode` and `edit.safe_mode` in
  `skills-data/venice-ai-media/config.json`: the maturity setting defaults
  to `true` for both generation and editing.
- Optional integration: set IMAGE_GEN_CMD and IMAGE_EDIT_CMD in
  state/commands.json so other skills can use this image provider.
- Ask your agent to explain the command settings, then add them yourself
  using the "As the media provider for other skills" section of HUMAN.md.
  The agent cannot edit state/commands.json.

## Setup

1. Get an API key at venice.ai/settings/api and add to `state/.env`:

   ```
   VENICE_API_KEY=...
   ```

   Then run `docker compose up -d`.

2. Verify by asking the agent to generate a test image.

## As the media provider for other skills

To make Venice the image backend for command-seam consumers such as
weekly-state-of-me, add to `state/commands.json`:

```json
{
  "IMAGE_GEN_CMD": "python3 skills/venice-ai-media/scripts/venice-image.py",
  "IMAGE_EDIT_CMD": "python3 skills/venice-ai-media/scripts/venice-edit.py"
}
```

Both accept the seam contract (`--prompt/--output`, edit adds `--input`) and
print the output path for the skill that called them.

## Configuration (optional)

Models and safe-mode defaults live in `skills-data/venice-ai-media/config.json` (same
pattern as openrouter-image-simple):

```json
{
  "image": { "model": "qwen-image-3", "safe_mode": true },
  "edit": { "model": "firered-image-edit-1.1", "safe_mode": true },
  "video": { "model": "wan-3-0-image-to-video" }
}
```

That file is created on first run by copying the skill's
`seed/config.json`, and is the only config the scripts read after that.
Edit it, not the seed: the seed is never consulted again, and changing
anything in the installed skill directory only makes `faff update`
report the skill as modified. No model id lives in code. `--model` on
venice-image, venice-edit or venice-video overrides per call. Venice's catalogue moves quickly and
varies by account tier, so run `--list-models` on venice-image,
venice-edit, or venice-video and pin what your tier actually offers.

`safe_mode` must be a JSON boolean: `true` enables Venice's maturity
setting, `false` disables it. Both generation and editing default to
`true` when the key is absent. Both commands accept
`--safe-mode` and `--no-safe-mode` to override config for one call.

Video has no equivalent documented maturity control.

## Notes

- Default output directory is a flat `workspace/shared/media/<command>/`
  (filenames are timestamped). Every generated or edited image appends a
  `{time, file, model, prompt}` line to `prompts.jsonl` beside it, so
  the folder stays browsable with its prompts on record.
- Video generation costs more and takes minutes; check Venice pricing.
