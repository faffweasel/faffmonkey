import codecs
import errno
import os
import pty
import re
import select
import socket
import stat
import subprocess
import sys
import termios
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from faffmonkey.seams.channel import Channel
from faffmonkey.seams.channel_cli import CLIChannel
from faffmonkey.seams.channel_noop import NoopChannel
from faffmonkey.types import InboundMessage, OutboundMessage


@dataclass
class Screen:
    width: int
    rows: list[str] = field(default_factory=lambda: [""])
    row: int = 0
    column: int = 0
    pending: str = ""

    def feed(self, text: str) -> None:
        self.pending += text
        while self.pending:
            char = self.pending[0]
            if char == "\x1b":
                match = re.match(r"\x1b\[(K|\d*A)", self.pending)
                if match is None:
                    assert re.fullmatch(r"\x1b(?:\[\d*)?", self.pending), repr(self.pending)
                    return
                command = match[1]
                if command == "K":
                    self.rows[self.row] = self.rows[self.row][:self.column]
                else:
                    self.row = max(0, self.row - int(command[:-1] or "1"))
                self.pending = self.pending[match.end():]
                continue
            self.pending = self.pending[1:]
            if char == "\r":
                self.column = 0
            elif char == "\n":
                self.row += 1
                self.column = min(self.column, self.width - 1)
            elif char == "\b":
                self.column = max(0, self.column - 1)
            else:
                assert char.isprintable(), f"unsupported terminal output: {char!r}"
                if self.column == self.width:
                    self.row += 1
                    self.column = 0
                while len(self.rows) <= self.row:
                    self.rows.append("")
                line = self.rows[self.row].ljust(self.column)
                self.rows[self.row] = line[:self.column] + char + line[self.column + 1:]
                self.column += 1
            while len(self.rows) <= self.row:
                self.rows.append("")

    @property
    def lines(self) -> list[str]:
        end = len(self.rows)
        while end > self.row + 1 and not self.rows[end - 1]:
            end -= 1
        return self.rows[:end]


@contextmanager
def cli_home() -> Iterator[Path]:
    # Darwin's Unix socket pathname limit includes the entire data root.
    with TemporaryDirectory(prefix="fc-", dir="/tmp") as directory:
        home = Path(directory)
        (home / "state").mkdir()
        (home / "workspace").mkdir()
        yield home


class ChatClient:
    def __init__(self, home: Path, width: int = 100) -> None:
        self.screen = Screen(width)
        self.decoder = codecs.getincrementaldecoder("utf-8")()
        self.eof = False
        self.master, self.slave = pty.openpty()
        termios.tcsetwinsize(self.slave, (24, width))
        env = os.environ.copy()
        env.update(FAFF_HOME=str(home), HOME=str(home), PYTHONDONTWRITEBYTECODE="1")
        try:
            self.process = subprocess.Popen(
                [sys.executable, "-m", "faffmonkey.cli", "chat", "--state-dir", str(home / "state")],
                stdin=self.slave, stdout=self.slave, stderr=self.slave,
                cwd=Path(__file__).parents[1] / "src", env=env,
                start_new_session=True,
            )
        except BaseException:
            os.close(self.master)
            os.close(self.slave)
            raise

    def __enter__(self) -> "ChatClient":
        return self

    def __exit__(self, *exc: object) -> None:
        try:
            if self.process.poll() is None:
                self.process.terminate()
                try:
                    self.process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=3)
        finally:
            if self.slave >= 0:
                os.close(self.slave)
            os.close(self.master)

    def type(self, text: str) -> None:
        os.write(self.master, text.encode())

    def read(self, timeout: float = 0.05) -> None:
        if self.eof or not select.select([self.master], [], [], timeout)[0]:
            return
        try:
            data = os.read(self.master, 65536)
        except OSError as exc:
            if exc.errno != errno.EIO:
                raise
            data = b""
        if not data:
            self.eof = True
        self.screen.feed(self.decoder.decode(data, final=self.eof))

    def expect(self, *lines: str) -> None:
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            self.read()
            if self.screen.lines == list(lines):
                return
            if self.eof:
                break
        pytest.fail(f"expected screen {list(lines)!r}, got {self.screen.lines!r}")

    def finish(self) -> int:
        deadline = time.monotonic() + 3
        while self.process.poll() is None and time.monotonic() < deadline:
            self.read()
        result = self.process.wait(timeout=max(0.01, deadline - time.monotonic()))
        # Darwin can discard unread output when the last slave descriptor closes.
        while not self.eof and select.select([self.master], [], [], 0)[0]:
            self.read(0)
        os.close(self.slave)
        self.slave = -1
        deadline = time.monotonic() + 1
        while not self.eof and time.monotonic() < deadline:
            self.read()
        assert self.eof, "client exited without closing its terminal"
        assert self.screen.pending == ""
        return result


@contextmanager
def hosted_cli(home: Path) -> Iterator[Channel]:
    channel = CLIChannel(state_dir=home / "state")
    try:
        channel.start()
        assert isinstance(channel, Channel)
        assert not channel.is_closed()
        yield channel
    finally:
        channel.stop()


def receive_line(channel: Channel) -> InboundMessage:
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        message = channel.receive()
        if message is not None:
            return message
        time.sleep(0.01)
    pytest.fail("CLI channel received no line from faff chat")


def test_screen_models_redraws_and_wrapping() -> None:
    """Screen assertions preserve prompt spaces and interpret cursor movement across wraps."""
    screen = Screen(8)
    screen.feed("you> abcx")
    assert screen.lines == ["you> abc", "x"]
    screen.feed("\r\x1b[K\x1b[1")
    screen.feed("A\r\x1b[Kagent> x\r\nyou> abc")
    assert screen.lines == ["agent> x", "you> abc"]
    screen.feed("\b\x1b[K")
    assert screen.lines == ["agent> x", "you> ab"]


def test_clients_share_sent_lines_and_agent_replies(capsys) -> None:
    """Every client shows a submitted line and its reply above a separate prompt."""
    with cli_home() as home, hosted_cli(home) as channel, ChatClient(home) as a, ChatClient(home) as b:
        a.expect("you> ")
        b.expect("you> ")
        assert channel.receive() is None
        a.type("hello\r")
        message = receive_line(channel)
        assert message.text == "hello"
        assert message.channel_id == "cli"
        assert channel.is_allowed(message.sender_id)
        channel.send(OutboundMessage(text="hi there"))
        a.expect("you> hello", "agent> hi there", "you> ")
        b.expect("you> hello", "agent> hi there", "you> ")
        assert capsys.readouterr().out == ""


@pytest.mark.parametrize(("draft", "text"), [("", "job reminder"), ("remind me to", "buy milk")], ids=["at-prompt", "mid-line"])
def test_unsolicited_message_preserves_the_input_line(draft: str, text: str) -> None:
    """Unsolicited output appears above the prompt without discarding unfinished input."""
    with cli_home() as home, hosted_cli(home) as channel, ChatClient(home) as client:
        client.expect("you> ")
        client.type(draft)
        client.expect(f"you> {draft}")
        channel.send(OutboundMessage(text=text))
        client.expect(f"agent> {text}", f"you> {draft}")
        client.type(" now\r")
        assert receive_line(channel).text == draft + " now"


def test_other_clients_submitted_lines_preserve_a_draft() -> None:
    """A peer's submitted line leaves another client's unfinished line editable."""
    with cli_home() as home, hosted_cli(home) as channel, ChatClient(home) as a, ChatClient(home) as b:
        a.expect("you> ")
        b.expect("you> ")
        b.type("draft")
        b.expect("you> draft")
        a.type("hello\r")
        assert receive_line(channel).text == "hello"
        b.expect("you> hello", "you> draft")
        b.type(" done\r")
        assert receive_line(channel).text == "draft done"


@pytest.mark.parametrize(("width", "typed", "before", "backspaces", "edited"), [
    (32, "milkx", ["you> milkx"], "\x7f", "milk"),
    (16, "abcdefghijkl", ["you> abcdefghijk", "l"], "\x7f\x7f", "abcdefghij"),
])
def test_line_editing_ignores_arrows_and_erases_across_wraps(width, typed, before, backspaces, edited):
    """Backspace edits the displayed and submitted line across wraps; arrows insert nothing."""
    with cli_home() as home, hosted_cli(home) as channel, ChatClient(home, width) as client:
        client.expect("you> ")
        client.type(typed)
        client.expect(*before)
        client.type(backspaces)
        client.expect(f"you> {edited}")
        client.type("\x1b[DZ\r")
        assert receive_line(channel).text == edited + "Z"


def test_send_shows_and_consumes_text_and_attachments() -> None:
    """A successful send consumes all parts after displaying text and each attachment separately."""
    with cli_home() as home, hosted_cli(home) as channel, ChatClient(home) as client:
        client.expect("you> ")
        paths = [home / "workspace/one.txt", home / "workspace/two.txt"]
        for path in paths:
            path.write_text("attachment")
        message = OutboundMessage(text="here you go", attachments=list(paths))
        channel.send(message)
        assert message.text == ""
        assert message.attachments == []
        client.expect("agent> here you go", *(f"  [attachment: {path}]" for path in paths), "you> ")


def test_offline_delivery_is_consumed_and_shown_to_only_the_next_client() -> None:
    """An offline message is consumed by send and drained once by the next connection."""
    with cli_home() as home, hosted_cli(home) as channel:
        attachment = home / "workspace/note.txt"
        attachment.write_text("note")
        message = OutboundMessage(text="held reminder", attachments=[attachment])
        channel.send(message)
        assert message.text == ""
        assert message.attachments == []
        with ChatClient(home) as first:
            first.expect("agent> held reminder", f"  [attachment: {attachment}]", "you> ")
            with ChatClient(home) as second:
                second.expect("you> ")
                channel.send(OutboundMessage(text="live follow-up"))
                second.expect("agent> live follow-up", "you> ")


@pytest.mark.parametrize("quit_key", ["\x04", "\x03"], ids=["ctrl-d", "ctrl-c"])
def test_client_quits_without_closing_the_channel(quit_key: str) -> None:
    """A local quit exits successfully while the channel continues accepting new clients."""
    with cli_home() as home, hosted_cli(home) as channel:
        with ChatClient(home) as client:
            client.expect("you> ")
            client.type("not sent")
            client.expect("you> not sent")
            client.type(quit_key)
            assert client.finish() == 0
        assert not channel.is_closed()
        assert channel.receive() is None
        channel.send(OutboundMessage(text="after disconnect"))
        with ChatClient(home) as replacement:
            replacement.expect("agent> after disconnect", "you> ")
            replacement.type("still here\r")
            assert receive_line(channel).text == "still here"


def test_dead_client_does_not_fail_delivery_to_a_survivor() -> None:
    """A disconnected client cannot make a send fail or prevent delivery to a live client."""
    with cli_home() as home, hosted_cli(home) as channel, ChatClient(home) as live:
        live.expect("you> ")
        with ChatClient(home) as gone:
            gone.expect("you> ")
            gone.process.kill()
            gone.finish()
        message = OutboundMessage(text="still delivered")
        channel.send(message)
        assert message.text == ""
        assert message.attachments == []
        live.expect("agent> still delivered", "you> ")


def test_stop_notifies_every_client_and_closes_the_channel() -> None:
    """Stopping the host closes the channel and makes every client report failure on its own line."""
    with cli_home() as home, hosted_cli(home) as channel, ChatClient(home) as a, ChatClient(home) as b:
        a.expect("you> ")
        b.expect("you> ")
        b.type("unfinished")
        b.expect("you> unfinished")
        channel.stop()
        assert channel.is_closed()
        for client in (a, b):
            assert client.finish() != 0
            assert "faff run stopped." in client.screen.lines


def test_chat_reports_a_missing_socket() -> None:
    """A missing socket gives an actionable error and a nonzero client exit."""
    with cli_home() as home:
        with ChatClient(home) as client:
            assert client.finish() != 0
            assert "faff run is not running." in client.screen.lines


def test_chat_reports_a_socket_without_a_listener() -> None:
    """A leftover socket without a listener gives the same actionable failure as a missing socket."""
    with cli_home() as home:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as leftover:
            leftover.bind(str(home / "state/cli.sock"))
        with ChatClient(home) as client:
            assert client.finish() != 0
            assert "faff run is not running." in client.screen.lines


def test_start_replaces_a_leftover_file_with_a_private_socket() -> None:
    """Startup replaces a leftover path with an owner-only socket accepting client input."""
    with cli_home() as home:
        path = home / "state/cli.sock"
        path.write_text("left after interruption")
        with hosted_cli(home) as channel:
            assert path.is_socket()
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
            with ChatClient(home) as client:
                client.expect("you> ")
                client.type("connected\r")
                assert receive_line(channel).text == "connected"


class TestNoopChannel:
    def test_is_allowed_always_false(self):
        ch = NoopChannel()
        assert ch.is_allowed("anyone") is False
        assert ch.is_allowed("") is False
