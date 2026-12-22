"""Read PDF text page by page in page-tree and content-operator order.

Scans objects without using cross-reference tables, expands object streams
and form XObjects, and decodes Flate (including PNG predictors), ASCII85 and
ASCIIHex streams. Character codes use ToUnicode maps, then simple-font named
encodings and Differences with Annex D glyph names, then Latin-1. Ligatures
U+FB00 through U+FB06 expand to letters. Font programs and OCR are not read.
Glyphs start a line when their vertical positions differ by more than half
the larger font height. Untagged PDFs gain spaces for rightward gaps over
0.15 of the scaled font size, using known advances or explicit TJ gaps.
On the same line, Td, TD, Tm or a new text object (BT) also adds a space
when the previous character has no known width. Existing spaces are kept
without doubling. Tagged PDFs keep only their own space characters.
Raises ValueError("encrypted PDF") or ValueError("no pages found"), and
ValueError for unsupported filters (naming the filter) or malformed data.
Except for resource-limit errors, a ValueError from a font's ToUnicode map
or encoding Differences is caught and that font falls back to other decoding.
An unsupported filter in a ToUnicode map is recorded as a reason.
"""
from __future__ import annotations

import base64
import re
import zlib
from dataclasses import dataclass, field, replace
from math import hypot, isfinite
from pathlib import Path
from time import monotonic

from pdf_glyphs import GLYPHS

_SPACE = b"\x00\t\n\f\r "
_SKIP = re.compile(rb"(?:[\x00\t\n\f\r ]|%[^\r\n]*)*")
_WORD = re.compile(rb"[^\x00\t\n\f\r ()<>\[\]{}/%]+")
_NUMBER = re.compile(rb"[+-]?(?:\d+\.?\d*|\.\d+)\Z")
_REFERENCE = re.compile(rb"(\d+)[\x00\t\n\f\r ]+R\b")
_OBJECT = re.compile(rb"\b(?:(\d+)\s+(\d+)\s+obj\b|trailer\b)")
_OBJECT_TOKEN = re.compile(rb"%[^\r\n]*|" + _WORD.pattern + rb"|[()<>\[\]{}/]")
_INTEGER_OBJECT = re.compile(rb"(\d+) \d+ obj ([+-]?\d+) endobj")
_STREAM_END = re.compile(rb"\r?\nendstream\b|\rendstream\b")
_ESCAPES = {ord(k): ord(v) for k, v in zip("nrtbf", "\n\r\t\b\f")}
_LIGATURES = str.maketrans({
    0xFB00: "ff", 0xFB01: "fi", 0xFB02: "fl", 0xFB03: "ffi",
    0xFB04: "ffl", 0xFB05: "st", 0xFB06: "st",
})
_ALL_CODES = bytes(range(256))
# The added entries are where ISO 32000-1 Annex D differs from the codec.
_ENCODINGS = {
    "WinAnsiEncoding": dict(enumerate(_ALL_CODES.decode("cp1252", "replace")))
    | dict.fromkeys((0x7F, 0x81, 0x8D, 0x8F, 0x90, 0x9D), "•") | {0xA0: " ", 0xAD: "-"},
    "MacRomanEncoding": dict(enumerate(_ALL_CODES.decode("mac_roman"))) | {0xCA: " ", 0xDB: "¤"},
}


class PdfLimitError(ValueError):
    """The PDF exceeded a per-file resource limit."""


@dataclass
class _Budget:
    limit: int
    remaining: int = field(init=False)
    deadline: float = field(default_factory=lambda: monotonic() + 60)
    objects: int = 0

    def __post_init__(self) -> None:
        self.remaining = self.limit

    def check(self) -> None:
        if monotonic() > self.deadline:
            raise PdfLimitError("PDF read exceeded 60 seconds")

    def consume(self, size: int) -> None:
        self.check()
        if size > self.remaining:
            raise PdfLimitError(f"PDF unpacks to more than {self.limit / (1024 * 1024):g} MB")
        self.remaining -= size

    def add_object(self) -> None:
        self.check()
        self.objects += 1
        if self.objects > 100_000:
            raise PdfLimitError("PDF contains more than 100,000 objects")


@dataclass(frozen=True)
class _Name:
    value: str


@dataclass(frozen=True)
class _Reference:
    number: int


@dataclass
class _Stream:
    attributes: dict[str, _Value]
    data: bytes


type _Value = (
    None | bool | int | float | str | bytes | _Name | _Reference
    | list[_Value] | dict[str, _Value] | _Stream
)


def _hex_bytes(data: bytes) -> bytes:
    digits = data.translate(None, _SPACE)
    if len(digits) % 2:
        digits += b"0"
    return bytes.fromhex(digits.decode("ascii"))


class _Parser:
    def __init__(self, data: bytes, position: int = 0, budget: _Budget | None = None) -> None:
        self.data = data
        self.position = position
        self.budget = budget

    def skip(self) -> None:
        self.position = _SKIP.match(self.data, self.position).end()

    def read(self) -> _Value:
        if self.budget is not None:
            self.budget.check()
        self.skip()
        start = self.position
        if start >= len(self.data):
            raise ValueError("unexpected end of PDF")
        self.position += 1
        ch = self.data[start:start + 1]
        if ch == b"(":
            return self._literal()
        if self.data.startswith(b"<<", start):
            self.position += 1
            result: dict[str, _Value] = {}
            while True:
                self.skip()
                if self.data.startswith(b">>", self.position):
                    self.position += 2
                    return result
                key = self.read()
                if not isinstance(key, _Name):
                    raise ValueError("invalid PDF dictionary key")
                result[key.value] = self.read()
        if ch == b"<":
            end = self.data.find(b">", self.position)
            if end < 0:
                raise ValueError("unterminated PDF hex string")
            self.position = end + 1
            return _hex_bytes(self.data[start + 1:end])
        if ch == b"[":
            items: list[_Value] = []
            while True:
                self.skip()
                if self.data[self.position:self.position + 1] == b"]":
                    self.position += 1
                    return items
                items.append(self.read())
        if ch == b"/":
            match = _WORD.match(self.data, self.position)
            raw = match.group() if match else b""
            self.position += len(raw)
            raw = re.sub(rb"#([0-9a-fA-F]{2})", lambda m: bytes([int(m[1], 16)]), raw)
            return _Name(raw.decode("latin-1"))
        match = _WORD.match(self.data, start)
        if match is None:
            raise ValueError("invalid PDF token")
        raw = match.group()
        self.position = match.end()
        if _NUMBER.fullmatch(raw):
            if b"." in raw:
                return float(raw)
            number = int(raw)
            end = self.position
            self.skip()
            reference = _REFERENCE.match(self.data, self.position)
            if number >= 0 and reference:
                self.position = reference.end()
                return _Reference(number)
            self.position = end
            return number
        return {b"null": None, b"true": True, b"false": False}.get(raw, raw.decode("latin-1"))

    def _literal(self) -> bytes:
        out = bytearray()
        depth = 1
        checkpoint = self.position + 4096
        while self.position < len(self.data):
            if self.budget is not None and self.position >= checkpoint:
                self.budget.check()
                checkpoint = self.position + 4096
            ch = self.data[self.position]
            self.position += 1
            if ch == 92:
                if self.position == len(self.data):
                    break
                ch = self.data[self.position]
                self.position += 1
                if ch in (10, 13):
                    if ch == 13 and self.data[self.position:self.position + 1] == b"\n":
                        self.position += 1
                    continue
                if 48 <= ch <= 55:
                    digits = bytes([ch])
                    while len(digits) < 3 and self.data[self.position:self.position + 1] in (
                        b"0", b"1", b"2", b"3", b"4", b"5", b"6", b"7",
                    ):
                        digits += self.data[self.position:self.position + 1]
                        self.position += 1
                    out.append(int(digits, 8) % 256)
                    continue
                out.append(_ESCAPES.get(ch, ch))
                continue
            if ch == 40:
                depth += 1
            elif ch == 41:
                depth -= 1
                if depth == 0:
                    return bytes(out)
            elif ch == 13:
                if self.data[self.position:self.position + 1] == b"\n":
                    self.position += 1
                ch = 10
            out.append(ch)
        raise ValueError("unterminated PDF literal string")


def _unpredict(data: bytes, params: dict[str, _Value], budget: _Budget) -> bytes:
    predictor = params.get("Predictor", 1)
    if predictor == 1:
        return data
    colors = params.get("Colors", 1)
    bits = params.get("BitsPerComponent", 8)
    columns = params.get("Columns", 1)
    if not all(isinstance(n, int) and n > 0 for n in (colors, bits, columns)):
        raise ValueError("invalid PDF predictor parameters")
    if bits not in (1, 2, 4, 8, 16):
        raise ValueError("invalid PDF predictor sample size")
    samples = colors * columns
    row_bytes = (samples * bits + 7) // 8
    out = bytearray()
    if predictor not in range(10, 16):
        raise ValueError(f"unsupported PDF predictor: {predictor}")
    if len(data) % (row_bytes + 1):
        raise ValueError("incomplete PNG predictor row")
    stride = (colors * bits + 7) // 8
    budget.consume(row_bytes)
    previous = bytearray(row_bytes)
    for start in range(0, len(data), row_bytes + 1):
        budget.check()
        mode = data[start]
        if mode > 4:
            raise ValueError(f"invalid PNG predictor: {mode}")
        row = bytearray(data[start + 1:start + 1 + row_bytes])
        for i in range(row_bytes):
            if i % 4096 == 0:
                budget.check()
            left = row[i - stride] if i >= stride else 0
            up = previous[i]
            corner = previous[i - stride] if i >= stride else 0
            if mode == 1:
                row[i] = (row[i] + left) % 256
            elif mode == 2:
                row[i] = (row[i] + up) % 256
            elif mode == 3:
                row[i] = (row[i] + (left + up) // 2) % 256
            elif mode == 4:
                p = left + up - corner
                nearest = min((left, up, corner), key=lambda n: abs(p - n))
                row[i] = (row[i] + nearest) % 256
        out.extend(row)
        previous = row
    return bytes(out)


@dataclass
class _Indirect:
    value: _Value
    offset: int


@dataclass
class _Page:
    attributes: dict[str, _Value]
    resources: dict[str, _Value]


@dataclass
class _UnicodeRange:
    first: bytes
    last: int
    destination: bytes | list[str]


@dataclass
class _CMap:
    chars: dict[bytes, str] = field(default_factory=dict)
    ranges: list[_UnicodeRange] = field(default_factory=list)

    def decode(self, raw: bytes) -> str | None:
        if raw in self.chars:
            return self.chars[raw]
        code = int.from_bytes(raw, "big")
        for entry in self.ranges:
            first = int.from_bytes(entry.first, "big")
            if len(raw) != len(entry.first) or not first <= code <= entry.last:
                continue
            offset = code - first
            if isinstance(entry.destination, list):
                return entry.destination[offset]
            # ISO 32000-1 9.10.3 defines no carry beyond the final byte.
            last_byte = entry.destination[-1] + offset
            if last_byte <= 255:
                return (entry.destination[:-1] + bytes([last_byte])).decode("utf-16-be")
        return None


def _read_cmap(data: bytes, budget: _Budget | None = None) -> _CMap:
    parser = _Parser(data, budget=budget)
    cmap = _CMap()
    previous: _Value = None
    while True:
        parser.skip()
        if parser.position == len(data):
            return cmap
        token = parser.read()
        if token in ("beginbfchar", "beginbfrange"):
            if type(previous) is not int or previous < 0:
                raise ValueError("invalid PDF CMap count")
            for _ in range(previous):
                first = parser.read()
                last = parser.read() if token == "beginbfrange" else first
                destination = parser.read()
                if (not isinstance(first, bytes) or not first or not isinstance(last, bytes)
                        or len(first) != len(last) or last < first):
                    raise ValueError("invalid PDF CMap source")
                if token == "beginbfchar":
                    if not isinstance(destination, bytes):
                        raise ValueError("invalid PDF CMap destination")
                    cmap.chars[first] = destination.decode("utf-16-be")
                    continue
                end = int.from_bytes(last, "big")
                if isinstance(destination, list):
                    if (len(destination) != end - int.from_bytes(first, "big") + 1
                            or not all(isinstance(item, bytes) for item in destination)):
                        raise ValueError("invalid PDF CMap destination array")
                    destination = [item.decode("utf-16-be") for item in destination]
                elif not isinstance(destination, bytes) or not destination or len(destination) % 2:
                    raise ValueError("invalid PDF CMap destination")
                else:
                    destination.decode("utf-16-be")
                cmap.ranges.append(_UnicodeRange(first, end, destination))
            if parser.read() != token.replace("begin", "end", 1):
                raise ValueError("invalid PDF CMap end")
        previous = token


@dataclass
class _Font:
    code_bytes: int = 1
    widths: dict[int, float] = field(default_factory=dict)
    ranges: list[tuple[int, int, float]] = field(default_factory=list)
    default: float | None = None
    unicode: _CMap = field(default_factory=_CMap)
    encoding: dict[int, str] = field(default_factory=dict)

    def decode(self, raw: bytes) -> str:
        value = self.unicode.decode(raw)
        if value is None:
            value = self.encoding.get(int.from_bytes(raw, "big"))
        if value is None:
            value = raw.decode("latin-1")
        return value.translate(_LIGATURES)

    def width(self, code: int) -> float | None:
        if code in self.widths:
            return self.widths[code]
        for first, last, width in self.ranges:
            if first <= code <= last:
                return width
        return self.default


def _numbers(values: list[_Value], count: int) -> tuple[float, ...]:
    if len(values) != count or not all(
        type(value) in (int, float) and isfinite(value) for value in values
    ):
        raise ValueError("invalid PDF numeric operands")
    return tuple(float(value) for value in values)


@dataclass(frozen=True)
class _Matrix:
    a: float = 1
    b: float = 0
    c: float = 0
    d: float = 1
    e: float = 0
    f: float = 0

    def concat(self, other: _Matrix) -> _Matrix:
        return _Matrix(
            self.a * other.a + self.b * other.c,
            self.a * other.b + self.b * other.d,
            self.c * other.a + self.d * other.c,
            self.c * other.b + self.d * other.d,
            self.e * other.a + self.f * other.c + other.e,
            self.e * other.b + self.f * other.d + other.f,
        )

    def translate(self, x: float, y: float) -> _Matrix:
        return replace(self, e=self.e + x * self.a + y * self.c,
                       f=self.f + x * self.b + y * self.d)


@dataclass
class _Graphics:
    ctm: _Matrix = field(default_factory=_Matrix)
    font: _Font = field(default_factory=_Font)
    size: float = 0
    char_space: float = 0
    word_space: float = 0
    scale: float = 1
    leading: float = 0
    rise: float = 0


@dataclass
class _Glyph:
    y: float
    height: float
    end_x: float | None


@dataclass
class _Text:
    tagged: bool = False
    budget: _Budget | None = None
    pieces: list[str] = field(default_factory=list)
    matrix: _Matrix = field(default_factory=_Matrix)
    line_matrix: _Matrix = field(default_factory=_Matrix)
    previous: _Glyph | None = None
    gap: float = 0
    moved: bool = False

    def move_line(self, x: float, y: float) -> None:
        self.line_matrix = self.line_matrix.translate(x, y)
        self.matrix = self.line_matrix
        self.gap = 0

    def show(self, data: bytes, state: _Graphics) -> None:
        for start in range(0, len(data), state.font.code_bytes):
            if self.budget is not None and start % 1024 == 0:
                self.budget.check()
            raw = data[start:start + state.font.code_bytes]
            code = int.from_bytes(raw, "big")
            width = state.font.width(code)
            advance = ((width or 0) * state.size + state.char_space
                       + (state.word_space if raw == b" " else 0)) * state.scale
            page = self.matrix.concat(state.ctm)
            x, y = page.e + state.rise * page.c, page.f + state.rise * page.d
            height = abs(state.size) * hypot(page.c, page.d)
            font_size = abs(state.size * state.scale) * hypot(page.a, page.b)
            value = state.font.decode(raw)
            previous = self.previous
            if previous is not None:
                gap = x - previous.end_x if previous.end_x is not None else self.gap
                if abs(y - previous.y) > 0.5 * max(height, previous.height):
                    self.pieces.append("\n")
                elif (not self.tagged
                      and (gap > 0.15 * font_size or (previous.end_x is None and self.moved))
                      and not self.pieces[-1].endswith(" ") and not value.startswith(" ")):
                    self.pieces.append(" ")
            self.pieces.append(value)
            self.previous = _Glyph(y, height, x + advance * page.a if width is not None else None)
            self.matrix = self.matrix.translate(advance, 0)
            self.gap = 0
            self.moved = False


class _Reader:
    def __init__(self, data: bytes, budget: _Budget) -> None:
        self.budget = budget
        self.objects: dict[int, _Indirect] = {}
        self.trailers: list[dict[str, _Value]] = []
        self.fonts: dict[int, _Font] = {}
        self.reasons: list[str] = []
        self.tagged = False
        self._scan(data)
        if any("Encrypt" in trailer for trailer in self.trailers):
            raise ValueError("encrypted PDF")
        for obj in sorted(list(self.objects.values()), key=lambda obj: obj.offset):
            stream = obj.value
            if isinstance(stream, _Stream) and stream.attributes.get("Type") == _Name("ObjStm"):
                self._expand_objects(stream, obj.offset)

    def resolve(self, value: _Value) -> _Value:
        self.budget.check()
        seen: set[int] = set()
        while isinstance(value, _Reference):
            self.budget.check()
            if value.number in seen:
                raise ValueError("cyclic PDF reference")
            seen.add(value.number)
            obj = self.objects.get(value.number)
            value = obj.value if obj else None
        return value

    def dictionary(self, value: _Value) -> dict[str, _Value]:
        value = self.resolve(value)
        return value if isinstance(value, dict) else {}

    def font(self, value: _Value) -> _Font:
        attributes = self.dictionary(value)
        if not attributes:
            return _Font()
        if id(attributes) in self.fonts:
            return self.fonts[id(attributes)]
        font = _Font()
        subtype = attributes.get("Subtype")
        if subtype == _Name("Type0"):
            encoding = self.resolve(attributes.get("Encoding"))
            if encoding in (_Name("Identity-H"), _Name("Identity-V")):
                font.code_bytes = 2
                descendants = self.resolve(attributes.get("DescendantFonts"))
                descendant = self.dictionary(descendants[0]) if isinstance(descendants, list) and descendants else {}
                default = self.resolve(descendant.get("DW", 1000))
                font.default = _numbers([default], 1)[0] / 1000
                widths = self.resolve(descendant.get("W"))
                if isinstance(widths, list):
                    index = 0
                    while index < len(widths):
                        first = self.resolve(widths[index])
                        if type(first) is not int or first < 0 or index + 1 >= len(widths):
                            raise ValueError("invalid PDF CID widths")
                        entry = self.resolve(widths[index + 1])
                        if isinstance(entry, list):
                            for offset, width in enumerate(entry):
                                font.widths[first + offset] = _numbers([self.resolve(width)], 1)[0] / 1000
                            index += 2
                        else:
                            if type(entry) is not int or entry < first or index + 2 >= len(widths):
                                raise ValueError("invalid PDF CID width range")
                            width = _numbers([self.resolve(widths[index + 2])], 1)[0] / 1000
                            font.ranges.append((first, entry, width))
                            index += 3
            else:
                name = encoding.value if isinstance(encoding, _Name) else (
                    "embedded CMap" if isinstance(encoding, _Stream) else "unknown"
                )
                self.reasons.append(f"unsupported Type0 font encoding: {name}")
        elif subtype in (_Name("Type1"), _Name("MMType1"), _Name("TrueType"), _Name("Type3")):
            encoding = self.resolve(attributes.get("Encoding"))
            entries = self.dictionary(encoding)
            base = self.resolve(entries.get("BaseEncoding")) if entries else encoding
            if isinstance(base, _Name):
                font.encoding = dict(_ENCODINGS.get(base.value, {}))
            overrides: dict[int, str] = {}
            try:
                differences = self.resolve(entries.get("Differences"))
                if isinstance(differences, list):
                    code = -1
                    for item in differences:
                        item = self.resolve(item)
                        if type(item) is int and 0 <= item <= 255:
                            code = item
                        elif isinstance(item, _Name) and 0 <= code <= 255:
                            # An unknown name reads as Latin-1, not as the base encoding.
                            overrides[code] = GLYPHS.get(item.value, chr(code))
                            code += 1
                        else:
                            raise ValueError("invalid PDF encoding Differences")
            except PdfLimitError:
                raise
            except ValueError:
                pass
            else:
                font.encoding.update(overrides)
            first = self.resolve(attributes.get("FirstChar"))
            widths = self.resolve(attributes.get("Widths"))
            factor = 0.001
            if subtype == _Name("Type3"):
                matrix = self.resolve(attributes.get("FontMatrix"))
                factor = _numbers(matrix, 6)[0] if isinstance(matrix, list) else None
            if type(first) is int and isinstance(widths, list) and factor is not None:
                for offset, width in enumerate(widths):
                    font.widths[first + offset] = _numbers([self.resolve(width)], 1)[0] * factor
        try:
            unicode = self.resolve(attributes.get("ToUnicode"))
            if isinstance(unicode, _Stream):
                font.unicode = _read_cmap(self.decode(unicode), self.budget)
        except PdfLimitError:
            raise
        except ValueError as exc:
            if str(exc).startswith("unsupported PDF filter:"):
                self.reasons.append(f"ToUnicode: {exc}")
        self.fonts[id(attributes)] = font
        return font

    def _scan(self, data: bytes) -> None:
        # Index forward lengths once, including when many references are missing.
        integer_objects: dict[int, int] = {}
        tokens: list[bytes] = []
        for token in _OBJECT_TOKEN.finditer(data):
            self.budget.check()
            if token[0].startswith(b"%"):
                continue
            tokens.append(token[0])
            if len(tokens) > 5:
                del tokens[0]
            if tokens[-1] == b"endobj":
                match = _INTEGER_OBJECT.fullmatch(b" ".join(tokens))
                if match is not None:
                    integer_objects[int(match[1])] = int(match[2])
        position = 0
        while match := _OBJECT.search(data, position):
            self.budget.check()
            if match[1] is not None:
                self.budget.add_object()
            parser = _Parser(data, match.end(), self.budget)
            value = parser.read()
            if match[1] is None:
                if isinstance(value, dict):
                    self.trailers.append(value)
            else:
                parser.skip()
                if isinstance(value, dict) and data.startswith(b"stream", parser.position):
                    start = parser.position + 6
                    eol = re.compile(rb"[ \t]*(?:\r\n|\r|\n)").match(data, start)
                    if eol is None:
                        raise ValueError("invalid PDF stream start")
                    start = eol.end()
                    declared_length = value.get("Length")
                    length = self.resolve(declared_length)
                    if length is None and isinstance(declared_length, _Reference):
                        length = integer_objects.get(declared_length.number)
                    end = start + length if isinstance(length, int) and length >= 0 else -1
                    boundary = _SKIP.match(data, end).end() if start <= end <= len(data) else -1
                    if boundary < 0 or not data.startswith(b"endstream", boundary):
                        marker = _STREAM_END.search(data, start)
                        if marker is None:
                            raise ValueError("unterminated PDF stream")
                        end = marker.start()
                        boundary = marker.end() - len(b"endstream")
                    parser.position = boundary + len(b"endstream")
                    value = _Stream(value, data[start:end])
                    if value.attributes.get("Type") == _Name("XRef"):
                        self.trailers.append(value.attributes)
                self.objects[int(match[1])] = _Indirect(value, match.start())
            position = parser.position

    def decode(self, stream: _Stream) -> bytes:
        filters = self.resolve(stream.attributes.get("Filter"))
        if filters is None or filters == []:
            self.budget.consume(len(stream.data))
            return stream.data
        filters = filters if isinstance(filters, list) else [filters]
        params = self.resolve(stream.attributes.get("DecodeParms"))
        params = params if isinstance(params, list) else [params] * len(filters)
        data = stream.data
        for i, name in enumerate(filters):
            name = self.resolve(name)
            if not isinstance(name, _Name):
                raise ValueError("invalid PDF stream filter")
            if name.value == "FlateDecode":
                try:
                    data = self._inflate(data)
                except zlib.error as exc:
                    raise ValueError("invalid FlateDecode stream") from exc
                data = _unpredict(data, self.dictionary(params[i] if i < len(params) else None), self.budget)
            elif name.value == "ASCII85Decode":
                packed = data.translate(None, _SPACE)
                if packed.startswith(b"<~"):
                    packed = packed[2:]
                packed = packed.split(b"~>", 1)[0]
                zeros = packed.count(b"z")
                groups, tail = divmod(len(packed) - zeros, 5)
                self.budget.consume(4 * (zeros + groups) + max(0, tail - 1))
                data = base64.a85decode(packed)
            elif name.value == "ASCIIHexDecode":
                packed = data.split(b">", 1)[0].translate(None, _SPACE)
                self.budget.consume((len(packed) + 1) // 2)
                data = _hex_bytes(packed)
            else:
                raise ValueError(f"unsupported PDF filter: {name.value}")
        return data

    def _inflate(self, data: bytes) -> bytes:
        decoder = zlib.decompressobj()
        out = bytearray()
        for start in range(0, len(data), 65_536):
            packed = data[start:start + 65_536]
            while packed:
                self.budget.check()
                chunk = decoder.decompress(packed, min(65_536, self.budget.remaining + 1))
                self.budget.consume(len(chunk))
                out.extend(chunk)
                packed = decoder.unconsumed_tail
            if decoder.eof:
                return bytes(out)
        raise ValueError("invalid FlateDecode stream")

    def _expand_objects(self, stream: _Stream, offset: int) -> None:
        data = self.decode(stream)
        count = stream.attributes.get("N")
        first = stream.attributes.get("First")
        if not isinstance(count, int) or not isinstance(first, int) or count < 0 or not 0 <= first <= len(data):
            raise ValueError("invalid PDF object stream header")
        parser = _Parser(data[:first], budget=self.budget)
        for _ in range(count):
            number, relative = parser.read(), parser.read()
            if not isinstance(number, int) or not isinstance(relative, int) or relative < 0:
                raise ValueError("invalid PDF object stream entry")
            self.budget.add_object()
            value = _Parser(data, first + relative, self.budget).read()
            existing = self.objects.get(number)
            if existing is None or existing.offset <= offset:
                self.objects[number] = _Indirect(value, offset)

    def pages(self) -> list[_Page]:
        catalog = {}
        for trailer in reversed(self.trailers):
            catalog = self.dictionary(trailer.get("Root"))
            if catalog:
                break
        if not catalog:
            candidates = sorted(self.objects.values(), key=lambda obj: obj.offset, reverse=True)
            catalog = next((obj.value for obj in candidates if isinstance(obj.value, dict)
                            and obj.value.get("Type") == _Name("Catalog")), {})
        self.tagged = self.resolve(self.dictionary(catalog.get("MarkInfo")).get("Marked")) is True
        root = self.dictionary(catalog.get("Pages"))
        if not root:
            raise ValueError("no pages found")
        pages: list[_Page] = []
        self._walk_pages(root, {}, set(), pages)
        if not pages:
            raise ValueError("no pages found")
        return pages

    def _walk_pages(
        self, node: dict[str, _Value], inherited: dict[str, _Value],
        active: set[int], pages: list[_Page],
    ) -> None:
        if id(node) in active:
            raise ValueError("cyclic PDF page tree")
        own = self.resolve(node.get("Resources"))
        resources = self.dictionary(own) if own is not None else inherited
        if node.get("Type") == _Name("Page"):
            pages.append(_Page(node, resources))
            return
        active = active | {id(node)}
        kids = self.resolve(node.get("Kids"))
        if isinstance(kids, list):
            for kid in kids:
                self._walk_pages(self.dictionary(kid), resources, active, pages)

    def content(self, value: _Value) -> bytes:
        value = self.resolve(value)
        if value is None:
            return b""
        if isinstance(value, _Stream):
            return self.decode(value)
        if isinstance(value, list):
            return b"\n".join(self.content(item) for item in value)
        raise ValueError("invalid PDF page contents")

    def text(
        self, data: bytes, resources: dict[str, _Value], page_resources: dict[str, _Value],
        text: _Text, active: set[int], seen_forms: set[int], state: _Graphics,
    ) -> None:
        parser = _Parser(data, budget=self.budget)
        operands: list[_Value] = []
        stack: list[_Graphics] = []
        counts = {
            "q": 0, "Q": 0, "BT": 0, "ET": 0, "T*": 0,
            "cm": 6, "Tm": 6, "Td": 2, "TD": 2, "Tf": 2,
            "Tc": 1, "Tw": 1, "Tz": 1, "TL": 1, "Ts": 1,
            "Tj": 1, "TJ": 1, "'": 1, '"': 3, "Do": 1,
        }
        while True:
            parser.skip()
            if parser.position >= len(data):
                return
            token = parser.read()
            if not isinstance(token, str):
                operands.append(token)
                continue
            count = counts.get(token)
            if count is not None and len(operands) != count:
                operands.clear()
                continue
            if token in ("'", '"') and not isinstance(operands[-1], bytes):
                operands.clear()
                continue
            if token in ("cm", "Tm", "Td", "TD", "Tf", "Tc", "Tw", "Tz", "TL", "Ts", '"'):
                values = operands
                if token == "Tf":
                    values = operands[1:]
                elif token == '"':
                    values = operands[:-1]
                try:
                    numbers = _numbers(values, count - 1 if token in ("Tf", '"') else count)
                except (ValueError, OverflowError):
                    operands.clear()
                    continue
            if token == "q":
                stack.append(replace(state))
            elif token == "Q":
                if stack:
                    state = stack.pop()
            elif token == "cm":
                state.ctm = _Matrix(*numbers).concat(state.ctm)
            elif token == "BT":
                text.matrix = text.line_matrix = _Matrix()
                text.gap = 0
                text.moved = True
            elif token == "Tm":
                text.matrix = text.line_matrix = _Matrix(*numbers)
                text.gap = 0
                text.moved = True
            elif token in ("Td", "TD"):
                x, y = numbers
                if token == "TD":
                    state.leading = -y
                text.move_line(x, y)
                text.moved = True
            elif token == "Tf":
                if not isinstance(operands[0], _Name):
                    operands.clear()
                    continue
                state.font = self.font(self.dictionary(resources.get("Font")).get(operands[0].value))
                state.size = numbers[0]
            elif token in ("Tc", "Tw", "Tz", "TL", "Ts"):
                value = numbers[0]
                if token == "Tc":
                    state.char_space = value
                elif token == "Tw":
                    state.word_space = value
                elif token == "Tz":
                    state.scale = value / 100
                elif token == "TL":
                    state.leading = value
                else:
                    state.rise = value
            if token in ("T*", "'", '"'):
                if token == '"':
                    state.word_space, state.char_space = numbers
                text.move_line(0, -state.leading)
            if token in ("Tj", "'", '"') and operands and isinstance(operands[-1], bytes):
                text.show(operands[-1], state)
            elif token == "TJ" and operands and isinstance(operands[-1], list):
                for item in operands[-1]:
                    if isinstance(item, bytes):
                        text.show(item, state)
                    else:
                        try:
                            adjustment = _numbers([item], 1)[0]
                        except (ValueError, OverflowError):
                            continue
                        advance = -adjustment / 1000 * state.size * state.scale
                        text.gap += advance * text.matrix.concat(state.ctm).a
                        text.matrix = text.matrix.translate(advance, 0)
            elif token == "Do" and operands and isinstance(operands[-1], _Name):
                xobjects = self.dictionary(resources.get("XObject"))
                form = self.resolve(xobjects.get(operands[-1].value))
                if isinstance(form, _Stream) and form.attributes.get("Subtype") == _Name("Form"):
                    if id(form) in active:
                        raise ValueError("cyclic PDF form XObject")
                    if id(form) in seen_forms:
                        self.reasons.append("a PDF form drawn more than once on a page was read once")
                        operands.clear()
                        continue
                    if len(active) >= 16:
                        raise PdfLimitError("PDF forms nested more than 16 deep")
                    seen_forms.add(id(form))
                    # A form without Resources uses the page's dictionary (ISO 32000-1, 7.8.3).
                    own = self.resolve(form.attributes.get("Resources"))
                    form_resources = self.dictionary(own) if own is not None else page_resources
                    matrix = self.resolve(form.attributes.get("Matrix"))
                    transform = _Matrix(*_numbers(matrix, 6)) if isinstance(matrix, list) else _Matrix()
                    self.text(
                        self.decode(form), form_resources, page_resources, text, active | {id(form)},
                        seen_forms, replace(state, ctm=transform.concat(state.ctm)),
                    )
            elif token == "BI":
                # Inline image bytes are not content operators.
                while parser.read() != "ID":
                    pass
                end = re.search(rb"[\x00\t\n\f\r ]EI(?=[\x00\t\n\f\r ]|$)", data[parser.position:])
                if end is None:
                    raise ValueError("unterminated PDF inline image")
                parser.position += end.end()
            operands.clear()


@dataclass
class PdfPageCounts:
    total: int = 0
    without_text: int = 0


def read_pdf(
    path: Path, *, max_unpacked_bytes: int, page_counts: PdfPageCounts | None = None,
    reasons: list[str] | None = None,
) -> list[tuple[str, str]]:
    """Return nonempty page segments and optionally record counts and decoding limitations."""
    budget = _Budget(max_unpacked_bytes)
    reader = _Reader(path.read_bytes(), budget)
    segments: list[tuple[str, str]] = []
    pages = reader.pages()
    for number, page in enumerate(pages, 1):
        text = _Text(tagged=reader.tagged, budget=budget)
        reader.text(
            reader.content(page.attributes.get("Contents")),
            page.resources, page.resources, text, set(), set(), _Graphics(),
        )
        tidied = re.sub(r"[ \t]+", " ", "".join(text.pieces)).strip()
        if tidied:
            segments.append((f"page {number}", tidied))
    budget.check()
    if page_counts is not None:
        page_counts.total = len(pages)
        page_counts.without_text = len(pages) - len(segments)
    if reasons is not None:
        reasons.extend(dict.fromkeys(reader.reasons))
    return segments
