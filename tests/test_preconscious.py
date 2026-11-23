from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest


SCRIPTS_DIR = Path(__file__).parent.parent / "templates" / "workspace" / "skills" / "preconscious" / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from add import add_item
from run import decay_buffer
from drop_lowest import drop_lowest
from read import read_buffer


def make_item(desc: str, c: int, i: int) -> dict:
    return {"description": desc, "c": c, "i": i, "added": "2026-05-13T00:00:00+00:00"}


def write_buffer(buffer_file: Path, items: list[dict]) -> None:
    buffer_file.parent.mkdir(parents=True, exist_ok=True)
    buffer_file.write_text(json.dumps({"items": items}, indent=2) + "\n")


class TestAdd:
    def test_add_to_empty_buffer(self, tmp_path):
        bf = tmp_path / "nested" / "dir" / "buffer.json"
        result = add_item(bf, "test item", 5, 3)
        assert "Added [C:5, I:3]" in result
        data = json.loads(bf.read_text())
        assert len(data["items"]) == 1
        assert data["items"][0]["description"] == "test item"
        assert data["items"][0]["c"] == 5
        assert data["items"][0]["i"] == 3

    def test_add_clamps_values(self, tmp_path):
        bf = tmp_path / "buffer.json"
        add_item(bf, "clamped", 10, -1)
        data = json.loads(bf.read_text())
        assert data["items"][0]["c"] == 5
        assert data["items"][0]["i"] == 1

    def test_duplicate_updates_existing(self, tmp_path):
        bf = tmp_path / "buffer.json"
        add_item(bf, "auth bug", 5, 3)
        result = add_item(bf, "auth bug", 4, 5)
        assert "Updated existing item" in result
        data = json.loads(bf.read_text())
        assert len(data["items"]) == 1
        assert data["items"][0]["c"] == 4
        assert data["items"][0]["i"] == 5
        assert "updated" in data["items"][0]

    def test_buffer_cap_drops_lowest(self, tmp_path):
        bf = tmp_path / "buffer.json"
        items = [
            make_item("lowest", 1, 2), make_item("fresh", 5, 1),
            make_item("important", 1, 5), make_item("balanced", 4, 3),
            make_item("highest", 5, 5),
        ]
        write_buffer(bf, items)

        result = add_item(bf, "new high item", 5, 5)

        assert "Dropped: lowest" in result
        data = json.loads(bf.read_text())
        assert {item["description"] for item in data["items"]} == {
            "fresh", "important", "balanced", "highest", "new high item",
        }
        assert len(data["items"]) == 5


class TestDecay:
    def test_decay_drops_expired_low_importance(self, tmp_path):
        bf = tmp_path / "buffer.json"
        items = [
            make_item("expiring", 1, 2),
            make_item("surviving", 1, 3),
            make_item("fresh", 5, 1),
        ]
        write_buffer(bf, items)
        result = decay_buffer(bf)
        data = json.loads(bf.read_text())
        assert data["items"] == [
            make_item("surviving", 0, 3), make_item("fresh", 4, 1),
        ]
        assert "Dropping (expired)" in result
        assert "expiring" in result

    def test_decay_empty_buffer(self, tmp_path):
        bf = tmp_path / "buffer.json"
        result = decay_buffer(bf)
        assert "empty" in result.lower()

    def test_decay_multiple_cycles(self, tmp_path):
        bf = tmp_path / "buffer.json"
        write_buffer(bf, [make_item("fleeting", 3, 1), make_item("important", 3, 5)])
        for _ in range(3):
            decay_buffer(bf)
        data = json.loads(bf.read_text())
        assert data["items"] == [make_item("important", 0, 5)]


class TestRead:
    def test_read_empty_buffer(self, tmp_path):
        bf = tmp_path / "buffer.json"
        result = read_buffer(bf)
        assert "empty" in result.lower()

    def test_read_sorted_by_effective_score(self, tmp_path):
        bf = tmp_path / "buffer.json"
        items = [
            make_item("fresh", 5, 1),
            make_item("important", 1, 4),
            make_item("balanced", 4, 3),
        ]
        write_buffer(bf, items)
        result = read_buffer(bf)
        lines = [line for line in result.split("\n") if line.startswith("- ")]
        assert lines == [
            "- balanced [C:4, I:3]",
            "- fresh [C:5, I:1]",
            "- important [C:1, I:4]",
        ]


class TestDropLowest:
    def test_drop_removes_lowest(self, tmp_path):
        bf = tmp_path / "buffer.json"
        items = [
            make_item("high", 4, 3),
            make_item("low", 1, 4),
            make_item("mid", 5, 1),
        ]
        write_buffer(bf, items)
        result = drop_lowest(bf)
        assert "Dropped: low" in result
        data = json.loads(bf.read_text())
        assert sorted(data["items"], key=lambda item: item["description"]) == [
            make_item("high", 4, 3), make_item("mid", 5, 1),
        ]

    def test_drop_empty_buffer(self, tmp_path):
        bf = tmp_path / "buffer.json"
        result = drop_lowest(bf)
        assert "empty" in result.lower()

    def test_drop_single_item(self, tmp_path):
        bf = tmp_path / "buffer.json"
        write_buffer(bf, [make_item("only", 3, 3)])
        drop_lowest(bf)
        data = json.loads(bf.read_text())
        assert data["items"] == []


class TestBufferCap:
    def test_never_exceeds_max(self, tmp_path):
        bf = tmp_path / "buffer.json"
        for n in range(10):
            add_item(bf, f"item {n}", 5, n % 5 + 1)
            data = json.loads(bf.read_text())
            assert len(data["items"]) == min(n + 1, 5)


class TestBufferShapeIsUntrusted:
    """The agent can write this file, so its shape is untrusted input."""

    @pytest.mark.parametrize(("initial", "survivors"), [
        ({}, []),
        ([], []),
        ({"items": ["not an object", make_item("ok", 3, 3)]}, ["ok"]),
    ], ids=["missing-items", "wrong-root", "mixed-items"])
    def test_add_repairs_untrusted_shape(self, tmp_path, initial, survivors):
        bf = tmp_path / "buffer.json"
        bf.write_text(json.dumps(initial))

        assert "Added" in add_item(bf, "note", 5, 3)

        data = json.loads(bf.read_text())
        assert [item["description"] for item in data["items"]] == survivors + ["note"]
        assert data["items"][-1]["c"] == 5
        assert data["items"][-1]["i"] == 3

    def test_lowest_scoring_newcomer_is_not_reported_as_added(self, tmp_path):
        (tmp_path / "buffer.json").write_text(json.dumps({"items": [
            {"description": f"item{n}", "c": 5, "i": 5} for n in range(5)
        ]}))

        before = json.loads((tmp_path / "buffer.json").read_text())
        result = add_item(tmp_path / "buffer.json", "minor note", 1, 1)

        assert "Not added" in result
        assert "Dropped" not in result
        stored = json.loads((tmp_path / "buffer.json").read_text())
        assert stored == before
