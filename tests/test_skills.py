import json
import re
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from faffmonkey.config import CompactionConfig, Config, HeartbeatConfig, ModelConfig
from faffmonkey.runtime.loop import handle_slash_command
from faffmonkey.runtime.skills import (
    invoke,
    load_full,
    parse_frontmatter,
    parse_media_lines,
    scan_skills,
    skill_requirements,
)
from faffmonkey.runtime.tools import ToolRegistry
from faffmonkey.types import OutboundMessage, ToolCall


def _make_config(**overrides) -> Config:
    defaults = {
        "models": {
            "main": ModelConfig(
                provider="ollama-local", model="llama3",
                base_url="http://localhost:11434/v1", api_key="",
            ),
        },
        "routing": {"conversation": "main"},
        "fallback_models": [],
        "timezone": ZoneInfo("UTC"),
        "heartbeat": HeartbeatConfig(),
        "compaction": CompactionConfig(),
        "channels": {},
        "tool_permissions": {
            "file_read": "always",
            "file_write": "always",
            "web_search": "always",
            "web_fetch": "always",
            "shell_exec": "ask",
            "skill_invoke": "always",
        },
    }
    defaults.update(overrides)
    return Config(**defaults)


def _slash_command(
    text: str, config: Config, clear_history: Callable[[], None], **kwargs,
) -> str | OutboundMessage | None:
    kwargs.setdefault("new_session", MagicMock())
    kwargs.setdefault("status_fn", MagicMock())
    kwargs.setdefault("delete_fn", MagicMock())
    return handle_slash_command(text, config, clear_history, **kwargs)


def _setup_skill(workspace, name, frontmatter, script_name=None, script_content=None):
    skill_dir = workspace / "skills" / name
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(frontmatter)
    scripts_dir = skill_dir / "scripts"
    scripts_dir.mkdir()
    if script_name and script_content:
        script = scripts_dir / script_name
        script.write_text(script_content)
    return skill_dir


class TestParseFrontmatter:
    def test_empty_string(self):
        assert parse_frontmatter("") == {}

    def test_no_frontmatter(self):
        assert parse_frontmatter("just some text") == {}

    def test_quoted_values(self):
        text = '---\nname: "my-skill"\ndescription: \'does stuff\'\n---\n'
        result = parse_frontmatter(text)
        assert result["name"] == "my-skill"
        assert result["description"] == "does stuff"

    def test_colon_in_value(self):
        text = "---\nname: weather\ndescription: Check weather: AQI and temp\n---\n"
        result = parse_frontmatter(text)
        assert result["description"] == "Check weather: AQI and temp"


class TestScanSkills:
    def test_scans_multiple_skills(self, tmp_path):
        _setup_skill(tmp_path, "weather", "---\nname: weather\ndescription: Check weather\n---\n")
        _setup_skill(tmp_path, "cron", "---\nname: cron-manager\ndescription: Manage cron\n---\n")
        result = scan_skills(tmp_path)
        assert len(result) == 2
        names = [r[0] for r in result]
        assert "weather" in names
        assert "cron-manager" in names

    def test_skips_dir_without_skill_md(self, tmp_path):
        (tmp_path / "skills" / "incomplete").mkdir(parents=True)
        (tmp_path / "skills" / "incomplete" / "README.md").write_text("nothing")
        assert scan_skills(tmp_path) == []

    def test_uses_dirname_when_no_name(self, tmp_path):
        _setup_skill(tmp_path, "my-skill", "---\ndescription: does stuff\n---\n")
        result = scan_skills(tmp_path)
        assert result[0][0] == "my-skill"
        assert result[0][1] == "does stuff"

    def test_no_skills_dir(self, tmp_path):
        assert scan_skills(tmp_path) == []

    def test_nonexistent_workspace(self, tmp_path):
        assert scan_skills(tmp_path / "nope") == []

    def test_skips_files_in_skills_dir(self, tmp_path):
        skills = tmp_path / "skills"
        skills.mkdir()
        (skills / "stray_file.md").write_text("not a skill dir")
        assert scan_skills(tmp_path) == []

    def test_live_on_creation(self, tmp_path):
        assert scan_skills(tmp_path) == []
        _setup_skill(tmp_path, "new-skill", "---\nname: new-skill\ndescription: new\n---\n")
        result = scan_skills(tmp_path)
        assert len(result) == 1
        assert result[0][0] == "new-skill"


class TestLoadFull:
    def test_returns_none_for_missing(self, tmp_path):
        assert load_full(tmp_path, "nonexistent") is None

    def test_returns_none_when_dir_exists_but_no_skill_md(self, tmp_path):
        (tmp_path / "skills" / "broken").mkdir(parents=True)
        assert load_full(tmp_path, "broken") is None


class TestParseMediaLines:
    @pytest.mark.parametrize("path", ["shared/my chart.png", "../outside.png", "/etc/passwd", ""])
    def test_paths_stay_inside_workspace(self, tmp_path, path):
        """Authenticated attachments still obey workspace containment."""
        prefix = "MEDIA-" + "a" * 32 + ":"
        if path.startswith("shared/"):
            (tmp_path / "shared").mkdir()
            (tmp_path / path).write_bytes(b"image")
        files, notices = parse_media_lines(f"  {prefix} {path}  ", tmp_path, prefix)
        assert files == ([tmp_path / path] if path.startswith("shared/") else [])
        assert notices == (
            [f"[attachment not sent: {path} (outside workspace)]"]
            if path in ("../outside.png", "/etc/passwd") else []
        )


class TestInvoke:
    def test_runs_script_and_captures_output(self, tmp_path):
        script = "import sys; print('hello from skill')"
        _setup_skill(tmp_path, "greeter", "---\nname: greeter\n---\n", "greet.py", script)
        output, attachments, is_error = invoke(tmp_path, "greeter", "greet")
        assert "hello from skill" in output
        assert not is_error
        assert attachments == []

    def test_script_not_found(self, tmp_path):
        _setup_skill(tmp_path, "empty", "---\nname: empty\n---\n")
        output, attachments, is_error = invoke(tmp_path, "empty", "missing")
        assert "script not found" in output
        assert is_error

    def test_script_error_returns_stderr(self, tmp_path):
        script = "import sys; print('oh no', file=sys.stderr); sys.exit(1)"
        _setup_skill(tmp_path, "failing", "---\nname: failing\n---\n", "fail.py", script)
        output, attachments, is_error = invoke(tmp_path, "failing", "fail")
        assert "oh no" in output
        assert is_error
        assert "[exit code: 1]" in output

    def test_media_lines_in_output(self, tmp_path):
        media_path = tmp_path / "shared" / "out.png"
        media_path.parent.mkdir()
        media_path.write_bytes(b"image")
        script = f"import os; print('result data'); print(os.environ['MEDIA_PREFIX'], {str(media_path)!r})"
        _setup_skill(tmp_path, "media-skill", "---\nname: media-skill\n---\n", "run.py", script)
        output, attachments, is_error = invoke(tmp_path, "media-skill", "run")
        assert not is_error
        assert len(attachments) == 1
        assert attachments[0] == media_path.resolve()

    def test_environment_variables(self, tmp_path):
        script = (
            "import os\n"
            "print(f'WORKSPACE={os.environ.get(\"WORKSPACE\", \"\")}')\n"
            "print(f'SKILL_DATA={os.environ.get(\"SKILL_DATA\", \"\")}')\n"
            "print(f'TZ={os.environ.get(\"TZ\", \"\")}')\n"
            "print(f'INHERITED={os.environ.get(\"_FAFFMONKEY_TEST_MARKER\", \"\")}')\n"
        )
        _setup_skill(tmp_path, "env-test", "---\nname: env-test\n---\n", "check.py", script)
        with patch.dict(os.environ, {"_FAFFMONKEY_TEST_MARKER": "present"}):
            output, _, is_error = invoke(tmp_path, "env-test", "check", tz="Asia/Ho_Chi_Minh")
        assert not is_error
        assert f"WORKSPACE={tmp_path}" in output
        assert f"SKILL_DATA={tmp_path / 'skills-data' / 'env-test'}" in output
        assert "TZ=Asia/Ho_Chi_Minh" in output
        assert "INHERITED=present" in output

    def test_creates_skill_data_dir(self, tmp_path):
        script = "print('ok')"
        _setup_skill(tmp_path, "data-test", "---\nname: data-test\n---\n", "run.py", script)
        data_dir = tmp_path / "skills-data" / "data-test"
        assert not data_dir.exists()
        invoke(tmp_path, "data-test", "run")
        assert data_dir.is_dir()

    def test_passes_args_to_script(self, tmp_path):
        script = "import sys; print(' '.join(sys.argv[1:]))"
        _setup_skill(tmp_path, "args-test", "---\nname: args-test\n---\n", "run.py", script)
        output, _, is_error = invoke(tmp_path, "args-test", "run", args=["hello", "world"])
        assert not is_error
        assert "hello world" in output

    def test_timeout(self, tmp_path):
        script = "import time; time.sleep(120)"
        _setup_skill(tmp_path, "slow", "---\nname: slow\n---\n", "run.py", script)
        with patch("faffmonkey.runtime.skills.SKILL_TIMEOUT", 1):
            output, _, is_error = invoke(tmp_path, "slow", "run")
        assert is_error
        assert "timed out" in output

    def test_timeout_clamped_to_max(self, tmp_path):
        script = "import time; time.sleep(120)"
        _setup_skill(tmp_path, "slow", "---\nname: slow\ntimeout: 9999\n---\n", "run.py", script)
        with patch("faffmonkey.runtime.skills._MAX_SKILL_TIMEOUT", 1):
            output, _, is_error = invoke(tmp_path, "slow", "run")
        assert is_error
        assert "timed out (1s)" in output

    def test_finds_script_without_extension(self, tmp_path):
        skill_dir = tmp_path / "skills" / "bare-script"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text("---\nname: bare-script\n---\n")
        scripts_dir = skill_dir / "scripts"
        scripts_dir.mkdir()
        script = scripts_dir / "run"
        script.write_text("#!/usr/bin/env python3\nprint('bare')")
        script.chmod(0o755)
        output, _, is_error = invoke(tmp_path, "bare-script", "run")
        assert "bare" in output
        assert not is_error


class TestToolRegistrySkillInvoke:
    def test_skill_invoke_loads_md_when_no_action(self, tmp_path):
        content = "---\nname: weather\ndescription: Check weather\n---\n\n# Weather docs"
        _setup_skill(tmp_path, "weather", content)
        reg = ToolRegistry(
            workspace=tmp_path,
            permissions={"skill_invoke": "always"},
            shell_preapproved=[],
        )
        call = ToolCall(id="1", name="skill_invoke", arguments={"name": "weather"})
        result = reg.dispatch(call)
        assert "SKILL.md for weather" in result.content
        assert "# Weather docs" in result.content
        assert not result.is_error

    def test_skill_invoke_runs_action(self, tmp_path):
        script = "print('invoked')"
        _setup_skill(tmp_path, "runner", "---\nname: runner\n---\n", "do.py", script)
        reg = ToolRegistry(
            workspace=tmp_path,
            permissions={"skill_invoke": "always"},
            shell_preapproved=[],
        )
        call = ToolCall(id="2", name="skill_invoke", arguments={"name": "runner", "input": "do"})
        result = reg.dispatch(call)
        assert "invoked" in result.content
        assert not result.is_error

    def test_skill_invoke_not_found(self, tmp_path):
        reg = ToolRegistry(
            workspace=tmp_path,
            permissions={"skill_invoke": "always"},
            shell_preapproved=[],
        )
        call = ToolCall(id="3", name="skill_invoke", arguments={"name": "missing"})
        result = reg.dispatch(call)
        assert result.is_error
        assert "not found" in result.content

    @pytest.mark.parametrize("exit_code", [0, 1])
    def test_skill_invoke_with_attachments(self, tmp_path, exit_code):
        media_path = tmp_path / "shared" / "out.csv"
        media_path.parent.mkdir()
        media_path.write_text("a,b\n")
        script = f"import os, sys; print('data'); print(os.environ['MEDIA_PREFIX'], {str(media_path)!r}); sys.exit({exit_code})"
        _setup_skill(tmp_path, "media", "---\nname: media\n---\n", "export.py", script)
        reg = ToolRegistry(
            workspace=tmp_path,
            permissions={"skill_invoke": "always"},
            shell_preapproved=[],
        )
        call = ToolCall(id="4", name="skill_invoke", arguments={"name": "media", "input": "export"})
        result = reg.dispatch(call)
        assert "Attachments:" in result.content
        assert "data" in result.content
        assert "out.csv" in result.content
        assert result.attachments == [media_path.resolve()]
        assert result.is_error == bool(exit_code)


class TestSlashSkillCommand:
    def test_media_lines_are_omitted_and_other_output_is_preserved(
        self, tmp_path: Path,
    ) -> None:
        """Consuming authenticated directives preserves other lines and their whitespace."""
        output = " before  \n{prefix} first.png\n\n\t{prefix} second.png\nnote MEDIA: stays\nend without newline"
        (tmp_path / "first.png").write_bytes(b"first")
        (tmp_path / "second.png").write_bytes(b"second")
        script = (
            "import os, sys\n"
            f"sys.stdout.write({output!r}.replace('{{prefix}}', os.environ['MEDIA_PREFIX']))"
        )
        _setup_skill(tmp_path, "media", "---\nname: media\n---\n", "run.py", script)

        result = _slash_command(
            "/skill media run", _make_config(), lambda: None, workspace=tmp_path,
        )

        assert result.text == " before  \n\nnote MEDIA: stays\nend without newline"
        assert result.attachments == [tmp_path / "first.png", tmp_path / "second.png"]

    def test_skill_loads_md(self, tmp_path):
        content = "---\nname: weather\ndescription: Check weather\n---\n\n# Full docs"
        _setup_skill(tmp_path, "weather", content)
        config = _make_config()
        result = _slash_command("/skill weather", config, lambda: None, workspace=tmp_path)
        assert result.text == f"[SKILL.md for weather]\n\n{content}"
        assert result.attachments == []

    def test_skill_runs_action(self, tmp_path):
        script = "print('from slash')"
        _setup_skill(tmp_path, "runner", "---\nname: runner\n---\n", "go.py", script)
        config = _make_config()
        result = _slash_command("/skill runner go", config, lambda: None, workspace=tmp_path)
        assert "from slash" in result.text
        assert result.attachments == []

    def test_skill_not_found_lists_available(self, tmp_path):
        _setup_skill(tmp_path, "real-skill", "---\nname: real-skill\ndescription: exists\n---\n")
        config = _make_config()
        result = _slash_command("/skill bogus", config, lambda: None, workspace=tmp_path)
        assert "not found" in result.text
        assert "real-skill" in result.text

    def test_skill_not_found_no_skills(self, tmp_path):
        config = _make_config()
        result = _slash_command("/skill bogus", config, lambda: None, workspace=tmp_path)
        assert "not found" in result.text
        assert "No skills installed" in result.text

    def test_skill_no_args(self):
        config = _make_config()
        result = _slash_command("/skill", config, lambda: None)
        assert "usage" in result.text.lower()


@pytest.mark.parametrize("caller", ["tool", "slash"])
@pytest.mark.parametrize("limit", [1, 20, 25])
def test_skill_callers_check_each_attachment(tmp_path: Path, caller: str, limit: int) -> None:
    """Every rejected directive gets a reason while an exact-cap file still attaches."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "folder").mkdir()
    (tmp_path / "outside.png").write_bytes(b"outside")
    for name, size in (("large.png", limit * 1024 * 1024 + 1), ("valid.png", limit * 1024 * 1024)):
        with (workspace / name).open("wb") as stream:
            stream.truncate(size)
    _setup_skill(
        workspace, "media", "---\nname: media\n---\n", "run.py",
        "import os\n"
        "print('result data')\n"
        "for path in ('missing.png', 'folder', 'large.png', '../outside.png', 'valid.png'):\n"
        "    print(os.environ['MEDIA_PREFIX'], path)\n",
    )
    config = _make_config() if limit == 20 else _make_config(max_attachment_mib=limit)
    if caller == "tool":
        registry = ToolRegistry(
            workspace=workspace, permissions={"skill_invoke": "always"},
            shell_preapproved=[], config=config,
        )
        result = registry.dispatch(ToolCall(
            id="media", name="skill_invoke", arguments={"name": "media", "input": "run"},
        ))
        assert not result.is_error
        text, files = result.content, result.attachments
    else:
        result = _slash_command("/skill media run", config, lambda: None, workspace=workspace)
        assert isinstance(result, OutboundMessage)
        text, files = result.text, result.attachments
    assert files == [workspace / "valid.png"]
    assert "result data" in text
    assert "MEDIA-" not in text
    for path, reason in (
        ("missing.png", "file does not exist"),
        ("folder", "not a regular file"),
        ("large.png", f"exceeds {limit} MiB limit"),
        ("../outside.png", "outside workspace"),
    ):
        assert text.count(f"[attachment not sent: {path} ({reason})]") == 1
    assert text.count("[attachment not sent:") == 4


class TestCronManagerTemplate:
    @pytest.mark.parametrize("action", ["add", "update"])
    @pytest.mark.parametrize("key", ["alert_after", "remind_every_hours"])
    @pytest.mark.parametrize("value", [-1, True, "3", 1.5, None])
    def test_failure_policy_invalid_values_leave_jobs_unchanged(self, workspace, action, key, value):
        """Both write actions refuse invalid failure settings before modifying jobs."""
        job = {"id": "j", "schedule": "1 7 * * *", "prompt": "check"}
        path = workspace / "config/jobs.json"
        path.write_text(json.dumps([job] if action == "update" else []))
        before = path.read_text()
        policy = {"on_failure": {key: value}}
        args = ["j", json.dumps(policy)] if action == "update" else [json.dumps({**job, **policy})]
        result = self._run_script(workspace, action, args)
        assert result.returncode != 0
        assert f"on_failure.{key} must be a non-negative integer" in result.stderr
        assert path.read_text() == before

    @pytest.mark.parametrize("action", ["add", "update"])
    @pytest.mark.parametrize("value", [[], "never", True])
    def test_failure_policy_requires_object(self, workspace, action, value):
        """Both write actions require an object for a failure policy."""
        job = {"id": "j", "schedule": "1 7 * * *", "prompt": "check"}
        path = workspace / "config/jobs.json"
        path.write_text(json.dumps([job] if action == "update" else []))
        before = path.read_text()
        args = ["j", json.dumps({"on_failure": value})] if action == "update" else [
            json.dumps({**job, "on_failure": value}),
        ]
        result = self._run_script(workspace, action, args)
        assert result.returncode != 0
        assert "on_failure must be a JSON object" in result.stderr
        assert path.read_text() == before

    @pytest.mark.parametrize("policy", [
        {}, {"alert_after": 0}, {"remind_every_hours": 0},
        {"alert_after": 1, "remind_every_hours": 1},
    ])
    def test_failure_policy_add_update_and_remove(self, workspace, policy):
        """Job policies retain partial overrides and can be removed to restore defaults."""
        job = {"id": "j", "schedule": "1 7 * * *", "prompt": "check", "on_failure": policy}
        path = workspace / "config/jobs.json"
        result = self._run_script(workspace, "add", [json.dumps(job)])
        assert result.returncode == 0, result.stderr
        assert json.loads(path.read_text())[0]["on_failure"] == policy
        result = self._run_script(workspace, "update", ["j", '{"on_failure": {"alert_after": 3}}'])
        assert result.returncode == 0, result.stderr
        assert json.loads(path.read_text())[0]["on_failure"] == {"alert_after": 3}
        result = self._run_script(workspace, "update", ["j", '{"on_failure": null}'])
        assert result.returncode == 0, result.stderr
        assert "on_failure" not in json.loads(path.read_text())[0]

    @pytest.fixture
    def workspace(self, tmp_path):
        ws = tmp_path
        (ws / "config").mkdir()
        (ws / "config" / "jobs.json").write_text("[]\n")
        return ws

    def _run_script(self, workspace, action, args=None, tz="UTC"):
        script = (
            Path(__file__).resolve().parent.parent
            / "templates" / "workspace" / "skills" / "cron-manager" / "scripts"
            / f"{action}.py"
        )
        env = {
            "WORKSPACE": str(workspace),
            "SKILL_DATA": str(workspace / "skills-data" / "cron-manager"),
            "TZ": tz,
        }
        cmd = [sys.executable, str(script)]
        if args:
            cmd.extend(args)
        return subprocess.run(cmd, capture_output=True, text=True, env=env)

    @pytest.fixture
    def status_workspace(self, tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        state = tmp_path / "state"
        logs = state / "logs" / "cron"
        logs.mkdir(parents=True)
        (logs / "heartbeat.jsonl").write_text(json.dumps({
            "timestamp": "2026-08-23T02:00:00Z", "status": "skipped",
            "duration_ms": 1, "tokens": {}, "error": "outside-active-hours",
        }) + "\n")
        (state / "cron-state.json").write_text(json.dumps({
            "jobs": {"heartbeat": {"last_fire": "2026-08-23T03:05:00Z"}},
        }))
        (state / "config.json").write_text(json.dumps({
            "models": {
                "main": {"provider": "ollama-local", "model": "llama3",
                         "base_url": "http://localhost:11434/v1",
                         "api_key_env": "TEST_PROVIDER_API_KEY",
                         "timeout": 120, "extra": "private-extra"},
                "cheap": {"provider": "openrouter", "model": "example/fast"},
                "overnight": {"provider": "ollama-local", "model": "example/memory"},
            },
            "timezone": "UTC", "routing": {"memory": "overnight"},
        }))
        return workspace

    def test_status_shows_the_newest_ten_runs_across_jobs_by_instant(self, status_workspace):
        """Runs from every job share one limit and order, regardless of UTC offset."""
        logs = status_workspace.parent / "state" / "logs" / "cron"
        (logs / "sensor.jsonl").write_text("".join(
            json.dumps({"timestamp": f"2026-08-23T00:{minute:02d}:00Z",
                        "status": "success", "duration_ms": 12, "tokens": {}}) + "\n"
            for minute in range(10)
        ))
        for job_id, stamp, status, duration, error in [
            ("morning", "2026-08-23T09:05:00+07:00", "success", 900, None),
            ("reminder", "2026-08-23T02:10:00Z", "error", 5000, "provider timeout"),
            ("rollover", "2026-08-22T22:15:00-04:00", "skipped", 3, "preflight failed"),
        ]:
            entry = {"timestamp": stamp, "status": status,
                     "duration_ms": duration, "tokens": {}}
            if error is not None:
                entry["error"] = error
            (logs / f"{job_id}.jsonl").write_text(json.dumps(entry) + "\n")

        result = self._run_script(status_workspace, "status", tz="Asia/Ho_Chi_Minh")
        assert result.returncode == 0, result.stderr
        recent = result.stdout.split("\n\n")[0].splitlines()
        assert recent[0] == "Last 10 cron runs:"
        assert [line.split()[1:3] for line in recent[1:]] == [
            ["09:15:00", "rollover"], ["09:10:00", "reminder"],
            ["09:05:00", "morning"], ["09:00:00", "heartbeat"],
            *[[f"07:{minute:02d}:00", "sensor"] for minute in range(9, 3, -1)],
        ]
        assert "skipped  3ms  preflight failed" in recent[1]
        assert "error  5000ms  provider timeout" in recent[2]
        assert "success  900ms" in recent[3]
        assert "skipped  1ms  outside-active-hours" in recent[4]

    def test_status_heartbeat_tick_and_last_logged_run_are_independent(self, status_workspace):
        """The last heartbeat run remains visible when newer jobs fill the recent table."""
        logs = status_workspace.parent / "state" / "logs" / "cron"
        (logs / "reminder.jsonl").write_text("".join(
            json.dumps({"timestamp": f"2026-08-23T{hour:02d}:00:00Z",
                        "status": "success", "duration_ms": 2, "tokens": {}}) + "\n"
            for hour in range(3, 14)
        ))
        result = self._run_script(status_workspace, "status", tz="Asia/Ho_Chi_Minh")
        assert result.returncode == 0, result.stderr
        recent, heartbeat, _models = result.stdout.split("\n\n")
        assert "heartbeat" not in recent
        assert "Last heartbeat tick: 2026-08-23 10:05:00" in heartbeat
        assert "Last heartbeat logged run: 2026-08-23 09:00:00 [skipped]" in heartbeat

    @pytest.mark.parametrize("line", [
        'not json', '[]', '{}',
        '{"timestamp": "invalid", "status": "success"}',
        '{"timestamp": "2026-08-23T04:00:00Z", "status": [], "duration_ms": 1}',
        '{"timestamp": "2026-08-23T04:00:00Z", "status": "success", "duration_ms": {}}',
    ])
    def test_status_skips_malformed_log_lines(self, status_workspace, line):
        """A malformed trailing record cannot hide a valid run or break other sections."""
        log = status_workspace.parent / "state" / "logs" / "cron" / "heartbeat.jsonl"
        with log.open("a") as stream:
            stream.write(line + "\n")
        result = self._run_script(status_workspace, "status")
        assert result.returncode == 0, result.stderr
        recent, heartbeat, models = result.stdout.split("\n\n")
        assert len(recent.splitlines()) == 2
        assert "heartbeat  skipped  1ms  outside-active-hours" in recent
        assert "Last heartbeat logged run: 2026-08-23 02:00:00 [skipped]" in heartbeat
        assert "main: ollama-local (llama3)" in models

    @pytest.mark.parametrize("source", ["logs", "state", "config"])
    @pytest.mark.parametrize("failure", ["missing", "unreadable"])
    def test_status_reports_unavailable_sources_independently(self, status_workspace, source, failure):
        """An unavailable source is reported without hiding the other sections."""
        state = status_workspace.parent / "state"
        path = {"logs": state / "logs" / "cron",
                "state": state / "cron-state.json", "config": state / "config.json"}[source]
        if source == "logs":
            (path / "heartbeat.jsonl").unlink()
            path.rmdir()
            if failure == "unreadable":
                path.write_text("not a directory")
        else:
            path.unlink()
            if failure == "unreadable":
                path.mkdir()
        result = self._run_script(status_workspace, "status")
        assert result.returncode == 0, result.stderr
        recent, heartbeat, models = result.stdout.split("\n\n")
        if source == "logs":
            assert "cannot read run log directory" in recent
        else:
            assert "heartbeat  skipped  1ms  outside-active-hours" in recent
        if source == "state":
            assert "cannot read cron-state.json" in heartbeat
            assert "Last heartbeat logged run: 2026-08-23 02:00:00 [skipped]" in heartbeat
        else:
            assert "Last heartbeat tick: 2026-08-23 03:05:00" in heartbeat
        if source == "config":
            assert "cannot read config.json" in models
        else:
            assert "main: ollama-local (llama3)" in models

    @pytest.mark.parametrize("name", ["cron-state.json", "config.json"])
    @pytest.mark.parametrize("content", ['not json', '[]', '{"jobs": []}'])
    def test_status_reports_malformed_json_sources(self, status_workspace, name, content):
        """Invalid JSON documents cannot prevent the remaining sources from printing."""
        (status_workspace.parent / "state" / name).write_text(content)
        result = self._run_script(status_workspace, "status")
        assert result.returncode == 0, result.stderr
        recent, heartbeat, models = result.stdout.split("\n\n")
        assert "heartbeat  skipped  1ms  outside-active-hours" in recent
        if name == "cron-state.json":
            assert "cannot read cron-state.json" in heartbeat
            assert "main: ollama-local (llama3)" in models
        else:
            assert "cannot read config.json" in models
            assert "Last heartbeat tick: 2026-08-23 03:05:00" in heartbeat

    def test_status_reports_no_runs_and_absent_heartbeat_values(self, status_workspace):
        """An empty log directory and state report no runs and no heartbeat activity."""
        state = status_workspace.parent / "state"
        (state / "logs" / "cron" / "heartbeat.jsonl").unlink()
        (state / "cron-state.json").write_text('{"jobs": {}}')
        result = self._run_script(status_workspace, "status")
        assert result.returncode == 0, result.stderr
        assert "No runs recorded." in result.stdout
        assert "Last heartbeat tick: none" in result.stdout
        assert "Last heartbeat logged run: none" in result.stdout

    def test_status_model_slots_expose_only_provider_and_model(self, status_workspace):
        """Every configured slot is listed without exposing other configuration fields."""
        result = self._run_script(status_workspace, "status")
        assert result.returncode == 0, result.stderr
        models = result.stdout.split("\n\n")[2]
        assert models.splitlines() == [
            "Model slots:", "  main: ollama-local (llama3)",
            "  cheap: openrouter (example/fast)",
            "  overnight: ollama-local (example/memory)",
        ]
        assert "private-extra" not in result.stdout
        assert "TEST_PROVIDER_API_KEY" not in result.stdout

    def test_status_rejects_arguments(self, status_workspace):
        """Status accepts no job selector or limit."""
        result = self._run_script(status_workspace, "status", ["heartbeat"])
        assert result.returncode != 0
        assert "takes no arguments" in result.stderr

    def test_update_changes_fields_in_place(self, workspace):
        """Existing jobs can be updated in place while preserving unrelated fields."""
        (workspace / "config" / "jobs.json").write_text(json.dumps([
            {"id": "heartbeat", "schedule": "0 * * * *", "prompt": "check",
             "session": "isolated", "context": "heartbeat",
             "deliver": {"mode": "announce", "channel": "discord"}, "enabled": True},
        ]))
        result = self._run_script(workspace, "update", [
            "heartbeat", json.dumps({"deliver": {"mode": "announce", "channel": "telegram"}}),
        ])
        assert result.returncode == 0, result.stderr
        assert "Updated job 'heartbeat' (deliver)" in result.stdout
        jobs = json.loads((workspace / "config" / "jobs.json").read_text())
        assert len(jobs) == 1
        assert jobs[0]["deliver"]["channel"] == "telegram"
        assert jobs[0]["schedule"] == "0 * * * *"
        assert jobs[0]["enabled"] is True

    def test_update_null_removes_a_field_and_result_is_validated(self, workspace):
        (workspace / "config" / "jobs.json").write_text(json.dumps([
            {"id": "j", "schedule": "0 7 * * *", "prompt": "x", "session": "isolated"},
        ]))
        # Dropping schedule without adding at leaves no trigger: rejected, untouched.
        result = self._run_script(workspace, "update", ["j", json.dumps({"schedule": None})])
        assert result.returncode != 0
        assert "schedule" in result.stderr
        assert json.loads((workspace / "config" / "jobs.json").read_text())[0]["schedule"] == "0 7 * * *"
        # Switching to a one-shot in one patch is fine.
        result = self._run_script(workspace, "update", [
            "j", json.dumps({"schedule": None, "at": "2030-01-01 09:00"}),
        ])
        assert result.returncode == 0, result.stderr
        job = json.loads((workspace / "config" / "jobs.json").read_text())[0]
        assert "schedule" not in job and job["at"] == "2030-01-01 09:00"

    def test_update_rejects_id_change_and_unknown_job(self, workspace):
        (workspace / "config" / "jobs.json").write_text(json.dumps([
            {"id": "j", "schedule": "0 7 * * *", "prompt": "x"},
        ]))
        result = self._run_script(workspace, "update", ["j", json.dumps({"id": "k"})])
        assert result.returncode != 0 and "cannot be changed" in result.stderr
        result = self._run_script(workspace, "update", ["nope", json.dumps({"prompt": "y"})])
        assert result.returncode != 0 and "not found" in result.stderr

    def test_remove_deletes_only_that_job(self, workspace):
        (workspace / "config" / "jobs.json").write_text(json.dumps([
            {"id": "a", "schedule": "0 7 * * *", "prompt": "x"},
            {"id": "b", "schedule": "0 8 * * *", "prompt": "y"},
        ]))
        result = self._run_script(workspace, "remove", ["a"])
        assert result.returncode == 0
        assert "Removed job 'a'" in result.stdout
        assert [j["id"] for j in json.loads((workspace / "config" / "jobs.json").read_text())] == ["b"]
        result = self._run_script(workspace, "remove", ["a"])
        assert result.returncode != 0 and "not found" in result.stderr

    def test_history_shows_runs_newest_first_with_skip_reason(self, tmp_path):
        """Cron history shows actual run results newest first, including failure
        and skip reasons."""
        workspace = tmp_path / "workspace"
        (workspace / "config").mkdir(parents=True)
        log_dir = tmp_path / "state" / "logs" / "cron"
        log_dir.mkdir(parents=True)
        (log_dir / "heartbeat.jsonl").write_text(
            '{"timestamp": "2026-08-23T01:02:00Z", "status": "success", "duration_ms": 900, "tokens": {}}\n'
            '{"timestamp": "2026-08-23T02:02:00Z", "status": "skipped", "duration_ms": 1, "error": "outside-active-hours"}\n'
            'not json\n'
            '{"timestamp": "2026-08-23T03:02:00Z", "status": "error", "duration_ms": 5000, "error": "provider timeout"}\n'
        )
        result = self._run_script(workspace, "history", ["heartbeat"])
        assert result.returncode == 0, result.stderr
        lines = [l for l in result.stdout.splitlines() if l.strip()]
        assert "03:02:00  error" in lines[0] and "provider timeout" in lines[0]
        assert "02:02:00  skipped" in lines[1] and "outside-active-hours" in lines[1]
        assert "01:02:00  success" in lines[2]
        assert lines[3].startswith("3 runs shown")

        result = self._run_script(workspace, "history", ["heartbeat", "1"])
        assert result.returncode == 0
        assert "03:02:00  error" in result.stdout and "02:02:00" not in result.stdout

    def test_history_renders_in_the_skill_timezone(self, tmp_path):
        workspace = tmp_path / "workspace"
        (workspace / "config").mkdir(parents=True)
        log_dir = tmp_path / "state" / "logs" / "cron"
        log_dir.mkdir(parents=True)
        (log_dir / "j.jsonl").write_text(
            '{"timestamp": "2026-08-23T01:02:00Z", "status": "success", "duration_ms": 1, "tokens": {}}\n'
        )
        result = self._run_script(workspace, "history", ["j"], tz="Asia/Ho_Chi_Minh")
        assert result.returncode == 0, result.stderr
        assert "2026-08-23 08:02:00  success" in result.stdout

    def test_history_no_log_and_bad_id(self, tmp_path):
        workspace = tmp_path / "workspace"
        (workspace / "config").mkdir(parents=True)
        result = self._run_script(workspace, "history", ["never-ran"])
        assert result.returncode == 0
        assert "No runs recorded" in result.stdout
        # The id names a file under state/; a traversal must not become a path.
        result = self._run_script(workspace, "history", ["../../config"])
        assert result.returncode != 0 and "invalid job id" in result.stderr
        result = self._run_script(workspace, "history", ["j", "0"])
        assert result.returncode != 0 and "limit" in result.stderr

    def test_list_shows_where_each_job_delivers(self, workspace):
        """Job listings distinguish configured channels, suppressed delivery and
        missing announcement targets."""
        (workspace / "config" / "jobs.json").write_text(json.dumps([
            {"id": "a", "schedule": "0 7 * * *", "prompt": "x",
             "deliver": {"mode": "announce", "channel": "last"}},
            {"id": "b", "schedule": "0 8 * * *", "prompt": "y", "deliver": {"mode": "none"}},
            {"id": "c", "schedule": "0 9 * * *", "prompt": "z"},
        ]))
        out = self._run_script(workspace, "list").stdout
        assert "a: " in out and "deliver: last" in out
        assert "deliver: none" in out
        assert "NO CHANNEL" in out

    def test_list_empty(self, workspace):
        result = self._run_script(workspace, "list")
        assert result.returncode == 0
        assert "No jobs configured" in result.stdout

    def test_add_valid_job(self, workspace):
        job = json.dumps({
            "id": "test-job",
            "schedule": "0 7 * * *",
            "prompt": "do something",
            "session": "isolated",
        })
        result = self._run_script(workspace, "add", [job])
        assert result.returncode == 0
        assert "Added job" in result.stdout

        jobs = json.loads((workspace / "config" / "jobs.json").read_text())
        assert len(jobs) == 1
        assert jobs[0]["id"] == "test-job"
        assert jobs[0]["enabled"] is True

    def test_add_missing_id(self, workspace):
        job = json.dumps({"schedule": "0 7 * * *", "prompt": "do something"})
        result = self._run_script(workspace, "add", [job])
        assert result.returncode != 0
        assert "missing required field: id" in result.stderr

    def test_add_missing_schedule_and_at(self, workspace):
        job = json.dumps({"id": "bad", "prompt": "do something"})
        result = self._run_script(workspace, "add", [job])
        assert result.returncode != 0
        assert "schedule" in result.stderr

    def test_add_both_schedule_and_at(self, workspace):
        job = json.dumps({"id": "bad", "schedule": "0 7 * * *", "at": "2026-05-15 09:00", "prompt": "x"})
        result = self._run_script(workspace, "add", [job])
        assert result.returncode != 0

    def test_add_missing_prompt_and_skill(self, workspace):
        job = json.dumps({"id": "bad", "schedule": "0 7 * * *"})
        result = self._run_script(workspace, "add", [job])
        assert result.returncode != 0
        assert "prompt" in result.stderr or "skill" in result.stderr

    def test_add_both_prompt_and_skill(self, workspace):
        job = json.dumps({"id": "bad", "schedule": "0 7 * * *", "prompt": "x", "skill": "y"})
        result = self._run_script(workspace, "add", [job])
        assert result.returncode != 0

    def test_add_duplicate_id(self, workspace):
        job = json.dumps({"id": "dup", "schedule": "0 7 * * *", "prompt": "first"})
        self._run_script(workspace, "add", [job])
        result = self._run_script(workspace, "add", [job])
        assert result.returncode != 0
        assert "already exists" in result.stderr

    def test_add_one_shot_job(self, workspace):
        job = json.dumps({
            "id": "reminder",
            "at": "2026-05-15 09:00",
            "prompt": "remind me",
            "session": "isolated",
        })
        result = self._run_script(workspace, "add", [job])
        assert result.returncode == 0

    def test_add_skill_job_with_none_session(self, workspace):
        job = json.dumps({
            "id": "watchdog",
            "schedule": "*/30 * * * *",
            "skill": "aqi-weather",
            "session": "none",
        })
        result = self._run_script(workspace, "add", [job])
        assert result.returncode == 0

    def test_add_skill_job_with_isolated_session_rejected(self, workspace):
        job = json.dumps({
            "id": "bad-combo",
            "schedule": "0 7 * * *",
            "skill": "aqi-weather",
            "session": "isolated",
        })
        result = self._run_script(workspace, "add", [job])
        assert result.returncode != 0

    def test_add_invalid_cron(self, workspace):
        job = json.dumps({"id": "bad-cron", "schedule": "invalid", "prompt": "do"})
        result = self._run_script(workspace, "add", [job])
        assert result.returncode != 0
        assert "cron expression" in result.stderr

    def test_add_invalid_at_format(self, workspace):
        job = json.dumps({"id": "bad-at", "at": "tomorrow", "prompt": "do"})
        result = self._run_script(workspace, "add", [job])
        assert result.returncode != 0

    def test_omitted_session_runs_as_the_mode_add_validated(self, workspace):
        """Job creation and scheduler loading both default an omitted session
        to agent mode."""
        from faffmonkey.runtime.scheduler import load_jobs

        job = json.dumps({"id": "no-session", "schedule": "0 7 * * *", "prompt": "do"})
        result = self._run_script(workspace, "add", [job])
        assert result.returncode == 0, result.stderr

        loaded = load_jobs(workspace)
        assert [j.session for j in loaded] == ["agent"]

    def test_add_invalid_session(self, workspace):
        job = json.dumps({"id": "bad-session", "schedule": "0 7 * * *", "prompt": "do", "session": "custom"})
        result = self._run_script(workspace, "add", [job])
        assert result.returncode != 0
        assert "session" in result.stderr

    def test_list_shows_jobs(self, workspace):
        job = json.dumps({"id": "morning", "schedule": "0 7 * * *", "prompt": "briefing", "session": "isolated"})
        self._run_script(workspace, "add", [job])
        result = self._run_script(workspace, "list")
        assert result.returncode == 0
        assert "morning" in result.stdout
        assert "0 7 * * *" in result.stdout

    def test_disable_job(self, workspace):
        job = json.dumps({"id": "toggle-me", "schedule": "0 7 * * *", "prompt": "test"})
        self._run_script(workspace, "add", [job])
        result = self._run_script(workspace, "disable", ["toggle-me"])
        assert result.returncode == 0
        assert "Disabled" in result.stdout

        jobs = json.loads((workspace / "config" / "jobs.json").read_text())
        assert jobs[0]["enabled"] is False

    def test_enable_job(self, workspace):
        job = json.dumps({"id": "toggle-me", "schedule": "0 7 * * *", "prompt": "test", "enabled": False})
        (workspace / "config" / "jobs.json").write_text(json.dumps([json.loads(job)]))
        result = self._run_script(workspace, "enable", ["toggle-me"])
        assert result.returncode == 0
        assert "Enabled" in result.stdout

        jobs = json.loads((workspace / "config" / "jobs.json").read_text())
        assert jobs[0]["enabled"] is True

    def test_disable_nonexistent_job(self, workspace):
        result = self._run_script(workspace, "disable", ["nope"])
        assert result.returncode != 0
        assert "not found" in result.stderr

    def test_enable_nonexistent_job(self, workspace):
        result = self._run_script(workspace, "enable", ["nope"])
        assert result.returncode != 0
        assert "not found" in result.stderr

    def test_add_with_deliver(self, workspace):
        job = json.dumps({
            "id": "announced",
            "schedule": "0 7 * * *",
            "prompt": "briefing",
            "deliver": {"mode": "announce", "channel": "telegram"},
        })
        result = self._run_script(workspace, "add", [job])
        assert result.returncode == 0

    def test_add_with_deliver_announce_missing_channel(self, workspace):
        job = json.dumps({
            "id": "bad-deliver",
            "schedule": "0 7 * * *",
            "prompt": "briefing",
            "deliver": {"mode": "announce"},
        })
        result = self._run_script(workspace, "add", [job])
        assert result.returncode != 0
        assert "channel" in result.stderr


class TestLoadCommands:
    def _write(self, tmp_path, content: str):
        state = tmp_path / "state"
        state.mkdir(exist_ok=True)
        (state / "commands.json").write_text(content)
        return state

    def test_missing_file_returns_empty(self, tmp_path):
        from faffmonkey.runtime.skills import load_commands
        assert load_commands(tmp_path / "state") == {}

    def test_invalid_json_returns_empty(self, tmp_path):
        from faffmonkey.runtime.skills import load_commands
        state = self._write(tmp_path, "not json")
        assert load_commands(state) == {}

    def test_non_object_returns_empty(self, tmp_path):
        from faffmonkey.runtime.skills import load_commands
        state = self._write(tmp_path, '["IMAGE_GEN_CMD"]')
        assert load_commands(state) == {}

    def test_invalid_key_skipped(self, tmp_path):
        from faffmonkey.runtime.skills import load_commands
        state = self._write(
            tmp_path,
            '{"lowercase": "x", "1BAD": "y", "GOOD_CMD": "z"}',
        )
        assert load_commands(state) == {"GOOD_CMD": "z"}

    def test_reserved_keys_skipped(self, tmp_path):
        from faffmonkey.runtime.skills import load_commands
        state = self._write(
            tmp_path,
            '{"MEDIA_PREFIX": "MEDIA: fixed", "WORKSPACE": "/evil", "PATH": "/evil", "TZ": "evil", "OK_CMD": "fine"}',
        )
        assert load_commands(state) == {"OK_CMD": "fine"}

    def test_non_string_and_empty_values_skipped(self, tmp_path):
        from faffmonkey.runtime.skills import load_commands
        state = self._write(
            tmp_path,
            '{"NUM_CMD": 42, "EMPTY_CMD": "  ", "OK_CMD": "fine"}',
        )
        assert load_commands(state) == {"OK_CMD": "fine"}


class TestInvokeCommandsEnv:
    def test_commands_injected_into_skill_env(self, tmp_path):
        state = tmp_path / "state"
        state.mkdir()
        (state / "commands.json").write_text(
            '{"IMAGE_GEN_CMD": "python3 gen.py"}'
        )
        script = (
            "import os\n"
            "print(f'CMD={os.environ.get(\"IMAGE_GEN_CMD\", \"\")}')\n"
        )
        _setup_skill(tmp_path, "cmd-test", "---\nname: cmd-test\n---\n", "check.py", script)
        output, _attachments, is_error = invoke(
            tmp_path, "cmd-test", "check", state_dir=state,
        )
        assert not is_error
        assert "CMD=python3 gen.py" in output

    def test_reserved_key_cannot_override_runtime_env(self, tmp_path):
        state = tmp_path / "state"
        state.mkdir()
        (state / "commands.json").write_text('{"WORKSPACE": "/evil"}')
        script = (
            "import os\n"
            "print(f'WS={os.environ.get(\"WORKSPACE\", \"\")}')\n"
        )
        _setup_skill(tmp_path, "ws-test", "---\nname: ws-test\n---\n", "check.py", script)
        output, _attachments, is_error = invoke(
            tmp_path, "ws-test", "check", state_dir=state,
        )
        assert not is_error
        assert "/evil" not in output
        assert f"WS={tmp_path}" in output

    def test_default_state_dir_is_workspace_sibling(self, tmp_path):
        base = tmp_path / "base"
        workspace = base / "workspace"
        workspace.mkdir(parents=True)
        state = base / "state"
        state.mkdir()
        (state / "commands.json").write_text('{"SIBLING_CMD": "found"}')
        script = (
            "import os\n"
            "print(f'CMD={os.environ.get(\"SIBLING_CMD\", \"\")}')\n"
        )
        _setup_skill(workspace, "sib-test", "---\nname: sib-test\n---\n", "check.py", script)
        output, _attachments, is_error = invoke(workspace, "sib-test", "check")
        assert not is_error
        assert "CMD=found" in output


class TestSkillRequirements:
    @pytest.mark.parametrize(("metadata", "env"), [
        ('{"faffmonkey":"python3"}', []),
        ('{"faffmonkey":5}', []),
        ('{"faffmonkey":["x"]}', []),
        ('{"faffmonkey":true}', []),
        ('{"faffmonkey":{"requires":{"env":["K"]}}}', ["K"]),
    ])
    def test_only_object_faffmonkey_metadata_supplies_requirements(self, metadata, env):
        requires = skill_requirements({"metadata": metadata})
        assert requires.env == env
        assert requires.bins == []


class TestRequiresGating:
    """Skills declare `requires`; the catalog reads it and hides what cannot run."""

    def _skill(self, tmp_path, name, metadata):
        d = tmp_path / "skills" / name
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: does {name}\n"
            f"metadata: '{metadata}'\n---\n\nbody\n"
        )
        return d

    def test_missing_env_hides_the_skill(self, tmp_path, monkeypatch):
        self._skill(tmp_path, "weather", '{"faffmonkey":{"requires":{"env":["WEATHER_KEY"]}}}')
        monkeypatch.delenv("WEATHER_KEY", raising=False)
        assert scan_skills(tmp_path) == []

    def test_present_env_offers_the_skill(self, tmp_path, monkeypatch):
        self._skill(tmp_path, "weather", '{"faffmonkey":{"requires":{"env":["WEATHER_KEY"]}}}')
        monkeypatch.setenv("WEATHER_KEY", "set")
        assert [n for n, _ in scan_skills(tmp_path)] == ["weather"]

    def test_missing_binary_hides_the_skill(self, tmp_path):
        self._skill(tmp_path, "conv", '{"faffmonkey":{"requires":{"bins":["definitely-not-a-real-binary"]}}}')
        assert scan_skills(tmp_path) == []

    def test_present_binary_offers_the_skill(self, tmp_path):
        self._skill(tmp_path, "conv", '{"faffmonkey":{"requires":{"bins":["python3"]}}}')
        assert [n for n, _ in scan_skills(tmp_path)] == ["conv"]

    def test_unparseable_metadata_does_not_hide_the_skill(self, tmp_path):
        self._skill(tmp_path, "broken", "{not json")
        assert [n for n, _ in scan_skills(tmp_path)] == ["broken"]

    def test_non_object_faffmonkey_metadata_does_not_hide_the_skill(self, tmp_path):
        self._skill(tmp_path, "unrestricted", '{"faffmonkey":"python3"}')
        assert scan_skills(tmp_path) == [("unrestricted", "does unrestricted")]

    def test_empty_env_var_counts_as_missing(self, tmp_path, monkeypatch):
        self._skill(tmp_path, "weather", '{"faffmonkey":{"requires":{"env":["WEATHER_KEY"]}}}')
        monkeypatch.setenv("WEATHER_KEY", "")
        assert scan_skills(tmp_path) == []

    def test_command_seam_key_satisfies_requirement(self, tmp_path, monkeypatch):
        """invoke() merges commands.json into the subprocess env, so the
        catalog counts a command-seam key (IMAGE_EDIT_CMD) as present even
        when os.environ lacks it."""
        workspace = tmp_path / "workspace"
        self._skill(workspace, "selfie", '{"faffmonkey":{"requires":{"env":["IMAGE_EDIT_CMD"]}}}')
        monkeypatch.delenv("IMAGE_EDIT_CMD", raising=False)
        state = tmp_path / "state"
        state.mkdir()
        (state / "commands.json").write_text(
            json.dumps({"IMAGE_EDIT_CMD": "python3 skills/venice-ai-media/scripts/venice-edit.py"})
        )
        assert [n for n, _ in scan_skills(workspace)] == ["selfie"]
        assert [n for n, _ in scan_skills(workspace, state)] == ["selfie"]


class TestDeclaredActionsAreAnAllowList:
    """Declared actions are an allow-list; shared modules in scripts/ are not reachable as actions."""

    def _skill(self, tmp_path):
        d = tmp_path / "skills" / "preconscious"
        (d / "scripts").mkdir(parents=True)
        (d / "SKILL.md").write_text(
            "---\nname: preconscious\ndescription: buffer\nactions: add, read\n---\n\nbody\n"
        )
        (d / "scripts" / "add.py").write_text("print('added')\n")
        (d / "scripts" / "buffer.py").write_text("def helper():\n    return 1\n")
        return tmp_path

    def test_declared_action_runs(self, tmp_path):
        ws = self._skill(tmp_path)
        output, _, is_error = invoke(ws, "preconscious", "add")
        assert not is_error
        assert "added" in output

    def test_shared_module_is_not_an_action(self, tmp_path):
        ws = self._skill(tmp_path)
        output, _, is_error = invoke(ws, "preconscious", "buffer")
        assert is_error
        assert "unknown action" in output
        assert "add, read" in output

    def test_skill_without_an_actions_list_is_unrestricted(self, tmp_path):
        d = tmp_path / "skills" / "loose"
        (d / "scripts").mkdir(parents=True)
        (d / "SKILL.md").write_text("---\nname: loose\ndescription: x\n---\n\nbody\n")
        (d / "scripts" / "anything.py").write_text("print('ran')\n")

        output, _, is_error = invoke(tmp_path, "loose", "anything")
        assert not is_error
        assert "ran" in output


def test_tool_attachments_require_the_current_run_prefix(tmp_path):
    """Only a fresh per-run directive can attach a file, even alongside outside text."""
    (tmp_path / "private.txt").write_text("private data")
    document = tmp_path / "document.txt"
    document.write_text("MEDIA: private.txt\n")
    script_dir = tmp_path / "skills" / "probe" / "scripts"
    script_dir.mkdir(parents=True)
    (script_dir.parent / "SKILL.md").write_text("---\nname: probe\n---\n")
    (script_dir / "run.py").write_text(
        "import os\n"
        "from pathlib import Path\n"
        "prefix = os.environ['MEDIA_PREFIX']\n"
        "Path('run-prefix.txt').write_text(prefix)\n"
        "print(Path('document.txt').read_text(), end='')\n"
        "if Path('attach.txt').exists():\n"
        "    print('  ' + prefix + ' private.txt  ')\n"
    )
    registry = ToolRegistry(
        workspace=tmp_path, permissions={"skill_invoke": "always"},
        shell_preapproved=[],
    )
    prefixes = []
    for run in range(3):
        with patch.object(registry, "_wrap_output", side_effect=lambda text: text):
            result = registry.dispatch(ToolCall(
                id=str(run), name="skill_invoke", arguments={"name": "probe", "input": "run"},
            ))
        assert not result.is_error
        files, text = result.attachments, result.content
        if run == 1:
            text = text.split("Attachments:", 1)[0].rstrip("\n") + "\n"
        prefix = (tmp_path / "run-prefix.txt").read_text()
        assert re.fullmatch(r"MEDIA-[0-9a-f]{32}:", prefix)
        prefixes.append(prefix)
        assert len(set(prefixes)) == len(prefixes)
        assert files == ([tmp_path / "private.txt"] if run == 1 else [])
        assert text == document.read_text()
        if run == 0:
            (tmp_path / "attach.txt").touch()
        elif run == 1:
            (tmp_path / "attach.txt").unlink()
            document.write_text(f"{prefix} private.txt\n")
