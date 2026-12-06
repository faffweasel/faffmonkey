---
name: github-deps
description: Tells the user once about each new release of the GitHub repos they depend on, and whether it needs their attention. Use when a dependency-check cron job fires, when the user asks whether a project released something, or asks to watch or stop watching a repo.
metadata: '{"faffmonkey":{"requires":{"bins":["python3"]}}}'
actions: github_releases
---

## When to use

- A dependency-check cron job fires → "Scheduled check" below
- "Did [project] release anything?", "what's the latest [project]?" → `github_releases show <label>`; for a repo not in the list, `github_releases show <owner>/<repo>`
- "What am I watching?" → `github_releases list`
- "Watch [repo]", "stop watching [repo]" → "Watched repos" below

## Commands

```
github_releases check                 releases not yet told, for every watched repo
github_releases told                  record what the last check found as told
github_releases show <label>          one watched repo; records nothing
github_releases show <owner>/<repo>   a repo not in the list
github_releases list                  watched repos, pre-release setting, last told release
```

## Scheduled check

1. `github_releases check`.
2. `github_releases told`, every run, even when `check` printed nothing.
3. Reply with one line per repo in the output, nothing else:
   - `<label> <last told> → <newest>: worry, <what>. <link>` when any release's notes show a breaking change, a config change, a migration or manual step, or a security fix.
   - `<label> <last told> → <newest>: routine. <link>` otherwise.
   - `<label> <last told> → <newest>: updated, no release notes. <link>` when no release has notes.
   - `<owner>/<repo>: check failed (<error>)` for a failed repo.

If `check` printed nothing, reply `NO_REPLY`.

Long notes are cut; the link has them in full.

## On demand

`show` gives the same output for one repo. Answer with the same judgement, in conversation. It records nothing, so the next scheduled check still reports the release.

## Watched repos

`skills-data/github-deps/repos.json` is yours: create it with file_write and change it with file_edit; keep the existing entries when adding one.

```json
{"repos": [
  {"owner": "facebook", "repo": "react", "label": "React"},
  {"owner": "nextcloud", "repo": "server", "label": "Nextcloud", "prereleases": true}
]}
```

`label` is what the user calls the repo. `"prereleases": true` includes betas and release candidates for that repo; off when left out. A newly added repo stays silent until its next release.
