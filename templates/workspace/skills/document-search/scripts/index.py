"""Index workspace documents/ and shared/ into SQLite FTS5 for document-search.

Crawls supported files (md, txt, csv, xlsx, pdf), extracts text, chunks it,
and stores chunks in FTS5 at SKILL_DATA/index.sqlite. Files are re-indexed
only when their content hash changes; deleted files are pruned.

Usage: index.py
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
import sys
import time
from pathlib import Path

from extract import SUPPORTED_EXTENSIONS, extract_text
from pdf_reader import PdfPageCounts

_workspace_env = os.environ.get("WORKSPACE", "")
if not _workspace_env:
    print("error: WORKSPACE not set", file=sys.stderr)
    sys.exit(1)
WORKSPACE = Path(_workspace_env).resolve()
SKILL_DATA = Path(
    os.environ.get("SKILL_DATA", "") or WORKSPACE / "skills-data" / "document-search",
)
DOCS_DIR = WORKSPACE / "documents"
DB_PATH = SKILL_DATA / "index.sqlite"

_CHUNK_MAX_CHARS = 1500


def _load_limits() -> tuple[float, float, float]:
    try:
        settings = json.loads((SKILL_DATA / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        settings = {}
    if not isinstance(settings, dict):
        settings = {}
    limits = []
    for key, default in (("max_file_mb", 20), ("max_text_mb", 2), ("read_chars", 20000)):
        value = settings.get(key)
        if (
            type(value) not in (int, float) or value <= 0
            or (isinstance(value, float) and not math.isfinite(value))
        ):
            value = default
        limits.append(value)
    return limits[0], limits[1], limits[2]


def init_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    if conn.execute("PRAGMA user_version").fetchone()[0] < 2:
        # Read failures and workspace-relative paths require a fresh index.
        conn.execute("DROP TABLE IF EXISTS chunks_fts")
        conn.execute("DROP TABLE IF EXISTS chunks")
        conn.execute("DROP TABLE IF EXISTS files")
        conn.execute("PRAGMA user_version=2")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS files (
            source_file TEXT PRIMARY KEY,
            content_hash TEXT NOT NULL,
            indexed_at REAL NOT NULL,
            reason TEXT NOT NULL,
            page_count INTEGER,
            pages_without_text INTEGER
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS chunks (
            chunk_id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_file TEXT NOT NULL,
            locator TEXT NOT NULL,
            content TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
            content, locator, source_file,
            content='chunks',
            content_rowid='chunk_id'
        )
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS chunks_ai AFTER INSERT ON chunks BEGIN
            INSERT INTO chunks_fts(rowid, content, locator, source_file)
            VALUES (new.chunk_id, new.content, new.locator, new.source_file);
        END
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS chunks_ad AFTER DELETE ON chunks BEGIN
            INSERT INTO chunks_fts(chunks_fts, rowid, content, locator, source_file)
            VALUES ('delete', old.chunk_id, old.content, old.locator, old.source_file);
        END
    """)
    conn.commit()
    return conn


def chunk_segments(segments: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Split segments in order into chunks of at most _CHUNK_MAX_CHARS.

    Prefer blank lines and whitespace; hard-cut runs without whitespace.
    """
    chunks: list[tuple[str, str]] = []
    for locator, text in segments:
        text = text.strip()
        if not text:
            continue
        if len(text) <= _CHUNK_MAX_CHARS:
            chunks.append((locator, text))
            continue
        blocks = [b.strip() for b in text.split("\n\n") if b.strip()]
        current = ""
        part = 1
        for block in blocks:
            if current and len(current) + len(block) + 2 > _CHUNK_MAX_CHARS:
                chunks.append((_part_locator(locator, part), current))
                part += 1
                current = ""
            while len(block) > _CHUNK_MAX_CHARS:
                cut = _CHUNK_MAX_CHARS
                while cut > 0 and not block[cut].isspace():
                    cut -= 1
                if cut == 0:
                    cut = _CHUNK_MAX_CHARS
                chunks.append((_part_locator(locator, part), block[:cut].rstrip()))
                part += 1
                block = block[cut:].lstrip()
            current = f"{current}\n\n{block}" if current else block
        if current:
            chunks.append((_part_locator(locator, part), current))
    return chunks


def _part_locator(locator: str, part: int) -> str:
    if part == 1 and not locator:
        return ""
    return f"{locator} part {part}".strip()


def _file_hash(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()[:16]


def _reindex_file(
    conn: sqlite3.Connection, rel: str, path: Path, content_hash: str,
    max_file_mb: float, max_text_mb: float,
) -> int:
    conn.execute("DELETE FROM chunks WHERE source_file = ?", (rel,))
    conn.execute(
        "INSERT OR REPLACE INTO files"
        " (source_file, content_hash, indexed_at, reason)"
        " VALUES (?, ?, ?, 'reading did not finish')",
        (rel, content_hash, time.time()),
    )
    conn.commit()
    page_counts = PdfPageCounts() if path.suffix.lower() == ".pdf" else None
    reasons: list[str] = []
    try:
        segments = extract_text(
            path, max_file_mb=max_file_mb, page_counts=page_counts, reasons=reasons,
        )
    except Exception as e:
        # Catch format-specific parser errors broadly so one corrupt or
        # misnamed file cannot abort indexing.
        reason = " ".join(f"{type(e).__name__}: {e}".splitlines())
        conn.execute(
            "UPDATE files SET reason = ? WHERE source_file = ?",
            (reason, rel),
        )
        return 0
    kept: list[tuple[str, str]] = []
    remaining = max_text_mb * 1024 * 1024
    for locator, text in segments:
        encoded = text.encode("utf-8")
        if len(encoded) > remaining:
            kept.append((locator, encoded[:int(remaining)].decode("utf-8", errors="ignore")))
            reasons.append(f"only the first {max_text_mb} MB of text is indexed")
            break
        kept.append((locator, text))
        remaining -= len(encoded)
    chunks = chunk_segments(kept)
    for locator, content in chunks:
        conn.execute(
            "INSERT INTO chunks (source_file, locator, content) VALUES (?, ?, ?)",
            (rel, locator, content),
        )
    conn.execute(
        "UPDATE files SET reason = ?, page_count = ?, pages_without_text = ?"
        " WHERE source_file = ?",
        (
            "; ".join(" ".join(reason.splitlines()) for reason in reasons),
            page_counts.total if page_counts is not None else None,
            page_counts.without_text if page_counts is not None else None, rel,
        ),
    )
    return len(chunks)


def index_documents(*, quiet: bool = False) -> int:
    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    conn = init_db(DB_PATH)
    max_file_mb, max_text_mb, _ = _load_limits()

    known = {
        row[0]: row[1]
        for row in conn.execute("SELECT source_file, content_hash FROM files")
    }

    seen: set[str] = set()
    indexed = unchanged = 0
    chunk_count = 0
    for directory in (DOCS_DIR, WORKSPACE / "shared"):
        for path in sorted(directory.rglob("*")):
            if not path.is_file() or path.is_symlink():
                continue
            if path.suffix.lower() not in SUPPORTED_EXTENSIONS:
                continue
            rel = path.relative_to(WORKSPACE).as_posix()
            seen.add(rel)
            content_hash = ""
            reason = ""
            try:
                size = path.stat().st_size
                if size > max_file_mb * 1024 * 1024:
                    reason = f"file is {size / (1024 * 1024):.1f} MB, over the {max_file_mb} MB limit"
                else:
                    content_hash = _file_hash(path)
            except OSError as e:
                reason = " ".join(f"{type(e).__name__}: {e}".splitlines())
            if reason:
                conn.execute("DELETE FROM chunks WHERE source_file = ?", (rel,))
                conn.execute(
                    "INSERT OR REPLACE INTO files"
                    " (source_file, content_hash, indexed_at, reason)"
                    " VALUES (?, '', ?, ?)",
                    (rel, time.time(), reason),
                )
                conn.commit()
                continue
            if known.get(rel) == content_hash:
                unchanged += 1
                continue
            n = _reindex_file(conn, rel, path, content_hash, max_file_mb, max_text_mb)
            if n:
                indexed += 1
                chunk_count += n
            # Commit per file so an unexpected failure later in the crawl keeps
            # everything indexed so far instead of throwing the run away.
            conn.commit()

    removed = 0
    for rel in set(known) - seen:
        conn.execute("DELETE FROM chunks WHERE source_file = ?", (rel,))
        conn.execute("DELETE FROM files WHERE source_file = ?", (rel,))
        removed += 1

    conn.commit()
    unread_count = conn.execute("SELECT count(*) FROM files WHERE reason != ''").fetchone()[0]
    if not quiet:
        unread = conn.execute(
            "SELECT source_file, reason FROM files WHERE reason != ''"
            " ORDER BY source_file LIMIT 50",
        ).fetchall()
        no_text_count = conn.execute(
            "SELECT count(*) FROM files WHERE pages_without_text > 0",
        ).fetchone()[0]
        no_text = conn.execute(
            "SELECT source_file, pages_without_text, page_count FROM files"
            " WHERE pages_without_text > 0 ORDER BY source_file LIMIT 50",
        ).fetchall()
    conn.close()
    if not quiet:
        print(
            f"indexed {indexed} file(s) ({chunk_count} chunks), "
            f"{unchanged} unchanged, {removed} removed"
        )
        for rel, reason in unread:
            print(f"{rel}: {reason}")
        if unread_count > len(unread):
            print(f"and {unread_count - len(unread)} more")
        for rel, without_text, total in no_text:
            print(f"{rel}: {without_text} of {total} pages gave no text")
        if no_text_count > len(no_text):
            print(f"and {no_text_count - len(no_text)} more")
    return unread_count


if __name__ == "__main__":
    index_documents()
