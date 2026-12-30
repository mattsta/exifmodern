"""Read the entries of an image file directory (IFD) that is written again.

This is stricter than reading for tags: what is not understood must not get lost. Source:
lib/Image/ExifTool/WriteExif.pl, sub WriteExif, with SortIFD, GetOffList, ValidateIFD and ExifErr.
"""

from __future__ import annotations

lazy import re
lazy from dataclasses import replace
lazy from itertools import pairwise

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.perl_text import upper_first
lazy from exifmodern.table_engine.exif_directory import (
    FORMAT_NAMES,
    FORMAT_NUMBERS,
    INTEGER_FORMATS,
)
lazy from exifmodern.table_engine.leica import LeicaTrailer
lazy from exifmodern.table_engine.maker_notes import OffsetCorrection
lazy from exifmodern.table_engine.session import Choice
lazy from exifmodern.table_engine.tables import TagInfo, TagTable
lazy from exifmodern.table_engine.values import FORMAT_SIZES, RawValue, get_integer, read_value
lazy from exifmodern.write_engine.rules import write_rule
lazy from exifmodern.write_engine.writer import ImageBlock, OldDirectory, Writer

ENTRY_SIZE = 12
# a preview image that has to be read from the end of the file, which is not possible here
LOAD_PREVIEW = b"LOAD_PREVIEW"
_LARGEST_FORMAT = 13
_UTF8_FORMAT, _APPLE_FORMAT = 129, 16
# larger values are copied from file to file
_LARGEST_IN_MEMORY = 10 * 1024 * 1024
_PREVIEW_START = re.compile(rb"\xff\xd8\xff|(.|.{33})\xd8\xff\xdb", re.DOTALL)


class Abandoned(Exception):
    """A directory cannot be written, or it is left out if ``result`` is empty data."""

    def __init__(self, result: bytes | None = None) -> None:
        super().__init__(result)
        self.result = result


class _Dropped(Exception):
    """An entry is left out."""


@dataclass(slots=True)
class OldEntry:
    tag_id: int
    format_number: int
    count: int
    size: int
    value: bytes
    # what the value is in, where that is, and where the value begins there
    data: bytes
    data_position: int
    start: int
    info: TagInfo | None = None
    # how to read the value, if that is not its format in the file
    read_format: str = ""
    read_count: int = 0
    # set if the value is only copied later
    block: ImageBlock | None = None
    # where it is in the directory, counted from 0
    index: int = 0
    # another entry before it has the same ID
    is_duplicate: bool = False

    @property
    def format_name(self) -> str:
        return FORMAT_NAMES[self.format_number]


class OldIfd:
    """The entries of one directory, one after the other."""

    def __init__(
        self,
        writer: Writer,
        directory: OldDirectory,
        table: TagTable,
        name: str,
        *,
        copies_large_values: bool,
    ) -> None:
        self._writer = writer
        self._session = writer.session
        self._table = table
        self._in_maker_notes = table.group(0) == "MakerNotes"
        self._copies_large_values = copies_large_values
        self.name = name
        self.directory = directory
        self.count = 0
        self.end = directory.start
        self.is_unsorted = False
        self.ids: set[int] = set()
        self.ignored = self.fixed = 0
        self._index = 0
        self._last_id = -1
        self._correction: OffsetCorrection | None = None
        self._offsets: list[int] | None = None
        self._load()

    # --- the directory -----------------------------------------------------------------

    def _integer(self, position: int, size: int) -> int:
        return get_integer(self.directory.data, position, size, self._session.byte_order)

    def _load(self) -> None:
        """Make sure that the whole directory is in memory, and look at it."""
        writer, directory = self._writer, self.directory
        start, size = directory.start, len(directory.data)
        is_outside = start < 0 or start > size - 2
        if not is_outside and self._length >= 2:
            is_outside = start + 2 + ENTRY_SIZE * self._integer(start, 2) > size
        if is_outside and directory.file is not None:
            self._load_from_file()
        elif is_outside and self._length and start + 4 >= size:
            is_lenient = self._session.has_option("IgnoreMinorErrors")
            writer.error(f"{'Deleted bad' if is_lenient else 'Bad'} {self.name} directory", 1)
        start, size = self.directory.start, len(self.directory.data)
        self.end = start
        if start + 4 >= size:
            return
        self.count = self._integer(start, 2)
        self.end = start + 2 + ENTRY_SIZE * self.count
        if self.end > size:
            result = exif_error(writer, self._table, f"Truncated {self.name} directory")
            self.count = (size - start - 2) // ENTRY_SIZE
            if not self.count or result is None:
                raise Abandoned
        self._look_at_order()

    @property
    def _length(self) -> int:
        return self.directory.length or len(self.directory.data) - self.directory.start

    def _load_from_file(self) -> None:
        directory, file = self.directory, self.directory.file
        assert file is not None
        offset = directory.start + directory.data_position
        place = offset + directory.base
        start = file[place : place + 2] if place >= 0 else b""
        if len(start) < 2:
            self._abandon(f"Bad IFD or truncated file in {self.name}")
        size = ENTRY_SIZE * get_integer(start, 0, 2, self._session.byte_order)
        # with the pointer to the next directory if there is one
        data = file[place : place + 2 + size + 4]
        if len(data) < 2 + size:
            self._abandon(f"Error reading {self.name}")
        self.directory = replace(
            directory, data=data, start=0, length=len(data), data_position=offset
        )
        if len(data) == size + 6 and (directory.has_chain or data.endswith(bytes(4))):
            size += 4
        update_tiff_end(self._writer, place + 2 + size)

    def _abandon(self, problem: str) -> None:
        raise Abandoned(exif_error(self._writer, self._table, problem))

    def _look_at_order(self) -> None:
        start = self.directory.start + 2
        has_zero = self._table.defines("0")
        ids = [self._integer(start + ENTRY_SIZE * index, 2) for index in range(self.count)]
        self.ids = set(ids)
        self.is_unsorted = any(
            tag_id < previous and (tag_id or has_zero) for previous, tag_id in pairwise(ids)
        )
        if self.is_unsorted and not (self._in_maker_notes or self._writer.raw_level):
            self._sort(ids, has_zero=has_zero)
            self._writer.warn(f"Entries in {self.name} were out of sequence. Fixed.", 1)
            self.is_unsorted = False

    def _sort(self, ids: list[int], *, has_zero: bool) -> None:
        """Sort the entries by their IDs, with empty ones at the end. Source: sub SortIFD."""
        start = self.directory.start + 2
        data = self.directory.data
        last = 0x10000
        keys = [
            tag_id if tag_id or not index or has_zero else last for index, tag_id in enumerate(ids)
        ]
        order = sorted(range(len(ids)), key=lambda index: keys[index])
        entries = b"".join(
            data[start + ENTRY_SIZE * index : start + ENTRY_SIZE * (index + 1)] for index in order
        )
        data = data[:start] + entries + data[start + len(entries) :]
        self.directory = replace(self.directory, data=data)

    def drop_last(self) -> None:
        """Leave out the last entry, which some cameras count but do not write."""
        self.count -= 1
        self.end -= ENTRY_SIZE
        self.ignored = 1

    def last_format(self) -> int:
        return self._integer(self.end - ENTRY_SIZE + 2, 2)

    @property
    def next_offset(self) -> int:
        """The offset of the directory that follows this one, or 0."""
        has_pointer = self.end + 4 <= len(self.directory.data)
        return self._integer(self.end, 4) if has_pointer else 0

    # --- the entries -------------------------------------------------------------------

    def next_entry(self) -> OldEntry | bytes | None:
        """Return the next entry, or the bytes of one that is kept as it is, or ``None``."""
        while self._index < self.count:
            index = self._index
            position = self.directory.start + 2 + ENTRY_SIZE * index
            self._index += 1
            tag_id, format_number = self._integer(position, 2), self._integer(position + 2, 2)
            count = self._integer(position + 4, 4)
            if not self._is_known_format(format_number):
                kept = self._bad_entry(index, position, format_number, count)
                if kept:
                    return kept
                continue
            try:
                return self._read_entry(index, position, tag_id, format_number, count)
            except _Dropped:
                continue
        return None

    def _is_known_format(self, number: int) -> bool:
        if 1 <= number <= _LARGEST_FORMAT or number == _UTF8_FORMAT:
            return True
        make = self._session.text("Make")
        return number == _APPLE_FORMAT and make == "Apple" and self._in_maker_notes

    def _bad_entry(self, index: int, position: int, format_number: int, count: int) -> bytes:
        """Return an entry to keep that makes no sense, or nothing to leave it out."""
        make, directory = self._session.text("Make"), self.directory
        problem = f"Bad format ({format_number}) for {self.name} entry {index}"
        is_kodak = "KODAK" in make.upper() and directory.name_in_table == "SubIFD3"
        is_sony = make == "SONY" and self.count == 12 and index >= 8
        if directory.name == "MakerNotes" and (is_kodak or is_sony):
            self._writer.warn(problem, 1)
            return directory.data[position : position + ENTRY_SIZE]
        if format_number or not index or count:
            self._abandon(problem)
        self.ignored += 1
        # offsets that are not moved need a directory of the same size
        return bytes(ENTRY_SIZE) if directory.fix_base else b""

    def _read_entry(
        self, index: int, position: int, tag_id: int, format_number: int, count: int
    ) -> OldEntry:
        directory = self.directory
        info, is_open = self._info(tag_id)
        format_size = FORMAT_SIZES[FORMAT_NAMES[format_number]]
        if count < 2 and info is not None and info.has("FixCount"):
            count = self._fixed_count(position, count, format_size)
        entry = OldEntry(
            tag_id=tag_id,
            format_number=format_number,
            count=count,
            size=count * format_size,
            value=b"",
            data=directory.data,
            data_position=directory.data_position,
            start=position + 8,
            info=info,
            index=index,
        )
        if entry.size > 4:
            self._follow_pointer(entry, index, position, may_need_value=is_open)
        else:
            entry.value = directory.data[entry.start : entry.start + entry.size]
        if is_open and entry.info is None:
            entry.info, _ = self._info(tag_id, entry)
        self._check_format(entry)
        self._check_order(entry)
        self._last_id = tag_id
        return entry

    def _info(
        self, tag_id: int, entry: OldEntry | None = None, *, with_unknown: bool = True
    ) -> tuple[TagInfo | None, bool]:
        """Return the tag for an ID, and whether that depends on its value.

        Unknown tags usually count, because some of them are to be dropped.
        """
        key = str(tag_id)
        infos = self._table.tags(key)
        if len(infos) == 1 and not infos[0].text("Condition"):
            return infos[0], False
        options = self._session.options
        unknown = options.get("Unknown")
        options["Unknown"] = 1 if with_unknown else unknown
        try:
            if entry is None:
                choice = self._session.choose(self._table, key)
            else:
                text = entry.value.decode("latin-1")
                choice = self._session.choose(
                    self._table, key, text, entry.format_name, entry.count
                )
        finally:
            options["Unknown"] = unknown
        return choice if isinstance(choice, TagInfo) else None, choice is Choice.NEEDS_VALUE

    def _fixed_count(self, position: int, count: int, format_size: int) -> int:
        """Work out a wrong count from where the next value starts. Source: sub GetOffList."""
        directory = self.directory
        if self._offsets is None:
            # ExifTool reads 16 bits of each offset, and sorts them as text
            end = self.end + directory.data_position
            found = set()
            for index in range(self.count):
                entry = directory.start + 2 + ENTRY_SIZE * index
                kind = self._integer(entry + 2, 2)
                if not 1 <= kind <= _LARGEST_FORMAT:
                    continue
                size = FORMAT_SIZES[FORMAT_NAMES[kind]] * self._integer(entry + 4, 2)
                infos = self._table.tags(str(self._integer(entry, 2)))
                if size <= 4 and not (len(infos) == 1 and infos[0].has("FixCount")):
                    continue
                offset = self._integer(entry + 8, 2)
                if offset >= end:
                    found.add(offset)
            self._offsets = sorted(found, key=str)
        offset = self._integer(position + 8, 4)
        if offset not in self._offsets[:-1]:
            return count
        following = self._offsets[self._offsets.index(offset) + 1]
        fixed = int((following - offset) / format_size)
        self.fixed += fixed != count
        return fixed

    def _follow_pointer(
        self, entry: OldEntry, index: int, position: int, *, may_need_value: bool
    ) -> None:
        """Find a value that does not fit into its entry."""
        directory, writer = self.directory, self._writer
        pointer = self._integer(entry.start, 4)
        if directory.fix_offsets:
            pointer = self._fixed_offset(entry, pointer)
        is_suspect = pointer < 8
        infos = self._table.tags(str(entry.tag_id))
        if directory.entry_based or (len(infos) == 1 and infos[0].has("EntryBased")):
            pointer += position
        else:
            pointer -= directory.data_position
        if pointer < self.end and pointer + entry.size > directory.start:
            is_suspect = True
        entry.start = pointer
        if pointer < 0 or pointer + entry.size > len(directory.data):
            self._read_from_file(entry, index, pointer, may_need_value=may_need_value)
        else:
            entry.value = directory.data[pointer : pointer + entry.size]
        if is_suspect:
            problem = f"Suspicious {self.name} offset for {_label(entry)}"
            if self._in_maker_notes:
                writer.warn(problem, 1)
            elif writer.error(problem, 1):
                raise Abandoned

    def _fixed_offset(self, entry: OldEntry, pointer: int) -> int:
        directory = self.directory
        if self._correction is None:
            end = directory.data_position + self.end + 4
            self._correction = OffsetCorrection(self._session, directory.fix_offsets, end)
        fixed = self._correction.corrected(pointer, entry.size, entry.tag_id, is_writing=True)
        if fixed is not None:
            return fixed
        if not self._writer.drops_tags:
            problem = f"Bad {self.name} offset for {_label(entry)}"
            if self._writer.error(problem, int(self._in_maker_notes)):
                raise Abandoned
        raise _Dropped

    def _read_from_file(
        self, entry: OldEntry, index: int, pointer: int, *, may_need_value: bool
    ) -> None:
        """Read a value that is outside the data in memory."""
        writer, directory = self._writer, self.directory
        info = entry.info
        if info is None and may_need_value:
            info, _ = self._info(entry.tag_id, entry, with_unknown=False)
        label = _label(entry) if info is None else info.name
        place = directory.base + pointer + directory.data_position
        if directory.file is None:
            if label == "PreviewImage" and self._read_preview(entry, info, place):
                return
            if info is not None and info.has("LeicaTrailer"):
                writer.leica_trailer = LeicaTrailer(info, place, entry.size)
                entry.info = replace(
                    info, sub_directory=None, properties={**info.properties, "MakerNotes": ""}
                )
                self._keep_invalid_preview(entry)
                return
        known = entry.info
        # a tag that depends on the value may be a directory
        is_large = entry.size > _LARGEST_IN_MEMORY and self._copies_large_values
        is_large = is_large and not may_need_value
        if is_large and (known is None or known.sub_directory is None or known.has("ReadFromRAF")):
            entry.block = ImageBlock(place, entry.size, entry.size & 1)
        elif directory.file is None:
            if writer.error(f"Bad {self.name} offset for {label}", int(self._in_maker_notes)):
                raise Abandoned
            raise _Dropped
        else:
            entry.value = directory.file[place : place + entry.size] if place >= 0 else b""
            if len(entry.value) < entry.size:
                self._handle_truncated(entry, index)
        update_tiff_end(writer, place + entry.size)
        entry.data, entry.data_position = entry.value, pointer + directory.data_position
        entry.start = 0

    def _handle_truncated(self, entry: OldEntry, index: int) -> None:
        problem = f"Error reading value for {self.name} entry {index}, ID 0x{entry.tag_id:04x}"
        is_allowed = False
        if entry.info is not None and not entry.info.unknown:
            problem += f" {entry.info.name}"
            is_allowed = entry.info.has("TruncateOK")
        if self._writer.error(problem, int(self._in_maker_notes or is_allowed)):
            raise Abandoned
        if not is_allowed:
            raise _Dropped

    def _read_preview(self, entry: OldEntry, info: TagInfo | None, place: int) -> bool:
        """Read a preview that is after the end of a JPEG image. It may turn out to be none."""
        file = self._session.file
        if file is not None:
            if info is not None and (change := info.text("ChangeBase")):
                inputs = {
                    "$dirStart": self.directory.start,
                    "$dataPos": self.directory.data_position,
                }
                place += self._session.number(change, inputs) or 0
            value = file[place : place + entry.size] if place >= 0 else b""
            if len(value) == entry.size and _PREVIEW_START.match(value):
                entry.value = entry.data = value
                entry.data_position = place - self.directory.base
                entry.start = 0
                return True
        self._keep_invalid_preview(entry)
        return True

    def _keep_invalid_preview(self, entry: OldEntry) -> None:
        entry.value = LOAD_PREVIEW
        if self._writer.file_type != "JPEG":
            entry.value = b"none"
            entry.size = len(entry.value)
        entry.data, entry.data_position = entry.value, self.directory.data_position
        entry.start = 0

    # --- checks ------------------------------------------------------------------------

    def _check_format(self, entry: OldEntry) -> None:
        """Find out how to read a value, and leave out what cannot be right."""
        writer, info, name = self._writer, entry.info, entry.format_name
        entry.read_format, entry.read_count = name, entry.count
        minor = int(self._in_maker_notes)
        if name in {"ifd", "ifd64"} and (info is None or not info.has("SubIFD")):
            writer.error(f"{self.name} tag 0x{entry.tag_id:04x} IFD format not handled", minor)
        if info is None:
            return
        if (info.has("IsOffset") or info.has("SubIFD")) and name not in INTEGER_FORMATS:
            writer.error(f"Invalid format ({name}) for {self.name} {info.name}", minor)
            raise _Dropped
        limit = write_rule(info).number("Drop")
        if limit and writer.drops_tags and (limit == 1 or limit < entry.size):
            raise _Dropped
        if not (own := info.text("Format")):
            return
        if own in FORMAT_NUMBERS:
            entry.read_format = own
        if size := info.number("FixedSize"):
            entry.size = size
            entry.value = entry.data[entry.start : entry.start + size]
        entry.read_count = entry.size // FORMAT_SIZES[entry.read_format]

    def _check_order(self, entry: OldEntry) -> None:
        if entry.tag_id > self._last_id or self._in_maker_notes or self._writer.raw_level:
            return
        label = f"tag 0x{entry.tag_id:x}" if entry.info is None else f"{entry.info.name} tag"
        if entry.tag_id == self._last_id:
            self._writer.warn(f"Duplicate {label} in {self.name}")
            entry.is_duplicate = True
        else:
            label = upper_first(label)
            self._writer.warn(f"{label} out of sequence in {self.name}")

    def read(self, entry: OldEntry) -> RawValue | None:
        """Return the value of an entry as it is read."""
        if len(entry.value) < entry.size:
            return ""
        order = self._session.byte_order
        return read_value(entry.value, 0, entry.read_format, entry.read_count, entry.size, order)[0]


def _label(entry: OldEntry) -> str:
    return f"tag 0x{entry.tag_id:04x}" if entry.info is None else entry.info.name


def update_tiff_end(writer: Writer, end: int) -> None:
    """Remember the end of what a TIFF file uses. What follows is a trailer."""
    if writer.tiff_end is not None:
        writer.tiff_end = max(writer.tiff_end, end)


def exif_error(writer: Writer, table: TagTable, problem: str) -> bytes | None:
    """Store an error. Return no data if the directory may be dropped. Source: sub ExifErr."""
    minor = int(table.group(0) == "MakerNotes" or writer.file_type == "MOV")
    if table.variables.get("MINOR_ERRORS"):
        if minor and writer.warn(f"{problem}. IFD dropped."):
            return b""
        minor = 1
    return None if writer.error(problem, minor) else b""


def is_valid_ifd(writer: Writer, directory: OldDirectory, start: int) -> bool:
    """Look at a directory in the file before it is taken for one. Source: sub ValidateIFD."""
    file, order = directory.file, writer.byte_order
    place = start + directory.data_position + directory.base
    if file is None or place < 0:
        return False
    count = get_integer(file[place : place + 2], 0, 2, order)
    size = ENTRY_SIZE * count
    data = file[place + 2 : place + 2 + size]
    if not 1 < count < 64 or len(data) < size:
        return False
    last = -1
    for position in range(0, size, ENTRY_SIZE):
        tag_id = get_integer(data, position, 2, order)
        number = get_integer(data, position + 2, 2, order)
        if tag_id <= last or not 1 <= number <= _LARGEST_FORMAT:
            return False
        if not get_integer(data, position + 4, 4, order):
            return False
        last = tag_id
    return True
