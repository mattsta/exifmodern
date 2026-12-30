"""Read JSON and CBOR as tags.

Source: ../exiftool/lib/Image/ExifTool/JSON.pm, subs ProcessJSON, ProcessTag and FoundTag, and
CBOR.pm, subs ProcessCBOR and ReadCBORValue.
"""

from __future__ import annotations

lazy import math
lazy import re
lazy import struct

lazy from exifmodern.exiftool_compat.core import convert_unix_time
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.perl_text import upper_first
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ScalarReferenceValue,
    VmScalar,
)
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.directories import Directory, handle_tag
lazy from exifmodern.table_engine.file_types import override_file_type
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import (
    SPECIAL_TAGS,
    TagInfo,
    TagTable,
    new_tag_info,
    tag_name,
)
lazy from exifmodern.table_engine.verbose import VerboseOutput
lazy from exifmodern.table_engine.xmp import convert_date, decode_base64, is_block_in_box

type Item = VmScalar | list[Item] | dict[str, Item]

_MAX_DEPTH = 100
_JSON_CHARACTER = re.compile(r"\S", re.ASCII)
_JSON_WORD_END = re.compile(r"[\s:,}\]]", re.ASCII)
_JSON_QUOTE = re.compile(r'(\\*)"')
_JSON_CODE = re.compile(r"\\u([0-9a-f]{4})", re.IGNORECASE)
_JSON_ESCAPE = re.compile(r"\\(.)", re.DOTALL)
_JSON_ESCAPES = {"t": "\t", "n": "\n", "r": "\r", "b": "\b", "f": "\f"}
_JSON_BASE64 = re.compile(r"base64:[A-Za-z0-9+/]*={0,2}")
_CBOR_SIMPLE = {20: "False", 21: "True", 22: "null", 23: "undef"}


def process_json(session: Session, directory: Directory, table: TagTable) -> bool:
    info = directory.tag_info
    if info is not None and is_block_in_box(info):
        data = directory.data[directory.start : directory.start + directory.length]
        if session.extract_block(info.name, data, info):
            return True
    if session.verbose is not None:
        session.verbose.directory("JSON")
    return store_json(session, directory, table)


def store_json(session: Session, directory: Directory, table: TagTable) -> bool:
    """Store the members of a structure in JSON as tags."""
    data = directory.data[directory.start : directory.start + directory.length]
    try:
        value = read_json(data.removeprefix(b"\xef\xbb\xbf").decode("latin-1"))
    except RecursionError:
        return False
    # the last object of those for the same file counts
    databases: dict[str, dict[str, Item]] = {}
    for item in value if isinstance(value, list) else [value]:
        if isinstance(item, dict):
            source = item.get("SourceFile")
            if source is None:
                name = next((key for key in item if key.lower() == "sourcefile"), "")
                source = item.pop(name, "*")
            databases[source if isinstance(source, str) else ""] = item
    store = _TagStore(session, table, is_json=True)
    for source in sorted(databases):
        for name, item in databases[source].items():
            if name != "SourceFile" or item != "*":
                store.add(name, item)
    return bool(databases)


def read_json(text: str, *, is_block: bool = False) -> Item:
    """Return the first value in ``text``, whose characters stand for bytes.

    In a file, the end closes all open values. In a block of data, which is in memory, Perl goes on
    with the search at the start of the text, so a value that is cut off is an error.
    """
    return _JsonReader(text, 0 if is_block else len(text)).read()


class _JsonReader:
    """A tolerant reader: it accepts extra commas and data that is cut off.

    Source: ../exiftool/lib/Image/ExifTool/Import.pm, sub ReadJSONObject. Numbers and words
    keep the form that they have in the file. ``None`` stands for nothing, not for ``null``.
    """

    def __init__(self, text: str, after_end: int) -> None:
        self._text = text
        self._after_end = after_end
        self._position = 0

    def read(self) -> Item:
        match self._next():
            case "":
                return None
            case "{":
                return self._read_object()
            case "[":
                return self._read_array()
            case '"':
                return self._read_string()
            case "]" | "}" | ",":
                self._position -= 1
                return None
        start = self._position - 1
        end = _JSON_WORD_END.search(self._text, self._position)
        self._position = end.start() if end is not None else self._after_end
        return self._text[start : self._position] if end is not None else None

    def _next(self) -> str:
        """Return the next character that is not a space, or nothing at the end."""
        found = _JSON_CHARACTER.search(self._text, self._position)
        self._position = found.end() if found is not None else self._after_end
        return found[0] if found is not None else ""

    def _read_object(self) -> Item:
        result: dict[str, Item] = {}
        while True:
            key = self.read()
            if key is not None:
                mark = self._next()
                if not mark:
                    return result
                value = self.read() if mark == ":" else None
                if value is None:
                    return None
                result[key if isinstance(key, str) else ""] = value
            mark = self._next()
            if mark in {"}", ""}:
                return result
            if mark != ",":
                return None

    def _read_array(self) -> Item:
        result: list[Item] = []
        while True:
            item = self.read()
            if item is not None:
                result.append(item)
            mark = self._next()
            if mark in {"]", ""}:
                return result
            if mark != ",":
                return None

    def _read_string(self) -> str | None:
        start = self._position
        while found := _JSON_QUOTE.search(self._text, self._position):
            self._position = found.end()
            if len(found[1]) % 2 == 0:
                break
        else:
            self._position = self._after_end
            return None
        text = self._text[start : self._position - 1]
        if "\\" in text:
            text = _JSON_CODE.sub(_json_character, text)
            text = _JSON_ESCAPE.sub(lambda match: _JSON_ESCAPES.get(match[1], match[1]), text)
        if len(text) % 4 == 3 and _JSON_BASE64.fullmatch(text):
            return decode_base64(text.removeprefix("base64:"))
        return text


def _json_character(match: re.Match[str]) -> str:
    return chr(int(match[1], 16)).encode("utf-8", "surrogatepass").decode("latin-1")


class _TagStore:
    """Stores the members of structures as tags with joined names."""

    def __init__(self, session: Session, table: TagTable, *, is_json: bool = False) -> None:
        self._session = session
        self._table = table
        self._is_json = is_json
        self._made: dict[str, TagInfo] = {}

    def add(self, tag: str, value: Item, *, is_list: bool = False) -> None:
        if isinstance(value, dict):
            if self._session.has_option("Struct"):
                self._session.found_structure(self._entry(tag, is_list=is_list), value)
                if not self._session.keeps_flat_tags:
                    return
            for key, item in value.items():
                separator = "_" if key[:1].isdigit() and tag[-1:].isdigit() else ""
                name = f"{tag}{separator}{upper_first(key)}"
                name = re.sub(
                    r"([^a-zA-Z])([a-z])", lambda match: match[1] + match[2].upper(), name
                )
                self.add(name, item, is_list=is_list)
        elif isinstance(value, list):
            for item in value:
                self.add(tag, item, is_list=True)
        elif value is not None:
            self._found(tag, value, is_list=is_list)

    def _found(self, tag: str, value: VmScalar, *, is_list: bool) -> None:
        info = self._entry(tag, is_list=is_list)
        handle_tag(self._session, self._table, info.tag_id, value, info=info)

    def _entry(self, tag: str, *, is_list: bool) -> TagInfo:
        tag = re.sub(
            r"^settings\w{8}-\w{4}-\w{4}-\w{4}-\w{12}(Data|Metadata.+)$",
            r"ON1_Settings\1",
            tag,
            flags=re.ASCII,
        )
        if tag.startswith("ON1_Settings") and self._session.text("FILE_TYPE") == "JSON":
            override_file_type(self._session, "ONP", "application/on1")
        tag += "!" if tag in SPECIAL_TAGS else ""
        choice = self._session.choose(self._table, tag)
        info = choice if isinstance(choice, TagInfo) else self._made.get(tag)
        if info is None:
            if (verbose := self._session.verbose) is not None:
                if self._is_json:
                    # ExifTool forgets the tags of what it read before
                    verbose.note(f"[adding {tag}]")
                else:
                    verbose.adding(self._table, tag)
            name = re.sub(r"^c2pa", "C2PA", tag.replace(":", "_"), flags=re.IGNORECASE)
            name = re.sub(r"[^-\w]+", "", name, flags=re.ASCII)
            info = new_tag_info(self._table, tag, tag_name(name))
            if is_list:
                info.properties["List"] = "1"
            self._made[tag] = info
        return info


# --- CBOR -----------------------------------------------------------------------------------


class _CborError(ValueError):
    """The data is damaged. The message is ExifTool's."""


@dataclass(slots=True)
class _Break:
    """The end of a list whose length was not given."""


# names of the tags that tell what a value means
_CBOR_TAGS = {
    0: "date/time string",
    1: "epoch-based date/time",
    2: "positive bignum",
    3: "negative bignum",
    4: "decimal fraction",
    5: "bigfloat",
    16: "COSE Encrypt0",
    17: "COSE Mac0",
    18: "COSE Sign1",
    19: "COSE Countersignature",
    21: "expected base64url encoding",
    22: "expected base64 encoding",
    23: "expected base16 encoding",
    24: "encoded CBOR data",
    25: "string number",
    26: "serialized Perl",
    27: "serialized code",
    28: "shared value",
    29: "shared value number",
    30: "rational",
    31: "missing array value",
    32: "URI",
    33: "base64url",
    34: "base64",
    35: "regular expression",
    36: "MIME message",
    55799: "CBOR magic number",
}


@dataclass(slots=True)
class _CborTrace:
    """Tells about each value while it is read, from verbose level 2 on."""

    verbose: VerboseOutput
    # of the data in the file
    data_position: int
    # what comes before the next value: its number in a list
    prefix: str = ""

    def tell(self, text: str) -> None:
        self.verbose.note(f" {self.prefix}{text}", above=1)
        self.prefix = ""

    def tell_tag(self, reader: _CborReader, start: int, number: int) -> None:
        """Tell about a tag, whose value comes next."""
        spaces, name = " " * len(self.prefix), _CBOR_TAGS.get(number, "unknown")
        text = f"<CBOR optional type {number} ({name})>"
        self.verbose.note(f" {spaces}{text}", above=1)
        self._dump(reader, start, limits=(None, None))

    def begin_items(self, reader: _CborReader, start: int, kind: int, count: int) -> None:
        self.tell(f"list: <{count} elements>" if kind == 4 else f"hash: <{count} pairs>")
        self.verbose.indent += "  "
        self.verbose.dump(
            reader.data,
            start,
            reader.position - start,
            position=self.data_position,
            limits=(None, None),
        )

    def end_items(self) -> None:
        self.verbose.indent = self.verbose.indent[:-2]

    def number_item(self, kind: int, index: int) -> None:
        """Set what comes before an item. In a hash, only names have a number."""
        number = f"{index if kind == 4 else index // 2}) "
        self.prefix = " " * len(number) if kind == 5 and index % 2 else number

    def end(self, reader: _CborReader, start: int) -> None:
        """Show the bytes of a value."""
        self._dump(reader, start, limits=(96, 2048))

    def _dump(self, reader: _CborReader, start: int, limits: tuple[int | None, int | None]) -> None:
        self.verbose.indent += "  "
        size = reader.position - start
        self.verbose.dump(reader.data, start, size, position=self.data_position, limits=limits)
        self.verbose.indent = self.verbose.indent[:-2]


@dataclass(slots=True)
class _CborReader:
    data: bytes
    position: int
    end: int
    trace: _CborTrace | None = None

    def read(self, depth: int = 0) -> Item | _Break:
        start = self.position
        if start >= self.end or depth > _MAX_DEPTH:
            raise _CborError("Truncated CBOR data")
        first = self.data[start]
        self.position += 1
        kind, detail = first >> 5, first & 0x1F
        number, size = detail, 0
        if detail == 31:
            number = -1
            if self.trace is not None:
                self.trace.verbose.note(" (indefinite count):", above=1)
        elif detail >= 24:
            if detail > 27:
                raise _CborError(f"Invalid CBOR integer type {detail}")
            size = 1 << (detail - 24)
            number = int.from_bytes(self._bytes(size, "Truncated CBOR integer value"))
        match kind:
            case 0:
                return self._told(f"int+: {number}", number, start)
            case 1:
                number = -1 - number
                return self._told(f"int-: {number}", number, start)
            case 2 | 3:
                return self._text(kind, number, depth, start)
            case 4 | 5:
                if self.trace is not None:
                    self.trace.begin_items(self, start, kind, number)
                items = self._items(kind, number * 2 if kind == 5 and number > 0 else number, depth)
                if self.trace is not None:
                    self.trace.end_items()
                if kind == 4:
                    return items
                names = [perl_string(_scalar(item)) for item in items[::2]]
                return dict(zip(names, items[1::2], strict=False))
            case 6:
                if self.trace is not None:
                    self.trace.tell_tag(self, start, number)
                return _tagged(number, self._item(depth))
            case _:
                value = self._simple(detail, number, size)
                shown = "<break>" if isinstance(value, _Break) else perl_string(_scalar(value))
                return self._told(f"typ7: {shown}", value, start)

    def _told(self, text: str, value: Item | _Break, start: int) -> Item | _Break:
        """Return a value, after telling about it."""
        if self.trace is not None:
            self.trace.tell(text)
            self.trace.end(self, start)
        return value

    def _bytes(self, size: int, problem: str) -> bytes:
        if self.position + size > self.end:
            raise _CborError(problem)
        self.position += size
        return self.data[self.position - size : self.position]

    def _item(self, depth: int) -> Item:
        value = self.read(depth + 1)
        if isinstance(value, _Break):
            raise _CborError("Unexpected list terminator")
        return value

    def _text(self, kind: int, length: int, depth: int, start: int) -> Item | _Break:
        if length >= 0:
            text = self._bytes(length, "Truncated CBOR string value").decode("latin-1")
            if kind == 2:
                shown = f"byte: <binary data {length} bytes>"
                return self._told(shown, ScalarReferenceValue(text), start)
            return self._told(f"text: '{text}'", text, start)
        parts = []
        if self.trace is not None:
            self.trace.prefix = ""
            self.trace.verbose.indent += "  "
        while not isinstance(part := self.read(depth + 1), _Break):
            inner = _scalar(part)
            parts.append(
                perl_string(inner.value if isinstance(inner, ScalarReferenceValue) else inner)
            )
        if self.trace is not None:
            self.trace.end_items()
        return "".join(parts)

    def _items(self, kind: int, count: int, depth: int) -> list[Item]:
        items: list[Item] = []
        while count:
            if self.trace is not None:
                self.trace.number_item(kind, len(items))
            value = self.read(depth + 1)
            if isinstance(value, _Break):
                if count > 0:
                    raise _CborError("Unexpected list terminator")
                break
            items.append(value)
            count -= 1
        return items

    def _simple(self, detail: int, number: int, size: int) -> Item | _Break:
        if detail == 31:
            return _Break()
        if detail < 24:
            return _CBOR_SIMPLE.get(number, f"Unknown ({number})")
        raw = self.data[self.position - size : self.position]
        formats = {25: ">e", 26: ">f", 27: ">d"}
        if detail not in formats:
            raise _CborError(f"Invalid CBOR type 7 variant {number}")
        value: float = struct.unpack(formats[detail], raw)[0]
        if math.isinf(value) or math.isnan(value):
            return "<inf>" if math.isinf(value) else "<nan>"
        return value


def _scalar(value: Item | _Break) -> VmScalar:
    return None if isinstance(value, (list, dict, _Break)) else value


def _tagged(number: int, value: Item) -> Item:
    """Convert a value that a CBOR tag gives a meaning."""
    if number == 0 and isinstance(value, str):
        return convert_date(value)
    if number == 1 and isinstance(value, (int, float)):
        return convert_unix_time([value, 1, None if value == int(value) else 6])
    if number in {2, 3} and isinstance(value, ScalarReferenceValue):
        big = int.from_bytes(perl_string(value.value).encode("latin-1"))
        return big if number == 2 else -1 - big
    if number in {4, 5} and isinstance(value, list) and len(value) == 2:
        exponent, mantissa = value
        if isinstance(exponent, int) and isinstance(mantissa, int) and abs(exponent) < 400:
            return float(mantissa * (10 if number == 4 else 2) ** exponent)
    return value


def process_cbor(session: Session, directory: Directory, table: TagTable) -> bool:
    verbose = session.verbose
    if verbose is not None:
        verbose.directory("CBOR", size=directory.length)
    session.byte_order = "MM"
    trace = None
    if verbose is not None:
        trace = _CborTrace(verbose, directory.data_position + directory.base)
    end = directory.start + directory.length
    reader = _CborReader(directory.data, directory.start, end, trace)
    store = _TagStore(session, table)
    while reader.position < reader.end:
        try:
            value = reader.read()
        except _CborError as error:
            session.warn(str(error))
            break
        if isinstance(value, dict):
            for name, item in value.items():
                store.add(name, item)
        elif isinstance(value, list):
            for index, item in enumerate(value):
                store.add(f"Item{index}", item)
        elif value == 0:
            if verbose is not None:
                verbose.note(" <CBOR end>", above=1)
            break  # padding
        elif verbose is not None:
            shown = "" if isinstance(value, _Break) else perl_string(value)
            verbose.note(f" Unknown value: {shown}", above=1)
    return True
