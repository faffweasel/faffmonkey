"""Index configured memory paths into SQLite FTS5.

Indexes MEMORY.md and the workspace paths in config.json.
Chunks by heading structure and stores the index in skills-data/memory-search/index.sqlite.
Uses SHA-256 content hashing for incremental updates.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from providers import EmbeddingError, embed, load_config, vec_to_blob

DEFAULT_CONFIG = json.loads(
    (Path(__file__).parent.parent / "config.json").read_text(encoding="utf-8")
)


@dataclass(frozen=True)
class IndexResult:
    summary: str
    embedding_error: str | None = None


def init_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=60)
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.execute("BEGIN IMMEDIATE")
    if conn.execute("PRAGMA user_version").fetchone()[0] < 1:
        # Cached file hashes must be cleared so every file is indexed again.
        conn.execute("DROP TABLE IF EXISTS embeddings")
        conn.execute("DROP TABLE IF EXISTS embedding_model")
        conn.execute("DROP TABLE IF EXISTS chunks_fts")
        conn.execute("DROP TABLE IF EXISTS chunks")
        conn.execute("DROP TABLE IF EXISTS file_hashes")
        conn.execute("PRAGMA user_version=1")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS chunks (
            chunk_id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_file TEXT NOT NULL,
            start_line INTEGER NOT NULL,
            end_line INTEGER NOT NULL,
            heading TEXT NOT NULL,
            content TEXT NOT NULL,
            doc_date TEXT
        )
    """)
    conn.execute("""
        CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
            content, heading, source_file,
            content='chunks',
            content_rowid='chunk_id'
        )
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS chunks_ai AFTER INSERT ON chunks BEGIN
            INSERT INTO chunks_fts(rowid, content, heading, source_file)
            VALUES (new.chunk_id, new.content, new.heading, new.source_file);
        END
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS chunks_ad AFTER DELETE ON chunks BEGIN
            INSERT INTO chunks_fts(chunks_fts, rowid, content, heading, source_file)
            VALUES ('delete', old.chunk_id, old.content, old.heading, old.source_file);
        END
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS file_hashes (
            file_path TEXT PRIMARY KEY,
            content_hash TEXT NOT NULL,
            indexed_at REAL NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS embeddings (
            chunk_id INTEGER PRIMARY KEY REFERENCES chunks(chunk_id) ON DELETE CASCADE,
            embedding BLOB NOT NULL
        )
    """)
    conn.execute("CREATE TABLE IF NOT EXISTS embedding_model (model TEXT NOT NULL)")
    conn.commit()
    return conn


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def doc_date_for(path: Path) -> str:
    """Date used for recency weighting: a YYYY-MM-DD in the filename (daily
    logs) wins; otherwise the file's mtime date."""
    m = re.search(r"(\d{4}-\d{2}-\d{2})", path.name)
    if m:
        return m.group(1)
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return ""
    return time.strftime("%Y-%m-%d", time.localtime(mtime))


def chunk_markdown(text: str, max_chars: int = DEFAULT_CONFIG["max_chunk_chars"]) -> list[dict]:
    lines = text.split("\n")
    chunks: list[dict] = []
    current_heading = "(top)"
    current_lines: list[str] = []
    current_start = 1

    def flush() -> None:
        if not current_lines:
            return
        content = "\n".join(current_lines).strip()
        if not content:
            return
        if len(content) <= max_chars:
            chunks.append({
                "heading": current_heading,
                "content": content,
                "start_line": current_start,
                "end_line": current_start + len(current_lines) - 1,
            })
        else:
            _split_oversized("\n".join(current_lines), current_heading, current_start, max_chars, chunks)

    for i, line in enumerate(lines, start=1):
        if re.match(r"^#{1,6}\s", line):
            flush()
            current_heading = line.lstrip("#").strip()
            current_lines = [line]
            current_start = i
        else:
            current_lines.append(line)

    flush()
    return chunks


def _split_oversized(
    content: str, heading: str, start_line: int, max_chars: int, chunks: list[dict]
) -> None:
    buf = ""
    chunk_start = start_line
    chunk_end = start_line

    def flush() -> None:
        nonlocal buf
        if buf.strip():
            chunks.append({
                "heading": heading,
                "content": buf.strip(),
                "start_line": chunk_start,
                "end_line": chunk_end,
            })
        buf = ""

    def add_block(block: str, first: int, last: int) -> None:
        nonlocal buf, chunk_start, chunk_end
        separator = "\n" * (first - chunk_end) if buf else ""
        if buf and len(buf) + len(separator) + len(block) > max_chars:
            flush()
        if buf:
            buf += separator + block
        else:
            buf = block
            chunk_start = first
        chunk_end = last

    line_number = start_line
    for block in re.split(r"(\n\n+)", content):
        block_start = line_number
        line_number += block.count("\n")
        if not block or block.startswith("\n\n"):
            continue
        if len(block) <= max_chars:
            add_block(block, block_start, line_number)
            continue
        for offset, line in enumerate(block.split("\n")):
            source_line = block_start + offset
            if len(line) <= max_chars:
                add_block(line, source_line, source_line)
                continue
            flush()
            remaining = line.strip()
            while remaining:
                end = max_chars
                if len(remaining) > max_chars:
                    boundaries = list(re.finditer(r"\s+", remaining[:max_chars + 1]))
                    if boundaries:
                        end = boundaries[-1].start()
                piece = remaining[:end].rstrip()
                chunks.append({
                    "heading": heading,
                    "content": piece,
                    "start_line": source_line,
                    "end_line": source_line,
                })
                remaining = remaining[end:].lstrip()
    flush()


def collect_files(workspace: Path, index_paths: list[str]) -> list[Path]:
    files: list[Path] = []
    memory_md = workspace / "MEMORY.md"
    if memory_md.exists():
        files.append(memory_md)
    for rel in index_paths:
        target = workspace / rel
        if target.is_file() and target.suffix == ".md":
            if target not in files:
                files.append(target)
        elif target.is_dir():
            for md in sorted(target.rglob("*.md")):
                if md not in files:
                    files.append(md)
    return files


def index_file(
    conn: sqlite3.Connection,
    workspace: Path,
    path: Path,
    max_chars: int,
    force: bool,
) -> int:
    rel = str(path.relative_to(workspace))
    current_hash = file_sha256(path)

    if not force:
        row = conn.execute(
            "SELECT content_hash FROM file_hashes WHERE file_path = ?", (rel,)
        ).fetchone()
        if row and row[0] == current_hash:
            return 0

    conn.execute("DELETE FROM chunks WHERE source_file = ?", (rel,))
    conn.execute("DELETE FROM file_hashes WHERE file_path = ?", (rel,))

    text = path.read_text(encoding="utf-8", errors="replace")
    chunks = chunk_markdown(text, max_chars)

    now = time.time()
    doc_date = doc_date_for(path)
    indexed = 0
    for chunk in chunks:
        conn.execute(
            """INSERT INTO chunks (source_file, start_line, end_line, heading, content, doc_date)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (rel, chunk["start_line"], chunk["end_line"], chunk["heading"], chunk["content"], doc_date),
        )
        indexed += 1

    conn.execute(
        "INSERT OR REPLACE INTO file_hashes (file_path, content_hash, indexed_at) VALUES (?, ?, ?)",
        (rel, current_hash, now),
    )
    conn.commit()
    return indexed


def embed_missing(
    conn: sqlite3.Connection, embedding_config: dict, *, embed_all: bool = False,
) -> IndexResult:
    """Commit each vector without holding a write lock during network calls."""
    model = embedding_config.get("model", "")
    if not isinstance(model, str):
        model = ""
    recorded = conn.execute("SELECT model FROM embedding_model").fetchone()
    if recorded is None or recorded[0] != model:
        conn.execute("DELETE FROM embeddings")
        conn.execute("DELETE FROM embedding_model")
        conn.execute("INSERT INTO embedding_model (model) VALUES (?)", (model,))
        conn.commit()

    pending = conn.execute(
        """SELECT c.chunk_id, c.content FROM chunks c
           LEFT JOIN embeddings e ON e.chunk_id = c.chunk_id
           WHERE e.chunk_id IS NULL ORDER BY c.chunk_id"""
    ).fetchall()
    deadline = None if embed_all else time.monotonic() + 60
    embedded = 0
    reason = ""
    embedding_error = None
    if embed_all:
        print(f"Embedding {len(pending)} chunks without a vector...", flush=True)
    for chunk_id, content in pending:
        remaining = 30 if deadline is None else deadline - time.monotonic()
        if remaining <= 0:
            reason = " Embedding stopped after 60 seconds."
            break
        try:
            vec = embed(content, embedding_config, timeout=min(30, remaining))
        except EmbeddingError as exc:
            embedding_error = str(exc)
            reason = f" Embedding failed: {embedding_error}."
            break
        cursor = conn.execute(
            """INSERT OR IGNORE INTO embeddings (chunk_id, embedding)
               SELECT chunk_id, ? FROM chunks WHERE chunk_id = ?
               AND EXISTS (SELECT 1 FROM embedding_model WHERE model = ?)""",
            (vec_to_blob(vec), chunk_id, model),
        )
        conn.commit()
        embedded += cursor.rowcount
        if embed_all:
            print(f"Embedded {embedded}/{len(pending)} chunks.", flush=True)
    missing = conn.execute(
        """SELECT COUNT(*) FROM chunks c LEFT JOIN embeddings e ON e.chunk_id = c.chunk_id
           WHERE e.chunk_id IS NULL"""
    ).fetchone()[0]
    return IndexResult(
        f" Embedded {embedded} chunks; {missing} chunks without a vector.{reason}",
        embedding_error,
    )


def show_stats(conn: sqlite3.Connection) -> None:
    chunk_count = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    file_count = conn.execute("SELECT COUNT(*) FROM file_hashes").fetchone()[0]
    emb_count = conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0]
    last = conn.execute("SELECT MAX(indexed_at) FROM file_hashes").fetchone()[0]
    last_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(last)) if last else "never"
    print(f"Files indexed: {file_count}")
    print(f"Chunks: {chunk_count}")
    print(f"Embeddings: {emb_count}")
    print(f"Last indexed: {last_str}")


def clear_all(conn: sqlite3.Connection) -> None:
    conn.execute("DELETE FROM embeddings")
    conn.execute("DELETE FROM chunks")
    conn.execute("DELETE FROM file_hashes")
    conn.commit()
    print("Index cleared.")


def load_skill_config(skill_data: Path) -> dict:
    config = DEFAULT_CONFIG.copy()
    try:
        live_config = json.loads((skill_data / "config.json").read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return config
    if isinstance(live_config, dict):
        config.update(live_config)
    return config


def ensure_config(skill_data: Path) -> None:
    config_path = skill_data / "config.json"
    if config_path.exists():
        return
    skill_data.mkdir(parents=True, exist_ok=True)
    template = Path(__file__).parent.parent / "config.json"
    config_path.write_text(template.read_text(encoding="utf-8"), encoding="utf-8")


def run_index(
    workspace: Path, skill_data: Path, force: bool = False, *, embed_all: bool = False,
) -> IndexResult:
    """Refresh the index and return its summary and any embedding failure.

    Called by main() and by search.py before every query, so the index is
    self-maintaining: no cron job and no manual index step are required.
    Incremental: files are hashed and only changed ones are re-read.
    """
    ensure_config(skill_data)
    conn = init_db(skill_data / "index.sqlite")
    try:
        config = load_skill_config(skill_data)
        index_paths = config["index_paths"]
        max_chars = config["max_chunk_chars"]
        embedding_config = load_config(workspace)

        files = collect_files(workspace, index_paths)
        total = 0
        skipped = 0
        for f in files:
            count = index_file(conn, workspace, f, max_chars, force)
            if count == 0 and not force:
                skipped += 1
            else:
                total += count

        indexed_files = {str(f.relative_to(workspace)) for f in files}
        db_files = {row[0] for row in conn.execute("SELECT file_path FROM file_hashes").fetchall()}
        stale = db_files - indexed_files
        for st in stale:
            conn.execute("DELETE FROM chunks WHERE source_file = ?", (st,))
            conn.execute("DELETE FROM file_hashes WHERE file_path = ?", (st,))
        conn.execute("DELETE FROM embeddings WHERE chunk_id NOT IN (SELECT chunk_id FROM chunks)")
        conn.commit()

        summary = (
            f"Indexed {total} chunks from {len(files) - skipped} files ({skipped} unchanged)."
            if files else "No memory files found to index."
        )
        if embedding_config is not None:
            embeddings = embed_missing(conn, embedding_config, embed_all=embed_all)
            return IndexResult(summary + embeddings.summary, embeddings.embedding_error)
        return IndexResult(summary)
    finally:
        conn.close()


def main() -> None:
    args = sys.argv[1:]
    if "--test-embedding" in args:
        try:
            faff_home = os.environ.get("FAFF_HOME", "")
            if not faff_home:
                raise EmbeddingError("FAFF_HOME not set")
            config = load_config(Path(faff_home) / "workspace")
            if config is None:
                raise EmbeddingError(
                    "state/memory-search.json is missing, unreadable or invalid (expected a JSON object)"
                )
            embed("Embedding connection test.", config)
        except EmbeddingError as exc:
            print(str(exc), file=sys.stderr)
            sys.exit(1)
        print("Test embedding succeeded.")
        return

    workspace_env = os.environ.get("WORKSPACE", "")
    if not workspace_env:
        print("error: WORKSPACE not set", file=sys.stderr)
        sys.exit(1)
    workspace = Path(workspace_env)
    skill_data_env = os.environ.get("SKILL_DATA", "")
    if not skill_data_env:
        print("error: SKILL_DATA not set", file=sys.stderr)
        sys.exit(1)
    skill_data = Path(skill_data_env)

    if not workspace.is_dir():
        print("error: WORKSPACE not set or invalid", file=sys.stderr)
        sys.exit(1)

    ensure_config(skill_data)

    force = "--force" in args
    stats = "--stats" in args
    clear = "--clear" in args

    if clear or stats:
        conn = init_db(skill_data / "index.sqlite")
        if clear:
            clear_all(conn)
        else:
            show_stats(conn)
        conn.close()
        return

    result = run_index(workspace, skill_data, force=force, embed_all="--embed-all" in args)
    print(result.summary)
    if "--embed-all" in args and result.embedding_error is not None:
        sys.exit(1)


if __name__ == "__main__":
    main()
