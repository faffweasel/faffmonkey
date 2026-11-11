"""Tests for faff update and faff update-extension."""

import hashlib
import json
import os
import sqlite3
import stat
import tarfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest


from faffmonkey.cli.update import (
    MAX_SNAPSHOTS,
    _check_contrib_staleness,
    _check_skill_staleness,
    _run_migrations,
    _snapshot,
    _sync_templates,
    run_update,
    run_update_extension,
)
from faffmonkey.runtime.session import MAIN_SESSION_KEY, SCHEMA_VERSION, SessionStore


class TestSnapshot:
    def test_creates_tarball(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "config.json").write_text('{"test": true}')
        backups_dir = tmp_path / "backups"

        with patch("faffmonkey.cli.backup.datetime") as clock:
            clock.now.return_value = datetime(2026, 5, 14, 12, 34, 56, 123456, tzinfo=timezone.utc)
            _snapshot(tmp_path, backups_dir)

        tarballs = list(backups_dir.glob("*.tar.gz"))
        assert len(tarballs) == 1
        assert tarballs[0].name == "update-20260514T123456.123456Z.tar.gz"

        with tarfile.open(tarballs[0], "r:gz") as tar:
            names = tar.getnames()
            assert "state/config.json" in names

    def test_includes_db_backup(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        db_path = state_dir / "sessions.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute("CREATE TABLE test (id INTEGER)")
        conn.execute("INSERT INTO test VALUES (42)")
        conn.commit()
        conn.close()

        backups_dir = tmp_path / "backups"
        _snapshot(tmp_path, backups_dir)

        tarballs = list(backups_dir.glob("*.tar.gz"))
        with tarfile.open(tarballs[0], "r:gz") as tar:
            assert "state/sessions.db" in tar.getnames()

    def test_tarball_created_with_0600(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "config.json").write_text('{"test": true}')
        backups_dir = tmp_path / "backups"

        original_open = tarfile.open
        permissions_during_write: list[int] = []

        def capturing_tarfile_open(name, mode="r", **kwargs):
            if mode == "w:gz" and name is not None:
                file_mode = stat.S_IMODE(os.stat(name).st_mode)
                permissions_during_write.append(file_mode)
            return original_open(name, mode, **kwargs)

        with patch("faffmonkey.cli.backup.tarfile.open", side_effect=capturing_tarfile_open):
            _snapshot(tmp_path, backups_dir)

        assert permissions_during_write, "tarfile.open was not called"
        assert permissions_during_write[0] == 0o600

        tarballs = list(backups_dir.glob("*.tar.gz"))
        assert len(tarballs) == 1
        assert stat.S_IMODE(os.stat(tarballs[0]).st_mode) == 0o600

    def test_snap_dir_created_with_0700(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "config.json").write_text("{}")
        backups_dir = tmp_path / "backups"

        dirs_created: list[tuple[Path, int]] = []
        original_mkdir = Path.mkdir

        def capturing_mkdir(self, *args, **kwargs):
            original_mkdir(self, *args, **kwargs)
            if self.parent == backups_dir:
                dirs_created.append((self, kwargs.get("mode", None)))

        with patch.object(Path, "mkdir", capturing_mkdir):
            _snapshot(tmp_path, backups_dir)

        assert dirs_created, "staging dir mkdir was not captured"
        staging, mode = dirs_created[0]
        assert mode == 0o700
        assert staging.name.startswith("update-")
        assert (backups_dir / f"{staging.name}.tar.gz").is_file()

    def test_prunes_only_the_newest_managed_snapshots_by_timestamp(self, tmp_path, capsys):
        """Update retains five managed snapshots across prefixes and preserves operator files."""
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "config.json").write_text("{}")
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()

        updates = [f"update-20260514T120000.{i:06d}Z.tar.gz" for i in range(7)]
        safety = [
            "pre-restore-20260514T120000.000003Z.tar.gz",
            "pre-restore-20260514T120000.000007Z.tar.gz",
        ]
        preserved = [
            "20260514T120000.000000Z.tar.gz",
            "20260514T120000.000001Z.tar.gz",
            "20260514T120000.000002Z.tar.gz",
            "19990101T000000Z.tar.gz",
            "20000101T000000Z.tar.gz",
            "operator-notes.txt",
        ]
        contents = {name: f"original: {name}".encode() for name in updates + safety + preserved}
        for name, content in contents.items():
            (backups_dir / name).write_bytes(content)

        with patch("faffmonkey.cli.backup.datetime") as clock:
            clock.now.return_value = datetime(2026, 5, 14, 12, 0, 0, 8, tzinfo=timezone.utc)
            assert run_update(tmp_path) == 0

        newest = "update-20260514T120000.000008Z.tar.gz"
        retained = updates[4:] + [safety[1], newest]
        assert len(retained) == MAX_SNAPSHOTS == 5
        assert {p.name for p in backups_dir.iterdir()} == set(retained + preserved)
        for name in retained + preserved:
            if name != newest:
                assert (backups_dir / name).read_bytes() == contents[name]

    def test_non_snapshot_names_are_never_pruned(self, tmp_path):
        """Only complete managed snapshot names are eligible for pruning."""
        (tmp_path / "state").mkdir()
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()
        names = [
            "update-20260101T000000Z.tar.gz",
            "update-20260101T000000.00000Z.tar.gz",
            "pre-restore-20260101T000000.0000000Z.tar.gz",
            "update-20260101T000000x000000Z.tar.gz",
            "other-update-20260101T000000.000000Z.tar.gz",
            "pre-restore-20260101T000000.000000Z.tar.gz.extra",
            "update-20260101T000000.000000Z.tar.gz\n",
        ]
        for name in names:
            (backups_dir / name).write_text("keep")
        for i in range(6):
            (backups_dir / f"update-20260514T120000.{i:06d}Z.tar.gz").write_text("managed")

        _snapshot(tmp_path, backups_dir)

        for name in names:
            assert (backups_dir / name).read_text() == "keep"
        assert len(list(backups_dir.iterdir())) == len(names) + MAX_SNAPSHOTS


class TestMigrations:
    @pytest.fixture
    def legacy_db(self, tmp_path):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        db_path = state_dir / "sessions.db"
        conn = sqlite3.connect(db_path)
        try:
            conn.executescript("""
                CREATE TABLE schema_version (version INTEGER NOT NULL);
                CREATE TABLE sessions (
                    id TEXT PRIMARY KEY,
                    type TEXT NOT NULL CHECK(type IN ('main', 'isolated')),
                    channel_id TEXT NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    daily_note_at TEXT,
                    memory_flush INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX idx_sessions_active ON sessions(channel_id, active, type);
                CREATE TABLE messages (
                    id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL REFERENCES sessions(id),
                    role TEXT NOT NULL,
                    content TEXT,
                    tool_calls TEXT,
                    tool_call_id TEXT,
                    timestamp TEXT NOT NULL,
                    images TEXT,
                    compacted INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX idx_messages_session ON messages(session_id, timestamp);
                INSERT INTO sessions VALUES
                    ('chat', 'main', 'cli', 1, '2026-01-01T00:00:00+00:00',
                     '2026-01-02T00:00:00+00:00', '2026-01-01T12:00:00+00:00', 1),
                    ('other-chat', 'isolated', 'cli', 1, '2026-01-01T01:00:00+00:00',
                     '2026-01-02T01:00:00+00:00', NULL, 0),
                    ('shared', 'main', 'main', 1, '2026-01-01T02:00:00+00:00',
                     '2026-01-02T02:00:00+00:00', '2026-01-01T14:00:00+00:00', 1),
                    ('retired-chat', 'main', 'cli', 0, '2026-01-01T03:00:00+00:00',
                     '2026-01-02T03:00:00+00:00', NULL, 1);
                INSERT INTO messages VALUES
                    ('chat-msg', 'chat', 'user', 'terminal history', NULL, NULL,
                     '2026-01-01T10:00:00+00:00', NULL, 0),
                    ('other-msg', 'other-chat', 'assistant', NULL,
                     '[{"id":"call","name":"file_read","arguments":{"path":"note.md"}}]',
                     NULL, '2026-01-01T11:00:00+00:00', NULL, 0),
                    ('shared-user', 'shared', 'user', 'shared question', NULL, NULL,
                     '2026-01-01T12:00:00+00:00', '["shared/inbox/photo.png"]', 0),
                    ('shared-reply', 'shared', 'assistant', 'shared answer', NULL, NULL,
                     '2026-01-01T13:00:00+00:00', NULL, 0),
                    ('retired-msg', 'retired-chat', 'tool', 'saved result', NULL, 'call',
                     '2026-01-01T14:00:00+00:00', NULL, 0);
            """)
            conn.execute("INSERT INTO schema_version VALUES (?)", (SCHEMA_VERSION,))
            conn.commit()
        finally:
            conn.close()
        return db_path

    def test_no_database(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        _run_migrations(state_dir)
        assert "no database yet" in capsys.readouterr().out

    def test_current_schema(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        db_path = state_dir / "sessions.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
        conn.execute("INSERT INTO schema_version (version) VALUES (?)", (SCHEMA_VERSION,))
        conn.commit()
        conn.close()

        _run_migrations(state_dir)
        assert "up to date" in capsys.readouterr().out

    @pytest.mark.parametrize("legacy_column", [True, False])
    def test_session_migration_preserves_history_and_retention(
        self, legacy_db, capsys, legacy_column,
    ):
        """Column drops preserve history, rebuild the active index and retire terminal sessions."""
        conn = sqlite3.connect(legacy_db)
        conn.row_factory = sqlite3.Row
        try:
            if not legacy_column:
                conn.execute("ALTER TABLE sessions DROP COLUMN memory_flush")
            assert [row[2] for row in conn.execute("PRAGMA index_info(idx_sessions_active)")] == [
                "channel_id", "active", "type",
            ]
            sessions_before = [dict(row) for row in conn.execute("SELECT * FROM sessions ORDER BY id")]
            messages_before = list(conn.execute("SELECT * FROM messages ORDER BY id"))
            started = datetime.now(timezone.utc)

            _run_migrations(legacy_db.parent)

            finished = datetime.now(timezone.utc)
            output = capsys.readouterr().out
            assert output.count("dropped sessions.memory_flush") == int(legacy_column)
            assert output.count("dropped sessions.type") == 1
            assert output.count(
                "retired 2 old faff chat session(s); retention deletes them after memory.retain_days"
            ) == 1
            assert {"memory_flush", "type"}.isdisjoint(
                row[1] for row in conn.execute("PRAGMA table_info(sessions)")
            )
            assert [row[2] for row in conn.execute("PRAGMA index_info(idx_sessions_active)")] == [
                "channel_id", "active",
            ]
            sessions_after = [dict(row) for row in conn.execute("SELECT * FROM sessions ORDER BY id")]
            assert len(sessions_after) == len(sessions_before)
            for before, after in zip(sessions_before, sessions_after, strict=True):
                before.pop("memory_flush", None)
                before.pop("type")
                if before["channel_id"] == "cli" and before["active"] == 1:
                    retired_at = datetime.fromisoformat(after["updated_at"])
                    assert started <= retired_at <= finished
                    assert after["updated_at"] == retired_at.astimezone(timezone.utc).isoformat()
                    assert started.isoformat() <= after["updated_at"] <= finished.isoformat()
                    before.update(active=0, updated_at=after["updated_at"])
                assert after == before
            assert list(conn.execute("SELECT * FROM messages ORDER BY id")) == messages_before

            migrated = list(conn.iterdump())
            _run_migrations(legacy_db.parent)
            assert list(conn.iterdump()) == migrated
            output = capsys.readouterr().out
            assert "dropped sessions.memory_flush" not in output
            assert "dropped sessions.type" not in output
            assert "old faff chat session(s)" not in output
        finally:
            conn.close()

        store = SessionStore(legacy_db)
        try:
            main = store.get_or_create_main_session(MAIN_SESSION_KEY)
            assert main.id == "shared"
            history = store.get_history(main.id)
            assert [(msg.id, msg.role, msg.content) for msg in history] == [
                ("shared-user", "user", "shared question"),
                ("shared-reply", "assistant", "shared answer"),
            ]
            assert history[0].images == ["shared/inbox/photo.png"]
            assert store.delete_expired((started - timedelta(seconds=1)).isoformat()) == (1, 1)
            assert [msg.id for msg in store.get_history("chat")] == ["chat-msg"]
            assert [msg.id for msg in store.get_history("other-chat")] == ["other-msg"]
            assert store.delete_expired((finished + timedelta(seconds=1)).isoformat()) == (2, 2)
            assert store.get_history("chat") == []
            assert store.get_history("other-chat") == []
            assert store.get_history(main.id) == history
        finally:
            store.close()
        conn = sqlite3.connect(legacy_db)
        try:
            assert conn.execute("SELECT id FROM sessions").fetchall() == [("shared",)]
            assert conn.execute("SELECT id FROM messages ORDER BY id").fetchall() == [
                ("shared-reply",), ("shared-user",),
            ]
        finally:
            conn.close()

    def test_current_sessions_are_unchanged(self, tmp_path, capsys):
        """A current database needs no session migration or change messages."""
        db_path = tmp_path / "state" / "sessions.db"
        store = SessionStore(db_path)
        try:
            main = store.get_or_create_main_session(MAIN_SESSION_KEY)
            store.append_message(main.id, "user", "keep this history")
        finally:
            store.close()
        conn = sqlite3.connect(db_path)
        try:
            before = list(conn.iterdump())
            _run_migrations(db_path.parent)
            assert list(conn.iterdump()) == before
        finally:
            conn.close()
        output = capsys.readouterr().out
        assert "dropped sessions.memory_flush" not in output
        assert "dropped sessions.type" not in output
        assert "old faff chat session(s)" not in output

    @pytest.mark.parametrize("failure", ["dependent_view", "dependent_type_view", "retirement_trigger"])
    def test_session_migration_error_rolls_back_and_update_continues(
        self, legacy_db, tmp_path, capsys, monkeypatch, failure,
    ):
        """A migration failure preserves the whole database and allows update to finish."""
        conn = sqlite3.connect(legacy_db)
        try:
            if failure == "dependent_view":
                conn.execute("CREATE VIEW flushes AS SELECT memory_flush FROM sessions")
                error = "error in view flushes"
            elif failure == "dependent_type_view":
                conn.execute("CREATE VIEW session_types AS SELECT type FROM sessions")
                error = "error in view session_types"
            else:
                conn.executescript("""
                    CREATE TRIGGER prevent_retirement BEFORE UPDATE OF active ON sessions
                    BEGIN
                        SELECT RAISE(ABORT, 'retirement blocked');
                    END;
                """)
                error = "retirement blocked"
            before = list(conn.iterdump())
            monkeypatch.setattr("faffmonkey.cli.update._find_project_root", lambda: tmp_path)

            assert run_update(tmp_path) == 0

            assert list(conn.iterdump()) == before
            if failure == "dependent_view":
                assert conn.execute("SELECT * FROM flushes").fetchall() == [(1,), (0,), (1,), (1,)]
            elif failure == "dependent_type_view":
                assert conn.execute("SELECT * FROM session_types").fetchall() == [
                    ("main",), ("isolated",), ("main",), ("main",),
                ]
        finally:
            conn.close()
        output = capsys.readouterr().out
        assert "  database: migration failed (" in output
        assert error in output
        assert "); nothing changed\n" in output
        assert "unreadable" not in output
        assert "dropped sessions.memory_flush" not in output
        assert "dropped sessions.type" not in output
        assert "old faff chat session(s)" not in output
        assert "Done." in output


class TestSyncTemplates:
    def test_memory_rules_are_copied_once(self, tmp_path):
        """Template sync supplies memory rules without replacing operator edits."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        (tmp_path / "state").mkdir()
        template = Path(__file__).resolve().parents[1] / "templates/state/memory-rules.md"
        rules = tmp_path / "state/memory-rules.md"

        _sync_templates(workspace)
        assert rules.read_bytes() == template.read_bytes()
        rules.write_text("Keep the mood.\n")
        _sync_templates(workspace)
        assert rules.read_text() == "Keep the mood.\n"

    def test_copies_missing_files(self, tmp_path, capsys, monkeypatch):
        workspace = tmp_path / "workspace"
        workspace.mkdir()

        template_dir = tmp_path / "templates" / "workspace"
        template_dir.mkdir(parents=True)
        (template_dir / "NEW_TEMPLATE.md").write_text("# New template")

        monkeypatch.setattr(
            "faffmonkey.cli.update._find_template_dir",
            lambda: tmp_path / "templates",
        )

        _sync_templates(workspace)
        assert (workspace / "NEW_TEMPLATE.md").exists()
        assert "copied: NEW_TEMPLATE.md" in capsys.readouterr().out

    def test_skips_dotfiles(self, tmp_path, capsys, monkeypatch):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        template_dir = tmp_path / "templates" / "workspace"
        template_dir.mkdir(parents=True)
        (template_dir / ".DS_Store").write_bytes(b"junk")
        (template_dir / "SOUL.md").write_text("# Soul")
        monkeypatch.setattr(
            "faffmonkey.cli.update._find_template_dir",
            lambda: tmp_path / "templates",
        )

        _sync_templates(workspace)
        assert not (workspace / ".DS_Store").exists()
        assert (workspace / "SOUL.md").exists()
        assert ".DS_Store" not in capsys.readouterr().out

    def test_does_not_overwrite(self, tmp_path, capsys, monkeypatch):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        (workspace / "SOUL.md").write_text("# My soul")

        template_dir = tmp_path / "templates" / "workspace"
        template_dir.mkdir(parents=True)
        (template_dir / "SOUL.md").write_text("# Template soul")

        monkeypatch.setattr(
            "faffmonkey.cli.update._find_template_dir",
            lambda: tmp_path / "templates",
        )

        _sync_templates(workspace)
        assert (workspace / "SOUL.md").read_text() == "# My soul"

    def test_copies_missing_skills(self, tmp_path, capsys, monkeypatch):
        workspace = tmp_path / "workspace"
        workspace.mkdir()

        template_dir = tmp_path / "templates" / "workspace"
        skill_dir = template_dir / "skills" / "new-skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text("---\nname: new-skill\n---\n")

        monkeypatch.setattr(
            "faffmonkey.cli.update._find_template_dir",
            lambda: tmp_path / "templates",
        )

        _sync_templates(workspace)
        assert (workspace / "skills" / "new-skill" / "SKILL.md").exists()


class TestSyncBuiltinSkills:
    def _setup(self, tmp_path, monkeypatch, template_content="---\nname: sk\n---\n"):
        workspace = tmp_path / "workspace"
        workspace.mkdir(exist_ok=True)
        skill_dir = tmp_path / "templates" / "workspace" / "skills" / "sk"
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text(template_content)
        monkeypatch.setattr(
            "faffmonkey.cli.update._find_template_dir",
            lambda: tmp_path / "templates",
        )
        return workspace, skill_dir

    def _origin(self, workspace):
        return json.loads((workspace / "skills" / ".origin.json").read_text())

    def test_install_records_provenance(self, tmp_path, capsys, monkeypatch):
        workspace, _skill_dir = self._setup(tmp_path, monkeypatch)
        _sync_templates(workspace)
        entry = self._origin(workspace)["sk"]
        assert entry["source"] == "templates/workspace/skills/sk"
        assert entry["source_hash"]
        assert "installed skill: sk" in capsys.readouterr().out

    def test_pristine_copy_updated_when_template_changes(self, tmp_path, capsys, monkeypatch):
        workspace, skill_dir = self._setup(tmp_path, monkeypatch)
        _sync_templates(workspace)
        old_hash = self._origin(workspace)["sk"]["source_hash"]

        (skill_dir / "SKILL.md").write_text("---\nname: sk\n---\nv2\n")
        _sync_templates(workspace)

        assert "v2" in (workspace / "skills" / "sk" / "SKILL.md").read_text()
        assert self._origin(workspace)["sk"]["source_hash"] != old_hash
        assert "updated skill: sk" in capsys.readouterr().out

    def test_pristine_copy_untouched_when_template_unchanged(self, tmp_path, capsys, monkeypatch):
        workspace, _skill_dir = self._setup(tmp_path, monkeypatch)
        _sync_templates(workspace)
        first = self._origin(workspace)["sk"]
        _sync_templates(workspace)
        assert self._origin(workspace)["sk"] == first
        assert "all up to date" in capsys.readouterr().out

    def test_modified_copy_not_overwritten(self, tmp_path, capsys, monkeypatch):
        workspace, skill_dir = self._setup(tmp_path, monkeypatch)
        _sync_templates(workspace)

        installed = workspace / "skills" / "sk" / "SKILL.md"
        installed.write_text("---\nname: sk\n---\ncustomised\n")
        (skill_dir / "SKILL.md").write_text("---\nname: sk\n---\nv2\n")
        _sync_templates(workspace)

        assert "customised" in installed.read_text()
        out = capsys.readouterr().out
        assert "modified locally" in out
        assert "delete workspace/skills/sk" in out

    def test_modified_copy_silent_when_template_unchanged(self, tmp_path, capsys, monkeypatch):
        workspace, _skill_dir = self._setup(tmp_path, monkeypatch)
        _sync_templates(workspace)
        installed = workspace / "skills" / "sk" / "SKILL.md"
        installed.write_text("---\nname: sk\n---\ncustomised\n")
        _sync_templates(workspace)
        assert "customised" in installed.read_text()
        assert "!!" not in capsys.readouterr().out

    def test_preprovenance_identical_copy_adopted(self, tmp_path, capsys, monkeypatch):
        workspace, skill_dir = self._setup(tmp_path, monkeypatch)
        dst = workspace / "skills" / "sk"
        dst.mkdir(parents=True)
        (dst / "SKILL.md").write_text((skill_dir / "SKILL.md").read_text())

        _sync_templates(workspace)
        entry = self._origin(workspace)["sk"]
        assert entry["source"] == "templates/workspace/skills/sk"

    def test_preprovenance_differing_copy_warned_not_touched(self, tmp_path, capsys, monkeypatch):
        workspace, _skill_dir = self._setup(tmp_path, monkeypatch)
        dst = workspace / "skills" / "sk"
        dst.mkdir(parents=True)
        (dst / "SKILL.md").write_text("---\nname: sk\n---\nedited long ago\n")

        _sync_templates(workspace)
        assert "edited long ago" in (dst / "SKILL.md").read_text()
        assert not (workspace / "skills" / ".origin.json").exists()
        assert "no provenance" in capsys.readouterr().out

    def test_contrib_sourced_entry_skipped(self, tmp_path, capsys, monkeypatch):
        workspace, _skill_dir = self._setup(tmp_path, monkeypatch)
        skills = workspace / "skills"
        dst = skills / "sk"
        dst.mkdir(parents=True)
        (dst / "SKILL.md").write_text("contrib version")
        (skills / ".origin.json").write_text(json.dumps({
            "sk": {
                "source": "contrib/skills/sk",
                "copied_at": "2026-01-01T00:00:00Z",
                "contrib_source_hash": "abc123def456",
            }
        }))

        _sync_templates(workspace)
        assert (dst / "SKILL.md").read_text() == "contrib version"
        assert self._origin(workspace)["sk"]["source"] == "contrib/skills/sk"

    def test_pycache_not_copied(self, tmp_path, capsys, monkeypatch):
        workspace, skill_dir = self._setup(tmp_path, monkeypatch)
        pycache = skill_dir / "scripts" / "__pycache__"
        pycache.mkdir(parents=True)
        (pycache / "junk.pyc").write_bytes(b"junk")
        (skill_dir / "scripts" / "run.py").write_text("print('hi')\n")

        _sync_templates(workspace)
        assert (workspace / "skills" / "sk" / "scripts" / "run.py").exists()
        assert not (workspace / "skills" / "sk" / "scripts" / "__pycache__").exists()

    def test_builtin_entries_skipped_by_contrib_staleness(self, tmp_path, capsys):
        skills = tmp_path / "workspace" / "skills"
        skills.mkdir(parents=True)
        (skills / "sk").mkdir()
        (skills / ".origin.json").write_text(json.dumps({
            "sk": {
                "source": "templates/workspace/skills/sk",
                "copied_at": "2026-01-01T00:00:00Z",
                "source_hash": "abc123def456",
            }
        }))
        _check_skill_staleness(tmp_path, tmp_path / "workspace")
        out = capsys.readouterr().out
        assert "escapes" not in out
        assert "unverifiable" not in out

    def test_contrib_skill_verified_against_checkout_not_data_root(
        self, tmp_path, capsys, monkeypatch
    ):
        # contrib/ lives in the checkout, not the data root; the check must
        # look there or reinstalling can never clear "unverifiable".
        from faffmonkey.cli.skill import _dir_hash

        checkout = tmp_path / "checkout"
        data_root = tmp_path / "data"
        monkeypatch.setattr(
            "faffmonkey.cli.update._find_project_root", lambda: checkout
        )
        src = checkout / "contrib" / "skills" / "aqi"
        src.mkdir(parents=True)
        (src / "SKILL.md").write_text("---\nname: aqi\n---\n")
        skills = data_root / "workspace" / "skills"
        dst = skills / "aqi"
        dst.mkdir(parents=True)
        (dst / "SKILL.md").write_text((src / "SKILL.md").read_text())
        (skills / ".origin.json").write_text(json.dumps({
            "aqi": {
                "source": "contrib/skills/aqi",
                "copied_at": "2026-01-01T00:00:00Z",
                "contrib_source_hash": _dir_hash(src),
            }
        }))

        _check_skill_staleness(data_root, data_root / "workspace")
        out = capsys.readouterr().out
        assert "unverifiable" not in out
        assert "stale" not in out
        assert "modified" not in out

        (src / "SKILL.md").write_text("---\nname: aqi\n---\nv2\n")
        _check_skill_staleness(data_root, data_root / "workspace")
        assert "stale: skill aqi" in capsys.readouterr().out


class TestContribStaleness:
    @pytest.fixture(autouse=True)
    def _project_root_is_tmp(self, tmp_path, monkeypatch):
        # Contrib and templates resolve against the checkout; these tests
        # build theirs under tmp_path.
        monkeypatch.setattr(
            "faffmonkey.cli.update._find_project_root", lambda: tmp_path
        )

    def test_detects_stale(self, tmp_path, capsys):
        ext_dir = tmp_path / "extensions"
        ext_dir.mkdir()
        contrib_dir = tmp_path / "contrib"
        contrib_dir.mkdir()

        original = b"# original version"
        install_hash = hashlib.sha256(original).hexdigest()[:12]
        (ext_dir / "channel_telegram.py").write_bytes(original)
        (contrib_dir / "channel_telegram.py").write_text("# updated")
        (ext_dir / ".origin.json").write_text(json.dumps({
            "channel_telegram.py": {
                "source": "contrib/channel_telegram.py",
                "copied_at": "2026-01-01T00:00:00Z",
                "contrib_source_hash": install_hash,
            }
        }))

        _check_contrib_staleness(tmp_path)
        out = capsys.readouterr().out
        assert "stale" in out
        assert "update-extension" in out

    def test_detects_tampered(self, tmp_path, capsys):
        ext_dir = tmp_path / "extensions"
        ext_dir.mkdir()
        contrib_dir = tmp_path / "contrib"
        contrib_dir.mkdir()

        original = b"# original"
        tampered = b"# tampered by attacker"
        install_hash = hashlib.sha256(original).hexdigest()[:12]

        (contrib_dir / "channel_telegram.py").write_bytes(original)
        (ext_dir / "channel_telegram.py").write_bytes(tampered)
        (ext_dir / ".origin.json").write_text(json.dumps({
            "channel_telegram.py": {
                "source": "contrib/channel_telegram.py",
                "copied_at": "2026-01-01T00:00:00Z",
                "contrib_source_hash": install_hash,
            }
        }))

        _check_contrib_staleness(tmp_path)
        out = capsys.readouterr().out
        assert "modified since install" in out

    def test_rejects_source_traversal(self, tmp_path, capsys):
        ext_dir = tmp_path / "extensions"
        ext_dir.mkdir()
        (ext_dir / "evil.py").write_text("# evil")
        (ext_dir / ".origin.json").write_text(json.dumps({
            "evil.py": {
                "source": "../../etc/passwd",
                "copied_at": "2026-01-01T00:00:00Z",
                "contrib_source_hash": "abcdef123456",
            }
        }))

        _check_contrib_staleness(tmp_path)
        out = capsys.readouterr().out
        assert "escapes contrib/" in out

    def test_tampered_with_forged_install_hash(self, tmp_path, capsys):
        ext_dir = tmp_path / "extensions"
        ext_dir.mkdir()
        contrib_dir = tmp_path / "contrib"
        contrib_dir.mkdir()

        original = b"# original"
        tampered = b"# tampered by attacker"
        forged_hash = hashlib.sha256(tampered).hexdigest()[:12]

        (contrib_dir / "channel_telegram.py").write_bytes(original)
        (ext_dir / "channel_telegram.py").write_bytes(tampered)
        (ext_dir / ".origin.json").write_text(json.dumps({
            "channel_telegram.py": {
                "source": "contrib/channel_telegram.py",
                "copied_at": "2026-01-01T00:00:00Z",
                "contrib_source_hash": forged_hash,
            }
        }))

        _check_contrib_staleness(tmp_path)
        out = capsys.readouterr().out
        assert "stale" in out

    def test_unverifiable_no_source(self, tmp_path, capsys):
        ext_dir = tmp_path / "extensions"
        ext_dir.mkdir()

        content = b"# custom extension"
        (ext_dir / "custom_plugin.py").write_bytes(content)
        (ext_dir / ".origin.json").write_text(json.dumps({
            "custom_plugin.py": {
                "copied_at": "2026-01-01T00:00:00Z",
                "contrib_source_hash": hashlib.sha256(content).hexdigest()[:12],
            }
        }))

        _check_contrib_staleness(tmp_path)
        out = capsys.readouterr().out
        assert "unverifiable" in out

    def test_old_contrib_hash_entry_unverifiable(self, tmp_path, capsys):
        ext_dir = tmp_path / "extensions"
        ext_dir.mkdir()
        contrib_dir = tmp_path / "contrib"
        contrib_dir.mkdir()

        content = b"# telegram channel"
        (contrib_dir / "channel_telegram.py").write_bytes(content)
        (ext_dir / "channel_telegram.py").write_bytes(content)
        h = hashlib.sha256(content).hexdigest()[:12]
        (ext_dir / ".origin.json").write_text(json.dumps({
            "channel_telegram.py": {
                "source": "contrib/channel_telegram.py",
                "copied_at": "2026-01-01T00:00:00Z",
                "contrib_hash": h,
            }
        }))

        _check_contrib_staleness(tmp_path)
        out = capsys.readouterr().out
        assert "unverifiable" in out


class TestRunUpdate:
    @pytest.fixture(autouse=True)
    def _project_root_is_tmp(self, tmp_path, monkeypatch):
        # Contrib and templates resolve against the checkout; these tests
        # build theirs under tmp_path.
        monkeypatch.setattr(
            "faffmonkey.cli.update._find_project_root", lambda: tmp_path
        )

    def test_idempotent(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "config.json").write_text("{}")

        db_path = state_dir / "sessions.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
        conn.execute("INSERT INTO schema_version (version) VALUES (?)", (SCHEMA_VERSION,))
        conn.commit()
        conn.close()

        workspace = tmp_path / "workspace"
        workspace.mkdir()

        result1 = run_update(tmp_path)
        result2 = run_update(tmp_path)

        assert result1 == 0
        assert result2 == 0

    def test_no_state_dir(self, tmp_path, capsys):
        result = run_update(tmp_path)
        assert result == 1
        assert "faff init" in capsys.readouterr().out


class TestUpdateExtension:
    @pytest.fixture(autouse=True)
    def _project_root_is_tmp(self, tmp_path, monkeypatch):
        # Contrib and templates resolve against the checkout; these tests
        # build theirs under tmp_path.
        monkeypatch.setattr(
            "faffmonkey.cli.update._find_project_root", lambda: tmp_path
        )

    def test_read_only_extensions_dir_says_run_on_the_host(self, tmp_path, capsys):
        """When extensions/ is read-only, updating exits with host instructions
        before creating backups or replacing files."""
        ext_dir = tmp_path / "extensions"
        ext_dir.mkdir()
        (ext_dir / "channel_telegram.py").write_text("# installed")
        (ext_dir / ".origin.json").write_text(json.dumps({
            "channel_telegram.py": {"source": "contrib/channel_telegram.py"},
        }))
        os.chmod(ext_dir, 0o500)
        try:
            with pytest.raises(SystemExit) as exc:
                run_update_extension(tmp_path, "telegram")
        finally:
            os.chmod(ext_dir, 0o700)

        assert exc.value.code == 1
        out = capsys.readouterr().out
        assert "./bin/faff update-extension telegram" in out
        assert "docker compose restart" in out
        assert not (ext_dir / "channel_telegram.py.bak").exists()

    def test_updates_stale_extension(self, tmp_path):
        ext_dir = tmp_path / "extensions"
        ext_dir.mkdir()
        contrib_dir = tmp_path / "contrib"
        contrib_dir.mkdir()

        old_content = b"# old version"
        new_content = b"# new version"
        old_install_hash = hashlib.sha256(old_content).hexdigest()[:12]

        (ext_dir / "channel_telegram.py").write_bytes(old_content)
        (contrib_dir / "channel_telegram.py").write_bytes(new_content)
        (ext_dir / ".origin.json").write_text(json.dumps({
            "channel_telegram.py": {
                "source": "contrib/channel_telegram.py",
                "copied_at": "2026-01-01T00:00:00Z",
                "contrib_source_hash": old_install_hash,
            }
        }))

        result = run_update_extension(tmp_path, "telegram")
        assert result == 0

        assert (ext_dir / "channel_telegram.py.bak").exists()
        assert (ext_dir / "channel_telegram.py.bak").read_bytes() == old_content

        assert (ext_dir / "channel_telegram.py").read_bytes() == new_content

        origin = json.loads((ext_dir / ".origin.json").read_text())
        new_source_hash = hashlib.sha256(new_content).hexdigest()[:12]
        assert origin["channel_telegram.py"]["contrib_source_hash"] == new_source_hash

    def _voice_pair(self, tmp_path):
        ext_dir = tmp_path / "extensions"
        ext_dir.mkdir()
        contrib_dir = tmp_path / "contrib"
        contrib_dir.mkdir()
        origin = {}
        for filename in ("transcriber_openai.py", "synthesiser_openai.py"):
            old = f"# old {filename}".encode()
            (ext_dir / filename).write_bytes(old)
            (contrib_dir / filename).write_bytes(f"# new {filename}".encode())
            origin[filename] = {
                "source": f"contrib/{filename}",
                "copied_at": "2026-01-01T00:00:00Z",
                "contrib_source_hash": hashlib.sha256(old).hexdigest()[:12],
            }
        (ext_dir / ".origin.json").write_text(json.dumps(origin))
        return ext_dir

    def test_voice_short_name_resolves(self, tmp_path):
        ext_dir = self._voice_pair(tmp_path)
        (ext_dir / "synthesiser_openai.py").unlink()
        origin = json.loads((ext_dir / ".origin.json").read_text())
        del origin["synthesiser_openai.py"]
        (ext_dir / ".origin.json").write_text(json.dumps(origin))

        result = run_update_extension(tmp_path, "openai")
        assert result == 0
        assert (ext_dir / "transcriber_openai.py").read_bytes() == b"# new transcriber_openai.py"

    def test_ambiguous_short_name_refused(self, tmp_path, capsys):
        ext_dir = self._voice_pair(tmp_path)
        result = run_update_extension(tmp_path, "openai")
        assert result == 1
        out = capsys.readouterr().out
        assert "Ambiguous" in out
        assert "transcriber_openai.py" in out
        assert (ext_dir / "transcriber_openai.py").read_bytes() == b"# old transcriber_openai.py"

    def test_full_filename_bypasses_ambiguity(self, tmp_path):
        ext_dir = self._voice_pair(tmp_path)
        result = run_update_extension(tmp_path, "transcriber_openai.py")
        assert result == 0
        assert (ext_dir / "transcriber_openai.py").read_bytes() == b"# new transcriber_openai.py"
        assert (ext_dir / "synthesiser_openai.py").read_bytes() == b"# old synthesiser_openai.py"

    def test_already_up_to_date(self, tmp_path, capsys):
        ext_dir = tmp_path / "extensions"
        ext_dir.mkdir()
        contrib_dir = tmp_path / "contrib"
        contrib_dir.mkdir()

        content = b"# same version"
        h = hashlib.sha256(content).hexdigest()[:12]

        (ext_dir / "channel_telegram.py").write_bytes(content)
        (contrib_dir / "channel_telegram.py").write_bytes(content)
        (ext_dir / ".origin.json").write_text(json.dumps({
            "channel_telegram.py": {
                "source": "contrib/channel_telegram.py",
                "copied_at": "2026-01-01T00:00:00Z",
                "contrib_source_hash": h,
            }
        }))

        result = run_update_extension(tmp_path, "telegram")
        assert result == 0
        assert "Already up to date" in capsys.readouterr().out

    def test_rejects_source_traversal(self, tmp_path, capsys):
        ext_dir = tmp_path / "extensions"
        ext_dir.mkdir()
        (ext_dir / "evil.py").write_text("# evil")
        (ext_dir / ".origin.json").write_text(json.dumps({
            "evil.py": {
                "source": "../../etc/passwd",
                "copied_at": "2026-01-01T00:00:00Z",
                "contrib_source_hash": "abcdef123456",
            }
        }))

        result = run_update_extension(tmp_path, "evil.py")
        assert result == 1
        assert "escapes contrib/" in capsys.readouterr().out

    def test_refuses_non_contrib(self, tmp_path, capsys):
        ext_dir = tmp_path / "extensions"
        ext_dir.mkdir()
        (ext_dir / ".origin.json").write_text("{}")

        result = run_update_extension(tmp_path, "custom-thing")
        assert result == 1
        assert "didn't come from contrib" in capsys.readouterr().out

    def test_no_extensions_dir(self, tmp_path, capsys):
        result = run_update_extension(tmp_path, "telegram")
        assert result == 1

    def test_symlinked_dest_skipped(self, tmp_path, capsys):
        ext_dir = tmp_path / "extensions"
        ext_dir.mkdir()
        contrib_dir = tmp_path / "contrib"
        contrib_dir.mkdir()

        target = tmp_path / "real_file.py"
        target.write_text("# real")
        (contrib_dir / "channel_telegram.py").write_text("# new version")
        (ext_dir / "channel_telegram.py").symlink_to(target)
        (ext_dir / ".origin.json").write_text(json.dumps({
            "channel_telegram.py": {
                "source": "contrib/channel_telegram.py",
                "copied_at": "2026-01-01T00:00:00Z",
                "contrib_source_hash": "abcdef123456",
            }
        }))

        result = run_update_extension(tmp_path, "telegram")
        assert result == 1
        out = capsys.readouterr().out
        assert "symlink" in out
        assert target.read_text() == "# real"


class TestUpdateSurvivesDamage:
    """Three ways update can fail after taking the snapshot; each leaves the install usable."""

    def test_database_without_schema_table_does_not_traceback(self, tmp_path, capsys):
        from faffmonkey.cli.update import _run_migrations

        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "sessions.db").write_bytes(b"")

        _run_migrations(state_dir)

        assert "unreadable" in capsys.readouterr().out

    def test_symlinked_workspace_is_a_skipped_step_not_a_crash(self, tmp_path, capsys):
        from faffmonkey.cli.update import run_update

        base = tmp_path / "project"
        (base / "state").mkdir(parents=True)
        real = base / "ws-real"
        real.mkdir()
        (base / "workspace").symlink_to(real)

        assert run_update(base) == 0
        assert "skipped" in capsys.readouterr().out

    def test_extension_backups_are_versioned(self, tmp_path):
        from faffmonkey.cli.update import _next_backup_path

        ext = tmp_path / "channel_telegram.py"
        ext.write_text("v1")
        first = _next_backup_path(ext)
        assert first.name == "channel_telegram.py.bak"
        first.write_text("v1")
        second = _next_backup_path(ext)
        assert second.name == "channel_telegram.py.bak2"


class TestDataRootMigration:
    """A legacy install keeps workspace/, state/ and backups inside the
    checkout, where a deploy rsync deletes them; faff update moves it to
    the data root once, with confirmation."""

    def _legacy_install(self, tmp_path):
        legacy = tmp_path / "checkout"
        (legacy / "state" / "backups").mkdir(parents=True)
        (legacy / "state" / "config.json").write_text("{}")
        (legacy / "state" / "backups" / "old.tar.gz").write_text("snap")
        (legacy / "state" / "backups" / "not_a_snapshot").mkdir()
        (legacy / "workspace" / "memory").mkdir(parents=True)
        (legacy / "workspace" / "memory" / "note.md").write_text("hi")
        (legacy / "extensions").mkdir()
        (legacy / "requirements.extra.txt").write_text("dep==1\n")
        return legacy

    def test_moves_everything_and_relocates_snapshots(self, tmp_path, capsys, monkeypatch):
        legacy = self._legacy_install(tmp_path)
        root = tmp_path / "data"
        monkeypatch.setattr("faffmonkey.cli.update._find_project_root", lambda: legacy)
        monkeypatch.setattr("builtins.input", lambda *a: "y")

        assert run_update(root) == 0

        assert (root / "state" / "config.json").is_file()
        assert (root / "workspace" / "memory" / "note.md").read_text() == "hi"
        assert (root / "requirements.extra.txt").read_text() == "dep==1\n"
        # Only *.tar.gz snapshots move to root/backups; everything else
        # in state/backups stays with state/.
        assert (root / "backups" / "old.tar.gz").is_file()
        assert not (root / "state" / "backups" / "old.tar.gz").exists()
        assert (root / "state" / "backups" / "not_a_snapshot").is_dir()
        # the checkout keeps only the disposable build mirror
        assert not (legacy / "state").exists()
        assert not (legacy / "workspace").exists()
        assert (legacy / "requirements.extra.txt").read_text() == "dep==1\n"

    def test_decline_moves_nothing(self, tmp_path, capsys, monkeypatch):
        legacy = self._legacy_install(tmp_path)
        root = tmp_path / "data"
        monkeypatch.setattr("faffmonkey.cli.update._find_project_root", lambda: legacy)
        monkeypatch.setattr("builtins.input", lambda *a: "n")

        assert run_update(root) == 1
        assert (legacy / "state" / "config.json").is_file()
        assert not (root / "state").exists()

    def test_no_migration_when_root_already_has_state(self, tmp_path, capsys, monkeypatch):
        legacy = self._legacy_install(tmp_path)
        root = tmp_path / "data"
        (root / "state").mkdir(parents=True)
        (root / "state" / "config.json").write_text("{}")
        (root / "workspace").mkdir()

        monkeypatch.setattr("faffmonkey.cli.update._find_project_root", lambda: legacy)

        def _refuse(*args):
            raise AssertionError("migration prompt fired for a migrated install")
        monkeypatch.setattr("builtins.input", _refuse)

        assert run_update(root) == 0
        assert (legacy / "state" / "config.json").is_file()


class TestRemoveRotateSessionJobs:
    @pytest.fixture
    def jobs_path(self, tmp_path):
        from faffmonkey.cli.setup_provider import DEFAULT_JOBS

        path = tmp_path / "workspace" / "config" / "jobs.json"
        path.parent.mkdir(parents=True)
        heartbeat, morning, decay = DEFAULT_JOBS
        jobs = [
            heartbeat,
            {
                "id": "evening", "schedule": "0 22 * * *",
                "session": "main", "deliver": {"mode": "none"},
                "rotate_session": True, "prompt": "Reflect on the day.",
            },
            morning,
            {
                "id": "weekly-review", "schedule": "30 21 * * 5",
                "session": "main", "rotate_session": True,
                "prompt": "Review the week's open projects.",
            },
            decay,
            {
                "id": "keep-evening", "schedule": "15 22 * * *",
                "prompt": "Plan tomorrow.", "rotate_session": False,
            },
        ]
        path.write_text(json.dumps(jobs))
        return path

    def test_removes_only_rotating_jobs_and_explains_replacement(self, jobs_path, capsys):
        """Removal preserves other jobs in order and reports each removed job."""
        from faffmonkey.cli.update import _remove_rotate_session_jobs

        original = json.loads(jobs_path.read_text())
        _remove_rotate_session_jobs(jobs_path.parent.parent)

        assert json.loads(jobs_path.read_text()) == [original[i] for i in (0, 2, 4, 5)]
        out = capsys.readouterr().out
        for job in (original[1], original[3]):
            assert any(
                all(job[key] in line for key in ("id", "schedule", "prompt"))
                for line in out.splitlines()
            )
        for text in ("rollover_at", "state/memory-rules.md", "cron-manager"):
            assert out.count(text) == 1
        assert "memory flush" in out
        assert "04:00" in out
        assert "new session" in out
        assert "not moved" in out

    def test_remaining_jobs_load_without_rejections(self, jobs_path):
        """Migrated jobs remain valid scheduler input."""
        from faffmonkey.cli.update import _remove_rotate_session_jobs
        from faffmonkey.runtime.scheduler import load_jobs

        workspace = jobs_path.parent.parent
        _remove_rotate_session_jobs(workspace)

        rejections = []
        jobs = load_jobs(workspace, rejections)
        assert rejections == []
        assert [job.id for job in jobs] == [
            "heartbeat", "morning", "preconscious-decay", "keep-evening",
        ]

    def test_second_run_preserves_bytes_and_reports_none(self, jobs_path, capsys):
        """Repeating the migration does not rewrite an already migrated file."""
        from faffmonkey.cli.update import _remove_rotate_session_jobs

        workspace = jobs_path.parent.parent
        _remove_rotate_session_jobs(workspace)
        first = jobs_path.read_bytes()
        capsys.readouterr()

        _remove_rotate_session_jobs(workspace)

        assert jobs_path.read_bytes() == first
        assert capsys.readouterr().out == "  rotate_session jobs: none\n"

    @pytest.mark.parametrize("value", [False, None, 0, 1, "true", "false", {}, []])
    def test_non_true_values_and_non_job_entries_are_preserved(self, jobs_path, value):
        """Only the JSON boolean true authorises removal, regardless of truthiness."""
        from faffmonkey.cli.update import _remove_rotate_session_jobs

        keep = [{"id": "keep", "rotate_session": value}, None, "entry", 1, []]
        jobs_path.write_text(json.dumps([{"rotate_session": True}, *keep]))

        _remove_rotate_session_jobs(jobs_path.parent.parent)

        assert json.loads(jobs_path.read_text()) == keep

    def test_one_shot_reports_at_time(self, jobs_path, capsys):
        """A removed one-shot reports its configured time and prompt."""
        from faffmonkey.cli.update import _remove_rotate_session_jobs

        job = {
            "id": "once", "at": "2026-11-01 21:30",
            "prompt": "Review the launch.", "rotate_session": True,
        }
        jobs_path.write_text(json.dumps([job]))

        _remove_rotate_session_jobs(jobs_path.parent.parent)

        assert json.loads(jobs_path.read_text()) == []
        out = capsys.readouterr().out
        assert all(job[key] in out for key in ("id", "at", "prompt"))

    @pytest.mark.parametrize("content", [None, "invalid JSON", '{"jobs": []}'])
    def test_missing_or_invalid_file_is_untouched(self, tmp_path, capsys, content):
        """Missing, invalid and non-list input is silently left alone."""
        from faffmonkey.cli.update import _remove_rotate_session_jobs

        workspace = tmp_path / "workspace"
        path = workspace / "config" / "jobs.json"
        path.parent.mkdir(parents=True)
        if content is not None:
            path.write_text(content)

        _remove_rotate_session_jobs(workspace)

        assert capsys.readouterr().out == ""
        if content is None:
            assert not path.exists()
        else:
            assert path.read_bytes() == content.encode()

    def test_unreadable_file_is_untouched(self, jobs_path, capsys):
        """An unreadable jobs file is silently left alone."""
        from faffmonkey.cli.update import _remove_rotate_session_jobs

        original = jobs_path.read_bytes()
        with patch.object(Path, "read_text", side_effect=PermissionError):
            _remove_rotate_session_jobs(jobs_path.parent.parent)

        assert jobs_path.read_bytes() == original
        assert capsys.readouterr().out == ""

    def test_run_update_removes_jobs_after_heartbeat(self, tmp_path, jobs_path, capsys):
        """Update exposes the migration in its own section after Heartbeat."""
        (tmp_path / "state").mkdir()

        assert run_update(tmp_path) == 0

        out = capsys.readouterr().out
        assert out.index("Heartbeat:") < out.index("Cron jobs:") < out.index("Contrib:")
        assert [job["id"] for job in json.loads(jobs_path.read_text())] == [
            "heartbeat", "morning", "preconscious-decay", "keep-evening",
        ]


class TestMigrateHeartbeat:
    """Heartbeat migration converts non-agent jobs to agent sessions, replaces
    recognised defaults and preserves custom prompts and schedules.
    Existing agent jobs remain unchanged.
    """

    def _workspace(self, tmp_path, job):
        workspace = tmp_path / "workspace"
        (workspace / "config").mkdir(parents=True)
        (workspace / "config" / "jobs.json").write_text(json.dumps([job]))
        return workspace

    def _jobs(self, workspace):
        return json.loads((workspace / "config" / "jobs.json").read_text())

    def test_old_wizard_job_is_rewritten(self, tmp_path, capsys):
        from faffmonkey.cli.update import _migrate_heartbeat_job
        from faffmonkey.runtime.scheduler import HEARTBEAT_PROMPT
        workspace = self._workspace(tmp_path, {
            "id": "heartbeat", "schedule": "0 * * * *", "context": "heartbeat",
            "session": "isolated", "model": "cheap",
            "prompt": "Check HEARTBEAT.md items. If nothing needs attention, respond with NO_REPLY",
            "deliver": {"mode": "announce", "channel": "last"},
        })

        _migrate_heartbeat_job(workspace)

        job = self._jobs(workspace)[0]
        assert job["session"] == "agent"
        assert job["schedule"] == "*/5 * * * *"
        assert job["prompt"] == HEARTBEAT_PROMPT
        assert job["deliver"] == {"mode": "announce", "channel": "last"}
        assert "rewrote heartbeat" in capsys.readouterr().out

    def test_operator_prompt_and_schedule_are_kept(self, tmp_path):
        from faffmonkey.cli.update import _migrate_heartbeat_job
        workspace = self._workspace(tmp_path, {
            "id": "heartbeat", "schedule": "*/30 * * * *", "context": "heartbeat",
            "session": "isolated", "prompt": "Be terse.",
        })

        _migrate_heartbeat_job(workspace)

        job = self._jobs(workspace)[0]
        assert job["session"] == "agent"
        assert job["schedule"] == "*/30 * * * *"
        assert job["prompt"] == "Be terse."

    def test_agent_job_is_untouched(self, tmp_path, capsys):
        from faffmonkey.cli.update import _migrate_heartbeat_job
        original = {"id": "heartbeat", "schedule": "*/5 * * * *", "context": "heartbeat", "session": "agent", "prompt": "x"}
        workspace = self._workspace(tmp_path, original)

        _migrate_heartbeat_job(workspace)

        assert self._jobs(workspace) == [original]
        assert "up to date" in capsys.readouterr().out

    def test_unmodified_checklist_template_is_replaced(self, tmp_path, capsys, monkeypatch):
        from faffmonkey.cli import update
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        (workspace / "HEARTBEAT.md").write_text(
            "# Heartbeat\n\nChecks evaluated on every heartbeat tick. ...\n\n"
            "No checks are configured yet: respond with exactly NO_REPLY.\n"
            "(Delete the line above when you add your first check.)\n"
        )
        monkeypatch.setattr(update, "_find_template_dir", lambda: Path(__file__).resolve().parent.parent / "templates")

        update._migrate_heartbeat_file(workspace)

        text = (workspace / "HEARTBEAT.md").read_text()
        assert "Standing instructions" in text
        assert "Checks evaluated" not in text
        assert "replaced" in capsys.readouterr().out

    def test_checklist_with_user_lines_is_left_with_a_note(self, tmp_path, capsys):
        from faffmonkey.cli.update import _migrate_heartbeat_file
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        original = "# Heartbeat\n\nChecks evaluated on every heartbeat tick. ...\n\n- Warn me if the AQI is above 180\n"
        (workspace / "HEARTBEAT.md").write_text(original)

        _migrate_heartbeat_file(workspace)

        assert (workspace / "HEARTBEAT.md").read_text() == original
        assert "sensor job" in capsys.readouterr().out

    def test_new_style_file_is_silent(self, tmp_path, capsys):
        from faffmonkey.cli.update import _migrate_heartbeat_file
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        (workspace / "HEARTBEAT.md").write_text("# Heartbeat\n\n- One message, plain.\n")

        _migrate_heartbeat_file(workspace)

        assert capsys.readouterr().out == ""
