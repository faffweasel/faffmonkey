# github-deps: setup and configuration

Tells you once about each new release of the GitHub projects you depend
on, and whether it needs your attention: breaking changes, config
changes, migrations or security fixes. Uses GitHub's public API; no
account or key.

## After installation

- Choose which public repositories to watch and save them in repos.json.
- Optional automation: add a cron job for regular release reports.
  On-demand checks do not need a job.
- Ask your agent: "Configure the repositories I want github-deps to watch."
  For automatic reports, also ask it to schedule checks through cron-manager,
  reusing an existing job if present.
- Or configure the repositories and optional job yourself using the Setup
  and Cron sections of HUMAN.md.

## Setup

Tell the agent which repos to watch and it writes
`workspace/skills-data/github-deps/repos.json` itself, or create the
file by hand:

```json
{
  "repos": [
    {"owner": "facebook", "repo": "react", "label": "React"},
    {"owner": "nextcloud", "repo": "server", "label": "Nextcloud", "prereleases": true}
  ]
}
```

`label` is what you and the agent call the repo. `"prereleases": true`
includes betas and release candidates; off when left out. A repo you
add stays silent until its next release.

## Cron (optional)

Add a job to `workspace/config/jobs.json`, or ask the agent to add it
with cron-manager:

```json
{"id": "github-deps", "schedule": "0 9 * * *", "prompt": "Check dependency releases: follow skills/github-deps/SKILL.md.", "session": "agent", "deliver": {"mode": "announce", "channel": "last"}}
```

`session` must be `agent`, as the run invokes the skill. Without
`deliver` the report goes nowhere; put a channel name in place of
`last` to send it to one channel. A run with nothing new sends nothing.

## Notes

- Each release is reported once, by the scheduled job. Asking the agent
  about a repo does not count, so the next report still includes it.
- A failed check (GitHub down, rate limit) is reported, and that repo is
  checked again on the next run.
- Without an account GitHub allows 60 requests an hour; each check uses
  one per repo.
- Public repositories only.
