import json
import logging
import re
from datetime import datetime, timedelta, timezone
from functools import partial
from unittest.mock import patch

import pytest

from faffmonkey.config import ModelConfig
from faffmonkey.runtime.scheduler import (
    CronJob,
    Scheduler,
    _run_heartbeat,
    recent_cron_runs,
    write_trigger,
)
from faffmonkey.runtime.rollover import Chunk, settle_chunk
from faffmonkey.types import CompletionResponse, ProviderUnavailableError, ToolCall
from tests.fakes import FakeChannel
from tests.faux_provider import FauxProvider, faux_response
from tests.helpers import make_config


_make_config = partial(make_config, defaults={
    "models": {"main": ModelConfig("test", "test-model", "http://localhost:11434/v1", "")},
    "routing": {"conversation": "main", "cron_default": "main"},
})


class TestHeartbeatTray:
    """Tray files wake the heartbeat, which consumes only the triggers it saw."""

    def test_collects_cron_job_health_trigger(self, tmp_path):
        """Scheduler alerts reach the wake and are consumed after success."""
        text = "morning failed 3 runs in a row: preflight failed"
        for job_id in ("morning", "a" * 63):
            scheduler, provider, workspace = _scheduler(tmp_path / job_id)
            name = f"job-{job_id}"
            write_trigger(workspace, name, "cron", text)
            path = workspace / "triggers" / f"{name}.json"
            flag = json.loads(path.read_text())
            assert set(flag) == {"at", "source", "kind", "text"}

            assert _run(scheduler, _job()).status == "success"

            request, = provider.calls
            assert [line for line in request.messages[-1].content.splitlines() if line.startswith("- ")] == [
                f"- cron (alert): {text}",
            ]
            assert not path.exists()

    def test_collects_rollover_memory_flag(self, tmp_path):
        """Rollover alerts reach the heartbeat wake without translation."""
        scheduler, wake_provider, workspace = _scheduler(tmp_path)
        chunk = Chunk("2026-10-19", "A conversation to record.", "cursor")
        provider = FauxProvider([faux_response(text="ROLLOVER_DONE")] * 2)
        assert settle_chunk(
            chunk, workspace, lambda _: provider,
            _make_config(routing={"conversation": "main", "memory": "main"}), tmp_path / "backup",
            tmp_path / "state",
        ) is None
        provider.assert_exhausted()
        tray = workspace / "triggers"
        flag = json.loads((tray / "memory-log.json").read_text())

        _text, _usage, skip, _snapshots = _run_heartbeat(
            _job(), scheduler.config, scheduler.resolve_provider, workspace, scheduler.state_dir,
        )
        assert skip is None
        request, = wake_provider.calls
        assert f"- memory (alert): {flag['text']}" in request.messages[-1].content

    def test_trigger_lines_fall_back_to_the_file_name(self, tmp_path):
        scheduler, provider, workspace = _scheduler(tmp_path)
        tray = workspace / "triggers"
        tray.mkdir(parents=True)
        (tray / "aqi-high.json").write_text(json.dumps(
            {"source": "aqi", "kind": "alert", "text": "AQI 192, above your 180 threshold"},
        ))
        (tray / "rain-soon.json").write_text(json.dumps({"text": "Rain likely within 3h"}))

        assert _run(scheduler, _job()).status == "success"

        request, = provider.calls
        assert [line for line in request.messages[-1].content.splitlines() if line.startswith("- ")] == [
            "- aqi (alert): AQI 192, above your 180 threshold",
            "- rain-soon (alert): Rain likely within 3h",
        ]

    def test_bad_files_are_skipped(self, tmp_path):
        scheduler, provider, workspace = _scheduler(tmp_path)
        tray = workspace / "triggers"
        tray.mkdir(parents=True)
        (tray / "broken.json").write_text("{not json")
        (tray / "empty.json").write_text(json.dumps({"source": "x"}))
        (tray / "notes.txt").write_text("ignored")
        (tray / "valid.json").write_text(json.dumps({"text": "check this"}))

        _text, _usage, skip, _snapshots = _run_heartbeat(
            _job(), scheduler.config, scheduler.resolve_provider, workspace, scheduler.state_dir,
        )

        assert skip is None
        request, = provider.calls
        assert [line for line in request.messages[-1].content.splitlines() if line.startswith("- ")] == [
            "- valid (alert): check this",
        ]

    def test_nonstring_kind_defaults_to_alert_without_losing_triggers(self, tmp_path):
        """A nonstring kind defaults to alert and leaves neighbouring triggers collectable."""
        scheduler, provider, workspace = _scheduler(tmp_path)
        tray = workspace / "triggers"
        tray.mkdir(parents=True)
        (tray / "bad-kind.json").write_text(json.dumps({"kind": ["alert"], "text": "check this"}))
        (tray / "valid.json").write_text(json.dumps({"kind": "occasion", "text": "look around"}))

        _text, _usage, skip, _snapshots = _run_heartbeat(
            _job(), scheduler.config, scheduler.resolve_provider, workspace, scheduler.state_dir,
        )

        assert skip is None
        request, = provider.calls
        assert [line for line in request.messages[-1].content.splitlines() if line.startswith("- ")] == [
            "- bad-kind (alert): check this", "- valid (occasion): look around",
        ]


class TestHeartbeatReadings:
    def test_last_line_of_each_reading_with_its_age(self, tmp_path):
        scheduler, provider, workspace = _scheduler(tmp_path)
        write_trigger(workspace, "aqi-high", "aqi", "AQI 192")
        now = datetime.now(timezone.utc)
        readings = workspace / "readings"
        readings.mkdir()
        (readings / "aqi.jsonl").write_text(
            json.dumps({"at": (now - timedelta(hours=1)).isoformat(), "summary": "AQI 150"}) + "\n"
            + json.dumps({"at": (now - timedelta(minutes=10)).isoformat(), "summary": "AQI 192 at Hoan Kiem"}) + "\n"
        )
        (readings / "weather.jsonl").write_text(
            json.dumps({"at": (now - timedelta(days=2)).isoformat(), "summary": "35C, humid"}) + "\n"
        )

        _text, _usage, skip, _snapshots = _run_heartbeat(
            _job(), scheduler.config, scheduler.resolve_provider, workspace, scheduler.state_dir,
        )

        assert skip is None
        request, = provider.calls
        latest = request.messages[-1].content.split("Latest readings:\n", 1)[1]
        assert [line for line in latest.splitlines() if line.startswith("- ")] == [
            "- aqi (10m ago): AQI 192 at Hoan Kiem",
            "- weather (2d ago): 35C, humid",
        ]

    def test_unreadable_or_summaryless_readings_are_skipped(self, tmp_path):
        scheduler, provider, workspace = _scheduler(tmp_path)
        write_trigger(workspace, "aqi-high", "aqi", "AQI 192")
        readings = workspace / "readings"
        readings.mkdir()
        (readings / "broken.jsonl").write_text("{not json\n")
        (readings / "bare.jsonl").write_text(json.dumps({"at": "2026-08-29T15:00:00+00:00"}) + "\n")

        _text, _usage, skip, _snapshots = _run_heartbeat(
            _job(), scheduler.config, scheduler.resolve_provider, workspace, scheduler.state_dir,
        )

        assert skip is None
        request, = provider.calls
        assert "Latest readings:" not in request.messages[-1].content


# -- heartbeat scheduler context --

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
        id="heartbeat", schedule="*/5 * * * *", prompt="Check the triggers.", context="heartbeat",
        session="agent", deliver_mode="announce", deliver_channel="telegram",
    )
    fields.update(overrides)
    return CronJob(**fields)


def _run(scheduler, job):
    with patch("faffmonkey.runtime.scheduler.provider_preflight", return_value=True):
        return scheduler.run_job(job)


class TestHeartbeatTick:
    """Tray triggers wake the agent; a completed wake consumes only its triggers."""

    def test_without_fallback_preflight_failure_skips_the_wake(self, tmp_path):
        scheduler, provider, workspace = _scheduler(tmp_path)
        write_trigger(workspace, "check", "test", "Check the alert")
        with patch("faffmonkey.runtime.scheduler.provider_preflight", return_value=False) as probe:
            result = scheduler.run_job(_job())

        probe.assert_called_once_with("http://localhost:11434/v1")
        assert (result.status, result.error) == ("skipped", "preflight failed")
        assert provider.calls == []
        assert scheduler.channels["telegram"].sent == []
        logged, = recent_cron_runs(scheduler.state_dir)
        assert (logged.status, logged.error) == (result.status, result.error)

    def test_fallback_bypasses_preflight_and_delivers(self, tmp_path):
        scheduler, primary, workspace = _scheduler(tmp_path)
        write_trigger(workspace, "check", "test", "Check the alert")
        fallback = FauxProvider([faux_response(text="Fallback alert")])
        scheduler.config.fallback_models = [ModelConfig("test", "backup", "https://cloud.invalid/v1", "")]
        scheduler.resolve_provider = lambda model: primary if model.model == "test-model" else fallback
        with (
            patch.object(primary, "complete", side_effect=ProviderUnavailableError("connection refused")) as failed,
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
        (workspace / "triggers").mkdir(parents=True)
        readings = workspace / "readings"
        readings.mkdir()
        (readings / "aqi.jsonl").write_text(json.dumps({
            "at": datetime.now(timezone.utc).isoformat(), "summary": "AQI 40",
        }) + "\n")

        result = _run(scheduler, _job())

        assert result.status == "skipped" and result.error == "clean"
        assert provider.calls == []
        assert scheduler.channels["telegram"].sent == []
        assert not (scheduler.state_dir / "logs" / "cron" / "heartbeat.jsonl").exists()

    def test_trigger_wakes_one_agent_turn_with_tools_and_delivers(self, tmp_path):
        scheduler, provider, workspace = _scheduler(tmp_path, "AQI is 192, stay in.")
        write_trigger(workspace, "aqi-high", "aqi", "AQI 192, above your 180 threshold")

        result = _run(scheduler, _job())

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
        write_trigger(workspace, "picture", "picture", "ready")

        provider = FauxProvider([
            CompletionResponse(text="", model="test", tool_calls=[
                ToolCall("load-picture", "skill_invoke", {"name": "picture"}),
            ]),
            CompletionResponse(text="", model="test", tool_calls=[
                ToolCall("picture", "skill_invoke", {"name": "picture", "input": "run"}),
            ]),
            faux_response(text=answer),
        ])
        scheduler.resolve_provider = lambda _: provider
        assert _run(scheduler, _job(deliver_mode=mode)).status == "success"
        provider.assert_exhausted()
        assert (workspace / "heartbeat.png").read_bytes() == b"heartbeat"
        channel = scheduler.channels["telegram"]
        assert channel.sent_text == delivered
        assert [message.attachments for message in channel.sent] == [[workspace / "heartbeat.png"]] * len(delivered)

    def test_wake_consumes_only_the_triggers_it_saw(self, tmp_path):
        scheduler, _, workspace = _scheduler(tmp_path)
        scheduler.config.tool_permissions["file_write"] = "always"
        tray = workspace / "triggers"
        tray.mkdir(parents=True)
        (tray / "aqi-Hi_2.3.json").write_text('{"text": "AQI alert"}')
        (tray / "aqi-high.json").write_text('{"text": "AQI 192"}')
        provider = FauxProvider([
            CompletionResponse(text="", model="test", tool_calls=[
                ToolCall("same", "file_write", {
                    "path": "triggers/aqi-Hi_2.3.json", "content": '{"text": "AQI alert"}',
                }),
                ToolCall("changed", "file_write", {
                    "path": "triggers/aqi-high.json", "content": '{"text": "AQI 210"}',
                }),
                ToolCall("new", "file_write", {
                    "path": "triggers/weather-rain.json", "content": '{"text": "Rain soon"}',
                }),
            ]),
            faux_response(text="NO_REPLY"),
        ])
        scheduler.resolve_provider = lambda _: provider

        result = _run(scheduler, _job())

        assert result.status == "success"
        provider.assert_exhausted()
        assert not (tray / "aqi-Hi_2.3.json").exists()
        assert (tray / "weather-rain.json").read_text() == '{"text": "Rain soon"}'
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
        tray = workspace / "triggers"
        tray.mkdir(parents=True)
        (tray / "aqi-high.json").write_text('{"source": "aqi", "text": "AQI 192"}')

        result = _run(scheduler, _job())

        assert (result.status, result.error) == ("error", error)
        assert (tray / "aqi-high.json").exists()
        failed_provider.assert_exhausted()
        assert scheduler.channels["telegram"].sent == []
        scheduler.resolve_provider = lambda _: provider
        retry = _run(scheduler, _job())
        assert retry.status == "success"
        provider.assert_exhausted()
        assert not (tray / "aqi-high.json").exists()
        assert scheduler.channels["telegram"].sent_text == ["AQI is 192, stay in."]


class TestMorningTriggers:
    def test_sent_report_consumes_triggers_before_heartbeat(self, tmp_path):
        """A delivered morning report takes the triggers and leaves the heartbeat clean."""
        scheduler, provider, workspace = _scheduler(tmp_path, "AQI is 192, stay in.")
        write_trigger(workspace, "aqi-high", "aqi", "AQI 192, above your 180 threshold")

        result = _run(scheduler, _job(
            id="morning", context="morning", schedule="0 9 * * *",
            prompt="Write the morning report.", require_reply=True,
        ))

        assert result.status == "success"
        request, = provider.calls
        untrusted = re.findall(
            r'<untrusted nonce="([^"]+)">\n(.*?)\n</untrusted-\1>',
            request.messages[-1].content, re.DOTALL,
        )
        assert "aqi (alert): AQI 192, above your 180 threshold" in "\n".join(text for _, text in untrusted)
        assert scheduler.channels["telegram"].sent_text == ["AQI is 192, stay in."]
        assert not (workspace / "triggers/aqi-high.json").exists()

        heartbeat = _run(scheduler, _job())

        assert (heartbeat.status, heartbeat.error) == ("skipped", "clean")
        assert provider.calls == [request]
        assert scheduler.channels["telegram"].sent_text == ["AQI is 192, stay in."]

    @pytest.mark.parametrize("responses, send_errors, error", [
        pytest.param([RuntimeError("provider down")], [], "provider down", id="provider-error"),
        pytest.param(
            [faux_response(text="AQI is 192, stay in.")], [RuntimeError("send down")],
            "delivery to 'telegram' failed: send down", id="send-error",
        ),
    ])
    def test_unsent_report_keeps_its_triggers(self, tmp_path, responses, send_errors, error):
        """Triggers given to a morning run survive unchanged if its model or delivery fails."""
        scheduler, _, workspace = _scheduler(tmp_path)
        provider = FauxProvider(responses)
        scheduler.resolve_provider = lambda _: provider
        scheduler.channels["telegram"] = FakeChannel(send_errors=send_errors)
        write_trigger(workspace, "aqi-high", "aqi", "AQI 192, above your 180 threshold")
        path = workspace / "triggers/aqi-high.json"
        original = path.read_bytes()

        result = _run(scheduler, _job(
            id="morning", context="morning", schedule="0 9 * * *",
            prompt="Write the morning report.", require_reply=True,
        ))

        assert (result.status, result.error) == ("error", error)
        assert path.read_bytes() == original
        assert scheduler.channels["telegram"].sent == []
        request, = provider.calls
        untrusted = re.findall(
            r'<untrusted nonce="([^"]+)">\n(.*?)\n</untrusted-\1>',
            request.messages[-1].content, re.DOTALL,
        )
        assert "aqi (alert): AQI 192, above your 180 threshold" in "\n".join(text for _, text in untrusted)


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
            id="hb", schedule="*/5 * * * *", prompt="Check the triggers.", context="heartbeat",
            deliver_mode="none",
        )
        write_trigger(workspace, "aqi-high", "aqi", "AQI 192")

        with caplog.at_level(logging.WARNING):
            text, usage, skip, _snapshots = _run_heartbeat(
                job, config, lambda m: provider, workspace, tmp_path,
            )

        assert skip is None
        request, = provider.calls
        sent = request.messages[-1].content
        assert "SYMLINKED_HEARTBEAT" not in sent
        assert any("HEARTBEAT.md failed trust check" in r.message for r in caplog.records)


class TestHeartbeatModelSlot:
    """A wake and its probe use the job's model, else cron_default, as any
    agent job does; a heartbeat route left in config is not read."""

    @pytest.mark.parametrize("routing, override, expected_model, endpoint", [
        pytest.param(
            {"conversation": "main", "cron_default": "cheap"},
            "main", "expensive", "http://localhost:11434/v1", id="job-model",
        ),
        pytest.param(
            {"conversation": "main", "cron_default": "cheap", "heartbeat": "main"},
            None, "cheap-model", "http://localhost:11435/v1", id="leftover-heartbeat-route",
        ),
    ])
    def test_preflight_and_wake_use_the_selected_model(self, tmp_path, routing, override, expected_model, endpoint):
        scheduler, provider, workspace = _scheduler(tmp_path, "NO_REPLY")
        write_trigger(workspace, "aqi-high", "aqi", "AQI 192")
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
        with patch("faffmonkey.runtime.scheduler.provider_preflight", return_value=True) as probe:
            assert scheduler.run_job(_job(model=override)).status == "success"
        probe.assert_called_once_with(endpoint)
        request, = provider.calls
        assert request.model == expected_model


class TestRecentDeliveries:
    """A wake is shown what the heartbeat already sent, so "already told
    them" is evidence in the prompt rather than something the model has
    to remember across turns it never sees."""

    def test_delivered_message_is_persisted_and_shown_to_the_next_wake(self, tmp_path):
        scheduler, provider, workspace = _scheduler(tmp_path, "AQI is 192, stay in.")
        write_trigger(workspace, "aqi-high", "aqi", "192")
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
            assert _run(scheduler, _job()).status == "success"
        provider.assert_exhausted()
        assert scheduler.channels["telegram"].sent_text == ["AQI is 192, stay in."]
        saved = json.loads((scheduler.state_dir / "cron-state.json").read_text())
        assert saved["jobs"]["heartbeat"]["recent"][0]["text"] == "AQI is 192, stay in."

        assert [entry["text"] for entry in scheduler._recent["heartbeat"]] == [
            "An old AQI warning.", "AQI is 192, stay in.",
        ]
        next_provider = FauxProvider([faux_response(text="NO_REPLY")])
        scheduler.resolve_provider = lambda _: next_provider
        write_trigger(workspace, "aqi-high", "aqi", "195")
        assert _run(scheduler, _job()).status == "success"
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
        write_trigger(workspace, "aqi-high", "aqi", "195")
        assert _run(fresh, _job()).status == "success"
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
