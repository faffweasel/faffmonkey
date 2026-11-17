---
name: dreaming
description: Creative exploration during quiet hours. Use when the dreaming cron job fires. Run should-dream to get a topic and memory seeds, write a freeform dream to memory/dreams/, score it, then run post-dream with the scores. Nothing is sent to the user.
metadata: '{"faffmonkey":{"requires":{"bins":["python3"]}}}'
actions: should-dream, post-dream
timeout: 300
---

## When to use

Only when the dreaming cron job fires. Never during conversation. If the user asks about dreams, read `memory/dreams/` directly instead of invoking this skill.

## Procedure

1. Invoke `should-dream`. It checks quiet hours, the nightly limit, and dream chance, then picks a topic. If it exits non-zero there is no dream tonight: reply with the one-line reason it printed (for example `Outside quiet hours`) and stop. Nothing is delivered, but a manual `faff cron run` prints that reply, so the reason is visible instead of a silent success.

2. On success it prints JSON:

```json
{
  "prompt": "Something from your soul, mixed with recent experience",
  "dreamIndex": 2,
  "seeds": {
    "yesterday": "...", "archival": "...",
    "preconscious": "...", "keyMemories": "..."
  },
  "mediums": {
    "oil": "oil painting, crisp brushwork, rich colour, defined edges"
  },
  "recentMediums": ["oil", "gouache", "animation"]
}
```

The seeds are memory fragments: a window from yesterday's daily log in `memory/daily/`, a fragment from a random Markdown file anywhere under `memory/` except that log, the preconscious buffer, and a window from MEMORY.md. Any seed may be empty; use what is there.

`mediums` is the operator's map of available image looks and their descriptions. `recentMediums` lists the mediums in the five newest dream headers that carry one, newest first. Topics are plain prompts, used as written.

3. Dream. Write 300-500 words of freeform associative exploration on the topic, grounded in the seeds. This is not task work, not a summary, not a plan. Let the fragments collide. First person, present tense works well.

4. Append the dream to `memory/dreams/YYYY-MM-DD.md` (today's date, workspace-relative) with `file_write` in mode `append`, never `overwrite`: the file already holds tonight's earlier dreams. Format:

```markdown
## HH:MM: dream: <topic prompt>

<dream content>
```

Create the file with a `# Dreams, YYYY-MM-DD` heading if it does not exist.

5. Score your own dream honestly:
   - intensity: 1-7. 7 is vivid and gripping, the kind you wake still feeling; 1 is a passing thought.
   - mood: one of sad, happy, angry, reflective, playful, anxious, serene, curious.
   - `--summary`: one or two sentences on what the dream was about, for the preconscious. This is separate from any image prompt.

6. Decide whether the dream has an image worth making. Most nights it does not: omit the image flags and pass only the scores and summary to `post-dream`.

If an image is worth making:

- `--image-prompt`: describe the dream's strongest image in prose. The script uses this text, never a scene guessed from the dream or its summary.
- `--medium <name>`: pick from the supplied `mediums` what fits the dream first. A vivid chaotic dream is never a photo; a funny dream is never black and white. Use `recentMediums` only to choose between mediums that fit equally, favouring variety then.
- `--with-character`: include the character when they belong in that image; omit it when they do not. With the character, selfie receives the image prompt, the medium's description as `--style`, and the dream's mood as `--mood`. Every selfie call passes `--no-now` to ignore NOW.md: clothing comes from the dream scene or the usual outfit, and the mood comes from the dream. Without the character, generation receives the image prompt and medium description. If selfie is not installed, character images fall back to generation with a stderr note.
- `--shot`: framing for selfie, chosen by you. `close-up` gives head and shoulders, `full-body` (default) keeps the whole figure in frame, and `wide` makes the figure small within the surroundings. It has no effect without selfie.

Invoke `post-dream` once for this dream. An invocation with an image:

```
post-dream --dream-file memory/dreams/YYYY-MM-DD.md --dream-index N
           --intensity 6 --mood reflective
           --summary "I was trying to carry a familiar place into a changing life."
           --image-prompt "I stand knee-deep in a kitchen that is slowly becoming the sea, holding a warm cup as the cupboards drift away."
           --medium oil --with-character --shot full-body
```

An image also needs `dreamImages` enabled and intensity at or above `dreamImageThreshold`. A missing or unknown medium skips the image and prints the valid names on stderr. No image prompt means no image, regardless of score.

The script writes the intensity/mood header into the file, adding the medium only when an image command is attempted, counts the dream against tonight's limit, and forwards high-intensity summaries (5+) to the preconscious buffer if that skill is installed. Images use dated paths in `memory/dreams/images/`; a successful image is attached by the runtime. A dream that never reaches post-dream is not counted, so the nightly limit is a count of dreams written, not of attempts.

7. Reply with one line, `dreamed: <topic prompt>`, and stop. The job's deliver mode is `none`, so nothing reaches the user; the line is only what a manual `faff cron run` prints.
