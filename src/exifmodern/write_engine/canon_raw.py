"""Write CRW files, and the same structure in a JPEG segment.

Source: lib/Image/ExifTool/WriteCanonRaw.pl, subs WriteCRW and WriteCanonRaw.
"""

from __future__ import annotations

lazy import re
lazy from dataclasses import field
lazy from io import BytesIO
lazy from typing import BinaryIO

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ScalarReferenceValue,
    VmValue,
)
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import perl_truthy
lazy from exifmodern.table_engine.canon_files import CRW_DIRECTORIES, CRW_FORMATS
lazy from exifmodern.table_engine.directories import sub_table
lazy from exifmodern.table_engine.numbers import integer, write_value
lazy from exifmodern.table_engine.tables import TagInfo, TagTable, tag_table
lazy from exifmodern.table_engine.trailers import trailer_name
lazy from exifmodern.table_engine.values import FORMAT_SIZES, FileData, get_integer, read_value
lazy from exifmodern.write_engine.canon_vrd import rewrite_vrd
lazy from exifmodern.write_engine.files import copy_data
lazy from exifmodern.write_engine.groups import DirectoryMap
lazy from exifmodern.write_engine.rules import WriteRule, write_rule
lazy from exifmodern.write_engine.trailers import new_trailers, rewrite_trailers
lazy from exifmodern.write_engine.writer import OldDirectory, Writer

_TABLE = "Image::ExifTool::CanonRaw::Main"
_CRW_MAP: DirectoryMap = {"XMP": "CanonVRD", "CanonVRD": "Trailer"}
_HEADER = re.compile(rb"(II|MM).{4}HEAP(CCDR|JPGM)", re.DOTALL)
_ENTRY_SIZE, _VALUE_SIZE = 10, 8
# of a tag: its number, that its value is in the directory, and what may not be set
_NUMBER, _IS_INSIDE, _INVALID = 0x3FFF, 0x4000, 0x8000
# what writing a directory returns, as with ExifTool: an error is not the same as no data
_IS_WRITTEN = b"1"


class _FormatError(Exception):
    """The file is broken."""


def write_crw_file(writer: Writer, data: FileData, output: BinaryIO) -> bool:
    header = _HEADER.match(data[0:14])
    if header is None:
        return False
    is_crw = header[2] == b"CCDR"
    order = writer.session.byte_order = "II" if header[1] == b"II" else "MM"
    size = get_integer(data[2:6], 0, 4, order)
    if "MakerNotes" in writer.values.deleted_groups:
        if is_crw:
            writer.error("Can't delete MakerNotes from CRW")
        else:
            writer.changes += 1
        return not is_crw
    if writer.file_type == "CRW":
        writer.choose_directories(_CRW_MAP, "XMP")
    if copy_data(data, 0, size, output) < size:
        return False
    directory = CiffDirectory(b"", size, len(data) - size, file=data, parent="CRW", output=output)
    is_written = writer.write_directory(directory, tag_table(_TABLE)) == _IS_WRITTEN
    if not is_written or not _write_trailers(writer, data, directory.directory_start, output):
        writer.error("Error rewriting CRW file")
        return False
    return True


def _write_trailers(writer: Writer, data: FileData, directory_start: int, output: BinaryIO) -> bool:
    """Write the trailers, which end with a pointer to the directory as the file itself does."""
    trailers = rewrite_trailers(writer, data, 0)
    if trailers is None and trailer_name(data, len(data)):
        return False
    old = bytes(trailers.data) if trailers is not None and len(trailers.data) >= 4 else b""
    new = new_trailers(writer, ("CanonVRD",), old)
    is_added = not new and bool(writer.added.get("CanonVRD"))
    if is_added:
        new = rewrite_vrd(writer, None, 0)
    # ExifTool writes the pointer even if the new trailer is deleted at once
    if new or is_added:
        pointer = integer(directory_start, 4, writer.byte_order)
        output.write(bytes(len(new) & 1).replace(b"\0", b" ") + new[:-4] + pointer)
    return True


@dataclass(slots=True)
class CiffDirectory(OldDirectory):
    """A directory with its data, which is written to ``output`` as it is read.

    Raw files are too large to have them in memory as a whole.
    """

    output: BinaryIO = field(default_factory=BytesIO)
    # whether this is the outermost one
    is_root: bool = True
    # places of directories that were written. The inner ones know those of the others.
    seen: set[int] = field(default_factory=set)
    # what is written: its size, and where its list of entries is in it
    new_size: int = 0
    directory_start: int = 0


def write_canon_raw(writer: Writer, directory: OldDirectory, table: TagTable) -> bytes | None:
    """Write a directory to its output. Return whether that was possible, as the text of Perl."""
    if not isinstance(directory, CiffDirectory) or directory.file is None:
        return b"0"
    try:
        _CiffWriter(writer, directory, directory.file, table).write()
    except _FormatError as problem:
        if str(problem):
            writer.error(str(problem))
        return b"0"
    return _IS_WRITTEN


@dataclass(slots=True)
class _Entry:
    tag: int
    # what follows the tag, with some of the next entry
    rest: bytes
    size: int
    position: int

    @property
    def tag_id(self) -> str:
        return str(self.tag & _NUMBER)

    @property
    def kind(self) -> int:
        return self.tag >> 8 & 0x38

    @property
    def is_inside(self) -> bool:
        return bool(self.tag & _IS_INSIDE)


class _CiffWriter:
    def __init__(
        self, writer: Writer, directory: CiffDirectory, file: FileData, table: TagTable
    ) -> None:
        self._writer = writer
        self._directory = directory
        self._file = file
        self._table = table
        self._order = writer.byte_order
        self._new_tags = {rule.info.tag_id: rule for rule in writer.rules_for(table)}
        self._size = 0
        self._entries = b""
        # images may be added, but only to the outermost directory
        self._added: list[int] = []
        if directory.is_root:
            rules = self._new_tags.items()
            optional = [tag for tag, rule in rules if _is_optional(rule)]
            self._added = sorted(map(int, optional))
        self._replaced: set[str] = set()

    def write(self) -> None:
        for entry in self._old_entries():
            self._add_tag_before(entry.tag)
            if entry.tag & _INVALID:
                raise _FormatError
            self._write_entry(entry)
        self._add_tag_before(None)
        directory = self._directory
        directory.directory_start = self._size
        count = integer(len(self._entries) // _ENTRY_SIZE, 2, self._order)
        self._write(count + self._entries + self._number(self._size))
        directory.new_size = self._size

    def _old_entries(self) -> list[_Entry]:
        directory, file, order = self._directory, self._file, self._order
        end = directory.start + directory.length
        footer = file[max(0, end - 4) : end]
        if len(footer) < 4:
            raise _FormatError
        start = get_integer(footer, 0, 4, order) + directory.start
        if start in directory.seen:
            raise _FormatError(f"Double-referenced {directory.name} directory")
        directory.seen.add(start)
        count = get_integer(file[start : start + 2].ljust(2, b"\0"), 0, 2, order)
        data = file[start + 2 : start + 2 + _ENTRY_SIZE * count]
        if len(file[start : start + 2]) < 2 or len(data) < _ENTRY_SIZE * count:
            raise _FormatError
        return [
            _Entry(
                tag=get_integer(data, at, 2, order),
                rest=data[at + 2 : at + 2 + 2 * _VALUE_SIZE],
                size=get_integer(data, at + 2, 4, order),
                position=get_integer(data, at + 6, 4, order),
            )
            for at in range(0, len(data), _ENTRY_SIZE)
        ]

    # --- output ------------------------------------------------------------------------

    def _number(self, value: int) -> bytes:
        return integer(value, 4, self._order)

    def _write(self, data: bytes) -> None:
        self._directory.output.write(data)
        self._size += len(data)

    def _add_entry(self, tag: int, size: int, position: int) -> None:
        entry = integer(tag, 2, self._order) + self._number(size) + self._number(position)
        self._entries += entry

    # --- tags --------------------------------------------------------------------------

    def _add_tag_before(self, tag: int | None) -> None:
        """Add one of the new images, if it belongs before the next tag, or at the end."""
        if not self._added or (tag is not None and tag < self._added[0]):
            return
        number = self._added.pop(0)
        rule = self._new_tags[str(number)]
        self._replaced.add(str(number))
        value = self._writer.new_value(rule)
        if not isinstance(value, str):
            return
        data = value.encode("latin-1")
        # some programs of Canon cannot read an image with an odd length
        data += bytes(len(data) & 1)
        self._add_entry(number, len(data), self._size)
        self._write(data)
        self._writer.say(1, f"    + CanonRaw:{rule.info.name}")
        self._writer.changes += 1

    def _write_entry(self, entry: _Entry) -> None:
        choice = self._writer.session.choose(self._table, entry.tag_id)
        info = choice if isinstance(choice, TagInfo) else None
        if entry.kind in CRW_DIRECTORIES and not entry.is_inside:
            self._write_directory(entry, info)
            return
        old = entry.rest[:_VALUE_SIZE]
        if not entry.is_inside:
            if entry.position + entry.size > self._directory.length:
                raise _FormatError
            start = self._directory.start + entry.position
            old = self._file[start : start + entry.size]
            if len(old) < entry.size:
                raise _FormatError
        value = old
        if info is not None and (info.sub_directory or {}).get("TagTable"):
            value = self._rewritten(info, old)
        elif info is not None and entry.tag_id in self._new_tags:
            if entry.tag_id in self._replaced:
                self._writer.say(1, f"    - CanonRaw:{info.name}")
                self._writer.changes += 1
                return
            value = self._changed(entry, info, old)
        if entry.is_inside:
            # ExifTool fills up a short value with what is there after it, even in the next entry
            missing = max(0, _VALUE_SIZE - len(value))
            value = value[:_VALUE_SIZE] + entry.rest[missing : 2 * missing]
            self._entries += integer(entry.tag, 2, self._order) + value
            return
        size, more = entry.size, len(value) - entry.size
        if more and info is not None and write_rule(info).text("Writable") == "resize":
            size += more
        elif more > 0:
            value += bytes(more)
        value += bytes(size & 1)
        self._add_entry(entry.tag, size, self._size)
        self._write(value)

    def _write_directory(self, entry: _Entry, info: TagInfo | None) -> None:
        outer = self._directory
        inner = CiffDirectory(
            b"",
            outer.start + entry.position,
            entry.size,
            name=info.name if info is not None else f"CanonRaw_0x{int(entry.tag_id):04x}",
            parent=outer.name,
            file=self._file,
            output=outer.output,
            is_root=False,
            seen=outer.seen,
        )
        if self._writer.write_directory(inner, self._table) != _IS_WRITTEN:
            raise _FormatError
        self._add_entry(entry.tag, inner.new_size, self._size)
        self._size += inner.new_size

    def _rewritten(self, info: TagInfo, data: bytes) -> bytes:
        """Return a block of data that has a table of its own."""
        writer, details = self._writer, info.sub_directory or {}
        validate = details.get("Validate")
        if validate and not self._is_valid(validate, data):
            writer.warn(f"Invalid {info.name} data")
            return data
        directory = OldDirectory(data, 0, len(data), parent=self._directory.name)
        return writer.write_directory(directory, sub_table(info, self._table)) or data

    def _is_valid(self, expression: str, data: bytes) -> bool:
        inputs: dict[str, VmValue] = {
            "$dirData": ScalarReferenceValue(data.decode("latin-1")),
            "$subdirStart": 0,
            "$size": len(data),
        }
        return perl_truthy(self._writer.session.evaluate(expression, inputs))

    def _changed(self, entry: _Entry, info: TagInfo, data: bytes) -> bytes:
        """Return the new value of a tag, or the old one if it stays."""
        writer = self._writer
        name = info.text("Format") or CRW_FORMATS.get(entry.kind, "")
        count = info.number("Count")
        if entry.is_inside and not count and name and name != "string":
            count = 1
        old: VmValue = data.decode("latin-1")
        if name:
            count = count or len(data) // FORMAT_SIZES.get(name, 1)
            old, _ = read_value(data, 0, name, count, len(data), self._order)
        change = writer.values.find(write_rule(info))
        if not writer.is_overwriting(change, old):
            return data
        value = writer.values.value(change)
        if not isinstance(value, str):
            return data
        new = write_value(value, name, count, self._order) if name else value.encode("latin-1")
        if new is None:
            return data
        writer.changes += 1
        writer.say_value(f"- CanonRaw:{info.name}", old)
        writer.say_value(f"+ CanonRaw:{info.name}", value)
        return new


def _is_optional(rule: WriteRule) -> bool:
    return rule.defines("Permanent") and not rule.has("Permanent")
