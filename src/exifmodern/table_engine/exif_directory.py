"""Read image file directories: EXIF, GPS and most maker notes.

Source: ../exiftool/lib/Image/ExifTool/Exif.pm, sub ProcessExif.
"""

from __future__ import annotations

lazy import re
lazy from dataclasses import replace
lazy from itertools import pairwise

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.perl_text import upper_first
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ScalarReferenceValue,
)
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import to_integer
lazy from exifmodern.safe_expression.vm import perl_string, perl_truthy
lazy from exifmodern.table_engine.charsets import decode_text
lazy from exifmodern.table_engine.directories import (
    Directory,
    process_directory,
    sub_directory_order,
    sub_table,
)
lazy from exifmodern.table_engine.exif_page import (
    ShownEntry,
    show_directory,
    show_entry,
    show_invalid_entry,
    show_tiff_header,
)
lazy from exifmodern.table_engine.file_page import FilePage
lazy from exifmodern.table_engine.leica import LeicaTrailer
lazy from exifmodern.table_engine.maker_notes import OffsetCorrection, fix_base
lazy from exifmodern.table_engine.numbers import words
lazy from exifmodern.table_engine.session import Choice, Session
lazy from exifmodern.table_engine.tables import TagInfo, TagTable, new_tag_info
lazy from exifmodern.table_engine.validation import VALUES_FOR_SIZES, DirectoryCheck
lazy from exifmodern.table_engine.values import (
    FORMAT_SIZES,
    ByteOrder,
    FileData,
    RawValue,
    get_integer,
    read_value,
)
lazy from exifmodern.table_engine.verbose import VerboseOutput
lazy from exifmodern.write_engine.rebuilt_notes import is_rebuilt, rebuild_maker_notes

FORMAT_NAMES = {
    1: "int8u",
    2: "string",
    3: "int16u",
    4: "int32u",
    5: "rational64u",
    6: "int8s",
    7: "undef",
    8: "int16s",
    9: "int32s",
    10: "rational64s",
    11: "float",
    12: "double",
    13: "ifd",
    14: "unicode",
    15: "complex",
    16: "int64u",
    17: "int64s",
    18: "ifd64",
    129: "utf8",
}
FORMAT_NUMBERS = {name: number for number, name in FORMAT_NAMES.items()} | {"binary": 7}
INTEGER_FORMATS = frozenset(
    {"int8u", "int16u", "int32u", "int8s", "int16s", "int32s", "ifd", "int64u", "int64s", "ifd64"}
)
_TEXT_FORMATS = frozenset({"undef", "string", "binary"})
_DIRECTORY_FORMATS = frozenset({FORMAT_NUMBERS["ifd"], FORMAT_NUMBERS["ifd64"]})
_BINARY_LIMIT = 10 * 1024 * 1024
_MAX_WARNINGS = 10
TIFF_HEADER_SIZE, PROFILE_MAGIC = 8, 0x4352
_MAX_VALUE_SIZE = 0x7FFFFFFF
_MAX_CONDITION_BYTES = 128
_LARGE_COUNT, _EXCESSIVE_COUNT, _MINOR_COUNT = 500, 100_000, 2_000_000
_EXIF_TABLE = "Image::ExifTool::Exif::Main"
_TRANSFER_FUNCTION_COUNT = 196_608
_MAX_PLAUSIBLE_ENTRIES = 64


_TYPES_WITH_STANDARD_EXIF = frozenset({"JPEG", "TIFF", "PSD"})
_STANDARD_EXIF_PATHS = frozenset({"JPEG-APP1-IFD0", "TIFF-IFD0", "PSD-EXIFInfo-IFD0"})


def process_exif(session: Session, directory: Directory, table: TagTable) -> bool:
    if session.checks_places and directory.name == "IFD0" and table.name == _EXIF_TABLE:
        if session.text("FILE_TYPE") in _TYPES_WITH_STANDARD_EXIF:
            if session.is_in_place("EXIF", _STANDARD_EXIF_PATHS):
                if not session.text("DOC_NUM"):
                    session.note_standard_block("EXIF")
            elif session.uses_mwg:
                return False
    is_in_exif = directory.name == "MakerNotes" and directory.parent == "ExifIFD"
    if is_in_exif and session.text("FileType") == "CR3":
        session.warn("MakerNotes shouldn't exist ExifIFD of CR3 image", 1)
    if directory.name == "EXIF":
        directory.name = "IFD0"
        session.fields["DIR_NAME"] = "IFD0"
    if directory.follows_links is None and directory.name in {"IFD0", "SubIFD"}:
        directory.follows_links = True
    reader = _ExifReader(session, directory, table)
    first_base = directory.base
    if directory.is_maker_note and session.text("ExifByteOrder") not in {"", session.byte_order}:
        session.add_extra_tag("MakerNoteByteOrder", session.byte_order)
    if not reader.locate_entries():
        return False
    if directory.is_maker_note:
        fix_base(session, directory)
    if session.page is not None:
        reader.show_directory(session.page)
    reader.drop_invalid_canon_entry()
    reader.first_base = first_base
    success = reader.read_entries()
    if success:
        reader.finish_places()
    if directory.follows_links and success:
        success = reader.read_linked_directories()
    return success


def process_tiff_ifd(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read a camera profile, which has a header like that of a TIFF file.

    Source: WriteExif.pl, sub ProcessTiffIFD.
    """
    base, file = directory.base, directory.file
    head = file[base : base + TIFF_HEADER_SIZE] if file is not None and base >= 0 else b""
    if len(head) < TIFF_HEADER_SIZE:
        return False
    order: ByteOrder = "II" if head.startswith(b"II") else "MM"
    if head[:2] not in {b"II", b"MM"} or get_integer(head, 2, 2, order) != PROFILE_MAGIC:
        session.warn(f"Invalid {directory.name} header")
        return False
    session.byte_order, start = order, get_integer(head, 4, 4, order)
    if session.page is not None:
        show_tiff_header(session.page, head, base, directory.name, directory.name)
    inner = Directory(
        data=head,
        start=start,
        length=len(head) - start,
        base=base,
        name=directory.name,
        parent=directory.parent,
        file=file,
    )
    return process_exif(session, inner, table)


@dataclass(slots=True)
class _Entry:
    """One directory entry. ``data[start:start + size]`` is its value."""

    # the definition, or why there is none yet
    choice: TagInfo | Choice

    index: int
    tag_id: int
    format: int
    count: int
    size: int
    position: int
    data: bytes
    data_position: int
    start: int
    read_size: int
    # for verbose output, the format and count in the directory, if others are used
    declared: str = ""
    is_bad: bool = False
    # a bad value has some if it was read from a file that ends too early
    has_data: bool = True
    # its value cannot be read from the file, and ExifTool stops there
    ends_directory: bool = False
    # on the page of -htmlDump, what its value leads to
    offset_name: str = ""


class _ExifReader:
    def __init__(self, session: Session, directory: Directory, table: TagTable) -> None:
        self._session = session
        self._directory = directory
        self._table = table
        self._in_maker_notes = table.group(0) == "MakerNotes"
        self._is_exif = table.name == _EXIF_TABLE
        self._count = 0
        self._end = 0
        self._warnings = 0
        # before any correction of the offsets
        self.first_base = directory.base
        # of the last directory inside this one
        self._inner_order: ByteOrder = session.byte_order
        # where images are, and their sizes
        self._places: dict[str, tuple[TagInfo, str]] = {}
        self._check: DirectoryCheck | None = None
        if session.validation is not None:
            self._check = DirectoryCheck(session.validation, is_strict=not self._in_maker_notes)
        # to check or to show a directory, ExifTool goes on where it stops otherwise
        self._is_thorough = (
            session.validation is not None
            or session.verbose is not None
            or session.page is not None
        )
        # the tag before this one, for verbose output
        self._last_id = -1
        self._correction: OffsetCorrection | None = None

    # --- finding the entries ----------------------------------------------------

    def locate_entries(self) -> bool:
        directory, size = self._directory, 0
        start, available = directory.start, len(directory.data)
        if 0 <= start <= available - 2:
            self._count = self._integer(start, 2)
            size = 2 + 12 * self._count
            if size > directory.length:
                is_whole_file = directory.file is not None and not directory.data_position
                is_told = self._session.verbose is not None or self._check is not None
                if is_told and not (directory.is_sub_ifd or is_whole_file):
                    missing = size - directory.length
                    self._warn_outside(
                        f"Short directory size for {self._label} (missing {missing} bytes)"
                    )
                if start + size > available:
                    size = 0
        if not size and not self._load_from_file():
            self._warn(f"Bad {self._label} directory")
            usable = self._in_maker_notes and directory.length >= 14 and start >= 0
            if not usable or start + directory.length > available:
                return False
            # read what there is
            self._count = (directory.length - 2) // 12
            count = self._count.to_bytes(2, "little" if self._session.byte_order == "II" else "big")
            directory.data = directory.data[:start] + count + directory.data[start + 2 :]
        self._end = directory.start + 2 + 12 * self._count
        # what it has is on the page, if there is one
        if (verbose := self._session.verbose) is not None and self._session.page is None:
            verbose.directory(directory.name, self._count, order=self._session.byte_order)
        # there may be no link to a next directory, but nothing else can be missing
        if (rest := len(directory.data) - self._end) < 4 and rest not in {0, 2}:
            self._warn(f"Illegal {self._label} directory size ({self._count} entries)", 0)
            return False
        return True

    def show_directory(self, page: FilePage) -> None:
        data, end = self._directory.data, self._end
        link = self._integer(end, 4) if len(data) - end >= 4 else None
        self._directory.link_name = show_directory(
            page, self._directory, self._label, self._count, link
        )

    @property
    def _label(self) -> str:
        directory = self._directory
        is_named = directory.tag_name and not directory.tag_name.startswith("MakerNote")
        return directory.tag_name if self._in_maker_notes and is_named else directory.name

    def _load_from_file(self) -> bool:
        directory = self._directory
        offset = directory.start + directory.data_position
        begin = offset + directory.base
        if directory.file is None or begin < 0:
            return False
        head = directory.file[begin : begin + 2]
        if len(head) < 2:
            return False
        count = get_integer(head, 0, 2, self._session.byte_order)
        data = directory.file[begin : begin + 2 + 12 * count + 4]
        if len(data) < 2 + 12 * count:
            return False
        directory.data, directory.data_position = data, offset
        directory.start, directory.length = 0, len(data)
        self._count = count
        return True

    def drop_invalid_canon_entry(self) -> None:
        """The last maker note entry of the EOS 40D is not valid."""
        if self._in_maker_notes and self._count and self._session.text("Model") == "Canon EOS 40D":
            entry = self._directory.start + 2 + 12 * (self._count - 1)
            number = self._integer(entry + 2, 2)
            if not 1 <= number <= 13:
                if self._session.page is not None:
                    show_invalid_entry(self._session.page, self._directory, entry, number)
                self._count -= 1
                self._end -= 12

    def _integer(self, offset: int, length: int) -> int:
        return get_integer(self._directory.data, offset, length, self._session.byte_order)

    def _warn(self, message: str, minor: int | None = None) -> bool:
        """Warn. Problems in maker notes are minor ones unless ``minor`` says otherwise."""
        return self._session.warn(message, int(self._in_maker_notes) if minor is None else minor)

    # --- reading the entries ----------------------------------------------------

    def read_entries(self) -> bool:
        self._session.fields["Compression"] = self._session.fields["SubfileType"] = ""
        for index in range(self._count):
            if self._warnings > _MAX_WARNINGS and self._warn(
                f"Too many warnings -- {self._label} parsing aborted", 2
            ):
                return False
            position = self._directory.start + 2 + 12 * index
            number = self._integer(position + 2, 2)
            resolved = self._valid_format(number)
            if resolved is None:
                if self._session.page is not None:
                    show_invalid_entry(self._session.page, self._directory, position, number)
                if number or self._check is not None:
                    self._warn(f"Bad format ({number}) for {self._label} entry {index}")
                    self._warnings += 1
                if index or self._session.text("Model").startswith("ILCE"):
                    continue
                self._warn(
                    f"First entry for {self._label} has an invalid format. "
                    "Ignoring possibly corrupted IFD"
                )
                return False
            entry = self._locate_value(index, resolved)
            if entry is not None and entry.ends_directory:
                return False
            if entry is not None:
                self._read_entry(entry)
        return True

    def _valid_format(self, number: int) -> int | None:
        if 1 <= number <= 13 or number == 129:
            return number
        if number == 16 and self._in_maker_notes and self._session.text("Make") == "Apple":
            return number
        mapped = self._table.variables.get("MAP_FORMAT")
        value = mapped.get(str(number)) if isinstance(mapped, dict) else None
        return int(str(value)) if value is not None else None

    def _locate_value(self, index: int, format_number: int) -> _Entry | None:
        directory = self._directory
        position = directory.start + 2 + 12 * index
        tag_id, count = self._integer(position, 2), self._integer(position + 4, 4)
        first = self._session.choose(self._table, str(tag_id))
        info = first if isinstance(first, TagInfo) else None
        declared = ""
        if count < 2 and self._has_flag(tag_id, "FixCount"):
            fixed = self._fixed_count(position, format_number, count)
            if fixed != count:
                declared, count = f"{FORMAT_NAMES[format_number]}[{count}]", fixed
        if self._check is not None:
            self._check.check_entry(
                self._table,
                tag_id,
                self._likely_entry(first, tag_id),
                self._label,
                count,
                FORMAT_NAMES[format_number],
                is_certain=first is not Choice.NEEDS_VALUE,
            )
        size = count * FORMAT_SIZES[FORMAT_NAMES[format_number]]
        entry = _Entry(
            choice=first,
            index=index,
            tag_id=tag_id,
            format=format_number,
            count=count,
            size=size,
            position=position,
            data=directory.data,
            data_position=directory.data_position,
            start=position + 8,
            read_size=size,
            declared=declared,
        )
        if size <= 4:
            return entry
        if size > _MAX_VALUE_SIZE and not (info is not None and info.has("ReadFromRAF")):
            self._warn(f"Invalid size ({size}) for {self._label} {_full_label(tag_id, info)}")
            self._warnings += 1
            return None
        offset = self._integer(position + 8, 4)
        if self._check is not None and not self._check.is_valid_offset(
            directory, self._end, offset, size, f"{self._label} {_full_label(tag_id, info)}"
        ):
            self._warnings += 1
            return None
        if directory.fix_offsets:
            if self._correction is None:
                end = directory.data_position + self._end + 4
                self._correction = OffsetCorrection(self._session, directory.fix_offsets, end)
            corrected = self._correction.corrected(offset, size, tag_id, is_writing=False)
            offset = offset if corrected is None else corrected
        is_suspect = offset < 8 and not directory.zero_offset_is_valid
        warnings = self._warnings
        if directory.entry_based or self._has_flag(tag_id, "EntryBased"):
            offset += position
        else:
            offset -= directory.data_position
        is_suspect |= offset < self._end and offset + size > directory.start
        entry.start = offset
        if offset < 0 or offset + size > len(directory.data):
            self._load_value(entry, info, first)
        if is_suspect and warnings == self._warnings:
            if self._warn(f"Suspicious {self._label} offset for {_tag_label(tag_id, info)}"):
                self._warnings += 1
                if not self._is_thorough:
                    return None
        return entry

    def _likely_entry(self, first: TagInfo | Choice, tag_id: int) -> TagInfo | None:
        """Return the definition of a tag, also where that is not certain yet."""
        if isinstance(first, TagInfo):
            return first
        entries = self._table.tags(str(tag_id))
        is_likely = first is Choice.NEEDS_VALUE or len(entries) == 1
        return entries[-1] if entries and is_likely else None

    def _has_flag(self, tag_id: int, flag: str) -> bool:
        """Whether a tag with a single definition has a flag."""
        infos = self._table.tags(str(tag_id))
        return len(infos) == 1 and infos[0].has(flag)

    def _fixed_count(self, position: int, format_number: int, count: int) -> int:
        """Work out a wrong count from where the next value starts.

        Source: sub GetOffList, which reads 16 bits of each offset and sorts them as text.
        """
        offsets: set[int] = set()
        first = self._directory.data_position + self._end
        for index in range(self._count):
            entry = self._directory.start + 2 + 12 * index
            number = self._integer(entry + 2, 2)
            if not 1 <= number <= 13:
                continue
            size = self._integer(entry + 4, 2) * FORMAT_SIZES[FORMAT_NAMES[number]]
            if size > 4 or self._has_flag(self._integer(entry, 2), "FixCount"):
                offset = self._integer(entry + 8, 2)
                if offset >= first:
                    offsets.add(offset)
        ordered = sorted(offsets, key=str)
        offset = self._integer(position + 8, 4)
        if offset not in ordered[:-1]:
            return count
        following = ordered[ordered.index(offset) + 1]
        return (following - offset) // FORMAT_SIZES[FORMAT_NAMES[format_number]]

    def _load_value(self, entry: _Entry, info: TagInfo | None, first: TagInfo | Choice) -> None:
        """Read a value that is outside the block from the file."""
        directory, file = self._directory, self._session.file
        address = directory.base + entry.start + directory.data_position
        if directory.file is not None:
            if entry.size > _BINARY_LIMIT and self._is_skippable(info, first):
                entry.data = f"Binary data {entry.size} bytes".encode()
            elif address < 0:
                entry.data = b""
                self._bad_value(entry, f"Invalid offset for {self._label} entry {entry.index}")
                return
            else:
                entry.data = directory.file[address : address + entry.size]
                if len(entry.data) != entry.size:
                    label = f" {info.name}" if info is not None and not info.unknown else ""
                    may_be_cut = info is not None and info.has("TruncateOK")
                    entry.ends_directory = not (
                        self._in_maker_notes or may_be_cut or self._session.page is not None
                    )
                    self._bad_value(
                        entry,
                        f"Error reading value for {self._label} entry {entry.index}, "
                        f"ID 0x{entry.tag_id:04x}{label}",
                        keep=info is not None and info.has("TruncateOK"),
                    )
                    return
        elif info is not None and info.name == "PreviewImage" and file:
            if change := info.text("ChangeBase"):
                inputs = {"$dirStart": directory.start, "$dataPos": directory.data_position}
                shift = self._session.number(change, inputs) or 0
                entry.start, address = entry.start + shift, address + shift
            data = self._session.extract_preview(address, entry.size)
            if data is None:
                entry.is_bad, entry.has_data = True, False
                data = b""
            entry.data = data
        else:
            if info is None:
                # an entry may apply without looking at the value
                choice = self._session.choose(
                    *(self._table, str(entry.tag_id), ""),
                    *(FORMAT_NAMES[entry.format], entry.count),
                )
                info = choice if isinstance(choice, TagInfo) else None
            if info is not None and info.has("LeicaTrailer") and file:
                self._note_leica_trailer(entry, info, address)
                return
            self._bad_value(entry, f"Bad offset for {self._label} {_tag_label(entry.tag_id, info)}")
            return
        entry.data_position = entry.start + directory.data_position
        entry.start, entry.read_size = 0, len(entry.data)

    def _is_skippable(self, info: TagInfo | None, first: TagInfo | Choice) -> bool:
        if info is None:
            return first is Choice.NONE
        if self._session.wants_data(info.name):
            return False
        return (info.has("Binary") or bool(info.unknown)) and info.sub_directory is None

    def _note_leica_trailer(self, entry: _Entry, info: TagInfo, address: int) -> None:
        """These maker notes are after the image, and are read later."""
        if (verbose := self._session.verbose) is not None:
            verbose.note(f"{entry.index}) {info.name} --> (outside APP1 segment)")
        if self._session.has_option("FastScan"):
            self._session.warn("Ignored Leica MakerNote trailer")
        else:
            self._session.leica_trailer = LeicaTrailer(info, address, entry.size)
        entry.is_bad, entry.data, entry.has_data = True, b"", False
        entry.data_position = entry.start + self._directory.data_position
        entry.start = entry.read_size = 0

    def _bad_value(self, entry: _Entry, message: str, *, keep: bool = False) -> None:
        # a value that may be short is a minor problem
        self._warn(message, 1 if keep else None)
        self._warnings += 1
        entry.is_bad = not keep
        if not keep and self._directory.file is None:
            entry.data, entry.has_data = b"", False
        entry.data_position = entry.start + self._directory.data_position
        entry.start, entry.read_size = 0, len(entry.data)

    def _read_entry(self, entry: _Entry) -> None:
        stored_format = format_name = FORMAT_NAMES[entry.format]
        if self._session.has_option("SaveFormat"):
            # expressions of users look there for the formats that a file has
            formats = self._session.fields.setdefault("SaveFormat", {})
            if isinstance(formats, dict):
                formats[format_name] = "1"
        info = self._choose(entry)
        if entry.format in _DIRECTORY_FORMATS and (info is None or not info.has("SubIFD")):
            place = f"{self._directory.name} tag 0x{entry.tag_id:04x}"
            self._warn(f"{place} IFD format not handled")
        if info is None and not self._is_thorough:
            return
        if entry.format == 7 and entry.count == 1:
            format_name = "int8u"
        wanted = ""
        if info is not None:
            wanted = info.text("Format")
            if info.sub_directory is not None and not info.has("SubIFD") and not wanted:
                wanted = "undef"
        if wanted:
            format_name = wanted
            number = FORMAT_NUMBERS.get(wanted)
            if number and number != entry.format:
                entry.declared = f"{FORMAT_NAMES[entry.format]}[{entry.count}]"
                entry.format = number
                if info is not None and info.text("FixedSize"):
                    entry.size = entry.read_size = int(info.text("FixedSize"), 0)
                entry.count = entry.size // FORMAT_SIZES[FORMAT_NAMES[number]]
        is_offset_tag = info is not None and (info.has("IsOffset") or info.has("SubIFD"))
        is_wrong = is_offset_tag and format_name not in INTEGER_FORMATS
        if is_wrong:
            self._warn(
                f"Wrong format ({format_name}) for {self._label} 0x{entry.tag_id:04x} "
                f"{_tag_label(entry.tag_id, info)}",
                0,
            )
            if not self._is_thorough:
                return
            if self._check is not None and info is not None:
                self._check.note_wrong_format(self._label, info.name)
                self._places[info.tag_id] = info, ""
        page = self._session.page
        is_excessive = self._is_excessive(entry, info, format_name)
        if is_excessive and page is None:
            return
        value, rational = self._value(entry, info, format_name, is_excessive=is_excessive)
        if page is not None:
            shown = self._shown_entry(entry, info, format_name, value, rational, is_wrong=is_wrong)
            entry.offset_name = show_entry(page, self._directory, self._label, shown)
            self._last_id = entry.tag_id
        elif self._is_thorough:
            self._note_order(entry, info)
            if self._session.verbose is not None:
                self._show(self._session.verbose, entry, info, value, rational)
        if info is None or is_wrong or value is None:
            return
        if info.sub_directory is not None:
            self._read_sub_directories(entry, info, value)
            # the block itself is only a tag when it is asked for by name, with few exceptions
            if not info.has("BlockExtract") and not self._session.wants_block(info.name):
                return
            if info.has("MakerNotes"):
                self._store_maker_notes(entry, info, value)
                return
            if info.text("Writable") in {"", "0"}:
                return
        if (is_offset := info.text("IsOffset")) and perl_truthy(
            self._session.evaluate(is_offset, {"$val": value})
        ):
            value = self._absolute_offsets(value, info)
        if self._check is not None or self._session.wants_image_hash:
            if info.has("OffsetPair"):
                self._places[info.tag_id] = info, perl_string(value)
            elif self._check is not None and self._is_exif and entry.tag_id in VALUES_FOR_SIZES:
                self._check.values[entry.tag_id] = value
        key = self._session.found(
            info, value, group1=self._group1, rational=rational, format_name=stored_format
        )
        if not (isinstance(value, str) and value.startswith("(large array of ")):
            self._session.keep_stored(key, entry.data, entry.start, entry.read_size)

    @property
    def _group1(self) -> str:
        """The group of the tags, if that is the name of the directory."""
        return self._directory.name if self._table.text("SET_GROUP1") else ""

    def _warn_outside(self, message: str) -> None:
        """Warn about the directory: verbose output has this beside it, and not inside."""
        verbose = self._session.verbose
        if verbose is not None:
            verbose.leave()
        self._warn(message, 0)
        if verbose is not None:
            verbose.enter()

    def _note_order(self, entry: _Entry, info: TagInfo | None) -> None:
        """Warn if a tag is not after the one before it."""
        name, shown = self._directory.name, "" if info is None else info.name
        if self._check is not None:
            self._check.check_order(entry.tag_id, shown, name)
            return
        if entry.tag_id <= self._last_id and not self._in_maker_notes:
            label = f"0x{entry.tag_id:04x} {shown}".rstrip()
            if entry.tag_id == self._last_id:
                self._warn(f"Duplicate tag {label} in {name}", 0)
            else:
                self._warn(f"Tag ID {label} out of sequence in {name}", 0)
        self._last_id = entry.tag_id

    def _shown_entry(
        self,
        entry: _Entry,
        info: TagInfo | None,
        format_name: str,
        value: RawValue | None,
        rational: str | None,
        *,
        is_wrong: bool,
    ) -> ShownEntry:
        directory = self._directory
        return ShownEntry(
            index=entry.index,
            tag_id=entry.tag_id,
            info=info,
            position=entry.position + directory.data_position + directory.base,
            offset=self._integer(entry.position + 8, 4),
            value_position=entry.start + entry.data_position + directory.base,
            size=entry.size,
            format_name=FORMAT_NAMES[entry.format],
            declared=entry.declared,
            count=entry.count,
            read_format=format_name,
            value=value,
            rational=rational,
            is_wrong_format=is_wrong,
            is_out_of_order=entry.tag_id <= self._last_id and not self._in_maker_notes,
        )

    def _show(
        self,
        verbose: VerboseOutput,
        entry: _Entry,
        info: TagInfo | None,
        value: RawValue | None,
        rational: str | None,
    ) -> None:
        format_name = FORMAT_NAMES[entry.format]
        verbose.tag(
            str(entry.tag_id),
            info,
            value if rational is None else f"{perl_string(value)} ({rational})",
            table=self._table,
            data=entry.data if entry.has_data else None,
            start=entry.start,
            size=entry.size,
            position=entry.data_position + self._directory.base,
            index=entry.index,
            format_name=f"{entry.declared} read as {format_name}"
            if entry.declared
            else format_name,
            count=entry.count,
        )

    def _store_maker_notes(self, entry: _Entry, info: TagInfo, value: RawValue) -> None:
        """Store maker notes as a block, with all values that they lead to."""
        session, parent = self._session, self._directory
        details = info.sub_directory or {}
        fixup = None
        if details.get("ByteOrder"):
            # the readers for unknown maker notes find out by themselves
            order = session.fields.get("UnknownByteOrder", self._inner_order)
            session.fields["MAKER_NOTE_BYTE_ORDER"] = order
        is_kept = str(session.option("MakerNotes")) == "2"
        if not is_kept and is_rebuilt(info):
            directory = Directory(
                data=entry.data,
                start=entry.start,
                length=entry.size,
                data_position=entry.data_position,
                base=parent.base,
                name="MakerNotes",
                tag_name=info.name,
                parent=parent.name,
                file=parent.file,
                tag_info=info,
                fix_base=int(details.get("FixBase", "0") not in {"", "0"}),
                fix_offsets=details.get("FixOffsets", ""),
            )
            rebuilt = rebuild_maker_notes(session, directory, sub_table(info, self._table))
            if rebuilt is not None:
                value, fixup = rebuilt[0].decode("latin-1"), rebuilt[1]
            elif entry.size > 4:
                session.warn("Error rebuilding maker notes (may be corrupt)")
        format_name = FORMAT_NAMES[entry.format]
        key = session.found(info, value, group1=self._group1, format_name=format_name)
        if key is not None:
            session.tags[key].fixup = fixup

    def finish_places(self) -> None:
        """Use the places of images once all of them are known."""
        if not self._places:
            return
        if self._session.wants_image_hash:
            self._hash_image_data()
        if self._check is not None:
            self._check.check_image_data(self._places, self._directory.name)

    def _hash_image_data(self) -> None:
        """Source: WriteExif.pl, sub AddImageDataHash."""
        session, file = self._session, self._session.file
        kind, base = session.text("FILE_TYPE"), self._directory.base + session.base
        is_main = kind == "TIFF" and not base and not self._in_maker_notes
        if file is None or not (is_main or (kind == "RAF" and self._directory.name == "FujiIFD")):
            return
        for tag_id in sorted(self._places):
            info, offsets = self._places[tag_id]
            if not info.has("IsImageData"):
                continue
            pair = self._places.get(info.text("OffsetPair"))
            lengths = pair[1].split() if pair is not None else []
            if info.has("NotRealPair"):
                # the data go on to the end of the file
                lengths = [str(len(file))]
            elif pair is None:
                continue
            total = 0
            for offset, length in zip(offsets.split(), lengths, strict=False):
                if offset.isdigit() and length.isdigit():
                    part = file[int(offset) : int(offset) + int(length)]
                    session.hash_image(part)
                    total += len(part)
            if session.verbose is not None:
                name = re.sub(
                    r"Offsets?|Start$", "", f"{self._directory.name}:{info.name}", count=1
                )
                session.verbose.note(f"(ImageDataHash: {total} bytes of {name} data)")

    def _absolute_offsets(self, value: RawValue, info: TagInfo) -> str:
        base = self.first_base if info.text("IsOffset") == "2" else self._directory.base
        base += self._session.base
        if wrong := info.text("WrongBase"):
            base += to_integer(self._session.evaluate(wrong, {}))
        return " ".join(str(to_integer(item) + base) for item in perl_string(value).split())

    def _choose(self, entry: _Entry) -> TagInfo | None:
        tag_id = str(entry.tag_id)
        choice = entry.choice
        if choice is Choice.NEEDS_VALUE:
            if entry.is_bad:
                return None
            end = entry.start + min(entry.read_size, _MAX_CONDITION_BYTES)
            choice = self._session.choose(
                self._table,
                tag_id,
                entry.data[entry.start : end].decode("latin-1"),
                FORMAT_NAMES[entry.format],
                entry.count,
            )
        if self._is_exif and entry.tag_id > 0xF000 and not isinstance(choice, TagInfo):
            return self._photoshop_raw_tag(entry)
        return choice if isinstance(choice, TagInfo) else None

    def _photoshop_raw_tag(self, entry: _Entry) -> TagInfo | None:
        """Photoshop camera raw writes "Exposure: +0.25" with made-up tag numbers."""
        if entry.is_bad or self._session.text("TIFF_TYPE") == "DCR":
            return None
        value, _ = self._read(entry, FORMAT_NAMES[entry.format])
        match = re.search(r"(.*): (.*)", value) if isinstance(value, str) else None
        name = re.sub(r"[^a-zA-Z0-9_]", "", match[1].replace("'s", "", 1)) if match else ""
        if not name:
            return None
        name = upper_first(name)
        if len(name) < 2 or not name[0].isalpha():
            name = f"Tag{name}"
        value_conv = "$_=$val;s/^.*: //;$_"
        return new_tag_info(self._table, str(entry.tag_id), name, value_conv=value_conv)

    def _read(self, entry: _Entry, format_name: str) -> tuple[RawValue | None, str | None]:
        return read_value(
            entry.data,
            entry.start,
            format_name,
            entry.count,
            entry.read_size,
            self._session.byte_order,
        )

    def _is_excessive(self, entry: _Entry, info: TagInfo | None, format_name: str) -> bool:
        """Whether a value has too many numbers to read them all."""
        if entry.is_bad or format_name in _TEXT_FORMATS or entry.count <= _EXCESSIVE_COUNT:
            return False
        label = _tag_label(entry.tag_id, info)
        if label == "TransferFunction" and entry.count == _TRANSFER_FUNCTION_COUNT:
            return False
        minor = 0 if entry.count > _MINOR_COUNT else 2
        return self._warn(f"Ignoring {self._directory.name} {label} with excessive count", minor)

    def _value(
        self, entry: _Entry, info: TagInfo | None, format_name: str, *, is_excessive: bool
    ) -> tuple[RawValue | None, str | None]:
        if entry.is_bad:
            return None, None
        is_large = format_name not in _TEXT_FORMATS and entry.count > _LARGE_COUNT
        is_large = is_large and (info is None or info.has("LongBinary"))
        if (is_excessive and not self._session.has_option("IgnoreMinorErrors")) or (
            is_large
            and self._warn("Not decoding some large array(s). Ignore minor errors to decode", 2)
        ):
            return f"(large array of {entry.count} {format_name} values)", None
        value, rational = self._read(entry, format_name)
        if format_name == "string" and isinstance(value, str) and self._table.group(0) == "EXIF":
            charset = self._session.option("CharsetEXIF")
            value = decode_text(value, str(charset), self._session.byte_order) if charset else value
        elif format_name == "utf8" and isinstance(value, str):
            value = decode_text(value, "UTF8", self._session.byte_order)
        return value, rational

    # --- directories inside this one ---------------------------------------------

    def _read_sub_directories(self, entry: _Entry, info: TagInfo, value: RawValue) -> None:
        if not entry.size:
            if not info.has("MakerNotes") and not self._in_maker_notes:
                self._warn(f"Empty {info.name} data", 1)
            return
        details = info.sub_directory or {}
        if info.has("MakerNotes") and self._session.fast_level > 1:
            self._session.use_table(details.get("TagTable", ""))
            return
        values: list[RawValue] = [value]
        if limit := int(details.get("MaxSubdirs") or 0):
            values = [*words(perl_string(value))]
            if len(values) > limit:
                self._warn(f"Ignoring {len(values) - limit} {info.name} directories", 0)
                values = values[:limit]
        for number, item in enumerate(values):
            if not self._read_sub_directory(entry, info, item, number):
                break

    def _read_sub_directory(
        self, entry: _Entry, info: TagInfo, value: RawValue, number: int
    ) -> bool:
        session, parent = self._session, self._directory
        details = info.sub_directory or {}
        content, start = entry.data, entry.start
        data_position, size = entry.data_position, entry.size
        if parent.file is not None and content is parent.data and not data_position and size > 4:
            # ExifTool has only the value in memory, and some readers count from its start
            content, start = content[start : start + size], 0
            data_position = entry.start
        is_in_directory = parent.file is not None and content is parent.data and not data_position
        value_start = start
        if "Start" in details:
            pointer = start + data_position
            found = session.number(details["Start"], {"$valuePtr": pointer, "$val": value})
            if found is None:
                self._warn(f"Bad value for {info.name}", 0)
                return False
            if not info.has("SubIFD") and not details.get("BadOffset"):
                size -= found - data_position - start
            start = found - data_position
        order = sub_directory_order(
            details.get("ByteOrder", ""), content, start, session.byte_order
        )
        base = parent.base
        if expression := details.get("Base"):
            inputs = {"$start": start + data_position, "$base": base}
            base += session.number(expression, inputs) or 0
        if expression := details.get("OffsetPt"):
            position = session.number(expression, {"$valuePtr": value_start})
            if position is None or position + 4 > len(content):
                self._warn(f"Bad {info.name} OffsetPt", 0)
                return False
            start += get_integer(content, position, 4, order)
        data = content
        if start < 0 or start + 2 > len(data):
            if parent.file is None:
                problem = f"Bad {info.name} SubDirectory start"
                if session.verbose is not None and start < 0:
                    problem += f" (directory start {start} is before EXIF start)"
                elif session.verbose is not None:
                    limits = f"end is {start + size} but EXIF size is only {len(data)}"
                    problem += f" ({limits})"
                self._warn(problem)
                return False
            data, size = b"", 0
        directory = Directory(
            data=data,
            start=start,
            length=size,
            data_position=data_position + parent.base - base,
            base=base,
            name=self._sub_directory_name(info, number),
            tag_name=info.name,
            parent=parent.name,
            file=parent.file,
            tag_info=info,
            fix_base=int(details.get("FixBase") or 0),
            fix_offsets=details.get("FixOffsets", ""),
            entry_based=details.get("EntryBased", "0") != "0",
            is_sub_ifd=info.has("SubIFD"),
            is_maker_note=info.has("MakerNotes"),
            no_fix_base=info.has("MakerNotes") and "Base" in details,
            offset_name=entry.offset_name,
        )
        if info.has("MakerNotes"):
            directory.maker_notes_at = entry.start + entry.data_position + parent.base
        outer_order = session.byte_order
        session.byte_order = self._inner_order = order
        validate, is_read = details.get("Validate", ""), False
        if validate and not directory_is_valid(session, validate, directory, value):
            self._warn(f"Invalid {info.name} data")
        else:
            is_read = process_directory(
                session, directory, sub_table(info, self._table), details.get("ProcessProc", "")
            )
        if session.verbose is not None and not is_read and start != value_start:
            # ExifTool counts from the start of the directory, if it read this from a file
            shown = start - (parent.start if is_in_directory else 0)
            session.verbose.note(f"    (SubDirectory start = 0x{shown % (1 << 64):x})", above=1)
        session.byte_order = outer_order
        return True

    def _sub_directory_name(self, info: TagInfo, number: int) -> str:
        details = info.sub_directory or {}
        name = details.get("DirName", "")
        groups = info.properties.get("Groups")
        if isinstance(groups, dict) and "1" in groups and not info.has("Writable"):
            name = str(groups["1"])
            if number:
                name = re.sub(r"\d*$", str(number), name, count=1)
        return name or (info.name if self._in_maker_notes else "")

    # --- directories after this one -----------------------------------------------

    def read_linked_directories(self) -> bool:
        """Read the directories that follow, and return whether all are valid."""
        directory, end = self._directory, self._end
        while len(directory.data) - end >= 4:
            offset = get_integer(directory.data, end, 4, self._session.byte_order)
            if not offset:
                return True
            name = re.sub(r"\d+$", "", directory.name)
            previous = directory.name.removeprefix(name)
            start = offset - directory.data_position
            # in a file, ExifTool has just the last directory in memory
            size = 2 + 12 * self._count + 4
            following = replace(
                directory,
                start=start,
                length=directory.length if directory.file is None else size,
                name=f"{name}{int(previous or 0) + 1}",
                follows_links=False,
                may_repeat=directory.may_repeat and directory.file is None,
                offset_name=directory.link_name,
                maker_notes_at=None,
            )
            if following.name == "SubIFD1" and not is_plausible_directory(
                following.file, following.address, self._session.byte_order
            ):
                if self._is_thorough or self._session.text("TIFF_TYPE") == "TIFF":
                    self._warn_outside("Ignored bad IFD linked from SubIFD")
                return True
            # it is beside this directory, and not inside
            path = self._session.path
            current = path.pop()
            if self._session.verbose is not None:
                self._session.verbose.leave()
            is_read = process_directory(self._session, following, self._table)
            path.append(current)
            if self._session.verbose is not None:
                self._session.verbose.enter()
            if not is_read:
                return False
            count = get_integer(following.data, following.start, 2, self._session.byte_order)
            directory, end = following, following.start + 2 + 12 * count
        return True


def directory_is_valid(
    session: Session, expression: str, directory: Directory, value: RawValue = ""
) -> bool:
    """Run the Validate expression of a SubDirectory."""
    result = session.evaluate(
        expression,
        {
            "$val": value,
            "$dirData": ScalarReferenceValue(directory.data.decode("latin-1")),
            "$subdirStart": directory.start,
            "$size": directory.length,
        },
    )
    return perl_truthy(result)


def is_plausible_directory(
    data: FileData | None, start: int, order: ByteOrder, *, in_order: bool = True
) -> bool:
    """Whether a file has a valid directory at ``start``.

    Source: WriteExif.pl, sub ValidateIFD.
    """
    if data is None or start < 0:
        return False
    head = data[start : start + 2 + 12 * _MAX_PLAUSIBLE_ENTRIES]
    count = get_integer(head, 0, 2, order)
    if not 1 < count < _MAX_PLAUSIBLE_ENTRIES or len(head) < 2 + 12 * count:
        return False
    entries = range(2, 2 + 12 * count, 12)
    tag_ids = [get_integer(head, entry, 2, order) for entry in entries]
    return (
        all(1 <= get_integer(head, entry + 2, 2, order) <= 13 for entry in entries)
        and all(get_integer(head, entry + 4, 4, order) for entry in entries)
        and (not in_order or all(first < second for first, second in pairwise(tag_ids)))
    )


def _tag_label(tag_id: int, info: TagInfo | None) -> str:
    return info.name if info is not None else f"tag 0x{tag_id:04x}"


def _full_label(tag_id: int, info: TagInfo | None) -> str:
    """Source: sub TagName."""
    return f"tag 0x{tag_id:04x}" + (f" {info.name}" if info is not None else "")
