import json
from pathlib import Path
from unittest.mock import patch

import pytest

from faffmonkey.cli.skill import (
    _dir_hash,
    run_skill_install,
    run_skill_list,
)
from faffmonkey.cli.update import _check_skill_staleness, _sync_builtin_skills


@pytest.fixture
def project_root(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    skills = root / "contrib" / "skills"
    weather = skills / "weather"
    (weather / "scripts").mkdir(parents=True)
    (weather / "SKILL.md").write_text(
        "---\nname: weather\ndescription: Weather lookups\n---\nbody\n"
    )
    (weather / "HUMAN.md").write_text("# Weather setup\n")
    (weather / "scripts" / "weather.py").write_text("print('rain')\n")
    builtin = root / "templates" / "workspace" / "skills" / "memory-search"
    builtin.mkdir(parents=True)
    (builtin / "SKILL.md").write_text(
        "---\nname: memory-search\ndescription: Search memory\n---\nbody\n"
    )
    return root


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "base" / "workspace"
    (ws / "skills").mkdir(parents=True)
    return ws


def _install(project_root: Path, workspace: Path, name: str, force: bool = False) -> int:
    with patch("faffmonkey.cli.skill._find_project_root", return_value=project_root):
        return run_skill_install(workspace, name, force=force)


class TestDirHash:
    def test_stable_and_content_sensitive(self, project_root):
        src = project_root / "contrib" / "skills" / "weather"
        h1 = _dir_hash(src)
        assert h1 == _dir_hash(src)
        (src / "scripts" / "weather.py").write_text("print('sun')\n")
        h2 = _dir_hash(src)
        assert h2 != h1
        (src / "scripts" / "weather.py").rename(src / "scripts" / "renamed.py")
        assert _dir_hash(src) != h2

    def test_ignores_pycache_and_dotfiles(self, project_root):
        src = project_root / "contrib" / "skills" / "weather"
        h1 = _dir_hash(src)
        (src / "__pycache__").mkdir()
        (src / "__pycache__" / "x.pyc").write_text("junk")
        (src / ".DS_Store").write_text("junk")
        assert _dir_hash(src) == h1


class TestSkillInstall:
    def test_installs_and_records_provenance(self, project_root, workspace, capsys):
        src = project_root / "contrib" / "skills" / "weather"
        (src / "__pycache__").mkdir()
        (src / "__pycache__" / "junk.pyc").write_bytes(b"junk")
        (src / ".hidden").write_text("ignored")
        assert _install(project_root, workspace, "weather") == 0

        dest = workspace / "skills" / "weather"
        assert {p.relative_to(dest).as_posix(): p.read_bytes() for p in dest.rglob("*") if p.is_file()} == {
            "SKILL.md": (src / "SKILL.md").read_bytes(),
            "HUMAN.md": b"# Weather setup\n",
            "scripts/weather.py": b"print('rain')\n",
        }

        origin = json.loads((workspace / "skills" / ".origin.json").read_text())
        assert origin["weather"]["source"] == "contrib/skills/weather"
        out = capsys.readouterr().out
        assert "Declared dependencies are satisfied" in out
        assert "Setup to check" not in out
        with patch("faffmonkey.cli.update._find_project_root", return_value=project_root):
            _check_skill_staleness(workspace.parent, workspace)
        assert capsys.readouterr().out == ""
        assert not (workspace / "config").exists()
        assert not (workspace / "skills-data").exists()
        assert not (workspace.parent / "state").exists()

    def test_unknown_skill_fails(self, project_root, workspace, capsys):
        assert _install(project_root, workspace, "nonexistent") == 1
        out = capsys.readouterr().out
        assert "not found" in out
        assert "weather" in out

    @pytest.mark.parametrize("name", ["../evil", "Weather"], ids=["traversal", "uppercase"])
    def test_invalid_name_fails(self, project_root, workspace, capsys, name):
        assert _install(project_root, workspace, name) == 1
        assert "Invalid skill name" in capsys.readouterr().out
        assert list((workspace / "skills").iterdir()) == []

    @pytest.mark.parametrize("force", [False, True], ids=["normal", "force"])
    def test_refuses_non_contrib_collision(self, project_root, workspace, capsys, force):
        user_skill = workspace / "skills" / "weather"
        user_skill.mkdir()
        (user_skill / "SKILL.md").write_text("mine")

        assert _install(project_root, workspace, "weather", force=force) == 1
        assert "did not come from contrib" in capsys.readouterr().out
        assert (user_skill / "SKILL.md").read_text() == "mine"

    def test_clean_reinstall_updates(self, project_root, workspace, capsys):
        assert _install(project_root, workspace, "weather") == 0
        src_script = project_root / "contrib" / "skills" / "weather" / "scripts" / "weather.py"
        src_script.write_text("print('updated')\n")

        capsys.readouterr()
        with patch("faffmonkey.cli.update._find_project_root", return_value=project_root):
            _check_skill_staleness(workspace.parent, workspace)
        out = capsys.readouterr().out
        assert "stale: skill weather" in out
        assert "faff skill install weather" in out
        assert _install(project_root, workspace, "weather") == 0
        deployed = workspace / "skills" / "weather" / "scripts" / "weather.py"
        assert deployed.read_text() == "print('updated')\n"
        capsys.readouterr()
        with patch("faffmonkey.cli.update._find_project_root", return_value=project_root):
            _check_skill_staleness(workspace.parent, workspace)
        assert capsys.readouterr().out == ""

    def test_modified_install_requires_force(self, project_root, workspace, capsys):
        assert _install(project_root, workspace, "weather") == 0
        deployed = workspace / "skills" / "weather" / "scripts" / "weather.py"
        deployed.write_text("print('local change')\n")
        origin_path = workspace / "skills" / ".origin.json"
        origin_before = origin_path.read_bytes()

        assert _install(project_root, workspace, "weather") == 1
        assert "--force" in capsys.readouterr().out
        assert deployed.read_text() == "print('local change')\n"
        assert origin_path.read_bytes() == origin_before

        assert _install(project_root, workspace, "weather", force=True) == 0
        assert deployed.read_text() == "print('rain')\n"

    def test_builtin_install_is_updated_when_template_changes(self, project_root, workspace):
        """A built-in installed by name follows template updates like an init install."""
        assert _install(project_root, workspace, "memory-search") == 0
        template = project_root / "templates/workspace/skills/memory-search/SKILL.md"
        updated = "---\nname: memory-search\ndescription: Search memory\n---\nv2\n"
        template.write_text(updated)

        _sync_builtin_skills(project_root / "templates/workspace/skills", workspace, workspace.parent)

        assert (workspace / "skills/memory-search/SKILL.md").read_text() == updated

    def test_refuses_symlinked_source(self, project_root, workspace, tmp_path):
        src = project_root / "contrib" / "skills" / "weather"
        outside = tmp_path / "outside.py"
        outside.write_text("evil")
        (src / "scripts" / "link.py").symlink_to(outside)

        assert _install(project_root, workspace, "weather") == 1
        assert not (workspace / "skills" / "weather").exists()


class TestSkillList:
    def test_lists_installed_and_available(self, project_root, workspace, capsys, monkeypatch):
        monkeypatch.delenv("OPENWEATHERMAP_API_KEY", raising=False)
        weather_md = project_root / "contrib" / "skills" / "weather" / "SKILL.md"
        weather_md.write_text(
            "---\nname: weather\ndescription: Weather lookups\n"
            'metadata: {"faffmonkey":{"requires":{"env":["OPENWEATHERMAP_API_KEY"]}}}\n'
            "---\nbody\n"
        )
        other = project_root / "contrib" / "skills" / "other"
        other.mkdir()
        (other / "SKILL.md").write_text("---\nname: other\ndescription: Other lookups\n---\n")
        builtin = project_root / "templates" / "workspace" / "skills" / "skill-writer"
        builtin.mkdir()
        (builtin / "SKILL.md").write_text(
            "---\nname: skill-writer\ndescription: Write skills\n---\n"
        )
        assert _install(project_root, workspace, "weather") == 0
        assert _install(project_root, workspace, "memory-search") == 0
        capsys.readouterr()
        with patch(
            "faffmonkey.cli.skill._find_project_root", return_value=project_root,
        ):
            assert run_skill_list(workspace) == 0

        out = capsys.readouterr().out
        installed, available = out.split("\nAvailable:\n")
        assert installed.splitlines()[0] == "Installed (workspace/skills/):"
        assert [line.split() for line in installed.splitlines()[1:]] == [
            ["memory-search", "Search", "memory"],
            ["weather", "(needs", "OPENWEATHERMAP_API_KEY)", "Weather", "lookups"],
        ]
        rows = [line.split() for line in available.split("\n\n", 1)[0].splitlines()]
        assert rows == [
            ["other", "Other", "lookups"],
            ["skill-writer", "Write", "skills"],
            ["weather", "(installed)", "Weather", "lookups"],
        ]

    def test_empty_everything(self, tmp_path, capsys):
        ws = tmp_path / "ws"
        ws.mkdir()
        with patch(
            "faffmonkey.cli.skill._find_project_root",
            return_value=tmp_path / "no-project",
        ):
            assert run_skill_list(ws) == 0
        assert capsys.readouterr().out.split() == [
            "Installed", "(workspace/skills/):", "none",
            "Available:", "none",
        ]


class TestUpdateSkillStaleness:
    def test_local_modification_reported(self, project_root, workspace, capsys):
        assert _install(project_root, workspace, "weather") == 0
        (workspace / "skills" / "weather" / "scripts" / "weather.py").write_text(
            "print('hacked')\n"
        )
        capsys.readouterr()
        with patch("faffmonkey.cli.update._find_project_root", return_value=project_root):
            _check_skill_staleness(workspace.parent, workspace)
        out = capsys.readouterr().out
        assert "skill weather: modified since install" in out
        assert "stale:" not in out

    @pytest.mark.parametrize(
        "source", ["../outside", "contrib/skills-other"], ids=["traversal", "sibling-prefix"],
    )
    def test_source_escape_rejected(self, project_root, workspace, capsys, source):
        assert _install(project_root, workspace, "weather") == 0
        origin_path = workspace / "skills" / ".origin.json"
        origin = json.loads(origin_path.read_text())
        outside = project_root / source
        outside.mkdir(parents=True)
        (outside / "SKILL.md").write_text("outside skill")
        origin["weather"]["source"] = source
        origin_path.write_text(json.dumps(origin))
        capsys.readouterr()
        with patch("faffmonkey.cli.update._find_project_root", return_value=project_root):
            _check_skill_staleness(workspace.parent, workspace)
        assert "escapes contrib/skills/" in capsys.readouterr().out


class TestSkillInstallGuardsBeforeDeleting:
    """Installation refuses symlinked destinations before replacing any files."""

    def test_symlinked_skills_dir_destroys_nothing(self, project_root, tmp_path):
        real_skills = tmp_path / "elsewhere"
        (real_skills / "weather").mkdir(parents=True)
        (real_skills / "weather" / "SKILL.md").write_text("# do not delete me")
        origin = real_skills / ".origin.json"
        origin.write_text(json.dumps({"weather": {"contrib_source_hash": "abc"}}))
        origin_before = origin.read_bytes()

        workspace = tmp_path / "workspace"
        workspace.mkdir()
        (workspace / "skills").symlink_to(real_skills)

        with pytest.raises(RuntimeError, match="symlink"):
            _install(project_root, workspace, "weather", force=True)

        assert (real_skills / "weather" / "SKILL.md").read_text() == "# do not delete me"
        assert origin.read_bytes() == origin_before


class TestInstallRecovery:
    def test_failed_copy_leaves_the_previous_install_intact(self, project_root, workspace):
        assert _install(project_root, workspace, "weather") == 0
        dest = workspace / "skills" / "weather"
        before = {p.relative_to(dest): p.read_bytes() for p in dest.rglob("*") if p.is_file()}
        origin_path = workspace / "skills" / ".origin.json"
        origin_before = origin_path.read_bytes()
        src_script = project_root / "contrib" / "skills" / "weather" / "scripts" / "weather.py"
        src_script.write_text("print('updated')\n")

        def failed_copy(src, staging, **kwargs):
            staging.mkdir()
            (staging / "SKILL.md").write_text("partial")
            raise OSError("disk full")

        with patch("faffmonkey.cli.skill.shutil.copytree", side_effect=failed_copy):
            with pytest.raises(OSError, match="disk full"):
                _install(project_root, workspace, "weather")

        assert {p.relative_to(dest): p.read_bytes() for p in dest.rglob("*") if p.is_file()} == before
        assert origin_path.read_bytes() == origin_before
        assert _install(project_root, workspace, "weather") == 0
        assert (dest / "scripts" / "weather.py").read_text() == "print('updated')\n"
        assert not (workspace / "skills" / "weather.new").exists()
        assert not (workspace / "skills" / "weather.old").exists()

    def test_edited_builtin_requires_force_to_reset(self, project_root, workspace, capsys):
        """Resetting an edited built-in requires force and restores its template."""
        _sync_builtin_skills(project_root / "templates/workspace/skills", workspace, workspace.parent)
        origin_path = workspace / "skills" / ".origin.json"
        origin_before = origin_path.read_bytes()
        deployed = workspace / "skills" / "memory-search" / "SKILL.md"
        deployed.write_text("# locally edited")
        capsys.readouterr()

        assert _install(project_root, workspace, "memory-search") == 1
        assert "--force" in capsys.readouterr().out
        assert deployed.read_text() == "# locally edited"
        assert origin_path.read_bytes() == origin_before

        assert _install(project_root, workspace, "memory-search", force=True) == 0
        template = project_root / "templates/workspace/skills/memory-search/SKILL.md"
        assert deployed.read_bytes() == template.read_bytes()


class TestInstallSetupChecklist:
    """Installation explains dependencies and follow-up setup without scheduling jobs."""

    def _make_skill(self, project_root, name, metadata=None, human=""):
        skill = project_root / "contrib" / "skills" / name
        (skill / "scripts").mkdir(parents=True)
        meta_line = f"metadata: '{metadata}'\n" if metadata else ""
        (skill / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: d\n{meta_line}---\nbody\n"
        )
        if human:
            (skill / "HUMAN.md").write_text(human)
        (skill / "scripts" / "run.py").write_text("print('x')\n")

    def test_key_in_state_env_counts_as_satisfied(
        self, project_root, workspace, capsys, monkeypatch,
    ):
        """A non-empty Compose value in state/.env satisfies the installer."""
        monkeypatch.delenv("FAKE_SKILL_KEY", raising=False)
        state = workspace.parent / "state"
        state.mkdir(parents=True, exist_ok=True)
        (state / ".env").write_text('export FAKE_SKILL_KEY = "abc123" # configured\n')
        self._make_skill(
            project_root, "needy",
            metadata='{"faffmonkey":{"requires":{"env":["FAKE_SKILL_KEY"]}}}',
        )
        assert _install(project_root, workspace, "needy") == 0
        out = capsys.readouterr().out
        assert "Declared dependencies are satisfied" in out

    def test_shell_only_key_is_reported_missing(self, project_root, workspace, capsys, monkeypatch):
        """A key exported only on the host does not reach the container."""
        monkeypatch.setenv("FAKE_SKILL_KEY", "host-only")
        self._make_skill(
            project_root, "needy",
            metadata='{"faffmonkey":{"requires":{"env":["FAKE_SKILL_KEY","FAKE_SKILL_CMD"]}}}',
        )
        assert _install(project_root, workspace, "needy") == 0
        out = capsys.readouterr().out
        assert "FAKE_SKILL_KEY in state/.env" in out
        assert "FAKE_SKILL_CMD in state/commands.json" in out
        assert "Declared dependencies are satisfied" not in out
        assert "Skill needy installed." in out

    def test_quoted_empty_key_is_reported_missing(self, project_root, workspace, capsys, monkeypatch):
        """An empty state/.env assignment cannot satisfy a required key."""
        monkeypatch.setenv("FAKE_SKILL_KEY", "host-only")
        state = workspace.parent / "state"
        state.mkdir()
        (state / ".env").write_text('FAKE_SKILL_KEY=""\n')
        self._make_skill(
            project_root, "needy",
            metadata='{"faffmonkey":{"requires":{"env":["FAKE_SKILL_KEY"]}}}',
        )
        assert _install(project_root, workspace, "needy") == 0
        out = capsys.readouterr().out
        assert "FAKE_SKILL_KEY in state/.env" in out
        assert "Declared dependencies are satisfied" not in out

    def test_commands_json_satisfies_required_key(self, project_root, workspace, capsys, monkeypatch):
        """A command-seam value reaches skill scripts without an exported key."""
        monkeypatch.delenv("FAKE_SKILL_KEY", raising=False)
        state = workspace.parent / "state"
        state.mkdir()
        (state / "commands.json").write_text('{"FAKE_SKILL_KEY": "configured-command"}')
        self._make_skill(
            project_root, "needy",
            metadata='{"faffmonkey":{"requires":{"env":["FAKE_SKILL_KEY"]}}}',
        )
        assert _install(project_root, workspace, "needy") == 0
        out = capsys.readouterr().out
        assert "Declared dependencies are satisfied" in out

    @pytest.mark.parametrize("available", [False, True], ids=["missing", "available"])
    def test_required_commands_are_checked_on_path(
        self, project_root, workspace, capsys, available,
    ):
        """The installer reports required commands according to their PATH availability."""
        self._make_skill(
            project_root, "needy",
            metadata='{"faffmonkey":{"requires":{"bins":["skill-command"]}}}',
        )
        with patch(
            "faffmonkey.cli.skill.shutil.which",
            return_value="/usr/bin/skill-command" if available else None,
        ):
            assert _install(project_root, workspace, "needy") == 0
        out = capsys.readouterr().out
        assert ("command skill-command" in out) is not available
        assert ("Declared dependencies are satisfied" in out) is available

    def test_command_seam_wiring_is_pointed_out(self, project_root, workspace, capsys):
        self._make_skill(
            project_root, "imagey",
            human="# setup\nAdd to `state/commands.json`:\n",
        )
        assert _install(project_root, workspace, "imagey") == 0
        out = capsys.readouterr().out
        assert "state/commands.json" in out

    def test_setup_steps_are_visible_without_dumping_the_manual(
        self, project_root, workspace, capsys,
    ):
        self._make_skill(
            project_root, "scheduled",
            human=(
                "# Scheduled skill\n\n"
                "## After installation\n\n"
                "- Required: schedule delivery.\n"
                "- Ask your agent to schedule it, or follow HUMAN.md yourself.\n\n"
                "### Optional integration\n\n"
                "Configure state/commands.json if wanted.\n\n"
                "## Setup\n\n"
                "Detailed instructions omitted from installer output.\n"
            ),
        )
        assert _install(project_root, workspace, "scheduled") == 0
        out = capsys.readouterr().out
        assert "Setup to check (if not already configured)" in out
        assert "Installation does not configure jobs or skill settings" in out
        assert "Required: schedule delivery" in out
        assert "Ask your agent to schedule it, or follow HUMAN.md yourself" in out
        assert "Configure state/commands.json if wanted" in out
        assert "Detailed instructions omitted" not in out
        assert "Optional: can back command seams" not in out
        assert str(workspace / "skills" / "scheduled" / "HUMAN.md") in out

    @pytest.mark.parametrize(("name", "expected"), [
        ("reminders", ["one shared `reminder-check`", "does not create a delivery job"]),
        ("word-daily", ["learning language", "Required for automatic daily delivery"]),
        ("digest-engine", ["separate cron job for each digest", "alone does not run anything"]),
        ("github-deps", ["public repositories", "On-demand checks do not need a job"]),
        ("weekly-state-of-me", ["Sundays at 08:00", "capable model slot", "journalImages"]),
        ("dreaming", ["after the nightly rollover", "Optional dream images"]),
        ("selfie", ["one or two reference photos inside the workspace", "No cron job is needed"]),
        ("aqi", ["Optional automation", "watch_threshold", "On-demand queries need no job"]),
        ("weather", ["Optional automation", "rain alerts", "On-demand queries need no job"]),
        ("calendar", ["at least one calendar source", "No scheduled job is needed"]),
        ("openrouter-image-simple", ["Optional integration", "IMAGE_GEN_CMD", "add them yourself"]),
        ("venice-ai-media", ["Optional integration", "IMAGE_GEN_CMD", "add them yourself"]),
    ])
    def test_shipped_skills_explain_setup_without_changing_jobs_or_settings(
        self, workspace, capsys, name, expected,
    ):
        project_root = Path(__file__).resolve().parent.parent
        config = workspace / "config"
        config.mkdir()
        jobs = config / "jobs.json"
        existing_jobs = '[{"id": "existing", "schedule": "0 8 * * *"}]\n'
        jobs.write_text(existing_jobs)
        settings = workspace / "skills-data" / name / "config.json"
        settings.parent.mkdir(parents=True)
        settings.write_text('{"operator_setting": "keep"}\n')
        commands = workspace.parent / "state" / "commands.json"
        commands.parent.mkdir()
        commands.write_text('{"EXISTING_CMD": "keep"}\n')

        assert _install(project_root, workspace, name) == 0
        out = " ".join(capsys.readouterr().out.split())
        for message in expected:
            assert message in out
        assert jobs.read_text() == existing_jobs
        assert settings.read_text() == '{"operator_setting": "keep"}\n'
        assert commands.read_text() == '{"EXISTING_CMD": "keep"}\n'
