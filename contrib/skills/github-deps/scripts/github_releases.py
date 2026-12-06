#!/usr/bin/env python3
"""Report GitHub release notes until explicitly acknowledged.

Usage: github_releases.py check | told | show <label|owner/repo> | list
Config and state live in skills-data/github-deps/, overridden by SKILL_DATA.
"""

import argparse
import http.client
import json
import os
import re
import sys
import tempfile
import urllib.request
from dataclasses import dataclass
from pathlib import Path

SCRIPT_DIR = Path(__file__).absolute().parent
SKILL_DIR = SCRIPT_DIR.parent
WORKSPACE = os.environ.get("WORKSPACE") or str(SKILL_DIR.parent.parent)
SKILL_DATA = Path(os.environ.get(
    "SKILL_DATA", str(Path(WORKSPACE) / "skills-data" / "github-deps"),
))
REPOS_FILE = SKILL_DATA / "repos.json"
TOLD_FILE = SKILL_DATA / "told.json"
CHECKED_FILE = SKILL_DATA / "checked.json"
USER_AGENT = "faffmonkey"


@dataclass(frozen=True)
class Repo:
    owner: str
    repo: str
    label: str
    prereleases: bool = False

    @property
    def key(self) -> str:
        return f"{self.owner}/{self.repo}"


@dataclass(frozen=True)
class Release:
    tag: str
    name: str
    body: str
    url: str


def _repo(owner: str, repo: str, label: str, prereleases: bool = False) -> Repo:
    for part in (owner, repo):
        if re.fullmatch(r"[A-Za-z0-9_.-]+", part) is None or part in (".", ".."):
            raise ValueError(f"Invalid repository: {owner}/{repo}")
    return Repo(owner, repo, label, prereleases)


def load_repos() -> list[Repo]:
    data = json.loads(REPOS_FILE.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("repos"), list):
        raise ValueError(f"{REPOS_FILE} must contain a repos list")
    repos = []
    for record in data["repos"]:
        if (not isinstance(record, dict)
                or not all(isinstance(record.get(key), str) and record[key]
                           for key in ("owner", "repo", "label"))
                or not isinstance(record.get("prereleases", False), bool)):
            raise ValueError(f"Invalid repository entry in {REPOS_FILE}")
        repos.append(_repo(record["owner"], record["repo"], record["label"],
                           record.get("prereleases", False)))
    return repos


def _load_state(path: Path) -> dict[str, str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if (not isinstance(data, dict)
            or not all(isinstance(key, str) and isinstance(value, str) and value
                       for key, value in data.items())):
        raise ValueError(f"{path} must map repositories to release tags")
    return data


def _save_state(path: Path, state: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False,
    ) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(json.dumps(state, indent=2) + "\n")
            handle.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def _fetch_releases(repo: Repo) -> list[Release]:
    request = urllib.request.Request(
        f"https://api.github.com/repos/{repo.key}/releases",
        headers={"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"},
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        data = json.load(response)
    if not isinstance(data, list):
        raise ValueError("Expected a JSON list of releases")
    releases = []
    for record in data:
        if (not isinstance(record, dict)
                or not isinstance(record.get("draft"), bool)
                or not isinstance(record.get("prerelease"), bool)):
            raise ValueError("Invalid release record")
        if record["draft"] or (record["prerelease"] and not repo.prereleases):
            continue
        tag, name, body, url = (record.get(key) for key in
                                ("tag_name", "name", "body", "html_url"))
        if (not isinstance(tag, str) or not tag or not isinstance(url, str)
                or (name is not None and not isinstance(name, str))
                or (body is not None and not isinstance(body, str))):
            raise ValueError("Invalid release record")
        releases.append(Release(tag, name or tag, body or "", url))
    return releases


def _notes(body: str) -> str:
    if not body.strip():
        return "No notes."
    extra = "".join(
        line for line in body[2000:].splitlines(keepends=True)
        if re.search(r"breaking|security|cve|migration|deprecation", line, re.IGNORECASE)
    )[:1000]
    return body[:2000] + ("\n" + extra if extra else "")


def _report(repo: Repo, releases: list[Release], last: str | None, show: bool) -> None:
    if last is None:
        newer = releases[:1] if show else []
    else:
        boundary = next((i for i, release in enumerate(releases) if release.tag == last),
                        len(releases))
        newer = releases[:boundary]
    if newer:
        print(f"{repo.label}: {last or 'never told'} -> {newer[0].tag}")
        print(newer[0].url)
        for release in newer:
            print(f"\n{release.tag}: {release.name}")
            print(_notes(release.body))
        print()
    elif show:
        print(f"{repo.label}: nothing new. Last told: {last or 'never told'}.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("check", "told", "list"):
        commands.add_parser(command)
    commands.add_parser("show").add_argument("target", help="label or owner/repo")
    args = parser.parse_args(argv)

    try:
        told = _load_state(TOLD_FILE)
        if args.command == "told":
            told.update(_load_state(CHECKED_FILE))
            _save_state(TOLD_FILE, told)
            return 0

        # An ad-hoc repository does not require a configured watch list.
        configured = load_repos() if REPOS_FILE.exists() or args.command != "show" else []
        repos = configured
        if args.command == "list":
            for repo in repos:
                setting = "on" if repo.prereleases else "off"
                print(f"{repo.label}: {repo.key}, prereleases: {setting}, "
                      f"last told: {told.get(repo.key, 'never told')}")
            return 0
        if args.command == "show":
            matches = [repo for repo in repos
                       if args.target.lower() in (repo.label.lower(), repo.key.lower())]
            if matches:
                repos = matches[:1]
            elif args.target.count("/") == 1:
                owner, name = args.target.split("/")
                repos = [_repo(owner, name, args.target)]
            else:
                raise ValueError(f"No configured repo matching: {args.target}")

        checked = {}
        failed = False
        for repo in repos:
            try:
                releases = _fetch_releases(repo)
            except (OSError, ValueError, http.client.HTTPException) as error:
                print(f"{repo.key}: {error}")
                failed = True
                continue
            if releases:
                checked[repo.key] = releases[0].tag
            last = told.get(repo.key) if repo in configured else None
            _report(repo, releases, last, args.command == "show")
        if args.command == "check":
            # Replace the snapshot so failed fetches cannot acknowledge stale observations.
            _save_state(CHECKED_FILE, checked)
        return int(failed)
    except (OSError, ValueError) as error:
        print(f"Error: {error}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
