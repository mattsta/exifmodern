"""Read QuickTime-based files: MOV, MP4, M4A, HEIC, AVIF and CR3.

Source: ../exiftool/lib/Image/ExifTool/QuickTime.pm. A file is a tree of atoms, each with a
size and a tag of four characters. Text values are Perl byte strings.
"""

from __future__ import annotations

lazy import re
lazy import struct
lazy from collections.abc import Sequence
lazy from dataclasses import field, replace

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.perl_text import upper_first
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ScalarReferenceValue,
    VmValue,
)
lazy from exifmodern.table_engine.charsets import decode_text
lazy from exifmodern.table_engine.dashcams import (
    read_gps_atom,
    read_kenwood_trailer,
    read_riff_trailer,
)
lazy from exifmodern.table_engine.directories import (
    Directory,
    handle_tag,
    process_directory,
    read_directory,
    sub_directory_order,
    sub_table,
)
lazy from exifmodern.table_engine.file_types import override_file_type, set_file_type
lazy from exifmodern.table_engine.media_scan import (
    Trailer,
    find_trailers,
    read_trailer,
    scan_media_data,
)
lazy from exifmodern.table_engine.quicktime_items import Items, parse_item_box, read_items
lazy from exifmodern.table_engine.quicktime_samples import SampleTables, read_samples
lazy from exifmodern.table_engine.session import Choice, Session
lazy from exifmodern.table_engine.tables import (
    Lookup,
    PerlCode,
    TagInfo,
    TagTable,
    new_tag_info,
    tag_name,
    tag_table,
)
lazy from exifmodern.table_engine.timed_metadata import MORE_TAGS
lazy from exifmodern.table_engine.values import FileData, read_value
lazy from exifmodern.table_engine.verbose import VerboseOutput

_PREFIX = "Image::ExifTool::QuickTime::"
_USER_DATA_TABLE = f"{_PREFIX}UserData"
_TRACK_TABLE = f"{_PREFIX}Track"
_VERSION_SIZE = 4
_WARN_SIZE, _SKIP_SIZE = 0x2000000, 0x8000000
# the largest number that needs no support for large files
_LARGEST = 0x7FFFFFFF
# what a damaged download has instead of the size and name of an atom
_WEB_PAGE_STARTS = (b"<br", b"<b>")
_MAX_CONDITION_BYTES = 0x100000
_MAX_DECODED_TEXT = 65536
_DATA_HEADER = struct.Struct(">I4sIHH")
_PLAIN_TAG_RE = re.compile(r"[^-_a-zA-Z0-9]")
_DATA_RE = re.compile(rb"....data\0", re.DOTALL)
_INTEGER_FORMAT_RE = re.compile(r"int\d+([us])")
_INTEGERS = {1: "int8", 2: "int16", 4: "int32", 8: "int64"}
STRING_ENCODINGS = {1: "UTF8", 2: "UTF16", 3: "ShiftJIS", 4: "UTF8", 5: "UTF16"}
# Source: %qtFlags
_DATA_TYPES = {
    0: "undef",
    1: "UTF-8",
    2: "UTF-16",
    3: "ShiftJIS",
    4: "UTF-8 sort",
    5: "UTF-16 sort",
    13: "JPEG",
    14: "PNG",
    21: "signed int",
    22: "unsigned int",
    23: "float",
    24: "double",
    27: "BMP",
    28: "QT atom",
    65: "int8s",
    66: "int16s",
    67: "int32s",
    70: "float[2] point",
    71: "float[2] size",
    72: "float[4] rect",
    74: "int64s",
    75: "int8u",
    76: "int16u",
    77: "int32u",
    78: "int64u",
    79: "double[3][3]",
}
MEDIA_NAMES = {"soun": "Audio", "vide": "Video"}
# groups of tags that a track stores in one of these places
_TRACK_PATHS = {
    ("Movie", "Track", "Meta", "ItemList"): "Keys",
    ("Movie", "Track", "UserData", "Meta", "ItemList"): "ItemList",
    ("Movie", "Track", "UserData"): "UserData",
}
_HASHED_HANDLERS = frozenset({"vide", "soun"})
_SAMPLE_HANDLERS = frozenset({"vide", "text", "meta", "sbtl", "data", "camm", "ctbx"})
_SAMPLE_TABLE_TAGS = frozenset({"stco", "co64", "stsz", "stz2", "stsc", "stts"})
# Properties that an item does not take from the primary item (1), or only the other way (2)
NOT_INHERITED = {"ispe": 1, "pixi": 1, "irot": 1, "imir": 1, "pasp": 1, "hvcC": 2, "colr": 2}


@dataclass(slots=True)
class Movie:
    """What the atoms of one file share."""

    items: Items = field(default_factory=Items)
    # the directories around the current one, without the file itself
    path: list[str] = field(default_factory=list)
    # how many Keys directories there were, and the tags they define
    key_lists: int = 0
    keys: dict[str, TagInfo] = field(default_factory=dict)
    # entries made for this file, by table and tag
    made: dict[tuple[str, str], TagInfo] = field(default_factory=dict)
    samples: SampleTables = field(default_factory=SampleTables)
    # tags in other languages, with the entry for the default language
    languages: list[tuple[str, TagInfo]] = field(default_factory=list)
    # the properties of items, which are read after everything else in a Meta directory
    properties: Directory | None = None
    reads_properties: bool = False


# Source: %mimeLookup
_MIME_TYPES = {
    "3G2": "video/3gpp2",
    "3GP": "video/3gpp",
    "AAX": "audio/vnd.audible.aax",
    "AVIF": "image/avif",
    "CRX": "video/x-canon-crx",
    "DVB": "video/vnd.dvb.file",
    "F4A": "audio/mp4",
    "F4B": "audio/mp4",
    "HEIC": "image/heic",
    "HEICS": "image/heic-sequence",
    "HEIF": "image/heif",
    "HEIFS": "image/heif-sequence",
    "HEVC": "image/heic-sequence",
    "JP2": "image/jp2",
    "JPM": "image/jpm",
    "JPX": "image/jpx",
    "M4A": "audio/mp4",
    "M4B": "audio/mp4",
    "M4P": "audio/mp4",
    "M4V": "video/x-m4v",
    "MOV": "video/quicktime",
    "MQV": "video/quicktime",
}
_MULTI_IMAGE_BRANDS = frozenset({"mif3", "msf3"})
_BRAND_TYPES = ((b"mp41", "MP4"), (b"mp42", "MP4"), (b"avc1", "MP4"), (b"f4v ", "F4V"))


def _type_of_brands(data: bytes) -> str:
    """Return the type of a file from its first brand, or from the compatible ones."""
    names = tag_table(f"{_PREFIX}FileType").tags("0")[0].print_conv
    assert isinstance(names, Lookup)
    first = data[:4].decode("latin-1")
    if first in _MULTI_IMAGE_BRANDS and len(data) >= 8:
        # the first compatible brand is where others have a version
        first = data[4:8].decode("latin-1")
    name = names.entries.get(first, "")
    if match := re.search(r"\(\.(\w+)", name, re.ASCII):
        return match[1]
    # ExifTool wants another one before those that it looks for
    brands = [data[at : at + 4] for at in range(12, len(data) - 3, 4)]
    for brand, file_type in (*_BRAND_TYPES, (b"qt  ", "MOV")):
        if brand in brands:
            return file_type
    return "MP4"


def read_quicktime(session: Session, file: FileData, extension: str) -> bool:
    """Read a whole file. Source: sub ProcessMOV."""
    table, header = tag_table(f"{_PREFIX}Main"), file[0:8]
    tag = header[4:].decode("latin-1")
    if len(header) < 8 or not table.tags(tag):
        return False
    size, file_type, brand = int.from_bytes(header[:4]), "", b""
    if tag == "ftyp" and size >= 12:
        data = file[8:size]
        file_type, brand = "MP4", b""
        if len(data) == size - 8:
            brand, file_type = data[:4], _type_of_brands(data)
        if extension == "GLV" and file_type == "MP4":
            file_type = extension
        set_file_type(session, extension, file_type, _MIME_TYPES.get(file_type, "video/mp4"))
    else:
        set_file_type(session, extension)
    if file_type == "CRX":
        # the metadata of these files is in the samples of a track
        session.options["ExtractEmbedded"] = 1
    session.fields["PRIORITY_DIR"] = "" if file_type == "HEIC" else "XMP"
    directory = Directory(data=b"", length=len(file), file=file, name="MOV")
    read_directory(session, directory, table)
    handlers = session.fields.get("HasHandler")
    is_audio = isinstance(handlers, dict) and "soun" in handlers and "vide" not in handlers
    if session.text("FileType") == "MP4" and is_audio:
        if brand.startswith((b"iso", b"dash", b"mp42")):
            override_file_type(session, "M4A", "audio/mp4")
    return True


def read_quicktime_image(session: Session, file: FileData, extension: str) -> bool:
    """Source: sub ProcessQTIF."""
    table = tag_table(f"{_PREFIX}ImageFile")
    if not table.tags(file[4:8].decode("latin-1")):
        return False
    set_file_type(session, extension)
    return process_mov(session, Directory(data=b"", length=len(file), file=file), table)


def process_mov(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: sub ProcessMOV."""
    movie = session.movie
    is_top_level = movie is None
    if movie is None:
        movie = session.movie = Movie()
        session.fields |= {"HandlerType": "", "MetaFormat": "", "MediaType": "", "KeysCount": 0}
        session.byte_order = "MM"
        movie.samples.is_wanted = bool(session.option("ExtractEmbedded"))
        movie.samples.is_hashed = session.wants_image_hash
    else:
        movie.path.append(directory.name)
    trailers: list[Trailer] = []
    if is_top_level and directory.file is not None and not session.fast_level:
        trailers = find_trailers(directory.file)
    try:
        reader = _AtomReader(session, movie, directory, table)
        if not reader.read(trailers):
            return False
        if is_top_level:
            _add_default_languages(session, movie)
        if is_top_level or _tag_id(directory) == "meta":
            read_items(session, movie.items)
            _read_item_properties(session, movie)
        if is_top_level and directory.file is not None:
            _read_after_atoms(session, directory.file, trailers, reader.last_position)
    finally:
        if not is_top_level:
            movie.path.pop()
    return True


def _read_after_atoms(
    session: Session, file: FileData, trailers: Sequence[Trailer], position: int
) -> None:
    """Read the trailers that are no atoms, and look for GPS data in the media data."""
    for trailer in trailers:
        if position <= trailer.start:
            read_trailer(session, file, trailer)
    if session.has_option("ExtractEmbedded") and not session.fast_level:
        start, size = (session.fields.get(f"MediaData{name}") for name in ("Offset", "Size"))
        if isinstance(start, int) and isinstance(size, int):
            scan_media_data(session, file, start, size)


def _tag_id(directory: Directory) -> str:
    return "" if directory.tag_info is None else directory.tag_info.tag_id


def _read_item_properties(session: Session, movie: Movie) -> None:
    directory = movie.properties
    if directory is not None:
        assert directory.tag_info is not None
        movie.properties = None
        movie.reads_properties = True
        process_directory(
            session, directory, sub_table(directory.tag_info, directory.tag_info.table)
        )
        movie.reads_properties = False
        session.fields.pop("DOC_NUM", None)
    movie.items = Items()


class _AtomReader:
    """Reads the atoms of one directory."""

    def __init__(
        self, session: Session, movie: Movie, directory: Directory, table: TagTable
    ) -> None:
        self._session = session
        self._movie = movie
        self._directory = directory
        self._table = table
        self._is_file = directory.file is not None
        self._content: FileData = directory.data if directory.file is None else directory.file
        self._base = directory.base + directory.data_position
        self._tracks = 0
        self._triplet: dict[str, str] = {}
        self._warning = ""
        self._index = int(str(table.variables.get("START_INDEX", 0)))
        self.last_position = 0
        self._trailers: list[Trailer] = []

    def read(self, trailers: list[Trailer] | None = None) -> bool:
        """Read all atoms, up to the first of the known ``trailers`` at the end of a file.

        Those that turn out to be part of an atom are taken off the list.
        """
        trailers = self._trailers = [] if trailers is None else trailers
        directory, content = self._directory, self._content
        position = directory.start
        end = None if self._is_file or not directory.length else position + directory.length
        limit = self._table.variables.get("ATOM_COUNT")
        atoms_left = None if limit is None else int(str(limit))
        header, last_tag, tag = content[position : position + 8], "", ""
        if len(header) < 8:
            return False
        if self._session.verbose is not None and not self._is_file:
            self._session.verbose.directory(directory.name)
        if self._has_version(header):
            message = f"{directory.name} fullbox found when a simple box was expected"
            self._session.warn(message)
            position += _VERSION_SIZE
            header = content[position : position + 8]
            # ExifTool does not count these bytes
            self._base -= _VERSION_SIZE
            end = None if end is None else end + _VERSION_SIZE
        while atoms_left is None or atoms_left > 0:
            atoms_left = None if atoms_left is None else atoms_left - 1
            tag = header[4:].decode("latin-1")
            position += 8
            size = int.from_bytes(header[:4]) - 8
            if size == -8:
                self._read_to_end(tag, position)
                break
            if size == -7:
                wide = content[position : position + 8]
                size = int.from_bytes(wide) - 16
                position += 8
                if len(wide) < 8:
                    self._warning = "Truncated atom header"
                    break
                if size < 0 or wide[0] > 0x7F:
                    self._warning = f"Invalid {'extended' if size < 0 else 'atom'} size"
                    break
                if size + 16 > _LARGEST and not self._goes_on_at_large_atom():
                    break
            elif size < 0:
                self._warning = "Invalid atom size"
                break
            if self._session.validation is not None:
                self._session.validation.check_atom(tag, escaped_tag(tag), size, _tag_id(directory))
            if not self._read_atom(tag, position, size):
                break
            if tag == "trak":
                self._session.fields["MediaType"] = ""
            position += size
            if end is not None and position + 8 >= end:
                break
            self.last_position = position + self._base
            if trailers and self.last_position >= trailers[0].start:
                first = trailers[0]
                if tag == "inst" and first.kind == "Insta360":
                    # this atom at the end of the file has the data, and was read already
                    trailers.clear()
                else:
                    # Perl shows a number below zero with 64 bits
                    start = first.start & 0xFFFFFFFFFFFFFFFF
                    place = f"offset 0x{start:x} ({first.length} bytes)"
                    self._session.warn(f"{first.kind} trailer at {place}", 1)
                break
            header = content[position : position + 8]
            if len(header) < 8:
                break
            if self._table.tags(tag) and tag != "free":
                last_tag = tag
            self._index += 1
        self._report_problem(last_tag, tag)
        return True

    def _goes_on_at_large_atom(self) -> bool:
        """Return whether the option LargeFileSupport allows an atom of 2 GB or more."""
        if not self._session.has_option("LargeFileSupport"):
            self._warning = "End of processing at large atom (LargeFileSupport not enabled)"
            return False
        if str(self._session.option("LargeFileSupport")) == "2":
            self._session.warn("Processing large atom (LargeFileSupport is 2)")
        return True

    def _has_version(self, header: bytes) -> bool:
        """Whether a version is in front of the first atom, as in movies of the Insta360 X6."""
        size = int.from_bytes(header[4:])
        if self._is_file or self._directory.start or any(header[:4]):
            return False
        data = self._directory.data
        return 8 <= size <= len(data) - _VERSION_SIZE and data[8:12].isalpha()

    def _report_problem(self, last_tag: str, tag: str) -> None:
        if not self._warning:
            return
        entries = self._table.tags(tag)
        is_known = bool(entries) and not (len(entries) == 1 and entries[0].unknown)
        if last_tag in {"mdat", "moov"} and not is_known:
            warning = self._warning[0].lower() + self._warning[1:]
            self._session.warn(f"Unknown trailer with {warning}")
        else:
            self._session.warn(self._warning)

    def _read_to_end(self, tag: str, position: int) -> None:
        """An atom of size zero ends a directory, or takes up the rest of the file."""
        verbose, left = self._session.verbose, len(self._content) - position
        if self._is_file:
            if verbose is not None:
                verbose.note(f"Tag '{escaped_tag(tag)}' extends to end of file")
            self._store_extent(tag, position, left, is_last=True)
        elif verbose is not None:
            place = f"{self._directory.name} with {left + 4} bytes remaining"
            verbose.note(f"[Terminator found in {place}]")

    def _store_extent(self, tag: str, position: int, size: int, *, is_last: bool = False) -> None:
        if self._table.tags(f"{tag}-size"):
            if not (is_last and self._session.fast_level):
                handle_tag(self._session, self._table, f"{tag}-size", size)
            if self._table.tags(f"{tag}-offset"):
                handle_tag(self._session, self._table, f"{tag}-offset", position + self._base)

    def _read_atom(self, tag: str, position: int, size: int) -> bool:
        """Read one atom. Return ``False`` to stop after a problem."""
        session, content = self._session, self._content
        choice = self._choose(tag, None)
        if tag == "JPEG" and _tag_id(self._directory) == "stsd":
            self._movie.samples.has_jpeg = True
        self._store_extent(tag, position, size)
        if size > _WARN_SIZE and self._read_sensor_trailer(position):
            return False
        if tag == "idat":
            self._movie.items.data_offset = position + self._base
        if session.fast_level > 1 and (
            tag == "mdat" or (tag == "idat" and session.text("FileType") != "HEIC")
        ):
            return False
        handler = session.text("HandlerType")
        samples = self._movie.samples
        is_sample_table = (
            tag in _SAMPLE_TABLE_TAGS
            and (
                (samples.is_wanted and handler in _SAMPLE_HANDLERS)
                or (samples.is_hashed and handler in _HASHED_HANDLERS)
            )
        ) or (samples.is_wanted and self._tells_of_samples(tag, handler))
        verbose = session.verbose
        if (choice is Choice.NONE and not is_sample_table) or self._is_too_large(
            choice, tag, size, is_sample_table=is_sample_table
        ):
            pass
        elif not isinstance(choice, TagInfo) or not choice.has("DontRead"):
            data = content[position : position + size]
            if len(data) < size:
                # to look for the type of the file, ExifTool has read this one before
                was_read = tag == "ftyp" and self._is_file and position == 8
                missing = size if was_read else size - len(data)
                self._warning = f"Truncated '{escaped_tag(tag)}' data (missing {missing} bytes)"
                return False
            if self._movie.reads_properties:
                self._choose_document(tag)
            if choice is Choice.NEEDS_VALUE:
                choice = self._choose(tag, data[:_MAX_CONDITION_BYTES].decode("latin-1"))
            info = choice if isinstance(choice, TagInfo) else None
            if verbose is not None:
                self._show_atom(verbose, tag, info, data, position)
            if is_sample_table:
                self._add_sample_table(tag, data)
            if is_sample_table or (tag == "JPEG" and samples.is_wanted):
                # it was read only for the samples
                if info is not None and info.unknown and not session.unknown_level:
                    return True
            if info is not None:
                self._read_value(tag, info, data, position)
            return True
        if verbose is not None:
            info = choice if isinstance(choice, TagInfo) else None
            if tag == "ftyp" and self._is_file and position == 8:
                # ExifTool is at the end after it has looked for the type
                position = min(position + size, len(content))
            verbose.tag(tag, info, size=size, extra=f" at offset 0x{position:04x}")
        if isinstance(choice, TagInfo) and choice.has("DontRead") and choice.sub_directory:
            self._read_in_file(choice, position, size)
        if position + size > len(content):
            # ExifTool looks at the size without the eight bytes before the data
            is_page = size.to_bytes(8)[4:].startswith(_WEB_PAGE_STARTS)
            what = f"Truncated '{escaped_tag(tag)}' data"
            what = "Extraneous HTML text appended to file" if is_page else what
            self._warning = f"{what} at offset 0x{self.last_position:x}"
            return False
        return True

    def _read_in_file(self, info: TagInfo, position: int, size: int) -> None:
        """Read a directory that can be too large to have in memory."""
        if self._trailers and self._trailers[0].start == position:
            # what looks like a trailer is the content of this atom
            del self._trailers[0]
        directory = Directory(
            b"", start=position, length=size, name=info.name, file=self._content, tag_info=info
        )
        directory.may_repeat = True
        table = sub_table(info, self._table)
        reader = str((info.sub_directory or {}).get("ProcessProc", ""))
        process_directory(self._session, directory, table, reader)

    def _show_atom(
        self, verbose: VerboseOutput, tag: str, info: TagInfo | None, data: bytes, position: int
    ) -> None:
        if self._has_data(data):
            return  # each part is shown on its own
        value: VmValue = None
        name = "" if info is None else info.text("Format")
        if info is not None and name:
            count = info.number("Count") or None
            value, _rational = read_value(data, 0, name, count, len(data), "MM")
        verbose.tag(
            tag if info is None else info.tag_id,
            info,
            value,
            data=data,
            position=position + self._base,
            format_name=name,
            index=self._index if "START_INDEX" in self._table.variables else None,
        )
        if _tag_id(self._directory) == "iref":
            is_wide = self._session.text("ItemRefVersion") not in {"", "0"}
            verbose.note(f"  Item {_references(data, is_wide=is_wide)}", above=1)

    def _has_data(self, data: bytes) -> bool:
        """Whether an atom has the "data" atoms of iTunes and Keys tags."""
        parent = self._directory.tag_info
        has_data = parent is not None and "HasData" in (parent.sub_directory or {})
        return has_data and _DATA_RE.match(data) is not None

    def _tells_of_samples(self, tag: str, handler: str) -> bool:
        """Whether an atom that not every track has is about samples."""
        match tag:
            case "avcC":
                return handler == "vide" and int(self._session.option("ExtractEmbedded") or 0) > 1
            case "gps ":
                return not handler and _tag_id(self._directory) == "moov"
            case "GPS ":
                return not handler
            case _:
                return False

    def _add_sample_table(self, tag: str, data: bytes) -> None:
        if tag == "GPS ":
            read_gps_atom(self._session, data)
            return
        self._movie.samples.add(self._session, tag, data)
        if tag == "gps ":
            # this tells all there is to know
            self._session.fields["HandlerType"] = tag
            read_samples(self._session, self._movie.samples)

    def _read_sensor_trailer(self, position: int) -> bool:
        """Read the records after the atoms of some cameras, whose start looks like a size."""
        session, content = self._session, self._content
        header, verbose = content[position - 8 : position], session.verbose
        if re.match(rb"(?:gpsa|gps0|gsen|gsea).{3}\0", header, re.DOTALL):
            if verbose is not None:
                verbose.say(f"Found RIFF trailer at offset 0x{self.last_position:x}")
            if self._movie.samples.is_wanted:
                read_riff_trailer(session, content, position - 8)
            else:
                session.warn(MORE_TAGS, 3)
            return True
        if header == b"C" * 8:
            if verbose is not None:
                verbose.say(f"Found Kenwood trailer at offset 0x{self.last_position:x}")
            read_kenwood_trailer(session, content, position)
            return True
        return False

    def _is_too_large(
        self, choice: TagInfo | Choice, tag: str, size: int, *, is_sample_table: bool
    ) -> bool:
        if size <= _WARN_SIZE:
            return False
        if not isinstance(choice, TagInfo) or choice.unknown:
            return True
        message = f"Skipping '{escaped_tag(tag)}' atom >"
        # they are read after all if minor errors do not matter
        if size > _SKIP_SIZE:
            return self._session.warn(f"{message} 128 MiB", 2 if is_sample_table else 1)
        return not is_sample_table and self._session.warn(f"{message} 32 MiB", 2)

    # --- which entry applies -----------------------------------------------------

    def _choose(self, tag: str, value: str | None) -> TagInfo | Choice:
        session, table, movie = self._session, self._table, self._movie
        choice = session.choose(table, tag, value)
        if table.name == _USER_DATA_TABLE and session.group1:
            is_directory = isinstance(choice, TagInfo) and choice.sub_directory is not None
            if isinstance(choice, TagInfo) and not is_directory:
                return self._track_entry(tag, choice)
        if choice is not Choice.NONE or table.tags(tag):
            return choice
        number = int.from_bytes(tag.encode("latin-1"))
        if key := movie.keys.get(f"{movie.key_lists}.{number}"):
            return key
        if tag.startswith("\xa9") or session.shows_unknown:
            return self._unknown_entry(tag)
        return choice

    def _track_entry(self, tag: str, info: TagInfo) -> TagInfo:
        """User data of a track has the track in its name."""
        group = self._session.group1
        key = (self._table.name, group + tag)
        if key not in self._movie.made:
            name = re.sub(r"^(Track\d+)Track", r"\1", group + info.name)
            self._movie.made[key] = replace(info, tag_id=group + tag, name=name)
        return self._movie.made[key]

    def _unknown_entry(self, tag: str) -> TagInfo:
        key = (self._table.name, tag)
        if key not in self._movie.made:
            name = printable_tag(tag)
            if name.startswith("xa9"):
                info = new_tag_info(self._table, tag, f"UserData_{name[3:]}")
                description = f"User Data {name[3:]}"
            else:
                limit = PerlCode("Image::ExifTool::LimitLongValues", "")
                conversion = r"$val =~ /^([\x20-\x7e]*)\0*$/ ? $1 : \$val"
                info = new_tag_info(
                    self._table,
                    tag,
                    f"Unknown_{name}",
                    unknown=1,
                    value_conv=conversion,
                    print_conv=limit,
                )
                description = f"Unknown {name}"
            info.properties["Description"] = description
            self._movie.made[key] = info
        return self._movie.made[key]

    def _choose_document(self, tag: str) -> None:
        """Properties of other items than the primary one belong to documents of their own."""
        items = self._movie.items
        document = items.document_of_property(self._index, NOT_INHERITED.get(tag, 0))
        if document is None:
            document = self._session.next_document()
            items.give_document(document)
        if document:
            self._session.fields["DOC_NUM"] = document
        else:
            self._session.fields.pop("DOC_NUM", None)

    # --- values ------------------------------------------------------------------

    def _read_value(self, tag: str, info: TagInfo, data: bytes, position: int) -> None:
        session = self._session
        if isinstance(info.raw_conv, PerlCode) and parse_item_box(
            session, self._movie.items, info.raw_conv.name, data
        ):
            return
        value: VmValue = None
        if info.has("Triplet"):
            if tag != "data" or not {"mean", "name"} <= self._triplet.keys():
                if len(data) > 4:
                    self._triplet[tag] = data[4:].decode("latin-1")
                return
            info, value = self._triplet_value(data)
            data = data[8:] if len(data) >= 8 else data
        if info.sub_directory is not None:
            if session.fast_level > 1 and info.has("MakerNotes"):
                session.use_table(info.sub_directory.get("TagTable", ""))
                return
            self._read_directory(tag, info, data, position)
            return
        first = session.found_count
        if value is not None:
            session.found(info, value)
        elif self._has_data(data):
            self._read_data(info, data, position)
        elif info.tag_id.startswith("\xa9") or info.has("IText"):
            # the tags of a track begin with its name, so ExifTool does not take them for text
            self._read_text(info, data)
        else:
            self._read_plain(info, data, position)
        if session.group1 and _tag_id(self._directory) in {"ilst", "udta"}:
            if kind := _TRACK_PATHS.get(tuple(self._movie.path)):
                media = MEDIA_NAMES.get(session.text("MediaType"), session.group1)
                session.regroup(first, media + kind)

    def _triplet_value(self, data: bytes) -> tuple[TagInfo, VmValue]:
        """An iTunes tag that has its name in the file. Its three parts are atoms."""
        tag, mean = self._triplet["name"], self._triplet["mean"]
        if mean != "com.apple.iTunes":
            tag = f"{mean}/{tag}"
        text = data.decode("latin-1")
        choice = self._session.choose(self._table, tag, text)
        if isinstance(choice, TagInfo):
            info = choice
        else:
            key = (self._table.name, tag)
            name = tag_name(self._triplet["name"])
            if key not in self._movie.made:
                self._movie.made[key] = new_tag_info(self._table, tag, name)
                description = self._triplet["name"].replace("_", " ")
                self._movie.made[key].properties["Description"] = description
                if self._session.verbose is not None:
                    plain_name = re.sub(r"[^-_a-zA-Z0-9]", "", self._triplet["name"])
                    self._session.verbose.note(f"[adding QuickTime:{plain_name}]")
            info = self._movie.made[key]
        plain = text[8:] if len(text) >= 8 else text
        value: VmValue = plain
        info.properties["List"] = "1"
        if not info.text("Format") and info.sub_directory is None:
            if re.search(r"[^\x20-\x7e]", plain):
                value = ScalarReferenceValue(plain)
        if self._session.verbose is not None:
            self._session.verbose.tag(tag, info, value)
        return info, value

    def _read_directory(self, tag: str, info: TagInfo, data: bytes, position: int) -> None:
        session, movie = self._session, self._movie
        details = info.sub_directory or {}
        start = session.number(details["Start"], {}) or 0 if "Start" in details else 0
        base, data_position = position + self._base, 0
        if "Base" in details:
            data_position = -(session.number(details["Base"], {"$start": start}) or 0)
            base -= data_position
        directory = Directory(
            data=data,
            start=start,
            length=len(data) - start,
            data_position=data_position,
            base=base,
            name=details.get("DirName") or info.name,
            tag_name=info.name,
            tag_info=info,
            follows_links=True if "Multi" in details else None,
        )
        if tag == "ipco" and not movie.reads_properties:
            movie.properties = directory
            if session.verbose is not None and directory.length > 0:
                session.verbose.note("[Process ipco box later]")
            return
        table = sub_table(info, self._table)
        reader = details.get("ProcessProc", "") or table.text("PROCESS_PROC")
        group = session.group1
        if table.name == _TRACK_TABLE:
            self._tracks += 1
            session.set_group1(f"Track{self._tracks}")
        session.byte_order = sub_directory_order(details.get("ByteOrder", ""), b"", 0, "MM")
        if directory.length > 0:
            process_directory(session, directory, table, reader or f"{_PREFIX}ProcessMOV")
        if tag == "stbl":
            read_samples(session, movie.samples)
        elif tag == "hdlr" and movie.path[-1:] == ["Media"]:
            session.fields["MediaType"] = session.text("HandlerType")
        elif tag == "minf":
            session.fields["HandlerType"] = ""
        session.set_group1(group)
        session.byte_order = "MM"

    def _read_data(self, info: TagInfo, data: bytes, start: int) -> None:
        """Read the "data" atoms of an iTunes or Keys tag, which tell their type and language."""
        position, verbose = 0, self._session.verbose
        while position + 16 <= len(data):
            length, kind, flags, country, language = _DATA_HEADER.unpack_from(data, position)
            if not length or position + length > len(data):
                break
            is_value = kind == b"data" and length >= 16
            piece = data[position + 16 if is_value else position : position + length]
            position += length
            entry, value, name = info, None, info.text("Format")
            if is_value:
                value, name = self._data_value(info, piece, flags)
            if code := language_code(language, country):
                entry = self._language_entry(info, code, is_listed=is_value)
            if verbose is not None:
                name_of_kind = f" ({_DATA_TYPES[flags]})" if flags in _DATA_TYPES else ""
                details = f"Flags=0x{flags:x}{name_of_kind}, Lang=0x{language:04x}"
                verbose.tag(
                    info.tag_id,
                    entry,
                    value.value if isinstance(value, ScalarReferenceValue) else value,
                    data=data,
                    start=position - len(piece),
                    size=len(piece),
                    position=start + self._base,
                    index=self._index if "START_INDEX" in self._table.variables else None,
                    format_name=name,
                    extra=f", Type='{kind.decode('latin-1')}', {details}",
                )
            if not is_value:
                continue
            path = self._session.path
            directory = path[-1]
            if info.group(1) == "Keys":
                path[-1] = "Keys"
            self._session.found(entry, value)
            path[-1] = directory

    def _data_value(self, info: TagInfo, piece: bytes, flags: int) -> tuple[VmValue, str]:
        """Return a value, and the name of its format."""
        text, name = piece.decode("latin-1"), info.text("Format")
        if encoding := STRING_ENCODINGS.get(flags):
            text = decode_text(text, encoding, "MM")
            return text if info.has("Binary") else text.removesuffix("\0"), name
        if not name:
            name = data_format(flags, len(piece))
        elif (match := _INTEGER_FORMAT_RE.fullmatch(name)) and len(piece) in {1, 2, 4}:
            name = _INTEGERS[len(piece)] + match[1]
        if name:
            count = info.number("Count") or None
            return read_value(piece, 0, name, count, len(piece), "MM")[0], name
        return text if info.value_conv is not None else ScalarReferenceValue(text), ""

    def _read_text(self, info: TagInfo, data: bytes) -> None:
        """Read text in one or more languages."""
        if name := info.text("Format"):
            value, _rational = read_value(data, 0, name, None, len(data), "MM")
            self._session.found(info, value)
            return
        header, position, size = info.number("IText"), 0, len(data)
        while True:
            if header >= 6:
                if position + header > size:
                    return
                position += header
                language = int.from_bytes(data[position - 2 : position])
                length = size - position
            else:
                if position + 4 > size:
                    return
                length, language = struct.unpack_from(">HH", data, position)
                position += 4
                if position + length > size:
                    length -= 4
                    if length < 0 or position + length > size:
                        return
            if not length and position:
                if header >= 6:
                    return
                continue
            code, text = self._decode(info, language, data[position : position + length])
            if header > 6:
                extra = header - 6
                text = data[position - extra - 2 : position - 2].decode("latin-1") + text
            self._session.found(self._language_entry(info, code), text)
            position += length

    def _decode(self, info: TagInfo, language: int, data: bytes) -> tuple[str, str]:
        """Return the language code, if it is not the default one, and the text in UTF-8."""
        text = data.decode("latin-1")
        if (language < 0x400 or language == 0x7FFF) and not data.startswith(b"\xfe\xff"):
            code = _macintosh_language(language) if language else ""
            is_utf8 = not language and _is_utf8(data)
            encoding = "UTF8" if is_utf8 else str(self._session.option("CharsetQuickTime"))
        else:
            code = unpacked_language(language)
            encoding = "UTF8"
            if data.startswith(b"\xfe\xff"):
                encoding, text = "UTF16", text[2:]
        if not info.has("NoDecode"):
            text = decode_text(text, encoding, "MM").rstrip("\0")
        return code, text

    def _read_plain(self, info: TagInfo, data: bytes, position: int) -> None:
        session = self._session
        name = info.text("Format")
        value: VmValue = data.decode("latin-1")
        if name:
            count = info.number("Count") or None
            value, _rational = read_value(data, 0, name, count, len(data), "MM")
        base = session.fields["BASE"]
        if info.has("SetBase"):
            session.fields["BASE"] = position + self._base
        key = session.found(info, value)
        session.fields["BASE"] = base
        is_text = not name or name.startswith("string")
        if key is None or not is_text or info.unknown or info.value_conv or info.has("Binary"):
            return
        raw = session.tags[key].raw
        if isinstance(raw, str) and len(raw) <= _MAX_DECODED_TEXT and not raw.isascii():
            if not _is_utf8(raw.encode("latin-1", "replace")):
                session.tags[key].raw = decode_text(
                    raw, str(session.option("CharsetQuickTime")), "MM"
                )

    def _language_entry(self, info: TagInfo, code: str, *, is_listed: bool = True) -> TagInfo:
        """Return the entry for a tag in another language, such as ``Title-fra``."""
        if not code:
            return info
        key = (f"{self._table.name} {info.name}", f"{info.tag_id}-{code}")
        entry = self._movie.made.get(key)
        if entry is None:
            entry = info.in_language(code)
            self._movie.made[key] = entry
        if is_listed:
            self._movie.languages.append((entry.name, info))
        return entry


def _add_default_languages(session: Session, movie: Movie) -> None:
    """Add a tag without a language for one that is there only in other languages."""
    for name, info in movie.languages:
        tag = session.tags.get(name)
        if tag is None or session.find_tag(info.name, "QuickTime") is not None:
            continue
        group = tag.group1
        key = session.found(info, tag.raw, is_converted=True)
        if key is not None:
            session.tags[key].group1 = group
        if session.verbose is not None:
            session.verbose.say(f"(synthesized default-language tag for QuickTime:{info.name})")


# --- small conversions ------------------------------------------------------------------


def escaped_tag(tag: str) -> str:
    """Show the characters of a tag that are no letters or digits, for messages."""
    return _PLAIN_TAG_RE.sub(lambda match: f"\\x{ord(match[0]):02x}", tag)


def printable_tag(tag: str) -> str:
    """Source: sub PrintableTagID."""
    special = _PLAIN_TAG_RE.findall(tag)
    if len(special) > 2:
        return re.sub(r"^0x0000", "0x", "0x" + tag.encode("latin-1")[:4].hex())
    return marked_tag(tag)


def marked_tag(tag: str) -> str:
    return _PLAIN_TAG_RE.sub(lambda match: f"x{ord(match[0]):02x}", tag)


def _references(data: bytes, *, is_wide: bool) -> str:
    """Tell to which other items an item refers."""
    size = 4 if is_wide else 2
    if len(data) < size + 4:
        return "<err> refers to: "
    item, count = int.from_bytes(data[:size]), int.from_bytes(data[size : size + 2])
    numbers = _numbers(data[size + 2 :], size)
    remark = "" if count == len(numbers) else f" (wrong count: {count})"
    ranges: list[tuple[int, int]] = []
    for number in numbers:
        if ranges and ranges[-1][1] + 1 == number:
            ranges[-1] = ranges[-1][0], number
        else:
            ranges.append((number, number))
    shown = (f"{first}" if first == last else f"{first}-{last}" for first, last in ranges)
    return f"{item}{remark} refers to: {','.join(shown)}"


def _numbers(data: bytes, size: int) -> list[int]:
    return [int.from_bytes(data[at : at + size]) for at in range(0, len(data) - size + 1, size)]


def data_format(flags: int, length: int) -> str:
    """Source: sub QuickTimeFormat."""
    match flags:
        case 0x15 | 0x16:
            name = _INTEGERS.get(length, "")
            return name and name + ("s" if flags == 0x15 else "u")
        case 0x17:
            return "float"
        case 0x18:
            return "double"
        case 0:
            return {1: "int8u", 2: "int16u"}.get(length, "")
        case _:
            return ""


def unpacked_language(number: int, *, keep_default: bool = False) -> str:
    """Return a language of three letters, or nothing for the default. Source: sub UnpackLang."""
    if not number:
        return ""
    code = "".join(chr((number >> shift & 0x1F) + 0x60) for shift in (10, 5, 0))
    if not re.fullmatch(r"[a-z]+", code):
        return "err"
    return "" if code in {"und", "eng"} and not keep_default else code


def language_code(language: int, country: int, *, keep_default: bool = False) -> str:
    """Source: sub GetLangCode."""
    language = 0 if language <= 0xFF else language
    code = unpacked_language(language, keep_default=keep_default)
    if country > 0xFF:
        name = country.to_bytes(2).decode("latin-1")
        if name != "ZZ" and re.fullmatch(r"[A-Z]{2}", name):
            code = code or unpacked_language(language, keep_default=True) or "und"
            code += f"-{name}"
    return code


def _macintosh_language(number: int) -> str:
    if number == 0x7FFF:
        return "un"
    return _MACINTOSH_LANGUAGES.get(number, "")


def _is_utf8(data: bytes) -> bool:
    """Whether text has characters outside ASCII and is valid UTF-8. Source: sub IsUTF8."""
    if data.isascii():
        return False
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


# --- directories with a layout of their own ------------------------------------------------


def process_sample_description(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: sub ProcessSampleDesc."""
    data, end = directory.data, directory.start + directory.length
    position = directory.start + 8
    if position > end:
        return False
    for _entry in range(int.from_bytes(data[4:8])):
        size = int.from_bytes(data[position : position + 4])
        if position + 8 > end or position + size > end:
            if handler := session.text("HandlerType"):
                group = session.group1 or directory.parent or "unknown"
                session.warn(f"Truncated {handler} sample table for {group}")
            break
        process_hybrid(session, replace(directory, start=position, length=size), table)
        if not size:
            break
        position += size
    return True


def process_hybrid(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read binary data that atoms follow. Source: sub ProcessHybrid."""
    data, end = directory.data, directory.start + directory.length
    position = attempt = directory.start + 8
    atoms: int | None = None
    while position <= end - 8:
        size = int.from_bytes(data[attempt : attempt + 4])
        if not re.fullmatch(rb"[\w ]{4}", data[attempt + 4 : attempt + 8]):
            position += 1
            attempt = position
        elif size + attempt in {end, end - 4}:
            # it ends where its parent does, or before a terminator
            atoms = position
            break
        elif size < 8 or size + attempt > end - 8:
            position += 1
            attempt = position
        else:
            attempt += size
    length = directory.length if atoms is None else atoms
    binary_data = "Image::ExifTool::ProcessBinaryData"
    read_directory(session, replace(directory, length=length), table, binary_data)
    if atoms is not None:
        process_mov(session, replace(directory, start=atoms, length=end - atoms), table)
    return True


def process_keys(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read the names of the tags in the ItemList that follows. Source: sub ProcessKeys."""
    movie = session.movie
    if movie is None:
        return False
    data = directory.data
    item_list, user_data = tag_table(f"{_PREFIX}ItemList"), tag_table(_USER_DATA_TABLE)
    position, index, verbose = 8, 1, session.verbose
    if verbose is not None:
        verbose.directory("Keys")
    movie.key_lists += 1
    session.fields["KeysCount"] = movie.key_lists
    while position < len(data) - 4:
        length = int.from_bytes(data[position : position + 4])
        if length < 8 or position + length > len(data):
            break
        namespace = data[position + 4 : position + 8].decode("latin-1")
        full = data[position + 8 : position + length].decode("latin-1").partition("\0")[0]
        short = full
        if namespace == "mdta":
            short = full.removeprefix("com.apple.quicktime.")
        short = short or f"Tag_{namespace}"
        short, info = _known_key(session, (table, item_list, user_data), short, full)
        key, remark = f"{movie.key_lists}.{index}", ""
        if info is not None:
            movie.keys[key] = _key_entry(info, table, item_list, key)
        elif re.fullmatch(r"[-\w. ]+", short, re.ASCII) or re.search(r"\w{4}", short, re.ASCII):
            entry = new_tag_info(item_list, key, _key_name(short))
            entry.properties["Groups"] = {"1": "Keys"}
            movie.keys[key] = entry
            remark = " (Unknown)"
            if verbose is not None:
                verbose.note(f"[adding Keys:{short}]")
        if key in movie.keys:
            movie.keys[key].properties["KeysID"] = short
            if verbose is not None:
                verbose.note(f"Added ItemList Tag {key} = ({namespace}) {full}{remark}")
        position += length
        index += 1
    return True


def _known_key(
    session: Session, tables: tuple[TagTable, TagTable, TagTable], short: str, full: str
) -> tuple[str, TagInfo | None]:
    """Return the name by which a key is known, and its entry if there is one."""
    for name in [short] if short == full else [short, full]:
        for table in tables:
            choice = session.choose(table, name)
            if isinstance(choice, TagInfo):
                return name, choice
        if re.fullmatch(r"\w{3}\xa9", name, re.ASCII):
            # some movies have the name of an atom the wrong way round
            for table in tables[1:]:
                choice = session.choose(table, name[::-1])
                if isinstance(choice, TagInfo):
                    return name[::-1], choice
            return name[::-1], None
    return short, None


def _key_entry(info: TagInfo, table: TagTable, item_list: TagTable, key: str) -> TagInfo:
    groups = info.properties.get("Groups")
    own = dict(groups) if isinstance(groups, dict) else {}
    kept = {
        name: value
        for name, value in info.properties.items()
        if name in {"Name", "Format", "ValueConv", "PrintConv", "Writable", "SubDirectory"}
    }
    kept["Groups"] = {"0": table.group(0), "2": table.group(2), **own, "1": "Keys"}
    return replace(info, table=item_list, tag_id=key, properties=kept, unknown=0, raw_conv=None)


def _key_name(tag: str) -> str:
    name = re.sub(r"[^-0-9a-zA-Z_. ]", "", upper_first(tag).removeprefix("Com."))
    name = re.sub(r"[. ]+(.?)", lambda match: match[1].upper(), name)
    name = re.sub(r"_([a-z])", lambda match: f"_{match[1].upper()}", name)
    name = re.sub(r"([a-z])_([A-Z])", r"\1\2", name)
    return upper_first(name) if len(name) > 1 else f"Tag_{name}"


def process_meta_data(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read the metadata of Sony PSP videos. Source: sub ProcessMetaData."""
    data = directory.data
    if len(data) < 2:
        return False
    position, count, verbose = 2, int.from_bytes(data[:2]), session.verbose
    if verbose is not None:
        verbose.directory("MetaData", count)
    for _entry in range(count):
        if position + 10 > len(data):
            break
        size, tag, language, encoding = struct.unpack_from(">HIHH", data, position)
        if size < 10 or position + size > len(data):
            break
        choice = session.choose(table, str(tag))
        text = data[position + 10 : position + size].decode("latin-1")
        position += size
        if not isinstance(choice, TagInfo):
            continue
        if code := unpacked_language(language):
            default, choice = choice, choice.in_language(code)
            if session.movie is not None:
                session.movie.languages.append((choice.name, default))
        if verbose is not None:
            start = position - len(text)
            verbose.tag(str(tag), choice, text, data=data, start=start, size=len(text))
        if encoding == 1:
            text = decode_text(text, "UTF16", "MM")
        is_binary = encoding == 0 and choice.unknown
        session.found(choice, ScalarReferenceValue(text) if is_binary else text)
    return True


def process_rights(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: sub ProcessRights."""
    data = directory.data
    if session.verbose is not None:
        session.verbose.directory("righ", _eighths(data))
    for position in range(0, len(data) - 7, 8):
        tag = data[position : position + 4].decode("latin-1")
        if tag == "\0\0\0\0":
            break
        if not table.tags(tag):
            if not session.shows_unknown:
                continue
            name = marked_tag(tag)
            entry = new_tag_info(table, tag, f"Unknown_{name}", unknown=1)
            entry.properties["Description"] = f"Unknown {name}"
            table.add(entry)
        name = table.tags(tag)[0].text("Format")
        value = data[position + 4 : position + 8]
        number, _rational = read_value(value, 0, name or "undef", None, 4, "MM")
        handle_tag(
            session,
            table,
            tag,
            number if name else f"0x{value.hex()}",
            data=data,
            data_position=directory.base,
            start=position + 4,
            size=4,
        )
    return True


def process_encoding_parameters(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: sub ProcessEncodingParams."""
    data = directory.data
    if session.verbose is not None:
        session.verbose.directory("Encoding Params", _eighths(data))
    for position in range(0, len(data) - 7, 8):
        tag, value = struct.unpack_from(">4sI", data, position)
        handle_tag(session, table, tag.decode("latin-1"), value)
    return True


def process_nextbase(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: sub ProcessNextbase."""
    if session.verbose is not None:
        session.verbose.directory("Nextbase", size=len(directory.data))
    for match in re.finditer(r"(.*?): +(.*)\x0d", directory.data.decode("latin-1")):
        tag, value, info = match[1], match[2], None
        if not table.tags(tag):
            info = new_tag_info(table, tag, tag_name(tag))
        handle_tag(session, table, tag, value, info=info, size=len(value))
    return True


def _eighths(data: bytes) -> int:
    """How many entries of eight bytes there are."""
    return len(data) // 8


# QuickTime's older language numbers. Source: Font.pm, %ttLang.
_MACINTOSH_LANGUAGES = {
    0: "en",
    1: "fr",
    2: "de",
    3: "it",
    4: "nl-NL",
    5: "sv",
    6: "es",
    7: "da",
    8: "pt",
    9: "no",
    10: "he",
    11: "ja",
    12: "ar",
    13: "fi",
    14: "el",
    15: "is",
    16: "mt",
    17: "tr",
    18: "hr",
    19: "zh-TW",
    20: "ur",
    21: "hi",
    22: "th",
    23: "ko",
    24: "lt",
    25: "pl",
    26: "hu",
    27: "et",
    28: "lv",
    29: "smi",
    30: "fo",
    31: "fa",
    32: "ru",
    33: "zh-CN",
    34: "nl-BE",
    35: "ga",
    36: "sq",
    37: "ro",
    38: "cs",
    39: "sk",
    40: "sl",
    41: "yi",
    42: "sr",
    43: "mk",
    44: "bg",
    45: "uk",
    46: "be",
    47: "uz",
    48: "kk",
    49: "az",
    50: "az",
    51: "hy",
    52: "ka",
    53: "ro",
    54: "ky",
    55: "tg",
    56: "tk",
    57: "mn-MN",
    58: "mn-CN",
    59: "ps",
    60: "ku",
    61: "ks",
    62: "sd",
    63: "bo",
    64: "ne",
    65: "sa",
    66: "mr",
    67: "bn",
    68: "as",
    69: "gu",
    70: "pa",
    71: "or",
    72: "ml",
    73: "kn",
    74: "ta",
    75: "te",
    76: "si",
    77: "my",
    78: "km",
    79: "lo",
    80: "vi",
    81: "id",
    82: "tl",
    83: "ms-MY",
    84: "ms-BN",
    85: "am",
    86: "ti",
    87: "om",
    88: "so",
    89: "sw",
    90: "rw",
    91: "rn",
    92: "ny",
    93: "mg",
    94: "eo",
    128: "cy",
    129: "eu",
    130: "ca",
    131: "la",
    132: "qu",
    133: "gn",
    134: "ay",
    135: "tt",
    136: "ug",
    137: "dz",
    138: "jv",
    139: "su",
    140: "gl",
    141: "af",
    142: "br",
    144: "gd",
    145: "gv",
    146: "ga",
    147: "to",
    148: "el",
    149: "kl",
    150: "az",
}
