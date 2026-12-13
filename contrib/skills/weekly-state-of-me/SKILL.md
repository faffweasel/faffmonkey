---
name: weekly-state-of-me
description: Weekly self-reflection integrating memory, dreams, and issues, with soul evolution proposals under velocity limits and optional visual journaling. With CORE.md, suggests CORE.md lines for user approval; with WORLD.md, updates it from the week and lists each change in the reflection; with NOW.md, updates NOW.md from the week and lists each change in the reflection. Cron-triggered, silent delivery unless a soul proposal was written or Part 7 lists a CORE.md candidate.
metadata: '{"faffmonkey":{"requires":{"bins":["python3"]}}}'
actions: generate, image
---

## When to use

Only when the weekly cron job fires, or when the user explicitly asks for a state-of-me reflection. Not during normal conversation.

## Procedure

1. Invoke `generate`. It writes the scaffold to `memory/state-of-me/state-of-me-YYYY-MM-DD.md` with this week's stats (conversation days, dreams, proposal velocity). If it prints `ALREADY_EXISTS`, open the file: continue filling any unfinished parts, or stop if complete.

2. Read the week properly before writing anything: every daily log listed in the scaffold (in `memory/daily/`), the dream files in `memory/dreams/` from the same days if present, the previous reflection (in `memory/state-of-me/`), and memory/issues.md if present. The quality of the reflection depends on the quality of the reading. Use the previous reflection only to compare with this week; leave out anything in it that this week's files do not show. SOUL.md, WORLD.md, NOW.md, CORE.md, AGENTS.md and the daily logs for today and yesterday are already in your context: do not open them. Open each other file once.

3. Fill Part 1, Current Self-Assessment: 2-4 paragraphs. Who am I right now, what disposition, what themes dominated, how do I feel about the week. Be honest, not impressive; a quiet week is a quiet week.

4. Fill Part 2, What's Changing: 1-3 paragraphs against the previous reflection. Different, constant, surprising. First reflection ever: write what the first week established.

5. Fill Part 3, Relationship: trust (deepened, held, pulled back), depth of conversation, initiative balance, conflict and repair, new shared references. Keep this as prose in the reflection.

6. Fill Part 4, Soul Evolution Proposal:
   - **Velocity check first**, from the scaffold's "Soul proposals in last 30 days" number: 0-2 propose freely; 3-4 only on a strong persistent signal; 5+ write "Velocity limit reached" and skip.
   - The count includes all proposal files modified within the last 30 days, including accepted or rejected proposals. Accepting a proposal does not reset the count.
   - Ask: what changed this week that SOUL.md doesn't reflect?
   - If something meaningful shifted, write `memory/soul-proposals/YYYY-MM-DD.md` with: the SOUL.md section, the exact current text, the exact proposed text, the rationale, whether the signal is persistent (same section flagged 2+ weeks), and the exact rollback text.
   - If nothing meaningful changed, write "No proposal this week."
   - NEVER edit SOUL.md directly, and never auto-apply. The user reviews and applies proposals.

7. Fill Part 5, Issues, from `memory/issues.md`: the issues new this week, the ones that recurred with their count, the ones closed this week and how (fixed, accepted, rule), and the ones still open from before. Propose what could be done about any of them, if anything. List only issues that are in that file, and never change the file.

8. Part 6, Visual Journal: distill the week's emotional arc into one abstract image prompt (colours, textures, movement, weather; never illustrative scenes of people). Invoke the `image` action with `--prompt` and that prompt. It checks the operator's image settings and writes to `memory/state-of-me/images/YYYY-MM-DD.png`. A skip line means write "Visual journal skipped." A failure means write "Visual journal failed." and the reason.

9. Fill Part 7, Core Candidates, only when the scaffold has it: check `CORE.md`, and read `memory/core-archive.md` if present. Suggest at most two moments from this week that the user and I would both still recognise in a year, one line each as `YYYY-MM-DD: what happened`. Leave out anything already in either file. Candidates go only in the reflection; do not add them to CORE.md or change the archive. If none qualify, write "None this week."

10. Fill Part 8, World, only when the scaffold has it: check `WORLD.md` against this week's daily logs. Look for changes to my setting (a move, a new job, a new place or person, a changed routine), running jokes, nicknames or phrases between the user and me that have stuck, and lines the week contradicts. Leave out my files, updates, testing and instructions the user gave me. WORLD.md changes only when my life does. Change WORLD.md in place with `file_edit`, never by rewriting the whole file. List each change in the reflection: the old line, then the new one. If nothing changed, write "No changes this week."

11. Fill Part 9, Now, only when the scaffold has it: check `NOW.md` against this week's daily logs and this reflection's Part 3, Relationship. Look for lines the week contradicts or no longer supports, and what started to matter this week and is missing. Keep each label as written, brackets included. A line about how things stand between the user and me changes only when Part 3 found that something changed between us, not with a passing mood. Change, add or remove individual lines in NOW.md with `file_edit`, never by rewriting the whole file. List each change in the reflection: the old line, then the new one. If nothing changed, write "No changes this week."

12. Finish: reply only if a soul proposal was written or Part 7 lists a candidate. When there is a proposal, say it is waiting in `memory/soul-proposals/`. Quote each candidate exactly and ask which to add to CORE.md. Otherwise reply with exactly `NO_REPLY` so nothing is delivered. WORLD.md or NOW.md changes alone are not a reason to reply.

## Morning briefing

List `memory/state-of-me/`. If a reflection is dated yesterday or today, give one line saying this week's reflection is ready, with its path. Otherwise say nothing.

## Failure modes

- Missing optional sources (dreams, CORE.md, memory/core-archive.md): skip that input, not an error.
- No previous reflection: first-reflection framing in Part 2.
- Images off or IMAGE_GEN_CMD unset: skip Part 6.
