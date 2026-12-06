# reminders: setup and configuration

"Remind me to X at Y" with stdlib natural-language time parsing. Reminders
live in `workspace/skills-data/reminders/reminders.json`; delivery rides
the cron system.

## After installation

- Required for automatic delivery: one shared `reminder-check` cron job
  checks all saved reminders, normally every five minutes. Adding a reminder
  saves its due time; it does not create a delivery job.
- Ask your agent: "Check reminder delivery is scheduled on this channel;
  use cron-manager to add the reminder-check job if missing."
- Or add the job yourself using the Setup section of HUMAN.md.

## Setup

1. Install the skill.
2. Add the delivery job to `workspace/config/jobs.json` (or ask the agent to
   do it via cron-manager), with `channel` set to your channel name
   (telegram, discord):

   ```json
   {
     "id": "reminder-check",
     "schedule": "*/5 * * * *",
     "skill": "reminders",
     "session": "none",
     "deliver": { "mode": "announce", "channel": "telegram" },
     "enabled": true
   }
   ```

   Every 5 minutes the check runs with zero LLM cost; due reminders are
   sent straight to your channel, and quiet runs deliver nothing (the
   script prints `NO_REPLY`, which cron suppresses). With `*/5`, a 9:00
   reminder normally arrives by 9:05. It is later while another job runs,
   and one that comes due while the agent is down goes out at the first
   check after it restarts. A failed send is retried as for any job
   (`docs/operating.md`, Cron); a restart before it succeeds loses it.

3. Timezone comes from `workspace/config/location.json`
   (`current.timezone`, IANA name), falling back to the agent's TZ.

## Notes

- `scripts/run.py` (what `session: "none"` cron jobs invoke) delegates to
  `remind.py check`.
- Fired one-shot reminders are removed; recurring reminders advance.
- Each fired reminder also drops an `occasion` trigger in `triggers/`,
  so the heartbeat's next wake can comment on it with the current
  readings in front of it ("skip the run, 35C and rain by four").
  Delivery does not wait for the heartbeat. Delete or edit
  `skills-data/reminders/reminders.json` by hand if things get tangled.
