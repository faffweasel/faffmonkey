import importlib.util
import json
import logging
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from faffmonkey.config import HeartbeatConfig, ModelConfig
from faffmonkey.runtime.scheduler import (
    CronJob,
    Scheduler,
    _heartbeat_skip_reason,
    _load_triggers,
    _run_heartbeat,
    recent_cron_runs,
)
from faffmonkey.runtime.rollover import Chunk, settle_chunk
from faffmonkey.types import CompletionResponse, ProviderUnavailableError, ToolCall
from tests.fakes import FakeChannel
from tests.faux_provider import FauxProvider, faux_response
from tests.helpers import make_config


def _load_script(name: str):
    spec = importlib.util.spec_from_file_location(
        name.removesuffix(".py"),
        Path(__file__).resolve().parent.parent
        / "templates" / "workspace" / "skills" / "heartbeat" / "scripts" / name,
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


watchdog = _load_script("run.py")


_make_config = partial(make_config, defaults={
    "models": {"main": ModelConfig("test", "test-model", "http://localhost:11434/v1", "")},
    "routing": {"conversation": "main", "cron_default": "main"},
    "heartbeat": HeartbeatConfig(active_hours=(0, 24)),
})


# -- watchdog checks --

class TestWatchdogConfig:
    def test_default_config(self, tmp_path):
        config = watchdog.load_config(tmp_path)
        assert config == {"morning_deadline_hour": 8}

    def test_custom_config(self, tmp_path):
        (tmp_path / "config.json").write_text(json.dumps({
            "morning_deadline_hour": 10,
        }))
        config = watchdog.load_config(tmp_path)
        assert config == {"morning_deadline_hour": 10}

    def test_invalid_json_uses_defaults(self, tmp_path):
        (tmp_path / "config.json").write_text("not json")
        config = watchdog.load_config(tmp_path)
        assert config == {"morning_deadline_hour": 8}


class TestWatchdogMorningStamp:
    @pytest.mark.parametrize("hour, expected", [
        pytest.param(7, [], id="before-deadline"),
        pytest.param(8, ["no morning routine stamp after 08:00"], id="at-deadline"),
    ])
    def test_deadline(self, tmp_path, hour, expected):
        tz = ZoneInfo("UTC")
        with patch.object(watchdog, "datetime") as clock:
            clock.now.return_value = datetime(2026, 11, 6, hour, tzinfo=tz)
            assert watchdog.check_morning_stamp(tmp_path, tz, deadline_hour=8) == expected

    def test_no_flag_when_stamp_present(self, tmp_path):
        tz = ZoneInfo("Pacific/Kiritimati")
        stamp_dir = tmp_path / "skills-data" / "morning-routine"
        stamp_dir.mkdir(parents=True)
        (stamp_dir / "stamp.json").write_text(json.dumps({"date": "2026-11-07", "at": "07:05"}))
        instant = datetime(2026, 11, 6, 19, tzinfo=timezone.utc)
        with patch.object(watchdog, "datetime") as clock:
            clock.now.side_effect = lambda zone: instant.astimezone(zone)
            assert watchdog.check_morning_stamp(tmp_path, tz, deadline_hour=8) == []

    def test_flags_yesterday_stamp(self, tmp_path):
        tz = ZoneInfo("UTC")
        stamp_dir = tmp_path / "skills-data" / "morning-routine"
        stamp_dir.mkdir(parents=True)
        (stamp_dir / "stamp.json").write_text(json.dumps({"date": "2026-11-05", "at": "07:05"}))
        memory_dir = tmp_path / "memory" / "daily"
        memory_dir.mkdir(parents=True)
        (memory_dir / "2026-11-06.md").write_text("Morning message sent 07:05\n")
        with patch.object(watchdog, "datetime") as clock:
            clock.now.return_value = datetime(2026, 11, 6, 9, tzinfo=tz)
            assert watchdog.check_morning_stamp(tmp_path, tz, deadline_hour=8) == [
                "no morning routine stamp after 08:00",
            ]

    @pytest.mark.parametrize("content", ["not json", "[]", "null", '"text"', "{}", '{"date": 42}'],
                             ids=["invalid-json", "list", "null", "string", "missing-date", "nonstring-date"])
    def test_flags_malformed_stamp(self, tmp_path, content):
        stamp_dir = tmp_path / "skills-data" / "morning-routine"
        stamp_dir.mkdir(parents=True)
        (stamp_dir / "stamp.json").write_text(content)
        memory_dir = tmp_path / "memory" / "daily"
        memory_dir.mkdir(parents=True)
        today = datetime.now(ZoneInfo("UTC")).date().isoformat()
        (memory_dir / f"{today}.md").write_text("Morning message sent 07:05\n")
        triggers = watchdog.check_morning_stamp(tmp_path, ZoneInfo("UTC"), deadline_hour=0)
        assert triggers == ["no morning routine stamp after 00:00"]

    def test_flags_unreadable_stamp(self, tmp_path):
        (tmp_path / "skills-data" / "morning-routine" / "stamp.json").mkdir(parents=True)
        memory_dir = tmp_path / "memory" / "daily"
        memory_dir.mkdir(parents=True)
        today = datetime.now(ZoneInfo("UTC")).date().isoformat()
        (memory_dir / f"{today}.md").write_text("Morning message sent 07:05\n")
        triggers = watchdog.check_morning_stamp(tmp_path, ZoneInfo("UTC"), deadline_hour=0)
        assert triggers == ["no morning routine stamp after 00:00"]


class TestWatchdogRunFull:
    def test_writes_clean_triggers(self, tmp_path):
        tz = ZoneInfo("UTC")
        fixed_time = datetime(2025, 6, 15, 6, 0, 0, tzinfo=tz)
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        skill_data = tmp_path / "skill_data"

        with patch.object(watchdog, "datetime") as mock_dt:
            mock_dt.now.return_value = fixed_time
            result = watchdog.run_watchdog(workspace, skill_data, tz)
        assert result == {
            "checked_at": fixed_time.isoformat(), "status": "clean",
            "triggers": [], "files": [], "readings": [],
        }
        assert json.loads((skill_data / "triggers.json").read_text()) == result

    def test_morning_missed_is_raised_once_a_day(self, tmp_path):
        """A missed morning stays pending until consumed, then alerts again the next day."""
        tz = ZoneInfo("UTC")
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        skill_data = tmp_path / "skill_data"
        trigger_path = skill_data / "triggers.d" / "morning_missed.json"
        alert = ["morning_missed (alert): no morning routine stamp after 08:00"]
        files = ["morning_missed.json"]

        with patch.object(watchdog, "datetime") as clock:
            clock.now.return_value = datetime(2026, 11, 6, 9, tzinfo=tz)
            first = watchdog.run_watchdog(workspace, skill_data, tz)
            assert (first["status"], first["triggers"], first["files"]) == ("attention", alert, files)
            trigger = trigger_path.read_text()

            clock.now.return_value = datetime(2026, 11, 6, 10, tzinfo=tz)
            second = watchdog.run_watchdog(workspace, skill_data, tz)
            assert (second["status"], second["triggers"], second["files"]) == ("attention", alert, files)
            assert trigger_path.read_text() == trigger

            trigger_path.unlink()
            consumed = watchdog.run_watchdog(workspace, skill_data, tz)
            assert (consumed["status"], consumed["triggers"], consumed["files"]) == ("clean", [], [])

            clock.now.return_value = datetime(2026, 11, 7, 9, tzinfo=tz)
            next_day = watchdog.run_watchdog(workspace, skill_data, tz)
            assert (next_day["status"], next_day["triggers"], next_day["files"]) == ("attention", alert, files)


class TestWatchdogTray:
    """Sensors talk to the heartbeat by dropping files. The watchdog turns
    them into prompt lines and names them, so the wake can remove exactly
    what it saw."""

    def test_collects_cron_job_health_trigger(self, tmp_path):
        """Scheduler alerts use the watchdog's wire format without translation."""
        from faffmonkey.runtime.scheduler import _consume_triggers, _snapshot_triggers, write_trigger

        text = "morning failed 3 runs in a row: preflight failed"
        skill_data = tmp_path / "skills-data/heartbeat"
        for job_id in ("morning", "a" * 63):
            name = f"job-{job_id}"
            write_trigger(tmp_path, name, "cron", text)
            path = skill_data / "triggers.d" / f"{name}.json"
            flag = json.loads(path.read_text())
            assert set(flag) == {"at", "source", "kind", "text"}
            assert datetime.fromisoformat(flag["at"]).utcoffset() == timedelta(0)
            lines, files = watchdog.collect_triggers(skill_data)
            assert (lines, files) == ([f"cron (alert): {text}"], [f"{name}.json"])
            _consume_triggers(tmp_path, _snapshot_triggers(tmp_path, files))
            assert not path.exists()

    def test_collects_rollover_memory_flag(self, tmp_path):
        """Rollover alerts use the watchdog's wire format without translation."""
        chunk = Chunk("2026-10-19", "A conversation to record.", "cursor")
        provider = FauxProvider([faux_response(text="ROLLOVER_DONE")] * 2)
        assert settle_chunk(
            chunk, tmp_path, lambda _: provider,
            _make_config(routing={"conversation": "main", "memory": "main"}), tmp_path / "backup",
            tmp_path / "state",
        ) is None
        provider.assert_exhausted()
        skill_data = tmp_path / "skills-data/heartbeat"
        flag = json.loads((skill_data / "triggers.d/memory-log.json").read_text())
        assert watchdog.collect_triggers(skill_data) == (
            [f"memory (alert): {flag['text']}"], ["memory-log.json"],
        )

    def test_collects_triggers_and_names_their_files(self, tmp_path):
        tray = tmp_path / "triggers.d"
        tray.mkdir()
        (tray / "aqi-high.json").write_text(json.dumps(
            {"source": "aqi", "kind": "alert", "text": "AQI 192, above your 180 threshold"},
        ))
        (tray / "poke-1.json").write_text(json.dumps({"text": "look around"}))

        lines, files = watchdog.collect_triggers(tmp_path)

        assert lines == [
            "aqi (alert): AQI 192, above your 180 threshold",
            "poke-1 (alert): look around",
        ]
        assert files == ["aqi-high.json", "poke-1.json"]

    def test_bad_files_are_reported_and_skipped(self, tmp_path, capsys):
        tray = tmp_path / "triggers.d"
        tray.mkdir()
        (tray / "broken.json").write_text("{not json")
        (tray / "empty.json").write_text(json.dumps({"source": "x"}))
        (tray / "notes.txt").write_text("ignored")

        lines, files = watchdog.collect_triggers(tmp_path)

        assert lines == [] and files == []
        err = capsys.readouterr().err
        assert "broken.json" in err and "empty.json" in err

    @pytest.mark.parametrize("kind", [["alert"], {"kind": "alert"}], ids=["list", "object"])
    def test_nonstring_kind_defaults_to_alert_without_losing_triggers(self, tmp_path, kind):
        """A nonstring kind defaults to alert and leaves neighbouring triggers collectable."""
        tray = tmp_path / "triggers.d"
        tray.mkdir()
        (tray / "bad-kind.json").write_text(json.dumps({"kind": kind, "text": "check this"}))
        (tray / "valid.json").write_text(json.dumps({"kind": "occasion", "text": "look around"}))

        lines, files = watchdog.collect_triggers(tmp_path)

        assert lines == ["bad-kind (alert): check this", "valid (occasion): look around"]
        assert files == ["bad-kind.json", "valid.json"]

    def test_tray_trigger_makes_the_run_attention_with_files(self, tmp_path):
        tz = ZoneInfo("UTC")
        now = datetime(2026, 11, 6, 6, tzinfo=tz)
        workspace = tmp_path / "workspace"
        readings = workspace / "readings"
        readings.mkdir(parents=True)
        (readings / "weather.jsonl").write_text(json.dumps({
            "at": "2026-11-06T05:55:00+00:00", "summary": "Rain soon",
        }) + "\n")
        skill_data = tmp_path / "skill_data"
        tray = skill_data / "triggers.d"
        tray.mkdir(parents=True)
        (tray / "weather-rain.json").write_text(json.dumps(
            {"source": "weather", "kind": "alert", "text": "rain within 2h"},
        ))

        with patch.object(watchdog, "datetime", wraps=datetime) as clock:
            clock.now.return_value = now
            result = watchdog.run_watchdog(workspace, skill_data, tz)

        assert result == {
            "checked_at": now.isoformat(), "status": "attention",
            "triggers": ["weather (alert): rain within 2h"],
            "files": ["weather-rain.json"], "readings": ["weather (5m ago): Rain soon"],
        }
        assert json.loads((skill_data / "triggers.json").read_text()) == result
        assert (tray / "weather-rain.json").exists()


class TestWatchdogReadings:
    def test_last_line_of_each_reading_with_its_age(self, tmp_path):
        tz = ZoneInfo("UTC")
        now = datetime(2026, 8, 29, 15, 10, tzinfo=tz)
        readings = tmp_path / "readings"
        readings.mkdir()
        (readings / "aqi.jsonl").write_text(
            json.dumps({"at": "2026-08-29T14:00:00+00:00", "summary": "AQI 150"}) + "\n"
            + json.dumps({"at": "2026-08-29T15:00:00+00:00", "summary": "AQI 192 at Hoan Kiem"}) + "\n"
        )
        (readings / "weather.jsonl").write_text(
            json.dumps({"at": "2026-08-27T15:00:00+00:00", "summary": "35C, humid"}) + "\n"
        )

        assert watchdog.collect_readings(tmp_path, now) == [
            "aqi (10m ago): AQI 192 at Hoan Kiem",
            "weather (2d ago): 35C, humid",
        ]

    def test_unreadable_or_summaryless_readings_are_skipped(self, tmp_path, capsys):
        tz = ZoneInfo("UTC")
        readings = tmp_path / "readings"
        readings.mkdir()
        (readings / "broken.jsonl").write_text("{not json\n")
        (readings / "bare.jsonl").write_text(json.dumps({"at": "2026-08-29T15:00:00+00:00"}) + "\n")

        assert watchdog.collect_readings(tmp_path, datetime.now(tz)) == []
        assert "broken.jsonl" in capsys.readouterr().err


class TestPoke:
    @pytest.mark.parametrize("words, text", [
        pytest.param(["Check", "the", "afternoon."], "Check the afternoon.", id="custom-text"),
        pytest.param([], "Look around: is anything worth telling the user?", id="default-text"),
    ])
    def test_writes_an_occasion_trigger(self, tmp_path, monkeypatch, capsys, words, text):
        poke = _load_script("poke.py")
        monkeypatch.setenv("SKILL_DATA", str(tmp_path))
        monkeypatch.setenv("TZ", "UTC")
        monkeypatch.setattr("sys.argv", ["poke.py", *words])

        poke.main()

        files = list((tmp_path / "triggers.d").glob("poke-*.json"))
        assert len(files) == 1
        item = json.loads(files[0].read_text())
        assert item["kind"] == "occasion" and item["source"] == "poke"
        assert item["text"] == text
        assert "trigger written" in capsys.readouterr().out

    def test_two_pokes_in_the_same_second_preserve_both_texts(self, tmp_path, monkeypatch):
        """Each poke keeps its own trigger when calls share a timestamp."""
        poke = _load_script("poke.py")
        monkeypatch.setenv("SKILL_DATA", str(tmp_path))
        monkeypatch.setenv("TZ", "UTC")
        with patch.object(poke, "datetime") as clock:
            clock.now.return_value = datetime(2026, 11, 6, 9, tzinfo=timezone.utc)
            monkeypatch.setattr("sys.argv", ["poke.py", "A"])
            poke.main()
            monkeypatch.setattr("sys.argv", ["poke.py", "B"])
            poke.main()

        files = list((tmp_path / "triggers.d").glob("*.json"))
        assert sorted(json.loads(path.read_text())["text"] for path in files) == ["A", "B"]


class TestLoadTriggers:
    def test_returns_none_when_missing(self, tmp_path):
        assert _load_triggers(tmp_path) is None

    def test_returns_none_on_bad_json(self, tmp_path):
        triggers_dir = tmp_path / "skills-data" / "heartbeat"
        triggers_dir.mkdir(parents=True)
        (triggers_dir / "triggers.json").write_text("not json")
        assert _load_triggers(tmp_path) is None


# -- heartbeat scheduler context --

def _fake_watchdog(triggers, files=(), readings=()):
    """A stand-in for the heartbeat skill's run action: writes triggers.json
    the way the real watchdog does, without a skill install in tmp_path."""
    def invoke(ws, name, action, **kwargs):
        path = ws / "skills-data" / "heartbeat" / "triggers.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "status": "attention" if triggers else "clean",
            "triggers": list(triggers),
            "files": list(files),
            "readings": list(readings),
        }))
        return ("ok", [], False)
    return invoke


def _scheduler(tmp_path, answer="noted"):
    config = _make_config(tool_permissions={"file_read": "always"})
    workspace = tmp_path / "workspace"
    (workspace / "config").mkdir(parents=True)
    (workspace / "SOUL.md").write_text("You are a test agent.")
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    provider = FauxProvider([faux_response(text=answer)])
    scheduler = Scheduler(
        config=config, workspace=workspace, state_dir=state_dir,
        resolve_provider=lambda _: provider,
        channels={"telegram": FakeChannel()},
    )
    return scheduler, provider, workspace


def _job(**overrides):
    fields = dict(
        id="heartbeat", schedule="*/5 * * * *", prompt=None, context="heartbeat",
        session="agent", deliver_mode="announce", deliver_channel="telegram",
    )
    fields.update(overrides)
    return CronJob(**fields)


def _run(scheduler, job, watchdog_fn):
    with (
        patch("faffmonkey.runtime.skills.invoke", side_effect=watchdog_fn),
        patch("faffmonkey.runtime.scheduler.provider_preflight", return_value=True),
    ):
        return scheduler.run_job(job)


class TestHeartbeatTick:
    """The watchdog decides whether to wake; a completed wake consumes only its triggers."""

    def test_without_fallback_preflight_failure_skips_the_wake(self, tmp_path):
        scheduler, provider, _ = _scheduler(tmp_path)
        with (
            patch("faffmonkey.runtime.skills.invoke", side_effect=_fake_watchdog(["Check the alert"])),
            patch("faffmonkey.runtime.scheduler.provider_preflight", return_value=False) as probe,
        ):
            result = scheduler.run_job(_job())

        probe.assert_called_once_with("http://localhost:11434/v1")
        assert (result.status, result.error) == ("skipped", "preflight failed")
        assert provider.calls == []
        assert scheduler.channels["telegram"].sent == []
        logged, = recent_cron_runs(scheduler.state_dir)
        assert (logged.status, logged.error) == (result.status, result.error)

    def test_fallback_bypasses_preflight_and_delivers(self, tmp_path):
        scheduler, primary, _ = _scheduler(tmp_path)
        fallback = FauxProvider([faux_response(text="Fallback alert")])
        scheduler.config.fallback_models = [ModelConfig("test", "backup", "https://cloud.invalid/v1", "")]
        scheduler.resolve_provider = lambda model: primary if model.model == "test-model" else fallback
        with (
            patch.object(primary, "complete", side_effect=ProviderUnavailableError("connection refused")) as failed,
            patch("faffmonkey.runtime.skills.invoke", side_effect=_fake_watchdog(["Check the alert"])),
            patch("faffmonkey.runtime.scheduler.provider_preflight", return_value=False) as probe,
        ):
            result = scheduler.run_job(_job())

        probe.assert_not_called()
        assert (result.status, result.output) == ("success", "Fallback alert")
        failed.assert_called_once()
        assert failed.call_args.args[0].model == "test-model"
        request, = fallback.calls
        assert request.model == "backup"
        assert scheduler.channels["telegram"].sent_text == ["Fallback alert"]
        logged, = recent_cron_runs(scheduler.state_dir)
        assert logged.status == "success"

    def test_clean_tick_calls_no_model_and_writes_no_log_row(self, tmp_path):
        scheduler, provider, workspace = _scheduler(tmp_path)
        (workspace / "HEARTBEAT.md").write_text("- be brief")

        result = _run(scheduler, _job(), _fake_watchdog([]))

        assert result.status == "skipped" and result.error == "clean"
        assert provider.calls == []
        assert scheduler.channels["telegram"].sent == []
        assert not (scheduler.state_dir / "logs" / "cron" / "heartbeat.jsonl").exists()

    def test_trigger_wakes_one_agent_turn_with_tools_and_delivers(self, tmp_path):
        scheduler, provider, workspace = _scheduler(tmp_path, "AQI is 192, stay in.")

        result = _run(
            scheduler, _job(),
            _fake_watchdog(["aqi (alert): AQI 192, above your 180 threshold"]),
        )

        assert result.status == "success"
        request, = provider.calls
        assert "file_read" in {tool["function"]["name"] for tool in request.tools}
        assert "aqi (alert): AQI 192" in request.messages[-1].content
        assert "Standing instructions" not in request.messages[-1].content
        assert scheduler.channels["telegram"].sent_text == ["AQI is 192, stay in."]

    @pytest.mark.parametrize("mode, answer, delivered", [
        pytest.param("announce", "Here is the picture.", ["Here is the picture."], id="announced"),
        pytest.param("none", "Here is the picture.", [], id="deliver-none"),
        pytest.param("announce", "NO_REPLY", [], id="no-reply"),
    ])
    def test_wake_delivers_its_skill_files_with_its_answer(self, tmp_path, mode, answer, delivered):
        """Heartbeat files accompany an announced answer and stay silent with a suppressed answer."""
        scheduler, _, workspace = _scheduler(tmp_path)
        scheduler.config.tool_permissions["skill_invoke"] = "always"
        skill = workspace / "skills" / "picture"
        (skill / "scripts").mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: picture\ndescription: Make an image\n---\n")
        (skill / "scripts" / "run.py").write_text(
            "import os\n"
            "from pathlib import Path\n"
            "Path('heartbeat.png').write_bytes(b'heartbeat')\n"
            "print(os.environ['MEDIA_PREFIX'], 'heartbeat.png')\n"
        )
        from faffmonkey.runtime.skills import invoke

        watchdog_fn = _fake_watchdog(["picture: ready"])

        def invoke_skill(ws, name, action, **kwargs):
            if name == "heartbeat":
                return watchdog_fn(ws, name, action, **kwargs)
            return invoke(ws, name, action, **kwargs)

        provider = FauxProvider([
            CompletionResponse(text="", model="test", tool_calls=[
                ToolCall("picture", "skill_invoke", {"name": "picture", "input": "run"}),
            ]),
            faux_response(text=answer),
        ])
        scheduler.resolve_provider = lambda _: provider
        assert _run(scheduler, _job(deliver_mode=mode), invoke_skill).status == "success"
        provider.assert_exhausted()
        assert (workspace / "heartbeat.png").read_bytes() == b"heartbeat"
        channel = scheduler.channels["telegram"]
        assert channel.sent_text == delivered
        assert [message.attachments for message in channel.sent] == [[workspace / "heartbeat.png"]] * len(delivered)

    def test_wake_consumes_only_the_triggers_it_was_handed(self, tmp_path):
        scheduler, _, workspace = _scheduler(tmp_path)
        scheduler.config.tool_permissions["file_write"] = "always"
        tray = workspace / "skills-data" / "heartbeat" / "triggers.d"
        tray.mkdir(parents=True)
        (tray / "aqi-Hi_2.3.json").write_text("{}")
        (tray / "weather-rain.json").write_text("{}")
        (tray / ".hidden.json").write_text("hidden")
        (tray / "café-new.json").write_text("{}")
        (tray / "aqi-high.json").write_text('{"text": "AQI 192"}')
        victim = workspace / "SOUL.md"
        provider = FauxProvider([
            CompletionResponse(text="", model="test", tool_calls=[
                ToolCall("same", "file_write", {
                    "path": "skills-data/heartbeat/triggers.d/aqi-Hi_2.3.json", "content": "{}",
                }),
                ToolCall("changed", "file_write", {
                    "path": "skills-data/heartbeat/triggers.d/aqi-high.json", "content": '{"text": "AQI 210"}',
                }),
            ]),
            faux_response(text="NO_REPLY"),
        ])
        scheduler.resolve_provider = lambda _: provider

        result = _run(
            scheduler, _job(),
            _fake_watchdog(["aqi (alert): AQI 192"], files=[
                "aqi-Hi_2.3.json", "../../../SOUL.md", str(victim),
                ".hidden.json", "café-new.json", "aqi-high.json",
            ]),
        )

        assert result.status == "success"
        provider.assert_exhausted()
        assert not (tray / "aqi-Hi_2.3.json").exists()
        assert (tray / "weather-rain.json").exists()
        assert victim.read_text() == "You are a test agent."
        assert not (tray / ".hidden.json").exists()
        assert not (tray / "café-new.json").exists()
        assert (tray / "aqi-high.json").read_text() == '{"text": "AQI 210"}'
        assert scheduler.channels["telegram"].sent == []

    @pytest.mark.parametrize("responses, send_errors, error", [
        pytest.param(
            [RuntimeError("provider down")], [], "provider down", id="provider-error",
        ),
        pytest.param(
            [faux_response()] * 4, [], "empty response after retries", id="empty",
        ),
        pytest.param(
            [faux_response(text="On it.")] + [faux_response()] * 4, [],
            "empty response after retries", id="empty-after-ack",
        ),
        pytest.param(
            [faux_response(text="AQI is 192.")], [RuntimeError("send down")],
            "delivery to 'telegram' failed: send down", id="send-error",
        ),
    ])
    def test_failed_wake_keeps_its_triggers_for_the_retry(self, tmp_path, responses, send_errors, error):
        scheduler, provider, workspace = _scheduler(tmp_path, "AQI is 192, stay in.")
        scheduler.channels["telegram"] = FakeChannel(send_errors=send_errors)
        failed_provider = FauxProvider(responses)
        scheduler.resolve_provider = lambda _: failed_provider
        tray = workspace / "skills-data" / "heartbeat" / "triggers.d"
        tray.mkdir(parents=True)
        (tray / "aqi-high.json").write_text("{}")

        result = _run(
            scheduler, _job(),
            _fake_watchdog(["aqi (alert): AQI 192"], files=["aqi-high.json"]),
        )

        assert (result.status, result.error) == ("error", error)
        assert (tray / "aqi-high.json").exists()
        failed_provider.assert_exhausted()
        assert scheduler.channels["telegram"].sent == []
        scheduler.resolve_provider = lambda _: provider
        retry = _run(scheduler, _job(), _fake_watchdog(
            ["aqi (alert): AQI 192"], files=["aqi-high.json"],
        ))
        assert retry.status == "success"
        provider.assert_exhausted()
        assert not (tray / "aqi-high.json").exists()
        assert scheduler.channels["telegram"].sent_text == ["AQI is 192, stay in."]


class TestHeartbeatFileTrust:
    """Heartbeat wakes reject symlinked HEARTBEAT.md files when reading
    instructions."""

    def test_symlinked_heartbeat_is_ignored(self, tmp_path, caplog):
        config = _make_config()
        provider = FauxProvider([faux_response(text="NO_REPLY")])
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        target = workspace / "other.md"
        target.write_text("SYMLINKED_HEARTBEAT")
        (workspace / "HEARTBEAT.md").symlink_to(target)
        job = CronJob(
            id="hb", schedule="*/5 * * * *", context="heartbeat",
            deliver_mode="none",
        )

        with (
            patch("faffmonkey.runtime.skills.invoke", side_effect=_fake_watchdog(["poke (occasion): look"])),
            caplog.at_level(logging.WARNING),
        ):
            text, usage, skip, _snapshots = _run_heartbeat(
                job, config, lambda m: provider, workspace, tmp_path,
            )

        assert skip is None
        request, = provider.calls
        sent = request.messages[-1].content
        assert "SYMLINKED_HEARTBEAT" not in sent
        assert any("HEARTBEAT.md failed trust check" in r.message for r in caplog.records)


class TestHeartbeatConfigIsHonoured:
    """heartbeat.enabled and active_hours are enforced, not only parsed."""

    def _workspace(self, tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        (workspace / "HEARTBEAT.md").write_text("- check the thing")
        return workspace

    def test_watchdog_failure_leaves_the_last_triggers_in_force(self, tmp_path):
        """A broken watchdog must not silence a trigger that was already
        written; the tick reads whatever triggers.json is there."""
        config = _make_config()
        provider = FauxProvider([faux_response(text="NO_REPLY")])
        workspace = self._workspace(tmp_path)
        _fake_watchdog(["aqi (alert): 192"])(workspace, "heartbeat", "run")

        with patch(
            "faffmonkey.runtime.skills.invoke", side_effect=OSError("no such skill"),
        ):
            text, usage, skip, _snapshots = _run_heartbeat(
                _job(deliver_mode="none"), config, lambda m: provider, workspace, tmp_path,
            )

        assert skip is None
        request, = provider.calls
        assert "- aqi (alert): 192" in request.messages[-1].content

    def test_disabled_heartbeat_does_not_run(self, tmp_path):
        """A disabled heartbeat is skipped before its model is resolved or probed,
        so a slot that does not exist is not an error.
        """
        scheduler, _, _ = _scheduler(tmp_path)
        scheduler.config.heartbeat.enabled = False
        result = scheduler.run_job(_job(model="missing", deliver_mode="none"))

        assert (result.status, result.error) == ("skipped", "heartbeat-disabled")
        logged, = recent_cron_runs(scheduler.state_dir)
        assert (logged.status, logged.error) == ("skipped", "heartbeat-disabled")
        assert scheduler._get_backoff("heartbeat").failure_count == 0

    @pytest.mark.parametrize("hours, utc_hour, minute, expected_skip", [
        pytest.param((9, 22), 1, 59, "outside-active-hours", id="before-start"),
        pytest.param((9, 22), 2, 0, None, id="at-start"),
        pytest.param((9, 22), 14, 59, None, id="before-end"),
        pytest.param((9, 22), 15, 0, "outside-active-hours", id="at-end"),
        pytest.param((22, 6), 14, 59, "outside-active-hours", id="overnight-before-start"),
        pytest.param((22, 6), 15, 0, None, id="overnight-at-start"),
        pytest.param((22, 6), 22, 59, None, id="overnight-before-end"),
        pytest.param((22, 6), 23, 0, "outside-active-hours", id="overnight-at-end"),
    ])
    def test_active_hours_use_local_time(self, hours, utc_hour, minute, expected_skip):
        """Local start is inclusive and end exclusive, including windows spanning midnight."""
        config = _make_config(timezone=ZoneInfo("Asia/Bangkok"), heartbeat=HeartbeatConfig(active_hours=hours))
        skip = _heartbeat_skip_reason(
            config, datetime(2026, 5, 14, utc_hour, minute, tzinfo=timezone.utc),
        )
        assert skip == expected_skip


class TestHeartbeatModelSlot:
    """A wake runs on the `heartbeat` route when one is configured, so the
    slot that costs every wake is the one the operator chose for it."""

    @pytest.mark.parametrize("routing, override, expected_model, endpoint", [
        pytest.param(
            {"conversation": "main", "cron_default": "main", "heartbeat": "cheap"},
            None, "cheap-model", "http://localhost:11435/v1", id="heartbeat-route",
        ),
        pytest.param(
            {"conversation": "main", "cron_default": "cheap", "heartbeat": "cheap"},
            "main", "expensive", "http://localhost:11434/v1", id="job-override",
        ),
        pytest.param(
            {"conversation": "main", "cron_default": "cheap"},
            None, "cheap-model", "http://localhost:11435/v1", id="cron-default",
        ),
    ])
    def test_preflight_and_wake_use_the_selected_model(self, tmp_path, routing, override, expected_model, endpoint):
        scheduler, provider, _ = _scheduler(tmp_path, "NO_REPLY")
        scheduler.config = _make_config(
            models={
                "main": ModelConfig(
                    provider="test", model="expensive",
                    base_url="http://localhost:11434/v1", api_key="",
                ),
                "cheap": ModelConfig(
                    provider="test", model="cheap-model",
                    base_url="http://localhost:11435/v1", api_key="",
                ),
            },
            routing=routing,
        )
        with (
            patch("faffmonkey.runtime.skills.invoke", side_effect=_fake_watchdog(["poke (occasion): look"])),
            patch("faffmonkey.runtime.scheduler.provider_preflight", return_value=True) as probe,
        ):
            assert scheduler.run_job(_job(model=override)).status == "success"
        probe.assert_called_once_with(endpoint)
        request, = provider.calls
        assert request.model == expected_model


class TestRecentDeliveries:
    """A wake is shown what the heartbeat already sent, so "already told
    them" is evidence in the prompt rather than something the model has
    to remember across turns it never sees."""

    def test_delivered_message_is_persisted_and_shown_to_the_next_wake(self, tmp_path):
        scheduler, provider, _ = _scheduler(tmp_path, "AQI is 192, stay in.")
        now = datetime.now(timezone.utc)
        with patch(
            "faffmonkey.runtime.scheduler.utc_now_iso",
            return_value=(now - timedelta(hours=49)).isoformat(),
        ):
            scheduler._remember_delivery("heartbeat", "An old AQI warning.")
        with patch(
            "faffmonkey.runtime.scheduler.utc_now_iso",
            return_value=(now - timedelta(hours=1)).isoformat(),
        ):
            assert _run(scheduler, _job(), _fake_watchdog(["aqi (alert): 192"])).status == "success"
        provider.assert_exhausted()
        assert scheduler.channels["telegram"].sent_text == ["AQI is 192, stay in."]
        saved = json.loads((scheduler.state_dir / "cron-state.json").read_text())
        assert saved["jobs"]["heartbeat"]["recent"][0]["text"] == "AQI is 192, stay in."

        assert [entry["text"] for entry in scheduler._recent["heartbeat"]] == [
            "An old AQI warning.", "AQI is 192, stay in.",
        ]
        next_provider = FauxProvider([faux_response(text="NO_REPLY")])
        scheduler.resolve_provider = lambda _: next_provider
        assert _run(scheduler, _job(), _fake_watchdog(["aqi (alert): 195"])).status == "success"
        request, = next_provider.calls
        sent = request.messages[-1].content
        assert "Sent by the heartbeat recently:" in sent
        assert "AQI is 192, stay in." in sent
        assert "An old AQI warning." not in sent

        restarted_provider = FauxProvider([faux_response(text="NO_REPLY")])
        fresh = Scheduler(
            config=scheduler.config, workspace=scheduler.workspace, state_dir=scheduler.state_dir,
            resolve_provider=lambda _: restarted_provider, channels={"telegram": FakeChannel()},
        )
        fresh.prepare()
        assert _run(fresh, _job(), _fake_watchdog(["aqi (alert): 195"])).status == "success"
        request, = restarted_provider.calls
        sent = request.messages[-1].content
        assert "Sent by the heartbeat recently:" in sent
        assert "AQI is 192, stay in." in sent
        assert fresh.channels["telegram"].sent == []

    def test_kept_to_ten_two_days_and_five_hundred_characters(self, tmp_path):
        scheduler, _provider, _ = _scheduler(tmp_path)
        now = datetime(2026, 11, 6, 10, tzinfo=timezone.utc)
        messages = [f"message {i}" for i in range(11)] + ["x" * 501]
        with patch("faffmonkey.runtime.scheduler.datetime", wraps=datetime) as clock, patch(
            "faffmonkey.runtime.scheduler.utc_now_iso", return_value=now.isoformat(),
        ):
            clock.now.return_value = now
            for text in messages:
                scheduler._remember_delivery("heartbeat", text)
            scheduler._recent["old"] = [
                {"at": (now - timedelta(hours=48, seconds=1)).isoformat(), "text": "too old"},
                {"at": (now - timedelta(hours=48)).isoformat(), "text": "at cutoff"},
                {"at": (now - timedelta(hours=47, minutes=59)).isoformat(), "text": "still recent"},
            ]
            scheduler._save_state()
        saved = json.loads((scheduler.state_dir / "cron-state.json").read_text())
        assert [e["text"] for e in saved["jobs"]["heartbeat"]["recent"]] == messages[2:-1] + ["x" * 500]
        assert [e["text"] for e in saved["jobs"]["old"]["recent"]] == ["still recent"]
