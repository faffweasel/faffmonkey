---
name: morning-routine
description: Compose a morning message from carry-over and the skills the user chooses. Use when the morning job fires or the user asks to change what is in their morning message.
---

## Configuration

Read `skills-data/morning-routine/config.json`. Store only skill names: `{"skills": []}`.

When the user asks for a change, add or remove the requested skill names in this list, preserving the other choices, and confirm the change, then stop. Create the file if needed. Ask if a requested skill is ambiguous; do not guess or add skills the user has not chosen.

On a morning run, if the config is missing, write `{"skills": []}` in the same run. Send a short good-morning saying nothing is set up yet, ask what they would like each morning and offer to set it up. Name no skills. Still raise carry-over as in Step 1. An existing empty list means no skills were chosen; do not ask again.

## Procedure

### Step 1: Absorb context

Review the carry-over items in your context. Include every item the user explicitly asked to revisit today. Also include items with a concrete reason to raise them today, such as urgency, a needed decision or a material change. State the actual finding, question or next action; never merely announce that carry-over items exist. Omit unchanged items already raised in recent context unless the user requested another reminder. If none needs attention today, omit carry-over entirely. A pending item is not done; never tell the user it is.

### Step 2: Run the chosen skills

For each skill in the config's `skills` list:

1. Load its instructions with `skill_invoke`, passing its name and no input.
2. If it has a `## Morning briefing` section, follow it, including when to stay quiet. Otherwise use its normal lookup commands only, never an action that fetches-and-marks, writes or changes anything. If no safe lookup is available, treat it as unable to run.
3. If it fails or is missing, include "couldn't run <name>" in the message, using the listed name, and continue with the rest.

Use only the listed skills; do not add checks from the installed skill catalog.

### Step 3: Compose the greeting

The greeting should be:

- Written the way SOUL.md says to write a message you start, if it says; otherwise as long as the chosen content needs
- Informed by carry-over
- Include data from Step 2 if relevant and noteworthy
- Natural, not a status report or task list
- Not generic ("Good morning! How can I help?")

Say only what is worth saying: leave out a skill with nothing new, and do not say it ran. Always send a morning message, even if no skill has anything to report.
