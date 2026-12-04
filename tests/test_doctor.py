import fcntl
import json
import sqlite3
from functools import partial
from unittest.mock import patch

import pytest


from faffmonkey.cli.doctor import (
    GREEN,
    YELLOW,
    _check_bootstrap_files,
    _check_config,
    _check_context_window,
    _check_database,
    _check_dirs,
    _check_extensions,
    _check_heartbeat,
    _check_location,
    _check_routing,
    _check_skills,
    _safe_url,
    run_doctor,
)
from faffmonkey.config import Config, ModelConfig
from faffmonkey.runtime.session import SCHEMA_VERSION

from tests.helpers import make_config


_make_config = partial(make_config, defaults={
    "models": {"main": ModelConfig("test", "test-model", "http://localhost:11434/v1", "")},
    "routing": {"conversation": "main", "cron_default": "main"},
})


class TestSafeUrl:
    def test_strips_user_only(self):
        assert _safe_url("http://user@host.com/path") == "http://host.com/path"

    def test_preserves_query_and_fragment(self):
        assert _safe_url("http://u:p@host.com/path?q=1#f") == "http://host.com/path?q=1#f"


class TestCheckDirs:
    def test_both_exist(self, tmp_path, capsys):
        (tmp_path / "workspace").mkdir()
        (tmp_path / "state").mkdir()
        result = _check_dirs(tmp_path)
        assert result == "ok"
        assert "ok" in capsys.readouterr().out

    def test_missing_workspace(self, tmp_path, capsys):
        (tmp_path / "state").mkdir()
        result = _check_dirs(tmp_path)
        assert result == "!!"
        assert "workspace/" in capsys.readouterr().out

    def test_missing_state(self, tmp_path, capsys):
        (tmp_path / "workspace").mkdir()
        result = _check_dirs(tmp_path)
        assert result == "!!"
        assert "state/" in capsys.readouterr().out

    def test_both_missing(self, tmp_path, capsys):
        result = _check_dirs(tmp_path)
        assert result == "!!"
        out = capsys.readouterr().out
        assert "workspace/" in out
        assert "state/" in out


class TestCheckRouting:
    """Doctor flags explicit routing and cron job references to missing
    model slots."""

    def _dirs(self, tmp_path, raw_config, jobs=None):
        state = tmp_path / "state"
        state.mkdir()
        (state / "config.json").write_text(json.dumps(raw_config))
        workspace = tmp_path / "workspace"
        (workspace / "config").mkdir(parents=True)
        if jobs is not None:
            (workspace / "config" / "jobs.json").write_text(json.dumps(jobs))
        return state, workspace

    def test_written_route_to_a_missing_slot_is_red(self, tmp_path, capsys):
        state, ws = self._dirs(tmp_path, {"routing": {"dreaming": "dream"}})
        assert _check_routing(_make_config(), state, ws) == "!!"
        out = capsys.readouterr().out
        assert "routing.dreaming" in out and "'dream'" in out

    def test_job_model_naming_a_missing_slot_is_red(self, tmp_path, capsys):
        state, ws = self._dirs(tmp_path, {}, jobs=[
            {"id": "dream", "schedule": "0 3 * * *", "prompt": "dream", "model": "dream"},
        ])
        assert _check_routing(_make_config(), state, ws) == "!!"
        assert "job 'dream'" in capsys.readouterr().out

    def test_default_routes_to_absent_cheap_and_vision_are_not_flagged(self, tmp_path, capsys):
        state, ws = self._dirs(tmp_path, {})
        assert _check_routing(_make_config(), state, ws) == GREEN
        assert "slots: main" in capsys.readouterr().out

    def test_present_slots_are_green(self, tmp_path):
        state, ws = self._dirs(tmp_path, {"routing": {"dreaming": "main"}}, jobs=[
            {"id": "j", "schedule": "0 3 * * *", "prompt": "x", "model": "main"},
        ])
        assert _check_routing(_make_config(), state, ws) == GREEN


class TestCheckLocation:
    """Doctor flags unusable location coordinates; location configuration
    is optional."""

    def _write(self, workspace, payload):
        (workspace / "config").mkdir(parents=True)
        (workspace / "config" / "location.json").write_text(json.dumps(payload))

    @pytest.mark.parametrize("entry", ["current", "home"])
    def test_unusable_coordinates_flagged(self, tmp_path, capsys, entry):
        """Doctor checks both entries even when the other has no coordinate problem."""
        data = {"current": {"city": "Hanoi"}, "home": {"city": "Lisbon"}}
        data[entry].update({"lat": 0, "lng": 0})
        self._write(tmp_path, data)
        assert _check_location(tmp_path) == YELLOW
        out = capsys.readouterr().out
        assert "placeholder" in out

    def test_home_problem_flagged_without_current(self, tmp_path, capsys):
        """A missing current entry cannot hide unusable fallback home coordinates."""
        self._write(tmp_path, {"home": {"city": "Lisbon", "lat": 0, "lng": 0}})
        assert _check_location(tmp_path) == YELLOW
        assert "placeholder" in capsys.readouterr().out

    def test_real_coordinates_ok(self, tmp_path, capsys):
        self._write(tmp_path, {"current": {"city": "Hanoi", "lat": 21.028, "lng": 105.854}})
        assert _check_location(tmp_path) == GREEN
        assert "21.028" in capsys.readouterr().out

    def test_no_file_is_optional(self, tmp_path, capsys):
        assert _check_location(tmp_path) == GREEN
        assert "optional" in capsys.readouterr().out

    def test_missing_current_flagged(self, tmp_path, capsys):
        self._write(tmp_path, {"city": "Lisbon"})
        assert _check_location(tmp_path) == YELLOW
        assert "current" in capsys.readouterr().out

    def test_unreadable_file_flagged(self, tmp_path, capsys):
        (tmp_path / "config").mkdir()
        (tmp_path / "config" / "location.json").write_text("{not json")
        assert _check_location(tmp_path) == YELLOW


class TestCheckConfig:
    def test_valid_config(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        config = {
            "timezone": "UTC",
            "models": {
                "main": {
                    "provider": "test", "model": "test-model",
                    "base_url": "http://localhost/v1",
                }
            },
        }
        (state_dir / "config.json").write_text(json.dumps(config))
        status, cfg = _check_config(state_dir)
        assert status == "ok"
        assert cfg is not None

    def test_missing_config(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        status, cfg = _check_config(state_dir)
        assert status == "!!"
        assert cfg is None

    def test_invalid_json(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "config.json").write_text("not json {{{")
        status, cfg = _check_config(state_dir)
        assert status == "!!"
        assert cfg is None
        assert "setup provider" not in capsys.readouterr().out

    def test_missing_models_suggests_setup_provider(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "config.json").write_text(json.dumps({"timezone": "UTC"}))
        status, cfg = _check_config(state_dir)
        assert status == "!!"
        assert cfg is None
        assert "Run: faff setup provider" in capsys.readouterr().out


class TestCheckContextWindow:
    """A slot on the 128000 default is a warning, not a fact."""

    def _state(self, tmp_path, main: dict):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "config.json").write_text(json.dumps({
            "timezone": "UTC", "models": {"main": main},
        }))
        return state_dir

    def _config(self, **fields) -> Config:
        return _make_config(models={"main": ModelConfig(
            provider="test", model="kimi-k3:cloud",
            base_url="http://localhost:11434/v1", api_key="", **fields,
        )})

    _raw = {
        "provider": "test", "model": "kimi-k3:cloud",
        "base_url": "http://localhost:11434/v1",
    }

    def test_unset_window_names_the_default_and_what_the_provider_reports(self, tmp_path, capsys):
        state_dir = self._state(tmp_path, self._raw)
        with patch("faffmonkey.cli.doctor.detect_context_window", return_value=1048576):
            status = _check_context_window(self._config(), state_dir)
        out = capsys.readouterr().out
        assert status == YELLOW
        assert "128000 default" in out
        assert "kimi-k3:cloud reports 1048576" in out
        assert "faff setup provider" in out

    def test_unset_window_warns_even_when_the_provider_is_silent(self, tmp_path, capsys):
        state_dir = self._state(tmp_path, self._raw)
        with patch("faffmonkey.cli.doctor.detect_context_window", return_value=None):
            status = _check_context_window(self._config(), state_dir)
        out = capsys.readouterr().out
        assert status == YELLOW
        assert "128000 default" in out
        assert "reports" not in out

    def test_configured_window_matching_the_provider_is_ok(self, tmp_path, capsys):
        state_dir = self._state(tmp_path, {**self._raw, "context_window": 1048576})
        with patch("faffmonkey.cli.doctor.detect_context_window", return_value=1048576):
            status = _check_context_window(self._config(context_window=1048576), state_dir)
        out = capsys.readouterr().out
        assert status == GREEN
        assert "1048576 tokens" in out
        assert "matches the provider" in out

    def test_configured_window_differing_from_the_provider_warns(self, tmp_path, capsys):
        state_dir = self._state(tmp_path, {**self._raw, "context_window": 128000})
        with patch("faffmonkey.cli.doctor.detect_context_window", return_value=1048576):
            status = _check_context_window(self._config(context_window=128000), state_dir)
        out = capsys.readouterr().out
        assert status == YELLOW
        assert "128000 configured" in out
        assert "reports 1048576" in out

    def test_configured_window_with_silent_provider_is_ok(self, tmp_path, capsys):
        state_dir = self._state(tmp_path, {**self._raw, "context_window": 32000})
        with patch("faffmonkey.cli.doctor.detect_context_window", return_value=None):
            status = _check_context_window(self._config(context_window=32000), state_dir)
        out = capsys.readouterr().out
        assert status == GREEN
        assert "32000 tokens" in out

    def test_checks_the_conversation_slot_not_main(self, tmp_path, capsys, monkeypatch):
        """Discovery probes the configured conversation model, including its endpoint and key."""
        from faffmonkey.config import load_config

        monkeypatch.setenv("DOCTOR_BIG_API_KEY", "test-big-key")
        state = tmp_path / "state"
        state.mkdir()
        (state / "config.json").write_text(json.dumps({
            "models": {
                "main": self._raw,
                "big": {
                    "provider": "alternate", "model": "big-model",
                    "base_url": "https://alternate.example/v1", "api_key_env": "DOCTOR_BIG_API_KEY",
                    "context_window": 1048576,
                },
            },
            "routing": {"conversation": "big"},
        }))
        config = load_config(state / "config.json")
        with patch("faffmonkey.cli.doctor.detect_context_window", return_value=1048576) as detect:
            status = _check_context_window(config, state)
        detect.assert_called_once_with("https://alternate.example/v1", "test-big-key", "big-model")
        assert status == GREEN
        assert "big: 1048576 tokens (big-model), matches the provider" in capsys.readouterr().out


class TestCheckExtensions:
    @pytest.fixture(autouse=True)
    def _contrib_root_is_tmp(self, tmp_path, monkeypatch):
        # classify_origin resolves contrib against the checkout; these
        # tests build their contrib under tmp_path.
        monkeypatch.setattr(
            "faffmonkey.cli.update._find_project_root", lambda: tmp_path
        )

    def test_no_extensions_dir(self, tmp_path, capsys):
        result = _check_extensions(tmp_path)
        assert result == "ok"

    def test_empty_extensions(self, tmp_path, capsys):
        (tmp_path / "extensions").mkdir()
        (tmp_path / "extensions" / ".origin.json").write_text("{}")
        result = _check_extensions(tmp_path)
        assert result == "ok"

    def test_extension_without_origin_is_yellow(self, tmp_path):
        """Extension files with no .origin.json return YELLOW, the status doctor prints for them."""
        ext_dir = tmp_path / "extensions"
        ext_dir.mkdir()
        (ext_dir / "custom.py").write_text("# custom extension\n")

        assert _check_extensions(tmp_path) == YELLOW

    def test_stale_extension(self, tmp_path, capsys):
        import hashlib
        ext_dir = tmp_path / "extensions"
        ext_dir.mkdir()
        contrib_dir = tmp_path / "contrib"
        contrib_dir.mkdir()

        original = b"# original version"
        install_hash = hashlib.sha256(original).hexdigest()[:12]
        (ext_dir / "channel_telegram.py").write_bytes(original)
        (contrib_dir / "channel_telegram.py").write_text("# updated version")
        (ext_dir / ".origin.json").write_text(json.dumps({
            "channel_telegram.py": {
                "source": "contrib/channel_telegram.py",
                "copied_at": "2026-01-01T00:00:00Z",
                "contrib_source_hash": install_hash,
            }
        }))

        result = _check_extensions(tmp_path)
        assert result == "--"
        assert "contrib version updated" in capsys.readouterr().out

    def test_up_to_date_extension(self, tmp_path, capsys):
        import hashlib
        ext_dir = tmp_path / "extensions"
        ext_dir.mkdir()
        contrib_dir = tmp_path / "contrib"
        contrib_dir.mkdir()

        content = b"# telegram channel"
        (contrib_dir / "channel_telegram.py").write_bytes(content)
        (ext_dir / "channel_telegram.py").write_bytes(content)
        h = hashlib.sha256(content).hexdigest()[:12]
        (ext_dir / ".origin.json").write_text(json.dumps({
            "channel_telegram.py": {
                "source": "contrib/channel_telegram.py",
                "copied_at": "2026-01-01T00:00:00Z",
                "contrib_source_hash": h,
            }
        }))

        result = _check_extensions(tmp_path)
        assert result == "ok"

    def test_source_traversal_rejected(self, tmp_path, capsys, monkeypatch):
        checkout = tmp_path / "checkout"
        (checkout / "contrib").mkdir(parents=True)
        (tmp_path / "outside.py").write_text("# outside canary")
        monkeypatch.setattr("faffmonkey.cli.update._find_project_root", lambda: checkout)
        ext_dir = tmp_path / "extensions"
        ext_dir.mkdir()
        (ext_dir / "evil.py").write_text("# evil")
        (ext_dir / ".origin.json").write_text(json.dumps({
            "evil.py": {
                "source": "../outside.py",
                "copied_at": "2026-01-01T00:00:00Z",
                "contrib_source_hash": "abcdef123456",
            }
        }))

        result = _check_extensions(tmp_path)
        assert result == "!!"
        out = capsys.readouterr().out
        assert "escapes contrib/" in out

    def test_tampered_extension(self, tmp_path, capsys):
        import hashlib
        ext_dir = tmp_path / "extensions"
        ext_dir.mkdir()
        contrib_dir = tmp_path / "contrib"
        contrib_dir.mkdir()

        original = b"# original"
        tampered = b"# tampered by attacker"
        install_hash = hashlib.sha256(original).hexdigest()[:12]

        (contrib_dir / "channel_telegram.py").write_bytes(original)
        (ext_dir / "channel_telegram.py").write_bytes(tampered)
        (ext_dir / ".origin.json").write_text(json.dumps({
            "channel_telegram.py": {
                "source": "contrib/channel_telegram.py",
                "copied_at": "2026-01-01T00:00:00Z",
                "contrib_source_hash": install_hash,
            }
        }))

        result = _check_extensions(tmp_path)
        assert result == "!!"
        out = capsys.readouterr().out
        assert "modified since install" in out

    def test_unverifiable_no_source(self, tmp_path, capsys):
        import hashlib
        ext_dir = tmp_path / "extensions"
        ext_dir.mkdir()

        content = b"# custom extension"
        (ext_dir / "custom_plugin.py").write_bytes(content)
        (ext_dir / ".origin.json").write_text(json.dumps({
            "custom_plugin.py": {
                "copied_at": "2026-01-01T00:00:00Z",
                "contrib_source_hash": hashlib.sha256(content).hexdigest()[:12],
            }
        }))

        result = _check_extensions(tmp_path)
        assert result == "--"
        out = capsys.readouterr().out
        assert "unverifiable" in out

    def test_absolute_source_unverifiable_by_filename(self, tmp_path, capsys):
        """Absolute provenance lists the filename under unverifiable extension integrity."""
        ext_dir = tmp_path / "extensions"
        ext_dir.mkdir()
        (ext_dir / "search_provider_brave.py").write_text("# extension")
        (ext_dir / ".origin.json").write_text(json.dumps({
            "search_provider_brave.py": {
                "source": "/opt/old/contrib/search_provider_brave.py",
                "contrib_source_hash": "abc",
            }
        }))

        result = _check_extensions(tmp_path)
        out = capsys.readouterr().out
        assert result == YELLOW
        assert [" ".join(line.split()) for line in out.splitlines()] == [
            "Extension integrity -- 1 extension(s) unverifiable",
            "search_provider_brave.py -- reinstall to enable verification",
        ]

    @pytest.mark.parametrize("source", [
        "/opt/old/contrib/search_provider_brave.py",
        "contrib/search_provider_brave.py",
    ])
    def test_absent_extension_not_reported(self, tmp_path, capsys, source):
        """Absolute and valid relative provenance do not report absent extensions."""
        ext_dir = tmp_path / "extensions"
        ext_dir.mkdir()
        contrib_dir = tmp_path / "contrib"
        contrib_dir.mkdir()
        (contrib_dir / "search_provider_brave.py").write_text("# extension")
        (ext_dir / ".origin.json").write_text(json.dumps({
            "search_provider_brave.py": {
                "source": source,
                "contrib_source_hash": "abc",
            }
        }))

        result = _check_extensions(tmp_path)
        out = capsys.readouterr().out
        assert result == GREEN
        assert "search_provider_brave.py" not in out
        assert "Extension integrity" not in out
        assert "unverifiable" not in out

    def test_old_contrib_hash_entry_unverifiable(self, tmp_path, capsys):
        import hashlib
        ext_dir = tmp_path / "extensions"
        ext_dir.mkdir()
        contrib_dir = tmp_path / "contrib"
        contrib_dir.mkdir()

        content = b"# telegram channel"
        (contrib_dir / "channel_telegram.py").write_bytes(content)
        (ext_dir / "channel_telegram.py").write_bytes(content)
        h = hashlib.sha256(content).hexdigest()[:12]
        (ext_dir / ".origin.json").write_text(json.dumps({
            "channel_telegram.py": {
                "source": "contrib/channel_telegram.py",
                "copied_at": "2026-01-01T00:00:00Z",
                "contrib_hash": h,
            }
        }))

        result = _check_extensions(tmp_path)
        assert result == "--"
        out = capsys.readouterr().out
        assert "unverifiable" in out


class TestCheckBootstrapFiles:
    def test_all_present(self, tmp_path, capsys):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        for name in ["SOUL.md", "IDENTITY.md", "USER.md", "AGENTS.md"]:
            (workspace / name).write_text("# " + name + "\nSome real content here.")
        result = _check_bootstrap_files(workspace)
        assert result == "ok"

    def test_missing_file(self, tmp_path, capsys):
        """A missing identity file warns even when other files are present."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        for name in ["SOUL.md", "IDENTITY.md", "USER.md", "AGENTS.md"]:
            (workspace / name).write_text("Useful content.")
        (workspace / "SOUL.md").unlink()
        assert _check_bootstrap_files(workspace) == YELLOW
        lines = [" ".join(line.split()) for line in capsys.readouterr().out.splitlines()]
        assert "SOUL.md -- Missing" in lines
        assert sum("Missing" in line for line in lines) == 1

    def test_empty_file(self, tmp_path, capsys):
        """Whitespace-only identity files warn without hiding healthy neighbours."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        for name in ["SOUL.md", "IDENTITY.md", "USER.md", "AGENTS.md"]:
            (workspace / name).write_text("Useful content.")
        (workspace / "IDENTITY.md").write_text(" \n\t")
        assert _check_bootstrap_files(workspace) == YELLOW
        lines = [" ".join(line.split()) for line in capsys.readouterr().out.splitlines()]
        assert "IDENTITY.md -- Empty" in lines
        assert sum("Empty" in line for line in lines) == 1


class TestCheckDatabase:
    def test_no_database(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        result = _check_database(state_dir)
        assert result == "--"

    def test_valid_database(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        db_path = state_dir / "sessions.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
        conn.execute("INSERT INTO schema_version (version) VALUES (?)", (SCHEMA_VERSION,))
        conn.commit()
        conn.close()
        result = _check_database(state_dir)
        assert result == "ok"

    def test_outdated_schema(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        db_path = state_dir / "sessions.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
        conn.execute("INSERT INTO schema_version (version) VALUES (?)", (0,))
        conn.commit()
        conn.close()
        result = _check_database(state_dir)
        assert result == "--"
        assert "expected" in capsys.readouterr().out


class TestCheckHeartbeat:
    def _workspace(self, tmp_path, jobs):
        workspace = tmp_path / "workspace"
        (workspace / "config").mkdir(parents=True)
        (workspace / "config" / "jobs.json").write_text(json.dumps(jobs))
        return workspace

    def test_enabled_with_a_job_reports_the_real_schedule(self, tmp_path, capsys):
        ws = self._workspace(tmp_path, [
            {"id": "disabled", "schedule": "*/5 * * * *", "context": "heartbeat", "prompt": "Check the triggers.", "enabled": False},
            {"id": "hb", "schedule": "0 * * * *", "context": "heartbeat", "prompt": "Check the triggers."},
        ])
        assert _check_heartbeat(ws) == "ok"
        out = capsys.readouterr().out
        assert "0 * * * *" in out
        assert "*/5" not in out

    def test_enabled_with_no_job_is_not_ok(self, tmp_path, capsys):
        ws = self._workspace(tmp_path, [])
        assert _check_heartbeat(ws) == "--"
        assert "No heartbeat job" in capsys.readouterr().out

    def test_enabled_with_only_disabled_jobs_is_not_ok(self, tmp_path, capsys):
        ws = self._workspace(tmp_path, [
            {"id": "hb", "schedule": "0 * * * *", "context": "heartbeat", "prompt": "Check the triggers.", "enabled": False},
        ])
        assert _check_heartbeat(ws) == "--"
        assert "Every heartbeat job is disabled" in capsys.readouterr().out


class TestCheckSkills:
    def test_no_skills_dir(self, tmp_path, capsys):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        result = _check_skills(workspace)
        assert result == "--"

    def test_skills_with_skill_md(self, tmp_path, capsys):
        workspace = tmp_path / "workspace"
        skills_dir = workspace / "skills" / "test-skill"
        skills_dir.mkdir(parents=True)
        (skills_dir / "SKILL.md").write_text("---\nname: test\n---\nA test skill.")
        (workspace / "skills-data").mkdir()
        result = _check_skills(workspace)
        assert result == "ok"


class TestRunDoctor:
    def test_live_channel_failure_is_red(self, tmp_path, capsys):
        """Down channels are red; starting channels and stale state use the module check."""
        state = tmp_path / "state"
        state.mkdir()
        (tmp_path / "workspace").mkdir()
        module = "faffmonkey.seams.channel_noop.NoopChannel"
        (state / "config.json").write_text(json.dumps({
            "timezone": "Asia/Ho_Chi_Minh",
            "models": {"main": {
                "provider": "test", "model": "test-model", "base_url": "http://localhost:11434/v1",
            }},
            "channels": {"telegram": {"enabled": True, "module": module}},
        }))
        live_state = {
            "run_id": "active", "channels": {
                "telegram": {"state": "starting", "since": "", "error": ""},
                "cli": {"state": "starting", "since": "", "error": ""},
            },
        }
        (state / "run-channels.json").write_text(json.dumps(live_state))
        with (
            patch("faffmonkey.runtime.scheduler.provider_preflight", return_value=True),
            patch("faffmonkey.cli.doctor.detect_context_window", return_value=None),
        ):
            with (state / "run.lock").open("w+") as lock:
                lock.write("active")
                lock.flush()
                fcntl.flock(lock, fcntl.LOCK_EX)
                assert run_doctor(tmp_path) == 0
                assert f"telegram               ok  {module} -- loaded" in capsys.readouterr().out
                live_state["channels"]["telegram"] = {
                    "state": "down", "since": "2026-12-01T21:01:10Z",
                    "error": "network sk-aaaaaaaaaaaaaaaaaaaaaaaaaaa",
                }
                (state / "run-channels.json").write_text(json.dumps(live_state))
                assert run_doctor(tmp_path) == 1
                out = capsys.readouterr().out
                assert (
                    "telegram               !!  down since 2026-12-02 04:01:10,"
                    " retrying: network [REDACTED]"
                ) in out
                assert "docker compose logs --tail=30 faffmonkey" in out
            assert run_doctor(tmp_path) == 0
        out = capsys.readouterr().out
        assert f"telegram               ok  {module} -- loaded" in out
        assert "retrying" not in out

    def test_cli_is_checked_without_channel_configuration(self, tmp_path, capsys):
        """The setup-free CLI channel is listed and a live failure makes doctor red."""
        state = tmp_path / "state"
        state.mkdir()
        (tmp_path / "workspace").mkdir()
        (state / "config.json").write_text(json.dumps({
            "models": {"main": {
                "provider": "test", "model": "test-model", "base_url": "http://localhost:11434/v1",
            }},
        }))
        (state / "run-channels.json").write_text(json.dumps({
            "run_id": "active", "channels": {"cli": {
                "state": "down", "since": "2026-12-01T21:01:10Z", "error": "listener failed",
            }},
        }))
        with (
            patch("faffmonkey.runtime.scheduler.provider_preflight", return_value=True),
            patch("faffmonkey.cli.doctor.detect_context_window", return_value=None),
        ):
            with (state / "run.lock").open("w+") as lock:
                lock.write("active")
                lock.flush()
                fcntl.flock(lock, fcntl.LOCK_EX)
                assert run_doctor(tmp_path) == 1
                rows = [line.split() for line in capsys.readouterr().out.splitlines() if line.lstrip().startswith("cli ")]
                assert len(rows) == 1
                assert rows[0][1:3] == ["!!", "down"]
                assert "listener failed" in " ".join(rows[0])
            assert run_doctor(tmp_path) == 0
            rows = [line.split() for line in capsys.readouterr().out.splitlines() if line.lstrip().startswith("cli ")]
            assert len(rows) == 1
            assert rows[0][1] == "ok"

    def test_fresh_install_no_state(self, tmp_path, capsys):
        exit_code = run_doctor(tmp_path)
        assert exit_code == 1
        out = capsys.readouterr().out
        assert "faff init" in out

    def test_fresh_init_suggests_setup_provider(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (tmp_path / "workspace").mkdir()
        (state_dir / "config.json").write_text(json.dumps({"timezone": "UTC"}))
        exit_code = run_doctor(tmp_path)
        assert exit_code == 1
        out = capsys.readouterr().out
        assert "No LLM provider configured. Run: faff setup provider" in out
        assert "run: faff init" not in out.casefold()

    def test_configured_system(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        (workspace / "SOUL.md").write_text("# Soul\nYou are helpful.")
        (workspace / "IDENTITY.md").write_text("# Identity\nFaffmonkey.")
        (workspace / "USER.md").write_text("# User\nAlex.")
        (workspace / "AGENTS.md").write_text("# Agents\nNone.")

        config = {
            "timezone": "UTC",
            "models": {
                "main": {
                    "provider": "test", "model": "test-model",
                    "base_url": "http://localhost:11434/v1",
                }
            },
        }
        (state_dir / "config.json").write_text(json.dumps(config))

        with patch(
            "faffmonkey.runtime.scheduler.provider_preflight", return_value=True
        ), patch(
            "faffmonkey.cli.doctor.detect_context_window", return_value=None
        ):
            exit_code = run_doctor(tmp_path)

        out = capsys.readouterr().out
        assert "Ready to run" in out
        assert exit_code == 0

    def test_rejects_bad_base_url_scheme(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        workspace = tmp_path / "workspace"
        workspace.mkdir()

        config = {
            "timezone": "UTC",
            "models": {
                "main": {
                    "provider": "test", "model": "test-model",
                    "base_url": "http://evil.example.com/v1",
                }
            },
        }
        (state_dir / "config.json").write_text(json.dumps(config))

        exit_code = run_doctor(tmp_path)

        out = capsys.readouterr().out
        assert "only allowed for localhost" in out
        assert exit_code == 1

    def test_origin_json_nonexistent_source_rejected(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        extensions = tmp_path / "extensions"
        extensions.mkdir()
        contrib = tmp_path / "contrib"
        contrib.mkdir()

        ext_file = extensions / "search_provider_brave.py"
        ext_file.write_text("# extension")

        (extensions / ".origin.json").write_text(json.dumps({
            "search_provider_brave.py": {
                "source": "contrib/nonexistent.py",
                "copied_at": "2026-01-01T00:00:00Z",
                "contrib_hash": "abc123",
            }
        }))

        config = {
            "timezone": "UTC",
            "models": {
                "main": {
                    "provider": "test", "model": "test-model",
                    "base_url": "http://localhost:11434/v1",
                }
            },
        }
        (state_dir / "config.json").write_text(json.dumps(config))

        with patch(
            "faffmonkey.runtime.scheduler.provider_preflight", return_value=True
        ), patch(
            "faffmonkey.cli.doctor.detect_context_window", return_value=None
        ):
            exit_code = run_doctor(tmp_path)
        out = capsys.readouterr().out
        assert "does not exist" in out
        assert exit_code == 1

    def test_rejects_ftp_base_url(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        workspace = tmp_path / "workspace"
        workspace.mkdir()

        config = {
            "timezone": "UTC",
            "models": {
                "main": {
                    "provider": "test", "model": "test-model",
                    "base_url": "ftp://evil.example.com/v1",
                }
            },
        }
        (state_dir / "config.json").write_text(json.dumps(config))

        exit_code = run_doctor(tmp_path)

        out = capsys.readouterr().out
        assert "https" in out
        assert exit_code == 1


class TestCheckCommands:
    def _base(self, tmp_path):
        state = tmp_path / "state"
        state.mkdir()
        return state, tmp_path

    def test_missing_file_is_green(self, tmp_path, capsys):
        from faffmonkey.cli.doctor import _check_commands, GREEN
        state, base = self._base(tmp_path)
        assert _check_commands(state, base) == GREEN
        assert "optional" in capsys.readouterr().out

    def test_invalid_json_is_red(self, tmp_path, capsys):
        from faffmonkey.cli.doctor import _check_commands, RED
        state, base = self._base(tmp_path)
        (state / "commands.json").write_text("not json")
        assert _check_commands(state, base) == RED

    def test_non_object_is_red(self, tmp_path, capsys):
        from faffmonkey.cli.doctor import _check_commands, RED
        state, base = self._base(tmp_path)
        (state / "commands.json").write_text('["x"]')
        assert _check_commands(state, base) == RED

    def test_reserved_key_is_yellow(self, tmp_path, capsys):
        from faffmonkey.cli.doctor import _check_commands, YELLOW
        state, base = self._base(tmp_path)
        (state / "commands.json").write_text('{"PATH": "/evil"}')
        assert _check_commands(state, base) == YELLOW


class TestDoctorRepairsSchemaVersion:
    """An interrupted first run leaves the table with no row; doctor repairs it."""

    def test_missing_version_row_is_restored(self, tmp_path):
        import sqlite3
        from faffmonkey.cli.doctor import _check_database, YELLOW
        from faffmonkey.runtime.session import SCHEMA_VERSION, SessionStore

        state_dir = tmp_path / "state"
        state_dir.mkdir()
        store = SessionStore(state_dir / "sessions.db")
        store.close()

        conn = sqlite3.connect(str(state_dir / "sessions.db"))
        conn.execute("DELETE FROM schema_version")
        conn.commit()
        conn.close()

        assert _check_database(state_dir) == YELLOW

        conn = sqlite3.connect(str(state_dir / "sessions.db"))
        row = conn.execute("SELECT version FROM schema_version").fetchone()
        conn.close()
        assert row[0] == SCHEMA_VERSION


class TestDoctorChecksJobs:
    """Doctor must not say "ready to run" with every job rejected."""

    def _workspace(self, tmp_path, text):
        workspace = tmp_path / "workspace"
        (workspace / "config").mkdir(parents=True)
        (workspace / "config" / "jobs.json").write_text(text)
        return workspace

    def test_unparseable_jobs_file_is_red(self, tmp_path, capsys):
        from faffmonkey.cli.doctor import _check_jobs, RED
        ws = self._workspace(tmp_path, "{not json")
        assert _check_jobs(ws) == RED
        assert "unreadable" in capsys.readouterr().out

    def test_rejected_entries_are_red(self, tmp_path, capsys):
        from faffmonkey.cli.doctor import _check_jobs, RED
        ws = self._workspace(tmp_path, json.dumps([
            {"id": "good", "schedule": "0 7 * * *", "prompt": "hi"},
            {"id": "bad hour", "schedule": "0 25 * * *", "prompt": "hi"},
        ]))
        assert _check_jobs(ws) == RED
        assert "1 of 2 job(s) rejected, 1 will run" in capsys.readouterr().out

    def test_valid_jobs_are_green(self, tmp_path, capsys):
        from faffmonkey.cli.doctor import _check_jobs, GREEN
        ws = self._workspace(tmp_path, json.dumps([
            {"id": "good", "schedule": "0 7 * * *", "prompt": "hi"},
        ]))
        assert _check_jobs(ws) == GREEN
        assert "1 job(s) valid" in capsys.readouterr().out


class TestCommandPathsAreWorkspaceRelative:
    """Commands run with cwd=workspace, so doctor must resolve their script
    paths there, not against the data root."""

    def test_workspace_relative_script_is_found(self, tmp_path, capsys):
        from faffmonkey.cli.doctor import _check_commands, GREEN

        state_dir = tmp_path / "state"
        state_dir.mkdir()
        scripts = tmp_path / "workspace" / "skills" / "venice-ai-media" / "scripts"
        scripts.mkdir(parents=True)
        (scripts / "venice-image.py").write_text("# script")
        (state_dir / "commands.json").write_text(json.dumps({
            "IMAGE_GEN_CMD": "python3 skills/venice-ai-media/scripts/venice-image.py",
        }))

        result = _check_commands(state_dir, tmp_path)
        assert result == GREEN
        assert "ok" in capsys.readouterr().out

    def test_genuinely_missing_script_still_flagged(self, tmp_path, capsys):
        from faffmonkey.cli.doctor import _check_commands, YELLOW

        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (tmp_path / "workspace").mkdir()
        (state_dir / "commands.json").write_text(json.dumps({
            "IMAGE_GEN_CMD": "python3 skills/nope/scripts/gone.py",
        }))

        result = _check_commands(state_dir, tmp_path)
        assert result == YELLOW
        assert "script not found" in capsys.readouterr().out


class TestCheckHeartbeatSession:
    """A heartbeat job not on session "agent" is flagged, because it runs
    as a completion with no tools."""

    def test_isolated_heartbeat_job_is_flagged(self, tmp_path, capsys):
        workspace = tmp_path / "workspace"
        (workspace / "config").mkdir(parents=True)
        (workspace / "config" / "jobs.json").write_text(json.dumps([
            {"id": "heartbeat", "schedule": "0 * * * *", "context": "heartbeat",
             "session": "isolated", "prompt": "check"},
        ]))

        assert _check_heartbeat(workspace) == "--"

        out = capsys.readouterr().out
        assert "agent turn" in out and "faff update" in out
