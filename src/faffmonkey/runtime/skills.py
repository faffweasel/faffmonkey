from __future__ import annotations

import json
import logging
import os
import re
import secrets
import shutil
import signal
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path

from faffmonkey.config import DEFAULT_MAX_ATTACHMENT_MIB

logger = logging.getLogger(__name__)

# The default is the ceiling and matches the loop's inactivity clock, so
# a skill only dies when the turn would have anyway. A tighter budget
# kills feed fetches and image edits that would have finished.
SKILL_TIMEOUT = 600
_MAX_SKILL_TIMEOUT = 600

FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---", re.DOTALL)

_BANNED_CHARS = frozenset({"/", "\\", os.sep})

_COMMAND_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
_RESERVED_COMMAND_KEYS = frozenset({
    "WORKSPACE", "SKILL_DATA", "MEDIA_PREFIX", "TZ", "PATH", "HOME",
    "PYTHONPATH", "PYTHONHOME", "LD_PRELOAD", "LD_LIBRARY_PATH",
    "DYLD_INSERT_LIBRARIES", "DYLD_LIBRARY_PATH",
})


def load_commands(state_dir: Path) -> dict[str, str]:
    path = state_dir / "commands.json"
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as e:
        logger.warning("commands.json unreadable: %s", e)
        return {}
    if not isinstance(raw, dict):
        logger.warning(
            "commands.json must be a JSON object, got %s", type(raw).__name__,
        )
        return {}
    commands: dict[str, str] = {}
    for key, value in raw.items():
        if not _COMMAND_KEY_RE.match(key):
            logger.warning("commands.json: invalid key %r, skipping", key)
            continue
        if key in _RESERVED_COMMAND_KEYS:
            logger.warning("commands.json: reserved key %r, skipping", key)
            continue
        if not isinstance(value, str) or not value.strip():
            logger.warning(
                "commands.json: value for %r must be a non-empty string, skipping",
                key,
            )
            continue
        commands[key] = value
    return commands


def _validate_name(name: str, parent: Path) -> Path | None:
    if not name or ".." in name or _BANNED_CHARS & set(name):
        return None
    try:
        resolved = (parent / name).resolve()
    except (ValueError, OSError):
        return None
    parent_resolved = parent.resolve()
    if not str(resolved).startswith(str(parent_resolved) + "/"):
        return None
    return resolved


def parse_frontmatter(text: str) -> dict[str, str]:
    match = FRONTMATTER_RE.match(text)
    if not match:
        return {}
    result: dict[str, str] = {}
    for line in match.group(1).splitlines():
        m = re.match(r"^([\w][\w_-]*)\s*:\s*(.+)$", line)
        if m:
            result[m.group(1).strip()] = m.group(2).strip().strip("\"'")
    return result


@dataclass
class SkillRequirements:
    env: list[str]
    bins: list[str]


def skill_requirements(frontmatter: dict[str, str]) -> SkillRequirements:
    """Read required env and command names from frontmatter metadata.

    Missing, invalid JSON or non-object metadata supplies no requirements.
    Invalid JSON is logged; non-string requirement names are ignored.
    """
    raw = frontmatter.get("metadata", "")
    if not raw:
        return SkillRequirements([], [])
    try:
        meta = json.loads(raw)
    except json.JSONDecodeError:
        logger.warning("skill metadata is not valid JSON, ignoring: %r", raw[:80])
        return SkillRequirements([], [])
    if not isinstance(meta, dict):
        return SkillRequirements([], [])
    faffmonkey = meta.get("faffmonkey")
    if not isinstance(faffmonkey, dict):
        return SkillRequirements([], [])
    requires = faffmonkey.get("requires") or {}
    if not isinstance(requires, dict):
        return SkillRequirements([], [])
    env = requires.get("env")
    bins = requires.get("bins")
    return SkillRequirements(
        env=[var for var in env if isinstance(var, str)] if isinstance(env, list) else [],
        bins=[binary for binary in bins if isinstance(binary, str)] if isinstance(bins, list) else [],
    )


def unmet_requirements(
    frontmatter: dict[str, str], commands: dict[str, str],
) -> list[str]:
    """Report required env vars and commands unavailable to skill scripts.

    Env vars are satisfied by the process environment or commands.json,
    which invoke() merges into the subprocess environment. Commands must
    be available on PATH.
    """
    requires = skill_requirements(frontmatter)

    missing: list[str] = []
    for var in requires.env:
        if not (os.environ.get(var) or commands.get(var)):
            missing.append(f"env {var}")
    for binary in requires.bins:
        if shutil.which(binary) is None:
            missing.append(f"command {binary}")
    return missing


@dataclass
class InstalledSkill:
    name: str
    description: str
    unmet_requirements: list[str]


def scan_installed_skills(
    workspace: Path, state_dir: Path | None = None,
) -> list[InstalledSkill]:
    skills_dir = workspace / "skills"
    skills: list[InstalledSkill] = []
    if not skills_dir.is_dir():
        return skills
    # Same default as invoke(), so the catalog and the invocation agree on
    # which commands.json a requirement is checked against.
    if state_dir is None:
        state_dir = workspace.parent / "state"
    commands = load_commands(state_dir)
    for skill_dir in sorted(skills_dir.iterdir()):
        if not skill_dir.is_dir():
            continue
        # _replace_tree stages installs as <name>.new and <name>.old inside
        # this directory; an interrupted install can leave one behind, and
        # it must not appear in the catalog under the real skill's name.
        if skill_dir.name.endswith((".new", ".old")):
            continue
        skill_md = skill_dir / "SKILL.md"
        if not skill_md.exists():
            continue
        fm = parse_frontmatter(skill_md.read_text())
        skills.append(InstalledSkill(
            name=fm.get("name", skill_dir.name),
            description=fm.get("description", ""),
            unmet_requirements=unmet_requirements(fm, commands),
        ))
    return skills


def scan_skills(
    workspace: Path, state_dir: Path | None = None,
) -> list[tuple[str, str]]:
    skills: list[tuple[str, str]] = []
    for skill in scan_installed_skills(workspace, state_dir):
        if skill.unmet_requirements:
            logger.info(
                "skill %s not offered: missing %s", skill.name,
                ", ".join(skill.unmet_requirements),
            )
            continue
        skills.append((skill.name, skill.description))
    return skills


def load_full(workspace: Path, skill_name: str) -> str | None:
    skills_dir = workspace / "skills"
    if _validate_name(skill_name, skills_dir) is None:
        return None
    skill_md = skills_dir / skill_name / "SKILL.md"
    if not skill_md.exists():
        return None
    return skill_md.read_text()


def validate_attachment(
    path: Path, workspace: Path,
    max_attachment_mib: int = DEFAULT_MAX_ATTACHMENT_MIB,
) -> Path:
    """Resolve an attachment or raise ValueError with its rejection reason."""
    try:
        path = path.resolve()
        workspace = workspace.resolve()
    except (OSError, ValueError):
        raise ValueError("cannot access file") from None
    if not path.is_relative_to(workspace):
        raise ValueError("outside workspace")
    try:
        info = path.stat()
    except FileNotFoundError:
        raise ValueError("file does not exist") from None
    except (OSError, ValueError):
        raise ValueError("cannot access file") from None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("not a regular file")
    if info.st_size > max_attachment_mib * 1024 * 1024:
        raise ValueError(f"exceeds {max_attachment_mib} MiB limit")
    return path


def parse_media_lines(
    output: str, workspace: Path, media_prefix: str,
    max_attachment_mib: int = DEFAULT_MAX_ATTACHMENT_MIB,
) -> tuple[list[Path], list[str]]:
    attachments: list[Path] = []
    notices: list[str] = []
    for line in output.splitlines():
        stripped = line.strip()
        if not stripped.startswith(media_prefix):
            continue
        path_str = stripped[len(media_prefix):].strip()
        if not path_str:
            continue
        path = Path(path_str)
        if not path.is_absolute():
            path = workspace / path
        try:
            attachments.append(validate_attachment(path, workspace, max_attachment_mib))
            continue
        except ValueError as e:
            reason = str(e)
        notices.append(f"[attachment not sent: {path_str} ({reason})]")
        logger.warning("MEDIA path rejected (%s): %s", reason, path_str)
    return attachments, notices


def skill_timeout(skill_dir: Path) -> int:
    """The subprocess budget for a skill's scripts: its frontmatter
    `timeout` if declared, else the default, never above the ceiling."""
    skill_md = skill_dir / "SKILL.md"
    try:
        declared = parse_frontmatter(skill_md.read_text()).get("timeout", "")
    except OSError:
        declared = ""
    if not declared:
        return SKILL_TIMEOUT
    try:
        return min(int(declared), _MAX_SKILL_TIMEOUT)
    except ValueError:
        logger.warning(
            "skill %s: ignoring non-integer timeout %r", skill_dir.name, declared,
        )
        return SKILL_TIMEOUT


def invoke(
    workspace: Path,
    skill_name: str,
    action: str,
    args: list[str] | None = None,
    tz: str = "UTC",
    state_dir: Path | None = None,
    max_attachment_mib: int = DEFAULT_MAX_ATTACHMENT_MIB,
) -> tuple[str, list[Path], bool]:
    skills_dir = workspace / "skills"
    if _validate_name(skill_name, skills_dir) is None:
        return f"invalid skill name: {skill_name}", [], True

    skill_dir = skills_dir / skill_name
    script_dir = skill_dir / "scripts"

    if _validate_name(action, script_dir) is None:
        return f"invalid action: {action}", [], True

    # A skill that lists its actions gets an allow-list. Without one,
    # every shared module in scripts/ is reachable: invoking one exits 0
    # with no output, which reads to the model as a successful action.
    skill_md = skill_dir / "SKILL.md"
    if skill_md.is_file():
        declared = parse_frontmatter(skill_md.read_text()).get("actions", "")
        allowed = {a.strip() for a in declared.split(",") if a.strip()}
        if allowed and action not in allowed:
            return (
                f"unknown action {action!r} for {skill_name}; "
                f"available: {', '.join(sorted(allowed))}. "
                f'Its SKILL.md gives the commands: call skill_invoke with name="{skill_name}" '
                "and no input."
            ), [], True

    script = script_dir / action
    if not script.exists():
        script = script_dir / f"{action}.py"
    if not script.exists():
        return f"script not found: {skill_name}/scripts/{action}", [], True

    timeout = skill_timeout(skill_dir)

    skill_data = workspace / "skills-data" / skill_name
    skill_data.mkdir(parents=True, exist_ok=True)

    if state_dir is None:
        state_dir = workspace.parent / "state"

    # commands.json entries override inherited env for non-reserved keys;
    # runtime-owned vars always win
    media_prefix = f"MEDIA-{secrets.token_hex(16)}:"
    env = {
        **os.environ,
        **load_commands(state_dir),
        "WORKSPACE": str(workspace),
        "SKILL_DATA": str(skill_data),
        "MEDIA_PREFIX": media_prefix,
        "TZ": tz,
    }

    cmd = ["python3", str(script)]
    if args:
        cmd.extend(args)

    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=str(workspace),
            env=env,
            start_new_session=True,
        )
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()
            proc.wait()
            return f"skill {skill_name}/{action} timed out ({timeout}s)", [], True
    except OSError as e:
        return f"skill {skill_name}/{action} error: {e}", [], True

    attachments, notices = parse_media_lines(
        stdout, workspace, media_prefix, max_attachment_mib,
    )
    # Consume the run's attachment directives before returning text to any
    # caller. Other prefixes can come from documents and remain plain text.
    output = "".join(
        line for line in stdout.splitlines(keepends=True)
        if not line.strip().startswith(media_prefix)
    )
    if stderr:
        output += ("\n" if output else "") + stderr
    if notices:
        output += ("\n" if output and not output.endswith("\n") else "") + "\n".join(notices)

    is_error = proc.returncode != 0
    if is_error:
        output += f"\n[exit code: {proc.returncode}]"

    if not stdout and not output:
        output = "(no output)"
    return output, attachments, is_error
