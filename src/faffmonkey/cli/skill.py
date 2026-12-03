import hashlib
import json
import os
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path

from faffmonkey.cli.init import _check_no_symlink_components, _find_project_root
from faffmonkey.config import read_compose_env
from faffmonkey.runtime.skills import (
    load_commands,
    parse_frontmatter,
    scan_installed_skills,
    skill_requirements,
)

_SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")


def _dir_hash(path: Path) -> str:
    h = hashlib.sha256()
    for f in sorted(p for p in path.rglob("*") if p.is_file()):
        rel = f.relative_to(path)
        if "__pycache__" in rel.parts or any(part.startswith(".") for part in rel.parts):
            continue
        h.update(rel.as_posix().encode())
        h.update(b"\0")
        h.update(f.read_bytes())
        h.update(b"\0")
    return h.hexdigest()[:12]


def _has_symlinks(path: Path) -> bool:
    return path.is_symlink() or any(p.is_symlink() for p in path.rglob("*"))


def _load_origin(origin_path: Path) -> dict:
    if not origin_path.exists():
        return {}
    try:
        origin = json.loads(origin_path.read_text())
    except (json.JSONDecodeError, OSError):
        print(f"  Warning: {origin_path} is unreadable, treating as empty.")
        return {}
    return origin if isinstance(origin, dict) else {}


def _contrib_skills_dir() -> Path:
    return _find_project_root() / "contrib" / "skills"


def _replace_tree(src: Path, dest: Path) -> None:
    """Install src at dest atomically enough to be resumable.

    The new tree is built alongside and moved into place, so an
    interrupted copy leaves either the old tree or a staging directory,
    never a partial install wearing the old provenance hash.
    """
    staging = dest.with_name(dest.name + ".new")
    if staging.exists():
        shutil.rmtree(staging)
    shutil.copytree(src, staging, ignore=shutil.ignore_patterns("__pycache__", ".*"))
    if dest.exists():
        previous = dest.with_name(dest.name + ".old")
        if previous.exists():
            shutil.rmtree(previous)
        os.replace(dest, previous)
        os.replace(staging, dest)
        shutil.rmtree(previous)
    else:
        os.replace(staging, dest)


def run_skill_install(workspace_dir: Path, name: str, force: bool = False) -> int:
    if not _SKILL_NAME_RE.match(name):
        print(f"Invalid skill name: {name!r}")
        return 1

    builtin_dir = _find_project_root() / "templates" / "workspace" / "skills"
    contrib_dir = _contrib_skills_dir()
    src = builtin_dir / name
    builtin = src.is_dir() and (src / "SKILL.md").is_file()
    if not builtin:
        src = contrib_dir / name
    if not src.is_dir() or not (src / "SKILL.md").is_file():
        print(f"Skill not found in templates/workspace/skills/ or contrib/skills/: {name}")
        available = sorted({
            p.parent.name
            for skills_dir in (builtin_dir, contrib_dir)
            for p in skills_dir.glob("*/SKILL.md")
        })
        if available:
            print(f"Available: {', '.join(available)}")
        return 1

    if _has_symlinks(src):
        print(f"Refusing to install: {src} contains symlinks.")
        return 1

    skills_dir = workspace_dir / "skills"
    origin_path = skills_dir / ".origin.json"
    dest = skills_dir / name
    origin = _load_origin(origin_path)

    # Before anything destructive: dest.exists() follows a symlinked
    # skills/, and the rmtree below must never reach outside the workspace.
    _check_no_symlink_components(dest, workspace_dir)

    if dest.exists():
        entry = origin.get(name)
        if entry is None:
            print(
                f"{dest} already exists and did not come from contrib or templates. "
                f"Rename or remove it to resolve the collision."
            )
            return 1
        # Built-in installs record source_hash; contrib installs record
        # contrib_source_hash. Accept either provenance key.
        recorded_hash = entry.get("contrib_source_hash") or entry.get("source_hash", "")
        deployed_hash = _dir_hash(dest)
        if recorded_hash and deployed_hash != recorded_hash and not force:
            print(
                f"{name} was modified after install (local changes would be lost). "
                f"Re-run with --force to overwrite."
            )
            return 1
    skills_dir.mkdir(parents=True, exist_ok=True)
    _replace_tree(src, dest)
    if builtin:
        from faffmonkey.cli.update import _builtin_origin_entry

        origin[name] = _builtin_origin_entry(name, _dir_hash(src))
    else:
        origin[name] = {
            "source": f"contrib/skills/{name}",
            "copied_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "contrib_source_hash": _dir_hash(src),
        }
    print(f"  Installed {origin[name]['source']} -> {dest}")
    origin_path.write_text(json.dumps(origin, indent=2) + "\n")

    _print_setup_checklist(dest, workspace_dir)
    print(f"\nSkill {name} installed.")
    return 0


def _print_setup_checklist(dest: Path, workspace_dir: Path) -> None:
    """Report missing dependencies and the skill's human-facing setup steps.

    Required variables need a non-empty value in state/.env or commands.json;
    the host shell does not supply the container's environment. Required
    commands are checked on PATH.
    """
    skill_md = dest / "SKILL.md"
    missing: list[str] = []
    if skill_md.is_file():
        try:
            frontmatter = parse_frontmatter(skill_md.read_text())
        except OSError:
            frontmatter = {}
        state_dir = workspace_dir.parent / "state"
        state_env = state_dir / ".env"
        commands = load_commands(state_dir)
        requires = skill_requirements(frontmatter)
        for var in requires.env:
            if not (commands.get(var) or read_compose_env(state_env, var)):
                config_file = "commands.json" if var.endswith("_CMD") else ".env"
                missing.append(f"{var} in state/{config_file}")
        for binary in requires.bins:
            if shutil.which(binary) is None:
                missing.append(f"command {binary}")

    if missing:
        print("\n  Before this skill works, this install still needs:")
        for entry in missing:
            print(f"    - {entry}")
    else:
        print("\n  Declared dependencies are satisfied.")

    human_md = dest / "HUMAN.md"
    if human_md.is_file():
        try:
            human_text = human_md.read_text()
        except OSError:
            human_text = ""
        next_steps = human_text.partition("\n## After installation\n")[2]
        next_steps = next_steps.split("\n## ", 1)[0].strip()
        if next_steps:
            print("\n  Setup to check (if not already configured):")
            print("  Installation does not configure jobs or skill settings.")
            for line in next_steps.splitlines():
                print(f"    {line}" if line else "")
        elif "commands.json" in human_text:
            print(
                "  Optional: can back command seams (IMAGE_GEN_CMD and "
                "friends); see HUMAN.md for state/commands.json wiring."
            )
        print(f"  Setup notes: {human_md}")


def run_skill_list(workspace_dir: Path) -> int:
    installed = scan_installed_skills(workspace_dir, workspace_dir.parent / "state")
    installed_names = {skill.name for skill in installed}

    print("Installed (workspace/skills/):")
    if installed:
        for skill in installed:
            missing = [entry.removeprefix("env ") for entry in skill.unmet_requirements]
            note = f"(needs {', '.join(missing)}) " if missing else ""
            print(f"  {skill.name:20s} {note}{skill.description}")
    else:
        print("  none")

    contrib_dir = _contrib_skills_dir()
    builtin_dir = _find_project_root() / "templates" / "workspace" / "skills"
    print("\nAvailable:")
    entries = list(contrib_dir.glob("*/SKILL.md"))
    entries.extend(
        skill_md for skill_md in builtin_dir.glob("*/SKILL.md")
        if skill_md.parent.name not in installed_names
    )
    if not entries:
        print("  none")
        return 0
    for skill_md in sorted(entries, key=lambda path: path.parent.name):
        name = skill_md.parent.name
        fm = parse_frontmatter(skill_md.read_text(encoding="utf-8", errors="replace"))
        desc = fm.get("description", "")
        marker = " (installed)" if name in installed_names else ""
        print(f"  {name:20s}{marker} {desc}")
    print('\nInstall with: faff skill install <name>')
    return 0
