import codecs
import json
import os
import select
import socket
import sys
import termios
import threading
import tty
from datetime import datetime, timezone
from pathlib import Path
from queue import Empty, Queue

from faffmonkey.types import InboundMessage, OutboundMessage


class CLIChannel:
    channel_id: str = "cli"

    def __init__(self, state_dir: Path) -> None:
        self._path = state_dir / "cli.sock"
        self._listener: socket.socket | None = None
        self._clients: dict[socket.socket, bytes] = {}
        self._pending: list[bytes] = []
        self._inbound: Queue[InboundMessage] = Queue()
        self._closed = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._path.unlink(missing_ok=True)
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            listener.bind(str(self._path))
            self._path.chmod(0o600)
            listener.listen()
            listener.settimeout(0.5)
        except BaseException:
            listener.close()
            raise
        self._listener = listener
        self._thread = threading.Thread(target=self._serve, daemon=True, name="cli-socket")
        self._thread.start()

    def stop(self) -> None:
        self._closed.set()
        with self._lock:
            for client in list(self._clients):
                self._disconnect(client)
            if self._listener is not None:
                self._listener.close()
        if self._thread is not None:
            self._thread.join(timeout=2)
        self._path.unlink(missing_ok=True)

    def is_closed(self) -> bool:
        return self._closed.is_set()

    def is_allowed(self, sender_id: str) -> bool:
        return True

    def receive(self) -> InboundMessage | None:
        try:
            return self._inbound.get(timeout=0.1)
        except Empty:
            return None

    def _disconnect(self, client: socket.socket) -> None:
        self._clients.pop(client, None)
        client.close()

    def _broadcast(self, packet: bytes) -> bool:
        delivered = False
        for client in list(self._clients):
            try:
                client.sendall(packet)
                delivered = True
            except OSError:
                self._disconnect(client)
        return delivered

    def send(self, message: OutboundMessage) -> None:
        packet = (json.dumps({
            "kind": "agent", "text": message.text,
            "attachments": [str(path) for path in message.attachments],
        }) + "\n").encode()
        with self._lock:
            if self.is_closed():
                raise RuntimeError("CLI channel is stopped")
            if not self._broadcast(packet):
                self._pending.append(packet)
            message.text = ""
            message.attachments.clear()

    def _serve(self) -> None:
        listener = self._listener
        assert listener is not None
        try:
            while not self.is_closed():
                with self._lock:
                    readers = [listener, *self._clients]
                try:
                    ready, _, _ = select.select(readers, [], [], 0.1)
                except (OSError, ValueError):
                    # A concurrent send can close a client in this snapshot.
                    if self.is_closed():
                        return
                    continue
                with self._lock:
                    if self.is_closed():
                        return
                    for client in ready:
                        if client is listener:
                            connection, _ = listener.accept()
                            connection.settimeout(0.5)
                            self._clients[connection] = b""
                            while self._pending:
                                try:
                                    connection.sendall(self._pending[0])
                                except OSError:
                                    self._disconnect(connection)
                                    break
                                self._pending.pop(0)
                        elif client in self._clients:
                            self._read_client(client)
        except (OSError, ValueError):
            if not self.is_closed():
                self._closed.set()

    def _read_client(self, client: socket.socket) -> None:
        try:
            data = client.recv(65536)
        except OSError:
            data = b""
        if not data:
            self._disconnect(client)
            return
        buffer = self._clients[client] + data
        while b"\n" in buffer:
            line, buffer = buffer.split(b"\n", 1)
            text = json.loads(line)
            self._broadcast((json.dumps({"kind": "user", "text": text}) + "\n").encode())
            self._inbound.put(InboundMessage(
                sender_id="cli-user", text=text, channel_id=self.channel_id,
                timestamp=datetime.now(timezone.utc),
            ))
        if client in self._clients:
            self._clients[client] = buffer


class _Terminal:
    def __init__(self, fd: int) -> None:
        self.fd = fd
        self.draft = ""
        self._escape = ""

    def _clear(self) -> None:
        width = os.get_terminal_size(self.fd).columns
        rows = (len("you> " + self.draft) - 1) // max(1, width)
        sys.stdout.write("\r\x1b[K" + "\x1b[1A\r\x1b[K" * rows)

    def prompt(self) -> None:
        sys.stdout.write("you> " + self.draft)
        sys.stdout.flush()

    def show(self, text: str) -> None:
        self._clear()
        # Only the client emits terminal controls, even for model-written text.
        for line in text.splitlines():
            sys.stdout.write("".join(char for char in line if char.isprintable()) + "\r\n")
        self.prompt()

    def key(self, char: str, connection: socket.socket) -> bool:
        if char in ("\x03", "\x04"):
            sys.stdout.write("\r\n")
            sys.stdout.flush()
            return False
        if self._escape:
            self._escape += char
            if len(self._escape) == 2 and char in "[O":
                return True
            if len(self._escape) == 2 or "@" <= char <= "~":
                self._escape = ""
            return True
        if char == "\x1b":
            self._escape = char
        elif char in ("\r", "\n"):
            self._clear()
            text, self.draft = self.draft, ""
            if text.strip():
                connection.sendall((json.dumps(text) + "\n").encode())
            self.prompt()
        elif char in ("\x7f", "\b"):
            self._clear()
            self.draft = self.draft[:-1]
            self.prompt()
        elif char.isprintable():
            self.draft += char
            sys.stdout.write(char)
            sys.stdout.flush()
        return True

    def stopped(self) -> None:
        self._clear()
        sys.stdout.write("faff run stopped.\r\n")
        sys.stdout.flush()


def run_chat(state_dir: Path) -> int:
    """Display host messages and edit terminal input in one event loop."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        try:
            connection.connect(str(state_dir / "cli.sock"))
        except OSError:
            print("faff run is not running.")
            return 1
        fd = sys.stdin.fileno()
        settings = termios.tcgetattr(fd)
        terminal = _Terminal(fd)
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        buffer = b""
        try:
            tty.setraw(fd)
            terminal.prompt()
            while True:
                ready, _, _ = select.select([connection, fd], [], [])
                if connection in ready:
                    data = connection.recv(65536)
                    if not data:
                        terminal.stopped()
                        return 1
                    buffer += data
                    while b"\n" in buffer:
                        line, buffer = buffer.split(b"\n", 1)
                        packet = json.loads(line)
                        text = ("you> " if packet["kind"] == "user" else "agent> ") + packet["text"]
                        text += "".join(f"\n  [attachment: {path}]" for path in packet.get("attachments", []))
                        terminal.show(text)
                if fd in ready:
                    data = os.read(fd, 4096)
                    if not data:
                        return 0
                    for char in decoder.decode(data):
                        if not terminal.key(char, connection):
                            return 0
        except (OSError, ValueError):
            terminal.stopped()
            return 1
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, settings)
