"""Find and parse the objects of a PDF file, and decode their streams.

Source: ../exiftool/lib/Image/ExifTool/PDF.pm.
"""

from __future__ import annotations

lazy import re
lazy import zlib
lazy from collections.abc import Callable
lazy from dataclasses import field

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.perl_text import upper_first
lazy from exifmodern.table_engine.pdf_encryption import Cipher
lazy from exifmodern.table_engine.values import FileData, Stream

_BRACKET = re.compile(rb"\s*(<{1,2}|\[|\()")
_SCALAR = re.compile(rb"\s*(\S[^[(/<>\s]*)\s*")
_ITEM = re.compile(rb"\s*(\S[^[(/<>\s]*)")
_ENTRY = re.compile(rb"\s*/([^/[\]()<>{}\s]+)\s*(\S[^[(/<>\s]*)")
_REST_OF_REFERENCE = re.compile(rb"(\d+)\s+R")
_REFERENCE = re.compile(rb"\s+(\d+)\s+R")
_DELIMITER = re.compile(rb"(\\*)(\(|\)|<{1,2}|>{1,2}|\[|\]|%)")
_CLOSING = {b"(": b")", b"[": b"]", b"<": b">", b"<<": b">>"}
_ESCAPE = re.compile(rb"\\(?:([0-7]{1,3})|(\r\n?|\n)|(.))", re.DOTALL)
_ESCAPED = {b"n": b"\n", b"r": b"\r", b"t": b"\t", b"b": b"\b", b"f": b"\f"}
_NUMBER = re.compile(rb"\s*([-+]?\d+)")
_LEADING_NUMBER = re.compile(r"\d+")
_MAX_NESTING = 100
# with these, each row of data begins with the number of a filter as in PNG images
_PNG_PREDICTORS = frozenset(b"%d" % number for number in range(10, 16))
_LAST_PNG_FILTER = 4
_FILTERS = frozenset(
    b"/FlateDecode /Crypt /Identity /DCTDecode /JPXDecode /LZWDecode /ASCIIHexDecode "
    b"/ASCII85Decode".split()
)


@dataclass(frozen=True, slots=True)
class Reference:
    """The number and generation of an object elsewhere, such as ``12 0 R``."""

    name: str


@dataclass(eq=False, slots=True)
class PdfDictionary:
    entries: dict[str, PdfValue] = field(default_factory=dict)
    # all keys in the order of the file
    keys: list[str] = field(default_factory=list)
    stream: bytes | None = None
    # None if that is not known yet
    is_decrypted: bool | None = None
    is_filtered: bool = False
    # whether strings were in a stream that was encrypted, by their keys, and "*" for others
    needs_encryption: dict[str, bool] = field(default_factory=dict)

    def text(self, key: str) -> bytes:
        value = self.entries.get(key)
        return value if isinstance(value, bytes) else b""

    def number(self, key: str) -> int:
        return number_of(self.entries.get(key))

    def dictionary(self, key: str) -> PdfDictionary | None:
        value = self.entries.get(key)
        return value if isinstance(value, PdfDictionary) else None

    def has(self, key: str) -> bool:
        return is_set(self.entries.get(key))


type PdfValue = bytes | Reference | list[PdfValue] | PdfDictionary | None


def is_set(value: PdfValue) -> bool:
    """Whether Perl takes a value for true."""
    return value is not None and value not in (b"", b"0")


def number_of(value: PdfValue) -> int:
    match = _NUMBER.match(value) if isinstance(value, bytes) else None
    return int(match[1]) if match else 0


class _Text:
    """Data to parse, to which lines of the file are added as they are needed."""

    __slots__ = ("_read_line", "data", "position")

    def __init__(self, data: bytes, read_line: Callable[[], bytes] | None = None) -> None:
        self.data = data
        self.position = 0
        self._read_line = read_line

    def add_line(self) -> int:
        """Add a line and return its length, which is 0 at the end."""
        line = self._read_line() if self._read_line is not None else b""
        self.data += line
        return len(line)

    def rest(self) -> bytes:
        return self.data[self.position :]

    def read_nested(self) -> bytes | None:
        """Read up to the bracket that closes the first one. Source: sub ReadToNested."""
        start = position = self.position
        closing: list[bytes] = []
        while True:
            match = _DELIMITER.search(self.data, position)
            if match is None:
                added = self.add_line()
                if not added:
                    return None
                position = len(self.data) - added
                continue
            position, found = match.end(), match[2]
            expected = closing[-1] if closing else b""
            if expected == b")":
                if len(match[1]) & 1 or found not in {b"(", b")"}:
                    continue
            elif found == b"%":
                # leave out the comment
                position -= 1
                end = self.data.find(b"\n", position)
                self.data = self.data[:position] + (self.data[end:] if end >= 0 else b"")
                continue
            if found in _CLOSING:
                closing.append(_CLOSING[found])
                continue
            if found != expected:
                if found != b">>" or expected != b">":
                    continue
                # this was ">> >"
                position -= 1
            closing.pop()
            if not closing:
                self.position = position
                return self.data[start:position]


@dataclass(slots=True)
class StreamTable:
    """A table of the places of objects, from a stream."""

    size: int
    sections: list[int]
    widths: list[int]
    data: bytes

    def unused(self) -> dict[int, int]:
        """Return the numbers of the objects that are not used, with their generations."""
        found = {}
        for start, count in zip(self.sections[::2], self.sections[1::2], strict=False):
            for number in range(start, start + count):
                row = _row_of(self, number)
                if row is not None and row[0] == 0:
                    found[number] = row[2]
        return found


class PdfObjects:
    """The objects of a file. ``base`` is where the PDF header is."""

    def __init__(
        self, file: FileData, base: int, version: float, warn: Callable[[str], bool]
    ) -> None:
        self.file = Stream(file)
        self.base = base
        self.line_end = b"\n"
        self.cipher: Cipher | None = None
        # the places of objects by reference, and by number: an offset, 0 for an unused one,
        # or the reference of the stream it is in, after its index there, such as "I2 10 0 R"
        self.places: dict[str, int | str | None] = {}
        self.stream_tables: list[StreamTable] = []
        # the object that strings and streams belong to; None if they are not encrypted
        self.last_reference: str | None = None
        # whether the last object was in a table
        self.last_is_known = False
        self._version = version
        self._warn = warn
        self._streams: dict[str, tuple[PdfDictionary, list[int]] | None] = {}

    # --- finding objects -----------------------------------------------------------------

    def add_table(self, table: PdfDictionary) -> bool:
        """Remember a table in a stream. Return whether it is a valid one."""
        widths, sections = table.entries.get("W"), table.entries.get("Index")
        if (
            table.text("Type") != b"/XRef"
            or not isinstance(widths, list)
            or len(widths) < 3
            or not table.has("Size")
            or not self.decode_stream(table)
        ):
            return False
        size = table.number("Size")
        numbers = [number_of(item) for item in sections] if isinstance(sections, list) else []
        columns = [number_of(item) for item in widths]
        self.stream_tables.append(
            StreamTable(size, numbers or [0, size], columns, table.stream or b"")
        )
        return True

    def place_of(self, reference: str) -> int | str | None:
        """Return where an object is, 0 if it is unused, or None. Source: sub LocateAnyObject."""
        places = self.places
        if reference in places:
            return places[reference]
        match = _LEADING_NUMBER.match(reference)
        if match is None:
            return None
        number = int(match[0])
        if places.get(str(number)) is not None:
            return 0
        for table in self.stream_tables:
            if number >= table.size or number < table.sections[0]:
                continue
            row = _row_of(table, number)
            if row is None:
                continue
            kind, second, third = row
            found = f"{number} {third} R"
            match kind:
                case 0:
                    places[found] = 0
                case 1:
                    places[found] = second
                case 2:
                    found = f"{number} 0 R"
                    places[found] = f"I{third} {second} 0 R"
                case _:
                    places[found] = None
            places[str(number)] = second
            return places[found] if reference == found else 0
        return None

    def _first_line(self, tag: str, reference: str, place: int) -> bytes | None:
        """Return the first line of an object with contents. Source: sub CheckObject."""
        file = self.file
        if place + self.base < 0:
            self._warn(f"Bad {tag} offset")
            return None
        file.position = place + self.base
        header = reference.replace("R", "obj", 1).encode("latin-1")
        while True:
            line = file.read_line(self.line_end)
            if not line:
                self._warn(f"Error reading {tag} data")
                return None
            if line.startswith(header):
                line = line[len(header) :]
                break
            if line.isspace():
                continue
            while re.fullmatch(rb"\d+(\s+\d+)?\s*", line):
                more = file.read_line(self.line_end)
                if not more:
                    break
                line += more
            match = re.search(re.escape(header).replace(rb"\ ", rb"\s+"), line)
            if match is None:
                name = header.decode("latin-1")
                self._warn(f"{upper_first(tag)} object ({name}) not found at offset {place}")
                return None
            line = line[: match.start()] + line[match.end() :]
            break
        while not line.strip(b" \t\n\r\f\v") or re.match(rb"\s*%", line):
            line = file.read_line(self.line_end)
            if not line:
                self._warn(f"Error reading {tag} data")
                return None
        return line

    def fetch(self, reference: str, tag: str) -> PdfValue:
        """Read an object. ``tag`` is for warnings. Source: sub FetchObject."""
        self.last_reference = reference
        place = self.place_of(reference)
        self.last_is_known = place is not None
        if not place:
            if place is None:
                self._warn(f"Bad {tag} reference")
            return None
        if isinstance(place, int):
            line = self._first_line(tag, reference, place)
            return None if line is None else self.read_from_file(line)
        return self._fetch_from_stream(reference, place, tag)

    def _fetch_from_stream(self, reference: str, place: str, tag: str) -> PdfValue:
        first, _, parent = place.partition(" ")
        index, number = int(first[1:]), int(reference.split()[0])
        if parent not in self._streams:
            self._streams[parent] = None
            self._streams[parent] = self._object_stream(parent, tag)
        known = self._streams[parent]
        if known is None:
            return None
        container, table = known
        at = 2 * index
        if index >= container.number("N") or table[at] != number:
            self._warn(f"Bad index for stream object {tag}")
            return None
        data = container.stream or b""
        end = table[at + 3] if at + 3 < len(table) and table[at + 3] else len(data)
        if self.cipher is not None and self.cipher.encrypts_streams:
            # it was decrypted with the stream
            self.last_reference = None
        return self.parse(data[table[at + 1] : end])

    def _object_stream(self, reference: str, tag: str) -> tuple[PdfDictionary, list[int]] | None:
        container = self.fetch(reference, tag)
        if not isinstance(container, PdfDictionary):
            return None
        first, count = container.number("First"), 2 * container.number("N")
        if not first or count <= 0 or not self.decode_stream(container):
            return None
        data = container.stream or b""
        fields = data.split(None, count)[:count]
        if len(fields) < count:
            return None
        container.stream = data[first:]
        return container, [number_of(item) for item in fields]

    # --- parsing ------------------------------------------------------------------------

    def read_from_file(self, line: bytes) -> PdfValue:
        """Parse an object that starts with ``line`` and goes on in the file."""
        text = _Text(line, lambda: self.file.read_line(self.line_end))
        value = self._parse(text)
        if isinstance(value, PdfDictionary):
            self._read_stream(value, text.rest())
        return value

    def parse(self, data: bytes) -> PdfValue:
        return self._parse(_Text(data))

    def _parse(self, text: _Text, depth: int = 0) -> PdfValue:
        """Source: sub ExtractObject."""
        while (bracket := _BRACKET.match(text.data, text.position)) is None:
            scalar = _SCALAR.match(text.data, text.position)
            if scalar is not None:
                text.position = scalar.end()
                value = scalar[1]
                if value.isdigit() and (rest := _REST_OF_REFERENCE.match(text.data, text.position)):
                    # ExifTool leaves out the space
                    return Reference(f"{value.decode()}{rest[1].decode()} R")
                return value
            if not text.add_line():
                return None
        text.position = bracket.start(1)
        data = text.read_nested()
        if data is None or depth > _MAX_NESTING:
            return None
        match bracket[1]:
            case b"[":
                return self._parse_array(data[1:-1], depth)
            case b"<<":
                return self._parse_dictionary(_Text(data), depth)
            case _:
                return data

    def _parse_array(self, data: bytes, depth: int) -> list[PdfValue]:
        items: list[PdfValue] = []
        position = 0
        while match := _ITEM.search(data, position):
            value: PdfValue = match[1]
            position = match.end()
            if match[1][:1] in {b"<", b"[", b"("}:
                nested = _Text(data)
                nested.position = match.start(1)
                content = nested.read_nested()
                if content is None:
                    break
                data, position = nested.data, nested.position
                value = self._parse(_Text(content), depth + 1)
            elif match[1][:1].isdigit() and (rest := _REFERENCE.match(data, position)):
                value = Reference(f"{match[1].decode('latin-1')} {rest[1].decode()} R")
                position = rest.end()
            items.append(value)
        return items

    def _parse_dictionary(self, text: _Text, depth: int) -> PdfDictionary | None:
        result = PdfDictionary()
        while match := _ENTRY.search(text.data, text.position):
            key, value = match[1].decode("latin-1"), match[2]
            entry: PdfValue = value
            text.position = match.end()
            if value[:1] in {b"<", b"[", b"("}:
                text.position = match.start(2)
                content = text.read_nested()
                if content is None:
                    break
                entry = self._parse(_Text(content), depth + 1)
            elif value[:1].isdigit() and (rest := _REFERENCE.match(text.data, text.position)):
                entry = Reference(f"{value.decode('latin-1')} {rest[1].decode()} R")
                text.position = rest.end()
            if result.has(key):
                self._warn(f"Duplicate '{key}' entry in dictionary (ignored)")
                continue
            result.keys.append(key)
            result.entries[key] = entry
        return result if result.keys else None

    def _read_stream(self, dictionary: PdfDictionary, data: bytes) -> None:
        """Read the data that follows a dictionary."""
        length, file = dictionary.entries.get("Length"), self.file
        if not is_set(length):
            return
        size = number_of(length)
        if isinstance(length, Reference):
            position = file.position
            place = self.place_of(length.name)
            if not isinstance(place, int) or not place:
                return
            line = self._first_line("stream Length", length.name, place)
            if line is None:
                return
            if re.match(rb"\s*\d", line) is None:
                self._warn("Stream Length not found")
                return
            size = number_of(line)
            file.position = position
        while (word := re.search(rb"\S+", data)) is None:
            line = file.read_line(self.line_end)
            if not line:
                return
            data += line
        if word[0] != b"stream":
            return
        # the end of the line may be in the next one
        data += file.read_line(self.line_end)
        data = re.sub(rb"\A\s*stream(\n|\r\n)", b"", data)
        missing = size - len(data)
        if missing > 0:
            more = file.read(missing)
            if len(more) < missing:
                self._warn("Error reading stream data")
                return
            data += more
        dictionary.stream = data[:size]

    # --- values --------------------------------------------------------------------------

    def readable(self, value: PdfValue) -> PdfValue:
        """Return strings and names as the text they stand for. Source: sub ReadPDFValue."""
        if isinstance(value, list):
            return [self.readable(item) for item in value]
        if not isinstance(value, bytes):
            return value
        match value[:1]:
            case b"(":
                return self._decrypted(_ESCAPE.sub(_unescaped, value[1:-1]))
            case b"<":
                digits = re.sub(rb"[^0-9A-Fa-f]", b"", value).decode()
                return self._decrypted(bytes.fromhex(digits + "0" * (len(digits) & 1)))
            case b"/" if self._version >= 1.2:
                return re.sub(
                    rb"(?i)#([0-9a-f]{2})", lambda code: bytes([int(code[1], 16)]), value[1:]
                )
            case b"/":
                return value[1:]
            case _:
                return value

    def _decrypted(self, text: bytes) -> bytes:
        if self.cipher is None or not self.cipher.encrypts_strings:
            return text
        return self.cipher.decrypt(text, self.last_reference)

    # --- streams -------------------------------------------------------------------------

    def decode_stream(self, dictionary: PdfDictionary) -> bool:
        """Decrypt and decompress a stream. Source: sub DecodeStream."""
        if not is_set(dictionary.stream):
            return False
        entry = dictionary.entries.get("Filter")
        filters = entry if isinstance(entry, list) else [] if entry is None else [entry]
        for item in filters:
            if not isinstance(item, bytes) or item not in _FILTERS:
                name = item.decode("latin-1") if isinstance(item, bytes) else ""
                self._warn(f"Unsupported Filter {name}")
                return False
        if dictionary.is_decrypted is None and filters[:1] != [b"/Crypt"]:
            self._decrypt_stream(dictionary)
        if not is_set(entry):
            return True
        if dictionary.is_filtered:
            return False
        dictionary.is_filtered = True
        given = dictionary.entries.get("DecodeParms")
        parameters = [*given] if isinstance(given, list) else [given]
        for index, item in enumerate(filters):
            settings = parameters[index] if index < len(parameters) else None
            options = settings if isinstance(settings, PdfDictionary) else None
            if not self._apply_filter(dictionary, item, options):
                return False
        return True

    def _decrypt_stream(self, dictionary: PdfDictionary) -> None:
        """Source: sub CryptStream."""
        cipher = self.cipher
        if cipher is None or not cipher.encrypts_streams:
            return
        kind = dictionary.text("Type")
        dictionary.is_decrypted = False
        if kind != b"/XRef" and (cipher.encrypts_metadata or kind != b"/Metadata"):
            data = dictionary.stream or b""
            dictionary.stream = cipher.decrypt(data, self.last_reference)
            dictionary.is_decrypted = True

    def _apply_filter(
        self, dictionary: PdfDictionary, name: PdfValue, options: PdfDictionary | None
    ) -> bool:
        data = dictionary.stream or b""
        result: bytes | None = data
        match name:
            case b"/FlateDecode":
                result = self._inflated(data, options)
            case b"/Crypt":
                return self._apply_crypt_filter(dictionary, options)
            case b"/LZWDecode":
                for setting in ("Predictor", "EarlyChange"):
                    if options is not None and options.has(setting):
                        shown = options.text(setting).decode("latin-1") + " "
                        detail = shown if setting == "Predictor" else ""
                        self._warn(f"LZWDecode {setting} {detail}currently not supported")
                        return False
                result = _decompressed_lzw(data)
                if result is None:
                    self._warn("LZW decompress error")
            case b"/ASCIIHexDecode":
                result = _decoded_hex(data)
            case b"/ASCII85Decode":
                result, problem = _decoded_ascii85(data)
                if problem:
                    self._warn(f"ASCII85Decode error {problem}")
        if result is None:
            return False
        dictionary.stream = result
        return True

    def _apply_crypt_filter(self, dictionary: PdfDictionary, options: PdfDictionary | None) -> bool:
        if dictionary.is_decrypted is not None or options is None or "Name" not in options.entries:
            return True
        name = options.text("Name").decode("latin-1").removeprefix("/")
        if name == "Identity":
            return True
        if name != "StdCF":
            self._warn(f"Unsupported Crypt Filter {name}")
            return False
        if self.cipher is None:
            self._warn("Missing Encrypt StdCF entry")
            return False
        dictionary.stream = self.cipher.decrypt(dictionary.stream or b"", "none")
        dictionary.is_decrypted = self.cipher.encrypts_streams
        return True

    def _inflated(self, data: bytes, options: PdfDictionary | None) -> bytes | None:
        predictor = b"" if options is None else options.text("Predictor")
        is_png = predictor in _PNG_PREDICTORS
        if is_set(predictor) and predictor != b"1" and not is_png:
            shown = predictor.decode("latin-1")
            self._warn(f"FlateDecode Predictor {shown} currently not supported")
            return None
        inflater = zlib.decompressobj()
        try:
            result = inflater.decompress(data)
        except zlib.error:
            result = b""
        if not inflater.eof:
            self._warn("Error inflating stream")
            return None
        if not is_png or options is None:
            return result
        columns = options.number("Columns")
        if columns <= 0:
            self._warn("No Columns for decoding stream")
            return None
        bits = (options.number("Colors") or 1) * (options.number("BitsPerComponent") or 8)
        return self._without_prediction(result, (columns * bits + 7) // 8, max(1, bits // 8))

    def _without_prediction(self, data: bytes, columns: int, step: int) -> bytes | None:
        """Decode the rows of a PNG image. ``step`` is the distance to the last point.

        ExifTool only knows the second filter. Some programs use another one for each row.
        """
        above, rows = bytes(columns), []
        for start in range(0, len(data) - columns, columns + 1):
            kind, row = data[start], bytearray(data[start + 1 : start + 1 + columns])
            if kind > _LAST_PNG_FILTER:
                self._warn(f"Unsupported PNG filter {kind}")
                return None
            for index, byte in enumerate(row if kind else b""):
                left, corner = (row[index - step], above[index - step]) if index >= step else (0, 0)
                row[index] = (byte + _predicted(kind, left, above[index], corner)) & 0xFF
            above = bytes(row)
            rows.append(above)
        return b"".join(rows)


def _predicted(kind: int, left: int, above: int, corner: int) -> int:
    if kind < 3:
        return left if kind == 1 else above
    if kind == 3:
        return (left + above) // 2
    guess = left + above - corner
    return min((left, above, corner), key=lambda value: abs(guess - value))


def _row_of(table: StreamTable, number: int) -> tuple[int, int, int] | None:
    size, before = sum(table.widths), 0
    for start, count in zip(table.sections[::2], table.sections[1::2], strict=False):
        if number < start:
            return None
        if number < start + count:
            offset = size * (number - start + before)
            row = table.data[offset : offset + size]
            if len(row) < size:
                return None
            # a column without a width has its usual value
            values, position = [1, 0, 0], 0
            for column, width in enumerate(table.widths[:3]):
                if width:
                    values[column] = int.from_bytes(row[position : position + width])
                    position += width
            return values[0], values[1], values[2]
        before += count
    return None


def _unescaped(match: re.Match[bytes]) -> bytes:
    if match[1]:
        return bytes([int(match[1], 8) & 0xFF])
    if match[2]:
        return b""
    return _ESCAPED.get(match[3], match[3])


def _decompressed_lzw(data: bytes) -> bytes | None:
    """Source: sub DecodeLZW."""
    if len(data) < 4:
        return None
    first = [bytes([code]) for code in range(256)] + [b"", b""]
    known, width = [*first], 9
    result: list[bytes] = []
    last: bytes | None = None
    padded = data + b"\0"
    total, position = len(padded) // 2 * 16, 0
    while True:
        if position + width > total:
            return None
        start = position >> 3
        window = int.from_bytes(padded[start : start + 3].ljust(3, b"\0"))
        code = window >> (24 - (position & 7) - width) & ((1 << width) - 1)
        position += width
        if code == 256:
            known, width, last = [*first], 9, None
            continue
        if code == 257:
            return b"".join(result)
        if code < len(known):
            value = known[code]
            if last is not None:
                known.append(last + value[:1])
        elif code == len(known) and last is not None:
            value = last + last[:1]
            known.append(value)
        else:
            return None
        result.append(value)
        if len(known) >= (1 << width) - 1 and width < 12:
            width += 1
        last = value


def _decoded_hex(data: bytes) -> bytes:
    digits = re.sub(rb"[^0-9a-fA-F]", b"", data.partition(b">")[0])
    return bytes.fromhex((digits + b"0" * (len(digits) & 1)).decode())


def _decoded_ascii85(data: bytes) -> tuple[bytes, int]:
    """Return the data, and the number of an error or 0."""
    result, count, value, problem = bytearray(), 0, 0, 0
    for byte in data:
        if 0x21 <= byte <= 0x75:
            value = 85 * value + byte - 0x21
            count += 1
            if count < 5:
                continue
        elif byte == 0x7E:
            problem = 1 if count == 1 else 0
            value *= 85 ** (5 - count)
        elif byte == 0x7A:
            if count:
                return bytes(result), 2
            count = 5
        elif byte in b" \t\n\r\f\v":
            continue
        else:
            return bytes(result), 3
        result += (value & 0xFFFFFFFF).to_bytes(4)[: max(0, count - 1)]
        count = value = 0
        if byte == 0x7E:
            break
    return bytes(result), problem
