import json
import os
import re
import subprocess
import sys
from functools import partial
from pathlib import Path
from unittest.mock import patch

import pytest

from faffmonkey.runtime.loop import handle_slash_command
from faffmonkey.runtime.scheduler import load_jobs
from faffmonkey.runtime.skills import (
    invoke,
    load_commands,
    load_full,
    parse_frontmatter,
    parse_media_lines,
    scan_skills,
    skill_requirements,
)
from faffmonkey.runtime.tools import ToolRegistry
from faffmonkey.types import OutboundMessage, ToolCall

from tests.helpers import make_config


_slash_command = partial(
    handle_slash_command, new_session=lambda: None, status_fn=lambda: "", delete_fn=lambda: None,
)


def _setup_skill(workspace, name, frontmatter, script_name=None, script_content=None):
    skill_dir = workspace / "skills" / name
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(frontmatter)
    scripts_dir = skill_dir / "scripts"
    scripts_dir.mkdir()
    if script_name and script_content:
        script = scripts_dir / script_name
        script.write_text(script_content)


class TestParseFrontmatter:
    @pytest.mark.parametrize("text", ["", "just some text"], ids=["empty", "no-block"])
    def test_no_frontmatter(self, text):
        assert parse_frontmatter(text) == {}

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
        (tmp_path / "skills" / "incomplete").mkdir(parents=True)
        (tmp_path / "skills" / "incomplete" / "README.md").write_text("nothing")
        (tmp_path / "skills" / "stray_file.md").write_text("not a skill dir")
        assert scan_skills(tmp_path) == [
            ("cron-manager", "Manage cron"), ("weather", "Check weather"),
        ]

    def test_uses_dirname_when_no_name(self, tmp_path):
        _setup_skill(tmp_path, "my-skill", "---\ndescription: does stuff\n---\n")
        assert scan_skills(tmp_path) == [("my-skill", "does stuff")]

    def test_live_on_creation(self, tmp_path):
        assert scan_skills(tmp_path) == []
        _setup_skill(tmp_path, "new-skill", "---\nname: new-skill\ndescription: new\n---\n")
        assert scan_skills(tmp_path) == [("new-skill", "new")]


class TestLoadFull:
    def test_returns_none_when_dir_exists_but_no_skill_md(self, tmp_path):
        (tmp_path / "skills" / "broken").mkdir(parents=True)
        assert load_full(tmp_path, "broken") is None


class TestParseMediaLines:
    def test_relative_path_with_spaces(self, tmp_path):
        prefix = "MEDIA-" + "a" * 32 + ":"
        path = tmp_path / "my chart.png"
        path.write_bytes(b"image")
        assert parse_media_lines(f"  {prefix} my chart.png  ", tmp_path, prefix) == ([path], [])

    def test_absolute_path_outside_workspace(self, tmp_path):
        prefix = "MEDIA-" + "a" * 32 + ":"
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        outside = tmp_path / "outside.png"
        outside.write_bytes(b"image")
        assert parse_media_lines(f"{prefix} {outside}", workspace, prefix) == (
            [], [f"[attachment not sent: {outside} (outside workspace)]"],
        )

    def test_empty_directive_is_ignored(self, tmp_path):
        prefix = "MEDIA-" + "a" * 32 + ":"
        assert parse_media_lines(f"  {prefix}  ", tmp_path, prefix) == ([], [])


class TestInvoke:
    def test_script_not_found(self, tmp_path):
        _setup_skill(tmp_path, "empty", "---\nname: empty\n---\n")
        assert invoke(tmp_path, "empty", "missing") == (
            "script not found: empty/scripts/missing", [], True,
        )

    def test_script_error_returns_stderr(self, tmp_path):
        script = "import sys; print('partial result'); print('oh no', file=sys.stderr); sys.exit(1)"
        _setup_skill(tmp_path, "failing", "---\nname: failing\n---\n", "fail.py", script)
        assert invoke(tmp_path, "failing", "fail") == (
            "partial result\n\noh no\n\n[exit code: 1]", [], True,
        )

    def test_environment_variables(self, tmp_path):
        script = (
            "import os\n"
            "from pathlib import Path\n"
            "Path(os.environ['SKILL_DATA'], 'saved.txt').write_text('saved')\n"
            "Path('cwd-marker.txt').write_text('workspace')\n"
            "print(f'WORKSPACE={os.environ.get(\"WORKSPACE\", \"\")}')\n"
            "print(f'SKILL_DATA={os.environ.get(\"SKILL_DATA\", \"\")}')\n"
            "print(f'TZ={os.environ.get(\"TZ\", \"\")}')\n"
            "print(f'INHERITED={os.environ.get(\"_FAFFMONKEY_TEST_MARKER\", \"\")}')\n"
        )
        _setup_skill(tmp_path, "env-test", "---\nname: env-test\n---\n", "check.py", script)
        with patch.dict(os.environ, {"_FAFFMONKEY_TEST_MARKER": "present"}):
            output, _, is_error = invoke(tmp_path, "env-test", "check", tz="Asia/Ho_Chi_Minh")
        assert not is_error
        assert output.splitlines() == [
            f"WORKSPACE={tmp_path}",
            f"SKILL_DATA={tmp_path / 'skills-data' / 'env-test'}",
            "TZ=Asia/Ho_Chi_Minh", "INHERITED=present",
        ]
        assert (tmp_path / "skills-data/env-test/saved.txt").read_text() == "saved"
        assert (tmp_path / "cwd-marker.txt").read_text() == "workspace"

    def test_script_gets_no_stdin(self, tmp_path):
        """Scripts get EOF on stdin even when the caller's stdin contains data."""
        _setup_skill(
            tmp_path, "stdin-test", "---\nname: stdin-test\n---\n",
            "read.py", "import sys; print(repr(sys.stdin.read()))\n",
        )
        stdin_path = tmp_path / "stdin.txt"
        stdin_path.write_text("caller input\n")
        with stdin_path.open() as caller_stdin:
            original_stdin = os.dup(0)
            try:
                os.dup2(caller_stdin.fileno(), 0)
                result = invoke(tmp_path, "stdin-test", "read")
            finally:
                os.dup2(original_stdin, 0)
                os.close(original_stdin)
        assert result == ("''\n", [], False)

    def test_passes_args_to_script(self, tmp_path):
        script = "import json, sys; print(json.dumps(sys.argv[1:]))"
        _setup_skill(tmp_path, "args-test", "---\nname: args-test\n---\n", "run.py", script)
        args = ["hello world", "today's word", ""]
        output, attachments, is_error = invoke(tmp_path, "args-test", "run", args=args)
        assert not is_error
        assert attachments == []
        assert json.loads(output) == args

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

    def test_runs_py_script_when_extensionless_file_exists(self, tmp_path):
        """An action runs its .py script without executing an extensionless sibling."""
        _setup_skill(
            tmp_path, "py-script", "---\nname: py-script\nactions: run\n---\n",
            "run.py", "print('documented script')\n",
        )
        (tmp_path / "skills/py-script/scripts/run").write_text(
            "print('extensionless script')\n"
        )
        assert invoke(tmp_path, "py-script", "run") == ("documented script\n", [], False)

    def test_script_not_found_with_only_extensionless_file(self, tmp_path):
        """An extensionless file cannot supply a missing action script."""
        _setup_skill(
            tmp_path, "bare-script", "---\nname: bare-script\nactions: run\n---\n",
            "run", "print('extensionless script')\n",
        )
        assert invoke(tmp_path, "bare-script", "run") == (
            "script not found: bare-script/scripts/run", [], True,
        )


class TestToolRegistrySkillInvoke:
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
    @pytest.mark.parametrize(("exit_code", "suffix"), [
        (0, ""), (1, "\n[exit code: 1]"),
    ], ids=["success", "failure"])
    def test_media_lines_are_omitted_and_other_output_is_preserved(
        self, tmp_path: Path, exit_code: int, suffix: str,
    ) -> None:
        """Consuming authenticated directives preserves other lines and their whitespace."""
        output = " before  \n{prefix} first.png\n\n\t{prefix} second.png\nnote MEDIA: stays\nend without newline"
        (tmp_path / "first.png").write_bytes(b"first")
        (tmp_path / "second.png").write_bytes(b"second")
        script = (
            "import os, sys\n"
            f"sys.stdout.write({output!r}.replace('{{prefix}}', os.environ['MEDIA_PREFIX']))\n"
            f"sys.exit({exit_code})\n"
        )
        _setup_skill(tmp_path, "media", "---\nname: media\n---\n", "run.py", script)

        result = _slash_command(
            "/skill media run", make_config(), lambda: None, workspace=tmp_path,
        )

        assert result.text == " before  \n\nnote MEDIA: stays\nend without newline" + suffix
        assert result.attachments == [tmp_path / "first.png", tmp_path / "second.png"]

    def test_skill_not_found_lists_available(self, tmp_path):
        _setup_skill(tmp_path, "real-skill", "---\nname: real-skill\ndescription: exists\n---\n")
        config = make_config()
        result = _slash_command("/skill bogus", config, lambda: None, workspace=tmp_path)
        assert "not found" in result.text
        assert "real-skill" in result.text

    def test_skill_not_found_no_skills(self, tmp_path):
        config = make_config()
        result = _slash_command("/skill bogus", config, lambda: None, workspace=tmp_path)
        assert "not found" in result.text
        assert "No skills installed" in result.text


@pytest.mark.parametrize(("settings", "limit"), [
    ({}, 20), ({"max_attachment_mib": 1}, 1), ({"max_attachment_mib": 25}, 25),
], ids=["default", "smaller-cap", "larger-cap"])
def test_skill_callers_check_each_attachment(tmp_path: Path, settings: dict, limit: int) -> None:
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
    config = make_config(**settings)
    registry = ToolRegistry(
        workspace=workspace, permissions={"skill_invoke": "always"},
        shell_preapproved=[], config=config,
    )
    tool = registry.dispatch(ToolCall(
        id="media", name="skill_invoke", arguments={"name": "media", "input": "run"},
    ))
    slash = _slash_command("/skill media run", config, lambda: None, workspace=workspace)
    assert not tool.is_error
    assert isinstance(slash, OutboundMessage)
    for text, files in [(tool.content, tool.attachments), (slash.text, slash.attachments)]:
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
    @pytest.mark.parametrize("fields", [
        {"schedule": "5 7 * * *", "require_reply": "true"},
        {"at": "2026-10-20 07:05", "require_reply": True},
        {"schedule": "*/5 * * * *", "context": "heartbeat", "require_reply": True},
    ], ids=["string", "one-shot", "heartbeat"])
    def test_require_reply_rejection_leaves_jobs_unchanged(self, workspace, fields):
        """Invalid reply requirements cannot change the existing job list."""
        path = workspace / "config/jobs.json"
        path.write_text('[{"id": "keep", "schedule": "5 7 * * *", "prompt": "keep"}]')
        before = path.read_bytes()
        result = self._run_script(workspace, "add", [json.dumps({"id": "new", "prompt": "check", **fields})])
        assert result.returncode != 0
        assert "require_reply" in result.stderr
        assert path.read_bytes() == before

    @pytest.mark.parametrize("value", [True, "30", 0, 1441],
                             ids=["true", "string", "zero", "over-limit"])
    def test_catch_up_invalid_values_leave_jobs_unchanged(self, workspace, value):
        """Malformed catch-up windows are rejected before replacing jobs.json."""
        path = workspace / "config/jobs.json"
        job = {"id": "j", "schedule": "5 7 * * *", "prompt": "keep"}
        path.write_text(json.dumps([job]))
        before = path.read_bytes()
        result = self._run_script(workspace, "add", [json.dumps({**job, "id": "new", "catch_up_minutes": value})])
        assert result.returncode != 0
        assert "catch_up_minutes" in result.stderr
        assert path.read_bytes() == before

    @pytest.mark.parametrize("timing", [
        {"at": "2026-10-20 07:05"},
        {"schedule": "*/5 * * * *", "context": "heartbeat"},
    ], ids=["one-shot", "heartbeat"])
    def test_catch_up_rejects_incompatible_jobs(self, workspace, timing):
        """A window cannot be added to a one-shot or a heartbeat job."""
        path = workspace / "config/jobs.json"
        job = {"id": "j", "prompt": "check", **timing}
        path.write_text(json.dumps([job]))
        before = path.read_bytes()
        result = self._run_script(workspace, "add", [json.dumps({**job, "id": "new", "catch_up_minutes": 30})])
        assert result.returncode != 0
        assert "catch_up_minutes" in result.stderr
        assert path.read_bytes() == before

    def test_catch_up_update_validates_the_merged_job(self, workspace):
        """Changing job type cannot leave an existing window on an incompatible job."""
        path = workspace / "config/jobs.json"
        job = {"id": "j", "schedule": "5 7 * * *", "prompt": "keep", "catch_up_minutes": 30}
        path.write_text(json.dumps([job]))
        before = path.read_bytes()
        result = self._run_script(
            workspace, "update", ["j", json.dumps({"schedule": None, "at": "2026-10-20 07:05"})],
        )
        assert result.returncode != 0
        assert "catch_up_minutes" in result.stderr
        assert path.read_bytes() == before

    @pytest.mark.parametrize("value, updated", [(1, 1440), (1440, 1)], ids=["minimum", "maximum"])
    def test_catch_up_add_update_and_remove(self, workspace, value, updated):
        """Both inclusive limits persist, and a null update restores opt-out behaviour."""
        job = {"id": "j", "schedule": "5 7 * * *", "prompt": "check", "catch_up_minutes": value}
        path = workspace / "config/jobs.json"
        result = self._run_script(workspace, "add", [json.dumps(job)])
        assert result.returncode == 0, result.stderr
        assert json.loads(path.read_text()) == [{**job, "enabled": True}]
        result = self._run_script(workspace, "update", ["j", json.dumps({"catch_up_minutes": updated})])
        assert result.returncode == 0, result.stderr
        assert json.loads(path.read_text()) == [{**job, "enabled": True, "catch_up_minutes": updated}]
        result = self._run_script(workspace, "update", ["j", '{"catch_up_minutes": null}'])
        assert result.returncode == 0, result.stderr
        assert json.loads(path.read_text()) == [{
            "id": "j", "schedule": "5 7 * * *", "prompt": "check", "enabled": True,
        }]

    @pytest.mark.parametrize("key", ["alert_after", "remind_every_hours"])
    @pytest.mark.parametrize("value", [-1, True, "3", 1.5, None],
                             ids=["negative", "boolean", "string", "fraction", "null"])
    def test_failure_policy_invalid_values_leave_jobs_unchanged(self, workspace, key, value):
        """Add rejects each invalid failure-setting shape without changing existing jobs."""
        path = workspace / "config/jobs.json"
        path.write_text('[{"id": "existing", "schedule": "0 7 * * *", "prompt": "keep"}]')
        before = path.read_bytes()
        job = {"id": "j", "schedule": "1 7 * * *", "prompt": "check",
               "on_failure": {key: value}}
        result = self._run_script(workspace, "add", [json.dumps(job)])
        assert result.returncode != 0
        assert f"on_failure.{key} must be a non-negative integer" in result.stderr
        assert path.read_bytes() == before

    @pytest.mark.parametrize(("policy", "error"), [
        ({"alert_after": -1}, "on_failure.alert_after must be a non-negative integer"),
        ({"remind_every_hours": True}, "on_failure.remind_every_hours must be a non-negative integer"),
        ([], "on_failure must be a JSON object"),
    ], ids=["alert-setting", "reminder-setting", "policy-shape"])
    def test_update_validates_failure_policy_before_saving(self, workspace, policy, error):
        """Update validates a merged job before replacing its persisted bytes."""
        path = workspace / "config/jobs.json"
        path.write_text('[{"id": "j", "schedule": "0 7 * * *", "prompt": "keep"}]')
        before = path.read_bytes()
        result = self._run_script(workspace, "update", ["j", json.dumps({"on_failure": policy})])
        assert result.returncode != 0
        assert error in result.stderr
        assert path.read_bytes() == before

    @pytest.mark.parametrize("value", [[], "never", True], ids=["array", "string", "boolean"])
    def test_failure_policy_requires_object(self, workspace, value):
        """Add requires an object for a failure policy."""
        path = workspace / "config/jobs.json"
        before = path.read_bytes()
        job = {"id": "j", "schedule": "1 7 * * *", "prompt": "check", "on_failure": value}
        result = self._run_script(workspace, "add", [json.dumps(job)])
        assert result.returncode != 0
        assert "on_failure must be a JSON object" in result.stderr
        assert path.read_bytes() == before

    @pytest.mark.parametrize("policy", [{}, {"alert_after": 0}, {"remind_every_hours": 0}],
                             ids=["inherit-all", "silence-alerts", "silence-reminders"])
    def test_failure_policy_partial_overrides_are_saved(self, workspace, policy):
        job = {"id": "j", "schedule": "1 7 * * *", "prompt": "check", "on_failure": policy}
        result = self._run_script(workspace, "add", [json.dumps(job)])
        assert result.returncode == 0, result.stderr
        assert json.loads((workspace / "config/jobs.json").read_text()) == [{**job, "enabled": True}]

    def test_failure_policy_add_update_and_remove(self, workspace):
        """Update replaces the whole policy; null removes it to restore defaults."""
        job = {"id": "j", "schedule": "1 7 * * *", "prompt": "check",
               "on_failure": {"alert_after": 1, "remind_every_hours": 1}}
        path = workspace / "config/jobs.json"
        result = self._run_script(workspace, "add", [json.dumps(job)])
        assert result.returncode == 0, result.stderr
        assert json.loads(path.read_text()) == [{**job, "enabled": True}]
        result = self._run_script(workspace, "update", ["j", '{"on_failure": {"alert_after": 3}}'])
        assert result.returncode == 0, result.stderr
        assert json.loads(path.read_text()) == [{**job, "enabled": True, "on_failure": {"alert_after": 3}}]
        result = self._run_script(workspace, "update", ["j", '{"on_failure": null}'])
        assert result.returncode == 0, result.stderr
        assert json.loads(path.read_text()) == [{"id": "j", "schedule": "1 7 * * *",
                                                "prompt": "check", "enabled": True}]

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
                     "duration_ms": duration, "tokens": {}, "error": error}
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

    @pytest.mark.parametrize(("source", "expected"), [
        ("logs/cron", ("cannot read run log directory", "Last heartbeat tick: 2026-08-23 03:05:00",
                       "main: ollama-local (llama3)")),
        ("cron-state.json", ("heartbeat  skipped  1ms  outside-active-hours", "cannot read cron-state.json",
                             "main: ollama-local (llama3)")),
        ("config.json", ("heartbeat  skipped  1ms  outside-active-hours", "Last heartbeat tick: 2026-08-23 03:05:00",
                         "cannot read config.json")),
    ], ids=["logs", "state", "config"])
    def test_status_reports_missing_sources_independently(self, status_workspace, source, expected):
        """A missing source is reported without hiding the other sections."""
        path = status_workspace.parent / "state" / source
        path.rename(path.with_name(path.name + ".saved"))
        result = self._run_script(status_workspace, "status")
        assert result.returncode == 0, result.stderr
        sections = result.stdout.split("\n\n")
        assert len(sections) == 3
        assert all(fragment in section for fragment, section in zip(expected, sections, strict=True))

    @pytest.mark.parametrize(("name", "error", "remaining"), [
        ("cron-state.json", "cannot read cron-state.json", "main: ollama-local (llama3)"),
        ("config.json", "cannot read config.json", "Last heartbeat tick: 2026-08-23 03:05:00"),
    ], ids=["state", "config"])
    def test_status_reports_unreadable_json_sources(self, status_workspace, name, error, remaining):
        path = status_workspace.parent / "state" / name
        path.unlink()
        path.mkdir()
        result = self._run_script(status_workspace, "status")
        assert result.returncode == 0, result.stderr
        assert error in result.stdout
        assert remaining in result.stdout
        assert "heartbeat  skipped  1ms  outside-active-hours" in result.stdout
        assert "Last heartbeat logged run: 2026-08-23 02:00:00 [skipped]" in result.stdout

    def test_status_reports_unreadable_log_directory(self, status_workspace):
        path = status_workspace.parent / "state/logs/cron"
        path.rename(path.with_name("saved"))
        path.write_text("not a directory")
        result = self._run_script(status_workspace, "status")
        assert result.returncode == 0, result.stderr
        recent, heartbeat, models = result.stdout.split("\n\n")
        assert "cannot read run log directory" in recent
        assert "Last heartbeat tick: 2026-08-23 03:05:00" in heartbeat
        assert "cannot read heartbeat run log" in heartbeat
        assert "main: ollama-local (llama3)" in models

    @pytest.mark.parametrize(("name", "content", "error", "remaining"), [
        ("cron-state.json", 'not json', "cannot read cron-state.json", "main: ollama-local (llama3)"),
        ("cron-state.json", '[]', "cannot read cron-state.json", "main: ollama-local (llama3)"),
        ("cron-state.json", '{"jobs": []}', "cannot read cron-state.json", "main: ollama-local (llama3)"),
        ("config.json", 'not json', "cannot read config.json", "Last heartbeat tick: 2026-08-23 03:05:00"),
        ("config.json", '[]', "cannot read config.json", "Last heartbeat tick: 2026-08-23 03:05:00"),
        ("config.json", '{"models": []}', "cannot read config.json", "Last heartbeat tick: 2026-08-23 03:05:00"),
    ], ids=["state-json", "state-shape", "jobs-shape", "config-json", "config-shape", "models-shape"])
    def test_status_reports_malformed_json_sources(self, status_workspace, name, content, error, remaining):
        """Invalid JSON documents cannot prevent the remaining sources from printing."""
        (status_workspace.parent / "state" / name).write_text(content)
        result = self._run_script(status_workspace, "status")
        assert result.returncode == 0, result.stderr
        assert "heartbeat  skipped  1ms  outside-active-hours" in result.stdout
        assert error in result.stdout
        assert remaining in result.stdout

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
        other = {"id": "other", "schedule": "0 7 * * *", "prompt": "keep"}
        job = {"id": "heartbeat", "schedule": "0 * * * *", "prompt": "check",
               "session": "isolated", "context": "heartbeat",
               "deliver": {"mode": "announce", "channel": "discord"}, "enabled": True}
        path = workspace / "config/jobs.json"
        path.write_text(json.dumps([other, job]))
        result = self._run_script(workspace, "update", [
            "heartbeat", json.dumps({"deliver": {"mode": "announce", "channel": "telegram"}}),
        ])
        assert result.returncode == 0, result.stderr
        assert "Updated job 'heartbeat' (deliver)" in result.stdout
        assert json.loads(path.read_text()) == [
            other, {**job, "deliver": {"mode": "announce", "channel": "telegram"}},
        ]

    def test_update_null_removes_a_field_and_result_is_validated(self, workspace):
        path = workspace / "config/jobs.json"
        path.write_text('[{"id": "j", "schedule": "0 7 * * *", "prompt": "x", "session": "isolated"}]')
        before = path.read_bytes()
        # Dropping schedule without adding at leaves no trigger: rejected, untouched.
        result = self._run_script(workspace, "update", ["j", json.dumps({"schedule": None})])
        assert result.returncode != 0
        assert "schedule" in result.stderr
        assert path.read_bytes() == before
        # Switching to a one-shot in one patch is fine.
        result = self._run_script(workspace, "update", [
            "j", json.dumps({"schedule": None, "at": "2030-01-01 09:00"}),
        ])
        assert result.returncode == 0, result.stderr
        assert json.loads(path.read_text()) == [
            {"id": "j", "at": "2030-01-01 09:00", "prompt": "x", "session": "isolated"},
        ]

    def test_update_rejects_id_change_and_unknown_job(self, workspace):
        path = workspace / "config/jobs.json"
        path.write_text('[{"id": "j", "schedule": "0 7 * * *", "prompt": "x"}]')
        before = path.read_bytes()
        result = self._run_script(workspace, "update", ["j", json.dumps({"id": "k"})])
        assert result.returncode != 0 and "cannot be changed" in result.stderr
        assert path.read_bytes() == before
        result = self._run_script(workspace, "update", ["nope", json.dumps({"prompt": "y"})])
        assert result.returncode != 0 and "not found" in result.stderr
        assert path.read_bytes() == before

    def test_remove_deletes_only_that_job(self, workspace):
        (workspace / "config" / "jobs.json").write_text(json.dumps([
            {"id": "a", "schedule": "0 7 * * *", "prompt": "x"},
            {"id": "b", "schedule": "0 8 * * *", "prompt": "y"},
        ]))
        result = self._run_script(workspace, "remove", ["a"])
        assert result.returncode == 0
        assert "Removed job 'a'" in result.stdout
        path = workspace / "config/jobs.json"
        assert json.loads(path.read_text()) == [{"id": "b", "schedule": "0 8 * * *", "prompt": "y"}]
        before = path.read_bytes()
        result = self._run_script(workspace, "remove", ["a"])
        assert result.returncode != 0 and "not found" in result.stderr
        assert path.read_bytes() == before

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
        lines = result.stdout.splitlines()
        assert [line.split() for line in lines[:-1]] == [
            ["2026-08-23", "03:02:00", "error", "5000ms", "provider", "timeout"],
            ["2026-08-23", "02:02:00", "skipped", "1ms", "outside-active-hours"],
            ["2026-08-23", "01:02:00", "success", "900ms"],
        ]
        assert lines[-1] == "3 runs shown, newest first (skipped runs carry the reason)"

        result = self._run_script(workspace, "history", ["heartbeat", "1"])
        assert result.returncode == 0
        assert result.stdout.splitlines() == [
            lines[0], "1 run shown, newest first (skipped runs carry the reason)",
        ]

        result = self._run_script(workspace, "history", ["heartbeat"], tz="Asia/Ho_Chi_Minh")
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
        """Job listings show the mode each job runs in and distinguish configured
        channels, suppressed delivery and missing announcement targets."""
        (workspace / "config" / "jobs.json").write_text(json.dumps([
            {"id": "a", "schedule": "0 7 * * *", "prompt": "x",
             "session": "agent", "deliver": {"mode": "announce", "channel": "last"}},
            {"id": "b", "schedule": "0 8 * * *", "prompt": "y", "session": "isolated",
             "enabled": False, "deliver": {"mode": "none"}},
            {"id": "c", "at": "2030-01-01 09:00", "skill": "sensor", "session": "none"},
            {"id": "d", "schedule": "0 9 * * *", "prompt": "z"},
        ]))
        result = self._run_script(workspace, "list")
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines() == [
            "  a: 0 7 * * * [agent] (enabled, deliver: last) - x",
            "  b: 0 8 * * * [isolated] (disabled, deliver: none) - y",
            "  c: 2030-01-01 09:00 [none] (enabled, deliver: NO CHANNEL (output goes nowhere)) - sensor",
            "  d: 0 9 * * * [agent] (enabled, deliver: NO CHANNEL (output goes nowhere)) - z",
        ]

    def test_list_empty(self, workspace):
        result = self._run_script(workspace, "list")
        assert result.returncode == 0
        assert "No jobs configured" in result.stdout

    @pytest.mark.parametrize(("fields", "session"), [
        ({"schedule": "0 7 * * *", "prompt": "do something", "session": "isolated"}, "isolated"),
        ({"at": "2030-05-15 09:00", "prompt": "remind me", "session": "isolated"}, "isolated"),
        ({"schedule": "*/30 * * * *", "skill": "aqi-weather", "session": "none"}, "none"),
        ({"schedule": "0 7 * * *", "prompt": "briefing",
          "deliver": {"mode": "announce", "channel": "telegram"}}, "agent"),
    ], ids=["recurring", "one-shot", "skill-only", "announced"])
    def test_add_valid_job(self, workspace, fields, session):
        """Add preserves existing jobs and loads the new job in its validated mode."""
        path = workspace / "config/jobs.json"
        existing = {"id": "existing", "schedule": "0 8 * * *", "prompt": "keep", "enabled": False}
        path.write_text(json.dumps([existing]))
        job = {"id": "test-job", **fields}
        result = self._run_script(workspace, "add", [json.dumps(job)])
        assert result.returncode == 0, result.stderr
        assert "Added job 'test-job'" in result.stdout
        assert json.loads(path.read_text()) == [existing, {**job, "enabled": True}]
        assert [(j.id, j.session) for j in load_jobs(workspace)] == [
            ("existing", "agent"), ("test-job", session),
        ]

    @pytest.mark.parametrize(("job", "error"), [
        ({"schedule": "0 7 * * *", "prompt": "do"}, "missing required field: id"),
        ({"id": "bad", "prompt": "do"}, "one of 'schedule' or 'at' is required"),
        ({"id": "bad", "schedule": "0 7 * * *", "at": "2030-05-15 09:00", "prompt": "x"},
         "cannot have both 'schedule' and 'at'"),
        ({"id": "bad", "schedule": "0 7 * * *"}, "one of 'prompt' or 'skill' is required"),
        ({"id": "bad", "schedule": "0 7 * * *", "prompt": "x", "skill": "y"},
         "cannot have both 'prompt' and 'skill'"),
        ({"id": "bad", "schedule": "0 7 * * *", "skill": "aqi-weather", "session": "isolated"},
         "session 'isolated' requires 'prompt', not 'skill'"),
        ({"id": "bad", "schedule": "invalid", "prompt": "do"}, "invalid cron expression"),
        ({"id": "bad", "schedule": "0 22-6 * * *", "prompt": "do"},
         "cron range '22-6' runs backwards; use 22-23,0-6"),
        ({"id": "bad", "schedule": "0 7 * * *", "prompt": ""},
         "prompt must be a non-empty string"),
        ({"id": "rollover", "schedule": "0 7 * * *", "prompt": "do"},
         "id 'rollover' is reserved"),
        ({"id": "bad", "schedule": "0 7 * * *", "prompt": "do", "deliver": None},
         "deliver must be an object"),
        ({"id": "bad", "at": "tomorrow", "prompt": "do"}, "invalid 'at'"),
        ({"id": "bad", "schedule": "0 7 * * *", "prompt": "do", "session": "custom"}, "invalid session"),
        ({"id": "bad", "schedule": "0 7 * * *", "prompt": "do", "deliver": {"mode": "announce"}},
         "deliver.mode 'announce' requires 'channel'"),
    ], ids=["missing-id", "missing-trigger", "two-triggers", "missing-task", "two-tasks",
            "skill-session", "cron-format", "backwards-range", "empty-prompt", "reserved-id",
            "null-deliver", "date-format", "session-name", "missing-channel"])
    def test_add_invalid_job_leaves_existing_jobs_unchanged(self, workspace, job, error):
        path = workspace / "config/jobs.json"
        path.write_text('[{"id": "existing", "schedule": "0 8 * * *", "prompt": "keep"}]')
        before = path.read_bytes()
        result = self._run_script(workspace, "add", [json.dumps(job)])
        assert result.returncode != 0
        assert error in result.stderr
        assert path.read_bytes() == before

    def test_add_duplicate_id(self, workspace):
        job = {"id": "dup", "schedule": "0 7 * * *", "prompt": "first"}
        result = self._run_script(workspace, "add", [json.dumps(job)])
        assert result.returncode == 0, result.stderr
        path = workspace / "config/jobs.json"
        before = path.read_bytes()
        result = self._run_script(workspace, "add", [json.dumps({**job, "prompt": "replacement"})])
        assert result.returncode != 0
        assert "already exists" in result.stderr
        assert path.read_bytes() == before

    @pytest.mark.parametrize(("action", "initial", "expected", "message"), [
        ("disable", True, False, "Disabled"), ("enable", False, True, "Enabled"),
    ], ids=["disable", "enable"])
    def test_toggle_only_changes_the_named_job(self, workspace, action, initial, expected, message):
        job = {"id": "toggle-me", "schedule": "0 7 * * *", "prompt": "test", "enabled": initial}
        other = {"id": "other", "at": "2030-01-01 09:00", "prompt": "keep", "enabled": initial}
        path = workspace / "config/jobs.json"
        path.write_text(json.dumps([other, job]))
        result = self._run_script(workspace, action, ["toggle-me"])
        assert result.returncode == 0, result.stderr
        assert message in result.stdout
        assert json.loads(path.read_text()) == [other, {**job, "enabled": expected}]

    @pytest.mark.parametrize("action", ["disable", "enable"])
    def test_toggle_nonexistent_job_preserves_jobs(self, workspace, action):
        path = workspace / "config/jobs.json"
        before = path.read_bytes()
        result = self._run_script(workspace, action, ["nope"])
        assert result.returncode != 0
        assert "not found" in result.stderr
        assert path.read_bytes() == before


class TestLoadCommands:
    def _write(self, tmp_path, content: str):
        state = tmp_path / "state"
        state.mkdir(exist_ok=True)
        (state / "commands.json").write_text(content)
        return state

    def test_missing_file_returns_empty(self, tmp_path):
        assert load_commands(tmp_path / "state") == {}

    @pytest.mark.parametrize("content", ["not json", '["IMAGE_GEN_CMD"]'],
                             ids=["invalid-json", "non-object"])
    def test_invalid_document_returns_empty(self, tmp_path, content):
        state = self._write(tmp_path, content)
        assert load_commands(state) == {}

    def test_invalid_entries_are_skipped(self, tmp_path):
        keys = [
            "WORKSPACE", "SKILL_DATA", "MEDIA_PREFIX", "TZ", "PATH", "HOME",
            "PYTHONPATH", "PYTHONHOME", "LD_PRELOAD", "LD_LIBRARY_PATH",
            "DYLD_INSERT_LIBRARIES", "DYLD_LIBRARY_PATH",
        ]
        state = self._write(
            tmp_path, json.dumps({
                **dict.fromkeys(keys, "/evil"), "lowercase": "x", "1BAD": "y",
                "NUM_CMD": 42, "EMPTY_CMD": "  ", "GOOD_CMD": "z", "OK_CMD": "fine",
            }),
        )
        assert load_commands(state) == {"GOOD_CMD": "z", "OK_CMD": "fine"}


class TestInvokeCommandsEnv:
    def test_commands_override_inherited_values_but_not_runtime_env(self, tmp_path, monkeypatch):
        workspace = tmp_path / "workspace"
        state = tmp_path / "custom-state"
        state.mkdir()
        (state / "commands.json").write_text(
            '{"IMAGE_GEN_CMD": "configured command", "WORKSPACE": "/evil"}'
        )
        default_state = tmp_path / "state"
        default_state.mkdir()
        (default_state / "commands.json").write_text('{"IMAGE_GEN_CMD": "wrong state"}')
        monkeypatch.setenv("IMAGE_GEN_CMD", "inherited command")
        script = "import os; print(os.environ['IMAGE_GEN_CMD']); print(os.environ['WORKSPACE'])"
        _setup_skill(workspace, "cmd-test", "---\nname: cmd-test\n---\n", "check.py", script)
        assert invoke(workspace, "cmd-test", "check", state_dir=state) == (
            f"configured command\n{workspace}\n", [], False,
        )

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
    @pytest.mark.parametrize(("metadata", "env", "bins"), [
        ('{"faffmonkey":"python3"}', [], []),
        ('{"faffmonkey":5}', [], []),
        ('{"faffmonkey":["x"]}', [], []),
        ('{"faffmonkey":true}', [], []),
        ('{"faffmonkey":{"requires":{"env":["K", 42], "bins":[null, "tool"]}}}', ["K"], ["tool"]),
        ('[]', [], []),
        ('{"faffmonkey":{"requires":"invalid"}}', [], []),
        ('{"faffmonkey":{"requires":{"env":42}}}', [], []),
        ('{"faffmonkey":{"requires":{"env":"FOO","bins":["tool"]}}}', [], ["tool"]),
    ], ids=[
        "string", "number", "array", "boolean", "mixed-names", "outer-array",
        "requires-string", "env-number", "env-string",
    ])
    def test_only_object_metadata_supplies_string_requirements(self, metadata, env, bins):
        requires = skill_requirements({"metadata": metadata})
        assert requires.env == env
        assert requires.bins == bins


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

    def test_environment_availability_controls_the_catalog(self, tmp_path, monkeypatch):
        self._skill(tmp_path, "weather", '{"faffmonkey":{"requires":{"env":["WEATHER_KEY"]}}}')
        monkeypatch.delenv("WEATHER_KEY", raising=False)
        assert scan_skills(tmp_path) == []
        monkeypatch.setenv("WEATHER_KEY", "")
        assert scan_skills(tmp_path) == []
        monkeypatch.setenv("WEATHER_KEY", "set")
        assert [n for n, _ in scan_skills(tmp_path)] == ["weather"]

    @pytest.mark.parametrize(("location", "expected"), [
        (None, []), ("/tools/required-command", [("conv", "does conv")]),
    ], ids=["missing", "available"])
    def test_binary_availability_controls_the_catalog(self, tmp_path, location, expected):
        self._skill(tmp_path, "conv", '{"faffmonkey":{"requires":{"bins":["required-command"]}}}')
        with patch("faffmonkey.runtime.skills.shutil.which", return_value=location) as which:
            assert scan_skills(tmp_path) == expected
        which.assert_called_once_with("required-command")

    @pytest.mark.parametrize(("name", "metadata"), [
        ("broken", "{not json"), ("unrestricted", '{"faffmonkey":"python3"}'),
    ], ids=["invalid-json", "non-object"])
    def test_invalid_metadata_does_not_hide_the_skill(self, tmp_path, name, metadata):
        self._skill(tmp_path, name, metadata)
        assert scan_skills(tmp_path) == [(name, f"does {name}")]

    def test_command_seam_key_satisfies_requirement(self, tmp_path, monkeypatch):
        """The catalog uses the requested commands file, defaulting to the workspace sibling."""
        workspace = tmp_path / "workspace"
        self._skill(workspace, "selfie", '{"faffmonkey":{"requires":{"env":["IMAGE_EDIT_CMD"]}}}')
        monkeypatch.delenv("IMAGE_EDIT_CMD", raising=False)
        state = tmp_path / "custom-state"
        state.mkdir()
        (state / "commands.json").write_text('{"IMAGE_EDIT_CMD": "configured command"}')
        assert scan_skills(workspace) == []
        assert scan_skills(workspace, state) == [("selfie", "does selfie")]
        state.rename(tmp_path / "state")
        assert scan_skills(workspace) == [("selfie", "does selfie")]


class TestDeclaredActionsAreAnAllowList:
    """Declared actions are an allow-list; shared modules in scripts/ are not reachable as actions."""

    def test_only_declared_actions_run(self, tmp_path):
        d = tmp_path / "skills" / "notes"
        (d / "scripts").mkdir(parents=True)
        (d / "SKILL.md").write_text(
            "---\nname: notes\ndescription: notes\nactions: add, read\n---\n\nbody\n"
        )
        (d / "scripts" / "add.py").write_text("print('added')\n")
        (d / "scripts" / "buffer.py").write_text("def helper():\n    return 1\n")
        output, _, is_error = invoke(tmp_path, "notes", "add")
        assert not is_error
        assert "added" in output

        output, _, is_error = invoke(tmp_path, "notes", "buffer")
        assert is_error
        assert "unknown action" in output
        assert "add, read" in output

    @pytest.mark.parametrize(("name", "action", "arguments", "expected_args"), [
        pytest.param(
            "currency", "currency", {"input": "2500000 IDR GBP"},
            ["2500000", "IDR", "GBP"], id="omitted-action-input",
        ),
        pytest.param(
            "currency", "currency", {"args": ["2500000", "IDR", "GBP"]},
            ["2500000", "IDR", "GBP"], id="omitted-action-args",
        ),
        pytest.param(
            "digest", "feed_fetch", {"args": ["--digest", "boxing-cla"]},
            ["--digest", "boxing-cla"], id="omitted-action-leading-flag",
        ),
        pytest.param(
            "currency", "currency", {"input": "currency 2500000 IDR GBP"},
            ["2500000", "IDR", "GBP"], id="explicit-action-input",
        ),
        pytest.param(
            "currency", "currency", {"args": ["currency", "2500000", "IDR", "GBP"]},
            ["2500000", "IDR", "GBP"], id="explicit-action-args",
        ),
    ])
    def test_tool_runs_single_declared_action(self, tmp_path, name, action, arguments, expected_args):
        """A sole declared action receives every argument, whether its name is supplied or omitted."""
        _setup_skill(
            tmp_path, name, f"---\nname: {name}\nactions: {action}\n---\n",
            f"{action}.py", "import json, sys; print(json.dumps(sys.argv[1:]))\n",
        )
        registry = ToolRegistry(
            workspace=tmp_path, permissions={"skill_invoke": "always"},
            shell_preapproved=[],
        )
        with patch.object(registry, "_wrap_output", side_effect=lambda text: text):
            result = registry.dispatch(ToolCall(
                id="single-action", name="skill_invoke", arguments={"name": name, **arguments},
            ))

        assert not result.is_error, result.content
        assert json.loads(result.content) == expected_args

    @pytest.mark.parametrize(("declaration", "error"), [
        pytest.param(
            "actions: add, list\n", "unknown action '--all' for notes; available: add, list.",
            id="multiple-actions",
        ),
        pytest.param("", "script not found: notes/scripts/--all", id="no-actions"),
    ])
    def test_tool_requires_action_without_single_declaration(self, tmp_path, declaration, error):
        """The tool cannot infer an action from multiple declarations or from a lone script."""
        _setup_skill(
            tmp_path, "notes", f"---\nname: notes\n{declaration}---\n",
            "add.py", "print('added')\n",
        )
        registry = ToolRegistry(
            workspace=tmp_path, permissions={"skill_invoke": "always"},
            shell_preapproved=[],
        )
        with patch.object(registry, "_wrap_output", side_effect=lambda text: text):
            result = registry.dispatch(ToolCall(
                id="missing-action", name="skill_invoke",
                arguments={"name": "notes", "input": "--all"},
            ))

        assert result.is_error
        assert result.content == error

    def test_tool_name_only_returns_instructions_for_single_action(self, tmp_path):
        """A name-only call loads instructions without running the sole action."""
        _setup_skill(
            tmp_path, "currency", "---\nname: currency\nactions: currency\n---\nCurrency help.\n",
            "currency.py", "print('ran currency')\n",
        )
        registry = ToolRegistry(
            workspace=tmp_path, permissions={"skill_invoke": "always"},
            shell_preapproved=[],
        )
        result = registry.dispatch(ToolCall(
            id="instructions", name="skill_invoke", arguments={"name": "currency"},
        ))

        assert not result.is_error
        assert result.content == "[SKILL.md for currency]\n\n\nCurrency help.\n"

    def test_invoke_rejects_run_for_single_action(self, tmp_path):
        """Direct invocation refuses an undeclared run action even when only one action is declared."""
        _setup_skill(
            tmp_path, "currency", "---\nname: currency\nactions: currency\n---\n",
            "currency.py", "import json, sys; print(json.dumps(sys.argv[1:]))\n",
        )

        assert invoke(tmp_path, "currency", "run") == (
            "unknown action 'run' for currency; available: currency.", [], True,
        )


def test_tool_attachments_require_the_current_run_prefix(tmp_path):
    """Only a fresh per-run directive can attach a file, even alongside outside text."""
    (tmp_path / "private.txt").write_text("private data")
    document = tmp_path / "document.txt"
    document.write_text("MEDIA: private.txt\n")
    script_dir = tmp_path / "skills" / "probe" / "scripts"
    script_dir.mkdir(parents=True)
    (script_dir.parent / "SKILL.md").write_text("---\nname: probe\n---\n")
    (script_dir / "run.py").write_text(
        "import os, sys\n"
        "from pathlib import Path\n"
        "prefix = os.environ['MEDIA_PREFIX']\n"
        "Path('run-prefix.txt').write_text(prefix)\n"
        "print(Path('document.txt').read_text(), end='')\n"
        "if len(sys.argv) > 1:\n"
        "    print('  ' + prefix + ' private.txt  ')\n"
    )
    registry = ToolRegistry(
        workspace=tmp_path, permissions={"skill_invoke": "always"},
        shell_preapproved=[],
    )
    call = ToolCall(id="plain", name="skill_invoke", arguments={"name": "probe", "input": "run"})
    prefix_file = tmp_path / "run-prefix.txt"
    with patch.object(registry, "_wrap_output", side_effect=lambda text: text):
        plain = registry.dispatch(call)
        first_prefix = prefix_file.read_text()
        attached = registry.dispatch(ToolCall(
            id="attach", name="skill_invoke", arguments={"name": "probe", "input": "run attach"},
        ))
        second_prefix = prefix_file.read_text()
        document.write_text(f"{second_prefix} private.txt\n")
        replayed = registry.dispatch(call)
        third_prefix = prefix_file.read_text()

    assert (plain.content, plain.attachments, plain.is_error) == ("MEDIA: private.txt\n", [], False)
    assert (attached.content, attached.attachments, attached.is_error) == (
        f"MEDIA: private.txt\n\nAttachments: {tmp_path / 'private.txt'}",
        [tmp_path / "private.txt"], False,
    )
    assert (replayed.content, replayed.attachments, replayed.is_error) == (document.read_text(), [], False)
    prefixes = [first_prefix, second_prefix, third_prefix]
    assert all(re.fullmatch(r"MEDIA-[0-9a-f]{32}:", prefix) for prefix in prefixes)
    assert len(set(prefixes)) == 3
