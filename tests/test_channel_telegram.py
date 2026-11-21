import asyncio
import logging
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

if "telegram" not in sys.modules:
    sys.modules["telegram"] = MagicMock()
    sys.modules["telegram.ext"] = MagicMock()

from faffmonkey.types import OutboundMessage
from contrib.channel_telegram import (
    SEND_ATTEMPTS,
    TelegramChannel,
    _group_id,
    _normalise_command,
)


_CHANNEL_DEFAULTS: dict[str, object] = {"allowed_users": ["1"]}


@pytest.fixture(autouse=True)
def _channel_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(_CHANNEL_DEFAULTS, "workspace", tmp_path / "workspace")


def _make_channel(**kwargs) -> TelegramChannel:
    with patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": "test-token"}):
        return TelegramChannel(**(_CHANNEL_DEFAULTS | kwargs))


class TestSend:
    def _sending_channel(self) -> TelegramChannel:
        ch = _make_channel(allowed_users=["1"])
        ch._app = MagicMock()
        ch._last_chat_id = 42
        ch._loop = MagicMock()
        return ch

    def _patched_send(self, ch: TelegramChannel, message: OutboundMessage) -> MagicMock:
        mock_future = MagicMock()
        mock_future.result.return_value = None
        with patch(
            "contrib.channel_telegram.asyncio.run_coroutine_threadsafe",
            return_value=mock_future,
        ) as mock_rcts:
            ch.send(message)
        return mock_rcts

    def test_text_sent_via_event_loop(self):
        ch = self._sending_channel()
        mock_rcts = self._patched_send(ch, OutboundMessage(text="reply"))
        assert mock_rcts.call_count == 1
        ch._app.bot.send_message.assert_called_once_with(chat_id=42, text="reply")

    def test_ogg_audio_sent_as_voice(self):
        ch = self._sending_channel()
        mock_rcts = self._patched_send(ch, OutboundMessage(
            text="reply", audio=b"OGGDATA", audio_mime="audio/ogg",
        ))
        assert mock_rcts.call_count == 2
        ch._app.bot.send_voice.assert_called_once()
        assert ch._app.bot.send_voice.call_args.kwargs["chat_id"] == 42
        ch._app.bot.send_audio.assert_not_called()

    def test_other_audio_sent_as_audio_file(self):
        ch = self._sending_channel()
        mock_rcts = self._patched_send(ch, OutboundMessage(
            text="reply", audio=b"WAVDATA", audio_mime="audio/wav",
        ))
        assert mock_rcts.call_count == 2
        ch._app.bot.send_audio.assert_called_once()
        ch._app.bot.send_voice.assert_not_called()

    def test_an_undeliverable_send_raises(self, caplog):
        """A send that never reaches Telegram raises, and says so once per
        attempt.

        A send that cannot fail leaves the agent loop and the scheduler
        both recording a message that went nowhere, so the reply is lost
        with no error anywhere.
        """
        ch = self._sending_channel()
        mock_future = MagicMock()
        mock_future.result.side_effect = TimeoutError("no reply")
        with caplog.at_level(logging.WARNING, logger="contrib.channel_telegram"):
            with patch("contrib.channel_telegram.time.sleep"), patch(
                "contrib.channel_telegram.asyncio.run_coroutine_threadsafe",
                return_value=mock_future,
            ) as mock_rcts:
                with pytest.raises(RuntimeError, match="send_message"):
                    ch.send(OutboundMessage(text="reply"))
        assert mock_rcts.call_count == SEND_ATTEMPTS
        assert len(caplog.records) == SEND_ATTEMPTS

    def test_a_send_that_fails_first_still_gets_through(self):
        """One failed attempt is not a lost message: a later attempt that
        succeeds delivers it and send() returns normally."""
        ch = self._sending_channel()
        failed = MagicMock()
        failed.result.side_effect = TimeoutError("no reply")
        delivered = MagicMock()
        delivered.result.return_value = None
        with patch("contrib.channel_telegram.time.sleep"), patch(
            "contrib.channel_telegram.asyncio.run_coroutine_threadsafe",
            side_effect=[failed, failed, delivered],
        ) as mock_rcts:
            ch.send(OutboundMessage(text="reply"))
        assert mock_rcts.call_count == 3
        assert ch._app.bot.send_message.call_count == 3

    def test_each_attempt_builds_its_own_payload(self):
        """A retry cannot re-read a buffer the attempt before it consumed,
        so the coroutine and its payload are built per attempt."""
        ch = self._sending_channel()
        failed = MagicMock()
        failed.result.side_effect = TimeoutError("no reply")
        delivered = MagicMock()
        delivered.result.return_value = None
        with patch("contrib.channel_telegram.time.sleep"), patch(
            "contrib.channel_telegram.asyncio.run_coroutine_threadsafe",
            side_effect=[failed, delivered],
        ):
            ch.send(OutboundMessage(
                text="", audio=b"OGGDATA", audio_mime="audio/ogg",
            ))
        buffers = [c.kwargs["voice"] for c in ch._app.bot.send_voice.call_args_list]
        assert len(buffers) == 2
        assert [b.read() for b in buffers] == [b"OGGDATA", b"OGGDATA"]

    @pytest.mark.parametrize("missing", ["_app", "_loop"])
    def test_send_raises_without_connection(self, missing):
        ch = _make_channel(allowed_users=["1"])
        ch._app = MagicMock()
        ch._loop = MagicMock()
        ch._last_chat_id = 42
        setattr(ch, missing, None)
        with pytest.raises(RuntimeError, match="not connected"):
            ch.send(OutboundMessage(text="reply"))

    def test_send_raises_without_chat(self):
        ch = _make_channel(allowed_users=["1"])
        ch._app = MagicMock()
        ch._loop = MagicMock()
        with pytest.raises(RuntimeError, match="no known private chat"):
            ch.send(OutboundMessage(text="reply"))
        ch._app.bot.send_message.assert_not_called()

    @pytest.mark.parametrize("failure,split", [
        ("text", "hard-cut"), ("text", "newline"), ("file", "hard-cut"),
    ])
    def test_retry_keeps_only_parts_not_confirmed_sent(self, tmp_path, failure, split):
        """Retrying a partial send delivers every text chunk and file once."""
        ch = self._sending_channel()
        first, second = tmp_path / "first.png", tmp_path / "second.png"
        first.write_bytes(b"first")
        second.write_bytes(b"second")
        first_chunk = "a" * (4095 if split == "newline" else 4096)
        text = first_chunk + ("\n" if split == "newline" else "") + "b" * 4096
        message = OutboundMessage(text=text, attachments=[first, second])
        delivered = MagicMock()
        failed = MagicMock()
        failed.result.side_effect = RuntimeError("network down")
        successes = 1 if failure == "text" else 3
        with patch("contrib.channel_telegram.time.sleep"), patch(
            "contrib.channel_telegram.asyncio.run_coroutine_threadsafe",
            side_effect=[delivered] * successes + [failed] * SEND_ATTEMPTS,
        ):
            with pytest.raises(RuntimeError, match="network down"):
                ch.send(message)
        assert message.text == ("b" * 4096 if failure == "text" else "")
        assert message.attachments == ([first, second] if failure == "text" else [second])
        initial_text = [c.kwargs["text"] for c in ch._app.bot.send_message.call_args_list]
        assert initial_text[0] == first_chunk
        assert initial_text.count(first_chunk) == 1
        ch._app.bot.reset_mock()
        self._patched_send(ch, message)
        assert [c.kwargs["text"] for c in ch._app.bot.send_message.call_args_list] == (
            ["b" * 4096] if failure == "text" else []
        )
        assert [c.kwargs["filename"] for c in ch._app.bot.send_document.call_args_list] == (
            ["first.png", "second.png"] if failure == "text" else ["second.png"]
        )
        assert message.text == "" and message.attachments == []


class TestStop:
    def test_stop_noop_before_start(self):
        ch = _make_channel(allowed_users=["1"])
        ch.stop()


def _update(user_id: str, chat_id: int | None = 99) -> MagicMock:
    update = MagicMock()
    update.effective_message = MagicMock()
    update.effective_user = MagicMock()
    update.effective_user.id = user_id
    if chat_id is None:
        update.effective_chat = None
    else:
        update.effective_chat = MagicMock()
        update.effective_chat.id = chat_id
    return update


class TestDocuments:
    @pytest.mark.parametrize("mime_type,file_name,is_image", [
        ("image/png", "../../screenshot.png", True),
        ("image/jpeg", "/outside/photo.bin", True),
        ("application/pdf", "../../notes.pdf", False),
        (None, "../../untyped.png", False),
    ])
    @pytest.mark.parametrize("caption", [None, "describe this"])
    def test_document_mime_routes_saved_file(
        self, mime_type: str | None, file_name: str, is_image: bool,
        caption: str | None, tmp_path: Path,
    ) -> None:
        """MIME determines image routing; captions and safe inbox names survive."""
        ch = _make_channel()
        update = _update("1")
        update.effective_message.caption = caption
        doc = update.effective_message.document
        doc.mime_type = mime_type
        doc.file_name = file_name
        data = b"downloaded document"

        async def save_file(path: str) -> None:
            Path(path).write_bytes(data)

        file = MagicMock()
        file.download_to_drive = AsyncMock(side_effect=save_file)
        doc.get_file = AsyncMock(return_value=file)

        asyncio.run(ch._on_document(update, None))

        message = ch.receive()
        assert message is not None
        dest = tmp_path / "workspace" / "shared" / "inbox" / Path(file_name).name
        assert dest.read_bytes() == data
        assert message.images == ([dest] if is_image else [])
        assert message.attachments == ([] if is_image else [dest])
        placeholder = "(sent a photo)" if is_image else f"[document: {file_name}]"
        assert message.text == (caption or placeholder)


class TestAcceptRecordsChatOnlyForAllowedSenders:
    """Unauthorised updates cannot change the remembered reply target;
    check the allow-list before recording a chat."""

    def test_allowed_sender_records_chat(self):
        ch = _make_channel(allowed_users=["1"])
        assert ch._accept(_update("1", chat_id=99)) == "1"
        assert ch._last_chat_id == 99

    @pytest.mark.parametrize("allowed_users", [["1"], []])
    def test_stranger_is_dropped_and_records_nothing(self, allowed_users, caplog):
        """A refused sender is named once at INFO without changing the reply target."""
        ch = _make_channel(allowed_users=allowed_users)
        with caplog.at_level(logging.INFO, logger="contrib.channel_telegram"):
            assert ch._accept(_update("666", chat_id=1234)) is None
        assert ch._last_chat_id is None
        assert len(caplog.records) == 1
        record = caplog.records[0]
        assert record.name == "contrib.channel_telegram"
        assert record.levelno == logging.INFO
        assert "666" in record.getMessage()

    def test_stranger_cannot_hijack_an_established_chat(self):
        ch = _make_channel(allowed_users=["1"])
        ch._accept(_update("1", chat_id=99))
        assert ch._accept(_update("666", chat_id=1234)) is None
        assert ch._last_chat_id == 99

    def test_update_without_chat_does_not_blank_a_good_value(self):
        ch = _make_channel(allowed_users=["1"])
        ch._accept(_update("1", chat_id=99))
        ch._accept(_update("1", chat_id=None))
        assert ch._last_chat_id == 99

    def test_missing_message_or_user_is_dropped(self):
        ch = _make_channel(allowed_users=["1"])
        no_msg = _update("1")
        no_msg.effective_message = None
        assert ch._accept(no_msg) is None
        no_user = _update("1")
        no_user.effective_user = None
        assert ch._accept(no_user) is None
        assert ch._last_chat_id is None


class TestChatIdSurvivesRestart:
    """Persist the direct-chat target so scheduled delivery can resume
    after a restart before any new input arrives."""

    def test_chat_id_is_persisted_and_reloaded(self, tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()

        ch = _make_channel(allowed_users=["1"], workspace=workspace)
        assert ch._last_chat_id is None
        ch._remember_chat_id(4242)

        restarted = _make_channel(allowed_users=["1"], workspace=workspace)
        assert restarted._last_chat_id == 4242

    def test_a_damaged_state_file_is_not_fatal(self, tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "channel-telegram.json").write_text("{not json")

        ch = _make_channel(allowed_users=["1"], workspace=workspace)
        assert ch._last_chat_id is None


class TestPollingThread:
    def test_worker_thread_has_an_event_loop_when_polling_starts(self):
        """The polling worker initialises the event loop required by
        run_polling."""
        import asyncio
        import threading

        ch = _make_channel(allowed_users=["1"])
        seen: dict[str, object] = {}

        def fake_run_polling(**kwargs: object) -> None:
            try:
                seen["loop"] = asyncio.get_event_loop()
            except RuntimeError as e:
                seen["error"] = e

        ch._app = MagicMock()
        ch._app.run_polling.side_effect = fake_run_polling
        thread = threading.Thread(target=ch._poll_forever)
        thread.start()
        thread.join(timeout=5)

        assert "error" not in seen, seen.get("error")
        assert isinstance(seen["loop"], asyncio.AbstractEventLoop)


class TestSlashCommands:
    """Telegram slash commands reach the runtime text handler, with bot
    suffixes removed."""

    def test_text_handler_does_not_exclude_commands(self):
        from telegram.ext import MessageHandler, filters

        MessageHandler.reset_mock()
        ch = _make_channel(allowed_users=["1"])
        ch.start()
        ch.stop()

        # filters.TEXT & ~filters.COMMAND is a different object from
        # filters.TEXT, so registering the bare filter is what this checks.
        text_filters = [c.args[0] for c in MessageHandler.call_args_list]
        assert filters.TEXT in text_filters

    @pytest.mark.parametrize("text, expected", [
        ("/help@faffbot", "/help"),
        ("/model@faffbot main gpt-4o", "/model main gpt-4o"),
        ("/help", "/help"),
        ("email me@example.com", "email me@example.com"),
    ])
    def test_group_command_suffix_is_stripped(self, text, expected):
        assert _normalise_command(text) == expected

    @pytest.mark.parametrize("text, expected", [
        ("/start", "/help"),
        ("/start@faffbot", "/help"),
        ("/started", "/started"),
        ("start", "start"),
    ])
    def test_start_button_is_answered_with_help(self, text, expected):
        """Telegram's Start button sends /start, which maps to /help."""
        assert _normalise_command(text) == expected


class TestGroupMessagesAreMarked:
    """A group reply is read by everyone in the group, so the loop keeps
    group conversations apart from the owner's direct one. The channel is
    what knows which is which."""

    @pytest.mark.parametrize("chat_type,expected", [
        ("private", None),
        ("group", "-100"),
        ("supergroup", "-100"),
        ("channel", None),
    ])
    def test_group_id_follows_chat_type(self, chat_type, expected):
        update = _update("1", chat_id=-100)
        update.effective_chat.type = chat_type
        assert _group_id(update) == expected

    def test_no_chat_is_not_a_group(self):
        assert _group_id(_update("1", chat_id=None)) is None


class TestAnnouncementsNeverGoToAGroup:
    """Only private chats become announcement targets; group replies carry
    their own room."""

    def _sending_channel(self) -> TelegramChannel:
        ch = _make_channel(allowed_users=["1"])
        ch._app = MagicMock()
        ch._loop = MagicMock()
        return ch

    def _chat_ids(self, ch: TelegramChannel, message: OutboundMessage) -> list[int]:
        mock_future = MagicMock()
        mock_future.result.return_value = None
        with patch(
            "contrib.channel_telegram.asyncio.run_coroutine_threadsafe",
            return_value=mock_future,
        ):
            ch.send(message)
        return [c.kwargs["chat_id"] for c in ch._app.bot.send_message.call_args_list]

    def test_a_group_message_does_not_become_the_announcement_target(self):
        ch = _make_channel(allowed_users=["1"])
        private = _update("1", chat_id=99)
        private.effective_chat.type = "private"
        group = _update("1", chat_id=-100)
        group.effective_chat.type = "supergroup"
        ch._accept(private)
        ch._accept(group)
        assert ch._last_chat_id == 99

    def test_a_reply_goes_to_its_room_and_an_announcement_to_the_private_chat(self):
        ch = self._sending_channel()
        ch._last_chat_id = 99
        assert self._chat_ids(ch, OutboundMessage(text="for the room", group_id="-100")) == [-100]
        assert self._chat_ids(ch, OutboundMessage(text="for you")) == [-100, 99]

    def test_a_reply_to_a_room_needs_no_private_chat(self):
        ch = self._sending_channel()
        assert self._chat_ids(ch, OutboundMessage(text="hi", group_id="-100")) == [-100]
