"""Refresh and read indexed document passages without opening the requested path.

Usage: read.py <path> [--from "<place>"]
"""
from __future__ import annotations

import argparse
import shlex
import sqlite3
import sys

from index import DB_PATH, _load_limits, index_documents

# Standalone skill scripts keep their output within runtime/tools.py's caps.
_MAX_LINES = 2000
_MAX_OUTPUT_BYTES = 50 * 1024


def _footer(path: str, notices: list[str], next_place: str | None) -> str:
    last = (
        "Next: " + shlex.join(["read", path, "--from", next_place])
        if next_place is not None else f"End of {path}."
    )
    return "\n".join([*notices, last]) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description="Read indexed document text in parts")
    ap.add_argument("path", help="Workspace path shown by search")
    ap.add_argument("--from", dest="place", help="Passage location shown by search or read")
    args = ap.parse_args()

    index_documents(quiet=True)
    _, _, read_chars = _load_limits()
    conn = sqlite3.connect(str(DB_PATH))
    try:
        file = conn.execute(
            "SELECT reason, page_count, pages_without_text FROM files WHERE source_file = ?",
            (args.path,),
        ).fetchone()
        passages = conn.execute(
            "SELECT locator, content FROM chunks WHERE source_file = ? ORDER BY chunk_id",
            (args.path,),
        ).fetchall()
    finally:
        conn.close()

    if file is None:
        print(f"{args.path} is not in the index.", file=sys.stderr)
        return 1
    reason, total, without_text = file
    notices: list[str] = []
    if reason:
        notices.append(f"{args.path}: {reason}")
    if without_text:
        notices.append(f"{args.path}: {without_text} of {total} pages gave no text")

    if not passages:
        print("\n".join([*notices, f"No text read from {args.path}."]))
        return 0

    start = 0
    if args.place is not None:
        start = next((
            i for i, (place, _) in enumerate(passages)
            if place == args.place or place == f"{args.place} part 1"
        ), None)
        if start is None:
            print("\n".join([f"{args.path} has no text at {args.place}.", *notices]))
            return 0

    body = ""
    text_chars = 0
    output = _footer(args.path, notices, None)
    for i in range(start, len(passages)):
        place, text = passages[i]
        passage = f"[{place}]\n{text}\n" if place else f"{text}\n"
        next_place = passages[i + 1][0] if i + 1 < len(passages) else None
        candidate = body + passage + _footer(args.path, notices, next_place)
        if body and (
            text_chars + len(text) > read_chars
            or len(candidate.splitlines()) >= _MAX_LINES
            or len(candidate.encode("utf-8")) >= _MAX_OUTPUT_BYTES
        ):
            break
        body += passage
        text_chars += len(text)
        output = candidate
    print(output, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
