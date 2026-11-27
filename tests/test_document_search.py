import base64
import hashlib
import importlib.util
import json
import os
import shlex
import sqlite3
import subprocess
import sys
import tracemalloc
import zipfile
import zlib
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

import pytest

_SCRIPTS = (
    Path(__file__).resolve().parent.parent
    / "templates" / "workspace" / "skills" / "document-search" / "scripts"
)
_PDF_FONT = b"/Font << /F1 << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> >>"
_PDF_WIDTH_FONT = (
    b"/Font << /F1 << /Type /Font /Subtype /Type1 /FirstChar 32 /Widths ["
    + b"500 " * 95 + b"] >> >>"
)


def _run_script(workspace: Path, action: str, args: list[str] | None = None):
    env = {
        "WORKSPACE": str(workspace),
        "SKILL_DATA": str(workspace / "skills-data" / "document-search"),
        "TZ": "UTC",
        "PATH": "/usr/bin:/bin",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    cmd = [sys.executable, str(_SCRIPTS / f"{action}.py")]
    if args:
        cmd.extend(args)
    return subprocess.run(
        cmd, capture_output=True, text=True, timeout=60, cwd=str(workspace), env=env,
    )


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "workspace"
    (ws / "documents").mkdir(parents=True)
    return ws


@pytest.fixture
def pdf_reader() -> Iterator[ModuleType]:
    with patch.dict(sys.modules):
        for name in ("pdf_glyphs", "pdf_reader"):
            spec = importlib.util.spec_from_file_location(name, _SCRIPTS / f"{name}.py")
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            spec.loader.exec_module(module)
        yield module


@pytest.fixture
def document_index(workspace: Path, pdf_reader: ModuleType) -> ModuleType:
    with patch.dict(os.environ, {
        "WORKSPACE": str(workspace),
        "SKILL_DATA": str(workspace / "skills-data/document-search"),
    }):
        with patch.dict(sys.modules):
            spec = importlib.util.spec_from_file_location("extract", _SCRIPTS / "extract.py")
            module = importlib.util.module_from_spec(spec)
            sys.modules["extract"] = module
            spec.loader.exec_module(module)
            spec = importlib.util.spec_from_file_location("document_index", _SCRIPTS / "index.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
    return module


def _write_settings(workspace: Path, **settings: object) -> None:
    path = workspace / "skills-data/document-search/config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(settings))


def _write_xlsx(path: Path) -> None:
    content_types = (
        '<?xml version="1.0"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '</Types>'
    )
    workbook = (
        '<?xml version="1.0"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheets><sheet name="Budget" sheetId="1" r:id="rId1" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"/>'
        '</sheets></workbook>'
    )
    shared = (
        '<?xml version="1.0"?>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" count="2" uniqueCount="2">'
        '<si><t>projector</t></si><si><t>total cost</t></si></sst>'
    )
    sheet = (
        '<?xml version="1.0"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheetData>'
        '<row r="1"><c r="A1" t="s"><v>1</v></c><c r="B1"><v>4200</v></c></row>'
        '<row r="2"><c r="A2" t="s"><v>0</v></c><c r="B2"><v>899</v></c></row>'
        '</sheetData></worksheet>'
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("xl/workbook.xml", workbook)
        zf.writestr("xl/sharedStrings.xml", shared)
        zf.writestr("xl/worksheets/sheet1.xml", sheet)


def _write_pdf(
    path: Path, text: str = "the kraken awakens in the harbour", *,
    content: bytes | None = None, font: bytes = _PDF_FONT, tagged: bool = False,
    cmap: bytes | None = None,
) -> None:
    stream = content if content is not None else f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
    objects = [
        (1, b"<< /Type /Catalog /Pages 2 0 R "
            + (b"/MarkInfo << /Marked true >> " if tagged else b"") + b">>"),
        (2, b"<< /Type /Pages /Kids [3 0 R] /Count 1 /MediaBox [0 0 612 792] "
            b"/Resources << " + font + b" >> >>"),
        (3, b"<< /Type /Page /Parent 2 0 R /Contents 4 0 R >>"),
        (4, _pdf_stream(zlib.compress(stream), b"/Filter /FlateDecode")),
    ]
    if cmap is not None:
        objects.append((5, _pdf_stream(zlib.compress(cmap), b"/Filter /FlateDecode")))
    _write_pdf_objects(path, objects)


def _write_form_pdf(path: Path, depth: int, *, repeats: int = 1) -> None:
    xobjects = b" ".join(f"/Form{i} {i + 5} 0 R".encode() for i in range(depth))
    objects = [
        (1, b"<< /Type /Catalog /Pages 2 0 R >>"),
        (2, b"<< /Type /Pages /Kids [3 0 R] /Count 1 /Resources << " + _PDF_FONT
            + b" /XObject << " + xobjects + b" >> >> >>"),
        (3, b"<< /Type /Page /Parent 2 0 R /Contents 4 0 R >>"),
        (4, _pdf_stream(b"/Form0 Do")),
    ]
    for i in range(depth):
        data = f"/Form{i + 1} Do ".encode() * repeats if i + 1 < depth else b"BT /F1 12 Tf (leaf) Tj ET"
        objects.append((i + 5, _pdf_stream(data, b"/Type /XObject /Subtype /Form /BBox [0 0 100 100]")))
    _write_pdf_objects(path, objects)


def _write_pdf_pages(path: Path, contents: list[bytes]) -> None:
    kids = b" ".join(f"{3 + 2 * i} 0 R".encode() for i in range(len(contents)))
    objects = [
        (1, b"<< /Type /Catalog /Pages 2 0 R >>"),
        (2, b"<< /Type /Pages /Kids [" + kids + b"] /Count "
            + str(len(contents)).encode() + b" /Resources << " + _PDF_FONT + b" >> >>"),
    ]
    for i, content in enumerate(contents):
        number = 3 + 2 * i
        objects.append((number, f"<< /Type /Page /Parent 2 0 R /Contents {number + 1} 0 R >>".encode()))
        objects.append((number + 1, _pdf_stream(content)))
    _write_pdf_objects(path, objects)


def _pdf_string(raw: bytes, literal: bool) -> bytes:
    if literal:
        return b"(" + b"".join(f"\\{code:03o}".encode() for code in raw) + b")"
    return b"<" + raw.hex().encode() + b">"


def _pdf_stream(data: bytes, entries: bytes = b"") -> bytes:
    return (
        b"<< /Length " + str(len(data)).encode() + b" " + entries + b" >>\nstream\n"
        + data + b"\nendstream"
    )


def _write_pdf_objects(
    path: Path, objects: list[tuple[int, bytes]], trailer: bytes = b"",
    compressed: dict[int, tuple[int, int]] | None = None,
) -> None:
    """Write PDF objects with classic or compressed-object cross-references."""
    body = bytearray(b"%PDF-1.7\n")
    offsets = {}
    for number, value in objects:
        offsets[number] = len(body)
        body.extend(f"{number} 0 obj\n".encode() + value + b"\nendobj\n")
    startxref = len(body)
    size = max(offsets) + 1
    if compressed:
        xref_number = max(size, max(compressed) + 1)
        size = xref_number + 1
        offsets[xref_number] = startxref
        entries = bytearray()
        for number in range(size):
            if number in compressed:
                kind, (first, second) = 2, compressed[number]
            elif number in offsets:
                kind, first, second = 1, offsets[number], 0
            else:
                kind, first, second = 0, 0, 65535
            entries.extend(bytes([kind]) + first.to_bytes(4, "big") + second.to_bytes(2, "big"))
        attributes = f"/Type /XRef /Size {size} /Root 1 0 R /W [1 4 2] ".encode() + trailer
        body.extend(f"{xref_number} 0 obj\n".encode() + _pdf_stream(bytes(entries), attributes))
        body.extend(f"\nendobj\nstartxref\n{startxref}\n%%EOF\n".encode())
        path.write_bytes(body)
        return
    body.extend(f"xref\n0 {size}\n0000000000 65535 f \n".encode())
    for number in range(1, size):
        if number in offsets:
            body.extend(f"{offsets[number]:010} 00000 n \n".encode())
        else:
            body.extend(b"0000000000 65535 f \n")
    body.extend(
        f"trailer\n<< /Size {size} /Root 1 0 R ".encode() + trailer
        + f">>\nstartxref\n{startxref}\n%%EOF\n".encode()
    )
    path.write_bytes(body)


class TestIndexAndSearch:
    def test_indexes_and_finds_markdown(self, workspace):
        (workspace / "documents" / "notes.md").write_text(
            "# Q3 review\n\nChurn rate fell to 2.1% after the pricing change.\n"
        )
        result = _run_script(workspace, "index")
        assert result.returncode == 0, result.stderr
        assert "indexed 1 file(s)" in result.stdout

        result = _run_script(workspace, "search", ["churn", "pricing"])
        assert result.returncode == 0, result.stderr
        assert "[documents/notes.md]" in result.stdout
        assert "Churn rate" in result.stdout

    def test_csv_rows_indexed_with_header(self, workspace):
        (workspace / "documents" / "spend.csv").write_text(
            "item,cost\nlaser cutter,1200\nespresso machine,650\n"
        )
        _run_script(workspace, "index")
        result = _run_script(workspace, "search", ["espresso"])
        assert result.returncode == 0, result.stderr
        assert result.stdout == (
            "[documents/spend.csv (rows 2-3)]\n"
            "  item, cost laser cutter, 1200 espresso machine, 650\n"
        )

    def test_xlsx_indexed_via_shared_strings(self, workspace):
        _write_xlsx(workspace / "documents" / "budget.xlsx")
        result = _run_script(workspace, "index")
        assert result.returncode == 0, result.stderr

        result = _run_script(workspace, "search", ["projector"])
        assert result.returncode == 0, result.stderr
        assert result.stdout == (
            "[documents/budget.xlsx (Budget rows 1-2)]\n"
            "  total cost, 4200 projector, 899\n"
        )

    def test_xlsx_results_use_workbook_order_and_sheet_row_numbers(self, workspace: Path) -> None:
        """Search cites source sheet rows and read follows the workbook's sheet order."""
        namespace = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
        relationships = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
        with zipfile.ZipFile(workspace / "documents/accounts.xlsx", "w") as zf:
            zf.writestr("xl/workbook.xml", (
                f'<workbook xmlns="{namespace}" xmlns:r="{relationships}"><sheets>'
                '<sheet name="Expenses" sheetId="2" r:id="rId2"/>'
                '<sheet name="Income" sheetId="1" r:id="rId1"/>'
                '</sheets></workbook>'
            ))
            zf.writestr("xl/_rels/workbook.xml.rels", (
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                f'<Relationship Id="rId1" Type="{relationships}/worksheet" '
                'Target="/xl/worksheets/sheet1.xml"/>'
                f'<Relationship Id="rId2" Type="{relationships}/worksheet" '
                'Target="worksheets/sheet2.xml"/></Relationships>'
            ))
            for filename, row, text in (("sheet1.xml", 20, "salary"), ("sheet2.xml", 1, "rent")):
                zf.writestr(f"xl/worksheets/{filename}", (
                    f'<worksheet xmlns="{namespace}"><sheetData><row r="{row}">'
                    f'<c r="A{row}" t="inlineStr"><is><t>{text}</t></is></c>'
                    '</row></sheetData></worksheet>'
                ))

        result = _run_script(workspace, "search", ["salary"])
        assert result.returncode == 0, result.stderr
        assert result.stdout == "[documents/accounts.xlsx (Income rows 20-20)]\n  salary\n"

        result = _run_script(workspace, "read", ["documents/accounts.xlsx"])
        assert result.returncode == 0, result.stderr
        assert result.stdout == (
            "[Expenses rows 1-1]\nrent\n[Income rows 20-20]\nsalary\n"
            "End of documents/accounts.xlsx.\n"
        )

    def test_unsupported_extension_ignored(self, workspace):
        (workspace / "documents" / "binary.bin").write_bytes(b"\x00\x01")
        result = _run_script(workspace, "index")
        assert result.returncode == 0
        assert "indexed 0 file(s)" in result.stdout

    def test_fts_syntax_in_query_is_inert(self, workspace):
        """Quoted syntax matches literal words rather than broadening the query."""
        (workspace / "documents/a.txt").write_text("plain OR hidden")
        (workspace / "documents/decoy.txt").write_text("plain hidden")
        result = _run_script(workspace, "search", ['plain" OR "hidden'])
        assert result.returncode == 0, result.stderr
        assert result.stdout == "[documents/a.txt]\n  plain OR hidden\n"


class TestPdfPageCounts:
    def test_blank_page_is_reported_without_changing_search_locations(self, workspace):
        """A page without text is counted while other pages keep their PDF numbers."""
        _write_pdf_pages(workspace / "documents/x.pdf", [
            b"BT /F1 12 Tf (firstpage) Tj ET", b"BT (   ) Tj ET",
            b"BT /F1 12 Tf (thirdpage) Tj ET",
        ])
        result = _run_script(workspace, "index")
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines()[1:] == ["documents/x.pdf: 1 of 3 pages gave no text"]
        assert result.stderr == ""
        for term, number in (("firstpage", 1), ("thirdpage", 3)):
            result = _run_script(workspace, "search", [term])
            assert result.returncode == 0, result.stderr
            assert result.stdout == f"[documents/x.pdf (page {number})]\n  {term}\n"
            assert result.stderr == ""

    def test_all_pages_without_text_are_reported_with_a_separate_cap(self, workspace):
        """Textless PDFs follow read failures in path order, with their own 50-file cap."""
        for i in reversed(range(52)):
            _write_pdf_pages(workspace / f"documents/scan{i:02}.pdf", [b"", b"", b""])
            _write_pdf_objects(workspace / f"documents/zbad{i:02}.pdf", [
                (1, _pdf_stream(b"BT (unattached) Tj ET")),
            ])
        result = _run_script(workspace, "index")
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines()[1:] == [
            f"documents/zbad{i:02}.pdf: ValueError: no pages found" for i in range(50)
        ] + ["and 2 more"] + [
            f"documents/scan{i:02}.pdf: 3 of 3 pages gave no text" for i in range(50)
        ] + ["and 2 more"]
        assert result.stderr == ""

    def test_pdf_with_text_on_every_page_has_no_textless_page_report(self, workspace):
        """A PDF with text on every page produces no 'gave no text' line."""
        _write_pdf_pages(workspace / "documents/x.pdf", [b"BT (text) Tj ET"] * 3)
        result = _run_script(workspace, "index")
        assert result.returncode == 0, result.stderr
        assert result.stdout == "indexed 1 file(s) (3 chunks), 0 unchanged, 0 removed\n"
        assert result.stderr == ""

    def test_unchanged_pdf_reports_stored_counts_without_extraction(
        self, workspace, document_index, capsys,
    ):
        """Persisted page counts are reported again without extracting unchanged PDFs."""
        _write_pdf_pages(workspace / "documents/x.pdf", [b"BT (text) Tj ET", b"", b""])
        assert document_index.index_documents() == 0
        first = capsys.readouterr()
        assert first.out.splitlines()[1:] == ["documents/x.pdf: 2 of 3 pages gave no text"]
        assert first.err == ""
        with patch.object(document_index, "extract_text") as extract:
            assert document_index.index_documents() == 0
        extract.assert_not_called()
        second = capsys.readouterr()
        assert "1 unchanged" in second.out
        assert second.out.splitlines()[1:] == first.out.splitlines()[1:]
        assert second.err == ""

    def test_pages_without_text_do_not_count_as_incomplete_reads(self, workspace):
        """Search counts actual read failures independently of PDFs with textless pages."""
        _write_pdf_pages(workspace / "documents/x.pdf", [b"BT (searchable) Tj ET", b"", b""])
        _write_pdf_pages(workspace / "documents/scan.pdf", [b"", b"", b""])
        for term, answer in (
            ("searchable", "[documents/x.pdf (page 1)]\n  searchable\n"),
            ("missing", "No matches.\n"),
        ):
            result = _run_script(workspace, "search", [term])
            assert result.returncode == 0, result.stderr
            assert result.stdout == answer
            assert result.stderr == ""
        _write_pdf_objects(workspace / "documents/bad.pdf", [(1, b"null")])
        result = _run_script(workspace, "search", ["missing"])
        assert result.returncode == 0, result.stderr
        assert result.stdout == (
            "No matches.\n1 file(s) could not be read in full; run index to list them.\n"
        )
        assert result.stderr == ""


class TestRead:
    def test_long_paragraph_after_short_text_keeps_document_order(self, workspace: Path) -> None:
        """Read output retains document order and stored chunks stay within the limit."""
        paragraph = "word " * 349 + "final"
        text = f"FIRST\n\n{paragraph}"
        (workspace / "documents/order.txt").write_text(text, encoding="utf-8")

        result = _run_script(workspace, "read", ["documents/order.txt"])
        assert result.returncode == 0, result.stderr
        lines = result.stdout.splitlines()
        assert lines[-1] == "End of documents/order.txt."
        body = "\n".join(line for line in lines[:-1] if not line.startswith("["))
        assert body.split() == text.split()

        with sqlite3.connect(workspace / "skills-data/document-search/index.sqlite") as conn:
            chunks = conn.execute("SELECT content FROM chunks ORDER BY chunk_id").fetchall()
        assert len(chunks) > 1
        assert all(len(chunk) <= 1500 for (chunk,) in chunks)

    def test_word_across_chunk_boundary_remains_searchable(self, workspace: Path) -> None:
        """A keyword crossing the chunk limit remains searchable."""
        text = "a " * 748 + "narwhal end"
        (workspace / "documents/words.txt").write_text(text, encoding="utf-8")

        result = _run_script(workspace, "search", ["narwhal"])
        assert result.returncode == 0, result.stderr
        assert "[documents/words.txt (" in result.stdout

    def test_pdf_parts_return_each_whole_passage_once_in_order(self, workspace):
        """Following quoted continuations reads every PDF passage once in document order."""
        path = "documents/a 'report'.pdf"
        texts = ["a" * 1800, "secondpage", "c" * 900, "lastpage"]
        _write_pdf_pages(workspace / path, [
            f"BT /F1 12 Tf ({text}) Tj ET".encode() for text in texts
        ])
        _write_settings(workspace, read_chars=1000)
        expected = [
            ("[page 1 part 1]", "a" * 1500), ("[page 1 part 2]", "a" * 300),
            ("[page 2]", "secondpage"), ("[page 3]", "c" * 900), ("[page 4]", "lastpage"),
        ]
        command = ["read", path]
        observed = []
        for part in range(len(expected)):
            result = _run_script(workspace, command[0], command[1:])
            assert result.returncode == 0, result.stderr
            assert result.stderr == ""
            lines = result.stdout.splitlines()
            assert len(lines[:-1]) % 2 == 0
            observed.extend(zip(lines[:-1:2], lines[1:-1:2]))
            if part == 0:
                first = result.stdout
                assert lines[:2] == ["[page 1 part 1]", "a" * 1500]
            if lines[-1] == f"End of {path}.":
                break
            assert lines[-1].startswith("Next: read ")
            command = shlex.split(lines[-1].removeprefix("Next: "))
            assert command[:3] == ["read", path, "--from"]
            assert len(command) == 4
        else:
            pytest.fail("Reading did not reach the end of the document")
        assert observed == expected
        result = _run_script(workspace, "read", [path, "--from", "page 1"])
        assert result.returncode == 0, result.stderr
        assert result.stdout == first

    def test_from_page_one_does_not_match_page_ten(self, workspace):
        """An exact page location starts at that page, without matching a numeric prefix."""
        _write_pdf_pages(workspace / "documents/eleven.pdf", [
            f"BT (page{number}) Tj ET".encode() for number in range(1, 12)
        ])
        _write_settings(workspace, read_chars=1)
        result = _run_script(workspace, "read", ["documents/eleven.pdf", "--from", "page 1"])
        assert result.returncode == 0, result.stderr
        assert result.stdout == (
            "[page 1]\npage1\nNext: read documents/eleven.pdf --from 'page 2'\n"
        )
        assert result.stderr == ""

    def test_place_without_text_prints_message_and_pdf_notice(self, workspace):
        """A textless page gives an explicit no-text answer and its file's index notice."""
        _write_pdf_pages(workspace / "documents/x.pdf", [b"BT (text) Tj ET", b"", b"BT (last) Tj ET"])
        result = _run_script(workspace, "read", ["documents/x.pdf", "--from", "page 2"])
        assert result.returncode == 0, result.stderr
        assert result.stdout == (
            "documents/x.pdf has no text at page 2.\n"
            "documents/x.pdf: 1 of 3 pages gave no text\n"
        )
        assert result.stderr == ""
        result = _run_script(workspace, "read", ["documents/x.pdf", "--from", "page 3"])
        assert result.returncode == 0, result.stderr
        assert result.stdout == (
            "[page 3]\nlast\ndocuments/x.pdf: 1 of 3 pages gave no text\nEnd of documents/x.pdf.\n"
        )

    def test_path_outside_index_is_an_error(self, workspace):
        """An unindexed path produces only an error message and a failing exit status."""
        result = _run_script(workspace, "read", ["documents/missing.pdf"])
        assert result.returncode == 1
        assert result.stdout == ""
        assert result.stderr == "documents/missing.pdf is not in the index.\n"

    def test_new_documents_can_be_read_without_searching(self, workspace):
        """Read updates the index before reading a new document that has never been searched."""
        (workspace / "documents/new.txt").write_text("a new document\n")
        result = _run_script(workspace, "read", ["documents/new.txt"])
        assert result.returncode == 0, result.stderr
        assert result.stdout == "a new document\nEnd of documents/new.txt.\n"
        assert result.stderr == ""

    def test_part_stops_before_runtime_line_cap(self, workspace):
        """Whole passages and the continuation fit below 2,000 lines despite a large text budget."""
        paragraphs = [(f"{i}\n" * 600).strip() for i in range(5)]
        (workspace / "documents/lines.txt").write_text("\n\n".join(paragraphs))
        _write_settings(workspace, read_chars=100000)
        result = _run_script(workspace, "read", ["documents/lines.txt"])
        assert result.returncode == 0, result.stderr
        assert result.stdout == (
            paragraphs[0] + "\n[part 2]\n" + paragraphs[1] + "\n[part 3]\n" + paragraphs[2]
            + "\nNext: read documents/lines.txt --from 'part 4'\n"
        )
        assert len(result.stdout.splitlines()) < 2000
        assert result.stderr == ""

    def test_part_stops_before_runtime_utf8_byte_cap(self, workspace):
        """Three-byte text, passage headings and continuation fit below the 50 KB runtime cap."""
        paragraphs = [chr(0x4E00 + i) * 1400 for i in range(20)]
        (workspace / "documents/unicode.txt").write_text("\n\n".join(paragraphs), encoding="utf-8")
        _write_settings(workspace, read_chars=100000)
        result = _run_script(workspace, "read", ["documents/unicode.txt"])
        assert result.returncode == 0, result.stderr
        expected = paragraphs[0] + "\n" + "".join(
            f"[part {i + 1}]\n{text}\n" for i, text in enumerate(paragraphs[1:12], 1)
        )
        assert result.stdout == expected + "Next: read documents/unicode.txt --from 'part 13'\n"
        assert len(result.stdout.encode("utf-8")) < 50 * 1024
        assert result.stderr == ""


class TestPdfUnicode:
    def test_embedded_type0_encoding_keeps_text_and_reports_partial_read(self, workspace: Path) -> None:
        """An unsupported embedded encoding preserves fallback and simple-font text with a notice."""
        path = workspace / "documents/embedded-encoding.pdf"
        fonts = (b"/Font << /F1 << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> "
                 b"/F0 << /Type /Font /Subtype /Type0 /Encoding 6 0 R "
                 b"/DescendantFonts [7 0 R] /ToUnicode 5 0 R >> >>")
        _write_pdf_objects(path, [
            (1, b"<< /Type /Catalog /Pages 2 0 R >>"),
            (2, b"<< /Type /Pages /Kids [3 0 R] /Count 1 /Resources << " + fonts + b" >> >>"),
            (3, b"<< /Type /Page /Parent 2 0 R /Contents 4 0 R >>"),
            (4, _pdf_stream(b"BT /F0 12 Tf <4142> Tj 0 -14 Td "
                            b"/F1 12 Tf (searchable narwhal) Tj ET")),
            (5, _pdf_stream(b"1 beginbfchar <4142> <4e2d> endbfchar")),
            (6, _pdf_stream(b"begincmap /CMapType 1 def "
                            b"1 begincodespacerange <0000> <ffff> endcodespacerange "
                            b"1 begincidchar <4142> 1 endcidchar endcmap",
                            b"/Type /CMap /CMapName /TestEncoding")),
            (7, b"<< /Type /Font /Subtype /CIDFontType2 /BaseFont /TestFont "
                b"/CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> >>"),
        ])

        result = _run_script(workspace, "index")
        assert result.returncode == 0, result.stderr
        assert ("documents/embedded-encoding.pdf: unsupported Type0 font encoding: embedded CMap\n"
                in result.stdout)
        result = _run_script(workspace, "search", ["narwhal"])
        assert result.returncode == 0, result.stderr
        assert result.stdout == (
            "[documents/embedded-encoding.pdf (page 1)]\n  AB searchable narwhal\n"
            "1 file(s) could not be read in full; run index to list them.\n"
        )

    def test_unsupported_to_unicode_filter_keeps_text_and_both_reasons(self, workspace: Path) -> None:
        """An unsupported map filter preserves fallback text and survives a text-limit notice."""
        path = workspace / "documents/filtered-map.pdf"
        cmap = b"1 beginbfchar <80> <0058> endbfchar"
        fonts = (b"/Font << /F1 << /Type /Font /Subtype /Type1 "
                 b"/Encoding /WinAnsiEncoding /ToUnicode 5 0 R >> >>")
        _write_pdf_objects(path, [
            (1, b"<< /Type /Catalog /Pages 2 0 R >>"),
            (2, b"<< /Type /Pages /Kids [3 0 R] /Count 1 /Resources << " + fonts + b" >> >>"),
            (3, b"<< /Type /Page /Parent 2 0 R /Contents 4 0 R >>"),
            (4, _pdf_stream(b"BT /F1 12 Tf <80> Tj ( fallback narwhal " + b"x" * 80 + b") Tj ET")),
            (5, _pdf_stream(bytes([len(cmap) - 1]) + cmap + b"\x80", b"/Filter /RunLengthDecode")),
        ])
        max_text_mb = 32 / (1024 * 1024)
        _write_settings(workspace, max_text_mb=max_text_mb)

        result = _run_script(workspace, "index")
        assert result.returncode == 0, result.stderr
        assert (
            "documents/filtered-map.pdf: ToUnicode: unsupported PDF filter: RunLengthDecode; "
            f"only the first {max_text_mb} MB of text is indexed\n"
        ) in result.stdout
        result = _run_script(workspace, "search", ["narwhal"])
        assert result.returncode == 0, result.stderr
        assert result.stdout == (
            "[documents/filtered-map.pdf (page 1)]\n  € fallback narwhal " + "x" * 11 + "\n"
            "1 file(s) could not be read in full; run index to list them.\n"
        )

    @pytest.mark.parametrize("literal", [False, True], ids=["hex", "literal"])
    def test_two_byte_to_unicode(self, workspace, document_index, literal):
        """ToUnicode strings map codes to UTF-16BE sequences in either PDF string syntax."""
        path = workspace / "documents/unicode.pdf"
        cmap = b"/CIDInit /ProcSet findresource begin 12 dict begin begincmap\n"
        cmap += b"1 begincodespacerange <0000> <ffff> endcodespacerange\n"
        cmap += b"2 beginbfchar\n"
        for source, destination in [(b"\x3a\x51", b"\xd8\x40\xdc\x3e"),
                                    (b"\x01\x00", "xy".encode("utf-16-be"))]:
            cmap += _pdf_string(source, literal) + b" " + _pdf_string(destination, literal) + b"\n"
        cmap += b"endbfchar\n2 beginbfrange\n"
        cmap += b" ".join(_pdf_string(raw, literal) for raw in [b"\0\0", b"\0\x5e", b"\0 "])
        cmap += b"\n" + _pdf_string(b"\0\x5f", literal) + b" " + _pdf_string(b"\0\x61", literal)
        cmap += b" [" + b" ".join(_pdf_string(word.encode("utf-16-be"), literal)
                                  for word in ("ff", "fi", "ffl")) + b"]\nendbfrange\nendcmap end end"
        font = (b"/Font << /F1 << /Type /Font /Subtype /Type0 /Encoding /Identity-H "
                b"/ToUnicode 5 0 R >> >>")
        codes = b"\0\x21\0\x22\0\x5e\0\x5f\0\x60\0\x61\x01\0\x3a\x51\x7f\x7f"
        _write_pdf(path, font=font, cmap=cmap,
                   content=b"BT /F1 12 Tf " + _pdf_string(codes, literal) + b" Tj ET")

        assert document_index.extract_text(path, max_file_mb=20) == [("page 1", "AB~fffifflxy\U0002003e\x7f\x7f")]

    def test_simple_to_unicode_precedes_encoding_per_code(self, workspace, document_index):
        """An uncovered ToUnicode code uses Differences or the named base encoding."""
        path = workspace / "documents/priority.pdf"
        font = (b"/Font << /F1 << /Type /Font /Subtype /Type1 /ToUnicode 5 0 R "
                b"/Encoding << /BaseEncoding /WinAnsiEncoding /Differences [129 /Omega] >> >> >>")
        _write_pdf(path, font=font, cmap=b"1 beginbfchar <80> <005a> endbfchar",
                   content=b"BT /F1 12 Tf <80818283> Tj ET")

        assert document_index.extract_text(path, max_file_mb=20) == [("page 1", "Z\u2126‚ƒ")]

    def test_malformed_to_unicode_preserves_font_fallback_and_other_fonts(
        self, workspace, document_index,
    ):
        """A broken map is discarded completely while fallback text and other fonts remain searchable."""
        path = workspace / "documents/broken-map.pdf"
        prefix = "€"
        fonts = (b"/Font << /F1 << /Subtype /Type1 /ToUnicode 5 0 R /Encoding /WinAnsiEncoding"
                 b" >> /F2 << /Subtype /Type1 /ToUnicode 6 0 R >> >>")
        _write_pdf_objects(path, [
            (1, b"<< /Type /Catalog /Pages 2 0 R >>"),
            (2, b"<< /Type /Pages /Kids [3 0 R] /Count 1 /Resources << " + fonts + b" >> >>"),
            (3, b"<< /Type /Page /Parent 2 0 R /Contents 4 0 R >>"),
            (4, _pdf_stream(b"BT /F1 12 Tf <80> Tj (fallback) Tj "
                            b"0 -14 Td /F2 12 Tf <01> Tj ET")),
            (5, _pdf_stream(b"2 beginbfchar <80> <0058> <81> <d800> endbfchar")),
            (6, _pdf_stream(b"1 beginbfchar <01> <006d00610070007000650064> endbfchar")),
        ])

        assert document_index.extract_text(path, max_file_mb=20) == [("page 1", prefix + "fallback\nmapped")]
        result = _run_script(workspace, "index")
        assert result.returncode == 0, result.stderr
        assert "indexed 1 file(s)" in result.stdout
        assert "could not be read" not in result.stdout
        result = _run_script(workspace, "search", [prefix + "fallback", "mapped"])
        assert result.returncode == 0, result.stderr
        assert result.stdout.startswith("[documents/broken-map.pdf (page 1)]\n")

    def test_malformed_differences_discards_every_override(
        self, workspace, document_index,
    ):
        """A broken Differences array keeps no overrides and preserves its base encoding or Latin-1."""
        path = workspace / "documents/broken-differences.pdf"
        fonts = (b"/Font << /F1 << /Subtype /Type1 /Encoding << /BaseEncoding /WinAnsiEncoding"
                 b" /Differences [128 /A /B null] >> >> >>")
        _write_pdf_objects(path, [
            (1, b"<< /Type /Catalog /Pages 2 0 R >>"),
            (2, b"<< /Type /Pages /Kids [3 0 R] /Count 1 /Resources << " + fonts + b" >> >>"),
            (3, b"<< /Type /Page /Parent 2 0 R /Contents 4 0 R >>"),
            (4, _pdf_stream(b"BT /F1 12 Tf <80818d> Tj ET")),
        ])

        assert document_index.extract_text(path, max_file_mb=20) == [("page 1", "€••")]

    def test_win_ansi_annex_d(self, workspace, document_index):
        """WinAnsi includes the Annex D bullets, punctuation and duplicate space and hyphen."""
        path = workspace / "documents/winansi.pdf"
        font = b"/Font << /F1 << /Subtype /Type1 /Encoding /WinAnsiEncoding >> >>"
        _write_pdf(path, font=font, content=b"BT /F1 12 Tf <"
                   + (bytes(range(0x80, 0xA0)) + b"\xa0\xad\x7f").hex().encode() + b"> Tj ET")

        assert document_index.extract_text(path, max_file_mb=20) == [
            ("page 1", "€•‚ƒ„…†‡ˆ‰Š‹Œ•Ž••‘’“”•–—˜™š›œ•žŸ -•"),
        ]

    def test_mac_roman_annex_d(self, workspace, document_index):
        """PDF MacRoman omits the Mac OS additions and retains currency rather than Euro."""
        path = workspace / "documents/macroman.pdf"
        omitted = bytes([173, 176, 178, 179, 182, 183, 184, 185, 186, 189, 195, 197, 198, 215, 240])
        font = b"/Font << /F1 << /Subtype /TrueType /Encoding /MacRomanEncoding >> >>"
        _write_pdf(path, font=font, content=b"BT /F1 12 Tf <"
                   + (omitted + b"\xdb\xca\xde\xdf").hex().encode() + b"> Tj ET")

        assert document_index.extract_text(path, max_file_mb=20) == [("page 1", omitted.decode("latin-1") + "¤ fifl")]

    def test_mac_expert_annex_d(self, workspace, document_index):
        """MacExpert maps expert glyphs to their AGL values, including private-use small capitals."""
        path = workspace / "documents/macexpert.pdf"
        font = b"/Font << /F1 << /Subtype /Type1 /Encoding /MacExpertEncoding >> >>"
        _write_pdf(path, font=font, content=b"BT /F1 12 Tf <565758595a616b> Tj ET")

        assert document_index.extract_text(path, max_file_mb=20) == [("page 1", "fffiflffiffl\uf761\uf76b")]

    @pytest.mark.parametrize("base, expected", [
        (b"/BaseEncoding /WinAnsiEncoding ", "Á\x81\x82\x83∆‡"),
        (b"", "Á\x81\x82\x83∆\x87"),
    ], ids=["named-base", "no-base"])
    def test_differences_and_unknown_names(self, workspace, document_index, base, expected):
        """Differences override the base; names outside D.2, D.4, D.5 fall back to raw bytes."""
        path = workspace / "documents/differences.pdf"
        font = (b"/Font << /F1 << /Subtype /Type1 /Encoding << " + base
                + b"/Differences [128 /Aacute /notInAGL /Abrevehookabove /uni0041 132 /Delta] >> >> >>")
        _write_pdf(path, font=font, content=b"BT /F1 12 Tf <808182838487> Tj ET")

        assert document_index.extract_text(path, max_file_mb=20) == [("page 1", expected)]

    @pytest.mark.parametrize("encoding", [b"", b"/Encoding /UnknownEncoding"])
    def test_missing_or_unknown_encoding_keeps_latin_1(self, workspace, document_index, encoding):
        """A font without a usable named encoding keeps every byte, including controls."""
        path = workspace / "documents/latin1.pdf"
        font = b"/Font << /F1 << /Subtype /Type1 " + encoding + b" >> >>"
        _write_pdf(path, font=font, content=b"BT /F1 12 Tf <80819397e9> Tj ET")

        assert document_index.extract_text(path, max_file_mb=20) == [("page 1", "\x80\x81\x93\x97é")]

    @pytest.mark.parametrize("mapped", [False, True], ids=["glyph-list", "to-unicode"])
    def test_ligature_word_is_searchable(self, workspace, document_index, mapped):
        """A ligature from either mapping route is indexed as the letters in the word."""
        path = workspace / "documents/ligature.pdf"
        font = (b"/Font << /F1 << /Subtype /Type1 /Encoding "
                b"<< /BaseEncoding /WinAnsiEncoding /Differences [128 /fi] >> "
                + (b"/ToUnicode 5 0 R " if mapped else b"") + b">> >>")
        cmap = b"1 beginbfchar <80> <fb01> endbfchar" if mapped else None
        _write_pdf(path, font=font, cmap=cmap, content=b"BT /F1 12 Tf <806c6c6564> Tj ET")

        assert document_index.extract_text(path, max_file_mb=20) == [("page 1", "filled")]
        result = _run_script(workspace, "search", ["filled"])
        assert result.returncode == 0, result.stderr
        assert result.stdout == "[documents/ligature.pdf (page 1)]\n  filled\n"

    def test_all_ligature_presentations_expand(self, workspace, document_index):
        """The seven Latin ligature presentation forms expand without normalising other characters."""
        path = workspace / "documents/ligatures.pdf"
        cmap = b"1 beginbfrange <00> <06> <fb00> endbfrange"
        font = b"/Font << /F1 << /Subtype /Type1 /ToUnicode 5 0 R >> >>"
        _write_pdf(path, font=font, cmap=cmap, content=b"BT /F1 12 Tf <00010203040506> Tj ET")

        assert document_index.extract_text(path, max_file_mb=20) == [("page 1", "fffiflffifflstst")]

    def test_range_increments_only_last_destination_byte(self, pdf_reader):
        """Sequential range destinations retain every UTF-16BE prefix code unit."""
        cmap = pdf_reader._read_cmap(
            b"2 beginbfrange <10> <12> <00660066> <20> <21> <d840dc3e> endbfrange"
        )

        assert [cmap.decode(bytes([code])) for code in (0x10, 0x11, 0x12)] == ["ff", "fg", "fh"]
        assert [cmap.decode(bytes([code])) for code in (0x20, 0x21)] == ["\U0002003e", "\U0002003f"]

    @pytest.mark.parametrize("encoding, cmap, shows", [
        (b"/Encoding << /Differences [128 /space] >>", None,
         b"[(a) -250 <80> (x)] TJ"),
        (b"", b"1 beginbfchar <80> <00200078> endbfchar",
         b"[(a) -250 <80>] TJ"),
        (b"", b"1 beginbfchar <20> <0078> endbfchar",
         b"[(a) -250 ( )] TJ"),
    ], ids=["encoding-space", "unicode-space", "raw-space-to-letter"])
    def test_decoded_spaces_control_word_gaps(self, workspace, document_index, encoding, cmap, shows):
        """Decoded spaces consume a TJ gap; a space code mapped to a letter keeps it."""
        path = workspace / "documents/mapped-spaces.pdf"
        font = (b"/Font << /F1 << /Subtype /Type1 " + encoding
                + (b" /ToUnicode 5 0 R" if cmap is not None else b"") + b" >> >>")
        _write_pdf(path, font=font, cmap=cmap, content=b"BT /F1 12 Tf " + shows + b" ET")

        assert document_index.extract_text(path, max_file_mb=20) == [("page 1", "a x")]

    @pytest.mark.parametrize("font, cmap, shows, expected", [
        (b"/Subtype /Type1 /FirstChar 0 /Widths [" + b"500 " * 256 + b"]",
         b"1 beginbfchar <20> <0078> endbfchar",
         b"( a) Tj 1 0 0 1 15.6 0 Tm (b) Tj", "xab"),
        (b"/Subtype /Type1 /FirstChar 0 /Widths [" + b"500 " * 256 + b"]",
         b"1 beginbfchar <80> <0020> endbfchar",
         b"<8061> Tj 1 0 0 1 15.6 0 Tm (b) Tj", "a b"),
        (b"/Subtype /Type0 /Encoding /Identity-H /DescendantFonts [<< /DW 500 >>]",
         b"3 beginbfchar <0020> <0020> <0061> <0061> <0062> <0062> endbfchar",
         b"<00200061> Tj 1 0 0 1 15.6 0 Tm <0062> Tj", "a b"),
    ], ids=["single-byte-32", "mapped-space", "two-byte-32"])
    def test_word_spacing_uses_single_byte_32(self, workspace, document_index, font, cmap, shows, expected):
        """Tw changes following word boundaries only for single-byte code 32."""
        path = workspace / "documents/word-spacing.pdf"
        _write_pdf(path, font=b"/Font << /F1 << " + font + b" /ToUnicode 5 0 R >> >>",
                   cmap=cmap, content=b"BT /F1 12 Tf 2 Tw " + shows + b" ET")

        assert document_index.extract_text(path, max_file_mb=20) == [("page 1", expected)]

    def test_large_cmap_range_stays_compact(self, pdf_reader):
        """A hostile range cannot allocate storage for all its covered codes or carry a byte."""
        tracemalloc.start()
        try:
            cmap = pdf_reader._read_cmap(b"1 beginbfrange <00000000> <ffffffff> <0041> endbfrange")
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        assert peak < 100_000
        assert cmap.decode(b"\0\0\0\0") == "A"
        assert cmap.decode(b"\0\0\0\xbe") == "ÿ"
        assert cmap.decode(b"\0\0\0\xbf") is None
        assert cmap.decode(b"\0\0") is None


class TestPdfLimits:
    def test_predictor_row_obeys_remaining_unpack_allowance(
        self, workspace: Path, pdf_reader: ModuleType,
    ) -> None:
        """Even an empty stream refuses a predictor row over its allowance before allocating it."""
        path = workspace / "documents/predictor-row.pdf"
        _write_pdf_objects(path, [
            (1, b"<< /Type /Catalog /Pages 2 0 R >>"),
            (2, b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>"),
            (3, b"<< /Type /Page /Parent 2 0 R /Contents 4 0 R >>"),
            (4, _pdf_stream(zlib.compress(b""), b"/Filter /FlateDecode "
                            b"/DecodeParms << /Predictor 12 /Columns 1048576 >>")),
        ])

        tracemalloc.start()
        try:
            with pytest.raises(pdf_reader.PdfLimitError, match="PDF unpacks to more than"):
                pdf_reader.read_pdf(path, max_unpacked_bytes=8)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert peak < 1024 * 1024

    @pytest.mark.parametrize("limit_mb", [64, 1.5])
    def test_unpacked_reason_names_the_original_limit(self, pdf_reader, limit_mb):
        """The unpacked-size reason names the full allowance in MB after partial use."""
        limit = int(limit_mb * 1024 * 1024)
        budget = pdf_reader._Budget(limit)
        budget.consume(limit // 2)

        with pytest.raises(pdf_reader.PdfLimitError) as error:
            budget.consume(limit)
        assert str(error.value) == f"PDF unpacks to more than {limit_mb} MB"

    def test_flate_bomb_stops_before_allocating_its_output(self, workspace, document_index, pdf_reader):
        """A compressed PDF cannot allocate its full output before the size limit fires."""
        path = workspace / "documents/bomb.pdf"
        _write_pdf(path, content=b"%" + b"x" * (8 * 1024 * 1024))
        _write_settings(workspace, max_file_mb=0.02)
        assert path.stat().st_size < 0.02 * 1024 * 1024

        tracemalloc.start()
        try:
            with pytest.raises(pdf_reader.PdfLimitError, match="PDF unpacks to more than"):
                document_index.extract_text(path, max_file_mb=0.02)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert peak < 1024 * 1024

        (workspace / "documents/healthy.txt").write_text("searchable narwhal")
        result = _run_script(workspace, "search", ["narwhal"])
        assert result.returncode == 0, result.stderr
        assert "[documents/healthy.txt]" in result.stdout
        assert "1 file(s) could not be read in full" in result.stdout
        result = _run_script(workspace, "index")
        assert result.returncode == 0, result.stderr
        assert "2 unchanged" in result.stdout
        assert "documents/bomb.pdf: PdfLimitError: PDF unpacks to more than" in result.stdout

    @pytest.mark.parametrize("filter_name", ["ASCII85Decode", "ASCIIHexDecode"])
    def test_other_filters_obey_the_same_output_budget(self, pdf_reader, filter_name):
        """ASCII filter output, including ASCII85 zero groups, consumes the PDF budget."""
        raw = b"\0" * 100 + b"bounded"
        packed = base64.a85encode(raw) if filter_name == "ASCII85Decode" else raw.hex().encode()
        stream = pdf_reader._Stream({"Filter": pdf_reader._Name(filter_name)}, packed)
        reader = pdf_reader._Reader(b"", pdf_reader._Budget(len(raw)))
        assert reader.decode(stream) == raw

        with pytest.raises(pdf_reader.PdfLimitError, match="PDF unpacks to more than"):
            reader.decode(stream)

    def test_filter_chain_charges_intermediate_output(self, workspace, pdf_reader):
        """Each stage of a filter chain draws from the same per-PDF allowance."""
        path = workspace / "documents/filters.pdf"
        raw = b"BT /F1 12 Tf (bounded) Tj ET"
        inner = zlib.compress(raw)
        _write_pdf_objects(path, [
            (1, b"<< /Type /Catalog /Pages 2 0 R >>"),
            (2, b"<< /Type /Pages /Kids [3 0 R] /Count 1 /Resources << " + _PDF_FONT + b" >> >>"),
            (3, b"<< /Type /Page /Parent 2 0 R /Contents 4 0 R >>"),
            (4, _pdf_stream(zlib.compress(inner), b"/Filter [/FlateDecode /FlateDecode]")),
        ])
        total = len(inner) + len(raw)
        assert pdf_reader.read_pdf(path, max_unpacked_bytes=total) == [("page 1", "bounded")]
        with pytest.raises(pdf_reader.PdfLimitError, match="PDF unpacks to more than"):
            pdf_reader.read_pdf(path, max_unpacked_bytes=total - 1)

    def test_stream_budget_is_shared_across_pages(self, workspace, pdf_reader):
        """Pages share one allowance, and an over-limit PDF returns no partial text."""
        path = workspace / "documents/pages.pdf"
        raw = b"BT /F1 12 Tf (bounded) Tj ET"
        _write_pdf_objects(path, [
            (1, b"<< /Type /Catalog /Pages 2 0 R >>"),
            (2, b"<< /Type /Pages /Kids [3 0 R 5 0 R] /Count 2 /Resources << " + _PDF_FONT + b" >> >>"),
            (3, b"<< /Type /Page /Parent 2 0 R /Contents 4 0 R >>"),
            (4, _pdf_stream(raw)),
            (5, b"<< /Type /Page /Parent 2 0 R /Contents 6 0 R >>"),
            (6, _pdf_stream(raw)),
        ])
        assert pdf_reader.read_pdf(path, max_unpacked_bytes=2 * len(raw)) == [
            ("page 1", "bounded"), ("page 2", "bounded"),
        ]
        with pytest.raises(pdf_reader.PdfLimitError, match="PDF unpacks to more than"):
            pdf_reader.read_pdf(path, max_unpacked_bytes=2 * len(raw) - 1)

    def test_to_unicode_cannot_hide_a_resource_limit(self, workspace, pdf_reader):
        """A character-map limit aborts the PDF instead of preserving fallback text."""
        path = workspace / "documents/map-limit.pdf"
        raw = b"BT /F1 12 Tf <80> Tj ET"
        cmap = b"1 beginbfchar <80> <0058> endbfchar"
        font = b"/Font << /F1 << /Subtype /Type1 /Encoding /WinAnsiEncoding /ToUnicode 5 0 R >> >>"
        _write_pdf(path, font=font, cmap=cmap, content=raw)

        with pytest.raises(pdf_reader.PdfLimitError, match="PDF unpacks to more than"):
            pdf_reader.read_pdf(path, max_unpacked_bytes=len(raw) + len(cmap) - 1)

    @pytest.mark.parametrize("compressed", [False, True], ids=["file", "object-stream"])
    def test_object_limit_counts_entries_including_duplicates(
        self, workspace, document_index, pdf_reader, compressed, capsys,
    ):
        """Every encountered object counts, even when it replaces an existing object number."""
        path = workspace / "documents/objects.pdf"
        if compressed:
            header = b"2 0 " * 99_999
            entries = f"/Type /ObjStm /N 99999 /First {len(header)} /Filter /FlateDecode".encode()
            _write_pdf_objects(path, [(1, _pdf_stream(zlib.compress(header + b"null"), entries))])
        else:
            path.write_bytes(b"%PDF-1.7\n" + b"1 0 obj\nnull\nendobj\n" * 100_000)

        with pytest.raises(ValueError, match="^no pages found$"):
            pdf_reader.read_pdf(path, max_unpacked_bytes=64 * 1024 * 1024)
        with path.open("ab") as file:
            file.write(b"\n3 0 obj\nnull\nendobj\n")

        assert document_index.index_documents() == 1
        assert "objects.pdf: PdfLimitError: PDF contains more than 100,000 objects" in capsys.readouterr().out

    def test_form_depth_allows_sixteen_and_rejects_seventeen(self, workspace, pdf_reader):
        """Sixteen nested forms are readable; entering a seventeenth aborts the PDF."""
        path = workspace / "documents/deep.pdf"
        _write_form_pdf(path, 16)
        assert pdf_reader.read_pdf(path, max_unpacked_bytes=64 * 1024 * 1024) == [("page 1", "leaf")]

        _write_form_pdf(path, 17)
        with pytest.raises(pdf_reader.PdfLimitError, match="nested more than 16"):
            pdf_reader.read_pdf(path, max_unpacked_bytes=64 * 1024 * 1024)

    def test_repeated_forms_do_not_multiply_work(self, workspace, document_index):
        """Repeated draws at every form depth preserve text within one unpacked allowance.

        The file records the reason for skipped repeats exactly once.
        """
        path = workspace / "shared/inbox/forms.pdf"
        path.parent.mkdir(parents=True)
        _write_form_pdf(path, 16, repeats=4)
        _write_settings(workspace, max_file_mb=0.02)
        assert path.stat().st_size < 0.02 * 1024 * 1024

        assert document_index.extract_text(path, max_file_mb=0.02) == [("page 1", "leaf")]
        assert document_index.index_documents() == 1
        with sqlite3.connect(document_index.DB_PATH) as conn:
            assert conn.execute(
                "SELECT reason FROM files WHERE source_file = ?", ("shared/inbox/forms.pdf",),
            ).fetchone() == ("a PDF form drawn more than once on a page was read once",)

    def test_deadline_interrupts_a_single_text_operator(self, workspace, document_index, pdf_reader, capsys):
        """Time spent decoding one long text operand still counts toward the PDF deadline."""
        path = workspace / "documents/slow.pdf"
        _write_pdf(path, content=b"BT /F1 12 Tf (" + b"x" * 4096 + b") Tj ET")
        decode = pdf_reader._Font.decode
        with patch.object(pdf_reader, "monotonic", return_value=0) as clock:
            def expire(font: object, raw: bytes) -> str:
                clock.return_value = 61
                return decode(font, raw)

            with patch.object(pdf_reader._Font, "decode", autospec=True, side_effect=expire):
                assert document_index.index_documents() == 1
        assert "slow.pdf: PdfLimitError: PDF read exceeded 60 seconds" in capsys.readouterr().out


class TestPdfPages:
    def test_form_text_and_unpacked_cost_are_once_per_page(self, workspace, pdf_reader):
        """Repeated draws across content streams and aliases keep a form once on each page."""
        path = workspace / "documents/repeated-form.pdf"
        first, second = b"/Form Do", b"/Alias Do"
        raw = b"BT /F1 12 Tf (shared text) Tj ET"
        page_count = 2
        kids = b"3 0 R 6 0 R"
        _write_pdf_objects(path, [
            (1, b"<< /Type /Catalog /Pages 2 0 R >>"),
            (2, b"<< /Type /Pages /Kids [" + kids + b"] /Count " + str(page_count).encode()
                + b" /Resources << " + _PDF_FONT + b" /XObject << /Form 5 0 R /Alias 5 0 R >> >> >>"),
            (3, b"<< /Type /Page /Parent 2 0 R /Contents [4 0 R 7 0 R] >>"),
            (4, _pdf_stream(first)),
            (5, _pdf_stream(zlib.compress(raw), b"/Type /XObject /Subtype /Form "
                b"/BBox [0 0 100 100] /Filter /FlateDecode")),
            (6, b"<< /Type /Page /Parent 2 0 R /Contents [4 0 R 7 0 R] >>"),
            (7, _pdf_stream(second)),
        ])

        allowance = page_count * (len(first) + len(second) + len(raw))
        assert pdf_reader.read_pdf(path, max_unpacked_bytes=allowance) == [
            (f"page {number}", "shared text") for number in range(1, page_count + 1)
        ]

    @pytest.mark.parametrize("indirect", [False, True], ids=["direct", "indirect"])
    def test_cyclic_forms_fail_before_repeat_skipping(self, workspace, pdf_reader, indirect):
        """A form drawing itself directly or through another form always fails the file."""
        path = workspace / "documents/cyclic-form.pdf"
        form = b"/Type /XObject /Subtype /Form /BBox [0 0 100 100]"
        _write_pdf_objects(path, [
            (1, b"<< /Type /Catalog /Pages 2 0 R >>"),
            (2, b"<< /Type /Pages /Kids [3 0 R] /Count 1 /Resources << " + _PDF_FONT
                + b" /XObject << /First 5 0 R /Second 6 0 R >> >> >>"),
            (3, b"<< /Type /Page /Parent 2 0 R /Contents 4 0 R >>"),
            (4, _pdf_stream(b"BT /F1 12 Tf (partial text) Tj ET /First Do")),
            (5, _pdf_stream(b"/Second Do" if indirect else b"/First Do", form)),
            (6, _pdf_stream(b"/First Do", form)),
        ])

        with pytest.raises(ValueError, match="^cyclic PDF form XObject$"):
            pdf_reader.read_pdf(path, max_unpacked_bytes=64 * 1024 * 1024)

    @pytest.mark.parametrize("content", [
        b"BT /F1 12 Tf (one) Tj 1 0 Tm 0 -14 Td (two) Tj ET",
        b"BT /F1 12 Tf (one) Tj ET Q BT /F1 12 Tf 0 -14 Td (two) Tj ET",
    ], ids=["malformed-operator", "unmatched-restore"])
    def test_invalid_content_operators_are_skipped(self, workspace, document_index, content):
        """An invalid operator leaves state intact and preserves subsequent text."""
        path = workspace / "documents/invalid-operators.pdf"
        _write_pdf(path, content=content)

        assert document_index.extract_text(path, max_file_mb=20) == [("page 1", "one\ntwo")]

    @pytest.mark.parametrize("tagged, expected", [
        (False, "one twothreefour"), (True, "onetwothreefour"),
    ], ids=["untagged", "tagged"])
    def test_tj_word_gaps(self, workspace, document_index, tagged, expected):
        """TJ displacements supply word gaps only in untagged documents."""
        path = workspace / "documents/gaps.pdf"
        _write_pdf(path, tagged=tagged, content=(
            b"BT /F1 12 Tf [(one) -200 (two) -100 (three) 50 (four)] TJ ET"
        ))

        assert document_index.extract_text(path, max_file_mb=20) == [("page 1", expected)]

    def test_unknown_width_td_separates_words(self, workspace: Path, document_index: ModuleType) -> None:
        """A same-line Td separates words when the previous character has no known width."""
        path = workspace / "documents/unknown-width-move.pdf"
        _write_pdf(path, content=b"BT /F1 12 Tf (one) Tj 72 0 Td (two) Tj ET")

        assert document_index.extract_text(path, max_file_mb=20) == [("page 1", "one two")]

    def test_unknown_width_text_objects_separate_words(
        self, workspace: Path, document_index: ModuleType,
    ) -> None:
        """A new text object separates same-line words when the previous width is unknown."""
        path = workspace / "documents/unknown-width-objects.pdf"
        _write_pdf(path, content=(
            b"BT /F1 12 Tf (one) Tj ET 1 0 0 1 72 0 cm BT /F1 12 Tf (two) Tj ET"
        ))

        assert document_index.extract_text(path, max_file_mb=20) == [("page 1", "one two")]

    def test_tagged_unknown_width_move_keeps_only_explicit_spaces(
        self, workspace: Path, document_index: ModuleType,
    ) -> None:
        """A tagged PDF keeps only its own spaces across moves with unknown character widths."""
        path = workspace / "documents/tagged-unknown-width.pdf"
        _write_pdf(path, tagged=True, content=(
            b"BT /F1 12 Tf (one) Tj 1 0 0 1 72 0 Tm (two) Tj ET"
        ))

        assert document_index.extract_text(path, max_file_mb=20) == [("page 1", "onetwo")]

    @pytest.mark.parametrize("font, offset, expected", [
        (_PDF_WIDTH_FONT, b"21.6", "one two"),
        (_PDF_WIDTH_FONT, b"19.2", "onetwo"),
        (_PDF_FONT, b"21.6", "one two"),
    ], ids=["word-gap", "kerning-gap", "unknown-width"])
    def test_moves_between_shows(self, workspace, document_index, font, offset, expected):
        """Moves separate unknown-width text; known widths use the measured gap."""
        path = workspace / "documents/moves.pdf"
        _write_pdf(path, font=font, content=(
            b"BT /F1 12 Tf (one) Tj 1 0 0 1 " + offset + b" 0 Tm (two) Tj ET"
        ))

        assert document_index.extract_text(path, max_file_mb=20) == [("page 1", expected)]

    @pytest.mark.parametrize("content, expected", [
        (b"(one) Tj 4.8 Ts (two) Tj", "onetwo"),
        (b"(one) Tj 0 4.8 Td (two) Tj", "onetwo"),
        (b"(one) Tj 0 6.1 Td (two) Tj", "one\ntwo"),
        (b"(one) Tj 4.8 Ts /F1 6 Tf (two) Tj", "onetwo"),
        (b"/F1 6 Tf (one) Tj 4.8 Ts /F1 12 Tf (two) Tj", "onetwo"),
        (b"(o) Tj 1 0 0 1 6 0 Tm (n) Tj 6 0 Td (e) Tj", "one"),
        (b"(one) Tj ET BT /F1 12 Tf 1 0 0 1 18 0 Tm (two) Tj", "onetwo"),
        (b"[(one ) -200 (two)] TJ", "one two"),
        (b"[(one) -200 ( two)] TJ", "one two"),
        (b"2 Tc (one) Tj 1 0 0 1 24 0 Tm (two) Tj", "onetwo"),
        (b"3 Tw (one ) Tj 1 0 0 1 27 0 Tm (two) Tj", "one two"),
        (b"50 Tz (one) Tj 1 0 0 1 10.8 0 Tm (two) Tj", "one two"),
        (b"2 0 0 2 0 0 Tm (one) Tj 1 0 0 1 0 10 Tm (two) Tj", "onetwo"),
    ], ids=[
        "text-rise", "raised-show", "new-line", "smaller-superscript", "larger-font",
        "individual-glyph-moves", "same-height-text-objects",
        "trailing-space", "leading-space", "character-spacing", "word-spacing",
        "horizontal-scale", "scaled-font-height",
    ])
    def test_glyph_positions(self, workspace, document_index, content, expected):
        """Glyph origins, heights and advances determine text boundaries."""
        path = workspace / "documents/positions.pdf"
        _write_pdf(path, font=_PDF_WIDTH_FONT, content=b"BT /F1 12 Tf " + content + b" ET")

        assert document_index.extract_text(path, max_file_mb=20) == [("page 1", expected)]

    @pytest.mark.parametrize("operator", [b"T* (two) Tj", b"(two) '", b'0 0 (two) "'])
    def test_leading_moves_to_next_line(self, workspace, document_index, operator):
        """All next-line operators use the leading in text state."""
        path = workspace / "documents/leading.pdf"
        _write_pdf(path, content=b"BT /F1 12 Tf 14 TL (one) Tj " + operator + b" ET")

        assert document_index.extract_text(path, max_file_mb=20) == [("page 1", "one\ntwo")]

    def test_ctm_places_text_objects(self, workspace, document_index):
        """CTM translations separate otherwise identical text objects vertically."""
        path = workspace / "documents/ctm.pdf"
        _write_pdf(path, content=(
            b"BT /F1 12 Tf 1 0 0 1 0 0 Tm (one) Tj ET "
            b"1 0 0 1 0 20 cm BT /F1 12 Tf 1 0 0 1 0 0 Tm (two) Tj ET"
        ))

        assert document_index.extract_text(path, max_file_mb=20) == [("page 1", "one\ntwo")]

    @pytest.mark.parametrize("change", [
        b"1 0 0 1 0 20 cm", b"/F1 48 Tf",
    ], ids=["ctm", "font-size"])
    def test_graphics_restore(self, workspace, document_index, change):
        """Q restores the CTM and text state saved by q."""
        path = workspace / "documents/restore.pdf"
        _write_pdf(path, font=_PDF_WIDTH_FONT, content=(
            b"/F1 12 Tf 12 TL BT (anchor ) Tj ET q " + change + b" Q BT (a b) Tj "
            b"1 0 0 1 21.6 0 Tm (c) Tj T* (d) Tj ET"
        ))

        assert document_index.extract_text(path, max_file_mb=20) == [("page 1", "anchor a b c\nd")]

    @pytest.mark.parametrize("matrix, content", [
        (b"1 0 0 1 0 20", b""),
        (b"1 0 0 1 0 10", b"2 0 0 2 0 0 cm"),
    ], ids=["translation", "concatenated-scale"])
    def test_form_matrix_and_restore(self, workspace, document_index, matrix, content):
        """Forms concatenate their matrix and restore caller graphics state afterward."""
        path = workspace / "documents/form-matrix.pdf"
        _write_pdf_objects(path, [
            (1, b"<< /Type /Catalog /Pages 2 0 R >>"),
            (2, b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>"),
            (3, b"<< /Type /Page /Parent 2 0 R /Contents 4 0 R /Resources << "
                + _PDF_FONT + b" /XObject << /Form 5 0 R >> >> >>"),
            (4, _pdf_stream(content + b" BT /F1 12 Tf 1 0 0 1 0 0 Tm (one) Tj ET "
                            b"/Form Do BT 1 0 0 1 0 0 Tm (three) Tj ET")),
            (5, _pdf_stream(b"BT 1 0 0 1 0 0 Tm (two) Tj ET 48 Ts", b"/Type /XObject "
                            b"/Subtype /Form /BBox [0 0 100 100] /Matrix [" + matrix + b"]")),
        ])

        assert document_index.extract_text(path, max_file_mb=20) == [("page 1", "one\ntwo\nthree")]

    @pytest.mark.parametrize("font, content, expected", [
        (b"/Font << /F1 << /Type /Font /Subtype /Type3 /FirstChar 97 /Widths [250 250] "
         b"/FontMatrix [.002 0 0 .002 0 0] >> >>",
         b"(a) Tj 1 0 0 1 7.2 0 Tm (b) Tj", "ab"),
        (b"/Font << /F1 << /Type /Font /Subtype /Type0 /Encoding /Identity-H "
         b"/DescendantFonts [<< /W [97 [500] 98 99 500] >>] >> >>",
         b"<00610062> Tj 1 0 0 1 15.6 0 Tm <0063> Tj", "\x00a\x00b \x00c"),
        (b"/Font << /F1 << /Type /Font /Subtype /Type0 /Encoding /Identity-H "
         b"/DescendantFonts [<< /DW 500 >>] >> >>",
         b"<0061> Tj 1 0 0 1 9.6 0 Tm <0062> Tj", "\x00a \x00b"),
        (b"/Font << /F1 << /Type /Font /Subtype /Type0 /Encoding /Identity-V "
         b"/DescendantFonts [<< >>] >> >>",
         b"<0061> Tj 1 0 0 1 15.6 0 Tm <0062> Tj", "\x00a \x00b"),
        (_PDF_WIDTH_FONT,
         b"<01> Tj 1 0 0 1 20 0 Tm (b) Tj", "\x01 b"),
    ], ids=["type3-matrix", "cid-widths", "cid-default", "cid-implicit-default",
            "missing-character-width"])
    def test_font_advances(self, workspace, document_index, font, content, expected):
        """Font dictionaries provide advances in their specified units and code widths."""
        path = workspace / "documents/widths.pdf"
        _write_pdf(path, font=font, content=b"BT /F1 12 Tf " + content + b" ET")

        assert document_index.extract_text(path, max_file_mb=20) == [("page 1", expected)]

    def test_page_tree_order_and_search_locator(self, workspace, document_index):
        """Kids order determines locators, including pages that contain no text."""
        path = workspace / "documents/ordered.pdf"
        _write_pdf_objects(path, [
            (1, b"<< /Type /Catalog /Pages 2 0 R >>"),
            (2, b"<< /Type /Pages /Kids [6 0 R 5 0 R] /Count 3 /MediaBox [0 0 612 792] "
                b"/Resources << " + _PDF_FONT + b" >> >>"),
            (3, b"<< /Type /Page /Parent 6 0 R /Contents [8 0 R 9 0 R] >>"),
            (4, b"<< /Type /Page /Parent 6 0 R >>"),
            (5, b"<< /Type /Page /Parent 2 0 R /Contents 7 0 R >>"),
            (6, b"<< /Type /Pages /Parent 2 0 R /Kids [4 0 R 3 0 R] /Count 2 >>"),
            (7, _pdf_stream(b"BT /F1 12 Tf (last page) Tj ET")),
            (8, _pdf_stream(b"BT /F1 12 Tf (obsolete) Tj ET")),
            (9, _pdf_stream(b"(in order) Tj ET")),
            (8, _pdf_stream(b"BT /F1 12 Tf (narwhal ) Tj")),
            (10, _pdf_stream(b"BT /F1 12 Tf (unreferenced text) Tj ET")),
        ])

        assert document_index.extract_text(path, max_file_mb=20) == [
            ("page 2", "narwhal in order"), ("page 3", "last page"),
        ]
        result = _run_script(workspace, "search", ["narwhal"])
        assert result.returncode == 0, result.stderr
        assert result.stdout == "[documents/ordered.pdf (page 2)]\n  narwhal in order\n"

    def test_nested_forms_use_page_and_form_resources(self, workspace, document_index):
        """Forms expand at Do using their own resources or the page's resources."""
        path = workspace / "documents/forms.pdf"
        form = b"/Type /XObject /Subtype /Form /BBox [0 0 100 100] "
        _write_pdf_objects(path, [
            (1, b"<< /Type /Catalog /Pages 2 0 R >>"),
            (2, b"<< /Type /Pages /Kids [3 0 R 4 0 R] /Count 2 /MediaBox [0 0 612 792] "
                b"/Resources << " + _PDF_FONT + b" /XObject << /Outer 6 0 R /Leaf 9 0 R >> >> >>"),
            (3, b"<< /Type /Page /Parent 2 0 R /Contents 5 0 R >>"),
            (4, b"<< /Type /Page /Parent 2 0 R /Contents 10 0 R "
                b"/Resources << " + _PDF_FONT + b" /XObject << /Outer 11 0 R >> >> >>"),
            (5, _pdf_stream(b"BT /F1 12 Tf (before) Tj ET /Outer Do /Outer Do BT /F1 12 Tf (after) Tj ET")),
            (6, _pdf_stream(b"BT /F1 12 Tf 0 -12 Td (outer) Tj ET /Inner Do", form
                            + b"/Resources << " + _PDF_FONT
                            + b" /XObject << /Inner 7 0 R /Leaf 8 0 R >> >>")),
            (7, _pdf_stream(b"BT /F1 12 Tf 0 -24 Td (inner) Tj ET /Leaf Do", form + b"/Resources null")),
            (8, _pdf_stream(b"BT /F1 12 Tf (wrong scope) Tj ET", form)),
            (9, _pdf_stream(b"BT /F1 12 Tf 0 -36 Td (leaf) Tj ET", form)),
            (10, _pdf_stream(b"/Outer Do")),
            (11, _pdf_stream(b"BT /F1 12 Tf (local) Tj ET", form + b"/Resources << " + _PDF_FONT + b" >>")),
        ])

        assert document_index.extract_text(path, max_file_mb=20) == [
            ("page 1", "before\nouter\ninner\nleaf\nafter"),
            ("page 2", "local"),
        ]

    def test_page_structure_in_object_stream(self, workspace, document_index):
        """Compressed objects supply the catalog, page tree and page dictionaries."""
        path = workspace / "documents/compressed.pdf"
        members = [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R 4 0 R] /Count 2 /MediaBox [0 0 612 792] "
            b"/Resources << " + _PDF_FONT + b" >> >>",
            b"<< /Type /Page /Parent 2 0 R /Contents 5 0 R >>",
            b"<< /Type /Page /Parent 2 0 R >>",
        ]
        header = bytearray()
        contents = bytearray()
        for number, member in enumerate(members, 1):
            header.extend(f"{number} {len(contents)} ".encode())
            contents.extend(member + b"\n")
        payload = bytes(header + contents)
        # PNG Up rows, one byte per row; each byte is relative to the prior row.
        predicted = bytes(v for i, ch in enumerate(payload)
                          for v in (2, (ch - (payload[i - 1] if i else 0)) % 256))
        packed = base64.a85encode(zlib.compress(predicted).hex().encode() + b">") + b"~>"
        entries = (
            f"/Type /ObjStm /N 4 /First {len(header)} ".encode()
            + b"/Filter [/ASCII85Decode /ASCIIHexDecode /FlateDecode] "
            b"/DecodeParms [null null << /Predictor 12 /Columns 1 >>]"
        )
        _write_pdf_objects(path, [
            (3, b"<< /Type /Page /Parent 2 0 R /Contents 6 0 R >>"),
            (5, _pdf_stream(b"BT /F1 12 Tf (compressed structure) Tj ET")),
            (6, _pdf_stream(b"BT /F1 12 Tf (obsolete page) Tj ET")),
            (10, _pdf_stream(packed, entries)),
        ], compressed={number: (10, number - 1) for number in range(1, 5)})

        assert document_index.extract_text(path, max_file_mb=20) == [("page 1", "compressed structure")]

    def test_literal_and_hex_strings(self, workspace, document_index):
        """Text-showing operators decode PDF string syntax and join TJ strings exactly."""
        path = workspace / "documents/strings.pdf"
        stream = (
            b"BT /F1 12 Tf 12 TL (a\\t(b (c) \\(d\\)) \\101\\040caf\\351 con\\\r\ntinued \\\\) Tj "
            b"[<20> (he) -20 <78> <2>] TJ (single) ' 0 0 <646f75626c65> \" "
            b"<205c6e> Tj ( endstream) Tj ET"
        )
        _write_pdf_objects(path, [
            (1, b"<< /Type /Catalog /Pages 2 0 R >>"),
            (2, b"<< /Type /Pages /Kids [3 0 R] /Count 1 /MediaBox [0 0 612 792] "
                b"/Resources << " + _PDF_FONT + b" >> >>"),
            (3, b"<< /Type /Page /Parent 2 0 R /Contents 4 0 R >>"),
            (4, b"<< /Length 5 0 R >>\nstream\n" + stream + b"\nendstream"),
            (5, str(len(stream)).encode()),
        ])

        assert document_index.extract_text(path, max_file_mb=20) == [
            ("page 1", "a (b (c) (d)) A café continued \\ hex \nsingle\ndouble \\n endstream"),
        ]

    def test_text_positioning_keeps_lines_separate(self, workspace, document_index):
        """Positioning and text-object boundaries prevent adjacent words from merging."""
        path = workspace / "documents/lines.pdf"
        _write_pdf_objects(path, [
            (1, b"<< /Type /Catalog /Pages 2 0 R >>"),
            (2, b"<< /Type /Pages /Kids [3 0 R] /Count 1 /MediaBox [0 0 612 792] "
                b"/Resources << " + _PDF_FONT + b" >> >>"),
            (3, b"<< /Type /Page /Parent 2 0 R /Contents 4 0 R >>"),
            (4, _pdf_stream(
                b"BT /F1 12 Tf (first) Tj 0 -12 Td (second) Tj 0 -12 TD (third) Tj "
                b"1 0 0 1 0 0 Tm (fourth) Tj T* (fifth) Tj ET BT /F1 12 Tf (sixth) Tj ET",
            )),
        ])

        assert document_index.extract_text(path, max_file_mb=20) == [
            ("page 1", "first\nsecond\nthird\nfourth\nfifth\nsixth"),
        ]

    def test_wrong_cross_reference_table_is_ignored(self, workspace, document_index):
        """Object scanning recovers pages despite incorrect cross-reference offsets."""
        path = workspace / "documents/wrong-xref.pdf"
        _write_pdf(path)
        body = path.read_bytes()
        prefix, table = body.split(b"xref\n", 1)
        lines = table.splitlines(keepends=True)
        for i in range(2, 6):
            lines[i] = b"0000000001 00000 n \n"
        path.write_bytes(prefix + b"xref\n" + b"".join(lines))

        assert document_index.extract_text(path, max_file_mb=20) == [
            ("page 1", "the kraken awakens in the harbour"),
        ]

    def test_no_page_list_is_reported_and_never_searched(self, workspace, document_index):
        """Unattached text streams cannot become searchable document text."""
        path = workspace / "documents/no-pages.pdf"
        _write_pdf_objects(path, [(1, _pdf_stream(b"BT (unattached) Tj ET"))])

        with pytest.raises(ValueError, match="^no pages found$"):
            document_index.extract_text(path, max_file_mb=20)
        result = _run_script(workspace, "index")
        assert result.returncode == 0, result.stderr
        assert "documents/no-pages.pdf: ValueError: no pages found\n" in result.stdout
        result = _run_script(workspace, "search", ["unattached"])
        assert result.returncode == 0, result.stderr
        assert result.stdout.startswith("No matches.\n")

    def test_encrypted_pdf_is_reported(self, workspace, document_index):
        """An encryption dictionary is an explicit unreadable-file reason."""
        path = workspace / "documents/encrypted.pdf"
        _write_pdf_objects(path, [
            (1, b"<< /Type /Catalog /Pages 2 0 R >>"),
            (2, b"<< /Type /Pages /Kids [3 0 R] /Count 1 /MediaBox [0 0 612 792] >>"),
            (3, b"<< /Type /Page /Parent 2 0 R /Contents 4 0 R >>"),
            (4, _pdf_stream(b"BT (ciphertext) Tj ET")),
            (5, b"<< /Filter /Standard /V 1 /R 2 /O <00> /U <00> /P -4 >>"),
        ], trailer=b"/Encrypt 5 0 R ")

        with pytest.raises(ValueError, match="^encrypted PDF$"):
            document_index.extract_text(path, max_file_mb=20)
        result = _run_script(workspace, "index")
        assert result.returncode == 0, result.stderr
        assert "documents/encrypted.pdf: ValueError: encrypted PDF\n" in result.stdout

    def test_unsupported_content_filter_is_reported(self, workspace, document_index):
        """Unreadable content names the unsupported filter instead of indexing raw bytes."""
        path = workspace / "documents/unsupported.pdf"
        _write_pdf_objects(path, [
            (1, b"<< /Type /Catalog /Pages 2 0 R >>"),
            (2, b"<< /Type /Pages /Kids [3 0 R] /Count 1 /MediaBox [0 0 612 792] >>"),
            (3, b"<< /Type /Page /Parent 2 0 R /Contents 4 0 R >>"),
            (4, _pdf_stream(b"\x80", b"/Filter /RunLengthDecode")),
        ])

        with pytest.raises(ValueError, match="RunLengthDecode"):
            document_index.extract_text(path, max_file_mb=20)
        result = _run_script(workspace, "index")
        assert result.returncode == 0, result.stderr
        assert "documents/unsupported.pdf: ValueError: unsupported PDF filter: RunLengthDecode\n" in result.stdout


class TestSearchRefresh:
    def test_upload_found_without_index_action(self, workspace):
        inbox = workspace / "shared" / "inbox"
        inbox.mkdir(parents=True)
        (inbox / "report.txt").write_text("quarterly revenue increased")

        result = _run_script(workspace, "search", ["revenue"])

        assert result.returncode == 0, result.stderr
        assert result.stdout == "[shared/inbox/report.txt]\n  quarterly revenue increased\n"
        assert result.stderr == ""

    def test_same_filename_has_distinct_workspace_paths(self, workspace):
        (workspace / "shared").mkdir()
        for directory in ("documents", "shared"):
            (workspace / directory / "report.txt").write_text("quarterly revenue")

        result = _run_script(workspace, "search", ["revenue"])

        assert result.returncode == 0, result.stderr
        assert result.stdout.count("[documents/report.txt]") == 1
        assert result.stdout.count("[shared/report.txt]") == 1
        assert result.stdout.count("  quarterly revenue\n") == 2

    def test_search_reflects_changed_and_deleted_files(self, workspace):
        doc = workspace / "shared" / "inbox" / "report.txt"
        doc.parent.mkdir(parents=True, exist_ok=True)
        doc.write_text("revenue increased")
        result = _run_script(workspace, "search", ["increased"])
        assert result.returncode == 0, result.stderr
        assert "[shared/inbox/report.txt]" in result.stdout

        doc.write_text("revenue declined")
        result = _run_script(workspace, "search", ["declined"])
        assert result.returncode == 0, result.stderr
        assert result.stdout == "[shared/inbox/report.txt]\n  revenue declined\n"
        result = _run_script(workspace, "search", ["increased"])
        assert result.returncode == 0, result.stderr
        assert result.stdout == "No matches.\n"

        doc.unlink()
        result = _run_script(workspace, "search", ["declined"])
        assert result.returncode == 0, result.stderr
        assert result.stdout == "No matches.\n"

    def test_missing_folders_are_not_errors(self, workspace):
        (workspace / "documents").rmdir()
        result = _run_script(workspace, "search", ["anything"])
        assert result.returncode == 0, result.stderr
        assert result.stderr == ""
        assert result.stdout == "No matches.\n"
        assert (workspace / "documents").is_dir()

    def test_document_relative_index_rebuilt_with_workspace_paths(self, workspace):
        """An index with document-relative names becomes one entry per workspace path."""
        names = ("report.txt", "nested/notes.txt", "documents/report.txt")
        content = "projector budget"
        for name in names:
            doc = workspace / "documents" / name
            doc.parent.mkdir(parents=True, exist_ok=True)
            doc.write_text(content)

        db_path = workspace / "skills-data/document-search/index.sqlite"
        db_path.parent.mkdir(parents=True)
        with sqlite3.connect(db_path) as conn:
            conn.executescript("""
                PRAGMA user_version=1;
                CREATE TABLE files (
                    source_file TEXT PRIMARY KEY,
                    content_hash TEXT NOT NULL,
                    indexed_at REAL NOT NULL
                );
                CREATE TABLE chunks (
                    chunk_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_file TEXT NOT NULL,
                    locator TEXT NOT NULL,
                    content TEXT NOT NULL
                );
                CREATE VIRTUAL TABLE chunks_fts USING fts5(
                    content, locator, source_file,
                    content='chunks', content_rowid='chunk_id'
                );
                CREATE TRIGGER chunks_ai AFTER INSERT ON chunks BEGIN
                    INSERT INTO chunks_fts(rowid, content, locator, source_file)
                    VALUES (new.chunk_id, new.content, new.locator, new.source_file);
                END;
                CREATE TRIGGER chunks_ad AFTER DELETE ON chunks BEGIN
                    INSERT INTO chunks_fts(chunks_fts, rowid, content, locator, source_file)
                    VALUES ('delete', old.chunk_id, old.content, old.locator, old.source_file);
                END;
            """)
            for name in names:
                conn.execute(
                    "INSERT INTO files VALUES (?, ?, 0)",
                    (name, hashlib.sha256(content.encode()).hexdigest()[:16]),
                )
                conn.execute(
                    "INSERT INTO chunks (source_file, locator, content) VALUES (?, '', ?)",
                    (name, content),
                )

        result = _run_script(workspace, "search", ["projector"])
        assert result.returncode == 0, result.stderr
        expected = sorted((f"documents/{name}",) for name in names)
        with sqlite3.connect(db_path) as conn:
            for table in ("files", "chunks"):
                assert conn.execute(
                    f"SELECT source_file FROM {table} ORDER BY source_file",
                ).fetchall() == expected
        for (name,) in expected:
            assert result.stdout.count(f"[{name}]") == 1
        assert "[report.txt]" not in result.stdout
        assert "[nested/notes.txt]" not in result.stdout


class TestIncompleteReads:
    def test_broken_worksheet_marks_workbook_unreadable(self, workspace: Path) -> None:
        """A malformed worksheet makes the whole workbook unreadable and names the sheet."""
        namespace = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
        relationships = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
        with zipfile.ZipFile(workspace / "documents/broken.xlsx", "w") as zf:
            zf.writestr("xl/workbook.xml", (
                f'<workbook xmlns="{namespace}" xmlns:r="{relationships}"><sheets>'
                '<sheet name="Budget" sheetId="1" r:id="rId1"/>'
                '<sheet name="Forecast" sheetId="2" r:id="rId2"/>'
                '</sheets></workbook>'
            ))
            zf.writestr("xl/_rels/workbook.xml.rels", (
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                f'<Relationship Id="rId1" Type="{relationships}/worksheet" '
                'Target="worksheets/sheet1.xml"/>'
                f'<Relationship Id="rId2" Type="{relationships}/worksheet" '
                'Target="worksheets/sheet2.xml"/></Relationships>'
            ))
            zf.writestr("xl/worksheets/sheet1.xml", (
                f'<worksheet xmlns="{namespace}"><sheetData><row r="1">'
                '<c r="A1" t="inlineStr"><is><t>projector</t></is></c>'
                '</row></sheetData></worksheet>'
            ))
            zf.writestr("xl/worksheets/sheet2.xml", "<broken")

        result = _run_script(workspace, "index")
        assert result.returncode == 0, result.stderr
        reason = "documents/broken.xlsx: ValueError: worksheet 'Forecast':"
        assert reason in result.stdout
        result = _run_script(workspace, "search", ["projector"])
        assert result.returncode == 0, result.stderr
        assert result.stdout == (
            "No matches.\n1 file(s) could not be read in full; run index to list them.\n"
        )

    def test_unopenable_file_does_not_block_search(self, workspace: Path) -> None:
        """An unopenable file is reported and leaves other files searchable."""
        blocked = workspace / "documents/blocked.txt"
        blocked.write_text("hidden text")
        (workspace / "documents/ok.txt").write_text("narwhal")
        blocked.chmod(0o000)
        try:
            result = _run_script(workspace, "search", ["narwhal"])
            assert result.returncode == 0, result.stderr
            assert result.stdout == (
                "[documents/ok.txt]\n  narwhal\n"
                "1 file(s) could not be read in full; run index to list them.\n"
            )
            result = _run_script(workspace, "index")
            assert result.returncode == 0, result.stderr
            reason = "documents/blocked.txt: PermissionError:"
            assert reason in result.stdout
        finally:
            blocked.chmod(0o600)

    def test_unchanged_failure_is_not_extracted_again(self, workspace, document_index, capsys):
        """An extraction failure and its hash survive the next indexing run."""
        doc = workspace / "documents/unreadable.txt"
        doc.write_text("unreadable content")
        with patch.object(document_index, "extract_text", side_effect=ValueError("cannot read")) as extract:
            document_index.index_documents()
            document_index.index_documents()
        assert extract.call_count == 1
        with sqlite3.connect(document_index.DB_PATH) as conn:
            assert conn.execute(
                "SELECT content_hash, reason FROM files",
            ).fetchone() == (
                hashlib.sha256(doc.read_bytes()).hexdigest()[:16], "ValueError: cannot read",
            )
        output = capsys.readouterr()
        assert output.out.count("documents/unreadable.txt: ValueError: cannot read\n") == 2
        assert output.err == ""

    def test_replaced_failure_is_found_by_search(self, workspace):
        """Readable replacement content is found at a previously failed path."""
        doc = workspace / "documents/budget.xlsx"
        doc.write_bytes(b"not a zip archive")
        result = _run_script(workspace, "index")
        assert result.returncode == 0, result.stderr
        assert "documents/budget.xlsx: BadZipFile: File is not a zip file\n" in result.stdout

        _write_xlsx(doc)
        result = _run_script(workspace, "search", ["projector"])
        assert result.returncode == 0, result.stderr
        assert "[documents/budget.xlsx (Budget rows" in result.stdout
        assert "could not be read" not in result.stdout
        assert result.stderr == ""

    def test_size_refusal_recovers_after_replacement_or_limit_increase(
        self, workspace, document_index, capsys,
    ):
        """Oversized files are never read and become searchable once they fit."""
        replaced = workspace / "documents/replaced.txt"
        raised = workspace / "documents/raised.txt"
        replaced.write_text("oversized".ljust(24 * 1024 * 1024))
        raised.write_text("recoverable".ljust(24 * 1024 * 1024))
        _write_settings(workspace, max_file_mb=20, max_text_mb=25)
        with (
            patch.object(document_index, "_file_hash") as hash_file,
            patch.object(document_index, "extract_text") as extract,
        ):
            document_index.index_documents()
            document_index.index_documents()
        hash_file.assert_not_called()
        extract.assert_not_called()
        output = capsys.readouterr()
        for name in ("raised", "replaced"):
            assert output.out.count(
                f"documents/{name}.txt: file is 24.0 MB, over the 20 MB limit\n",
            ) == 2
        assert output.err == ""

        replaced.write_text("smaller replacement")
        result = _run_script(workspace, "search", ["smaller"])
        assert result.returncode == 0, result.stderr
        assert "[documents/replaced.txt]" in result.stdout
        assert result.stderr == ""

        _write_settings(workspace, max_file_mb=25, max_text_mb=25)
        result = _run_script(workspace, "search", ["recoverable"])
        assert result.returncode == 0, result.stderr
        assert "[documents/raised.txt]" in result.stdout
        assert "could not be read" not in result.stdout
        assert result.stderr == ""

    def test_interrupted_read_waits_for_content_change(self, workspace, document_index, capsys):
        """An interrupted extraction is committed and not retried until its hash changes."""
        doc = workspace / "documents/interrupted.txt"
        doc.write_text("first content")

        def interrupt(
            path: Path, *, max_file_mb: float, page_counts: None, reasons: list[str],
        ) -> list[tuple[str, str]]:
            with sqlite3.connect(document_index.DB_PATH) as conn:
                assert conn.execute("SELECT content_hash, reason FROM files").fetchone() == (
                    hashlib.sha256(path.read_bytes()).hexdigest()[:16], "reading did not finish",
                )
            raise SystemExit("interrupted")

        with patch.object(document_index, "extract_text", side_effect=interrupt):
            with pytest.raises(SystemExit, match="interrupted"):
                document_index.index_documents()

        with patch.object(document_index, "extract_text", wraps=document_index.extract_text) as extract:
            document_index.index_documents()
            output = capsys.readouterr()
            assert "documents/interrupted.txt: reading did not finish\n" in output.out
            assert output.err == ""
            document_index.index_documents()
            extract.assert_not_called()

            doc.write_text("fresh content")
            document_index.index_documents()
            assert extract.call_count == 1
        result = _run_script(workspace, "search", ["fresh"])
        assert result.returncode == 0, result.stderr
        assert result.stdout == "[documents/interrupted.txt]\n  fresh content\n"
        assert result.stderr == ""

    def test_text_budget_applies_across_segments(self, workspace):
        """Only the file's first budget of UTF-8 text is searchable across all segments."""
        first_segment = "word\nbeforelimit\n" + "\n".join(["é" * 22_000] * 49)
        doc = workspace / "documents/long.csv"
        doc.write_text(first_segment + "\n" + "afterlimit\n" * 50, encoding="utf-8")
        budget = 2 * 1024 * 1024
        _write_settings(workspace, max_text_mb=2)
        result = _run_script(workspace, "search", ["beforelimit"])
        assert result.returncode == 0, result.stderr
        assert "[documents/long.csv (rows 2-51 part 1)]" in result.stdout
        assert result.stderr == ""
        result = _run_script(workspace, "search", ["afterlimit"])
        assert result.returncode == 0, result.stderr
        assert result.stdout == (
            "No matches.\n1 file(s) could not be read in full; run index to list them.\n"
        )
        assert result.stderr == ""
        with sqlite3.connect(workspace / "skills-data/document-search/index.sqlite") as conn:
            contents = conn.execute("SELECT content FROM chunks").fetchall()
        assert sum(len(text.encode("utf-8")) for (text,) in contents) <= budget
        result = _run_script(workspace, "index")
        assert result.returncode == 0, result.stderr
        reason = "documents/long.csv: only the first 2 MB of text is indexed\n"
        assert reason in result.stdout
        assert result.stderr == ""

        _write_settings(workspace, max_text_mb=4)
        result = _run_script(workspace, "index")
        assert reason in result.stdout
        doc.write_text(doc.read_text(encoding="utf-8") + "changed\n", encoding="utf-8")
        result = _run_script(workspace, "search", ["afterlimit"])
        assert result.returncode == 0, result.stderr
        assert "[documents/long.csv (rows 52-101)]" in result.stdout
        assert "could not be read" not in result.stdout
        assert result.stderr == ""

    def test_search_counts_incomplete_files_and_index_lists_reasons(self, workspace):
        """Search reports one count after its answer; index lists at most 50 reasons."""
        (workspace / "documents/good.txt").write_text("searchable content")
        for i in range(52):
            (workspace / f"documents/bad{i:02}.xlsx").write_bytes(b"not a zip archive")

        result = _run_script(workspace, "search", ["searchable"])
        assert result.returncode == 0, result.stderr
        count_line = "52 file(s) could not be read in full; run index to list them.\n"
        assert result.stdout == "[documents/good.txt]\n  searchable content\n" + count_line
        assert result.stderr == ""
        result = _run_script(workspace, "search", ["missing"])
        assert result.returncode == 0, result.stderr
        assert result.stdout == "No matches.\n" + count_line
        assert result.stderr == ""

        result = _run_script(workspace, "index")
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines()[1:] == [
            f"documents/bad{i:02}.xlsx: BadZipFile: File is not a zip file" for i in range(50)
        ] + ["and 2 more"]
        assert result.stderr == ""
