---
name: vocab-practice
description: Vocabulary practice per language with typed answers, spaced reviews and daily nudges. A typed reply to an asked word is an answer for this skill. Use for vocab-practice cron jobs, sessions, corrections, hints, adding words, settings and progress.
metadata: '{"faffmonkey":{"requires":{"bins":["python3"]}}}'
actions: pick_word
---

## Each answer

1. Find the word you asked in
   `skills-data/vocab-practice/<language>/words.json` and take its `id` and
   `meaning`.
2. Decide the grade yourself: `right`, `close` or `wrong`. The script does
   not judge answers. Accept a correct meaning missing from the list and
   harmless spelling mistakes. "No idea" is wrong. If the user says how to
   mark it, use that.
3. Run `pick_word --language ja answer cat right --text "their reply"` once,
   with that word's `id` and the reply exactly as typed.
4. Send the returned `message` exactly as it is. It holds the result and the
   next question. Add nothing, unless the user also asked something: answer
   that first, above it.

If `answer` is refused, nothing was saved. Send the `message` you already
have from this turn. If you have none, run `pick_word --language ja ask` and
send its `message`.

A reply answers the word it fits. Replies can arrive late: if it does not
fit the open word but fits the last word, and you marked that close or
wrong, run `answer` again with the last word's `id`. That replaces the grade
and leaves the open question waiting. Otherwise it answers the open word. If
it is not an answer, reply to it and record nothing.
With two languages open, a reply answers the most recently asked. "Stop"
ends the session and records nothing. Never show a word's meaning before the
user has answered it.

## Starting

A cron nudge runs `pick_word --language ja ask`. If `kind` is `done`, return
only `NO_REPLY`; otherwise send `message` exactly as it is. A user session
runs the same command for the language they name, or the one in use, and
always sends `message`.

"Three more": `pick_word --language ja ask --count 3`, with the number they
asked for.

## Corrections and other replies

Send the returned `message` exactly as it is after each of these, except
`hint`.

- "Mark that wrong" (or right, close): `pick_word --language ja regrade wrong`.
- "Undo", or the last grade went to the wrong word:
  `pick_word --language ja undo`.
- Skip: `pick_word --language ja answer cat skip --text "their reply"`. It
  comes back tomorrow.
- Know: `pick_word --language ja answer cat know --text "their reply"`, only
  when the user says they know it. It never comes back.
- Hint: `pick_word --language ja hint`. Show only its `layer` and `value`.

## Words and setup

Each language has its own `words.json`. If there is none, ask what language
the user is learning, the language they learn from and what words they want.
Then write it, with every `meaning` in the language they learn from:

```json
{"words": [
  {"id": "cat", "word": "猫", "meaning": "cat",
   "phonetic": "ねこ", "transliteration": "neko",
   "example": {"sentence": "猫がいる。", "meaning": "There is a cat."},
   "notes": "A common noun."}
]}
```

Only `id`, `word` and `meaning` are required; IDs are unique and stable.
Add words only when the user asks ("add 駅 to Japanese"), keeping existing
IDs.

If the user does not learn from English, translate the script's phrases once.
Run `pick_word --language ja settings`, which writes
`skills-data/vocab-practice/ja/config.json`, then translate each value under
`phrases` in that file. Keep `{date}` and `{word}` as they are. `date`
is a date format: `%-m月%-d日` gives 12月22日.

Each language gets one cron job at its own time, with `"session": "agent"`
and this prompt, with the language's code and name filled in:

```
Run vocab-practice pick_word --language <code> ask for <name>. If done, return only NO_REPLY. When the user replies, load vocab-practice with skill_invoke and grade the reply with its answer command.
```

## Settings and progress

- Daily limits: `pick_word --language ja settings --review-limit 25 --new-limit 5`.
- "Stop showing romaji": `pick_word --language ja settings --hide transliteration`.
  `--show phonetic` brings a reading back.
- Show the settings: `pick_word --language ja settings`.
- Counts: `pick_word --language ja progress`.
- Latest answers: `pick_word --language ja history --limit 5`.
- Clear that language's progress: `pick_word --language ja reset --confirm`.
  Ask first.
