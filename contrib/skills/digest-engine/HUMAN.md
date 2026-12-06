# digest-engine: setup and configuration

Multi-topic news/feed digests: reliable RSS/Atom parsing, dedup across runs,
agent-side filtering, delivery on your schedule.

## After installation

- Configure the topics, sources and filters you want in your digests.
- Required for automatic delivery: a separate cron job for each digest.
- Ask your agent: "Set up my digest topics, sources, filters and delivery
  times; use cron-manager and reuse existing digest jobs if present."
- Or configure the digests and jobs yourself using the Setup section of
  HUMAN.md.

## Setup

1. Tell the agent what to watch and it writes
   `workspace/skills-data/digest-engine/digests.json` itself, or create
   the file by hand:

   ```json
   {
     "digests": [
       {
         "name": "Example Weekly",
         "sources": {
           "rss": ["https://www.reddit.com/r/programming/.rss"],
           "web_search": ["your topic news"]
         },
         "filter": "Describe what to include and what to skip. Be specific, the agent uses this to decide what makes the cut.",
         "days": 8,
         "max_items": 5
       }
     ]
   }
   ```

2. Add a cron job per digest to `workspace/config/jobs.json`, or ask the
   agent to add it with cron-manager:

   ```json
   {"id": "digest-example-weekly", "schedule": "0 9 * * 1", "prompt": "Process the 'Example Weekly' digest: follow skills/digest-engine/SKILL.md.", "session": "agent", "deliver": {"mode": "announce", "channel": "last"}}
   ```

   `session` must be `agent`, as the run invokes the skill and searches
   the web. Without `deliver` the digest goes nowhere; put a channel name
   in place of `last` to send it to one channel. A run with nothing worth
   sending sends nothing; a feed or search that fails is named in the
   message.

3. Verify with `feed_fetch --list`.

## Notes

- The `filter` text matters more than the sources. Write it like you'd brief
  an editor: what you care about, what bores you.
- `max_items` is the most items one digest sends; no limit if left out.
- Digests with `web_search` entries need web search set up: run
  `faff setup search`.
- `days` is the freshness window per digest (2 for daily, 8 for weekly;
  7 if omitted). It applies to RSS items in the script and is what the
  agent is told to hold web search results to. Keep it in `digests.json`,
  not in the cron job's prompt: the prompt should only say
  "follow skills/digest-engine/SKILL.md", so that changing the skill
  changes every digest.
- Each item is reported once, by the scheduled job, and an item it drops
  is not offered again. Asking the agent what's new does not count, so
  the next digest still includes it. Items and URLs are remembered for 90
  days after their last appearance, separately for each digest, in
  `skills-data/digest-engine/seen/`; delete a digest's file (or use
  `--reset`) to clear its history after config changes.
- Composed digests land in `workspace/shared/digests/`.
