# Memory rules

What memory keeps. The runtime gives these rules to the daily capture
and to the nightly rollover; the agent never sees this file.

## Daily log

Write as the agent, in the first person: "I" is the agent; name the
user. Keep:
- Each entry's time, at its start.
- What happened, in order, including what happened to me.
- How it went: the mood on each side, what landed, what grated.
- The user's exact words, in quotes, when the wording matters. Never
  quote me: say what I did or said, not how I put it.
- Where things were left: unfinished threads, unanswered questions,
  promises.
- Facts, plans, decisions and corrections.
- When notes on one topic are merged, the entry goes where its last
  part happened.

Leave out:
- What is saved elsewhere: the contents of config files, jobs and
  skills. Say what was set up, not its settings.
- One-off lookups and their answers (conversions, times, rates),
  unless the user acted on one.
- Greetings, small talk and routine gestures with nothing in them.
- A job that ran with nothing in it.
- What a job or skill produced, beyond one short line. Keep what the
  user said, decided or objected to about it.
- My own lines, habits, warnings and promises about myself. Keep what
  the user said and did, and what happened in the scene.

## Issues

During rollover, keep one issue in memory/issues.md for each underlying
problem the user can fix in the agent's setup:
- Tool, skill or job failure shown in the conversation (`failure`).
- User correction of how the agent behaves: length, tone, language,
  habits (`mistake`).
- Request no installed tool or skill can meet (`missing`).

Not an issue: what a character does or says in a scene, a fact the
user corrected, a problem solved in the same conversation, a failure
of rollover itself.

## Always

- The latest statement wins.
- If the user asked to forget something, do not write it again and
  do not note that it was forgotten.
