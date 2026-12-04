---
name: morning-routine
description: Daily startup: read carry-over items, check preconscious buffer, gather data from overnight cron jobs, and compose a morning greeting for the user. Triggered by cron. Customise this skill's procedure to add your own morning checks.
---

## Procedure

### Step 1: Absorb context

Review the carry-over items in your context. Include every item the user explicitly asked to revisit today. Also include items with a concrete reason to raise them today, such as urgency, a needed decision or a material change. State the actual finding, question or next action; never merely announce that carry-over items exist. Omit unchanged items already raised in recent context unless the user requested another reminder. If none needs attention today, omit carry-over entirely. Let preconscious buffer items colour your awareness without announcing them explicitly.

### Step 2: Check overnight data

Gather morning-relevant data from installed skills. Do not assume any particular skill is present: work from the skills actually available to you and skip anything missing without comment.

- Invoke installed skills that produce morning data (weather, calendar, digests, and similar). Skip skills that have their own scheduled delivery (word-daily, reminders): the briefing does not duplicate output the user gets on another schedule.
- Check `skills-data/` for files written by overnight cron jobs (digests, dream logs, watch reports) with fresh timestamps.

A missing source is normal, never an error. Compose from whatever is present.

### Step 3: Compose the greeting

The greeting should be:

- Brief (1-3 sentences)
- Informed by carry-over and preconscious state
- Include data from Step 2 if relevant and noteworthy
- Natural, not a status report or task list
- Not generic ("Good morning! How can I help?")
