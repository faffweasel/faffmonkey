from pathlib import Path
from typing import Protocol, runtime_checkable

from faffmonkey.types import InboundMessage, OutboundMessage


def inbox_path(inbox: Path, filename: str | None, file_id: str | int) -> Path:
    """Keep an upload's name, adding its id before the extension if taken."""
    # Path(...).name strips any directory part: the filename is
    # remote-controlled.
    safe_name = Path(filename).name if filename else ""
    # Path("..").name is "..", not "", so it needs its own check or
    # the destination resolves to the inbox's parent.
    if safe_name in ("..", "."):
        safe_name = ""
    dest = inbox / (safe_name or f"doc_{file_id}")
    if dest.exists():
        dest = dest.with_name(f"{dest.stem}_{file_id}{dest.suffix}")
    return dest


def failed_download(text: str | None, what: str) -> str:
    note = f"(sent {what}, which could not be downloaded)"
    return f"{text}\n{note}" if text and text.strip() else note


@runtime_checkable
class Channel(Protocol):
    def start(self) -> None:
        """Bring the channel up and RETURN.

        Must not block. A channel that needs its own event loop runs it on
        an internal thread and returns once the channel is usable.
        """
        ...

    def stop(self) -> None: ...

    def receive(self) -> InboundMessage | None:
        """Return the next message, or None if there is nothing right now.

        None means "nothing yet", never "we are finished". Use is_closed()
        to signal that the channel is done.
        """
        ...

    def send(self, message: OutboundMessage) -> None:
        """Deliver the message, or raise if it could not be delivered.

        Channels started by `faff run` from `state/config.json` `channels`
        must remove each text chunk and attachment from the message as it
        is confirmed sent. On success, its text and attachments are empty.
        The scheduler retries a kept one-off delivery with the same message
        after a raise, so a retry must send only the parts not confirmed
        sent. Audio is outside this retry contract.

        Both callers record a failure and neither lets it escape, so a
        channel that swallows its own send errors reports every dropped
        message as delivered.
        """
        ...

    def is_allowed(self, sender_id: str) -> bool: ...

    def is_closed(self) -> bool:
        """True once the channel is finished and will produce no more input."""
        ...
