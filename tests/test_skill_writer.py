import subprocess
import sys
from pathlib import Path

import pytest

from faffmonkey.runtime.skills import parse_frontmatter, scan_skills


SCRIPTS_DIR = (
    Path(__file__).resolve().parent.parent
    / "templates/workspace/skills/skill-writer/scripts"
)


def _run_init(workspace: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    env = {"WORKSPACE": str(workspace), "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "init_skill.py"), *args],
        capture_output=True, text=True, env=env,
    )


def _run_validate(target: str | Path, workspace: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "quick_validate.py"), str(target)],
        capture_output=True, text=True,
        env={"WORKSPACE": str(workspace), "PYTHONDONTWRITEBYTECODE": "1"},
    )


class TestInitSkill:
    @pytest.mark.parametrize(("raw_name", "name"), [
        ("fresh-skill", "fresh-skill"), (" My Cool Skill ", "my-cool-skill"),
        ("a" * 64, "a" * 64),
    ], ids=["plain", "normalized", "maximum-length"])
    def test_scaffold_is_complete_discoverable_and_validates_by_name(self, tmp_path, raw_name, name):
        """A fresh scaffold has matching identity, both documents and workspace data."""
        result = _run_init(tmp_path, [raw_name])
        assert result.returncode == 0, result.stderr
        skill_dir = tmp_path / "skills" / name
        assert {p.name for p in skill_dir.iterdir()} == {"SKILL.md", "HUMAN.md"}
        assert (tmp_path / "skills-data" / name).is_dir()
        content = (skill_dir / "SKILL.md").read_text()
        assert parse_frontmatter(content)["name"] == name
        assert set(content.splitlines()) >= {
            "## When to use", "## What it does", "## Arguments and flags",
            "## Examples", "## Limitations",
        }
        human = (skill_dir / "HUMAN.md").read_text()
        assert f"{name}: setup and notes" in human
        assert "never loaded into the agent's context" in human
        assert f"skills-data/{name}/" in human
        review = next(line for line in result.stdout.splitlines() if line.startswith("Review "))
        assert "SKILL.md" in review and "HUMAN.md" in review
        assert [n for n, _ in scan_skills(tmp_path)] == [name]
        validation = _run_validate(name, tmp_path)
        assert validation.returncode == 0, validation.stdout + validation.stderr
        assert validation.stdout.startswith("Valid")

    @pytest.mark.parametrize(("args", "error"), [
        ([], "the following arguments are required: skill_name"),
        (["--", "---"], "skill name must include at least one letter or digit"),
        (["a" * 65], "too long (65 chars, max 64)"),
        (["bad-skill", "--examples"], "--examples requires --resources"),
        (["bad-skill", "--resources", "scripts,unknown"], "unknown resource type(s): unknown"),
    ], ids=["missing-name", "empty-name", "overlong-name", "examples-without-resources", "unknown-resource"])
    def test_invalid_request_creates_nothing(self, tmp_path, args, error):
        result = _run_init(tmp_path, args)
        assert result.returncode != 0
        assert error in result.stderr
        assert list(tmp_path.iterdir()) == []

    def test_refuses_duplicate_without_changing_existing_files(self, tmp_path):
        skill = tmp_path / "skills/existing"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("my instructions")
        (skill / "HUMAN.md").write_text("my setup")
        data = tmp_path / "skills-data/existing"
        data.mkdir(parents=True)
        (data / "saved.txt").write_text("keep my data")
        before = {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
        result = _run_init(tmp_path, ["existing"])
        assert result.returncode != 0
        assert "already exists" in result.stderr
        assert {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before

    def test_creates_empty_resource_dirs(self, tmp_path):
        result = _run_init(tmp_path, ["res-skill", "--resources", "scripts,references,assets"])
        assert result.returncode == 0, result.stderr
        skill = tmp_path / "skills/res-skill"
        assert {p.name for p in skill.iterdir()} == {"SKILL.md", "HUMAN.md", "scripts", "references", "assets"}
        assert [list((skill / name).iterdir()) for name in ("scripts", "references", "assets")] == [[], [], []]

    def test_examples_are_populated_and_the_script_runs(self, tmp_path):
        result = _run_init(tmp_path, ["ex-skill", "--resources", "scripts,references,assets", "--examples"])
        assert result.returncode == 0, result.stderr
        skill = tmp_path / "skills/ex-skill"
        assert "Ex Skill" in (skill / "references/reference.md").read_text()
        assert "Ex Skill" in (skill / "assets/placeholder.txt").read_text()
        example = subprocess.run(
            [sys.executable, str(skill / "scripts/example.py"), "hello world"],
            capture_output=True, text=True,
            env={"WORKSPACE": str(tmp_path), "SKILL_DATA": str(tmp_path / "skills-data/ex-skill"),
                 "PYTHONDONTWRITEBYTECODE": "1"},
        )
        assert example.returncode == 0, example.stderr
        assert example.stdout.splitlines() == [
            f"workspace: {tmp_path}", f"skill_data: {tmp_path / 'skills-data/ex-skill'}",
            "args: ['hello world']",
        ]

    def test_path_override_keeps_data_in_workspace(self, tmp_path):
        custom = tmp_path / "custom/nested"
        result = _run_init(tmp_path, ["alt-skill", "--path", str(custom)])
        assert result.returncode == 0, result.stderr
        assert {p.name for p in (custom / "alt-skill").iterdir()} == {"SKILL.md", "HUMAN.md"}
        assert (tmp_path / "skills-data/alt-skill").is_dir()
        assert not (tmp_path / "skills").exists()


class TestValidateSkill:
    @pytest.mark.parametrize("content", [
        "---\nname: good-skill\ndescription: Use when testing. Does stuff.\n---\nbody",
        "---\r\nname: good-skill\r\ndescription: Use when testing\r\n---\r\nbody\r\n",
        "---\nname: good-skill\ndescription: Use when testing metadata\nactions: run, check\n"
        'metadata: {"faffmonkey": {"requires": {"env": ["API_KEY"]}}}\ntimeout: 120\n---\n',
        "---\nname: good-skill\ndescription: Use when testing.\n---\nbody\n  indented body\n",
        "---\nname: good-skill\ndescription: Use for checking weather\n---\n",
        f"---\nname: good-skill\ndescription: Use when {'x' * 1015}\n---\n",
        "---\nname: good-skill\n   \n\t\ndescription: Use when testing.\n---\n",
    ], ids=["plain", "crlf", "optional-fields", "indented-body", "use-for", "maximum-description",
            "whitespace-only-line"])
    def test_accepts_supported_documents_without_warnings(self, tmp_path, content):
        skill_dir = tmp_path / "good-skill"
        skill_dir.mkdir()
        path = skill_dir / "SKILL.md"
        path.write_bytes(content.encode())
        result = _run_validate(skill_dir, tmp_path)
        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout == "Valid\n"
        assert path.read_bytes() == content.encode()

    def test_missing_skill_md(self, tmp_path):
        result = _run_validate(tmp_path, tmp_path)
        assert result.returncode != 0
        assert result.stdout == "SKILL.md not found\n"

    @pytest.mark.parametrize(("content", "error"), [
        ("just content\nno frontmatter", "Invalid frontmatter format"),
        ("---\nname: no-close\ndescription: test\n# no closing fence\n", "Invalid frontmatter format"),
        ("---\nname: bad-props\ndescription: Use when testing\nlicense: MIT\n---\n", "Unexpected key(s) in frontmatter: license"),
        ("---\nname: Bad-Name\ndescription: Use when testing\n---\n", "must be kebab-case"),
        ("---\nname: bad--name\ndescription: Use when testing\n---\n", "consecutive hyphens"),
        (f"---\nname: long\ndescription: {'a' * 1025}\n---\n", "Description too long (1025 chars, max 1024)"),
        ("---\nname: brackets\ndescription: Use when <testing>\n---\n", "Description cannot contain angle brackets"),
        ("---\ndescription: Use when testing\n---\n", "Missing 'name' in frontmatter"),
        ("---\nname: missing-description\n---\n", "Missing 'description' in frontmatter"),
        (f"---\nname: {'a' * 65}\ndescription: Use when testing\n---\n", "Name too long (65 chars, max 64)"),
        ("---\nname: good-skill\ndescription: Use for testing multiline\nmetadata:\n"
         '  {"faffmonkey": {}}\n---\n# Skill\n', "one line"),
        ("---\nname: good-skill\ndescription: Use when testing requirements\nmetadata:\n"
         '\t{"faffmonkey": {"requires": {"env": ["API_KEY"]}}}\n---\n', "one line"),
        ("---\nname: good-skill\ndescription: |\n  Use when testing block descriptions.\n---\n", "one line"),
    ], ids=["no-frontmatter", "unclosed-frontmatter", "unknown-property", "uppercase-name", "consecutive-hyphens",
            "overlong-description", "angle-brackets", "missing-name", "missing-description", "overlong-name",
            "multiline-fallback", "tab-indented-metadata", "block-description"])
    def test_rejects_invalid_documents_without_editing_them(self, tmp_path, content, error):
        path = tmp_path / "SKILL.md"
        path.write_bytes(content.encode())
        result = _run_validate(tmp_path, tmp_path)
        assert path.read_bytes() == content.encode()
        assert result.returncode != 0, result.stdout + result.stderr
        assert error in result.stdout

    def test_warns_missing_trigger_language(self, tmp_path):
        skill_dir = tmp_path / "no-trigger"
        skill_dir.mkdir()
        (skill_dir / "SKILL.md").write_text("---\nname: no-trigger\ndescription: Does something cool\n---\n")
        result = _run_validate(skill_dir, tmp_path)
        assert result.returncode == 0, result.stderr
        assert result.stdout.startswith("Valid (with warnings):")
        assert "trigger language" in result.stdout
