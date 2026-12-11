from __future__ import annotations

import difflib
import fnmatch
import hashlib
import http.client
import ipaddress
import json
import logging
import lzma
import os
import re
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from faffmonkey import __version__
from faffmonkey.config import DEFAULT_MAX_ATTACHMENT_MIB, Config, ConfigError, MemoryFileLimit, ModelConfig
from faffmonkey.runtime.blocklist import check_blocklist
from faffmonkey.runtime.bootstrap import coordinate_problem, strip_html_comments
from faffmonkey.runtime.ingest import ingest as ingest_content
from faffmonkey.runtime.redaction import contains_secret
from faffmonkey.runtime.retry import (
    MAX_DELAY,
    provider_complete_with_timeout,
    retry_with_fallback,
    run_with_timeout,
)
from faffmonkey.runtime.lint import lint_file
from faffmonkey.runtime.skills import (
    FRONTMATTER_RE,
    SKILL_TIMEOUT,
    declared_actions,
    invoke as skill_invoke,
    load_full as skill_load_full,
    skill_timeout,
    validate_attachment,
)
from faffmonkey.seams.search_provider import NoopSearchProvider, SearchProvider
from faffmonkey.seams.provider import Provider
from faffmonkey.types import (
    DEFAULT_MAX_IMAGE_MIB,
    IMAGE_MIME,
    CompletionRequest,
    CompletionResponse,
    Message,
    ToolCall,
    ToolResult,
)

logger = logging.getLogger(__name__)

MAX_FETCH_BYTES = 50 * 1024
MAX_SAVE_BYTES = 100 * 1024 * 1024
FETCH_TIMEOUT = 30
MAX_REDIRECTS = 5
SHELL_TIMEOUT = 600
FILE_READ_TIMEOUT = 10
DNS_TIMEOUT = 5
MAX_LINES = 2000
MAX_OUTPUT_BYTES = 50 * 1024
MAX_DUMP_BYTES = 1024 * 1024
MAX_DUMP_FILES = 10
MAX_ARCHIVE_MEMBERS = 5000
MAX_ARCHIVE_BYTES = 100 * 1024 * 1024
MIN_FREE_BYTES = 1024 * 1024 * 1024
_CHUNK_SIZE = 64 * 1024
_MAX_MEMORY_BYTES = MAX_OUTPUT_BYTES * 2
_MAX_FILE_READ_BYTES = 10 * 1024 * 1024
_MAX_LIST_ENTRIES = 500
_MAX_SEARCH_RESULTS = 100
_MAX_SEARCH_FILES = 5000
_MAX_SEARCH_LINE_CHARS = 200
_MAX_FILE_READ_CONTENT_BYTES = 100 * 1024
_APPROVAL_TTL = 300
_GLOB_CHARS = frozenset('*?[')
# Sentinel for "this path did not exist when the command was approved".
# Not a possible sha256, so it cannot collide with a real hash.
_ABSENT = "absent"

_BLOCKED_HOSTNAMES = frozenset({
    "localhost",
    "metadata.google.internal",
    "metadata.internal",
    "instance-data",
})


def _validate_fetch_url(url: str) -> tuple[str | None, list[str]]:
    """Return (error_reason, resolved_ips).

    error_reason is not None when the URL targets a private/reserved address.
    resolved_ips contains validated IP address strings from DNS resolution.
    """
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return "invalid URL", []

    if parsed.scheme not in ("http", "https"):
        return f"scheme {parsed.scheme!r} is not allowed", []

    hostname = parsed.hostname
    if not hostname:
        return "missing hostname", []

    if hostname.lower().rstrip(".") in _BLOCKED_HOSTNAMES:
        return f"hostname {hostname!r} is blocked", []

    try:
        addrinfos = _getaddrinfo_with_timeout(hostname, parsed.port or 80)
    except socket.gaierror:
        return f"cannot resolve hostname {hostname!r}", []
    except TimeoutError:
        return f"DNS resolution timed out for {hostname!r}", []

    resolved_ips: list[str] = []
    for family, _, _, _, sockaddr in addrinfos:
        ip = ipaddress.ip_address(sockaddr[0])
        check_ips = [ip]
        if isinstance(ip, ipaddress.IPv6Address):
            if ip.ipv4_mapped is not None:
                check_ips.append(ip.ipv4_mapped)
            elif ip in ipaddress.ip_network("64:ff9b::/96"):
                check_ips.append(ipaddress.IPv4Address(ip.packed[-4:]))
        for check_ip in check_ips:
            if not check_ip.is_global or check_ip.is_multicast:
                return f"resolved IP {sockaddr[0]} is blocked: not a public address", []
        resolved_ips.append(sockaddr[0])

    if not resolved_ips:
        return f"no addresses resolved for {hostname!r}", []

    port = parsed.port
    if port is not None and port not in (80, 443, 8080, 8443):
        return f"port {port} is not allowed", []

    return None, resolved_ips


def _make_pinned_connection(resolved_ip: str):
    """Create HTTP/HTTPS connection classes pinned to a pre-resolved IP."""

    class PinnedHTTPConnection(http.client.HTTPConnection):
        def connect(self):
            self.sock = socket.create_connection(
                (resolved_ip, self.port), self.timeout,
            )

    class PinnedHTTPSConnection(http.client.HTTPSConnection):
        def connect(self):
            sock = socket.create_connection(
                (resolved_ip, self.port), self.timeout,
            )
            self.sock = self._context.wrap_socket(
                sock, server_hostname=self.host,
            )

    return PinnedHTTPConnection, PinnedHTTPSConnection


class _PinnedHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, conn_class):
        super().__init__()
        self._conn_class = conn_class

    def http_open(self, req):
        return self.do_open(self._conn_class, req)


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, conn_class):
        super().__init__()
        self._conn_class = conn_class

    def https_open(self, req):
        return self.do_open(self._conn_class, req)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def http_error_302(self, req, fp, code, msg, headers):
        # Keep the raw Location for per-hop validation, including non-HTTP URLs.
        raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)

    http_error_301 = http_error_302
    http_error_303 = http_error_302
    http_error_307 = http_error_302
    http_error_308 = http_error_302


# Secrets, tool permissions and the cron schedule: the files that change
# what the agent is allowed to do. The identity files (SOUL.md, IDENTITY.md,
# USER.md, AGENTS.md, HEARTBEAT.md) and skills/ are deliberately not here;
# they are the agent's own. AGENTS.md carries the rule about asking before
# rewriting SOUL.md or IDENTITY.md, and chmod 444 is the opt-in for a file
# the operator wants frozen.
_PROTECTED_PATHS = frozenset({
    ("state", ".env"),
    ("state", "config.json"),
    ("config", "jobs.json"),
})


def _path_parts(relative_path: str) -> tuple[str, ...]:
    return tuple(part.casefold() for part in Path(relative_path).parts)


def _protected_hint(relative_path: str) -> str:
    """What the agent should do instead. Say plainly that no approval
    unlocks the file: a hint that implies one sends the agent to ask,
    retry, and fail again."""
    if _path_parts(relative_path) == ("config", "jobs.json"):
        return (
            "Cron jobs are managed with the cron-manager skill: "
            "update <id> '<json patch>', add, remove, enable, disable. "
            "File tools never write this file and no approval changes that."
        )
    return (
        "The operator edits this file by hand; ask them to make the "
        "change. No approval unlocks it for file tools."
    )


def _is_protected(relative_path: str) -> bool:
    return _path_parts(relative_path) in _PROTECTED_PATHS


_SMART_QUOTES = str.maketrans({
    "‘": "'", "’": "'",
    "“": '"', "”": '"',
})


def _normalise_fuzzy(text: str) -> str:
    lines = text.split("\n")
    stripped = [line.rstrip() for line in lines]
    return "\n".join(stripped).translate(_SMART_QUOTES)


def _detect_line_ending(raw: bytes) -> bytes:
    crlf = raw.count(b"\r\n")
    cr = raw.count(b"\r") - crlf
    lf = raw.count(b"\n") - crlf
    if crlf >= lf and crlf >= cr and crlf > 0:
        return b"\r\n"
    if cr >= lf and cr > 0:
        return b"\r"
    return b"\n"


def _find_unique(text: str, needle: str) -> int | None:
    first = text.find(needle)
    if first == -1:
        return None
    if text.find(needle, first + 1) != -1:
        return None
    return first


def _find_unique_fuzzy(text: str, needle: str) -> int | None:
    fuzzy_text = _normalise_fuzzy(text)
    fuzzy_needle = _normalise_fuzzy(needle)
    offset = _find_unique(fuzzy_text, fuzzy_needle)
    if offset is None:
        return None
    real_offset = 0
    for line in text.split("\n"):
        stripped_length = len(line.rstrip())
        if offset < stripped_length:
            return real_offset + offset
        if offset == stripped_length:
            return real_offset + len(line)
        offset -= stripped_length + 1
        real_offset += len(line) + 1
    return None


def _count_fuzzy(text: str, needle: str) -> int:
    fuzzy_text = _normalise_fuzzy(text)
    fuzzy_needle = _normalise_fuzzy(needle)
    return fuzzy_text.count(fuzzy_needle)


def _match_length(text: str, needle: str, offset: int) -> int:
    if text[offset:offset + len(needle)] == needle:
        return len(needle)
    needle_lines = _normalise_fuzzy(needle).split("\n")
    matched_lines = text[offset:].split("\n", len(needle_lines) - 1)
    return sum(len(line) + 1 for line in matched_lines[:-1]) + len(needle_lines[-1])


def _unified_diff(old: str, new: str, filename: str) -> str:
    old_lines = old.splitlines(keepends=True)
    new_lines = new.splitlines(keepends=True)
    diff = difflib.unified_diff(old_lines, new_lines, fromfile=filename, tofile=filename)
    return "".join(diff)


@dataclass
class _ArchiveMember:
    name: str
    path: Path
    info: zipfile.ZipInfo | tarfile.TarInfo
    kind: str
    size: int


TOOL_SCHEMAS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "image_view",
            "description": "Answer a question about an image within workspace/ using the configured image understanding model. Returns text.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Image path relative to the workspace root."},
                    "question": {"type": "string", "description": "Question to answer about the image."},
                },
                "required": ["path", "question"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "file_read",
            "description": "Read a file within workspace/. Returns up to `limit` lines starting from `offset`.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative path within workspace."},
                    "offset": {"type": "integer", "description": "Line offset to start reading from (0-based). A negative value counts back from the end.", "default": 0},
                    "limit": {"type": "integer", "description": "Maximum number of lines to return.", "default": MAX_LINES},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "file_send",
            "description": "Send an existing workspace file to the user as an attachment with the reply. Files are sent as they are, within max_attachment_mib.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "File path relative to the workspace root."},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "file_list",
            "description": "List a directory or directory tree within the workspace: relative paths, with / after directories, sizes after files, and modified time in the agent's timezone. Recursive listings collect at most 5000 entries; all listings display at most 500 entries. Use \".\" for the workspace root. Use instead of ls.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Directory path relative to the workspace root.", "default": "."},
                    "recursive": {"type": "boolean", "description": "List the tree below the directory, without following symlinks.", "default": False},
                    "glob": {"type": "string", "description": "Only list files whose name matches, e.g. *.md; omit directories.", "default": ""},
                    "sort": {"type": "string", "enum": ["name", "modified"], "description": "Sort by relative path (default) or modified time, newest first with ties by relative path. If the walk stops at the cap, newest means newest among entries reached.", "default": "name"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "file_write",
            "description": "Write a file, creating directories as needed. Paths are relative to the workspace root (no workspace/ prefix); files for the user go in documents/. To change part of an existing file, use file_edit: overwrite replaces the whole file with the content you send, so every other line is retyped. Post-write lint checks syntax.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Path relative to the workspace root."},
                    "content": {"type": "string", "description": "File content to write."},
                    "mode": {"type": "string", "enum": ["overwrite", "append"], "description": "overwrite (default) replaces the file; append adds the content at the end, creating the file if missing.", "default": "overwrite"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "file_search",
            "description": "Search workspace files recursively for a literal, case-insensitive substring. Returns path:line: text for each match.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "Substring to find."},
                    "path": {"type": "string", "description": "Directory to search, relative to the workspace root.", "default": "."},
                    "glob": {"type": "string", "description": "Only search files whose name matches, e.g. *.md.", "default": ""},
                    "max_results": {"type": "integer", "description": "Maximum matches to return.", "default": _MAX_SEARCH_RESULTS},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "file_copy",
            "description": "Copy a file or directory within the workspace. The destination must not exist. Use instead of cp.",
            "parameters": {
                "type": "object",
                "properties": {
                    "source": {"type": "string", "description": "Path relative to the workspace root."},
                    "destination": {"type": "string", "description": "New path relative to the workspace root; parent directories are created."},
                },
                "required": ["source", "destination"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "archive_extract",
            "description": "Unpack a zip or tar archive (gz, bz2, xz) into a new workspace directory, or list it with list=true. The destination must not exist. Files and directories only; links are skipped. Limits: 5000 entries, 100 MB. Use instead of unzip or tar.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Archive path relative to the workspace root."},
                    "destination": {"type": "string", "description": "New directory relative to the workspace root; required unless listing."},
                    "list": {"type": "boolean", "description": "List members without extracting.", "default": False},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "file_move",
            "description": "Move or rename a file or directory within the workspace. The destination must not exist. Use instead of mv.",
            "parameters": {
                "type": "object",
                "properties": {
                    "source": {"type": "string", "description": "Path relative to the workspace root."},
                    "destination": {"type": "string", "description": "New path relative to the workspace root; parent directories are created."},
                },
                "required": ["source", "destination"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "file_delete",
            "description": "Delete a file or directory within the workspace. A non-empty directory needs recursive=true. Use instead of rm.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Path relative to the workspace root."},
                    "recursive": {"type": "boolean", "description": "Delete a directory and everything in it.", "default": False},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "file_edit",
            "description": "Apply surgical edits to a file within workspace/. Each edit replaces old_text with new_text. Post-write lint checks syntax. Returns unified diff.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative path within workspace."},
                    "edits": {
                        "type": "array",
                        "description": "List of {old_text, new_text} replacements.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "old_text": {"type": "string", "description": "Text to find (must match exactly once)."},
                                "new_text": {"type": "string", "description": "Replacement text."},
                            },
                            "required": ["old_text", "new_text"],
                        },
                    },
                },
                "required": ["path", "edits"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "Search the web via the configured search provider.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search query."},
                    "max_results": {"type": "integer", "description": "Max results.", "default": 5},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_fetch",
            "description": "Fetch a URL: follows up to 5 redirects; return text up to 50KB, or use save_to to save any response (30s timeout).",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "URL to fetch."},
                    "save_to": {
                        "type": "string",
                        "description": "Workspace path to save the raw response (100 MB cap). Creates parent directories and overwrites an existing file.",
                    },
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "shell_exec",
            "description": "Execute a shell command in the workspace root (600s timeout). Paths are relative to the workspace root (no workspace/ prefix). Use only when no other tool can do the job; run a skill's scripts with skill_invoke.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Shell command to execute."},
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "skill_invoke",
            "description": (
                "Run a command from a skill's SKILL.md. Call skill_invoke with "
                "only the skill's name to load its SKILL.md before running any "
                "of its commands, unless that SKILL.md is already in your "
                "current context as a skill_invoke result. This is the only way "
                "to run a skill's scripts; never run them through shell_exec. "
                "Example: name=\"carry-over\", "
                "input=\"done 1 3\". When an argument "
                "contains quotes or JSON, send 'args' instead of 'input'."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Skill name."},
                    "input": {
                        "type": "string",
                        "description": (
                            "The command line exactly as SKILL.md documents it: "
                            "the first word is the action, the rest go to its script. "
                            "Parsed with shell quoting rules, so an argument "
                            "containing a quote character needs 'args'."
                        ),
                        "default": "",
                    },
                    "args": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "The same command already split, action first: "
                            "[\"add\", \"{\\\"id\\\": \\\"x\\\"}\"]. Passed to "
                            "the script untouched, so use this for any "
                            "argument holding JSON, quotes or apostrophes. "
                            "Send either 'input' or 'args', never both."
                        ),
                    },
                },
                "required": ["name"],
            },
        },
    },
]


def _match_existing_case(workspace: Path, relative_path: str) -> str:
    """Component by component, substitute the one existing entry that
    differs from the requested name only by case. The container's
    filesystem is case-sensitive and the model capitalises a name the
    way the user last typed it, so without this a record splits across
    two files differing only by case. Symlinks are never substituted, so the callers' symlink
    refusal still applies to the path they were given."""
    parts = Path(relative_path).parts
    if relative_path.startswith("/") or ".." in parts:
        return relative_path
    current = workspace
    matched: list[str] = []
    for part in parts:
        # The listing, not exists(): on a case-insensitive filesystem
        # exists() says yes to the wrong case and the substitution (and
        # the result message naming the real file) would never happen.
        try:
            entries = {entry.name: entry for entry in current.iterdir()}
        except OSError:
            entries = {}
        if part not in entries:
            siblings = [
                entry for name, entry in entries.items()
                if name.casefold() == part.casefold() and not entry.is_symlink()
            ]
            if len(siblings) == 1:
                part = siblings[0].name
        matched.append(part)
        current = current / part
    return "/".join(matched) if matched else relative_path


def validate_workspace_path(workspace: Path, relative_path: str) -> Path | None:
    if not isinstance(relative_path, str):
        return None
    try:
        relative_path = _match_existing_case(workspace, relative_path)
        resolved = (workspace / relative_path).resolve()
    except (ValueError, OSError):
        return None
    workspace_resolved = workspace.resolve()
    if not str(resolved).startswith(str(workspace_resolved) + "/") and resolved != workspace_resolved:
        return None
    return resolved


def _approval_key(command: str, cwd: str) -> str:
    raw = f"{command}\x00{cwd}"
    return hashlib.sha256(raw.encode()).hexdigest()


_CONTROL_CHAR_RE = re.compile(r"[^\x20-\x7e\n\t]")


def _sanitise_command(command: str) -> str:
    return _CONTROL_CHAR_RE.sub("", command)


def _read_file_with_timeout(path: Path, timeout: float = FILE_READ_TIMEOUT) -> str:
    return run_with_timeout(path.read_text, timeout, "file read")


def _getaddrinfo_with_timeout(hostname: str, port: int, timeout: float = DNS_TIMEOUT) -> list:
    return run_with_timeout(
        lambda: socket.getaddrinfo(hostname, port, proto=socket.IPPROTO_TCP),
        timeout,
        "DNS resolution",
    )


def memory_lines(content: str) -> list[tuple[int, str]]:
    """Count visible, nonblank memory lines with their source line numbers."""
    content = content.replace("\r\n", "\n").replace("\r", "\n")
    return [
        (number, line) for number, line in enumerate(strip_html_comments(content).splitlines(), 1)
        if line.strip()
    ]


def _safe_write_text(path: Path, content: str, append: bool = False) -> None:
    """Overwrite atomically, or append in place with O_APPEND; refuse symlinks."""
    if not append:
        _safe_write_bytes(path, content.encode("utf-8"))
        return
    flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_APPEND
    fd = os.open(str(path), flags, 0o644)
    with os.fdopen(fd, 'w') as f:
        f.write(content)


def _safe_write_bytes(path: Path, content: bytes) -> None:
    """Atomically replace from a same-directory temporary file, preserving mode.

    Refuse unwritable targets and symlinks. A new file is created 0o644
    under the process umask, as an append creates it.
    """
    try:
        target_fd = os.open(path, os.O_WRONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        mode = None
    else:
        try:
            mode = stat.S_IMODE(os.fstat(target_fd).st_mode)
        finally:
            os.close(target_fd)

    temporary = path.with_name(f"tmp{os.urandom(8).hex()}")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(content)
        if mode is not None:
            temporary.chmod(mode)
        if path.is_symlink():
            raise OSError("refusing to overwrite a symlink")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _ignore_symlinks(directory: str, names: list[str]) -> list[str]:
    return [n for n in names if (Path(directory) / n).is_symlink()]


def _contains_protected(relative_dir: str) -> bool:
    parts = _path_parts(relative_dir)
    return any(len(p) > len(parts) and p[:len(parts)] == parts for p in _PROTECTED_PATHS)


def _hash_workspace_path(p: Path) -> str:
    """Hash a workspace file. For symlinks, include the link target in the hash."""
    if p.is_symlink():
        link_target = str(os.readlink(p)).encode()
        content = p.resolve().read_bytes()
        return hashlib.sha256(link_target + b'\x00' + content).hexdigest()
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _extract_workspace_file_hashes(
    command: str, workspace: Path, *, snapshot: bool = False,
) -> dict[str, str] | None:
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|()<>\n")
        lexer.whitespace = " \t\r"
        lexer.whitespace_split = True
        lexer.commenters = ""
        tokens = list(lexer)
    except ValueError:
        tokens = command.split()
    workspace_resolved = workspace.resolve()
    ws_prefix = str(workspace_resolved) + "/"
    hashes: dict[str, str] = {}
    directories = [workspace]
    file_tokens = []
    command_start = True
    token_iter = iter(tokens)
    for token in token_iter:
        if token and all(c in ";&|()\n" for c in token):
            command_start = True
            continue
        if command_start and token == "cd":
            target = next(token_iter, "")
            # Shell expansions and implicit destinations cannot bind approval
            # to a known directory. Snapshot only the preceding file tokens.
            if (
                not target or target.startswith(("~", "-"))
                or "$" in target or "`" in target
                or any(c in target for c in _GLOB_CHARS)
                or all(c in ";&|()<>\n" for c in target)
            ):
                if not snapshot:
                    return None
                break
            targets = []
            for cwd in directories:
                directory = cwd / target
                try:
                    if directory.is_dir():
                        targets.append(directory)
                except (ValueError, OSError):
                    continue
            if not targets:
                if not snapshot:
                    return None
                break
            directories.extend(directory for directory in targets if directory not in directories)
            command_start = False
            continue
        command_start = False
        file_tokens.append(token)
    # Shell grouping and background jobs make each directory a possibility
    # for every named file, including files named before a cd.
    for cwd in directories:
        for token in file_tokens:
            if not token or token.startswith("-"):
                continue
            if any(c in token for c in _GLOB_CHARS):
                if not snapshot and not token.startswith("/"):
                    return None
                if snapshot:
                    pattern = Path(token)
                    glob_directory = cwd
                    if pattern.is_absolute():
                        try:
                            token = str(pattern.relative_to(workspace_resolved))
                        except ValueError:
                            continue
                        glob_directory = workspace
                    for matched in glob_directory.glob(token):
                        if matched.is_file() and matched.resolve().is_relative_to(workspace_resolved):
                            hashes[str(matched)] = _hash_workspace_path(matched)
                    continue
            raw_path = cwd / token
            try:
                candidate = raw_path.resolve()
            except (ValueError, OSError):
                continue
            if not str(candidate).startswith(ws_prefix):
                continue
            if candidate.is_file():
                try:
                    hashes[str(raw_path)] = _hash_workspace_path(raw_path)
                except OSError:
                    continue
            elif not candidate.exists() and (snapshot or "/" in token or "." in token):
                # Record that it was absent so _verify_toctou can compare it.
                # An approval is a promise about the filesystem the command
                # will act on, and a path that did not exist is a stronger
                # reason to re-approve, not a weaker one.
                hashes[str(raw_path)] = _ABSENT
    return hashes


@dataclass
class ApprovalRequired(Exception):
    call: ToolCall
    file_hashes: dict[str, str]


class ToolRegistry:
    def __init__(
        self,
        workspace: Path,
        permissions: dict[str, str],
        shell_preapproved: list[str],
        can_request_approval: bool = False,
        tz: str = "UTC",
        search_provider: SearchProvider | None = None,
        shell_timeout: int = SHELL_TIMEOUT,
        state_dir: Path | None = None,
        memory_limits: dict[str, MemoryFileLimit] | None = None,
        resolve_provider: Callable[[ModelConfig], Provider] | None = None,
        config: Config | None = None,
    ) -> None:
        self._workspace = workspace
        self._state_dir = state_dir
        self._memory_limits = memory_limits or {}
        self._resolve_provider = resolve_provider
        self._config = config
        self._shell_commands = list(config.shell_commands) if config is not None else []
        self._permissions = dict(permissions)
        self._shell_preapproved = list(shell_preapproved)
        self._shell_preapproved_text = ", ".join(f"`{pattern}`" for pattern in self._shell_preapproved)
        self._can_request_approval = can_request_approval
        self._tz = tz
        self._search_provider = search_provider
        self._shell_timeout = shell_timeout
        self._approved: dict[str, tuple[dict[str, str], float]] = {}
        self._cmd_output_counter = 0
        tmp_dir = workspace / "tmp"
        if tmp_dir.is_dir():
            for p in tmp_dir.glob("cmd_output_*.txt"):
                try:
                    n = int(p.stem.split("_", 2)[2])
                    if n > self._cmd_output_counter:
                        self._cmd_output_counter = n
                except (ValueError, IndexError):
                    pass
        self._handlers: dict[str, Callable[[dict], ToolResult]] = {
            "image_view": self._handle_image_view,
            "file_read": self._handle_file_read,
            "file_send": self._handle_file_send,
            "file_list": self._handle_file_list,
            "file_write": self._handle_file_write,
            "file_edit": self._handle_file_edit,
            "file_search": self._handle_file_search,
            "file_copy": self._handle_file_copy,
            "archive_extract": self._handle_archive_extract,
            "file_move": self._handle_file_move,
            "file_delete": self._handle_file_delete,
            "web_search": self._handle_web_search,
            "web_fetch": self._handle_web_fetch,
            "shell_exec": self._handle_shell_exec,
            "skill_invoke": self._handle_skill_invoke,
        }

    def dispatch_timeout(self, call: ToolCall) -> float:
        """The outer dispatch ceiling for this call, above the tool's own
        budget. It must sit above the skill layer's declared timeouts, or
        the loop abandons the thread while the subprocess runs to
        completion and the result is lost and retried at full price.
        """
        margin = 30.0
        if call.name == "skill_invoke" and isinstance(call.arguments, dict):
            name = call.arguments.get("name")
            if isinstance(name, str) and name:
                return skill_timeout(self._workspace / "skills" / name) + margin
            return SKILL_TIMEOUT + margin
        if call.name == "shell_exec":
            return self._shell_timeout + margin
        if call.name == "image_view" and self._config is not None:
            try:
                model = self._config.resolve_model("image_understanding")
            except ConfigError:
                return 120.0
            return margin + sum(
                (1 + entry.retries) * entry.timeout
                + entry.retries * max(entry.max_retry_wait, MAX_DELAY)
                for entry in [model, *self._config.fallback_models]
            )
        return 120.0

    def dispatch(
        self, call: ToolCall, *, approved_file_hashes: dict[str, str] | None = None,
        skill_instructions_loaded: bool = True,
    ) -> ToolResult:
        handler = self._handlers.get(call.name)
        if handler is None:
            return ToolResult(id=call.id, content=f"unknown tool: {call.name}", is_error=True)

        # Belt and braces for the provider's own coercion: a tool call
        # rehydrated from history could still carry a non-object, and
        # `call.arguments | {...}` below raises TypeError on one. An error
        # result lets the model correct itself; an exception reaches the
        # model only as its raw message.
        if not isinstance(call.arguments, dict):
            return ToolResult(
                id=call.id,
                content=f"tool {call.name!r} needs a JSON object for arguments",
                is_error=True,
            )

        if call.name == "shell_exec":
            command = call.arguments.get("command")
            if not isinstance(command, str) or not command:
                return ToolResult(id=call.id, content="missing or invalid 'command' argument", is_error=True)
            command = _sanitise_command(command)
            call.arguments["command"] = command
            if check_blocklist(command):
                logger.warning("blocklisted command: %s", command)
                return ToolResult(
                    id=call.id, content="command blocked by security policy", is_error=True,
                )
            # Ten names are enough to rewrite a command; the cap bounds the
            # refusal's size and work for a command with thousands of parts.
            refused = []
            if self._shell_commands:
                for part in re.split(r";|&&|\|\||\||(?<![<>])&(?!>)|\n", command):
                    words = part.split()
                    if words and words[0] not in self._shell_commands and words[0] not in refused:
                        if len(refused) == 10:
                            refused.append("…")
                            break
                        refused.append(words[0])
            if refused:
                return ToolResult(
                    id=call.id,
                    content=(
                        "shell_exec here runs only these commands: "
                        f"{', '.join(self._shell_commands)}. Refused: {', '.join(refused)}. "
                        "Each part of a command joined by ;, &&, ||, |, & or a newline must start with one of them. "
                        "Use your file, web and skill tools for anything else. "
                        "This command was not run."
                    ),
                    is_error=True,
                )

        perm = self._permissions.get(call.name, "never")
        if perm == "never":
            return ToolResult(id=call.id, content=f"tool {call.name!r} is disabled", is_error=True)

        if perm not in ("never", "ask", "always"):
            logger.warning("unknown permission %r for tool %r, treating as 'never'", perm, call.name)
            return ToolResult(id=call.id, content=f"tool {call.name!r} is disabled", is_error=True)

        if call.name == "skill_invoke" and not skill_instructions_loaded:
            name = call.arguments.get("name")
            if isinstance(name, str) and name and skill_load_full(self._workspace, name) is not None:
                result = self._handle_skill_invoke({"name": name, "_call_id": call.id})
                if call.arguments.get("input") or call.arguments.get("args"):
                    result.content += "\nCommand did not run: read these instructions before retrying.\n"
                return result

        if approved_file_hashes is not None and call.name == "shell_exec":
            current = _extract_workspace_file_hashes(command, self._workspace, snapshot=True) or {}
            for path in sorted(approved_file_hashes.keys() | current.keys()):
                if approved_file_hashes.get(path) != current.get(path):
                    return ToolResult(
                        id=call.id,
                        content=self._wrap_output(f"File changed since approval request: {Path(path).relative_to(self._workspace)}. Request approval again."),
                        is_error=True,
                    )
            cache_hashes = _extract_workspace_file_hashes(command, self._workspace)
            if cache_hashes is not None:
                self._approved[_approval_key(command, str(self._workspace))] = (cache_hashes, time.monotonic())

        if perm == "ask" and approved_file_hashes is None and not self._check_approval(call):
            if self._can_request_approval:
                hashes = (
                    _extract_workspace_file_hashes(call.arguments["command"], self._workspace, snapshot=True)
                    if call.name == "shell_exec" else {}
                )
                raise ApprovalRequired(call, hashes or {})
            # Without an approver nobody refused anything: saying "denied by
            # user" reads as a verdict on this command and invites a retry
            # with a variant, each one a full round-trip.
            if call.name == "shell_exec" and self._shell_preapproved:
                content = (
                    f"shell_exec here runs only single commands matching {self._shell_preapproved_text}; "
                    "no ; & | ` $( > < or newlines; "
                    "this command was not run."
                )
            else:
                content = (
                    f"tool {call.name!r} is not available here; use only the tools you are offered."
                )
            return ToolResult(id=call.id, content=content, is_error=True)

        if call.name == "shell_exec" and perm == "ask":
            toctou_err = self._verify_toctou(call)
            if toctou_err is not None:
                return ToolResult(id=call.id, content=toctou_err, is_error=True)

        return handler(call.arguments | {"_call_id": call.id})

    def offered(self) -> dict[str, str]:
        """Tools this registry can run, with their approval requirements."""
        tools: dict[str, str] = {}
        for schema in TOOL_SCHEMAS:
            name = schema["function"]["name"]
            if name == "web_search" and (
                self._search_provider is None or isinstance(self._search_provider, NoopSearchProvider)
            ):
                continue
            perm = self._permissions.get(name, "never")
            if perm == "always":
                tools[name] = "always"
            elif perm == "ask":
                if self._can_request_approval:
                    tools[name] = "ask"
                elif name == "shell_exec" and self._shell_preapproved:
                    tools[name] = (
                        f"only single commands matching {self._shell_preapproved_text}; "
                        "no ; & | ` $( > < or newlines"
                    )
        if "shell_exec" in tools and self._shell_commands:
            tools["shell_exec"] += f"; commands starting with: {', '.join(self._shell_commands)}"
        return tools

    def schemas(self) -> list[dict]:
        """Advertise only usable tools, keeping schemas and the system
        prompt's tool summary aligned through offered()."""
        offered = self.offered()
        return [
            schema for schema in TOOL_SCHEMAS
            if schema["function"]["name"] in offered
        ]

    def _check_approval(self, call: ToolCall) -> bool:
        if call.name == "shell_exec":
            command = call.arguments["command"]
            if not any(token in command for token in (";", "&", "|", "`", "$(", ">", "<", "\n")):
                for pattern in self._shell_preapproved:
                    if fnmatch.fnmatch(command, pattern):
                        return True

            cwd = str(self._workspace)
            key = _approval_key(command, cwd)
            if key in self._approved:
                _, ts = self._approved[key]
                if time.monotonic() - ts > _APPROVAL_TTL:
                    del self._approved[key]
                else:
                    return True

            return False

        return False

    def _verify_toctou(self, call: ToolCall) -> str | None:
        command = call.arguments.get("command", "")
        cwd = str(self._workspace)
        key = _approval_key(command, cwd)
        entry = self._approved.get(key)
        if not entry:
            return None
        hashes, _ts = entry
        root = self._workspace.resolve()
        for path_str, old_hash in hashes.items():
            p = Path(path_str)
            if old_hash == _ABSENT:
                if not p.exists():
                    continue
                change = "created"
            else:
                try:
                    unchanged = _hash_workspace_path(p) == old_hash
                except OSError:
                    unchanged = False
                if unchanged:
                    continue
                change = "modified"
            del self._approved[key]
            try:
                rel = str(p.relative_to(root))
            except ValueError:
                rel = path_str
            return f"File {change} between approval and execution: {rel}. Re-approve to proceed."
        return None

    def _wrap_output(self, content: str) -> str:
        return ingest_content(content)

    @staticmethod
    def _reap_children(pgid: int) -> None:
        for _ in range(16):
            try:
                pid, _ = os.waitpid(-pgid, os.WNOHANG)
                if pid == 0:
                    break
            except ChildProcessError:
                break

    def _handle_file_list(self, args: dict) -> ToolResult:
        """Directory listing without a shell, so the agent can find the
        names file_read opens without asking to run shell_exec."""
        call_id = args["_call_id"]
        path_str = args.get("path", ".")
        if not isinstance(path_str, str) or not path_str:
            return ToolResult(id=call_id, content="'path' must be a non-empty string", is_error=True)
        sort = args.get("sort", "name")
        if sort not in ("name", "modified"):
            return ToolResult(id=call_id, content="'sort' must be name or modified", is_error=True)
        recursive = args.get("recursive", False)
        if not isinstance(recursive, bool):
            return ToolResult(id=call_id, content="'recursive' must be a boolean", is_error=True)
        glob = args.get("glob", "")
        if not isinstance(glob, str):
            return ToolResult(id=call_id, content="'glob' must be a string", is_error=True)
        resolved = validate_workspace_path(self._workspace, path_str)
        if resolved is None:
            return ToolResult(id=call_id, content=f"path rejected: {self._wrap_output(path_str)}", is_error=True)
        if (self._workspace / path_str).is_symlink():
            return ToolResult(id=call_id, content=f"path rejected: {self._wrap_output(path_str)} is a symlink", is_error=True)
        if not resolved.exists():
            return ToolResult(id=call_id, content=f"not found: {self._wrap_output(path_str)}", is_error=True)
        if not resolved.is_dir():
            return ToolResult(id=call_id, content=f"not a directory: {self._wrap_output(path_str)}", is_error=True)
        entries: list[tuple[Path, os.stat_result | None]] = []
        pending = [resolved]
        capped = False
        while pending and not capped:
            directory = pending.pop()
            try:
                children = sorted(directory.iterdir(), key=lambda entry: entry.name)
            except OSError as e:
                if directory == resolved:
                    return ToolResult(id=call_id, content=f"list error: {self._wrap_output(str(e))}", is_error=True)
                continue
            subdirectories: list[Path] = []
            for entry in children:
                try:
                    info = entry.lstat()
                except OSError:
                    info = None
                if info is not None and stat.S_ISLNK(info.st_mode):
                    continue
                if recursive and info is not None and stat.S_ISDIR(info.st_mode):
                    subdirectories.append(entry)
                if glob and (
                    info is None or not stat.S_ISREG(info.st_mode)
                    or not fnmatch.fnmatch(entry.name, glob)
                ):
                    continue
                if recursive and len(entries) >= _MAX_SEARCH_FILES:
                    capped = True
                    break
                entries.append((entry.relative_to(resolved), info))
            pending.extend(reversed(subdirectories))
        if sort == "modified":
            entries.sort(key=lambda item: (
                item[1] is None,
                -item[1].st_mtime_ns if item[1] is not None else 0,
                item[0].parts,
            ))
        else:
            entries.sort(key=lambda item: item[0].parts)
        lines: list[str] = []
        tz = ZoneInfo(self._tz)
        for name, info in entries[:_MAX_LIST_ENTRIES]:
            if info is None:
                lines.append(str(name))
                continue
            modified = datetime.fromtimestamp(info.st_mtime, tz).strftime("%Y-%m-%d %H:%M")
            if stat.S_ISDIR(info.st_mode):
                lines.append(f"{name}/  {modified}")
            else:
                lines.append(f"{name}  {info.st_size}  {modified}")
        if len(entries) > _MAX_LIST_ENTRIES:
            lines.append(f"[{len(entries) - _MAX_LIST_ENTRIES} more entries not shown]")
        if capped:
            lines.append(f"[stopped after {_MAX_SEARCH_FILES} entries; narrow the path or glob]")
        if not lines:
            return ToolResult(id=call_id, content="(no entries)" if recursive or glob else "(empty directory)")
        return ToolResult(id=call_id, content=self._wrap_output("\n".join(lines)))

    def _handle_image_view(self, args: dict) -> ToolResult:
        call_id = args["_call_id"]
        path_str = args.get("path")
        if not isinstance(path_str, str) or not path_str:
            return ToolResult(id=call_id, content="missing or invalid 'path' argument", is_error=True)
        question = args.get("question")
        if not isinstance(question, str) or not question.strip():
            return ToolResult(id=call_id, content="missing or invalid 'question' argument", is_error=True)
        resolved = validate_workspace_path(self._workspace, path_str)
        if resolved is None:
            return ToolResult(id=call_id, content=f"path rejected: {self._wrap_output(path_str)}", is_error=True)
        if (self._workspace / path_str).is_symlink():
            return ToolResult(id=call_id, content=f"path rejected: {self._wrap_output(path_str)} is a symlink", is_error=True)
        if not resolved.exists():
            return ToolResult(id=call_id, content=f"file not found: {self._wrap_output(path_str)}", is_error=True)
        max_image_mib = self._config.max_image_mib if self._config is not None else DEFAULT_MAX_IMAGE_MIB
        try:
            if not resolved.is_file():
                return ToolResult(id=call_id, content="image path is not a regular file", is_error=True)
            if resolved.stat().st_size > max_image_mib * 1024 * 1024:
                return ToolResult(id=call_id, content=f"image too large: exceeds {max_image_mib} MiB limit", is_error=True)
        except OSError as e:
            return ToolResult(id=call_id, content=f"image read error: {self._wrap_output(str(e))}", is_error=True)
        if resolved.suffix.lower() not in IMAGE_MIME:
            return ToolResult(id=call_id, content=f"unsupported image type: {self._wrap_output(path_str)}", is_error=True)
        if self._config is None or self._resolve_provider is None:
            return ToolResult(id=call_id, content="image understanding provider is not configured", is_error=True)
        try:
            model = self._config.resolve_model("image_understanding")
        except ConfigError as e:
            return ToolResult(id=call_id, content=f"image_understanding: {self._wrap_output(str(e))}", is_error=True)
        messages = [Message(role="user", content=question, images=[str(resolved)])]
        try:
            provider = self._resolve_provider(model)
            request = CompletionRequest(messages=messages, model=model.model)
            fallbacks: list[tuple[Callable[[], CompletionResponse], int, int]] = []
            for fallback in self._config.fallback_models:
                fallback_provider = self._resolve_provider(fallback)
                fallback_request = CompletionRequest(messages=messages, model=fallback.model)
                fallbacks.append((
                    lambda p=fallback_provider, r=fallback_request, t=float(fallback.timeout): provider_complete_with_timeout(p, r, t),
                    fallback.retries,
                    fallback.max_retry_wait,
                ))
            response = retry_with_fallback(
                lambda: provider_complete_with_timeout(provider, request, float(model.timeout)),
                fallbacks,
                primary_retries=model.retries,
                primary_max_retry_wait=model.max_retry_wait,
                on_fallback=lambda index: logger.warning(
                    "image_view: answered by fallback model %s", self._config.fallback_models[index].model,
                ),
            )
        except Exception as e:
            return ToolResult(id=call_id, content=f"image understanding error: {self._wrap_output(str(e))}", is_error=True)
        return ToolResult(id=call_id, content=self._wrap_output(response.text), usage=response.usage)

    def _handle_file_send(self, args: dict) -> ToolResult:
        call_id = args["_call_id"]
        path_str = args.get("path")
        if not isinstance(path_str, str) or not path_str:
            return ToolResult(id=call_id, content="missing or invalid 'path' argument", is_error=True)
        resolved = validate_workspace_path(self._workspace, path_str)
        if resolved is None:
            return ToolResult(id=call_id, content=f"path rejected: {self._wrap_output(path_str)}", is_error=True)
        if (self._workspace / path_str).is_symlink():
            return ToolResult(id=call_id, content=f"path rejected: {self._wrap_output(path_str)} is a symlink", is_error=True)
        try:
            attachment = validate_attachment(
                resolved, self._workspace,
                self._config.max_attachment_mib if self._config is not None else DEFAULT_MAX_ATTACHMENT_MIB,
            )
        except ValueError as e:
            return ToolResult(id=call_id, content=f"attachment not sent: {self._wrap_output(path_str)} ({e})", is_error=True)
        return ToolResult(
            id=call_id, content=f"File will be attached to the reply: {self._wrap_output(path_str)}",
            attachments=[attachment],
        )

    def _handle_file_read(self, args: dict) -> ToolResult:
        call_id = args["_call_id"]
        path_str = args.get("path")
        if not isinstance(path_str, str) or not path_str:
            return ToolResult(id=call_id, content="missing or invalid 'path' argument", is_error=True)
        offset = args.get("offset", 0)
        if not isinstance(offset, int) or isinstance(offset, bool):
            return ToolResult(id=call_id, content="'offset' must be an integer", is_error=True)
        limit = args.get("limit", MAX_LINES)
        if not isinstance(limit, int) or isinstance(limit, bool):
            return ToolResult(id=call_id, content="'limit' must be an integer", is_error=True)
        if limit < 1:
            return ToolResult(id=call_id, content="'limit' must be at least 1", is_error=True)
        resolved = validate_workspace_path(self._workspace, path_str)
        if resolved is None:
            return ToolResult(id=call_id, content=f"path rejected: {self._wrap_output(path_str)}", is_error=True)
        if (self._workspace / path_str).is_symlink():
            return ToolResult(id=call_id, content=f"path rejected: {self._wrap_output(path_str)} is a symlink", is_error=True)
        if not resolved.exists():
            return ToolResult(id=call_id, content=f"file not found: {self._wrap_output(path_str)}", is_error=True)
        try:
            file_size = resolved.stat().st_size
        except OSError as e:
            return ToolResult(id=call_id, content=f"read error: {self._wrap_output(str(e))}", is_error=True)
        if file_size > _MAX_FILE_READ_BYTES:
            return ToolResult(
                id=call_id,
                content=f"file too large: {file_size} bytes exceeds {_MAX_FILE_READ_BYTES} byte limit",
                is_error=True,
            )
        try:
            content = _read_file_with_timeout(resolved)
        except TimeoutError:
            return ToolResult(id=call_id, content=f"file read timed out ({FILE_READ_TIMEOUT}s)", is_error=True)
        except OSError as e:
            return ToolResult(id=call_id, content=f"read error: {self._wrap_output(str(e))}", is_error=True)

        lines = content.splitlines(keepends=True)
        total = len(lines)
        if not total:
            return ToolResult(id=call_id, content=self._wrap_output(""))
        start = max(total + offset, 0) if offset < 0 else offset
        if start >= total:
            return ToolResult(
                id=call_id,
                content=self._wrap_output(f"[File has {total} lines; offset {offset} is past the end.]"),
            )
        end = min(start + limit, total)
        content_bytes = sum(len(line.encode("utf-8", errors="replace")) for line in lines[start:end])
        truncated = content_bytes > _MAX_FILE_READ_CONTENT_BYTES
        while content_bytes > _MAX_FILE_READ_CONTENT_BYTES and end - start > 1:
            if offset < 0:
                content_bytes -= len(lines[start].encode("utf-8", errors="replace"))
                start += 1
            else:
                end -= 1
                content_bytes -= len(lines[end].encode("utf-8", errors="replace"))
        result_bytes = "".join(lines[start:end]).encode("utf-8", errors="replace")
        result_text = result_bytes[:_MAX_FILE_READ_CONTENT_BYTES].decode("utf-8", errors="replace")
        if truncated:
            result_text += "\n[Content truncated at 100 KB]"
        if end - start < total:
            continuation = f" Use offset={end} to continue." if end < total else ""
            result_text += f"\n[Showing lines {start + 1}-{end} of {total}.{continuation}]"

        return ToolResult(id=call_id, content=self._wrap_output(result_text))

    def _handle_file_write(self, args: dict) -> ToolResult:
        call_id = args["_call_id"]
        path_str = args.get("path")
        if not isinstance(path_str, str) or not path_str:
            return ToolResult(id=call_id, content="missing or invalid 'path' argument", is_error=True)
        content = args.get("content")
        if not isinstance(content, str):
            return ToolResult(id=call_id, content="missing or invalid 'content' argument", is_error=True)
        mode = args.get("mode", "overwrite")
        if mode not in ("overwrite", "append"):
            return ToolResult(id=call_id, content="'mode' must be overwrite or append", is_error=True)
        resolved = validate_workspace_path(self._workspace, path_str)
        if resolved is None:
            return ToolResult(id=call_id, content=f"path rejected: {self._wrap_output(path_str)}", is_error=True)
        refused = self._writable(call_id, path_str, resolved)
        if refused is not None:
            return refused

        refused = self._check_memory_limits(call_id, resolved, content, append=mode == "append")
        if refused is not None:
            return refused

        refused = self._check_location_content(call_id, resolved, content, append=mode == "append")
        if refused is not None:
            return refused

        content_bytes = len(content.encode("utf-8"))
        refused = self._check_disk_space(call_id, content_bytes)
        if refused is not None:
            return refused

        try:
            resolved.parent.mkdir(parents=True, exist_ok=True)
            _safe_write_text(resolved, content, append=mode == "append")
        except OSError as e:
            return ToolResult(id=call_id, content=f"write error: {self._wrap_output(str(e))}", is_error=True)

        verb = "appended to" if mode == "append" else "wrote"
        actual = str(resolved.relative_to(self._workspace.resolve()))
        if actual != path_str and actual.casefold() == path_str.casefold():
            path_str = f"{actual} (existing file; case differs from what was asked for)"
        lint_error = lint_file(resolved)
        if lint_error is not None:
            return ToolResult(
                id=call_id,
                content=self._wrap_output(
                    f"{verb} {path_str} ({content_bytes} bytes). lint warning: {lint_error}"
                ),
            )
        return ToolResult(id=call_id, content=f"{verb} {self._wrap_output(path_str)} ({content_bytes} bytes)")

    def _check_location_content(
        self, call_id: str, resolved: Path, content: str, *, append: bool = False,
    ) -> ToolResult | None:
        relative = str(resolved.relative_to(self._workspace.resolve()))
        if _path_parts(relative) != ("config", "location.json"):
            return None
        if append:
            try:
                original = resolved.read_bytes().decode("utf-8") if resolved.exists() else ""
            except (OSError, UnicodeError) as error:
                return ToolResult(id=call_id, content=f"read error: {error}", is_error=True)
            content = original + content
        try:
            data = json.loads(content)
        except json.JSONDecodeError as error:
            return ToolResult(
                id=call_id, content=f"Not saved: config/location.json is invalid JSON: {error}",
                is_error=True,
            )
        if not isinstance(data, dict):
            return ToolResult(
                id=call_id, content="Not saved: config/location.json must hold a JSON object",
                is_error=True,
            )
        for entry in ("current", "home"):
            if entry not in data:
                continue
            loc = data[entry]
            problem = coordinate_problem(loc) if isinstance(loc, dict) else "must be a JSON object"
            if problem:
                return ToolResult(
                    id=call_id, content=f"Not saved: config/location.json {entry}: {problem}",
                    is_error=True,
                )
        return None

    def _check_memory_limits(
        self, call_id: str, resolved: Path, content: str, *,
        append: bool = False, original: str | None = None,
    ) -> ToolResult | None:
        if resolved.parent != self._workspace.resolve():
            return None
        filename = next((
            name for name in self._memory_limits if name.casefold() == resolved.name.casefold()
        ), None)
        if filename is None:
            return None
        limit = self._memory_limits[filename]
        if original is None:
            try:
                original = resolved.read_bytes().decode("utf-8") if resolved.exists() else ""
            except (OSError, UnicodeError) as error:
                return ToolResult(id=call_id, content=f"read error: {error}", is_error=True)
        if append:
            content = original + content
        before = memory_lines(original)
        after = memory_lines(content)
        refusals: list[str] = []
        if len(after) > max(limit.max_lines, len(before)):
            remedy = (
                "Ask the user which line to retire, append it to memory/core-archive.md, "
                "remove it here, then add the new line."
                if filename == "CORE.md" else
                "Remove or shorten lines that no longer matter, then try again."
            )
            refusals.append(
                f"Not saved: {filename} would have {len(after)} lines, limit {limit.max_lines}. {remedy}"
            )
        long_before = sum(len(line) > limit.max_line_chars for _, line in before)
        long_after = [(number, line) for number, line in after if len(line) > limit.max_line_chars]
        if len(long_after) > long_before:
            number, line = long_after[0]
            refusals.append(
                f"Not saved: line {number} would be {len(line)} characters, limit {limit.max_line_chars}. "
                "Shorten it, then try again."
            )
        if refusals:
            return ToolResult(id=call_id, content="\n".join(refusals), is_error=True)
        return None

    def _check_disk_space(self, call_id: str, incoming: int) -> ToolResult | None:
        free = shutil.disk_usage(self._workspace).free
        if free - incoming < MIN_FREE_BYTES:
            return ToolResult(
                id=call_id,
                content="disk nearly full: this would leave less than 1 GB free. Nothing was written.",
                is_error=True,
            )
        return None

    def _writable(self, call_id: str, path_str: str, resolved: Path) -> ToolResult | None:
        """The refusals shared by every tool that creates, changes or
        removes a workspace path, except shell_exec and skill_invoke. None
        means go ahead."""
        if (self._workspace / path_str).is_symlink():
            return ToolResult(id=call_id, content=f"path rejected: {self._wrap_output(path_str)} is a symlink", is_error=True)

        rel_resolved = str(resolved.relative_to(self._workspace.resolve()))
        # Every doc the model has read calls the directory "workspace/", so
        # a path starting with it is a doubled prefix.
        first = rel_resolved.split("/", 1)[0].casefold()
        if first == "workspace":
            inner = rel_resolved.split("/", 1)[1] if "/" in rel_resolved else ""
            return ToolResult(
                id=call_id,
                content=(
                    f"path rejected: {self._wrap_output(path_str)}. Paths are "
                    f"relative to the workspace root already; write to "
                    f"{self._wrap_output(inner or 'documents/<name>')} instead."
                ),
                is_error=True,
            )
        # Likewise state/: it is outside the workspace, and a write to
        # workspace/state/ lands in a file nothing reads.
        if first == "state":
            return ToolResult(
                id=call_id,
                content=(
                    f"path rejected: {self._wrap_output(path_str)}. state/ is "
                    "outside the workspace and only the operator edits it; "
                    "tell the user what to put there."
                ),
                is_error=True,
            )
        if _is_protected(rel_resolved):
            return ToolResult(
                id=call_id,
                content=(
                    f"protected file: {self._wrap_output(path_str)}. "
                    f"{_protected_hint(rel_resolved)}"
                ),
                is_error=True,
            )
        return None

    def _removable(self, call_id: str, path_str: str, resolved: Path) -> ToolResult | None:
        """_writable plus what only removal can do: take the workspace root
        or a directory holding a protected file with it."""
        refused = self._writable(call_id, path_str, resolved)
        if refused is not None:
            return refused
        if resolved == self._workspace.resolve():
            return ToolResult(id=call_id, content="path rejected: the workspace root itself", is_error=True)
        if not resolved.exists():
            return ToolResult(id=call_id, content=f"not found: {self._wrap_output(path_str)}", is_error=True)
        rel_resolved = str(resolved.relative_to(self._workspace.resolve()))
        if resolved.is_dir() and _contains_protected(rel_resolved):
            return ToolResult(
                id=call_id,
                content=f"path rejected: {self._wrap_output(path_str)} contains a protected file",
                is_error=True,
            )
        return None

    def _source_and_destination(self, args: dict) -> tuple[Path, Path] | ToolResult:
        call_id = args["_call_id"]
        for key in ("source", "destination"):
            if not isinstance(args.get(key), str) or not args[key]:
                return ToolResult(id=call_id, content=f"missing or invalid '{key}' argument", is_error=True)
        src = validate_workspace_path(self._workspace, args["source"])
        if src is None:
            return ToolResult(id=call_id, content=f"path rejected: {self._wrap_output(args['source'])}", is_error=True)
        if (self._workspace / args["source"]).is_symlink():
            return ToolResult(id=call_id, content=f"path rejected: {self._wrap_output(args['source'])} is a symlink", is_error=True)
        if not src.exists():
            return ToolResult(id=call_id, content=f"not found: {self._wrap_output(args['source'])}", is_error=True)
        dst = validate_workspace_path(self._workspace, args["destination"])
        if dst is None:
            return ToolResult(id=call_id, content=f"path rejected: {self._wrap_output(args['destination'])}", is_error=True)
        refused = self._writable(call_id, args["destination"], dst)
        if refused is not None:
            return refused
        if dst.exists():
            return ToolResult(
                id=call_id,
                content=f"destination exists: {self._wrap_output(args['destination'])}. Delete it first or choose another name.",
                is_error=True,
            )
        if src.is_dir() and (dst == src or src in dst.parents):
            return ToolResult(id=call_id, content="destination is inside the source directory", is_error=True)
        return src, dst

    def _handle_file_copy(self, args: dict) -> ToolResult:
        call_id = args["_call_id"]
        pair = self._source_and_destination(args)
        if isinstance(pair, ToolResult):
            return pair
        src, dst = pair
        try:
            incoming = (
                sum(p.stat().st_size for p in src.rglob("*", recurse_symlinks=False)
                    if not p.is_symlink() and p.is_file())
                if src.is_dir() else src.stat().st_size
            )
            refused = self._check_disk_space(call_id, incoming)
            if refused is not None:
                return refused
            dst.parent.mkdir(parents=True, exist_ok=True)
            if src.is_dir():
                # Never follow links: a link inside a copied tree could
                # point at state/ and the copy would land in the workspace.
                shutil.copytree(src, dst, symlinks=False, ignore=_ignore_symlinks)
            else:
                shutil.copyfile(src, dst)
        except OSError as e:
            return ToolResult(id=call_id, content=f"copy error: {self._wrap_output(str(e))}", is_error=True)
        return ToolResult(
            id=call_id,
            content=f"copied {self._wrap_output(args['source'])} -> {self._wrap_output(args['destination'])}",
        )

    def _handle_archive_extract(self, args: dict) -> ToolResult:
        call_id = args["_call_id"]
        path_str = args.get("path")
        if not isinstance(path_str, str) or not path_str:
            return ToolResult(id=call_id, content="missing or invalid 'path' argument", is_error=True)
        listing = args.get("list", False)
        if not isinstance(listing, bool):
            return ToolResult(id=call_id, content="'list' must be a boolean", is_error=True)
        destination = args.get("destination")
        if not listing and (not isinstance(destination, str) or not destination):
            return ToolResult(id=call_id, content="missing or invalid 'destination' argument", is_error=True)
        src = validate_workspace_path(self._workspace, path_str)
        if src is None:
            return ToolResult(id=call_id, content=f"path rejected: {self._wrap_output(path_str)}", is_error=True)
        if (self._workspace / path_str).is_symlink():
            return ToolResult(id=call_id, content=f"path rejected: {self._wrap_output(path_str)} is a symlink", is_error=True)
        if not src.exists():
            return ToolResult(id=call_id, content=f"not found: {self._wrap_output(path_str)}", is_error=True)
        dst = None
        if not listing:
            dst = validate_workspace_path(self._workspace, destination)
            if dst is None:
                return ToolResult(id=call_id, content=f"path rejected: {self._wrap_output(destination)}", is_error=True)
            refused = self._writable(call_id, destination, dst)
            if refused is not None:
                return refused
            if dst.exists():
                return ToolResult(
                    id=call_id,
                    content=f"destination exists: {self._wrap_output(destination)}. Delete it first or choose another name.",
                    is_error=True,
                )

        staging = None
        try:
            if not src.is_file():
                return ToolResult(id=call_id, content=f"not a file: {self._wrap_output(path_str)}", is_error=True)
            if tarfile.is_tarfile(src):
                archive = tarfile.open(src, "r:*")
            elif zipfile.is_zipfile(src):
                archive = zipfile.ZipFile(src)
            else:
                return ToolResult(id=call_id, content=f"not a zip or tar archive: {self._wrap_output(path_str)}", is_error=True)

            with archive:
                members: list[_ArchiveMember] = []
                seen: set[Path] = set()
                declared_bytes = 0
                entries = archive.infolist() if isinstance(archive, zipfile.ZipFile) else archive
                for info in entries:
                    if isinstance(info, zipfile.ZipInfo):
                        name = info.orig_filename
                        mode = stat.S_IFMT(info.external_attr >> 16)
                        kind = "directory" if info.is_dir() else "file"
                        if mode not in (0, stat.S_IFREG, stat.S_IFDIR):
                            kind = "skipped"
                        size = info.file_size
                    else:
                        name = info.name
                        kind = "directory" if info.isdir() else "file" if info.isreg() else "skipped"
                        size = info.size
                    member_path = Path(name)
                    if (member_path.is_absolute() or ".." in member_path.parts
                            or "\x00" in name or not name.rstrip("/")):
                        raise ValueError(f"invalid archive member: {name}")
                    if member_path in seen:
                        raise ValueError(f"duplicate archive member: {name}")
                    seen.add(member_path)
                    if dst is not None:
                        relative = str(dst.relative_to(self._workspace.resolve()) / member_path)
                        if _is_protected(relative):
                            raise ValueError(f"protected archive member: {name}")
                    if len(members) >= MAX_ARCHIVE_MEMBERS:
                        raise ValueError(f"archive exceeds {MAX_ARCHIVE_MEMBERS} entries at member: {name}")
                    if kind == "file":
                        declared_bytes += size
                        if size < 0 or declared_bytes > MAX_ARCHIVE_BYTES:
                            raise ValueError(f"archive exceeds {MAX_ARCHIVE_BYTES} bytes at member: {name}")
                    members.append(_ArchiveMember(name, member_path, info, kind, size))

                # Tar iteration can stop before a compressed stream's trailer.
                # Reading to EOF also verifies its checksum and completeness.
                if isinstance(archive, tarfile.TarFile):
                    trailer_bytes = 0
                    while chunk := archive.fileobj.read(_CHUNK_SIZE):
                        trailer_bytes += len(chunk)
                        if trailer_bytes > MAX_ARCHIVE_BYTES:
                            raise ValueError(f"archive exceeds {MAX_ARCHIVE_BYTES} bytes after its last member")

                if listing:
                    lines = []
                    for member in members[:_MAX_LIST_ENTRIES]:
                        if member.kind == "directory":
                            lines.append(f"{member.name.rstrip('/')}/")
                        elif member.kind == "file":
                            lines.append(f"{member.name}  {member.size}")
                        else:
                            lines.append(f"{member.name}  (skipped: link or special file)")
                    if len(members) > _MAX_LIST_ENTRIES:
                        lines.append(f"[{len(members) - _MAX_LIST_ENTRIES} more entries not shown]")
                    return ToolResult(id=call_id, content=self._wrap_output("\n".join(lines)))

                refused = self._check_disk_space(call_id, declared_bytes)
                if refused is not None:
                    return refused

                dst.parent.mkdir(parents=True, exist_ok=True)
                staging = Path(tempfile.mkdtemp(prefix=f".{dst.name}-", dir=dst.parent))
                files = directories = skipped = written = 0
                for member in members:
                    if member.kind == "skipped":
                        skipped += 1
                        continue
                    parent = staging
                    for part in member.path.parts[:-1]:
                        parent /= part
                        parent.mkdir(mode=0o755, exist_ok=True)
                    target = staging / member.path
                    if member.kind == "directory":
                        target.mkdir(mode=0o755, exist_ok=True)
                        directories += 1
                        continue
                    source = (archive.open(member.info) if isinstance(archive, zipfile.ZipFile)
                              else archive.extractfile(member.info))
                    with source:
                        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
                        with os.fdopen(fd, "wb") as output:
                            while chunk := source.read(_CHUNK_SIZE):
                                count = output.write(chunk)
                                written += count
                                if written > MAX_ARCHIVE_BYTES:
                                    raise ValueError(f"archive exceeds {MAX_ARCHIVE_BYTES} bytes at member: {member.name}")
                    files += 1
            staging.chmod(0o755)
            staging.rename(dst)
            staging = None
        except (zipfile.BadZipFile, tarfile.TarError, zlib.error, lzma.LZMAError,
                EOFError, RuntimeError, OSError, ValueError) as e:
            return ToolResult(id=call_id, content=f"archive error: {self._wrap_output(str(e))}", is_error=True)
        finally:
            if staging is not None:
                shutil.rmtree(staging)

        content = f"extracted {files} files and {directories} directories ({written} bytes) to {self._wrap_output(destination)}"
        if skipped:
            content += f"; skipped {skipped} links or special files"
        return ToolResult(id=call_id, content=content)

    def _handle_file_move(self, args: dict) -> ToolResult:
        call_id = args["_call_id"]
        pair = self._source_and_destination(args)
        if isinstance(pair, ToolResult):
            return pair
        src, dst = pair
        refused = self._removable(call_id, args["source"], src)
        if refused is not None:
            return refused
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            src.rename(dst)
        except OSError as e:
            return ToolResult(id=call_id, content=f"move error: {self._wrap_output(str(e))}", is_error=True)
        return ToolResult(
            id=call_id,
            content=f"moved {self._wrap_output(args['source'])} -> {self._wrap_output(args['destination'])}",
        )

    def _handle_file_delete(self, args: dict) -> ToolResult:
        call_id = args["_call_id"]
        path_str = args.get("path")
        if not isinstance(path_str, str) or not path_str:
            return ToolResult(id=call_id, content="missing or invalid 'path' argument", is_error=True)
        recursive = args.get("recursive", False)
        if not isinstance(recursive, bool):
            return ToolResult(id=call_id, content="'recursive' must be a boolean", is_error=True)
        resolved = validate_workspace_path(self._workspace, path_str)
        if resolved is None:
            return ToolResult(id=call_id, content=f"path rejected: {self._wrap_output(path_str)}", is_error=True)
        refused = self._removable(call_id, path_str, resolved)
        if refused is not None:
            return refused
        try:
            if resolved.is_dir():
                if not recursive and any(resolved.iterdir()):
                    return ToolResult(
                        id=call_id,
                        content=f"directory not empty: {self._wrap_output(path_str)}. Pass recursive=true to delete its contents.",
                        is_error=True,
                    )
                shutil.rmtree(resolved)
            else:
                resolved.unlink()
        except OSError as e:
            return ToolResult(id=call_id, content=f"delete error: {self._wrap_output(str(e))}", is_error=True)
        return ToolResult(id=call_id, content=f"deleted {self._wrap_output(path_str)}")

    def _handle_file_search(self, args: dict) -> ToolResult:
        call_id = args["_call_id"]
        pattern = args.get("pattern")
        if not isinstance(pattern, str) or not pattern:
            return ToolResult(id=call_id, content="missing or invalid 'pattern' argument", is_error=True)
        path_str = args.get("path", ".")
        if not isinstance(path_str, str) or not path_str:
            return ToolResult(id=call_id, content="'path' must be a non-empty string", is_error=True)
        glob = args.get("glob", "")
        if not isinstance(glob, str):
            return ToolResult(id=call_id, content="'glob' must be a string", is_error=True)
        max_results = args.get("max_results", _MAX_SEARCH_RESULTS)
        if not isinstance(max_results, int) or isinstance(max_results, bool) or max_results < 1:
            return ToolResult(id=call_id, content="'max_results' must be a positive integer", is_error=True)
        resolved = validate_workspace_path(self._workspace, path_str)
        if resolved is None:
            return ToolResult(id=call_id, content=f"path rejected: {self._wrap_output(path_str)}", is_error=True)
        if (self._workspace / path_str).is_symlink():
            return ToolResult(id=call_id, content=f"path rejected: {self._wrap_output(path_str)} is a symlink", is_error=True)
        if not resolved.exists():
            return ToolResult(id=call_id, content=f"not found: {self._wrap_output(path_str)}", is_error=True)
        if not resolved.is_dir():
            return ToolResult(id=call_id, content=f"not a directory: {self._wrap_output(path_str)}", is_error=True)

        needle = pattern.casefold()

        root = self._workspace.resolve()
        hits: list[str] = []
        scanned = 0
        skipped = 0
        capped = False
        for dirpath, dirnames, filenames in os.walk(resolved, followlinks=False):
            dirnames.sort()
            for name in sorted(filenames):
                if glob and not fnmatch.fnmatch(name, glob):
                    continue
                file_path = Path(dirpath) / name
                if file_path.is_symlink():
                    continue
                if scanned >= _MAX_SEARCH_FILES:
                    capped = True
                    break
                scanned += 1
                try:
                    if file_path.stat().st_size > _MAX_FILE_READ_BYTES:
                        skipped += 1
                        continue
                    raw = file_path.read_bytes()
                except OSError:
                    skipped += 1
                    continue
                if b"\0" in raw[:8192]:
                    skipped += 1
                    continue
                rel = str(file_path.relative_to(root))
                for lineno, line in enumerate(raw.decode("utf-8", errors="replace").splitlines(), 1):
                    if needle in line.casefold():
                        hits.append(f"{rel}:{lineno}: {line.strip()[:_MAX_SEARCH_LINE_CHARS]}")
                        if len(hits) >= max_results:
                            break
                if len(hits) >= max_results:
                    break
            if capped or len(hits) >= max_results:
                break

        if not hits:
            content = (
                f"no matches ({scanned - skipped} files searched, "
                f"{skipped} skipped: binary, too large or unreadable)"
            )
            if capped:
                content += f"\n[stopped after {_MAX_SEARCH_FILES} files; narrow the path or glob]"
            return ToolResult(id=call_id, content=content)
        if len(hits) >= max_results:
            hits.append(f"[stopped at {max_results} matches; narrow the pattern, path or glob]")
        elif capped:
            hits.append(f"[stopped after {_MAX_SEARCH_FILES} files; narrow the path or glob]")
        return ToolResult(id=call_id, content=self._wrap_output("\n".join(hits)))

    def _handle_file_edit(self, args: dict) -> ToolResult:
        call_id = args["_call_id"]
        path_str = args.get("path")
        if not isinstance(path_str, str) or not path_str:
            return ToolResult(id=call_id, content="missing or invalid 'path' argument", is_error=True)
        edits = args.get("edits")
        if not isinstance(edits, list) or not edits:
            return ToolResult(id=call_id, content="missing or invalid 'edits' argument", is_error=True)

        resolved = validate_workspace_path(self._workspace, path_str)
        if resolved is None:
            return ToolResult(id=call_id, content=f"path rejected: {self._wrap_output(path_str)}", is_error=True)
        if not resolved.exists():
            return ToolResult(id=call_id, content=f"file not found: {self._wrap_output(path_str)}", is_error=True)

        refused = self._writable(call_id, path_str, resolved)
        if refused is not None:
            return refused

        for i, edit in enumerate(edits):
            if not isinstance(edit, dict):
                return ToolResult(id=call_id, content=f"edit {i}: not an object", is_error=True)
            if "old_text" not in edit or "new_text" not in edit:
                return ToolResult(id=call_id, content=f"edit {i}: missing old_text or new_text", is_error=True)
            if not isinstance(edit["old_text"], str) or not isinstance(edit["new_text"], str):
                return ToolResult(id=call_id, content=f"edit {i}: old_text and new_text must be strings", is_error=True)

        try:
            raw = resolved.read_bytes()
        except OSError as e:
            return ToolResult(id=call_id, content=f"read error: {e}", is_error=True)

        try:
            content = raw.decode("utf-8")
        except UnicodeDecodeError:
            return ToolResult(
                id=call_id,
                content=f"file is not valid UTF-8: {self._wrap_output(path_str)}",
                is_error=True,
            )
        original_ending = _detect_line_ending(raw)
        normalised = content.replace("\r\n", "\n").replace("\r", "\n")

        located: list[tuple[int, int, str]] = []
        for i, edit in enumerate(edits):
            old_text = edit["old_text"]
            new_text = edit["new_text"]

            old_norm = old_text.replace("\r\n", "\n").replace("\r", "\n")
            new_norm = new_text.replace("\r\n", "\n").replace("\r", "\n")

            if old_norm == new_norm:
                continue

            offset = _find_unique(normalised, old_norm)
            if offset is None:
                offset = _find_unique_fuzzy(normalised, old_norm)
            if offset is None:
                count = normalised.count(old_norm)
                if count == 0:
                    count = _count_fuzzy(normalised, old_norm)
                if count > 1:
                    return ToolResult(
                        id=call_id,
                        content=f"edit {i}: old_text appears {count} times, be more specific",
                        is_error=True,
                    )
                return ToolResult(
                    id=call_id,
                    content=f"edit {i}: old_text not found in file",
                    is_error=True,
                )

            match_len = _match_length(normalised, old_norm, offset)
            located.append((offset, match_len, new_norm))

        if not located:
            return ToolResult(id=call_id, content=f"no changes needed for {path_str}")

        located.sort(key=lambda x: x[0])
        for j in range(len(located) - 1):
            end_j = located[j][0] + located[j][1]
            start_next = located[j + 1][0]
            if end_j > start_next:
                return ToolResult(
                    id=call_id,
                    content=f"edits overlap at offset {start_next}",
                    is_error=True,
                )

        result = []
        prev_end = 0
        for offset, length, new_text in located:
            result.append(normalised[prev_end:offset])
            result.append(new_text)
            prev_end = offset + length
        result.append(normalised[prev_end:])
        new_content = "".join(result)

        if original_ending == b"\r\n":
            new_content = new_content.replace("\n", "\r\n")
        elif original_ending == b"\r":
            new_content = new_content.replace("\n", "\r")

        refused = self._check_memory_limits(call_id, resolved, new_content, original=content)
        if refused is not None:
            return refused

        refused = self._check_location_content(call_id, resolved, new_content)
        if refused is not None:
            return refused

        refused = self._check_disk_space(call_id, len(new_content.encode("utf-8")))
        if refused is not None:
            return refused

        try:
            _safe_write_text(resolved, new_content)
        except OSError as e:
            return ToolResult(id=call_id, content=f"write error: {e}", is_error=True)

        diff = _unified_diff(content, new_content, path_str)

        lint_error = lint_file(resolved)
        if lint_error is not None:
            return ToolResult(
                id=call_id,
                content=self._wrap_output(
                    f"edited {path_str} ({len(located)} edit(s)). lint warning: {lint_error}\n{diff}"
                ),
            )
        return ToolResult(
            id=call_id,
            content=self._wrap_output(f"edited {path_str} ({len(located)} edit(s))\n{diff}"),
        )

    def _handle_web_search(self, args: dict) -> ToolResult:
        call_id = args["_call_id"]
        query = args.get("query")
        if not isinstance(query, str) or not query:
            return ToolResult(id=call_id, content="missing or invalid 'query' argument", is_error=True)
        if contains_secret(query):
            return ToolResult(
                id=call_id,
                content="web_search refused: the query contains a secret (a key, token or password). Leave it out.",
                is_error=True,
            )
        max_results = args.get("max_results", 5)
        if not isinstance(max_results, int) or isinstance(max_results, bool):
            max_results = 5

        if self._search_provider is None:
            return ToolResult(
                id=call_id,
                content="web_search is not available. No search provider is configured.",
                is_error=True,
            )

        try:
            results = self._search_provider.search(query, max_results=max_results)
        except Exception as e:
            return ToolResult(id=call_id, content=f"search error: {self._wrap_output(str(e))}", is_error=True)

        if not results:
            return ToolResult(id=call_id, content="no results found")

        parts: list[str] = []
        for r in results:
            entry = f"**{r.title}**\n{r.url}\n{r.snippet}"
            parts.append(self._wrap_output(entry))
        return ToolResult(id=call_id, content="\n\n".join(parts))

    def _open_fetch(self, call_id: str, url: str) -> tuple[http.client.HTTPResponse, str, bool] | ToolResult:
        redirects = 0
        while True:
            blocked_reason, resolved_ips = _validate_fetch_url(url)
            if blocked_reason is not None:
                target = f"redirect to {self._wrap_output(url)}: " if redirects else ""
                return ToolResult(
                    id=call_id,
                    content=(
                        f"web_fetch blocked: {target}{self._wrap_output(blocked_reason)}. "
                        "Only public HTTP/HTTPS URLs are allowed."
                    ),
                    is_error=True,
                )

            http_conn, https_conn = _make_pinned_connection(resolved_ips[0])
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({}),
                _PinnedHTTPHandler(http_conn),
                _PinnedHTTPSHandler(https_conn),
                _NoRedirectHandler,
            )
            req = urllib.request.Request(url, headers={"User-Agent": f"faffmonkey/{__version__}"})
            try:
                return opener.open(req, timeout=FETCH_TIMEOUT), url, redirects > 0
            except urllib.error.HTTPError as e:
                if e.code not in (301, 302, 303, 307, 308):
                    raise
                with e:
                    location = e.headers.get("Location")
                    if location is None:
                        return ToolResult(
                            id=call_id,
                            content=f"HTTP {e.code}: redirect without a Location header",
                            is_error=True,
                        )
                    if redirects == MAX_REDIRECTS:
                        return ToolResult(
                            id=call_id,
                            content=f"too many redirects (more than {MAX_REDIRECTS})",
                            is_error=True,
                        )
                    url = urllib.parse.urljoin(url, location)
                    redirects += 1

    def _handle_web_fetch(self, args: dict) -> ToolResult:
        call_id = args["_call_id"]
        url = args.get("url")
        if not isinstance(url, str) or not url:
            return ToolResult(id=call_id, content="missing or invalid 'url' argument", is_error=True)
        if contains_secret(url):
            return ToolResult(
                id=call_id,
                content="web_fetch refused: the URL contains a secret (a key, token or password). Leave it out.",
                is_error=True,
            )

        resolved = None
        if "save_to" in args:
            save_to = args["save_to"]
            if not isinstance(save_to, str) or not save_to:
                return ToolResult(id=call_id, content="'save_to' must be a non-empty string", is_error=True)
            resolved = validate_workspace_path(self._workspace, save_to)
            if resolved is None:
                return ToolResult(id=call_id, content=f"path rejected: {self._wrap_output(save_to)}", is_error=True)
            refused = self._writable(call_id, save_to, resolved)
            if refused is not None:
                return refused

        try:
            opened = self._open_fetch(call_id, url)
            if isinstance(opened, ToolResult):
                return opened
            response, final_url, redirected = opened
            with response as resp:
                content_type = resp.headers.get("Content-Type", "")
                if resolved is not None:
                    declared_length = resp.length
                    if declared_length is not None and declared_length > MAX_SAVE_BYTES:
                        return ToolResult(id=call_id, content="response over 100 MB; not saved", is_error=True)
                    data = resp.read(MAX_SAVE_BYTES + 1)
                    if len(data) > MAX_SAVE_BYTES:
                        return ToolResult(id=call_id, content="response over 100 MB; not saved", is_error=True)
                    if declared_length is not None and len(data) < declared_length:
                        raise http.client.IncompleteRead(data, declared_length - len(data))
                else:
                    data = resp.read(MAX_FETCH_BYTES + 1)
                    media_type = content_type.split(";", 1)[0].strip().lower()
                    is_text = (
                        media_type.startswith("text/")
                        or media_type in ("application/json", "application/xml", "application/javascript")
                        or media_type.endswith(("+json", "+xml"))
                        or (not content_type and b"\x00" not in data[:8192])
                    )
                    if not is_text:
                        return ToolResult(
                            id=call_id,
                            content=f"binary content ({self._wrap_output(content_type or 'unknown')}) not shown; pass save_to to save it",
                        )
                    body = data[:MAX_FETCH_BYTES].decode("utf-8", errors="replace")
                    if len(data) > MAX_FETCH_BYTES:
                        body += "\n\n[Content truncated at 50 KB]"
                    if redirected:
                        body += f"\n\n[Redirected to {final_url}]"
                    return ToolResult(id=call_id, content=self._wrap_output(body))

            refused = self._check_disk_space(call_id, len(data))
            if refused is not None:
                return refused

            try:
                resolved.parent.mkdir(parents=True, exist_ok=True)
                _safe_write_bytes(resolved, data)
            except OSError as e:
                return ToolResult(id=call_id, content=f"write error: {self._wrap_output(str(e))}", is_error=True)
            actual = str(resolved.relative_to(self._workspace.resolve()))
            return ToolResult(
                id=call_id,
                content=(
                    f"saved {self._wrap_output(actual)} "
                    f"({len(data)} bytes, {self._wrap_output(content_type or 'unknown')})"
                    + (f" {self._wrap_output(f'from {final_url}')}" if redirected else "")
                ),
            )
        except urllib.error.HTTPError as e:
            return ToolResult(id=call_id, content=f"HTTP {e.code}: {self._wrap_output(str(e.reason))}", is_error=True)
        except urllib.error.URLError as e:
            return ToolResult(id=call_id, content=f"fetch error: {self._wrap_output(str(e.reason))}", is_error=True)
        except (TimeoutError, OSError, http.client.HTTPException) as e:
            return ToolResult(id=call_id, content=f"fetch error: {self._wrap_output(str(e))}", is_error=True)

    def _tail_truncate(self, output: str) -> str:
        lines = output.splitlines(keepends=True)
        needs_truncation = len(lines) > MAX_LINES or len(output.encode()) > MAX_OUTPUT_BYTES

        if not needs_truncation:
            return output

        tail = lines[-MAX_LINES:]
        tail_text = "".join(tail)
        tail_bytes = tail_text.encode("utf-8", errors="replace")
        if len(tail_bytes) > MAX_OUTPUT_BYTES:
            tail_text = tail_bytes[-MAX_OUTPUT_BYTES:].decode("utf-8", errors="replace")

        self._cmd_output_counter += 1
        tmp_dir = self._workspace / "tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)

        existing = sorted(tmp_dir.glob("cmd_output_*.txt"), key=lambda p: p.stat().st_mtime)
        while len(existing) >= MAX_DUMP_FILES:
            existing.pop(0).unlink(missing_ok=True)

        dump_path = tmp_dir / f"cmd_output_{self._cmd_output_counter}.txt"
        dump_bytes = output.encode("utf-8", errors="replace")
        dump_path.write_bytes(dump_bytes[:MAX_DUMP_BYTES])

        relative = f"tmp/{dump_path.name}"
        if len(dump_bytes) > MAX_DUMP_BYTES:
            return f"[Output truncated. First 1 MB saved: {relative}]\n{tail_text}"
        return f"[Output truncated. Full output: {relative}]\n{tail_text}"

    def _shell_env(self) -> dict[str, str]:
        """The environment a shell command gets: inherited plus the seams.

        Deliberately NOT identical to a skill subprocess environment. A
        skill gets SKILL_DATA, which is derived from the skill's own name
        and whose directory invoke() creates; shell_exec has no skill name
        to derive it from, so there is no correct value to supply and the
        variable is absent here. Scripts that hard-exit without SKILL_DATA
        must be run through skill_invoke, not shell_exec.

        commands.json values are not in os.environ, so they are added here;
        otherwise a skill's instruction to "run $IMAGE_GEN_CMD" from a shell
        does nothing.
        """
        from faffmonkey.runtime.skills import load_commands

        state_dir = self._state_dir or (self._workspace.parent / "state")
        return {
            **os.environ,
            **load_commands(state_dir),
            "WORKSPACE": str(self._workspace),
            "TZ": self._tz,
        }

    def _handle_shell_exec(self, args: dict) -> ToolResult:
        call_id = args["_call_id"]
        command = args.get("command")
        if not isinstance(command, str) or not command:
            return ToolResult(id=call_id, content="missing or invalid 'command' argument", is_error=True)

        command = _sanitise_command(command)
        if not command:
            return ToolResult(id=call_id, content="missing or invalid 'command' argument", is_error=True)

        try:
            proc = subprocess.Popen(
                command,
                shell=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=str(self._workspace),
                env=self._shell_env(),
                start_new_session=True,
            )

            stdout_chunks: list[bytes] = []
            stderr_chunks: list[bytes] = []
            total_bytes = [0]
            killed_for_memory = [False]
            lock = threading.Lock()

            def _read_pipe(pipe, chunks: list[bytes]) -> None:
                while True:
                    chunk = pipe.read(_CHUNK_SIZE)
                    if not chunk:
                        break
                    with lock:
                        total_bytes[0] += len(chunk)
                        chunks.append(chunk)
                        if total_bytes[0] > _MAX_MEMORY_BYTES:
                            killed_for_memory[0] = True
                            try:
                                os.killpg(proc.pid, signal.SIGKILL)
                            except OSError:
                                proc.kill()
                            break

            t_out = threading.Thread(target=_read_pipe, args=(proc.stdout, stdout_chunks), daemon=True)
            t_err = threading.Thread(target=_read_pipe, args=(proc.stderr, stderr_chunks), daemon=True)
            t_out.start()
            t_err.start()

            try:
                proc.wait(timeout=self._shell_timeout)
            except subprocess.TimeoutExpired:
                # killpg does not reach processes that double-fork out of the group;
                # they run until the container stops, within compose's memory, pid
                # and CPU limits.
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    proc.kill()
                proc.wait()
                self._reap_children(proc.pid)
                return ToolResult(id=call_id, content=f"command timed out ({self._shell_timeout}s)", is_error=True)

            t_out.join(timeout=5)
            t_err.join(timeout=5)

            stdout = b"".join(stdout_chunks).decode("utf-8", errors="replace")
            stderr = b"".join(stderr_chunks).decode("utf-8", errors="replace")

            output = stdout
            if stderr:
                output += ("\n" if output else "") + stderr
            if killed_for_memory[0]:
                output += "\n[Output killed: exceeded memory limit]"
            if proc.returncode != 0:
                output += f"\n[exit code: {proc.returncode}]"
            content = output or "(no output)"
            return ToolResult(id=call_id, content=self._wrap_output(self._tail_truncate(content)))
        except OSError as e:
            return ToolResult(id=call_id, content=f"exec error: {self._wrap_output(str(e))}", is_error=True)

    def _handle_skill_invoke(self, args: dict) -> ToolResult:
        call_id = args["_call_id"]
        name = args.get("name")
        if not isinstance(name, str) or not name:
            return ToolResult(id=call_id, content="missing or invalid 'name' argument", is_error=True)
        skill_input = args.get("input", "")
        if not isinstance(skill_input, str):
            return ToolResult(id=call_id, content="'input' must be a string", is_error=True)
        argv = args.get("args")
        if argv is not None and not (
            isinstance(argv, list) and all(isinstance(a, str) for a in argv)
        ):
            return ToolResult(
                id=call_id, content="'args' must be a list of strings", is_error=True,
            )
        if argv and skill_input:
            return ToolResult(
                id=call_id,
                content="send either 'input' or 'args', not both",
                is_error=True,
            )

        full_md = skill_load_full(self._workspace, name)
        if full_md is None:
            return ToolResult(id=call_id, content=f"skill not found: {name}", is_error=True)

        if argv:
            # Already split by the caller, so no quoting layer stands
            # between an argument and the script. An apostrophe inside a
            # JSON payload ends the shlex quote that wraps it, which either
            # fails the call or silently strips the apostrophe.
            parts = list(argv)
        else:
            # shlex, not str.split: every documented skill call quotes its
            # arguments ("remind add \"call mum\" \"tomorrow 9am\""), and
            # whitespace splitting shreds them into unusable fragments.
            try:
                parts = shlex.split(skill_input) if skill_input else []
            except ValueError as e:
                return ToolResult(
                    id=call_id,
                    content=f"could not parse skill input: {e}",
                    is_error=True,
                )
        action = parts[0] if parts else ""
        action_args = parts[1:] if len(parts) > 1 else []

        if not action:
            body = FRONTMATTER_RE.sub("", full_md, count=1)
            return ToolResult(
                id=call_id,
                content=self._tail_truncate(f"[SKILL.md for {name}]\n\n{body}"),
            )

        allowed = declared_actions(full_md)
        if len(allowed) == 1 and action not in allowed:
            action = next(iter(allowed))
            action_args = parts

        output, attachments, is_error = skill_invoke(
            self._workspace, name, action, action_args, tz=self._tz,
            state_dir=self._state_dir,
            max_attachment_mib=(
                self._config.max_attachment_mib
                if self._config is not None else DEFAULT_MAX_ATTACHMENT_MIB
            ),
        )

        result_parts = [output]
        if attachments:
            result_parts.append("Attachments: " + ", ".join(str(a) for a in attachments))

        content = "\n".join(result_parts)
        content = self._tail_truncate(content)
        content = self._wrap_output(content)

        return ToolResult(
            id=call_id,
            content=content,
            is_error=is_error,
            attachments=attachments,
        )
