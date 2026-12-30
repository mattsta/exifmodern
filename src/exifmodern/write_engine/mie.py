"""Write MIE files and trailers. Source: lib/Image/ExifTool/MIE.pm, subs ProcessMIE and
WriteMIEGroup.
"""

from __future__ import annotations

lazy import re
lazy import sys
lazy import zlib
lazy from collections import Counter
lazy from dataclasses import replace
lazy from enum import Enum
lazy from io import BytesIO
lazy from typing import BinaryIO

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.directories import sub_table
lazy from exifmodern.table_engine.mie import COMPRESSED, FORMATS, LITTLE_ENDIAN, MieStream
lazy from exifmodern.table_engine.numbers import integer, write_value
lazy from exifmodern.table_engine.tables import TagInfo, TagTable, tag_table, user_changes
lazy from exifmodern.table_engine.text_files import utf8_kind
lazy from exifmodern.table_engine.trailers import mie_trailer_start
lazy from exifmodern.table_engine.values import ByteOrder, FileData, get_integer, read_value
lazy from exifmodern.table_engine.verbose import VerboseOutput
lazy from exifmodern.write_engine.conversions import NewItem, as_text
lazy from exifmodern.write_engine.groups import DirectoryMap
lazy from exifmodern.write_engine.new_values import NewValue
lazy from exifmodern.write_engine.rules import WriteRule, table_rule
lazy from exifmodern.write_engine.trailers import NewTrailer, copied_trailer
lazy from exifmodern.write_engine.writer import OldDirectory, Writer

_PREFIX = "Image::ExifTool::MIE::"
_WRITER = f"{_PREFIX}ProcessMIE"
_CODES = {name: code for code, name in FORMATS.items()}
_FILE_HEADER = re.compile(rb"~([\x10\x18])\x04(.)0MIE", re.DOTALL)
_WITH_UNITS = re.compile(r"(.*)\((.*)\)$")
_TEXT_FORMATS = frozenset({"string", "utf8", "utf16", "utf32"})
_WIDE_CHARACTERS = {"utf16": 2, "utf32": 4}
_SYNC, _GROUP, _FREE = 0x7E, 0x10, 0x80
_TERMINATOR = b"~\0\0\0"
# a terminator with the length of the document before it
_LONG_TERMINATOR = 10
_LARGEST = 0x7FFFFFFF
_LONGEST_NAME = 255
# larger lengths in the header say how many bytes the length has
_LARGEST_SHORT_LENGTH = 252

# where the directories are
_MIE_MAP: DirectoryMap = {
    "MIE-Meta": "MIE",
    **dict.fromkeys(
        (
            *("MIE-Audio", "MIE-Camera", "MIE-Doc", "MIE-Geo", "MIE-Image", "MIE-MakerNotes"),
            *("MIE-Preview", "MIE-Thumbnail", "MIE-Video"),
        ),
        "MIE-Meta",
    ),
    **dict.fromkeys(("MIE-Flash", "MIE-Lens", "MIE-Orient"), "MIE-Camera"),
    "MIE-Extender": "MIE-Lens",
    "MIE-GPS": "MIE-Geo",
    "MIE-UTM": "MIE-Geo",
    "MIE-Canon": "MIE-MakerNotes",
    **dict.fromkeys(("EXIF", "XMP", "IPTC", "ICC_Profile", "ID3"), "MIE-Meta"),
    "CanonVRD": "MIE-Canon",
    "IFD0": "EXIF",
    **dict.fromkeys(("IFD1", "ExifIFD", "GPS", "SubIFD", "GlobParamIFD", "PrintIM"), "IFD0"),
    "InteropIFD": "ExifIFD",
    "MakerNotes": "ExifIFD",
}


class _Problem(Exception):
    """The file cannot be written."""


class _TooShort(_Problem):
    def __init__(self) -> None:
        super().__init__("Unexpected end of file")


class _Step(Enum):
    """How to go on after a new tag."""

    GO_ON = "with the next new tag"
    # the old element is written, replaced or deleted
    ELEMENT_DONE = "with the next old element"
    WAIT = "with the old element, and new tags after it"


def write_mie(writer: Writer, data: FileData, output: BinaryIO, start: int = 0) -> bool:
    """Write all documents of a file, or a new file if there is no data.

    They may also begin at ``start`` in another file, and go on to its end. Returns whether there
    is a document, and it can be written.
    """
    try:
        if len(data):
            return _write_documents(writer, MieStream(data, start), output, is_trailer=False)
        writer.use_preferred_byte_order()
        writer.set_file_type(writer.session.text("FILE_EXT"))
        _write_document(writer, MieStream(b"", 0), output, Counter())
    except _Problem as problem:
        writer.error(str(problem))
        return False
    return True


def write_mie_trailer(
    writer: Writer, file: FileData, end: int, image_end: int
) -> NewTrailer | None:
    start = mie_trailer_start(file, end)
    if start is None:
        return None
    if "MIE" in writer.values.deleted_groups:
        writer.say(0, "  Deleting MIE trailer")
        writer.changes += 1
        return NewTrailer(start, b"")
    if level := int(writer.session.option("Verbose") or 0):
        shown = VerboseOutput(level)
        shown.indent = writer.indent
        shown.trailer("MIE", file, start, end - start)
        writer.say(0, shown.text.removesuffix("\n"))
    output = BytesIO()
    try:
        is_mie = _write_documents(writer, MieStream(file, start), output, is_trailer=True)
    except _Problem as problem:
        writer.error(str(problem))
        return copied_trailer(writer, file, "MIE", start, end, image_end)
    return NewTrailer(start, output.getvalue() if is_mie else None)


def _write_documents(
    writer: Writer, stream: MieStream, output: BinaryIO, *, is_trailer: bool
) -> bool:
    groups: Counter[str] = Counter()
    while header := stream.read(8):
        found = _FILE_HEADER.match(header)
        if found is None:
            if not groups:
                return False
            if not is_trailer:
                writer.error(_what_is_wrong(header))
            break
        if not groups:
            writer.set_file_type(writer.session.text("FILE_EXT"))
        writer.session.byte_order = "MM" if found[1] == b"\x10" else "II"
        if (length := found[2][0]) > _LARGEST_SHORT_LENGTH:
            stream.position += 1 << (256 - length)
        _write_document(writer, stream, output, groups)
    return True


def _what_is_wrong(header: bytes) -> str:
    if len(header) < 8:
        return "Truncated MIE element header"
    if header.startswith(b"~"):
        return "Non-standard file-level MIE element"
    return "Invalid MIE file-level data"


def _write_document(
    writer: Writer, stream: MieStream, output: BinaryIO, groups: Counter[str]
) -> None:
    changes = user_changes()
    more = {} if changes is None else changes.mie_groups()
    writer.choose_directories({**_MIE_MAP, **more}, "MIE")
    header = bytes((_SYNC, _group_format(writer))) + b"\x04\xfe0MIE\0\0\0\0"
    group = _Group("MIE", output, header, start=output.tell())
    _GroupWriter(writer, tag_table(f"{_PREFIX}Main"), group, stream, groups).write()


@dataclass(slots=True)
class _Group:
    """A group, and where it is written to."""

    directory: str
    output: BinaryIO
    # the headers of this group and those it is in, until there is something to write in it
    headers: bytes = b""
    # the ends of the outermost group, and of unknown ones, have the length since here
    start: int | None = None
    is_compressed: bool = False


@dataclass(slots=True)
class _Element:
    """An element of the old file. The one without a name ends the group."""

    tag: str = ""
    units: str | None = None
    code: int = 0
    length: int = 0
    header: bytes = b""
    # the value as it is in the file, if it was read
    stored: bytes | None = None


@dataclass(slots=True)
class _NewElement:
    tag: str
    rule: WriteRule
    # with its units, if the tag has some
    value: str
    format: str = "undef"
    code: int = 0
    is_directory: bool = False


class _GroupWriter:
    def __init__(
        self,
        writer: Writer,
        table: TagTable,
        group: _Group,
        stream: MieStream | None,
        groups: Counter[str],
    ) -> None:
        self._writer = writer
        self._table = table
        self._group = group
        self._stream = stream
        self._groups = groups
        self._compresses = writer.session.has_option("Compress")
        self._name, self._own_names = self._count_group()
        deleted = writer.values.deleted_groups
        names = ("MIE", table.group(1), self._name, f"MIE{groups['MIE-Main']}")
        self._is_deleted = any(name in deleted for name in names)
        self._new_tags = {rule.info.tag_id: rule for rule in writer.rules_for(table)}
        self._added = writer.directories_to_add(table, group.directory)
        self._edited = writer.directories_to_edit(table, group.directory)
        # the tags that are still to be written
        self._waiting = sorted([*self._new_tags, *self._edited])
        # the names of the last two elements, and of the last one that was deleted
        self._tag = self._last_tag = self._deleted_tag = ""

    def _count_group(self) -> tuple[str, set[str]]:
        """Return the name of this group, and all those that mean it."""
        name, groups = self._table.group(1), self._groups
        if name == "MIE-Main":
            groups[name] += 1
            document = f"MIE{groups[name]}"
            return f"{document}-Main", {name, f"{document}-Main", document}
        document = f"MIE{groups['MIE-Main']}"
        in_document = name.replace("MIE", document, 1)
        groups[in_document] += 1
        count = groups[in_document]
        full = f"{in_document}{count}"
        return full, {name, f"{name}{count}", in_document, full, document}

    def write(self) -> bool:
        """Write the group. Return whether there was something to write."""
        writer = self._writer
        writer.say(0, f"{'Creating' if self._stream is None else 'Writing'} {self._name}:")
        is_first = True
        while True:
            element = self._next_element(is_first=is_first)
            is_first = False
            if element is None or self._write_new_tags(element):
                continue
            if not element.tag:
                break
            if element.code in {_GROUP, _GROUP | LITTLE_ENDIAN}:
                self._write_old_group(element)
            else:
                self._write(element.header + self._read(element.length))
        if self._stream is not None:
            self._stream.position += element.length
        if self._group.headers:
            writer.say(0, f"Deleted {self._name} (empty)")
            return False
        self._write_end()
        return True

    # --- old elements ------------------------------------------------------------------

    def _read(self, size: int) -> bytes:
        assert self._stream is not None
        data = self._stream.read(size)
        if len(data) < size:
            raise _TooShort
        return data

    def _next_element(self, *, is_first: bool) -> _Element | None:
        """Return the next element, or ``None`` for one that is left out."""
        self._last_tag, self._tag = self._tag, ""
        if self._stream is None:
            return _Element()
        header = self._stream.read(4)
        if is_first and not header:
            self._stream = None
            return _Element()
        if len(header) < 4:
            raise _TooShort
        if not header.startswith(b"~"):
            raise _Problem("Invalid sync byte")
        element = _Element(code=header[1], length=header[3], header=header)
        self._read_name(element, header[2])
        if element.length > _LARGEST_SHORT_LENGTH:
            size = 1 << (256 - element.length)
            length = self._read(size)
            element.header += length
            element.length = get_integer(length, 0, size, self._writer.byte_order)
            if element.length > _LARGEST:
                raise _Problem(f"Can't write {element.tag} (DataLength > 2GB not yet supported)")
        is_group = element.code & 0xF0 == _GROUP
        is_free = element.code == _FREE
        if not is_free and not (self._is_deleted and element.tag and not is_group):
            return element
        self._stream.position += element.length
        free = " free" if is_free else ""
        text = f"    - {self._name}:{element.tag} ({element.length}{free} bytes)"
        self._writer.say(1, text)
        if self._is_deleted:
            self._writer.changes += 1
        return None

    def _read_name(self, element: _Element, length: int) -> None:
        if not length:
            return
        name = self._read(length)
        element.header += name
        element.tag = name.decode("latin-1")
        if element.tag < self._last_tag:
            self._writer.warn(f"MIE tag '{element.tag}' out of sequence")
        if found := re.search(r"\((.*)\)$", element.tag):
            element.tag, element.units = element.tag[: found.start()], found[1]
        self._tag = element.tag

    def _read_value(self, element: _Element) -> bytes:
        """Return the value of an old element, uncompressed."""
        element.stored = value = self._read(element.length)
        if element.code & COMPRESSED:
            inflater = zlib.decompressobj()
            try:
                value = inflater.decompress(value)
            except zlib.error as error:
                raise _Problem(f"Error inflating {element.tag}") from error
            if not inflater.eof:
                raise _Problem(f"Error inflating {element.tag}")
            element.length = len(value)
        return value

    def _text_of(self, element: _Element) -> str | None:
        """Return an old value as text. Source: sub ReadMIEValue."""
        data = self._read_value(element)
        name = FORMATS.get(element.code & ~COMPRESSED, "undef")
        kind, _, is_list = name.partition("_")
        if kind not in _TEXT_FORMATS:
            kind = "undef" if kind == "free" else kind
            value, _ = read_value(data, 0, kind, None, len(data), self._writer.byte_order)
            return None if value is None else perl_string(value)
        if kind in _WIDE_CHARACTERS:
            data = _narrow(data, _WIDE_CHARACTERS[kind], self._writer.byte_order)
        text = data.decode("latin-1")
        return text if is_list else text.partition("\0")[0]

    def _write_old_group(self, element: _Element) -> None:
        writer, order = self._writer, self._writer.byte_order
        info = writer.session.choose(self._table, element.tag)
        table, name = tag_table(f"{_PREFIX}Unknown"), ""
        if isinstance(info, TagInfo) and info.sub_directory is not None:
            table = sub_table(info, self._table)
            name = info.sub_directory.get("DirName") or info.name
        group = replace(
            self._group,
            directory=name or element.tag,
            headers=self._group.headers + _group_header(element.code, element.tag),
            # the ends of unknown groups say how much is before them
            start=None if name else 0,
        )
        writer.session.byte_order = "II" if element.code & LITTLE_ENDIAN else "MM"
        if _GroupWriter(writer, table, group, self._stream, self._groups).write():
            self._group.headers = b""
        writer.session.byte_order = order

    # --- new elements ------------------------------------------------------------------

    def _write_new_tags(self, element: _Element) -> bool:
        """Write the new tags that come before the next element, and those that replace it.

        Return whether nothing is left to do for the element.
        """
        while self._waiting and not (element.tag and self._waiting[0] > element.tag):
            tag = self._waiting.pop(0)
            if len(tag) > _LONGEST_NAME:
                self._writer.warn("Tag name too long")
                continue
            old = element if tag == element.tag else None
            if tag not in self._edited:
                step = self._write_tag(tag, old)
            elif old is None:
                step = self._create_directory(tag)
            else:
                step = self._rewrite_directory(tag, old)
            if step is not _Step.GO_ON:
                return step is _Step.ELEMENT_DONE
        return False

    def _table_of(self, tag: str) -> TagTable:
        return sub_table(self._edited[tag].info, self._table)

    def _is_group(self, tag: str) -> bool:
        """Whether a directory is written as a MIE group."""
        return table_rule(self._table_of(tag)).text("WRITE_PROC") == _WRITER

    def _create_directory(self, tag: str) -> _Step:
        if tag not in self._added:
            return _Step.GO_ON
        if not self._is_group(tag):
            directory = OldDirectory(b"", parent=self._group.directory, exists=False)
            if new := self._write_directory(tag, directory):
                self._write_new(self._new_directory(tag, new))
        elif self._compresses and not self._group.is_compressed:
            self._write_compressed_group(tag, None)
        else:
            header = _group_header(_group_format(self._writer), tag)
            group = _Group(
                self._directory_name(tag),
                self._group.output,
                self._group.headers + header,
                is_compressed=self._group.is_compressed,
            )
            table = self._table_of(tag)
            if _GroupWriter(self._writer, table, group, None, self._groups).write():
                self._group.headers = b""
        return _Step.GO_ON

    def _rewrite_directory(self, tag: str, element: _Element) -> _Step:
        is_group = element.code & ~COMPRESSED & ~LITTLE_ENDIAN == _GROUP
        if self._is_group(tag) != is_group:
            self._writer.warn(f"Tag '{element.tag}' not expected type")
            return _Step.GO_ON
        is_compressed = bool(element.code & COMPRESSED)
        if is_group and not is_compressed:
            # it is written as it is read
            return _Step.WAIT
        value = self._read_value(element)
        if is_group:
            self._write_compressed_group(tag, MieStream(value, 0))
            return _Step.ELEMENT_DONE
        assert self._stream is not None
        in_memory = self._group.is_compressed
        directory = OldDirectory(
            value,
            0,
            len(value),
            data_position=0 if in_memory else self._stream.position - len(value),
            name=self._edited[tag].info.name,
            parent=self._group.directory,
            has_address=not in_memory,
        )
        # padding does not compress, and there is no editing in place
        is_compact = is_compressed or self._compresses or in_memory
        directory.is_compact = directory.is_read_only = is_compact
        new = self._write_directory(tag, directory)
        if new != b"":
            data = value if new is None else new
            self._write_new(self._new_directory(tag, data), compresses=is_compressed)
        return _Step.ELEMENT_DONE

    def _directory_name(self, tag: str) -> str:
        info = self._edited[tag].info
        return (info.sub_directory or {}).get("DirName") or info.name

    def _new_directory(self, tag: str, data: bytes, code: int = 0) -> _NewElement:
        text = data.decode("latin-1")
        return _NewElement(tag, self._edited[tag], text, code=code, is_directory=True)

    def _write_directory(self, tag: str, directory: OldDirectory) -> bytes | None:
        # there may be more than one block of EXIF
        self._writer.processed = {}
        name = self._edited[tag].text("WriteProc")
        return self._writer.write_directory(directory, self._table_of(tag), name)

    def _write_compressed_group(self, tag: str, stream: MieStream | None) -> None:
        memory = BytesIO()
        group = _Group(self._directory_name(tag), memory, is_compressed=True)
        _GroupWriter(self._writer, self._table_of(tag), group, stream, self._groups).write()
        data = memory.getvalue()
        if len(data) <= len(_TERMINATOR):
            self._writer.say(0, f"Deleted compressed {self._name} (empty)")
            return
        code = _group_format(self._writer)
        self._write_new(self._new_directory(tag, data, code), compresses=True)

    def _write_tag(self, tag: str, element: _Element | None) -> _Step:
        """Write a tag, if it is for this group and new or allowed to replace the old one."""
        rule, writer = self._new_tags[tag], self._writer
        entry = writer.values.find(rule)
        assert entry is not None
        if entry.write_group not in self._own_names:
            return _Step.WAIT
        kept: list[NewItem] = []
        if element is not None:
            step, kept = self._replace(rule, entry, element)
            if step is not _Step.GO_ON:
                return step
        elif not entry.creates and not (
            tag == self._last_tag and (rule.info.has("List") or self._deleted_tag == tag)
        ):
            return _Step.GO_ON
        if values := [*kept, *writer.values.values(entry)]:
            if new := self._new_element(tag, rule, values):
                self._write_new(new)
        return _Step.GO_ON if element is None else _Step.ELEMENT_DONE

    def _replace(
        self, rule: WriteRule, entry: NewValue, element: _Element
    ) -> tuple[_Step, list[NewItem]]:
        """Decide what happens to an old value.

        Return the items of a list that stay, if there are any: they are written with the new
        ones at once. Otherwise the new value waits, because there may be more old ones.
        """
        writer, is_list = self._writer, rule.info.has("List")
        overwrites = -1 if is_list else writer.is_overwriting(entry)
        if not overwrites or (is_list and entry.only_creates):
            return _Step.WAIT, []
        kept: list[NewItem] = []
        shown = ""
        if overwrites < 0 or int(writer.session.option("Verbose") or 0) > 1:
            old = self._text_of(element)
            shown = old or ""
            if is_list and old is not None:
                items = _list_items(old, element.code)
                kept += [item for item in items if not writer.is_overwriting(entry, item)]
            elif overwrites < 0 and old is not None:
                overwrites = writer.is_overwriting(entry, old)
            if not overwrites:
                assert element.stored is not None
                self._write(element.header + element.stored)
                return _Step.ELEMENT_DONE, []
        elif self._stream is not None:
            self._stream.position += element.length
        if element.units is not None:
            shown += f"({element.units})"
        writer.say_value(f"- {self._name}:{rule.info.name}", shown)
        self._deleted_tag = element.tag
        writer.changes += 1
        if kept:
            return _Step.GO_ON, kept
        self._waiting.insert(0, rule.info.tag_id)
        return _Step.ELEMENT_DONE, []

    def _new_element(self, tag: str, rule: WriteRule, values: list[NewItem]) -> _NewElement:
        name = rule.text("Writable") or table_rule(self._table).text("WRITABLE")
        texts = [as_text(value) for value in values]
        text = texts[0]
        if name == "string":
            text, name = _shortest_encoding("\0".join(texts), self._writer.byte_order)
            name += "_list" if len(texts) > 1 else ""
        if name not in _CODES:
            raise _Problem(f"Bad format '{name}' for {rule.info.name}")
        return _NewElement(tag, rule, text, name, _CODES[name])

    # --- output ------------------------------------------------------------------------

    def _write(self, data: bytes) -> None:
        self._group.output.write(self._group.headers + data)
        self._group.headers = b""

    def _write_new(self, element: _NewElement, *, compresses: bool = False) -> None:
        writer, rule = self._writer, element.rule
        name, text = element.tag, element.value
        units = rule.properties.get("Units")
        if isinstance(units, list):
            if found := _WITH_UNITS.search(text):
                text, unit = found[1], found[2]
            else:
                unit = str(units[0])
                element.value += f"({unit})"
            name += f"({unit})"
        data: bytes | None = text.encode("latin-1")
        if not element.format.startswith(("utf", "string", "undef")):
            count = rule.info.number("Count")
            data = write_value(text, element.format, count, writer.byte_order)
        if data is None:
            writer.warn(f"Error writing {name}")
            return
        code = element.code
        if (compresses or self._compresses) and not self._group.is_compressed:
            compressed = _compress(data)
            saved = len(data) - len(compressed)
            how = "" if saved > 0 else " -- written uncompressed"
            writer.say(0, f"  [{name} compression saved {saved} bytes{how}]")
            if saved > 0:
                data, code = compressed, code | COMPRESSED
        size, longer = len(data), b""
        if size > _LARGEST:
            writer.warn(f"Can't write {name} (DataLength > 2GB not yet supported)")
            return
        if size > _LARGEST_SHORT_LENGTH:
            width = 2 if size <= 0xFFFF else 4
            longer = integer(size, width, writer.byte_order)
            size = 255 if width == 2 else 254
        tag = name.encode("latin-1")
        self._write(bytes((_SYNC, code, len(tag), size)) + tag + longer + data)
        if not element.is_directory:
            writer.say_value(f"+ {self._name}:{rule.info.name}", element.value)
            writer.changes += 1

    def _write_end(self) -> None:
        end = _TERMINATOR
        if self._group.start is not None:
            length = self._group.output.tell() + _LONG_TERMINATOR - self._group.start
            if length <= _LARGEST:
                order = self._writer.byte_order
                numbers = integer(length, 4, order) + bytes((_group_format(self._writer), 4))
                end = b"~\0\0\x06" + numbers
        self._write(end)


def _group_format(writer: Writer) -> int:
    return _GROUP if writer.byte_order == "MM" else _GROUP | LITTLE_ENDIAN


def _group_header(code: int, tag: str) -> bytes:
    name = tag.encode("latin-1")
    return bytes((_SYNC, code, len(name), 0)) + name


def _list_items(text: str, code: int) -> list[str]:
    if not FORMATS.get(code & ~COMPRESSED, "").endswith("_list"):
        return [text]
    return text.rstrip("\0").split("\0") if text.strip("\0") else []


def _narrow(data: bytes, width: int, order: ByteOrder) -> bytes:
    """Return UTF-16 or UTF-32 as UTF-8. Pairs of surrogates stay what they are."""
    codes = (get_integer(data, at, width, order) for at in range(0, len(data) - width + 1, width))
    text = "".join(chr(code) if code <= sys.maxunicode else "\ufffd" for code in codes)
    return text.encode("utf-8", "surrogatepass")


def _shortest_encoding(text: str, order: ByteOrder) -> tuple[str, str]:
    """Return text as it is shortest, and the name of that format."""
    data = text.encode("latin-1")
    if utf8_kind(data) <= 0:
        return text, "string"
    characters = data.decode("utf-8")
    name, encoding = ("utf16", "utf-16") if max(characters) <= "\uffff" else ("utf32", "utf-32")
    wide = characters.encode(f"{encoding}-{'be' if order == 'MM' else 'le'}")
    return (wide.decode("latin-1"), name) if len(wide) < len(data) else (text, "utf8")


def _compress(data: bytes) -> bytes:
    """Compress as Perl's Compress::Zlib does, which uses more memory than Python."""
    compressor = zlib.compressobj(memLevel=zlib.DEF_MEM_LEVEL + 1)
    return compressor.compress(data) + compressor.flush()
