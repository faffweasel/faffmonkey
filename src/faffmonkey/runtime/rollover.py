from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from faffmonkey.runtime.session import MAIN_SESSION_KEY, SessionStore
from faffmonkey.runtime.tokens import count_tokens
from faffmonkey.types import Message


@dataclass
class Chunk:
    date: str
    text: str
    through: str


def build_chunks(
    messages: list[Message], timezone: ZoneInfo, max_tokens: int,
) -> list[Chunk]:
    """Chunk timestamp-ordered conversation text by local date and token budget."""
    chunks: list[Chunk] = []
    current: Chunk | None = None
    for message in messages:
        if (message.role not in ("user", "assistant")
                or not message.content or message.timestamp is None):
            continue
        local = datetime.fromisoformat(message.timestamp).astimezone(timezone)
        date = local.date().isoformat()
        text = f"[{local:%Y-%m-%d %H:%M}] {message.role}: {message.content}"
        oversized = count_tokens(text) > max_tokens
        if current is not None:
            combined = f"{current.text}\n{text}"
            if (current.date == date and not oversized
                    and count_tokens(combined) <= max_tokens):
                current.text = combined
                current.through = message.timestamp
                continue
            chunks.append(current)
        current = Chunk(date=date, text=text, through=message.timestamp)
        if oversized:
            chunks.append(current)
            current = None
    if current is not None:
        chunks.append(current)
    return chunks


def main_session_chunks(
    store: SessionStore, since: str, timezone: ZoneInfo, max_tokens: int,
) -> list[Chunk]:
    """Build unsettled chunks across the live and retired main sessions."""
    return build_chunks(
        store.get_messages_since(MAIN_SESSION_KEY, since), timezone, max_tokens,
    )
