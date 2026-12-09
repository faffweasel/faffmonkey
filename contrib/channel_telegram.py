import asyncio
import io
import json
import logging
import os
import queue
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

from telegram import Update
from telegram.ext import (
    Application,
    MessageHandler,
    filters,
)

from faffmonkey.runtime.loop import SLASH_COMMANDS
from faffmonkey.seams.channel import failed_download, inbox_path
from faffmonkey.types import InboundMessage, OutboundMessage

logger = logging.getLogger(__name__)

TELEGRAM_MAX_LENGTH = 4096
# Telegram rate-limits, has outages and returns 5xx, and the library
# retries get_updates but not the calls that send. One attempt per message
# means any of those loses it outright.
SEND_ATTEMPTS = 3
# Pauses of 20 s then 40 s ride out a network drop of about a minute.
SEND_BACKOFF_BASE = 20.0
# A backstop behind python-telegram-bot's own request timeouts.
SEND_RESULT_TIMEOUT = 50.0


def _split_message(text: str) -> list[str]:
    """Split at the API's 4096-character limit, preferring line then word
    breaks.
    """
    if not text:
        return []
    if len(text) <= TELEGRAM_MAX_LENGTH:
        return [text]
    chunks: list[str] = []
    while text:
        if len(text) <= TELEGRAM_MAX_LENGTH:
            chunks.append(text)
            break
        cut = text.rfind("\n", 0, TELEGRAM_MAX_LENGTH)
        if cut > 0:
            chunks.append(text[:cut])
            text = text[cut + 1:]
            continue
        cut = text.rfind(" ", 0, TELEGRAM_MAX_LENGTH)
        if cut > 0:
            chunks.append(text[:cut])
            text = text[cut + 1:]
            continue
        chunks.append(text[:TELEGRAM_MAX_LENGTH])
        text = text[TELEGRAM_MAX_LENGTH:]
    return chunks


def _group_id(update: Update) -> str | None:
    """The chat id for a group or supergroup, None for a private chat.

    Group conversations get their own session: everyone in the group reads
    the reply, so it must not draw on the owner's direct conversation.
    """
    chat = update.effective_chat
    if chat is None or chat.type not in ("group", "supergroup"):
        return None
    return str(chat.id)


def _normalise_command(text: str, username: str) -> str | None:
    """Telegram sends a group command as /help@botname and the runtime
    matches the bare command, so this bot's name is removed. A command
    addressed to another bot returns None and is dropped.

    /start is what the Start button sends on first contact and the
    runtime has no such command, so it maps to /help.
    """
    if not text.startswith("/"):
        return text
    head, sep, rest = text.partition(" ")
    head, addressed, target = head.partition("@")
    if addressed and target.lower() != username.lower():
        return None
    if head == "/start":
        head = "/help"
    return head + sep + rest


class TelegramChannel:
    channel_id: str = "telegram"

    def __init__(
        self,
        allowed_users: list[str],
        workspace: Path,
    ) -> None:
        token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
        if not token:
            raise RuntimeError("TELEGRAM_BOT_TOKEN not set")
        self._token = token
        self._allowed_users: set[str] = set(allowed_users)
        self._inbox = workspace / "shared" / "inbox"
        # state/ is the workspace's sibling, the same derivation the skill
        # scripts use. The chat id belongs there and not in workspace/, which
        # is the agent's world.
        self._state_path = workspace.parent / "state" / "channel-telegram.json"
        self._queue: queue.Queue[InboundMessage] = queue.Queue()
        self._app: Application | None = None
        self._last_chat_id: int | None = self._load_chat_id()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._closed = False

    def is_allowed(self, sender_id: str) -> bool:
        if not self._allowed_users:
            return False
        return sender_id in self._allowed_users

    async def _capture_loop(self, app: Application) -> None:
        self._loop = asyncio.get_running_loop()
        # The "/" menu in Telegram shows whatever the bot last registered,
        # which for a reused bot is some other project's commands.
        try:
            await app.bot.set_my_commands(
                [(cmd.lstrip("/"), desc) for cmd, desc in SLASH_COMMANDS.items()]
            )
        except Exception:
            logger.warning("could not register the slash-command menu", exc_info=True)
        self._ready.set()

    def _poll_forever(self) -> None:
        # run_polling asks asyncio.get_event_loop() for a loop, and a worker
        # thread has none unless one is set first.
        asyncio.set_event_loop(asyncio.new_event_loop())
        try:
            # stop_signals=None: run_polling is on a worker thread, where
            # signal handlers cannot be registered.
            self._app.run_polling(stop_signals=None)
        except Exception:
            logger.exception("telegram polling stopped")
        finally:
            self._closed = True
            self._ready.set()

    def start(self) -> None:
        """Start polling on a worker thread and return.

        run_polling never returns until shutdown, so it cannot share a
        thread with the caller's receive loop.
        """
        self._app = (
            Application.builder()
            .token(self._token)
            .read_timeout(20.0)
            .post_init(self._capture_loop)
            .build()
        )
        # Commands included: the runtime handles /help, /status and the
        # rest, so ~filters.COMMAND must not filter them out here.
        self._app.add_handler(MessageHandler(filters.TEXT, self._on_text))
        self._app.add_handler(MessageHandler(filters.VOICE | filters.AUDIO, self._on_voice))
        self._app.add_handler(MessageHandler(filters.PHOTO, self._on_photo))
        self._app.add_handler(MessageHandler(filters.Document.ALL, self._on_document))
        self._thread = threading.Thread(
            target=self._poll_forever, daemon=True, name="telegram-polling",
        )
        self._thread.start()
        # Wait for the event loop to exist before returning, so an immediate
        # send() has somewhere to go.
        if not self._ready.wait(timeout=30):
            logger.warning("telegram did not become ready within 30s")

    def stop(self) -> None:
        self._closed = True
        if self._app is not None and self._loop is not None:
            self._loop.call_soon_threadsafe(self._app.stop_running)
        if self._thread is not None:
            self._thread.join(timeout=10)

    def is_closed(self) -> bool:
        return self._closed

    def receive(self) -> InboundMessage | None:
        try:
            return self._queue.get(timeout=1.0)
        except queue.Empty:
            return None

    def _submit(self, make_coro: Callable[[], object], label: str) -> None:
        """Run one bot call on the polling loop, retrying a failed attempt.

        Raises once the attempts are spent: a send that cannot report
        failure leaves the agent loop and the scheduler both recording a
        message that went nowhere.

        make_coro is called per attempt, because a coroutine cannot be
        awaited twice and a payload cannot be read from a spent buffer.
        """
        last: Exception | None = None
        for attempt in range(SEND_ATTEMPTS):
            try:
                future = asyncio.run_coroutine_threadsafe(make_coro(), self._loop)
                try:
                    future.result(timeout=SEND_RESULT_TIMEOUT)
                except TimeoutError:
                    future.cancel()
                    raise
                return
            except Exception as e:
                last = e
                logger.warning(
                    "telegram %s failed (attempt %d/%d): %s",
                    label, attempt + 1, SEND_ATTEMPTS, e,
                )
                if attempt < SEND_ATTEMPTS - 1:
                    time.sleep(SEND_BACKOFF_BASE * (2 ** attempt))
        raise RuntimeError(
            f"telegram {label} failed after {SEND_ATTEMPTS} attempts: {last}"
        )

    def send(self, message: OutboundMessage) -> None:
        if self._app is None or self._loop is None:
            raise RuntimeError("telegram is not connected")
        # A reply goes back to the room it answers. Anything else, which is
        # a cron announcement, goes to the owner's private chat, never to the
        # last group the owner spoke in.
        chat_id = int(message.group_id) if message.group_id else self._last_chat_id
        if chat_id is None:
            raise RuntimeError("telegram has no known private chat")
        # Leave only unconfirmed text and attachments in the message, so a
        # retained cron delivery can resume after a partial send.
        chunks = _split_message(message.text)
        for index, chunk in enumerate(chunks):
            self._submit(
                lambda c=chunk: self._app.bot.send_message(chat_id=chat_id, text=c),
                "send_message",
            )
            message.text = message.text[len(chunk):]
            if index + 1 < len(chunks):
                message.text = message.text[message.text.index(chunks[index + 1]):]
        if message.audio is not None:
            audio = message.audio
            if message.audio_mime == "audio/ogg":
                self._submit(
                    lambda: self._app.bot.send_voice(
                        chat_id=chat_id, voice=io.BytesIO(audio),
                    ),
                    "send_voice",
                )
            else:
                self._submit(
                    lambda: self._app.bot.send_audio(
                        chat_id=chat_id, audio=io.BytesIO(audio),
                        filename="reply.wav",
                    ),
                    "send_audio",
                )
        while message.attachments:
            path = message.attachments[0]
            # Read once, wrap per attempt: a retry cannot re-read a buffer
            # the attempt before it consumed.
            data = Path(path).read_bytes()
            name = Path(path).name
            self._submit(
                lambda d=data, n=name: self._app.bot.send_document(
                    chat_id=chat_id, document=io.BytesIO(d), filename=n,
                ),
                "send_document",
            )
            del message.attachments[0]

    def _load_chat_id(self) -> int | None:
        """Restore the owner's private chat so announcements can arrive
        before the operator speaks after a restart.
        """
        if not self._state_path.is_file():
            return None
        try:
            data = json.loads(self._state_path.read_text())
        except (json.JSONDecodeError, OSError) as e:
            logger.warning("cannot read %s: %s", self._state_path, e)
            return None
        chat_id = data.get("last_chat_id") if isinstance(data, dict) else None
        return chat_id if isinstance(chat_id, int) else None

    def _remember_chat_id(self, chat_id: int) -> None:
        if chat_id == self._last_chat_id:
            return
        self._last_chat_id = chat_id
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._state_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps({"last_chat_id": chat_id}) + "\n")
            os.replace(tmp, self._state_path)
        except OSError as e:
            logger.warning("cannot persist telegram chat id: %s", e)

    def _accept(self, update: Update) -> str | None:
        """Validate the update and return the sender id, or None to drop it.

        The allow-list is checked BEFORE the originating chat is recorded,
        so a stranger's message cannot redirect the owner's replies and cron
        announcements to the stranger's chat.

        A chat id is only overwritten when the update actually carries one,
        so an update without an effective_chat cannot blank a good value.
        """
        if update.effective_message is None or update.effective_user is None:
            return None
        sender_id = str(update.effective_user.id)
        if not self.is_allowed(sender_id):
            logger.info("dropping telegram update from %s", sender_id)
            return None
        if update.effective_chat is not None and _group_id(update) is None:
            self._remember_chat_id(update.effective_chat.id)
        return sender_id

    async def _on_text(self, update: Update, context: object) -> None:
        sender_id = self._accept(update)
        if sender_id is None:
            return
        text = _normalise_command(update.effective_message.text or "", self._app.bot.username)
        if text is None:
            return
        self._queue.put(InboundMessage(
            sender_id=sender_id,
            text=text,
            channel_id=self.channel_id,
            timestamp=datetime.now(timezone.utc),
            group_id=_group_id(update),
        ))

    async def _on_voice(self, update: Update, context: object) -> None:
        sender_id = self._accept(update)
        if sender_id is None:
            return
        voice = update.effective_message.voice or update.effective_message.audio
        if voice is None:
            return
        audio: bytes | None = None
        text = ""
        try:
            file = await voice.get_file()
            audio = bytes(await file.download_as_bytearray())
        except Exception as e:
            logger.warning("failed to download telegram voice message: %s", e)
            text = failed_download(update.effective_message.caption, "a voice message")
        self._queue.put(InboundMessage(
            sender_id=sender_id,
            text=text,
            channel_id=self.channel_id,
            timestamp=datetime.now(timezone.utc),
            group_id=_group_id(update),
            audio=audio,
            audio_mime=(voice.mime_type or "audio/ogg") if audio is not None else None,
        ))

    async def _on_photo(self, update: Update, context: object) -> None:
        sender_id = self._accept(update)
        if sender_id is None:
            return
        if not update.effective_message.photo:
            return
        photo = update.effective_message.photo[-1]
        images: list[Path] = []
        # Metadata, not attributed speech: the placeholder is persisted
        # as the operator's own words, so it must not read as a question
        # they asked.
        text = update.effective_message.caption or "(sent a photo)"
        try:
            file = await photo.get_file()
            self._inbox.mkdir(parents=True, exist_ok=True)
            dest = self._inbox / f"photo_{file.file_unique_id}.jpg"
            await file.download_to_drive(str(dest))
        except Exception as e:
            logger.warning("failed to download telegram photo: %s", e)
            text = failed_download(update.effective_message.caption, "a photo")
        else:
            logger.info("saved photo to %s", dest)
            images.append(dest)
        self._queue.put(InboundMessage(
            sender_id=sender_id,
            text=text,
            channel_id=self.channel_id,
            timestamp=datetime.now(timezone.utc),
            group_id=_group_id(update),
            images=images,
        ))

    async def _on_document(self, update: Update, context: object) -> None:
        sender_id = self._accept(update)
        if sender_id is None:
            return
        doc = update.effective_message.document
        if doc is None:
            return
        is_image = (doc.mime_type or "").startswith("image/")
        placeholder = "(sent a photo)" if is_image else f"[document: {doc.file_name or 'unknown'}]"
        text = update.effective_message.caption or placeholder
        images: list[Path] = []
        attachments: list[Path] = []
        try:
            file = await doc.get_file()
            self._inbox.mkdir(parents=True, exist_ok=True)
            dest = inbox_path(self._inbox, doc.file_name, file.file_unique_id)
            await file.download_to_drive(str(dest))
        except Exception as e:
            logger.warning("failed to download telegram document: %s", e)
            text = failed_download(update.effective_message.caption, doc.file_name or "a file")
        else:
            logger.info("saved document to %s", dest)
            if is_image:
                images.append(dest)
            else:
                attachments.append(dest)
        self._queue.put(InboundMessage(
            sender_id=sender_id,
            text=text,
            channel_id=self.channel_id,
            timestamp=datetime.now(timezone.utc),
            group_id=_group_id(update),
            images=images,
            attachments=attachments,
        ))
