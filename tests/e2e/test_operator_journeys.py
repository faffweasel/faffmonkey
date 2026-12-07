"""Round trips an operator actually performs, asserted on observable state.

Every test here drives a real install through the real code path and then
asks what is true afterwards: what is in sessions.db, what is on disk, what
went out to the channel.
"""

from __future__ import annotations

import json

from tests.e2e.scripted_provider import message, tool_call
from tests.fakes import FakeChannel, inbound


class TestATurnWorksAtAll:
    def test_the_system_prompt_carries_every_load_bearing_section(
        self, install_factory,
    ):
        """An initialised install supplies identity, tools and instruction-source
        policy together in the system prompt."""
        with install_factory([message("ok")]) as install:
            install.loop().handle_message("hello")

            system = install.script.requests[0]["messages"][0]
            assert system["role"] == "system"
            prompt = system["content"]

            assert "You are a personal AI agent" in prompt
            # The tool summary, without which the model does not know its tools.
            assert "Tools:" in prompt
            assert "file_read" in prompt
            assert "## Instruction sources" in prompt
            assert "<untrusted nonce=" in prompt


class TestCronDeliveryEntersTheConversation:
    """The agent has a record of the message it just sent.

    A reply to a morning briefing lands in a history containing the
    briefing. Code and docs can agree and both be wrong, so only a round
    trip catches it.
    """

    def test_a_delivered_briefing_is_in_the_history_the_user_replies_into(
        self, install_factory,
    ):
        with install_factory([
            message("Morning. One thing today: the visa appointment."),
            message("I told you about the visa appointment."),
        ]) as install:
            channel = FakeChannel(allowed_users=["me"])
            scheduler = install.scheduler(channels={"cli": channel})
            install.set_jobs([{
                "id": "briefing",
                "schedule": "0 7 * * *",
                "prompt": "brief me",
                "session": "agent",
                "deliver": {"mode": "announce", "channel": "cli"},
            }])

            from faffmonkey.runtime.scheduler import load_jobs
            job = load_jobs(install.workspace)[0]
            result = scheduler.run_job(job)
            assert result.status == "success"

            assert channel.sent_text == ["Morning. One thing today: the visa appointment."]

            # And so did the conversation they are about to reply into: the
            # one main session every channel loop under faff run shares.
            assert "visa appointment" in install.history_text()

            reply = install.loop().handle_message(
                "what did you tell me this morning?",
            )
            assert reply == "I told you about the visa appointment."

            # The briefing was actually in the request, not merely in the db.
            sent = install.script.requests[-1]["messages"]
            assert any(
                m["role"] == "assistant" and
                "Morning. One thing today: the visa appointment." in (m.get("content") or "")
                for m in sent
            )
            install.script.assert_exhausted()


class TestCompactionIsWiredToTheLoop:
    """A long conversation through the real loop triggers compaction,
    bounding history and retaining a summary."""

    def test_a_long_conversation_gets_compacted(self, install_factory):
        turns = 5
        with install_factory(
            [message(f"reply {i}") for i in range(4)]
            + [message("SUMMARY: the user asked many things."), message("reply 4")]
        ) as install:
            config = install.read_config()
            config["compaction"] = {
                "threshold": 0.8,
                "hard_message_limit": 8,
                "protect_last_n": 2,
            }
            install.write_config(config)

            loop = install.loop()
            for i in range(turns):
                loop.handle_message(f"question {i}")

            history = install.history()
            assert [(m.role, m.content) for m in history] == [
                ("system", "SUMMARY: the user asked many things."),
                ("user", "question 3"), ("assistant", "reply 3"),
                ("user", "question 4"), ("assistant", "reply 4"),
            ]
            assert "SUMMARY: the user asked many things." in install.script.requests[-1]["messages"][0]["content"]
            install.script.assert_exhausted()


class TestToolsActuallyRun:
    def test_a_file_write_tool_call_puts_a_file_in_the_workspace(
        self, install_factory,
    ):
        with install_factory([
            tool_call("file_write", {"path": "notes.md", "content": "buy milk"}),
            message("Written."),
        ]) as install:
            reply = install.loop().handle_message("note that I should buy milk")

            assert reply == "Written."
            assert (install.workspace / "notes.md").read_text() == "buy milk"
            install.script.assert_exhausted()

    def test_a_file_tool_cannot_reach_state(self, install_factory):
        """state/ holds .env. The container is the real boundary, but the
        path check is the one the agent meets first.

        Asserting only that the file is absent is not enough: with the
        containment check removed the write still fails, because
        `relative_to` raises further down. That is luck, not a guard, so
        this also pins the designed refusal.
        """
        with install_factory([
            tool_call("file_write", {"path": "../state/stolen.txt", "content": "x"}),
            message("Refused."),
        ]) as install:
            install.loop().handle_message("write outside the workspace")

            assert not (install.state / "stolen.txt").exists()

            results = [m for m in install.history() if m.role == "tool"]
            assert results, "the tool call never produced a result"
            assert "path rejected" in (results[-1].content or ""), (
                f"blocked, but not by the path check: {results[-1].content!r}"
            )

    def test_a_skill_runs_as_a_real_subprocess(self, install_factory):
        """A skill installed by init can be invoked, and its result reaches the history."""
        with install_factory([
            tool_call("skill_invoke", {"name": "carry-over"}),
            tool_call("skill_invoke", {
                "name": "carry-over", "args": ["add", "renew passport"],
            }),
            message("Queued."),
        ]) as install:
            reply = install.loop().handle_message("remember to renew my passport")
            assert reply == "Queued."

            history = install.history()
            tool_results = [m for m in history if m.role == "tool"]
            assert len(tool_results) == 2
            assert "Queued carry-over item" in tool_results[1].content
            queue = json.loads((install.workspace / "skills-data" / "carry-over" / "queue.json").read_text())
            assert [(item["message"], item["status"]) for item in queue] == [("renew passport", "pending")]
            assert any(
                m["role"] == "tool" and "Queued carry-over item" in (m.get("content") or "")
                for m in install.script.requests[-1]["messages"]
            )
            install.script.assert_exhausted()


class TestRestart:
    def test_a_new_process_resumes_the_conversation(self, install_factory):
        with install_factory([
            message("Your visa is on the 16th."),
            message("I said the 16th."),
        ]) as install:
            install.loop().handle_message("when is my visa appointment?")

            # A second loop over the same install is what a restart is.
            reply = install.loop().handle_message("what date did you say?")

            assert reply == "I said the 16th."
            sent = install.script.requests[-1]["messages"]
            conversation = [m for m in sent if m["role"] != "system"]
            assert [m["role"] for m in conversation] == ["user", "assistant", "user"]
            assert [m["content"] for m in conversation[:2]] == [
                "when is my visa appointment?", "Your visa is on the 16th.",
            ]
            assert conversation[-1]["content"].startswith("what date did you say?")
            install.script.assert_exhausted()


class TestAccessControl:
    """Driven through the real run loop, not by asking the fake."""

    def test_an_unknown_sender_reaches_neither_the_model_nor_the_store(
        self, install_factory,
    ):
        with install_factory([]) as install:
            channel = FakeChannel(
                allowed_users=["me"],
                inbound_queue=[inbound("delete everything", sender_id="stranger")],
            )
            install.loop(channel=channel).run()

            assert install.script.call_count == 0, "a stranger reached the model"
            assert "delete everything" not in install.history_text()
            assert channel.sent == []

    def test_an_allowed_sender_gets_through(self, install_factory):
        """The other half: proves the test above is not passing by accident."""
        with install_factory([message("Nothing deleted.")]) as install:
            channel = FakeChannel(
                allowed_users=["me"],
                inbound_queue=[inbound("what can you do", sender_id="me")],
            )
            install.loop(channel=channel).run()

            assert install.script.call_count == 1
            assert [(m.role, m.content) for m in install.history()] == [
                ("user", "what can you do"), ("assistant", "Nothing deleted."),
            ]
            assert channel.sent_text == ["Nothing deleted."]
