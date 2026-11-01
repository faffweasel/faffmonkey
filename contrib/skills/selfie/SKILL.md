---
name: selfie
description: Generate consistent character images from a reference photo. Mood-aware, setting-aware. Use when the user asks for a photo, selfie, or picture of you, or when another skill needs a character image.
metadata: '{"faffmonkey":{"requires":{"bins":["python3"],"env":["IMAGE_EDIT_CMD"]}}}'
actions: selfie
timeout: 600
---

## When to use

- The user asks for a photo, selfie, or picture of you ("send a selfie", "what do you look like right now")
- A dream or journal entry warrants a character image (called with an explicit `--output` path)

## Invocation

```
selfie --prompt "reading on the sofa, warm lamp light" --mood tired --shot close-up
selfie --prompt "at a night market, neon lights" --mood playful --shot full-body
selfie --prompt "in a forest clearing" --shot wide --output memory/dreams/images/dream1.png
```

Arguments:

- `--prompt` (required): scene description. Write it as where you are and what you are doing. Mentioning clothing works ("wearing a yellow raincoat").
- `--mood`: the character's expression in any words, picked from the conversation. Omitted or blank means the configured `appearance.defaultExpression`, used as written; if missing or empty, no expression is added.
- `--shot`: the framing; you choose it. `close-up` (default) gives head and shoulders; `full-body` keeps the whole figure in frame; `wide` makes the figure small within the surroundings.
- `--setting`: a named setting from `settings` in `skills-data/selfie/selfie-config.json`.
- `--clothing`: overrides clothing in the prompt and `appearance.defaultClothing`. Without it, clothing named in the prompt wins, then the configured usual outfit. If neither is set, no clothing phrase is added.
- `--style`: overrides the configured photo style.
- `--output`: output path inside the workspace; relative paths start at the workspace root. Paths resolving outside it, including symlinks, are refused. Otherwise files land in `shared/selfies/`.

The script prints a `MEDIA:` line on success; the image is attached to your reply automatically. Describe the moment in a sentence when you send it, do not narrate the generation process.

Mood examples, other words are fine:

- Core: happy, sad, angry, afraid, disgusted, surprised
- Calm or low: serene, content, reflective, wistful, tired, bored, numb, lonely
- Lively: playful, excited, amused, curious, determined, focused, confident
- Uneasy: anxious, nervous, embarrassed, ashamed, guilty, jealous, irritated, frustrated, contemptuous
- Warm: affectionate, tender, longing, flirtatious, proud, grateful

## Choosing mood, scene and shot

Match the current conversation: its time of day, its emotional register, anything the user just mentioned. A selfie that references the conversation ("still at my desk with the tea you told me to make") lands better than a generic portrait.

Choose the expression from that conversation and pass it with `--mood`, or omit it for the configured default. Choose `--shot` to suit the moment: close-up for the face, full-body for the outfit or pose, wide when the surroundings matter. Scene keywords do not choose the expression or shot.
