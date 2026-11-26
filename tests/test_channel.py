from pathlib import Path

import pytest

from faffmonkey.seams.channel import inbox_path


@pytest.mark.parametrize("filename,expected", [
    pytest.param("report.pdf", "report.pdf", id="free-name"),
    pytest.param("invoice.pdf", "invoice_X.pdf", id="taken-name"),
    pytest.param("../../etc/passwd", "passwd", id="traversal"),
    pytest.param("/outside/photo.bin", "photo.bin", id="absolute"),
    pytest.param("..", "doc_X", id="parent"),
    pytest.param(".", "doc_X", id="current-directory"),
    pytest.param("", "doc_X", id="empty"),
    pytest.param(None, "doc_X", id="unnamed"),
])
def test_inbox_path(tmp_path: Path, filename: str | None, expected: str) -> None:
    """Uploads keep a safe basename and add the id before the extension if taken."""
    (tmp_path / "invoice.pdf").write_text("earlier document")

    assert inbox_path(tmp_path, filename, "X") == tmp_path / expected
