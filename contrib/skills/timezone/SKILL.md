---
name: timezone
description: Multi-timezone conversion with DST handling, 12h/24h input, date-change indicators, and a diff command with scheduling advice. Use for any what-time-is-it-there or call-scheduling question.
metadata: '{"faffmonkey":{"requires":{"bins":["python3"]}}}'
actions: tz
---

## When to use

- "What time is it in [city]?" → `tz now <city>`
- "When is 3pm ICT in London?" → `tz 3pm hanoi london`
- "What time is that for me?" → convert into the user's zone; with no target zones the script defaults to their configured timezone
- "Time difference between Hanoi and London?" → `tz diff hanoi london`
- "Can I schedule a call at 9am UK time?" → `tz 9am london <user's zone>`, then use the diff advice

## Commands

```
tz now <tz1> <tz2> ...                          current time in zones (no args: user's zone)
tz <time> <from> <to> ... [--date YYYY-MM-DD]     convert a time (accepts 15:00, 3pm, 3:30pm, 15)
tz diff <tz1> <tz2> [--date YYYY-MM-DD]           clock/day difference + scheduling advice
```

Pass `--date` whenever the question is about a day other than today. The date is in the source zone, or the first zone for diff. Dated diff compares noon in that zone. An invalid date is refused.

City names, country names, and abbreviations resolve via aliases (hanoi, london, nyc, la, tokyo, kl, hk, utc, est, pst, cet, ...). Quote multi-word names ("new york", "ho chi minh"); names without an alias are tried as IANA cities with spaces read as underscores. Full IANA names always work. If a zone comes back "unknown timezone", retry with the IANA name (Region/City).

When the user names a shortcut ("office means Berlin"), add it to `skills-data/timezone/aliases.json` as `"office": "Europe/Berlin"`, keeping the entries already there.

## Interpreting output

- `[+1 day]` / `[-1 day]` markers mean the conversion crosses midnight; always mention this when scheduling.
- Abbreviations are fixed offsets all year: GMT UTC+0, BST UTC+1, EST UTC-5, EDT UTC-4, CST UTC-6, PST UTC-8, PDT UTC-7, CET UTC+1, AEST UTC+10. City and country names follow clock changes; do not manually adjust for DST.
- A missing time during a forward clock change is refused. A repeated time during a backward clock change is shown twice, with each occurrence labelled.
- diff reports a clock-time difference within 12 hours either way and marks any day difference. Its overlap advice uses the clock-time difference; pass it on when the question is about meetings.
- A broken `aliases.json`, including an entry naming an unknown or invalid zone, stops the script on every call. The error names the file and, for an invalid alias, the entry. Fix the file before retrying.
