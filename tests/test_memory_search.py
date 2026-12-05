from __future__ import annotations

import hashlib
import http.client
import json
import os
import sqlite3
import sys
import urllib.error
from collections.abc import Iterator
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

SCRIPTS_DIR = Path(__file__).parent.parent / "templates" / "workspace" / "skills" / "memory-search" / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from datetime import date, datetime

from index import (
    chunk_markdown, clear_all, collect_files, doc_date_for, ensure_config,
    index_file, init_db, load_skill_config, main as index_main, run_index,
)
from providers import EmbeddingError, blob_to_vec, cosine_similarity, embed, load_config, vec_to_blob
from search import (
    detect_mode, fts_search, load_half_life,
    main as search_main, recency_weight, rrf_merge, snippet,
)



class TestChunkMarkdown:
    def test_single_heading(self):
        text = "# Title\nSome content here."
        chunks = chunk_markdown(text)
        assert len(chunks) == 1
        assert chunks[0]["heading"] == "Title"
        assert "Some content here." in chunks[0]["content"]
        assert chunks[0]["start_line"] == 1
        assert chunks[0]["end_line"] == 2

    def test_no_heading_uses_top(self):
        text = "Just some text without headings.\nMore text."
        chunks = chunk_markdown(text)
        assert len(chunks) == 1
        assert chunks[0]["heading"] == "(top)"

    @pytest.mark.parametrize("text", ["", "   \n\n  \n"], ids=["empty", "whitespace"])
    def test_empty_file(self, text):
        assert chunk_markdown(text) == []

    def test_heading_only(self):
        text = "# Just a heading"
        chunks = chunk_markdown(text)
        assert len(chunks) == 1
        assert chunks[0]["heading"] == "Just a heading"

    def test_nested_headings(self):
        text = "# H1\ncontent\n## H2\ncontent\n### H3\ncontent"
        chunks = chunk_markdown(text)
        assert chunks == [
            {"heading": "H1", "content": "# H1\ncontent", "start_line": 1, "end_line": 2},
            {"heading": "H2", "content": "## H2\ncontent", "start_line": 3, "end_line": 4},
            {"heading": "H3", "content": "### H3\ncontent", "start_line": 5, "end_line": 6},
        ]

    def test_long_bullet_list_keeps_lines(self):
        """Every bullet stays whole and its range names the original file lines."""
        lines = ["# Long bullet lists"] + [
            f"- item {i}: " + "x" * 36 for i in range(1, 61)
        ]

        chunks = chunk_markdown("\n".join(lines))

        assert [(c["start_line"], c["end_line"]) for c in chunks] == [(1, 34), (35, 61)]
        for chunk in chunks:
            first, last = chunk["start_line"], chunk["end_line"]
            assert chunk["content"] == "\n".join(lines[first - 1:last]).strip()
            assert len(chunk["content"]) <= 1600
            assert chunk["heading"] == "Long bullet lists"

    @pytest.mark.parametrize(("first_line", "heading"), [
        ("# Mixed", "Mixed"), ("Introduction.", "(top)"),
    ])
    def test_mixed_section_keeps_source_line_numbers(self, first_line, heading):
        """Blank runs preserve offsets and each long-line piece names only its source line."""
        long_line = "  ".join(f"word{i:02d}" for i in range(30))
        lines = [
            "", "", first_line, "First paragraph.", "Still first.",
            "", "", "", "Second paragraph " + "x" * 45,
            "", "", long_line, "", "", "", "Last paragraph.", "Tail.",
        ]

        chunks = chunk_markdown("\n".join(lines), max_chars=80)

        assert [(c["start_line"], c["end_line"]) for c in chunks] == [
            (3, 5), (9, 9), (12, 12), (12, 12), (12, 12), (16, 17),
        ]
        for chunk in chunks:
            assert len(chunk["content"]) <= 80
            assert chunk["heading"] == heading
        for chunk in chunks[:2] + chunks[5:]:
            assert chunk["content"] == "\n".join(
                lines[chunk["start_line"] - 1:chunk["end_line"]],
            ).strip()
        assert " ".join(c["content"] for c in chunks[2:5]).split() == long_line.split()

    def test_blank_runs_inside_chunk_are_preserved(self):
        """Packed paragraphs retain every intervening blank line."""
        lines = ["# Test", "First.", "", "", "", "Second.", "", "x" * 70]

        chunks = chunk_markdown("\n".join(lines), max_chars=40)

        assert [(c["start_line"], c["end_line"]) for c in chunks] == [
            (1, 6), (8, 8), (8, 8),
        ]
        assert chunks[0]["content"] == "\n".join(lines[:6])
        assert "".join(c["content"] for c in chunks[1:]) == lines[7]
        assert all(len(c["content"]) <= 40 for c in chunks)



class TestFTS5:
    @pytest.fixture()
    def db(self, tmp_path):
        db_path = tmp_path / "test.sqlite"
        return init_db(db_path)

    @pytest.fixture()
    def workspace(self, ws):
        mem_dir = ws / "memory"
        mem_dir.mkdir()
        return ws

    def test_search_across_files(self, db, workspace):
        f1 = workspace / "memory" / "2024-01-01.md"
        f1.write_text("# Monday\nWorked on database migration.")
        f2 = workspace / "memory" / "2024-01-02.md"
        f2.write_text("# Tuesday\nFixed the authentication bug.")

        index_file(db, workspace, f1, 1600, force=False)
        index_file(db, workspace, f2, 1600, force=False)

        results = fts_search(db, "authentication", 10, today=date(2026, 8, 6), half_life_days=0)
        assert [(r["source_file"], r["content"]) for r in results] == [
            ("memory/2024-01-02.md", "# Tuesday\nFixed the authentication bug."),
        ]

        results = fts_search(db, "migration", 10, today=date(2026, 8, 6), half_life_days=0)
        assert [r["source_file"] for r in results] == ["memory/2024-01-01.md"]

    def test_search_no_results(self, db, workspace):
        f = workspace / "memory" / "2024-01-01.md"
        f.write_text("# Test\nNothing relevant here.")
        index_file(db, workspace, f, 1600, force=False)
        results = fts_search(db, "xyznonexistent", 10, today=date(2026, 8, 6), half_life_days=0)
        assert results == []

    def test_hyphenated_compound_matches_adjacent_words(self, db, workspace):
        """A compound requires both words next to each other, in order."""
        contents = [
            "alpha-beta", "alpha beta", "alpha", "beta",
            "alpha unrelated beta", "beta alpha",
        ]
        for i, content in enumerate(contents):
            path = workspace / "memory" / f"{i}.md"
            path.write_text(content)
            index_file(db, workspace, path, 1600, force=False)

        results = fts_search(db, "alpha-beta", 10, today=date(2026, 8, 6), half_life_days=0)

        assert {r["content"] for r in results} == {"alpha-beta", "alpha beta"}

    @pytest.mark.parametrize(("query", "expected"), [
        ("alpha-beta audit", {"alpha-beta", "alpha beta", "audit"}),
        ("AND", {"AND"}),
        ("OR", {"OR"}),
        ("NOT", {"NOT"}),
        ("audit AND beta", {
            "audit", "AND", "alpha-beta", "alpha beta", "beta",
            "alpha unrelated beta",
        }),
        ("audit OR", {"audit", "OR"}),
        ("-alpha-beta", {"alpha-beta", "alpha beta"}),
        ("--alpha--beta", {"alpha-beta", "alpha beta"}),
        ('"alpha-beta"', {"alpha-beta", "alpha beta"}),
        ("(alpha-beta)", {"alpha-beta", "alpha beta"}),
        ("", set()),
        ("   ", set()),
        ("!@#$%", set()),
        ("--- ___", set()),
        ('"()"', set()),
    ])
    def test_query_terms_are_literals(self, db, workspace, query, expected):
        """Terms are OR alternatives; punctuation cannot introduce FTS syntax."""
        contents = [
            "alpha-beta", "alpha beta", "alpha", "beta",
            "alpha unrelated beta", "audit", "AND", "OR", "NOT",
        ]
        for i, content in enumerate(contents):
            path = workspace / "memory" / f"{i}.md"
            path.write_text(content)
            index_file(db, workspace, path, 1600, force=False)

        results = fts_search(db, query, 20, today=date(2026, 8, 6), half_life_days=0)

        assert {r["content"] for r in results} == expected



class TestRecencyWeighting:
    @pytest.fixture()
    def db(self, tmp_path):
        return init_db(tmp_path / "test.sqlite")

    @pytest.fixture()
    def workspace(self, tmp_path):
        ws = tmp_path / "workspace"
        (ws / "memory").mkdir(parents=True)
        return ws

    def test_doc_date_from_mtime_when_undated(self, workspace):
        f = workspace / "MEMORY.md"
        f.write_text("# Index\ncontent")
        modified = datetime(2020, 3, 4, 12).timestamp()
        os.utime(f, (modified, modified))
        assert doc_date_for(f) == "2020-03-04"

    def test_recency_weight_halves_per_half_life(self):
        today = date(2026, 8, 6)
        assert recency_weight("2026-08-06", today, 30) == 1.0
        assert recency_weight("2026-07-07", today, 30) == pytest.approx(0.5)
        assert recency_weight(None, today, 30) == 1.0
        assert recency_weight("not-a-date", today, 30) == 1.0
        assert recency_weight("2026-01-01", today, 0) == 1.0

    def test_future_dates_not_boosted(self):
        assert recency_weight("2026-12-31", date(2026, 8, 6), 30) == 1.0

    def test_fresh_note_outranks_stale_note(self, db, workspace):
        stale = workspace / "memory" / "2026-02-01.md"
        stale.write_text(
            "# Deploy\ndeploy pipeline deploy pipeline deploy pipeline broken badly"
        )
        fresh = workspace / "memory" / "2026-08-05.md"
        fresh.write_text("# Deploy\ndeploy pipeline fixed")
        index_file(db, workspace, stale, 1600, force=False)
        index_file(db, workspace, fresh, 1600, force=False)

        undecayed = fts_search(db, "deploy pipeline", 10, today=date(2026, 8, 6), half_life_days=0)
        assert undecayed[0]["source_file"] == "memory/2026-02-01.md"

        decayed = fts_search(
            db, "deploy pipeline", 10,
            today=date(2026, 8, 6), half_life_days=30,
        )
        assert decayed[0]["source_file"] == "memory/2026-08-05.md"

    def test_load_half_life_config(self, tmp_path):
        assert load_half_life(tmp_path) == 30.0
        (tmp_path / "config.json").write_text(json.dumps({"recency_half_life_days": 7}))
        assert load_half_life(tmp_path) == 7.0
        (tmp_path / "config.json").write_text(json.dumps({"recency_half_life_days": 0}))
        assert load_half_life(tmp_path) == 0.0



class TestIncrementalIndexing:
    @pytest.fixture()
    def setup(self, tmp_path, ws):
        (ws / "memory").mkdir()
        skill_data = tmp_path / "skill-data"
        skill_data.mkdir()
        db_path = skill_data / "index.sqlite"
        conn = init_db(db_path)
        return ws, conn

    def test_unchanged_file_skipped(self, setup):
        ws, conn = setup
        f = ws / "memory" / "test.md"
        f.write_text("# Test\nSome content.")

        count1 = index_file(conn, ws, f, 1600, force=False)
        assert count1 == 1

        count2 = index_file(conn, ws, f, 1600, force=False)
        assert count2 == 0

    def test_changed_file_reindexed(self, setup):
        ws, conn = setup
        f = ws / "memory" / "test.md"
        f.write_text("# Test\nOriginal content.")

        count1 = index_file(conn, ws, f, 1600, force=False)
        assert count1 == 1

        f.write_text("# Test\nUpdated content with more words.")

        count2 = index_file(conn, ws, f, 1600, force=False)
        assert count2 == 1

        chunks = conn.execute("SELECT content FROM chunks WHERE source_file = ?",
                              (str(f.relative_to(ws)),)).fetchall()
        assert len(chunks) == 1
        assert "Updated" in chunks[0][0]

    def test_force_reindexes_unchanged(self, setup):
        ws, conn = setup
        f = ws / "memory" / "test.md"
        f.write_text("# Test\nContent.")

        index_file(conn, ws, f, 1600, force=False)
        count = index_file(conn, ws, f, 1600, force=True)
        assert count == 1



class TestRRFMerge:
    @pytest.mark.parametrize("top_k, expected", [
        (2, [(1, "a"), (3, "c")]),
        (4, [(1, "a"), (3, "c"), (2, "b"), (4, "d")]),
    ])
    def test_merge_disjoint(self, top_k, expected):
        fts = [
            {"chunk_id": 1, "content": "a", "score": 1.0},
            {"chunk_id": 2, "content": "b", "score": 0.5},
        ]
        vec = [
            {"chunk_id": 3, "content": "c", "score": 0.9},
            {"chunk_id": 4, "content": "d", "score": 0.4},
        ]
        merged = rrf_merge(fts, vec, top_k=top_k)
        assert [(r["chunk_id"], r["content"]) for r in merged] == expected

    def test_merge_overlapping(self):
        fts = [
            {"chunk_id": 1, "content": "a", "score": 1.0},
            {"chunk_id": 2, "content": "b", "score": 0.5},
        ]
        vec = [
            {"chunk_id": 3, "content": "c", "score": 0.4},
            {"chunk_id": 2, "content": "b", "score": 0.9},
        ]
        merged = rrf_merge(fts, vec, top_k=3)
        assert [r["chunk_id"] for r in merged] == [2, 1, 3]

    def test_merge_empty_inputs(self):
        assert rrf_merge([], [], top_k=10) == []
        fts = [{"chunk_id": 1, "content": "a", "score": 1.0}]
        merged = rrf_merge(fts, [], top_k=10)
        assert len(merged) == 1
        assert merged[0]["chunk_id"] == 1

class TestVectorSerialisation:
    def test_round_trip(self):
        """Stored vectors use little-endian IEEE 754 binary32 values."""
        vec = [0.5, -1.0, 1.0]
        blob = bytes.fromhex("0000003f000080bf0000803f")
        assert vec_to_blob(vec) == blob
        assert blob_to_vec(blob) == vec



class TestCosineSimilarity:
    @pytest.mark.parametrize("a, b, expected", [
        ([1.0, 2.0, 3.0], [1.0, 2.0, 3.0], 1.0),
        ([1.0, 0.0], [0.0, 1.0], 0.0),
        ([1.0, 0.0], [-1.0, 0.0], -1.0),
        ([0.0, 0.0], [1.0, 2.0], 0.0),
        ([1.0, 2.0], [1.0, 2.0, 3.0], 0.0),
        ([1.0, 1.0], [2.0, 0.0], 0.7071067811865476),
    ], ids=["identical", "orthogonal", "opposite", "zero", "dimensions", "scaled-angle"])
    def test_similarity(self, a, b, expected):
        assert cosine_similarity(a, b) == pytest.approx(expected)



class TestConfigLoading:
    def test_load_config_with_embedding(self, ws):
        """Embedding settings come from the workspace's sibling state directory."""
        embedding = {
            "endpoint": "http://localhost:11434/api/embed",
            "model": "test",
            "format": "ollama",
            "api_key_env": "EMBEDDING_API_KEY",
        }
        state = ws.parent / "state"
        state.mkdir()
        (state / "memory-search.json").write_text(json.dumps(embedding))
        assert load_config(ws) == embedding

    def test_core_embedding_settings_leave_keyword_search_only(
        self, install, embedding_server, monkeypatch, capsys,
    ) -> None:
        """Core embedding settings cannot enable semantic search without skill settings."""
        _, _, state_config = install
        state_config.with_name("config.json").write_text(json.dumps({
            "embedding": {
                "endpoint": "https://operator.invalid/embed", "model": "m", "format": "openai",
            },
        }))
        monkeypatch.setattr(sys, "argv", ["search.py", "visa", "--json"])

        search_main()

        results = json.loads(capsys.readouterr().out)
        assert [result["snippet"] for result in results] == [
            "# Morning\nPrivate visa appointment.",
        ]
        embedding_server.assert_not_called()

    def test_load_skill_config_defaults(self, tmp_path):
        cfg = load_skill_config(tmp_path)
        assert cfg["index_paths"] == ["memory/"]
        assert cfg["max_chunk_chars"] == 1600

    def test_load_skill_config_unreadable(self, tmp_path):
        (tmp_path / "config.json").touch()
        seed = json.loads((SCRIPTS_DIR.parent / "config.json").read_text())
        with patch("index.Path.read_text", side_effect=PermissionError):
            assert load_skill_config(tmp_path) == seed

    def test_index_with_missing_chunk_limit(self, install):
        workspace, skill_data, _ = install
        (skill_data / "config.json").write_text('{"index_paths": ["memory/"]}')
        (workspace / "memory" / "note.md").write_text("word " * 400)
        run_index(workspace, skill_data)
        with sqlite3.connect(skill_data / "index.sqlite") as conn:
            lengths = conn.execute("SELECT length(content) FROM chunks ORDER BY chunk_id").fetchall()
        assert len(lengths) == 2
        assert all(length <= 1600 for (length,) in lengths)

    def test_ensure_config_creates_default(self, tmp_path):
        skill_data = tmp_path / "skill-data"
        skill_data.mkdir()
        ensure_config(skill_data)
        config_path = skill_data / "config.json"
        cfg = json.loads(config_path.read_text())
        assert cfg["index_paths"] == ["memory/"]
        assert cfg["max_chunk_chars"] == 1600
        assert cfg["recency_half_life_days"] == 30
        assert cfg["top_k"] == 10
        assert cfg["max_snippet_chars"] == 700
        assert "embedding" not in cfg

    def test_ensure_config_does_not_overwrite(self, tmp_path):
        skill_data = tmp_path / "skill-data"
        skill_data.mkdir()
        existing = {
            "index_paths": ["custom/"],
            "max_chunk_chars": 800,
            "embedding": {
                "provider": "ollama",
                "providers": {
                    "ollama": {"endpoint": "http://localhost:11434/api/embed"},
                },
            },
        }
        (skill_data / "config.json").write_text(json.dumps(existing))
        ensure_config(skill_data)
        cfg = json.loads((skill_data / "config.json").read_text())
        assert cfg == existing



class TestCollectFiles:
    def test_collects_memory_md_and_dir(self, ws):
        (ws / "MEMORY.md").write_text("# Index")
        mem = ws / "memory"
        mem.mkdir()
        (mem / "2024-01-01.md").write_text("# Day")
        (mem / "2024-01-02.md").write_text("# Day")
        (mem / "ignore.txt").write_text("not markdown")
        person = ws / "memory" / "person"
        person.mkdir(parents=True)
        (person / "alice.md").write_text("# Alice")
        (ws / "custom.md").write_text("# Custom")

        files = collect_files(ws, ["memory/", "memory/person/alice.md", "custom.md"])
        assert [str(f.relative_to(ws)) for f in files] == [
            "MEMORY.md", "memory/2024-01-01.md", "memory/2024-01-02.md",
            "memory/person/alice.md", "custom.md",
        ]

    def test_empty_workspace(self, ws):
        files = collect_files(ws, ["memory/"])
        assert files == []



class TestSnippet:
    @pytest.mark.parametrize("text", ["hello", "a" * 700], ids=["short", "exact-boundary"])
    def test_content_within_limit_is_unchanged(self, text):
        assert snippet(text, max_len=700) == text



class TestDetectMode:
    @pytest.fixture()
    def db_no_embeddings(self, tmp_path):
        db_path = tmp_path / "test.sqlite"
        conn = init_db(db_path)
        return conn

    @pytest.fixture()
    def db_with_embeddings(self, tmp_path):
        db_path = tmp_path / "test.sqlite"
        conn = init_db(db_path)
        conn.execute(
            "INSERT INTO chunks (source_file, start_line, end_line, heading, content) VALUES (?, ?, ?, ?, ?)",
            ("test.md", 1, 1, "test", "test"),
        )
        chunk_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO embeddings (chunk_id, embedding) VALUES (?, ?)",
            (chunk_id, vec_to_blob([0.1, 0.2])),
        )
        conn.commit()
        return conn

    def test_fts_when_no_embeddings(self, db_no_embeddings):
        assert detect_mode(db_no_embeddings, "") == "fts"

    def test_hybrid_when_embeddings_exist(self, db_with_embeddings):
        assert detect_mode(db_with_embeddings, "") == "hybrid"

    def test_explicit_fts(self, db_with_embeddings):
        assert detect_mode(db_with_embeddings, "fts") == "fts"

    def test_explicit_vector(self, db_no_embeddings):
        assert detect_mode(db_no_embeddings, "vector") == "vector"


class TestSearchConfiguration:
    @pytest.fixture()
    def search_data(self, install):
        workspace, skill_data, _ = install
        for i in range(12):
            (workspace / "memory" / f"result-{i}.md").write_text("needle " + "x" * 900)
        return skill_data

    @pytest.mark.parametrize(
        ("settings", "flags", "count", "max_chars"),
        [
            pytest.param({"top_k": 3}, [], 3, 700, id="configured_top_k-text"),
            pytest.param({"top_k": 2}, ["--top-k", "4"], 4, 700, id="flag_overrides_config-text"),
            pytest.param({"max_snippet_chars": 80}, [], 10, 80, id="configured_snippet_length-text"),
            pytest.param({}, [], 10, 700, id="neither_key-text"),
        ],
    )
    def test_search_limits(
        self, search_data, monkeypatch, capsys, settings, flags, count, max_chars,
    ):
        """Search honours configured limits, flag precedence and absent-key defaults."""
        config = {"recency_half_life_days": 0} | settings
        (search_data / "config.json").write_text(json.dumps(config))
        args = ["search.py", "needle", *flags]
        monkeypatch.setattr(sys, "argv", args)

        search_main()

        output = capsys.readouterr().out
        assert output.count("--- Result ") == count
        snippets = [line for line in output.splitlines() if line.startswith("needle ")]
        expected = ("needle " + "x" * 900)[:max_chars - 3] + "..."
        assert snippets == [expected] * count

    def test_json_uses_configured_snippet_limit(self, search_data, monkeypatch, capsys):
        """Structured results honor the configured snippet limit."""
        (search_data / "config.json").write_text('{"max_snippet_chars": 80, "recency_half_life_days": 0}')
        monkeypatch.setattr(sys, "argv", ["search.py", "needle", "--json"])

        search_main()

        results = json.loads(capsys.readouterr().out)
        assert [result["snippet"] for result in results] == ["needle " + "x" * 70 + "..."] * 10


class TestAutoIndexOnSearch:
    """Search builds or refreshes the index before every query so results
    include current files."""

    def test_search_picks_up_new_files(self, install, monkeypatch, capsys):
        workspace, skill_data, _ = install
        monkeypatch.setattr(sys, "argv", ["search.py", "visa"])
        search_main()
        first = capsys.readouterr()
        assert (skill_data / "index.sqlite").exists()
        assert "File: memory/note.md (lines 1-2)" in first.out
        assert "Private visa appointment." in first.out
        (workspace / "memory" / "later.md").write_text(
            "# Later\nThe dentist appointment moved to June 2."
        )
        monkeypatch.setattr(sys, "argv", ["search.py", "dentist"])
        search_main()
        out = capsys.readouterr().out
        assert "File: memory/later.md (lines 1-2)" in out
        assert "The dentist appointment moved to June 2." in out

    def test_search_rebuilds_v020_index(self, install, monkeypatch, capsys):
        """First search replaces an obsolete index even when its file hashes match."""
        workspace, skill_data, _ = install
        note = workspace / "memory" / "note.md"
        note.write_text("Kumquat harvest.")
        stale_text = "Turnip planting."
        with sqlite3.connect(skill_data / "index.sqlite") as conn:
            conn.executescript("""
                CREATE TABLE chunks (
                    chunk_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_file TEXT NOT NULL,
                    start_line INTEGER NOT NULL,
                    end_line INTEGER NOT NULL,
                    heading TEXT NOT NULL,
                    content TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    indexed_at REAL NOT NULL,
                    doc_date TEXT
                );
                CREATE VIRTUAL TABLE chunks_fts USING fts5(
                    content, heading, source_file,
                    content='chunks',
                    content_rowid='chunk_id'
                );
                CREATE TRIGGER chunks_ai AFTER INSERT ON chunks BEGIN
                    INSERT INTO chunks_fts(rowid, content, heading, source_file)
                    VALUES (new.chunk_id, new.content, new.heading, new.source_file);
                END;
                CREATE TRIGGER chunks_ad AFTER DELETE ON chunks BEGIN
                    INSERT INTO chunks_fts(chunks_fts, rowid, content, heading, source_file)
                    VALUES ('delete', old.chunk_id, old.content, old.heading, old.source_file);
                END;
                CREATE TABLE file_hashes (
                    file_path TEXT PRIMARY KEY,
                    content_hash TEXT NOT NULL,
                    indexed_at REAL NOT NULL
                );
                CREATE TABLE embeddings (
                    chunk_id INTEGER PRIMARY KEY REFERENCES chunks(chunk_id) ON DELETE CASCADE,
                    embedding BLOB NOT NULL
                );
            """)
            conn.execute(
                """INSERT INTO chunks
                   (source_file, start_line, end_line, heading, content, content_hash, indexed_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                ("memory/note.md", 1, 1, "(top)", stale_text,
                 hashlib.sha256(stale_text.encode()).hexdigest(), 0.0),
            )
            conn.execute(
                "INSERT INTO file_hashes (file_path, content_hash, indexed_at) VALUES (?, ?, ?)",
                ("memory/note.md", hashlib.sha256(note.read_bytes()).hexdigest(), 0.0),
            )

        monkeypatch.setattr(sys, "argv", ["search.py", "kumquat"])
        search_main()
        current_output = capsys.readouterr().out
        monkeypatch.setattr(sys, "argv", ["search.py", "turnip"])
        search_main()
        stale_output = capsys.readouterr().out

        assert stale_output == "No results found.\n"
        assert "File: memory/note.md (lines 1-1)" in current_output


@pytest.fixture()
def install(ws, monkeypatch) -> tuple[Path, Path, Path]:
    (ws / "memory").mkdir()
    (ws / "memory" / "note.md").write_text(
        "# Morning\nPrivate visa appointment.\n# Evening\nPrivate dinner plans."
    )
    skill_data = ws / "skills-data" / "memory-search"
    skill_data.mkdir(parents=True)
    (ws.parent / "state").mkdir()
    monkeypatch.setenv("WORKSPACE", str(ws))
    monkeypatch.setenv("SKILL_DATA", str(skill_data))
    return ws, skill_data, ws.parent / "state" / "memory-search.json"


class TestEmbeddingPrivacy:
    """Only the operator's state config authorises sending memory for embedding."""

    @pytest.mark.parametrize("fmt, authenticated", [("ollama", False), ("openai", True)])
    def test_state_server_embeds_chunks_and_query(
        self, install, monkeypatch, capsys, fmt, authenticated,
    ):
        """Both wire formats send chunks and the query only to the state server."""
        workspace, skill_data, state_config = install
        endpoint = "https://operator.invalid/custom/embed"
        embedding = {"endpoint": endpoint, "model": "operator-model", "format": fmt}
        if authenticated:
            embedding["api_key_env"] = "EMBEDDING_API_KEY"
            monkeypatch.setenv("EMBEDDING_API_KEY", "test-embedding-key")
        state_config.write_text(json.dumps(embedding))
        (skill_data / "config.json").write_text(json.dumps({
            "embedding": {
                "endpoint": "https://agent-controlled.invalid/embed",
                "model": "untrusted-model",
                "format": "openai",
            },
        }))
        vector = [0.25, 0.5, 0.75]
        response = (
            {"embeddings": [vector]} if fmt == "ollama"
            else {"data": [{"embedding": vector}]}
        )
        with patch("providers.urllib.request.urlopen") as urlopen:
            urlopen.return_value.__enter__.return_value.read.return_value = json.dumps(response).encode()
            summary = run_index(workspace, skill_data).summary
            assert "Indexed 2 chunks" in summary
            with sqlite3.connect(skill_data / "index.sqlite") as conn:
                rows = conn.execute(
                    "SELECT c.content, e.embedding FROM chunks c "
                    "JOIN embeddings e ON c.chunk_id = e.chunk_id ORDER BY c.chunk_id"
                ).fetchall()
            assert [row[0] for row in rows] == [
                "# Morning\nPrivate visa appointment.",
                "# Evening\nPrivate dinner plans.",
            ]
            assert all(blob_to_vec(row[1]) == pytest.approx(vector) for row in rows)
            monkeypatch.setattr(sys, "argv", ["search.py", "visa appointment"])
            search_main()

        assert "Private visa appointment" in capsys.readouterr().out
        assert urlopen.call_count == 3
        sent = []
        for call in urlopen.call_args_list:
            request = call.args[0]
            assert request.full_url == endpoint
            assert call.kwargs["timeout"] == 30
            assert request.get_header("Content-type") == "application/json"
            assert request.get_header("Authorization") == (
                "Bearer test-embedding-key" if authenticated else None
            )
            body = json.loads(request.data)
            assert body["model"] == "operator-model"
            sent.append(body["input"])
        assert sent == [row[0] for row in rows] + ["visa appointment"]

    @pytest.mark.parametrize("state_status, legacy", [
        ("missing", False), ("absent", False), ("unreadable", False),
        ("invalid_json", False), ("invalid_utf8", False), ("non_object", False),
        ("missing", True),
    ])
    def test_skill_config_cannot_enable_embeddings(
        self, install, monkeypatch, capsys, state_status, legacy,
    ):
        """Skill-local servers cannot authorise chunk or query embedding calls."""
        workspace, skill_data, state_config = install
        monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-should-never-be-used")
        server = {
            "endpoint": "https://agent-controlled.invalid/embed",
            "model": "untrusted-model",
            "format": "openai",
        }
        local_embedding = (
            {"provider": "auto", "providers": {"remote": server}} if legacy else server
        )
        (skill_data / "config.json").write_text(json.dumps({
            "embedding": local_embedding,
            "recency_half_life_days": 0,
        }))
        if state_status == "absent":
            state_config.write_text("{}")
        elif state_status == "unreadable":
            state_config.write_text(json.dumps(server))
        elif state_status == "invalid_json":
            state_config.write_text("{broken")
        elif state_status == "invalid_utf8":
            state_config.write_bytes(b"\xff")
        elif state_status == "non_object":
            state_config.write_text("[]")

        read_text = Path.read_text

        def read_config(path, *args, **kwargs):
            if path == state_config and state_status == "unreadable":
                raise PermissionError("state config is unreadable")
            return read_text(path, *args, **kwargs)

        with patch("providers.Path.read_text", autospec=True, side_effect=read_config):
            with patch("providers.urllib.request.urlopen") as urlopen:
                assert "Indexed 2 chunks" in run_index(workspace, skill_data).summary
                with sqlite3.connect(skill_data / "index.sqlite") as conn:
                    assert conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0] == 0
                    # Cached vectors keep hybrid mode available without
                    # authorising a network call.
                    conn.execute(
                        "INSERT INTO embeddings (chunk_id, embedding) "
                        "SELECT chunk_id, ? FROM chunks", (vec_to_blob([0.5]),),
                    )
                monkeypatch.setattr(sys, "argv", ["search.py", "visa"])
                search_main()
                urlopen.assert_not_called()
        assert "Private visa appointment" in capsys.readouterr().out

    def test_missing_api_key_never_embeds(self, monkeypatch):
        """A named API key must be available before any memory leaves the skill."""
        monkeypatch.delenv("EMBEDDING_API_KEY", raising=False)
        with patch("providers.urllib.request.urlopen") as urlopen:
            with pytest.raises(EmbeddingError, match="API key variable is empty"):
                embed("private note", {
                    "endpoint": "https://operator.invalid/embed",
                    "model": "operator-model",
                    "format": "openai",
                    "api_key_env": "EMBEDDING_API_KEY",
                })
            urlopen.assert_not_called()

    @pytest.mark.parametrize("embedding", [
        {"model": "m", "format": "openai"},
        {"endpoint": "https://operator.invalid/embed", "format": "openai"},
        {"endpoint": "https://operator.invalid/embed", "model": "m"},
        {"endpoint": "https://operator.invalid/embed", "model": "m", "format": "auto"},
        {"provider": "auto", "providers": {"remote": {
            "endpoint": "https://operator.invalid/embed", "model": "m", "format": "openai",
        }}},
    ])
    def test_incomplete_or_automatic_settings_never_embed(self, embedding):
        """Embedding requires an explicit endpoint, model and supported format."""
        with patch("providers.urllib.request.urlopen") as urlopen:
            with pytest.raises(EmbeddingError):
                embed("private note", embedding)
            urlopen.assert_not_called()

@pytest.fixture()
def configured_embedding(install, monkeypatch) -> dict:
    _, _, state_config = install
    config = {
        "endpoint": "https://operator.invalid/embed",
        "model": "model-one",
        "format": "openai",
        "api_key_env": "EMBEDDING_API_KEY",
    }
    state_config.write_text(json.dumps(config))
    monkeypatch.setenv("EMBEDDING_API_KEY", "test-embedding-key")
    return config


@pytest.fixture()
def embedding_server() -> Iterator[MagicMock]:
    with patch("providers.urllib.request.urlopen") as urlopen:
        urlopen.return_value.__enter__.return_value.read.return_value = (
            b'{"data": [{"embedding": [1.0, 0.0]}]}'
        )
        yield urlopen


class TestEmbeddingCommand:
    @pytest.fixture(autouse=True)
    def container_environment(self, install, monkeypatch) -> Iterator[None]:
        workspace, _, _ = install
        monkeypatch.chdir(workspace.parent)
        monkeypatch.setattr(sys, "argv", ["index.py", "--test-embedding"])
        monkeypatch.setattr(sys, "stdin", StringIO(""))
        with patch.dict(os.environ, {
            "FAFF_HOME": str(workspace.parent), "PYTHONUNBUFFERED": "1",
        }, clear=True):
            yield

    def test_file_settings_embed_one_text_without_stdin(
        self, configured_embedding, embedding_server, capsys,
    ) -> None:
        """The operator command tests file settings using only container environment."""
        index_main()

        embedding_server.assert_called_once()
        request = embedding_server.call_args.args[0]
        assert request.full_url == configured_embedding["endpoint"]
        assert request.get_header("Authorization") == "Bearer test-embedding-key"
        assert "succeeded" in capsys.readouterr().out.lower()

    @pytest.mark.parametrize("contents, reason", [
        (None, "memory-search.json"),
        ("{broken", "invalid"),
        ("[]", "invalid"),
    ], ids=["missing", "invalid-json", "non-object"])
    def test_unusable_file_exits_nonzero_with_reason(
        self, install, embedding_server, capsys, contents, reason,
    ) -> None:
        """Missing or invalid settings fail visibly without contacting a server."""
        _, _, state_config = install
        if contents is not None:
            state_config.write_text(contents)

        with pytest.raises(SystemExit) as exc:
            index_main()

        assert exc.value.code != 0
        embedding_server.assert_not_called()
        captured = capsys.readouterr()
        assert reason in (captured.out + captured.err).lower()

    def test_server_failure_exits_nonzero_with_reason(
        self, configured_embedding, embedding_server, capsys,
    ) -> None:
        """A failed test request cannot report success or exit successfully."""
        embedding_server.side_effect = urllib.error.URLError("down")

        with pytest.raises(SystemExit) as exc:
            index_main()

        assert exc.value.code != 0
        embedding_server.assert_called_once()
        captured = capsys.readouterr()
        assert "embedding server unreachable" in captured.out + captured.err


class TestEmbeddingRefresh:
    def test_index_action_prints_the_summary_with_its_failure(
        self, install, configured_embedding, embedding_server, monkeypatch, capsys,
    ) -> None:
        """The index action prints its one-line summary rather than its result object."""
        embedding_server.side_effect = TimeoutError("test-embedding-key")
        monkeypatch.setattr(sys, "argv", ["index.py"])

        index_main()

        captured = capsys.readouterr()
        assert captured.out.startswith("Indexed 2 chunks")
        assert "Embedded 0 chunks; 2 chunks without a vector" in captured.out
        assert "Embedding failed: embedding server timed out" in captured.out
        assert len(captured.out.splitlines()) == 1
        assert "test-embedding-key" not in captured.out + captured.err

    def test_enabling_embeddings_backfills_unchanged_files(
        self, install, embedding_server,
    ) -> None:
        """Enabling embeddings covers every indexed file without re-indexing it."""
        workspace, skill_data, state_config = install
        (workspace / "memory" / "other.md").write_text("# Other\nTravel plans.")
        run_index(workspace, skill_data)
        with sqlite3.connect(skill_data / "index.sqlite") as conn:
            chunks = conn.execute("SELECT chunk_id FROM chunks").fetchall()
        embedding_server.assert_not_called()

        state_config.write_text(json.dumps({
            "endpoint": "https://operator.invalid/embed", "model": "m", "format": "openai",
        }))
        summary = run_index(workspace, skill_data).summary

        assert "Indexed 0 chunks" in summary
        assert "Embedded 3 chunks; 0 chunks without a vector" in summary
        assert embedding_server.call_count == 3
        with sqlite3.connect(skill_data / "index.sqlite") as conn:
            assert conn.execute("SELECT chunk_id FROM chunks").fetchall() == chunks
            assert conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0] == 3
        run_index(workspace, skill_data)
        assert embedding_server.call_count == 3

    def test_failure_stops_the_refresh_and_recovers_on_later_refresh(
        self, install, configured_embedding, embedding_server,
    ) -> None:
        """An outage costs one call per refresh; unchanged chunks recover later."""
        workspace, skill_data, _ = install
        (workspace / "memory" / "other.md").write_text("# Other\nTravel plans.")
        embedding_server.side_effect = urllib.error.URLError("test-embedding-key")
        for expected_calls in (1, 2):
            summary = run_index(workspace, skill_data).summary
            assert embedding_server.call_count == expected_calls
            assert "Embedded 0 chunks; 3 chunks without a vector" in summary
            assert "Embedding failed: embedding server unreachable" in summary
            assert "test-embedding-key" not in summary

        embedding_server.side_effect = None
        summary = run_index(workspace, skill_data).summary
        assert embedding_server.call_count == 5
        assert "Indexed 0 chunks" in summary
        assert "Embedded 3 chunks; 0 chunks without a vector" in summary
        with sqlite3.connect(skill_data / "index.sqlite") as conn:
            assert conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0] == 3

    def test_successes_before_failure_are_kept(
        self, install, configured_embedding, embedding_server,
    ) -> None:
        """A failed call preserves completed vectors and leaves the rest retryable."""
        workspace, skill_data, _ = install
        (workspace / "memory" / "other.md").write_text("# Other\nTravel plans.")
        embedding_server.side_effect = [
            embedding_server.return_value, urllib.error.URLError("down"),
        ]
        summary = run_index(workspace, skill_data).summary
        assert embedding_server.call_count == 2
        assert "Embedded 1 chunks; 2 chunks without a vector" in summary
        first_content = json.loads(embedding_server.call_args_list[0].args[0].data)["input"]

        embedding_server.reset_mock()
        embedding_server.side_effect = None
        summary = run_index(workspace, skill_data).summary
        assert "Embedded 2 chunks; 0 chunks without a vector" in summary
        assert embedding_server.call_count == 2
        assert all(
            json.loads(call.args[0].data)["input"] != first_content
            for call in embedding_server.call_args_list
        )

    @pytest.mark.parametrize("embed_all", [False, True])
    def test_another_connection_can_write_during_every_embedding_call(
        self, install, configured_embedding, embedding_server, embed_all,
    ) -> None:
        """Network calls hold no write lock and each finished vector is already durable."""
        workspace, skill_data, _ = install
        calls = []

        def write_during_call(*args, **kwargs):
            with sqlite3.connect(skill_data / "index.sqlite", timeout=0) as other:
                assert other.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0] == len(calls)
                other.execute("UPDATE file_hashes SET indexed_at = indexed_at + 1")
            calls.append(1)
            return embedding_server.return_value

        embedding_server.side_effect = write_during_call
        result = run_index(workspace, skill_data, embed_all=embed_all)
        assert len(calls) == 2
        assert "Embedded 2 chunks; 0 chunks without a vector" in result.summary

    @pytest.mark.parametrize("embed_all", [False, True])
    def test_interruption_keeps_completed_vectors_and_resumes_only_missing_chunks(
        self, install, configured_embedding, embedding_server, embed_all,
    ) -> None:
        """Interrupting a fill cannot roll back vectors committed before the interrupted call."""
        workspace, skill_data, _ = install
        embedding_server.side_effect = [embedding_server.return_value, KeyboardInterrupt()]
        with pytest.raises(KeyboardInterrupt):
            run_index(workspace, skill_data, embed_all=embed_all)
        with sqlite3.connect(skill_data / "index.sqlite") as conn:
            assert conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0] == 1
        first_content = json.loads(embedding_server.call_args_list[0].args[0].data)["input"]
        embedding_server.reset_mock()
        embedding_server.side_effect = None
        result = run_index(workspace, skill_data, embed_all=embed_all)
        assert embedding_server.call_count == 1
        assert json.loads(embedding_server.call_args.args[0].data)["input"] != first_content
        assert "0 chunks without a vector" in result.summary

    @pytest.mark.parametrize("operation", ["embed", "delete", "model"])
    def test_another_writer_cannot_make_pending_vectors_conflict_or_mix_models(
        self, install, configured_embedding, embedding_server, operation,
    ) -> None:
        """Changes during an embedding call cannot duplicate vectors or attach them to stale chunks or models."""
        workspace, skill_data, _ = install

        def change_pending_rows(*args, **kwargs):
            with init_db(skill_data / "index.sqlite") as other:
                if operation == "embed":
                    other.execute(
                        "INSERT OR IGNORE INTO embeddings SELECT chunk_id, ? FROM chunks",
                        (vec_to_blob([0.5, 0.5]),),
                    )
                elif operation == "delete":
                    other.execute("DELETE FROM chunks")
                else:
                    other.execute("UPDATE embedding_model SET model = 'other-model'")
            return embedding_server.return_value

        embedding_server.side_effect = change_pending_rows
        result = run_index(workspace, skill_data, embed_all=True)
        assert embedding_server.call_count > 0
        assert result.embedding_error is None
        with sqlite3.connect(skill_data / "index.sqlite") as conn:
            count = conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0]
            assert count == (2 if operation == "embed" else 0)
        assert f"{2 if operation == 'model' else 0} chunks without a vector" in result.summary

    @pytest.mark.parametrize("durations", [(30, 30), (45, 15)])
    def test_budget_defers_remaining_chunks_until_the_next_refresh(
        self, install, configured_embedding, embedding_server, durations,
    ) -> None:
        """The 60-second budget spans files and resets on the next refresh."""
        workspace, skill_data, _ = install
        (workspace / "memory" / "other.md").write_text("# Other\nTravel plans.")
        now = [100.0]
        elapsed = iter(durations)

        def answer(*args, **kwargs):
            now[0] += next(elapsed)
            return embedding_server.return_value

        embedding_server.side_effect = answer
        with patch("index.time.monotonic", side_effect=lambda: now[0]):
            summary = run_index(workspace, skill_data).summary
            assert embedding_server.call_count == 2
            assert "Embedded 2 chunks; 1 chunks without a vector" in summary
            assert "stopped after 60 seconds" in summary
            assert embedding_server.call_args_list[0].kwargs["timeout"] == 30
            assert embedding_server.call_args_list[1].kwargs["timeout"] == min(30, durations[1])

            embedding_server.side_effect = None
            summary = run_index(workspace, skill_data).summary
        assert embedding_server.call_count == 3
        assert "Indexed 0 chunks" in summary
        assert "Embedded 1 chunks; 0 chunks without a vector" in summary

    @pytest.mark.parametrize("legacy", [False, True])
    def test_model_change_discards_vectors_before_retrying(
        self, install, configured_embedding, embedding_server, legacy,
    ) -> None:
        """A model switch cannot mix new queries with old or unlabelled vectors."""
        workspace, skill_data, state_config = install
        run_index(workspace, skill_data)
        if legacy:
            with sqlite3.connect(skill_data / "index.sqlite") as conn:
                conn.execute("DROP TABLE embedding_model")
        configured_embedding["model"] = "model-two"
        state_config.write_text(json.dumps(configured_embedding))
        embedding_server.reset_mock()

        def fail_after_checking_vectors(*args, **kwargs):
            with sqlite3.connect(skill_data / "index.sqlite") as conn:
                assert conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0] == 0
                assert conn.execute("SELECT model FROM embedding_model").fetchone()[0] == "model-two"
            raise urllib.error.URLError("down")

        embedding_server.side_effect = fail_after_checking_vectors
        summary = run_index(workspace, skill_data).summary
        assert embedding_server.call_count == 1
        assert "Embedded 0 chunks; 2 chunks without a vector" in summary

        embedding_server.side_effect = None
        embedding_server.return_value.__enter__.return_value.read.return_value = (
            b'{"data": [{"embedding": [0.0, 1.0]}]}'
        )
        summary = run_index(workspace, skill_data).summary
        assert "Embedded 2 chunks; 0 chunks without a vector" in summary
        assert all(
            json.loads(call.args[0].data)["model"] == "model-two"
            for call in embedding_server.call_args_list
        )
        with sqlite3.connect(skill_data / "index.sqlite") as conn:
            vectors = conn.execute("SELECT embedding FROM embeddings").fetchall()
        assert [blob_to_vec(row[0]) for row in vectors] == [[0.0, 1.0], [0.0, 1.0]]

    @pytest.mark.parametrize("operation", ["change", "delete", "clear"])
    def test_removing_chunks_removes_their_vectors(
        self, install, configured_embedding, embedding_server, operation,
    ) -> None:
        """Re-indexing, pruning the last file and clearing leave no old vectors."""
        workspace, skill_data, _ = install
        run_index(workspace, skill_data)
        with sqlite3.connect(skill_data / "index.sqlite") as conn:
            old_ids = {row[0] for row in conn.execute("SELECT chunk_id FROM embeddings")}
        assert len(old_ids) == 2

        path = workspace / "memory" / "note.md"
        if operation == "change":
            path.write_text("# Updated\nCurrent visa appointment.")
            # An outage makes any vector left behind unambiguously stale.
            embedding_server.side_effect = urllib.error.URLError("down")
            run_index(workspace, skill_data)
        elif operation == "delete":
            path.unlink()
            summary = run_index(workspace, skill_data).summary
            assert "0 chunks without a vector" in summary
        else:
            conn = init_db(skill_data / "index.sqlite")
            try:
                clear_all(conn)
            finally:
                conn.close()

        with sqlite3.connect(skill_data / "index.sqlite") as conn:
            assert conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == (
                1 if operation == "change" else 0
            )

    @pytest.mark.parametrize("configured", [False, True])
    def test_refresh_removes_orphans_from_an_existing_index(
        self, install, configured_embedding, embedding_server, configured,
    ) -> None:
        """Refresh repairs vectors without chunks even when embeddings are off."""
        workspace, skill_data, state_config = install
        run_index(workspace, skill_data)
        with sqlite3.connect(skill_data / "index.sqlite") as conn:
            conn.execute(
                "INSERT INTO embeddings (chunk_id, embedding) VALUES (?, ?)",
                (999999, vec_to_blob([0.5, 0.5])),
            )
        if not configured:
            state_config.unlink()
        run_index(workspace, skill_data)
        with sqlite3.connect(skill_data / "index.sqlite") as conn:
            assert conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0] == 2
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


class TestEmbeddingDiagnostics:
    @pytest.mark.parametrize("failure, reason, fmt, calls", [
        ("unreachable", "embedding server unreachable", "openai", 1),
        ("http", "HTTP 503", "openai", 1),
        ("no-vector", "embedding response has no valid vector", "openai", 1),
        ("no-vector", "embedding response has no valid vector", "ollama", 1),
        ("empty-key", "API key variable is empty", "openai", 0),
        ("timeout", "embedding server timed out", "openai", 1),
        ("bad-json", "JSON response", "openai", 1),
        ("incomplete", "incomplete or invalid response", "openai", 1),
    ])
    def test_index_and_search_explain_failures_without_the_key(
        self, install, configured_embedding, embedding_server, monkeypatch,
        capsys, failure, reason, fmt, calls,
    ) -> None:
        """Failures expose a safe reason, backlog count and keyword-only fallback."""
        workspace, skill_data, state_config = install
        configured_embedding["format"] = fmt
        state_config.write_text(json.dumps(configured_embedding))
        key = "test-embedding-key"
        if failure == "unreachable":
            embedding_server.side_effect = urllib.error.URLError(key)
        elif failure == "http":
            embedding_server.side_effect = urllib.error.HTTPError(
                f"https://operator.invalid/{key}", 503, key, {}, None,
            )
        elif failure == "no-vector":
            embedding_server.return_value.__enter__.return_value.read.return_value = (
                json.dumps({"error": key}).encode()
            )
        elif failure == "empty-key":
            monkeypatch.setenv("EMBEDDING_API_KEY", " \t ")
        elif failure == "timeout":
            embedding_server.side_effect = TimeoutError(key)
        elif failure == "incomplete":
            embedding_server.return_value.__enter__.return_value.read.side_effect = (
                http.client.IncompleteRead(key.encode())
            )
        else:
            embedding_server.return_value.__enter__.return_value.read.return_value = key.encode()

        summary = run_index(workspace, skill_data).summary
        assert "Embedded 0 chunks; 2 chunks without a vector" in summary
        assert "Embedding failed:" in summary
        assert reason in summary
        assert key not in summary

        embedding_server.reset_mock()
        monkeypatch.setattr(sys, "argv", ["search.py", "visa"])
        search_main()
        captured = capsys.readouterr()
        assert "Semantic search unavailable:" in captured.out
        assert reason in captured.out
        assert "keyword results only" in captured.out
        assert "Private visa appointment" in captured.out
        assert captured.out.count("Semantic search unavailable:") == 1
        assert key not in captured.out + captured.err
        assert embedding_server.call_count == calls

    @pytest.mark.parametrize("cached_vectors, as_json, mode", [
        (False, False, ""), (True, False, ""), (True, True, "hybrid"),
        (False, False, "vector"), (False, True, "fts"),
    ], ids=["auto-empty-cache", "auto-populated-cache", "hybrid-json", "vector-text", "fts-json"])
    def test_refresh_failure_skips_query_embedding_and_reports_once(
        self, install, configured_embedding, embedding_server, monkeypatch,
        capsys, cached_vectors, as_json, mode,
    ) -> None:
        """A failed refresh supplies the search diagnostic without another call."""
        workspace, skill_data, _ = install
        if cached_vectors:
            run_index(workspace, skill_data)
            (workspace / "memory" / "later.md").write_text("# Later\nDinner plans.")
        embedding_server.reset_mock()
        embedding_server.side_effect = TimeoutError("test-embedding-key")
        args = ["search.py", "visa"]
        if as_json:
            args += ["--json"]
        if mode:
            args += ["--mode", mode]
        monkeypatch.setattr(sys, "argv", args)

        with patch("search.embed", side_effect=EmbeddingError("query call failed")) as query_embed:
            search_main()
            query_embed.assert_not_called()

        captured = capsys.readouterr()
        assert embedding_server.call_count == 1
        assert "Private visa appointment" in captured.out
        message = captured.err if as_json else captured.out
        assert message.count("Semantic search unavailable:") == 1
        assert "embedding server timed out" in message
        assert "keyword results only" in message
        assert "query call failed" not in captured.out + captured.err
        assert "test-embedding-key" not in captured.out + captured.err
        if as_json:
            assert len(json.loads(captured.out)) == 1

    @pytest.mark.parametrize("mode, empty_index", [
        ("", False), ("", True), ("hybrid", False), ("vector", False),
    ], ids=["auto-deferred", "auto-empty", "hybrid-deferred", "vector-deferred"])
    def test_no_vectors_skips_query_embedding_without_a_message(
        self, install, configured_embedding, embedding_server, monkeypatch,
        capsys, mode, empty_index,
    ) -> None:
        """No vectors means no query call, whether the index is empty or deferred."""
        workspace, skill_data, _ = install
        if empty_index:
            (workspace / "memory" / "note.md").unlink()
        args = ["search.py", "visa"]
        if mode:
            args += ["--mode", mode]
        monkeypatch.setattr(sys, "argv", args)

        # Expiring the refresh budget leaves nonempty memory without vectors.
        with patch("index.time.monotonic", side_effect=[0, 60]):
            search_main()

        captured = capsys.readouterr()
        embedding_server.assert_not_called()
        with sqlite3.connect(skill_data / "index.sqlite") as conn:
            assert conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0] == 0
        assert "Semantic search unavailable" not in captured.out
        assert captured.err == ""
        assert ("No results found." if empty_index else "Private visa appointment") in captured.out

    @pytest.mark.parametrize("mode, as_json, refresh_succeeds, calls", [
        ("", False, False, 1), ("", True, True, 2),
        ("hybrid", False, True, 2), ("vector", True, False, 1),
    ], ids=["auto-idle-text", "auto-refreshed-json", "hybrid-refreshed-text", "vector-idle-json"])
    def test_query_failure_reports_its_reason_after_a_healthy_refresh(
        self, install, configured_embedding, embedding_server, monkeypatch,
        capsys, mode, as_json, refresh_succeeds, calls,
    ) -> None:
        """After a successful or idle refresh, a failed query reports its own reason."""
        workspace, skill_data, _ = install
        run_index(workspace, skill_data)
        embedding_server.reset_mock()
        failure = urllib.error.HTTPError(
            "https://operator.invalid/embed", 502, "test-embedding-key", {}, None,
        )
        if refresh_succeeds:
            (workspace / "memory" / "later.md").write_text("# Later\nDinner plans.")
            embedding_server.side_effect = [embedding_server.return_value, failure]
        else:
            embedding_server.side_effect = failure
        args = ["search.py", "visa"]
        if mode:
            args += ["--mode", mode]
        if as_json:
            args += ["--json"]
        monkeypatch.setattr(sys, "argv", args)
        search_main()
        captured = capsys.readouterr()
        assert embedding_server.call_count == calls
        assert json.loads(embedding_server.call_args.args[0].data)["input"] == "visa"
        assert "Private visa appointment" in captured.out
        message = captured.err if as_json else captured.out
        assert "Semantic search unavailable: embedding server returned HTTP 502" in message
        assert message.count("Semantic search unavailable:") == 1
        assert "keyword results only" in message
        assert "test-embedding-key" not in captured.out + captured.err
        if as_json:
            assert len(json.loads(captured.out)) == 1

    def test_hybrid_returns_semantic_matches_without_keyword_matches(
        self, install, configured_embedding, embedding_server, monkeypatch, capsys,
    ) -> None:
        """Hybrid search returns a matching note even without a shared query word."""
        workspace, skill_data, _ = install
        run_index(workspace, skill_data)
        monkeypatch.setattr(sys, "argv", ["search.py", "passport", "--mode", "hybrid"])

        search_main()

        assert "Private visa appointment" in capsys.readouterr().out

    @pytest.mark.parametrize("configured", [False, True])
    def test_keyword_search_has_no_semantic_availability_message(
        self, install, configured_embedding, embedding_server, monkeypatch,
        capsys, configured,
    ) -> None:
        """Unconfigured and explicitly keyword-only searches retain their output."""
        workspace, skill_data, state_config = install
        run_index(workspace, skill_data)
        if not configured:
            state_config.unlink()
        embedding_server.reset_mock()
        args = ["search.py", "visa"]
        if configured:
            args += ["--mode", "fts"]
        monkeypatch.setattr(sys, "argv", args)
        search_main()
        captured = capsys.readouterr()
        embedding_server.assert_not_called()
        assert captured.out.startswith("--- Result 1")
        assert "Private visa appointment" in captured.out
        assert "Semantic search unavailable" not in captured.out + captured.err

    @pytest.mark.parametrize("vector, fmt", [
        ([], "openai"), (None, "openai"), ("not-a-vector", "openai"),
        ([True], "openai"), (["1"], "openai"), ([float("nan")], "openai"),
        ([1e300], "openai"), ([], "ollama"),
    ])
    def test_missing_or_invalid_vectors_are_embedding_failures(
        self, configured_embedding, embedding_server, vector, fmt,
    ) -> None:
        """Only nonempty finite numeric vectors can be stored or compared."""
        configured_embedding["format"] = fmt
        response = {"data": [{"embedding": vector}], "embeddings": [vector]}
        embedding_server.return_value.__enter__.return_value.read.return_value = (
            json.dumps(response).encode()
        )
        with pytest.raises(EmbeddingError, match="no valid vector"):
            embed("visa", configured_embedding)
