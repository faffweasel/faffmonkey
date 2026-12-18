# vocab-practice: setup and configuration

Practise vocabulary by typing meanings in your own language. Each learning
language has its own list, spaced reviews, settings and daily nudge.
Sessions can start at any time, with one question per message.

## After installation

- Tell the agent your learning language, the language you learn from and
  what words you want. It writes a separate list for each language.
- Required for automatic daily delivery: one cron job per language, each
  with its own time and a prompt naming its language. Installation creates
  neither lists nor jobs. On-demand sessions need no job.
- Ask your agent: "Set up vocab-practice for Japanese at 08:00 and Spanish at
  19:00; use cron-manager and reuse each language's existing job if present."
- Or configure the wordlist and job yourself using the Setup section of
  HUMAN.md.

## Setup

1. Agree a stable ID for each language, for example `ja` and `es`. Ask the
   agent to prepare the words you want, or write the list yourself at
   `workspace/skills-data/vocab-practice/ja/words.json`:

   ```json
   {"words": [
     {"id": "cat", "word": "猫", "meaning": "cat",
      "phonetic": "ねこ", "transliteration": "neko",
      "example": {"sentence": "猫がいる。", "meaning": "There is a cat."},
      "notes": "A common noun."}
   ]}
   ```

   Only `id`, `word` and `meaning` are required. The other fields are
   optional. Keep IDs unique and stable. No level, category or pronunciation
   fields are used. New lists show both reading layers by default.

2. If you do not learn from English, write the meanings in the language you
   learn from and ask the agent to translate the vocab-practice phrases, such
   as "next review tomorrow", into it. This is done once per language you
   practise. They are saved under `phrases` in that language's `config.json`,
   which you can edit by hand.

3. For daily nudges, ask the agent to use cron-manager, or add a job to
   `workspace/config/jobs.json`, preserving other jobs:

   ```json
   {
     "id": "vocab-practice-ja",
     "schedule": "0 8 * * *",
     "session": "agent",
     "prompt": "Run vocab-practice pick_word --language ja ask for Japanese. If done, return only NO_REPLY. When the user replies, load vocab-practice with skill_invoke and grade the reply with its answer command.",
     "deliver": {"mode": "announce", "channel": "last"},
     "enabled": true
   }
   ```

   Use one job per language, each at its own preferred local time. For
   Spanish, use ID `vocab-practice-es`, schedule `0 19 * * *`, and a prompt
   naming Spanish with `--language es ask`. Use `session: "agent"` so the
   job can invoke the skill. Leave `require_reply` unset or false: when
   nothing is waiting, a nudge sends no message.

## Use and maintenance

- Start with "Practise Japanese". Type a meaning; the agent grades it right,
  close or wrong. Feedback and the next question arrive together without
  asking you to continue each time. Stop whenever you like, or request a
  count such as "three more". Answering a daily nudge starts the same session.
- "No idea" records a wrong answer and shows the meaning before moving on.
- "Skip" shows the meaning and defers the word until tomorrow.
- "Know" retires a word only when you say so.
  Ask for a hint when needed; an assisted right answer is recorded as close.
- Say "mark that wrong" (or right) to change the last grade, or "undo" to
  take back the last answer and be asked that word again. Both reach only
  today's last answer.
- Ask "stop showing romaji for Japanese" or "show phonetic for Spanish".
  Ask to change the daily limits per language: 25 reviews and 5 new words
  by default. Settings live in each language's `config.json`, for example
  `workspace/skills-data/vocab-practice/ja/config.json`, which you can
  edit by hand.
- Ask "add 駅 to Japanese" to extend a list. The agent does not add words on
  its own.
- Progress and verbatim answer history live in each language's `state.json`.
  `pick_word --language ja reset --confirm` resets only Japanese progress,
  keeping its list and `config.json`.
