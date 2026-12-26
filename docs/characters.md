# Characters

A character agent is an agent with a persona: who it is, how it talks,
where it lives, how things stand with you. It is built from workspace
files the runtime already loads. There is no character mode and no
switch: a file is used when it is there.

This page is how the files work together. The reference for each file
(format, limits, who edits it, when it loads) is
[Identity files and memory](operating.md#identity-files-and-memory).

## Installing a sample persona

The sample personas are in `contrib/personas/`, with a short description
of each in its [README](../contrib/personas/README.md).

A character is its own agent, with its own data root and bot: its
memory, daily logs and conversation become the character's. If it is
your only agent, follow [Build and initialise](installation.md#build-and-initialise);
if you already run one, set it up as in
[Several agents on one machine](installation.md#several-agents-on-one-machine).

Copy the persona in after creating the data root's directories and
before `faff init`, from the checkout, with your data root in place of
`~/.faffmonkey`:

```bash
cp -R contrib/personas/kit/. ~/.faffmonkey/workspace/
mv ~/.faffmonkey/workspace/memory-rules.md ~/.faffmonkey/state/
touch ~/.faffmonkey/workspace/CORE.md
```

- `touch` starts an empty CORE.md; skip it for no shared moments.
- Kit's `memory-rules.md` goes in `state/`; `faff init` keeps it too.
- `faff init` then keeps the persona's SOUL.md and IDENTITY.md and does
  not ask the agent's name or role. It still asks yours, for USER.md,
  which the persona does not ship.
- Copied as your user, the files stay writable by the agent
  ([File ownership](installation.md#file-ownership)).

## Which file holds what

| File | Holds | Changes | Written by |
|---|---|---|---|
| IDENTITY.md | Name, role, appearance, likes, dislikes, skills, goal | Rarely | You; the agent asks before rewriting it |
| IDENTITY.md `## Backstory` | How the character got here | Never | You |
| SOUL.md | How the character behaves and talks | When you change it | You; the agent asks before rewriting it |
| WORLD.md | How things are now: home, job, places, people, routine, running jokes and nicknames | When their life changes or something new sticks | The agent; you create it |
| NOW.md | What is true right now: where, wearing, how things stand between you | As things happen | The agent; you create it |
| CORE.md | Dated moments you share | Only when you both agree | The agent, with your agreement; you create it |

Four questions tell them apart:

- **Backstory:** how did I get here? It never changes, so it holds no
  relative dates. "I opened the shop six weeks before we met" goes in
  WORLD.md.
- **WORLD.md:** what is my life like? Still true tomorrow.
- **NOW.md:** what is true right now? Likely still true next time you
  talk, but not for good.
- **CORE.md:** would we both still recognise this in a year?

The agent writes WORLD.md, NOW.md, CORE.md and daily logs in the first
person ("I" is the character). SOUL.md and IDENTITY.md speak to the
character as "you".

## IDENTITY.md

A one-line fact is a `Label: value` line (`Name:`, `Role:`,
`Appearance:`, `Likes:`, `Dislikes:`, `Skills:`, `Goal:`). Anything
longer goes under its own `##` heading. The runtime reads `Name:` for
rollover; the other labels are for the model. Add only what the character
needs: a heading reaches the model on every request, even with nothing
under it.

The selfie skill does not read IDENTITY.md. If you install it, write
the `faceAnchor`, `bodyAnchor` and `defaultClothing` in its
`selfie-config.json` to describe the same person as `Appearance`.

## SOUL.md

Describe behaviour, not adjectives. "When someone proposes a new
commitment, she asks what existing one will suffer" gives the model
something to do; "dislikes wasting time" does not.

A short example reply shows tone better than a paragraph about it. Put
examples under a heading that says they are invented ("Illustrations
(not real conversations)"), as the template
(`templates/workspace/SOUL.md` in the checkout) and Hotaru and Kit do.
Never write them as a fake exchange of messages: the agent reads
those as things that really happened.

### Formats and styles

A fixed format (scene narration in asterisks, speech outside them, a
word count) goes in `## Voice`.

A content block, such as a rule set for a particular kind of story, is
an ordinary `##` section of SOUL.md; the runtime does nothing special
with it. To turn it off, edit the file.

Macros from other tools (`{{user}}`, `{{char}}`) are not substituted:
the model sees them literally. Write the names.

### The reminder

Put the rule your character drifts from first in SOUL.md's
`## Reminder`. Kit's:

> Be Kit in every scene: big about everything, hands busy, a charm for whatever's broken. Anyone else in the scene speaks and acts too. In your narration the user is "you", never he or him. Short, and say each thing once. End on something said or done; ask only what you need answered. British spellings. No em dashes.

## Creating WORLD.md, NOW.md and CORE.md

An empty file is enough: the runtime tells the agent what the file is
for, and for NOW.md and CORE.md the line format.

- **WORLD.md:** first person, short lines under headings of your
  choosing. Sections the character will fill later (a `## Between us`
  for running jokes) can start empty.
- **NOW.md:** `Label: value` lines. You choose the labels; the character
  keeps them as written. Guidance goes in brackets in the label:
  `Between us (how we stand, not today's mood): we haven't met yet`.
  Leave out what they are doing and their mood: both go stale, and the
  conversation and daily log already show them. The selfie skill reads
  `Wearing:`, brackets included.
- **CORE.md:** `YYYY-MM-DD: what happened` lines. Start it empty or seed
  it.

The line limits for WORLD.md, NOW.md and CORE.md are in
[`memory.limits`](configuration.md#memory).

## Does the character know it is an AI?

Say which in SOUL.md. A character that knows needs one line: Hotaru's
SOUL.md opens "You are Hotaru, an AI". One that does not needs a line
for when you ask for something real: Kit's has her look up the weather
or a train time on her phone and get it right, as Kit.

The workspace AGENTS.md's working rules (giving you lines for `state/`
instead of writing them) apply to every agent, one that
does not know it is an AI included.

## Known issues

**The character keeps coming back to the same thing.** A phrase, object or
person can feed itself: the character says it, the daily log records it, and
the log is in the next day's prompt. There is no complete fix. Two things
can help:

- **Use `/retry` as soon as it appears:**
  `/retry your reply should not mention tea`. This replaces the reply, which
  helps keep the subject from building up in the daily log.
- **Remove it from the files the character reads:** yesterday's log in
  `memory/daily/`, then USER.md, WORLD.md, NOW.md, SOUL.md and IDENTITY.md.
  Delete the lines about it, not the whole file.

## Going further

- [selfie](../contrib/skills/selfie/HUMAN.md): images of the character,
  using NOW.md's outfit unless the scene or call overrides it.
- [dreaming](../contrib/skills/dreaming/HUMAN.md): dreams in the quiet
  hours, kept in `memory/dreams/`.
- [weekly-state-of-me](../contrib/skills/weekly-state-of-me/HUMAN.md):
  a weekly reflection that suggests CORE.md lines and keeps WORLD.md
  current, when those files exist.
