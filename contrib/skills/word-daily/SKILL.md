---
name: word-daily
description: Daily vocabulary with SM-2 spaced repetition for any language pair. Picks one word per day; the user scores it 0-5 and hard words resurface sooner. A bare 0-5 reply after the daily word is its score: run `pick_word --feedback last N`, N being that number. Use for the daily word cron, when the user asks for today's word, replies with a score, or asks about learning progress.
metadata: '{"faffmonkey":{"requires":{"bins":["python3"]}}}'
actions: pick_word
---

## No word list yet

If `pick_word` reports a missing list, ask the user which language they are
learning and which language they learn from. Generate about 300 practical
words for their pair and write `skills-data/word-daily/words.json` using
this schema. Keep an existing list.

```json
{
  "_meta": {
    "learning_language": "Spanish",
    "bridge_language": "English",
    "levels": ["beginner", "elementary", "intermediate"]
  },
  "words": [
    {"id": "g01", "word": "hola", "translation": "hello",
     "pronunciation": "OH-la", "category": "greetings",
     "level": "beginner", "notes": "optional usage note"}
  ]
}
```

## Daily word

1. `pick_word` returns JSON: the word, translation, pronunciation, notes, a `languages` object naming the learning and bridge languages, `total_sent`, and the selection `reason`: new, review, review_hard (a word the user could not recall), or already_sent (today's word was already sent; show the same word again, never a different one).

2. Compose the message in the bridge language. Format:

   **[word]**
   Pronunciation: [pronunciation]
   Meaning: [translation]

   Example: [one natural sentence in the learning language using the word]
   = [translation of the example into the bridge language]

   [Usage note or cultural context from `notes`, 1-2 sentences, only if the word has one]

   Reply 1-5 (1 = no idea, 5 = already know) or 0 to skip

3. The example sentence must be natural and conversational, something the user would actually encounter, matched to the word's level. Not a textbook drill.

4. One word per day. Never send a replacement, even after a 0 or 5 score.

**First message only** (`total_sent` is 1): append an explainer of the scoring scale, written in the bridge language: 1 = no idea (back tomorrow), 2 = hard, 3 = ok, 4 = easy (each time you recall a word the gap before it returns grows, faster for easier scores), 5 = already know (a month or more), 0 = skip permanently.

## Handling a score reply

When the user replies with a bare number 0-5 shortly after a word was sent:

1. Run `pick_word --feedback last <score>`. The state file tracks the last word sent, so no id lookup is needed; the daily word was sent from a different session and `--history` only lists words already scored.
2. Acknowledge in one short phrase in the bridge language, mentioning when it will return, from `interval_days` ("back in 6 days"). Nothing more.

## Progress questions

- "How's my vocab going?" → `pick_word --stats`, summarise counts by status and due-for-review.
- "What were the last few words?" → `pick_word --history 5`.
- "Skip all the food words" → no bulk action exists; explain scores of 0 skip individual words.
