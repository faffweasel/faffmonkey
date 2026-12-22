"""Text extraction for document-search. Stdlib only.

extract_text(path, *, max_file_mb) returns (locator, text) segments, where locator
describes where in the document the text came from ("page 2", "Sheet1 rows
2-51", "" for whole-file formats).
"""
from __future__ import annotations

import csv
import re
import zipfile
from pathlib import Path
from urllib.parse import urljoin
from xml.etree import ElementTree

from pdf_reader import PdfPageCounts, read_pdf

_CSV_BATCH_ROWS = 50

SUPPORTED_EXTENSIONS = {".md", ".txt", ".csv", ".xlsx", ".pdf"}


def extract_text(
    path: Path, *, max_file_mb: float, page_counts: PdfPageCounts | None = None,
    reasons: list[str] | None = None,
) -> list[tuple[str, str]]:
    """Extract text segments from a supported document.

    Raises ValueError for an unsupported extension.
    """
    ext = path.suffix.lower()
    if ext in (".md", ".txt"):
        return [("", path.read_text(encoding="utf-8", errors="replace"))]
    if ext == ".csv":
        return _extract_csv(path)
    if ext == ".xlsx":
        return _extract_xlsx(path)
    if ext == ".pdf":
        return read_pdf(
            path, max_unpacked_bytes=int(max_file_mb * 3.2 * 1024 * 1024),
            page_counts=page_counts, reasons=reasons,
        )
    raise ValueError(f"unsupported extension: {ext}")


def _extract_csv(path: Path) -> list[tuple[str, str]]:
    with open(path, newline="", encoding="utf-8", errors="replace") as f:
        rows = list(csv.reader(f))
    if not rows:
        return []
    header = ", ".join(rows[0])
    segments: list[tuple[str, str]] = []
    for start in range(1, len(rows), _CSV_BATCH_ROWS):
        batch = rows[start:start + _CSV_BATCH_ROWS]
        lines = [header] + [", ".join(r) for r in batch]
        locator = f"rows {start + 1}-{start + len(batch)}"
        segments.append((locator, "\n".join(lines)))
    return segments or [("", header)]


_XLSX_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_XLSX_REL_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_XLSX_MAX_COLUMNS = 16_384


def _xlsx_shared_strings(zf: zipfile.ZipFile) -> list[str]:
    try:
        data = zf.read("xl/sharedStrings.xml")
    except KeyError:
        return []
    strings: list[str] = []
    root = ElementTree.fromstring(data)
    for si in root.iter(f"{_XLSX_NS}si"):
        strings.append("".join(t.text or "" for t in si.iter(f"{_XLSX_NS}t")))
    return strings


def _xlsx_sheet_names(zf: zipfile.ZipFile) -> list[tuple[str, str]]:
    """Return (sheet display name, archive path) pairs in workbook order."""
    names: list[tuple[str, str]] = []
    workbook = None
    try:
        workbook = ElementTree.fromstring(zf.read("xl/workbook.xml"))
        relationships = ElementTree.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
    except (KeyError, ElementTree.ParseError):
        pass
    else:
        targets = {
            relationship.get("Id"): relationship.get("Target", "")
            for relationship in relationships
            if relationship.get("Id") and relationship.get("TargetMode") != "External"
        }
        for sheet in workbook.iter(f"{_XLSX_NS}sheet"):
            target = targets.get(sheet.get(f"{_XLSX_REL_NS}id"), "")
            if target:
                names.append((sheet.get("name", ""), urljoin("xl/", target).lstrip("/")))
        return names
    sheet_files = sorted(
        n for n in zf.namelist()
        if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n)
    )
    display: list[str] = []
    if workbook is not None:
        display = [
            s.get("name", "") for s in workbook.iter(f"{_XLSX_NS}sheet")
        ]
    for i, archive_path in enumerate(sheet_files):
        name = display[i] if i < len(display) else Path(archive_path).stem
        names.append((name, archive_path))
    return names


def _extract_xlsx(path: Path) -> list[tuple[str, str]]:
    segments: list[tuple[str, str]] = []
    with zipfile.ZipFile(path) as zf:
        shared = _xlsx_shared_strings(zf)
        for sheet_name, archive_path in _xlsx_sheet_names(zf):
            try:
                root = ElementTree.fromstring(zf.read(archive_path))
            except (KeyError, ElementTree.ParseError) as e:
                raise ValueError(f"worksheet {sheet_name!r}: {e}") from e
            rows: list[tuple[int, str]] = []
            row_number = 0
            for row in root.iter(f"{_XLSX_NS}row"):
                row_number = int(row.get("r", str(row_number + 1)))
                cells: list[str] = []
                column = 0
                for cell in row.iter(f"{_XLSX_NS}c"):
                    reference = cell.get("r")
                    if reference is None:
                        column += 1
                    else:
                        match = re.fullmatch(r"([A-Z]{1,3})[1-9][0-9]*", reference)
                        if match is None:
                            raise ValueError(
                                f"worksheet {sheet_name!r}: invalid cell reference {reference!r}"
                            )
                        column = 0
                        for letter in match[1]:
                            column = column * 26 + ord(letter) - ord("A") + 1
                    if column > _XLSX_MAX_COLUMNS:
                        raise ValueError(f"worksheet {sheet_name!r}: cell column exceeds XFD")
                    text = ""
                    v = cell.find(f"{_XLSX_NS}v")
                    if v is None or v.text is None:
                        is_node = cell.find(f"{_XLSX_NS}is")
                        if is_node is not None:
                            text = "".join(
                                t.text or "" for t in is_node.iter(f"{_XLSX_NS}t")
                            )
                    elif cell.get("t") == "s":
                        try:
                            text = shared[int(v.text)]
                        except (ValueError, IndexError):
                            text = v.text
                    else:
                        text = v.text
                    if text:
                        if column > len(cells):
                            cells.extend([""] * (column - len(cells)))
                        cells[column - 1] = text
                if cells:
                    rows.append((row_number, ", ".join(cells)))
            for start in range(0, len(rows), _CSV_BATCH_ROWS):
                batch = rows[start:start + _CSV_BATCH_ROWS]
                locator = f"{sheet_name} rows {batch[0][0]}-{batch[-1][0]}"
                segments.append((locator, "\n".join(text for _, text in batch)))
    return segments
