---
name: calendar
description: Read-only calendar viewer for ICS files and subscription URLs. Use for what's-on-today, meetings-tomorrow, next-seven-days, and when-is-my-next-event questions.
metadata: '{"faffmonkey":{"requires":{"bins":["python3"]}}}'
actions: cal
---

## When to use

- "What's on today?" → `cal today`
- "Any meetings tomorrow?" → `cal tomorrow`
- "What's on this week?" → `cal week` (today and the next six days)
- "What's happening on the 20th?" → `cal on 2026-05-20`
- "When's my next meeting?" → `cal next`
- "What's on now and next?" → `cal next`

This skill is read-only. If the user asks to add, move, or cancel an event, say so and point them at their calendar provider.

To add or change sources, read the Config section of `skills/calendar/HUMAN.md`, write `skills-data/calendar/calendars.json`, then run `cal list`.

## Morning briefing

Run `cal today --json`. Mention today's events; stay quiet if there are none.

## Commands

```
cal today|tomorrow [--json]
cal week [--json]    today and the next six days
cal on YYYY-MM-DD [--json]
cal next [--json]
cal refresh          force re-fetch of URL calendars
cal list             configured calendars with event counts
```

`cal next` shows `Now:` (timed events running now, and all-day events under way today) and `Next:` (the first other event starting at or after now, within 90 days). A part with nothing in it is left out.
`cal next --json` returns `{"now": [<event>, ...], "next": <event> or null}`, each event with the same fields as the other commands' JSON.

Times display in the user's timezone; one-day all-day events show `[all day]`, and all-day events lasting more than one day show their last day, for example `[all day, to Fri 07]`. Events with exotic recurrence rules are skipped with a warning on stderr. DURATION and RDATE are ignored without a warning: an event with no DTEND shows as one hour (one day if all-day), and extra dates added by RDATE are missing. If the user insists an event is missing or wrong, mention these limits and suggest checking the provider.

## Answering

- Summarise, don't dump: lead with the count and the next relevant event, then the list.
- Mention gaps when useful ("nothing until 14:00, your morning is clear").
- If a file-type calendar looks stale, remind the user it only updates when they re-export the ICS (see HUMAN.md).
