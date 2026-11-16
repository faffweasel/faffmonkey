import json
import os
import stat
from unittest.mock import patch

import pytest

from faffmonkey.cli.init import (
    _AGENT_NAME_PLACEHOLDER,
    _AGENT_ROLE_PLACEHOLDER,
    _USER_NAME_PLACEHOLDER,
    _MEMORY_SEED_PLACEHOLDER,
    _parse_active_hours,
    _check_no_symlink_components,
    _confirm,
    _find_project_root,
    _write_if_missing,
    ensure_extensions_writable,
    run_init,
)
from faffmonkey.runtime.bootstrap import strip_html_comments


class TestConfirm:
    @pytest.mark.parametrize("answer, expected", [
        ("", True), ("y", True), ("Y", True), ("yes", True),
        ("n", False), ("no", False), ("YES", True), ("N", False),
        ("NO", False), ("  Yes  ", True),
    ])
    def test_answers(self, answer, expected, capsys):
        """Enter accepts, and explicit answers ignore case and whitespace."""
        with patch("builtins.input", return_value=answer) as ask:
            assert _confirm("Continue?") is expected
        ask.assert_called_once_with("Continue? [Y/n] ")
        assert capsys.readouterr().out == ""

    def test_unknown_answer_reprompts(self, capsys):
        """An unrecognised answer cannot silently accept or decline."""
        with patch("builtins.input", side_effect=["perhaps", "n"]) as ask:
            assert _confirm("Continue?") is False
        assert [call.args[0] for call in ask.call_args_list] == [
            "Continue? [Y/n] ", "Continue? [Y/n] ",
        ]
        assert capsys.readouterr().out == "Please answer y or n.\n"

    @pytest.mark.parametrize("interrupt", [EOFError, KeyboardInterrupt])
    def test_setup_interrupt_exits_with_status_one(self, interrupt, capsys):
        with patch("builtins.input", side_effect=interrupt):
            with pytest.raises(SystemExit) as exc:
                _confirm("Continue?")
        assert exc.value.code == 1
        assert capsys.readouterr().out == "\n"

    @pytest.mark.parametrize("interrupt", [EOFError, KeyboardInterrupt])
    def test_interrupt_is_raised_to_caller(self, interrupt, capsys):
        """Callers can handle EOF and Ctrl-C without the helper exiting."""
        with patch("builtins.input", side_effect=interrupt):
            with pytest.raises(interrupt):
                _confirm("Continue?", exit_on_eof_or_interrupt=False)
        assert capsys.readouterr().out == ""


@pytest.fixture
def project_dir(tmp_path):
    return tmp_path / "myproject"


@pytest.fixture(autouse=True)
def detected_timezone():
    with patch("faffmonkey.cli.init._detect_timezone", return_value="Europe/London") as detect:
        yield detect


def _run_init_noninteractive(base_path):
    # "" accepts the detected timezone and skips optional setup questions.
    with patch("builtins.input", return_value=""):
        run_init(base_path)


class TestInit:
    def test_closing_output_points_to_personality_files(self, project_dir, capsys):
        """Init directs the operator to finish the personality using operator-only guidance."""
        project_dir.mkdir()
        _run_init_noninteractive(project_dir)
        output = capsys.readouterr().out
        closing = output.split("Finish your agent's personality", 1)[1]
        for name in ("SOUL.md", "IDENTITY.md", "USER.md"):
            assert f"workspace/{name}" in closing
        assert "HTML comments" in closing and "guidance for you, the operator" in closing
        assert "never reach the agent" in closing
        assert closing.endswith('Run "faff setup provider" to configure your LLM.\n')

    def test_creates_directories(self, project_dir):
        project_dir.mkdir()
        _run_init_noninteractive(project_dir)

        for d in [
            "workspace",
            "workspace/memory",
            "workspace/memory/daily",
            "workspace/skills",
            "workspace/skills-data",
            "workspace/shared",
            "workspace/shared/inbox",
            "workspace/config",
            "workspace/documents",
            "workspace/tmp",
            "state",
            "state/backups",
            "extensions",
            "backups",
        ]:
            assert (project_dir / d).is_dir(), f"{d} not created"

    def test_does_not_create_contrib(self, project_dir):
        project_dir.mkdir()
        _run_init_noninteractive(project_dir)
        assert not (project_dir / "contrib").exists(), "contrib/ should not be created by init"

    def test_creates_config_json(self, project_dir):
        project_dir.mkdir()
        _run_init_noninteractive(project_dir)

        config_path = project_dir / "state" / "config.json"
        assert config_path.exists()
        config = json.loads(config_path.read_text())
        assert "timezone" in config
        assert config["models"] == {}
        assert config["tools"]["shell_exec"] == "ask"
        assert config["compaction"] == {
            "threshold": 0.75, "protect_last_n": 20, "hard_message_limit": 400,
        }

    def test_creates_env_file(self, project_dir):
        project_dir.mkdir()
        _run_init_noninteractive(project_dir)

        env_path = project_dir / "state" / ".env"
        assert env_path.exists()
        content = env_path.read_text()
        assert "OPENROUTER_API_KEY" in content

    def test_creates_jobs_json_in_config(self, project_dir):
        project_dir.mkdir()
        _run_init_noninteractive(project_dir)

        jobs_path = project_dir / "workspace" / "config" / "jobs.json"
        assert jobs_path.exists(), "jobs.json should be in workspace/config/"
        assert json.loads(jobs_path.read_text()) == []
        assert not (project_dir / "workspace" / "jobs.json").exists(), (
            "jobs.json should not be at workspace/ root"
        )

    def test_creates_requirements_extra(self, project_dir):
        project_dir.mkdir()
        _run_init_noninteractive(project_dir)
        assert (project_dir / "requirements.extra.txt").exists()

    def test_creates_origin_json(self, project_dir):
        project_dir.mkdir()
        _run_init_noninteractive(project_dir)

        origin = project_dir / "extensions" / ".origin.json"
        assert origin.exists()
        assert json.loads(origin.read_text()) == {}

    def test_copies_workspace_templates(self, project_dir):
        project_dir.mkdir()
        _run_init_noninteractive(project_dir)

        for name in ["SOUL.md", "IDENTITY.md", "USER.md", "AGENTS.md", "HEARTBEAT.md"]:
            assert (project_dir / "workspace" / name).exists(), f"{name} not copied"

    def test_idempotent_never_overwrites(self, project_dir):
        project_dir.mkdir()
        _run_init_noninteractive(project_dir)

        config_path = project_dir / "state" / "config.json"
        config_path.write_text('{"custom": true}')

        jobs_path = project_dir / "workspace" / "config" / "jobs.json"
        jobs_path.write_text('[{"id": "test"}]')

        soul_path = project_dir / "workspace" / "SOUL.md"
        soul_path.write_text("my custom soul")

        _run_init_noninteractive(project_dir)

        config = json.loads(config_path.read_text())
        assert config["custom"] is True
        assert "timezone" in config
        assert jobs_path.read_text() == '[{"id": "test"}]'
        assert soul_path.read_text() == "my custom soul"

    def test_runs_twice_without_error(self, project_dir):
        project_dir.mkdir()
        _run_init_noninteractive(project_dir)
        _run_init_noninteractive(project_dir)

    def test_invalid_timezone_rejected_and_reprompted(self, project_dir):
        project_dir.mkdir()
        inputs = iter(["n", "Nope/Fake", "Europe/London", "", "", "", "", "", ""])
        with patch("builtins.input", side_effect=inputs):
            run_init(project_dir)

        config = json.loads((project_dir / "state" / "config.json").read_text())
        assert config["timezone"] == "Europe/London"

    def test_timezone_updated_in_existing_config(self, project_dir):
        project_dir.mkdir()
        state_dir = project_dir / "state"
        state_dir.mkdir(parents=True)
        config_path = state_dir / "config.json"
        config_path.write_text(json.dumps({"timezone": "UTC", "custom": 42}))

        inputs = iter(["n", "Asia/Tokyo", "", "", "", "", "", ""])
        with patch("builtins.input", side_effect=inputs):
            run_init(project_dir)

        config = json.loads(config_path.read_text())
        assert config["timezone"] == "Asia/Tokyo"
        assert config["custom"] == 42

    def test_ctrl_c_aborts_instead_of_skipping(self, project_dir, capsys):
        project_dir.mkdir()
        with patch("builtins.input", side_effect=["", "", "Alex", KeyboardInterrupt]):
            with pytest.raises(SystemExit) as exc:
                run_init(project_dir)
        assert exc.value.code == 1
        assert "Aborted" in capsys.readouterr().out
        assert not (project_dir / "state" / "config.json").exists()
        assert not (project_dir / "workspace" / "IDENTITY.md").exists()

    def test_ctrl_c_at_timezone_prompt_aborts(self, project_dir):
        project_dir.mkdir()
        with patch("builtins.input", side_effect=KeyboardInterrupt):
            with pytest.raises(SystemExit):
                run_init(project_dir)
        assert not (project_dir / "state" / "config.json").exists()

    def test_closed_stdin_still_skips(self, project_dir):
        # Non-interactive init (stdin not a tty) must keep working.
        project_dir.mkdir()
        with patch("builtins.input", side_effect=EOFError):
            run_init(project_dir)
        assert (project_dir / "state" / "config.json").exists()

    def test_gibberish_confirmation_reprompts(self, project_dir, capsys):
        project_dir.mkdir()
        inputs = iter(["gfdgd", "y", "", "", "", "", "", ""])
        with patch("builtins.input", side_effect=inputs) as mock_input:
            run_init(project_dir)
        assert mock_input.call_count == 8
        assert mock_input.call_args_list[0] == mock_input.call_args_list[1]
        assert "\n  Please answer y or n.\n" in capsys.readouterr().out

    def test_import_does_not_call_find_project_root(self):
        import importlib
        import faffmonkey.cli.init
        import faffmonkey.cli.setup_provider
        importlib.reload(faffmonkey.cli.init)
        importlib.reload(faffmonkey.cli.setup_provider)

    def test_template_dir_resolves_to_project_root(self):
        project_root = _find_project_root()
        template_dir = project_root / "templates"
        assert template_dir.is_dir(), f"templates dir does not exist: {template_dir}"
        assert (project_root / "pyproject.toml").exists(), (
            "project root should contain pyproject.toml"
        )

    def test_env_file_mode_0600(self, project_dir):
        project_dir.mkdir()
        _run_init_noninteractive(project_dir)
        env_path = project_dir / "state" / ".env"
        mode = stat.S_IMODE(os.stat(env_path).st_mode)
        assert mode == 0o600

    def test_state_dir_mode_0700(self, project_dir):
        project_dir.mkdir()
        _run_init_noninteractive(project_dir)
        state_path = project_dir / "state"
        mode = stat.S_IMODE(os.stat(state_path).st_mode)
        assert mode == 0o700

    def test_extensions_dir_mode_0700(self, project_dir):
        project_dir.mkdir()
        _run_init_noninteractive(project_dir)
        extensions_path = project_dir / "extensions"
        mode = stat.S_IMODE(os.stat(extensions_path).st_mode)
        assert mode == 0o700

    def test_backups_dir_mode_0700(self, project_dir):
        project_dir.mkdir()
        _run_init_noninteractive(project_dir)
        backups_path = project_dir / "state" / "backups"
        mode = stat.S_IMODE(os.stat(backups_path).st_mode)
        assert mode == 0o700


class TestTimezoneSelection:
    @pytest.fixture(autouse=True)
    def timezone_questions(self, detected_timezone):
        detected_timezone.return_value = "UTC"
        zones = {
            "Africa/Cairo", "Africa/Johannesburg",
            "America/Argentina/San_Juan", "America/Argentina/San_Luis",
            "America/Bahia", "America/Bahia_Banderas", "America/Chicago",
            "America/Los_Angeles", "America/New_York", "America/Santiago",
            "America/Santo_Domingo", "Asia/Bangkok", "Asia/Kolkata",
            "Asia/Shanghai", "Asia/Tokyo", "Australia/Perth", "Europe/Berlin",
            "Europe/London", "Pacific/Auckland", "UTC",
        }
        with patch("faffmonkey.cli.init.available_timezones", return_value=zones):
            yield

    def test_undetected_timezone_requires_an_answer(self, project_dir, capsys):
        project_dir.mkdir()
        with patch("builtins.input", side_effect=["", "London", "", *[""] * 6]) as ask:
            run_init(project_dir)

        config = json.loads((project_dir / "state" / "config.json").read_text())
        assert config["timezone"] == "Europe/London"
        prompts = [call.args[0] for call in ask.call_args_list]
        assert "city or zone name" in prompts[0]
        assert prompts[0] == prompts[1]
        assert prompts[2] == "  Use Europe/London? [Y/n] "
        assert all("Use UTC?" not in prompt for prompt in prompts)
        output = capsys.readouterr().out
        assert "timezone could not be detected" in output
        assert "Please enter a city or zone name" in output

    @pytest.mark.parametrize("answers, expected", [
        (["  new york  ", ""], "America/New_York"),
        (["utc"], "UTC"),
        (["asia/tokyo"], "Asia/Tokyo"),
        (["lOnDoN", "yes"], "Europe/London"),
        (["lon", "y"], "Europe/London"),
        (["Bahia", ""], "America/Bahia"),
        (["London", "n", "utc"], "UTC"),
    ])
    def test_city_and_zone_names_save_listed_spelling(self, project_dir, answers, expected):
        project_dir.mkdir()
        with (
            patch("builtins.input", side_effect=[*answers, *[""] * 6]) as ask,
            patch("faffmonkey.cli.init.ZoneInfo") as zone_info,
        ):
            run_init(project_dir)

        config = json.loads((project_dir / "state" / "config.json").read_text())
        assert config["timezone"] == expected
        assert ask.call_count == len(answers) + 6
        zone_info.assert_not_called()

    @pytest.mark.parametrize("number, expected", [
        (1, "America/Argentina/San_Juan"),
        (2, "America/Argentina/San_Luis"),
        (3, "America/Santiago"),
        (4, "America/Santo_Domingo"),
    ])
    def test_number_selects_the_displayed_zone(self, project_dir, capsys, number, expected):
        project_dir.mkdir()
        with patch("builtins.input", side_effect=["san", str(number), *[""] * 6]):
            run_init(project_dir)

        output = capsys.readouterr().out
        assert f"  {number}. {expected}\n" in output
        config = json.loads((project_dir / "state" / "config.json").read_text())
        assert config["timezone"] == expected

    @pytest.mark.parametrize("choice", ["", "0", "5", "-1", "London", "²"])
    def test_invalid_number_returns_to_city_prompt(self, project_dir, choice):
        project_dir.mkdir()
        with patch("builtins.input", side_effect=["san", choice, "utc", *[""] * 6]) as ask:
            run_init(project_dir)

        config = json.loads((project_dir / "state" / "config.json").read_text())
        assert config["timezone"] == "UTC"
        assert ask.call_args_list[0] == ask.call_args_list[2]

    @pytest.mark.parametrize("text, message", [
        ("a", "14 timezones match. Please enter more of the name."),
        ("Hanoi", "No timezone is named after that city"),
    ])
    def test_unresolved_city_asks_again(self, project_dir, capsys, text, message):
        project_dir.mkdir()
        with patch("builtins.input", side_effect=[text, "utc", *[""] * 6]) as ask:
            run_init(project_dir)

        output = capsys.readouterr().out
        assert message in output
        if text == "Hanoi":
            assert "nearby large city" in output
            assert "timedatectl on the host" in output
        assert ask.call_args_list[0] == ask.call_args_list[1]
        config = json.loads((project_dir / "state" / "config.json").read_text())
        assert config["timezone"] == "UTC"

    def test_configured_utc_is_offered_on_rerun(self, project_dir, capsys):
        project_dir.mkdir()
        with patch("builtins.input", side_effect=["utc", *[""] * 6]):
            run_init(project_dir)
        capsys.readouterr()

        with patch("builtins.input", return_value="") as ask:
            run_init(project_dir)

        assert "Configured timezone: UTC" in capsys.readouterr().out
        assert ask.call_args_list[0].args[0] == "  Use UTC? [Y/n] "
        config = json.loads((project_dir / "state" / "config.json").read_text())
        assert config["timezone"] == "UTC"

    def test_detected_zone_is_offered_on_enter(self, project_dir, detected_timezone, capsys):
        project_dir.mkdir()
        detected_timezone.return_value = "Asia/Tokyo"
        with patch("builtins.input", return_value="") as ask:
            run_init(project_dir)

        assert "Detected timezone: Asia/Tokyo" in capsys.readouterr().out
        assert ask.call_args_list[0].args[0] == "  Use Asia/Tokyo? [Y/n] "
        config = json.loads((project_dir / "state" / "config.json").read_text())
        assert config["timezone"] == "Asia/Tokyo"

    @pytest.mark.parametrize("answers", [
        [EOFError],
        ["London", EOFError],
        ["san", EOFError],
    ])
    def test_eof_at_any_timezone_question_saves_utc(self, project_dir, answers):
        project_dir.mkdir()
        with patch("builtins.input", side_effect=[*answers, *[""] * 6]):
            run_init(project_dir)

        config = json.loads((project_dir / "state" / "config.json").read_text())
        assert config["timezone"] == "UTC"

    @pytest.mark.parametrize("answers", [
        [KeyboardInterrupt],
        ["London", KeyboardInterrupt],
        ["san", KeyboardInterrupt],
    ])
    def test_ctrl_c_at_any_timezone_question_aborts(self, project_dir, answers):
        project_dir.mkdir()
        with patch("builtins.input", side_effect=answers):
            with pytest.raises(SystemExit) as exc:
                run_init(project_dir)

        assert exc.value.code == 1
        assert not (project_dir / "state" / "config.json").exists()

    @pytest.mark.parametrize("configured, expected", [
        (False, "Asia/Tokyo"),
        (True, "Europe/London"),
    ])
    def test_eof_at_default_confirmation_keeps_the_offered_zone(
        self, project_dir, detected_timezone, configured, expected,
    ):
        """Non-interactive init never replaces a configured or detected zone with UTC."""
        project_dir.mkdir()
        detected_timezone.return_value = "Asia/Tokyo"
        config_path = project_dir / "state" / "config.json"
        if configured:
            config_path.parent.mkdir()
            config_path.write_text(json.dumps({"timezone": "Europe/London"}))
        with patch("builtins.input", side_effect=EOFError):
            run_init(project_dir)

        assert json.loads(config_path.read_text())["timezone"] == expected


class TestSymlinkRefusal:
    def test_write_if_missing_refuses_symlink(self, tmp_path):
        real = tmp_path / "real.txt"
        real.write_text("original")
        link = tmp_path / "link.txt"
        link.symlink_to(real)
        result = _write_if_missing(link, "overwritten")
        assert result is False
        assert real.read_text() == "original"

    def test_init_symlink_at_state_dir_raises(self, tmp_path):
        base = tmp_path / "project"
        base.mkdir()
        attacker_dir = tmp_path / "attacker"
        attacker_dir.mkdir()
        (base / "state").symlink_to(attacker_dir)
        with pytest.raises(RuntimeError, match="is a symlink"):
            _run_init_noninteractive(base)

    def test_init_existing_dir_remediates_permissions(self, tmp_path):
        base = tmp_path / "project"
        base.mkdir()
        state_dir = base / "state"
        state_dir.mkdir()
        os.chmod(state_dir, 0o755)
        assert stat.S_IMODE(os.stat(state_dir).st_mode) == 0o755
        _run_init_noninteractive(base)
        assert stat.S_IMODE(os.stat(state_dir).st_mode) == 0o700

    def test_init_survives_readonly_sensitive_dir(self, tmp_path, capsys):
        base = tmp_path / "project"
        base.mkdir()
        ext_dir = base / "extensions"
        ext_dir.mkdir()

        real_chmod = os.chmod

        def failing_chmod(path, mode, **kwargs):
            if str(path) == str(ext_dir):
                raise OSError(30, "Read-only file system", str(path))
            real_chmod(path, mode, **kwargs)

        with patch("faffmonkey.cli.init.os.chmod", side_effect=failing_chmod):
            _run_init_noninteractive(base)
        assert "cannot chmod" in capsys.readouterr().out
        assert (base / "workspace" / "SOUL.md").exists()

    def test_ensure_extensions_writable_passes(self, tmp_path):
        d = tmp_path / "extensions"
        d.mkdir()
        ensure_extensions_writable(d)

    def test_ensure_extensions_writable_missing_dir_passes(self, tmp_path):
        ensure_extensions_writable(tmp_path / "extensions")

    def test_ensure_extensions_writable_read_only_exits(self, tmp_path, capsys):
        d = tmp_path / "extensions"
        d.mkdir()
        os.chmod(d, 0o500)
        try:
            with pytest.raises(SystemExit):
                ensure_extensions_writable(d)
        finally:
            os.chmod(d, 0o700)
        assert "on the host" in capsys.readouterr().out

    def test_check_no_symlink_components_clean_path(self, tmp_path):
        root = tmp_path / "project"
        root.mkdir()
        (root / "workspace").mkdir()
        _check_no_symlink_components(root / "workspace" / "file.txt", root)

    def test_check_no_symlink_components_detects_symlink(self, tmp_path):
        root = tmp_path / "project"
        root.mkdir()
        attacker = tmp_path / "attacker"
        attacker.mkdir()
        (root / "workspace").symlink_to(attacker)
        with pytest.raises(RuntimeError, match="is a symlink"):
            _check_no_symlink_components(root / "workspace" / "file.txt", root)


class TestInitIdentity:
    _ANSWERS = [
        "n", "Pacific/Auckland", "6-21", "Alex", "Scout", "trip planner",
        "Based in Lisbon", "Lisbon", "Portugal",
    ]

    @pytest.mark.parametrize("template, placeholder, answer", [
        ("IDENTITY.md", _AGENT_NAME_PLACEHOLDER, "Scout"),
        ("IDENTITY.md", _AGENT_ROLE_PLACEHOLDER, "trip planner"),
        ("USER.md", _USER_NAME_PLACEHOLDER, "Alex"),
        ("MEMORY.md", _MEMORY_SEED_PLACEHOLDER, "Based in Lisbon"),
    ])
    def test_renders_answers_without_placeholders(self, project_dir, template, placeholder, answer):
        """Each setup answer replaces its placeholder in the installed file."""
        project_dir.mkdir()
        with patch("builtins.input", side_effect=iter(self._ANSWERS)):
            run_init(project_dir)

        rendered = (project_dir / "workspace" / template).read_text()
        assert answer in rendered
        assert placeholder not in rendered

    def test_only_answered_identity_facts_reach_the_model(self, project_dir):
        """Setup exposes identity facts while optional guidance stays out of the prompt."""
        project_dir.mkdir()
        with patch("builtins.input", side_effect=iter(self._ANSWERS)) as ask:
            run_init(project_dir)

        assert ask.call_count == len(self._ANSWERS)
        assert all("communication style" not in call.args[0].lower() for call in ask.call_args_list)

        identity = (project_dir / "workspace" / "IDENTITY.md").read_text()
        assert [line.strip() for line in strip_html_comments(identity).splitlines() if line.strip()] == [
            "# IDENTITY.md", "Name: Scout", "Role: trip planner",
        ]

        user = (project_dir / "workspace" / "USER.md").read_text()
        assert [line.strip() for line in strip_html_comments(user).splitlines() if line.strip()] == [
            "# USER.md", "Name: Alex",
        ]
        config = json.loads((project_dir / "state" / "config.json").read_text())
        assert config["timezone"] == "Pacific/Auckland"
        assert "Pacific/Auckland" not in user

        memory = (project_dir / "workspace" / "MEMORY.md").read_text()
        assert "- Based in Lisbon" in memory
        assert "<!-- Persistent facts" not in memory
        assert "## Active projects" in memory

    def test_empty_answers_keep_placeholders(self, project_dir):
        project_dir.mkdir()
        _run_init_noninteractive(project_dir)

        identity = (project_dir / "workspace" / "IDENTITY.md").read_text()
        assert "Name: <!-- Your agent's name -->" in identity
        assert "Role: personal assistant" in identity

        user = (project_dir / "workspace" / "USER.md").read_text()
        assert "Name: <!-- Your name -->" in user

        memory = (project_dir / "workspace" / "MEMORY.md").read_text()
        assert "## Key facts" in memory
        assert "<!-- Persistent facts" in memory

    def test_rerun_skips_identity_prompts(self, project_dir):
        project_dir.mkdir()
        with patch("builtins.input", side_effect=iter(self._ANSWERS)):
            run_init(project_dir)

        with patch("builtins.input", side_effect=iter(["y", ""])) as mock_input:
            run_init(project_dir)

        assert mock_input.call_count == 2
        assert "Scout" in (project_dir / "workspace" / "IDENTITY.md").read_text()
        memory = (project_dir / "workspace" / "MEMORY.md").read_text()
        assert memory.count("Based in Lisbon") == 1

    def test_installs_builtin_skills(self, project_dir):
        project_dir.mkdir()
        _run_init_noninteractive(project_dir)

        skills = project_dir / "workspace" / "skills"
        for name in [
            "carry-over", "cron-manager", "heartbeat", "memory-search",
            "morning-routine", "preconscious", "skill-writer",
        ]:
            assert (skills / name / "SKILL.md").exists(), f"{name} not installed"

    def test_rerun_does_not_overwrite_skills(self, project_dir):
        project_dir.mkdir()
        _run_init_noninteractive(project_dir)

        skill_md = project_dir / "workspace" / "skills" / "heartbeat" / "SKILL.md"
        skill_md.write_text("customised")
        _run_init_noninteractive(project_dir)

        assert skill_md.read_text() == "customised"


class TestInitLocation:
    @pytest.mark.parametrize("country", ["Portugal", ""])
    def test_saves_current_and_home_with_chosen_timezone(self, project_dir, country):
        """Init records the user's place without inventing coordinates or a country."""
        answers = ["n", "Pacific/Auckland", "", "", "", "", "", "Lisbon", country]
        with patch("builtins.input", side_effect=answers):
            run_init(project_dir)

        location = json.loads((project_dir / "workspace/config/location.json").read_text())
        config = json.loads((project_dir / "state/config.json").read_text())
        expected = {"city": "Lisbon", "timezone": "Pacific/Auckland"}
        if country:
            expected["country"] = country
        assert location == {"current": expected, "home": expected}
        assert location["current"]["timezone"] == config["timezone"]

    def test_skipped_city_writes_no_location(self, project_dir):
        """Skipping the city leaves location unset and skips the country question."""
        with patch("builtins.input", return_value="") as ask:
            run_init(project_dir)

        prompts = [call.args[0] for call in ask.call_args_list]
        assert "  Your city: " in prompts
        assert "  Your country: " not in prompts
        assert not (project_dir / "workspace/config/location.json").exists()

    def test_existing_location_is_not_asked_or_changed(self, project_dir):
        """Even a customised location file is preserved without location questions."""
        _run_init_noninteractive(project_dir)
        path = project_dir / "workspace/config/location.json"
        original = b'{"current": {"city": "Hanoi", "lat": 21.028, "lng": 105.854}, "note": "keep"}\n'
        path.write_bytes(original)

        with patch("builtins.input", side_effect=["n", "Asia/Tokyo", ""]) as ask:
            run_init(project_dir)

        prompts = [call.args[0] for call in ask.call_args_list]
        assert all("Your city" not in prompt and "Your country" not in prompt for prompt in prompts)
        assert path.read_bytes() == original


class TestInitCommandsFile:
    def test_memory_rules_are_created_once(self, project_dir):
        """Initialisation supplies memory rules without replacing operator edits."""
        project_dir.mkdir()
        _run_init_noninteractive(project_dir)
        template = _find_project_root() / "templates/state/memory-rules.md"
        rules = project_dir / "state/memory-rules.md"
        assert rules.read_bytes() == template.read_bytes()
        rules.write_text("Keep the mood.\n")
        _run_init_noninteractive(project_dir)
        assert rules.read_text() == "Keep the mood.\n"

    def test_creates_empty_commands_json(self, project_dir):
        project_dir.mkdir()
        _run_init_noninteractive(project_dir)
        commands_path = project_dir / "state" / "commands.json"
        assert commands_path.read_text() == "{}\n"

    def test_rerun_does_not_overwrite_commands_json(self, project_dir):
        project_dir.mkdir()
        _run_init_noninteractive(project_dir)
        commands_path = project_dir / "state" / "commands.json"
        commands_path.write_text('{"IMAGE_GEN_CMD": "custom"}')
        _run_init_noninteractive(project_dir)
        assert commands_path.read_text() == '{"IMAGE_GEN_CMD": "custom"}'


class TestInitSurvivesDamage:
    """init is the documented repair, so it must not crash on the damage it repairs."""

    @pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory modes")
    def test_unwritable_data_root_explains_itself(self, project_dir):
        """An unwritable data root produces an actionable permission error."""
        project_dir.mkdir(mode=0o500)
        try:
            with pytest.raises(SystemExit) as exc:
                _run_init_noninteractive(project_dir)
        finally:
            project_dir.chmod(0o700)
        message = str(exc.value)
        assert "permission denied" in message
        assert "mkdir -p" in message

    def test_corrupt_config_is_kept_aside_and_recreated(self, project_dir):
        project_dir.mkdir()
        (project_dir / "state").mkdir()
        config_path = project_dir / "state" / "config.json"
        config_path.write_text('{"models": {"main": {"provider":"x"')

        _run_init_noninteractive(project_dir)

        assert json.loads(config_path.read_text())["models"] == {}
        assert (project_dir / "state" / "config.json.corrupt").exists()

    def test_non_dict_config_is_kept_aside(self, project_dir):
        project_dir.mkdir()
        (project_dir / "state").mkdir()
        config_path = project_dir / "state" / "config.json"
        config_path.write_text('["not", "an", "object"]')

        _run_init_noninteractive(project_dir)

        assert isinstance(json.loads(config_path.read_text()), dict)
        assert (project_dir / "state" / "config.json.corrupt").exists()

    def test_configured_timezone_survives_a_rerun(self, project_dir):
        project_dir.mkdir()
        (project_dir / "state").mkdir()
        config_path = project_dir / "state" / "config.json"
        config_path.write_text(json.dumps({
            "timezone": "Europe/London", "models": {},
        }))

        _run_init_noninteractive(project_dir)

        assert json.loads(config_path.read_text())["timezone"] == "Europe/London"

    def test_invalid_configured_timezone_is_not_reused(self, project_dir):
        project_dir.mkdir()
        (project_dir / "state").mkdir()
        config_path = project_dir / "state" / "config.json"
        config_path.write_text(json.dumps({
            "timezone": "Mars/Olympus_Mons", "models": {},
        }))

        _run_init_noninteractive(project_dir)

        tz = json.loads(config_path.read_text())["timezone"]
        assert tz != "Mars/Olympus_Mons"


def _answering(active_hours: list[str]):
    """input() that answers the active-hours prompt from a list and
    everything else with Enter."""
    answers = iter(active_hours)

    def fake_input(prompt: str) -> str:
        return next(answers) if "Active hours" in prompt else ""
    return fake_input


class TestActiveHours:
    """Init validates and persists heartbeat active hours, reusing configured
    hours as the default on reruns."""

    def test_default_is_offered_and_kept_on_enter(self, project_dir, capsys):
        project_dir.mkdir()
        _run_init_noninteractive(project_dir)
        config = json.loads((project_dir / "state" / "config.json").read_text())
        assert config["heartbeat"]["active_hours"] == [9, 22]
        assert "heartbeat active hours: 09:00-22:00" in capsys.readouterr().out

    def test_overnight_range_is_written(self, project_dir):
        project_dir.mkdir()
        with patch("builtins.input", side_effect=_answering(["22-7"])):
            run_init(project_dir)
        config = json.loads((project_dir / "state" / "config.json").read_text())
        assert config["heartbeat"]["active_hours"] == [22, 7]

    def test_bad_ranges_are_reprompted(self, project_dir):
        project_dir.mkdir()
        bad_then_good = ["9:30-22", "25-3", "9-9", "nine-ten", "08:00-23:00"]
        with patch("builtins.input", side_effect=_answering(bad_then_good)):
            run_init(project_dir)
        config = json.loads((project_dir / "state" / "config.json").read_text())
        assert config["heartbeat"]["active_hours"] == [8, 23]

    def test_configured_hours_are_the_default_on_rerun(self, project_dir, capsys):
        project_dir.mkdir()
        state_dir = project_dir / "state"
        state_dir.mkdir(parents=True)
        config_path = state_dir / "config.json"
        config_path.write_text(json.dumps({
            "timezone": "Europe/London",
            "heartbeat": {"enabled": True, "active_hours": [7, 20], "ack_max_chars": 300},
        }))
        _run_init_noninteractive(project_dir)
        config = json.loads(config_path.read_text())
        assert config["heartbeat"]["active_hours"] == [7, 20]
        assert config["heartbeat"]["ack_max_chars"] == 300
        assert "heartbeat active hours: 07:00-20:00" in capsys.readouterr().out

    def test_config_without_heartbeat_block_gains_one(self, project_dir):
        project_dir.mkdir()
        state_dir = project_dir / "state"
        state_dir.mkdir(parents=True)
        config_path = state_dir / "config.json"
        config_path.write_text(json.dumps({"timezone": "UTC", "custom": 42}))
        with patch("builtins.input", side_effect=_answering(["6-21"])):
            run_init(project_dir)
        config = json.loads(config_path.read_text())
        assert config["heartbeat"]["active_hours"] == [6, 21]
        assert config["heartbeat"]["enabled"] is True
        assert config["custom"] == 42


@pytest.mark.parametrize("text, expected", [
    ("9-22", (9, 22)),
    ("09:00-22:00", (9, 22)),
    ("22 - 7", (22, 7)),
    ("0-23", (0, 23)),
    ("9-24", None),
    ("9:15-22", None),
    ("9", None),
    ("9-22-23", None),
    ("12-12", None),
    ("-9", None),
])
def test_parse_active_hours(text, expected):
    assert _parse_active_hours(text) == expected
