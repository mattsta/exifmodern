"""The state of one read: ExifTool's ``$self``, the tags found, and their conversion.

Source: ../exiftool/lib/Image/ExifTool.pm, subs GetTagInfo, FoundTag, GetValue and
ProcessDirectory. Text values are Perl byte strings until they are printed.
"""

from __future__ import annotations

lazy import hashlib
lazy import os
lazy import re
lazy import time
lazy from collections import Counter
lazy from collections.abc import Callable, Container, Iterator
lazy from contextlib import contextmanager, suppress
lazy from dataclasses import field, replace
lazy from enum import Enum
lazy from typing import ClassVar, Protocol

lazy from exifmodern.exiftool_compat.core import convert_file_size
lazy from exifmodern.exiftool_compat.date_format import format_date_time
lazy from exifmodern.exiftool_compat.time_shift import (
    ShiftOffsets,
    TimeShiftError,
    shift_time,
)
lazy from exifmodern.json_types import JsonObject
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ArrayReferenceValue,
    HashReferenceEntry,
    HashReferenceValue,
    ScalarReferenceValue,
    VmScalar,
    VmValue,
)
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import (
    to_integer,
    to_number,
)
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.convert import EvaluateInputs
lazy from exifmodern.safe_expression.vm import perl_string, perl_truthy
lazy from exifmodern.table_engine.asf import stream_type
lazy from exifmodern.table_engine.binary_plist import BinaryPlist
lazy from exifmodern.table_engine.charsets import decode_text, set_output_charset
lazy from exifmodern.table_engine.dashcams import process_gps_log
lazy from exifmodern.table_engine.expressions import ExpressionError, evaluate
lazy from exifmodern.table_engine.file_page import FilePage
lazy from exifmodern.table_engine.file_types import override_file_type
lazy from exifmodern.table_engine.fixups import Fixup
lazy from exifmodern.table_engine.flashpix import hyperlinks
lazy from exifmodern.table_engine.gm import Recording
lazy from exifmodern.table_engine.h264 import H264State
lazy from exifmodern.table_engine.html_dump import DumpFlag
lazy from exifmodern.table_engine.inner_images import read_image_value
lazy from exifmodern.table_engine.jpeg_segments import system_time
lazy from exifmodern.table_engine.jxl import Reconstruction
lazy from exifmodern.table_engine.leica import LeicaTrailer
lazy from exifmodern.table_engine.mxf import MxfState
lazy from exifmodern.table_engine.numbers import words
lazy from exifmodern.table_engine.perl_warnings import clean_warning
lazy from exifmodern.table_engine.quicktime import Movie
lazy from exifmodern.table_engine.structures import (
    as_vm_value,
    convert_structure,
)
lazy from exifmodern.table_engine.tables import (
    Conversion,
    Lookup,
    PerlCode,
    TagInfo,
    TagTable,
    modules_loaded_with,
    new_tag_info,
    tag_priority,
    tag_table,
    translations,
)
lazy from exifmodern.table_engine.timed_metadata import TimedState
lazy from exifmodern.table_engine.validation import Validator
lazy from exifmodern.table_engine.values import ByteOrder, FileData, PathPart, StructureItem
lazy from exifmodern.table_engine.vendor_functions import (
    CODE_CONVERSIONS,
    bit_names,
    is_integer,
    limit_long_values,
    nikon_format_string,
)
lazy from exifmodern.table_engine.verbose import VerboseOutput
lazy from exifmodern.table_engine.xmp import XmpState

# a block of this size has no directory with a tag in it
_EXIF_HEADER_SIZE = 16
# how much of image data ExifTool reads at once for a digest
_HASHED_AT_ONCE = 65536


class _Digest(Protocol):
    def update(self, data: bytes, /) -> None: ...

    def hexdigest(self) -> str: ...


# as aliases, these do not load the modules of video files for every other file
type _MovieState = Movie | None
type _ReconstructionState = Reconstruction | None
type _H264State = H264State | None
type _MxfState = MxfState | None
type _TimedState = TimedState | None
type _Verbose = VerboseOutput | None
type _Page = FilePage | None
type _LeicaTrailer = LeicaTrailer | None
type _Fixup = Fixup | None
type _GmState = Recording | None
type _Validator = Validator | None
type _XmpState = XmpState | None
type _TimeShift = ShiftOffsets | None
type Fields = dict[str, FieldValue]
type FieldValue = VmScalar | Fields
type OptionValue = str | int | None


class Choice(Enum):
    """Why no tag was chosen: the condition needs the value, or no entry applies."""

    NEEDS_VALUE = "needs value"
    NONE = "none"


@dataclass(slots=True)
class FoundTag:
    """A tag as stored: its value before ValueConv and PrintConv."""

    info: TagInfo
    raw: VmValue
    order: float
    directory: str
    group0: str
    group1: str
    document: str
    rational: str | None = None
    # the tags a Composite tag is calculated from, by their number in Require and Desire
    inputs: dict[int, FoundTag] | None = None
    # names of the units, one for each number of the value
    units: VmValue = None
    # the results of ValueConv and PrintConv, once known
    converted: tuple[VmValue, VmValue] | None = None
    path: str = ""
    format: str = ""
    # with the option Struct: where the value belongs in structures and lists, and then what
    # was put together from such values
    places: list[PathPart] = field(default_factory=list)
    structure: StructureItem = None
    keeps_order: bool = False
    # of maker notes: the offsets in them that change when they are put at another place
    fixup: _Fixup = None
    # with the option SaveBin: the bytes that the value was read from
    stored: bytes | None = None

    def set_structure(self, content: StructureItem) -> None:
        """Give the tag a structure or a list as its value."""
        if isinstance(content, dict) or (
            isinstance(content, list) and any(isinstance(item, (dict, list)) for item in content)
        ):
            self.raw, self.structure = "", content
        else:
            self.raw, self.structure = _flat_value(content), None

    @property
    def group2(self) -> str:
        return self.info.group(2)


@dataclass(eq=False)
class Session:
    """Reads one file. ``file`` is its whole content, if values may lie outside a block."""

    file_type: str
    tiff_type: str
    file: FileData | None = None
    options: dict[str, OptionValue] = field(default_factory=dict)
    byte_order: ByteOrder = "MM"
    fields: Fields = field(default_factory=dict)
    # by ExifTool's key: "Name" for the preferred tag, "Name (1)" and so on for others
    tags: dict[str, FoundTag] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    # who wants to hear of each one at once
    on_warning: Callable[[str], None] | None = None
    # whether a warning tells how often it occurred. ExifTool counts only while it reads a file
    counts_warnings: bool = True
    # What ExifModern lacks: directories without a reader, and expressions that fail here and not
    # in Perl, so that a tag is missing. It is for all sessions of the process. Only the tools and
    # the tests look at it: a comparison with ExifTool fails if anything is in it.
    unsupported: ClassVar[Counter[str]] = Counter()
    # the ExifTool modules in use, which decide what Composite tags there are
    modules: set[str] = field(default_factory=lambda: {"Exif"})
    _used_tables: set[str] = field(default_factory=set)
    group0: str = ""
    group1: str = ""
    # added to the group in family 1 of repeated blocks, such as the 2 of "IPTC2"
    group1_suffix: str = ""
    # names of the open directories, after the type of the file
    path: list[str] = field(default_factory=list)
    # the first EXIF block in the file, and where ExifTool takes it to be
    exif_block: bytes | None = None
    exif_position: int = 0
    started: float = field(default_factory=time.perf_counter, repr=False)
    h264_state: _H264State = None
    mxf: _MxfState = None
    timed_state: _TimedState = None
    # the channels of cars by General Motors
    gm: _GmState = None
    # lines for the output before the tags, with the option PrintCSV
    printed_lines: list[str] = field(default_factory=list)
    # maker notes that may be after the image
    leica_trailer: _LeicaTrailer = None
    # what is left to do when everything was read
    at_end: list[Callable[[Session], None]] = field(default_factory=list)
    _image_hash: _Digest | None = field(default=None, repr=False)
    _has_image_data: bool = False
    _excluded: frozenset[str] = field(default=frozenset(), repr=False)
    _requested: frozenset[str] | None = field(default=None, repr=False)
    has_standard_iptc: bool = False
    # store each item of a list as a tag of its own, to build structures from them
    splits_lists: bool = False
    # with the option Struct=2: all items of a list by the identity of its first tag, and the
    # identities of the other tags with items
    flat_lists: dict[int, list[VmScalar]] = field(default_factory=dict)
    flat_items: set[int] = field(default_factory=set)
    # set while a table without unknown entries is read, such as binary data
    hide_unknown: bool = False
    # of the tag that is being converted
    units: VmValue = None
    # how many directories are open
    depth: int = 0
    # what the atoms of a QuickTime-based file share, while one is read
    movie: _MovieState = None
    # what a JPEG XL file has of the JPEG image that it was made from, before it is put together
    reconstruction: _ReconstructionState = None
    # whether the JPEG image that a JPEG XL file was made from is complete
    is_reconstructed: bool = False
    # tells what is read, if someone wants to know
    verbose: _Verbose = None
    xmp: _XmpState = None
    # collects what the parts of the file are, for the option HtmlDump
    page: _Page = None
    # checks for the option Validate, if that is set
    validation: _Validator = None
    # the keys above the value that is read from a property list, and the last tag of one
    plist_keys: list[str] = field(default_factory=list)
    last_plist_tag: TagInfo | None = None
    # of the streams in an AVI file
    riff_codecs: list[str] = field(default_factory=list)
    # pairs of a camera's own time and the time of day
    system_times: list[tuple[float, float]] = field(default_factory=list)
    # the functions End and EndDir that a condition of the user called
    called_ends: set[str] = field(default_factory=set)
    # numbers of the open JUMBF boxes, which make up document numbers such as 1-2
    box_levels: list[int] = field(default_factory=list)
    # of protocol buffers: the names of protocols by directory, and whether a tag has others
    protobuf_prefixes: dict[str, str] = field(default_factory=dict)
    protobuf_tags: dict[tuple[str, str], bool] = field(default_factory=dict)
    _duplicates: Counter[str] = field(default_factory=Counter)
    _blocks: Counter[str] = field(default_factory=Counter)
    _warning_tags: dict[str, FoundTag] = field(default_factory=dict)
    _priorities: dict[str, int] = field(default_factory=dict)
    _list_tags: dict[int, str] = field(default_factory=dict)
    # the entry for Artist, if that is a list
    _artists: TagInfo | None = None
    _processed: dict[int, str] = field(default_factory=dict)
    _time_shift: _TimeShift = None
    # what an expression said with Perl's function warn
    heard: str | None = None
    uses_warnings: bool = False
    known_texts: set[str] = field(default_factory=set)
    # the tag that is being converted, and whether nobody wants to know what is wrong with it
    _converted_key: str = ""
    mutes_conversions: bool = False
    # looks up what is to be written for a tag, while a file is written
    new_value_of: Callable[[str], str | None] | None = None
    # puts tags of the file into an image, for the function SetTags in formats
    write_image: Callable[[str, list[str]], str] | None = None
    _found: int = 0
    _documents: int = 0

    def __post_init__(self) -> None:
        self._ignored_tags = self._names_in("IgnoreTags")
        self._ignored_groups = self._names_in("IgnoreGroups")
        self._excluded = self._names_in("Exclude")
        self.fields = {
            "FILE_TYPE": self.file_type,
            "FileType": self.file_type,
            "TIFF_TYPE": self.tiff_type,
            "Make": "",
            "Model": "",
            "DIR_NAME": "",
            "BASE": 0,
            "LOW_PRIORITY_DIR": {"PreviewIFD": 1},
            **self.fields,
        }
        # the names of the reader and the directories around a tag
        self.path = [self.file_type] if self.file_type else []
        if self.is_requested("Validate"):
            self.set_option("Validate", "1")
        if self.has_option("Validate"):
            self.validation = Validator(self)
        if self.has_option("HtmlDump"):
            self.page = FilePage(self)
        set_output_charset(str(self.option("Charset")), self.warn)
        if self.option("Escape") == "HTML" or self.page is not None:
            # ExifTool loads this module to escape values, and its Composite tags with it
            self.modules |= modules_loaded_with("Image::ExifTool::HTML::Main")

    # --- the $self that expressions see ---------------------------------------

    def field(self, path: tuple[str, ...]) -> VmScalar:
        root, *rest = path
        if root == "VALUE" and rest:
            tag = self.tags.get(rest[0])
            return None if tag is None or isinstance(tag.raw, list) else tag.raw
        if root == "PATH":
            # the directories around this one, such as $$self{PATH}[-2]
            if not rest:
                return ArrayReferenceValue([*self.path])
            place = int(rest[0])
            return self.path[place] if -len(self.path) <= place < len(self.path) else None
        value: FieldValue = self.fields.get(root)
        if root == "OPTIONS" and rest:
            return self.option(rest[0])
        if root == "TAG_EXTRA" and rest:
            tag = self.tags.get(rest[0])
            if rest[1:] == ["Rational"]:
                return None if tag is None else tag.rational
            return None if tag is None else HashReferenceValue(())
        if root == "TAG_INFO" and rest[1:] == ["PrintConv"]:
            return self._lens_names(rest[0])
        for key in rest:
            if isinstance(value, dict):
                value = value.get(key)
            elif isinstance(value, HashReferenceValue):
                value = next((e.value for e in value.entries if e.key == key), None)
            else:
                return None
        return _reference(value)

    def all_fields(self) -> HashReferenceValue:
        reference = _reference({**self.fields, "PATH": ArrayReferenceValue([*self.path])})
        assert isinstance(reference, HashReferenceValue)
        return reference

    def update_field(self, path: list[str], value: VmValue) -> None:
        if path[0] == "VALUE" and len(path) > 1 and (tag := self.tags.get(path[1])) is not None:
            tag.raw = value
            return
        container = self.fields
        for key in path[:-1]:
            inner = container.get(key)
            if not isinstance(inner, dict):
                inner = {}
                container[key] = inner
            container = inner
        container[path[-1]] = value[-1] if isinstance(value, list) else value

    def text(self, name: str) -> str:
        """Return a field of ``$self`` as text."""
        value = self.fields.get(name)
        return "" if isinstance(value, dict) else perl_string(value)

    def try_type(self, file_type: str) -> None:
        """Begin with the reader for a type, and keep what others found before they gave up."""
        self.file_type = file_type
        self.fields["FILE_TYPE"] = file_type
        if self.tags.get("FileType") is None:
            self.fields["FileType"] = file_type
        self.path[:] = [file_type]
        self.byte_order = "MM"

    def option(self, name: str) -> OptionValue:
        return self.options.get(name, _DEFAULT_OPTIONS.get(name))

    def set_option(self, name: str, value: str | None) -> OptionValue:
        """Set an option for what comes, and return its value before."""
        before = self.option(name)
        self.options[name] = value
        if name == "TimeZone" and value:
            os.environ["TZ"] = value
            time.tzset()
        return before

    def group_of_tag(self, key: str, family: int) -> str:
        """Return a group of a tag that was found, or an empty text."""
        tag = self.tags.get(key)
        if tag is None:
            return ""
        return [tag.group0, tag.group1, tag.group2][family] if 0 <= family < 3 else ""

    def _names_in(self, option: str) -> frozenset[str]:
        """Return the names of tags or groups that an option lists, without the groups of tags."""
        items = re.findall(r"[-\w?*:#]+", str(self.option(option) or ""), re.ASCII)
        return frozenset(item.rpartition(":")[2].rstrip("#").lower() for item in items)

    def end_reconstruction(self) -> None:
        """Go on with the usual rules for the boxes of a file."""
        self.reconstruction, self.is_reconstructed = None, True

    def has_option(self, name: str) -> bool:
        """Whether an option is switched on. In Perl the text "0" is false too."""
        return self.option(name) not in {None, "", "0", 0}

    def keep_stored(self, key: str | None, data: bytes, start: int, size: int) -> None:
        """Keep the bytes that a tag was read from, if the option SaveBin asks for them."""
        if key is not None and self.has_option("SaveBin"):
            self.tags[key].stored = bytes(data[start : start + size])

    @property
    def keeps_flat_tags(self) -> bool:
        """Whether to have the tags of the fields of structures as well as the structures."""
        return str(self.option("Struct")) == "2"

    def is_requested(self, name: str) -> bool:
        """Whether a tag was asked for by name. Some are not extracted otherwise."""
        if self._requested is None:
            names = re.findall(r"[-\w?*:#]+", str(self.option("RequestTags") or "").lower())
            self._requested = frozenset(name.rstrip("#") for name in names)
        return name.lower() in self._requested

    def wants_data(self, name: str) -> bool:
        """Whether to read large data for a tag, and not only its size."""
        if self.is_requested(name):
            return True
        return self.has_option("Binary") and name.lower() not in self._excluded

    def binary_data(self, name: str, start: int, size: int) -> str | None:
        """Read large data for a tag, or only tell their size. Source: sub ExtractBinary."""
        is_told = self.validation is not None or self.verbose is not None
        if not is_told and not self.wants_data(name):
            return f"Binary data {size} bytes"
        data = b"" if self.file is None else self.file[start : start + size]
        if len(data) == size:
            return data.decode("latin-1")
        self.warn(f"Error reading {name} from file")
        return None

    def wants_block(self, name: str) -> bool:
        """Whether to extract a directory as a whole, too."""
        return self.has_option("MakerNotes") or self.is_requested(name)

    def wants_costly_tag(self, name: str) -> bool:
        """Whether to calculate a tag that takes too long to have it among all others."""
        return self.is_requested(name) or int(self.option("RequestAll") or 0) > 2

    def requests_prefix(self, prefix: str) -> bool:
        """Whether a tag whose name starts with ``prefix`` was asked for."""
        self.is_requested(prefix)
        return any(name.startswith(prefix) for name in self._requested or ())

    @property
    def h264(self) -> H264State:
        """What was found in H.264 video so far."""
        if self.h264_state is None:
            self.h264_state = H264State()
        return self.h264_state

    @property
    def timed(self) -> TimedState:
        """What was found in metadata with times so far."""
        if self.timed_state is None:
            self.timed_state = TimedState()
        return self.timed_state

    @property
    def uses_mwg(self) -> bool:
        """Whether to follow the rules of the Metadata Working Group. Source: MWG.pm."""
        return self.has_option("MWG")

    @property
    def checks_places(self) -> bool:
        """Whether it matters where in a file metadata are."""
        return self.validation is not None or self.uses_mwg

    def is_in_place(self, kind: str, places: Container[str]) -> bool:
        """Whether metadata are where they belong. If not, those rules say to ignore them."""
        path = "-".join(self.path)
        if path in places:
            return True
        if self.uses_mwg:
            self.warn(f"Ignored non-standard {kind} at {path}")
        else:
            self.warn(f"Non-standard {kind} at {path}", 1)
        return False

    def note_standard_block(self, kind: str) -> None:
        """Count metadata at their usual place, where there should be one block of a kind."""
        key = f"Has{kind}"
        if self.text(key):
            self.warn(f"Duplicate {kind} at {'-'.join(self.path)}")
        self.fields[key] = 1

    @property
    def wants_image_hash(self) -> bool:
        return self.is_requested("ImageDataHash")

    def hash_image(self, data: bytes, name: str = "", expected: int = 0) -> None:
        """Add image data to the digest of all of it. Source: Writer.pl, sub ImageDataHash.

        With ``name``, tell how much it was, and warn if there should be ``expected`` bytes, but a
        whole part of those that ExifTool reads at once is missing.
        """
        digest = self._image_hash
        if digest is None:
            kind = str(self.option("ImageHashType") or "MD5").lower()
            digest = self._image_hash = hashlib.new(kind, usedforsecurity=False)
        digest.update(data)
        self._has_image_data = self._has_image_data or bool(data)
        if name and -(-len(data) // _HASHED_AT_ONCE) * _HASHED_AT_ONCE < expected:
            self.warn(f"Error reading {name} data")
        if name and data and self.verbose is not None:
            self.verbose.note(f"(ImageDataHash: {len(data)} bytes of {name} data)")

    def add_image_hash(self) -> None:
        if self._image_hash is not None and self._has_image_data:
            self.add_extra_tag("ImageDataHash", self._image_hash.hexdigest())

    def valid_image(self, data: str, key: str) -> str | None:
        """Return the data of a JPEG image. One that is none is wrong only if it was asked for.

        Source: ../exiftool/lib/Image/ExifTool.pm, sub ValidateImage.
        """
        if data == "none":
            return None
        is_image = data.startswith(("Binary data", "\xff\xd8\xff"))
        if not is_image and data[1:4] == "\xd8\xff\xdb":
            # the first byte is wrong in the previews of some Minolta cameras
            return "\xff" + data[1:]
        if is_image or self.has_option("IgnoreMinorErrors"):
            return data
        if self.is_requested(key.partition(" ")[0]):
            self.warn(f"{key} is not a valid JPEG image", 1)
            return None
        return data

    def extract_preview(self, start: int, size: int) -> bytes | None:
        """Read a preview outside the block that tells of it, or return ``None``.

        ExifTool only looks at it if data are asked for, or to check or show all. One that is not
        there is only named by its size otherwise.
        Source: ../exiftool/lib/Image/ExifTool.pm, sub ExtractBinary.
        """
        self.fields |= {"PreviewImageStart": start, "PreviewImageLength": size}
        data = self.file[start : start + size] if self.file is not None and start >= 0 else b""
        is_read = len(data) == size
        is_shown = self.validation is not None or self.verbose is not None
        if not is_shown and not self.wants_data("PreviewImage"):
            is_there = is_read and _IMAGE_START.match(data)
            return data if is_there else f"Binary data {size} bytes".encode()
        if is_read:
            return data
        self.fields["PreviewError"] = 1
        return None

    def extract_block(self, name: str, data: bytes, info: TagInfo | None = None) -> bool:
        """Store a block that the option BlockExtract or its name asks for as a tag.

        Return whether to leave out the tags in it, which the option does from 2 on. ``info`` is
        the entry of the block, if it has one in the table around it.
        """
        if not self.has_option("BlockExtract") and not self.is_requested(name):
            return False
        if info is None:
            self.add_extra_tag(name, data.decode("latin-1"))
        else:
            self.found(info, data.decode("latin-1"))
        return to_number(self.option("BlockExtract")) > 1

    def add_block(self, name: str, data: bytes) -> None:
        """Store a whole block of metadata as a tag, if that was asked for by name."""
        if self.is_requested(name):
            self.add_extra_tag(name, data.decode("latin-1"))

    def add_exif_block(self) -> None:
        """Store the EXIF of a file as a tag, if there is more than a header."""
        if self.exif_block is not None and len(self.exif_block) > _EXIF_HEADER_SIZE:
            self.add_block("EXIF", self.exif_block)

    def shown_date(self, text: str, pattern: str = "") -> str | None:
        """Print a date, moved and in the format that was asked for. Source: sub ConvertDateTime.

        ``pattern`` replaces the format of the options, and then a date has to be one.
        """
        if shift := self.option("GlobalTimeShift"):
            text = self._shifted_date(text, str(shift))
        is_strict = bool(pattern) or self.has_option("StrictDate")
        pattern = pattern or str(self.option("DateFormat") or "")
        return format_date_time(text, pattern, is_strict=is_strict) if pattern else text

    def _shifted_date(self, text: str, shift: str) -> str:
        """The first date tells how much time a shift is, and all others move by that."""
        keys: list[str] = []
        if match := _TAG_SHIFT_RE.match(shift):
            shift = match[3] + shift[match.end() :]
            keys = [key for key in self._keys_named(match[2]) if self._has_groups(key, match[1])]
        if self._time_shift is None:
            self._time_shift = ShiftOffsets()
            requested = str(self.option("RequestTags") or "").split()
            dates = (key for name in requested for key in self._keys_named(name))
            for key in keys[:1] or filter(self._is_date, dates):
                date = self.value_of(key)
                if isinstance(date, str):
                    with suppress(TimeShiftError):
                        shift_time(date, shift, 0, self._time_shift)
                        break
        try:
            return shift_time(text, shift, 0, self._time_shift)
        except TimeShiftError:
            return text

    def key_of(self, request: str) -> str:
        """Return the key of a tag such as ``exif:Make``, or an empty text. Source: sub GetValue."""
        if request in self.tags:
            return request
        groups, _, name = request.rpartition(":")
        wanted = ":".join(part for part in groups.split(":") if part.lower() not in {"*", "all"})
        keys = [key for key in self._keys_named(name) if self._has_groups(key, wanted)]
        if not groups:
            keys = [key for key in keys if "(" not in key]

        def rank(key: str) -> tuple[bool, int]:
            # the one without a number comes first, and then the last one that was found
            number = key.partition(" (")[2].rstrip(")")
            return bool(number), -int(number or 0)

        return min(keys, key=rank, default="")

    def _keys_named(self, name: str) -> list[str]:
        lower = name.lower()
        return sorted(key for key in self.tags if key.partition(" (")[0].lower() == lower)

    def _has_groups(self, key: str, groups: str) -> bool:
        """Whether a tag is in groups such as ``1XMP-xmp:``. A number is that of the family."""
        for name in filter(None, groups.split(":")):
            family = name[:1] if name[:1].isdigit() else ""
            wanted = name.removeprefix(family)
            if family and self.group_of_tag(key, int(family)).lower() != wanted.lower():
                return False
            if not family and not self.is_in_groups(self.tags[key], wanted):
                return False
        return True

    def _is_date(self, key: str) -> bool:
        """Whether a tag is printed as a date, so that GlobalTimeShift moves it."""
        conversion = self.tags[key].info.print_conv
        source = conversion.source if isinstance(conversion, PerlCode) else conversion
        return "date" in key.lower() and isinstance(source, str) and "ConvertDateTime" in source

    def use_table(self, table_name: str) -> None:
        """Take note of a table's module, for the Composite tags."""
        self.modules |= modules_loaded_with(table_name)

    @property
    def fast_level(self) -> int:
        """How much of a file may be left out: 1 for ExifTool's -fast, 2 for -fast2 and so on."""
        return int(self.option("FastScan") or 0)

    @property
    def unknown_level(self) -> int:
        return int(self.option("Unknown") or 0)

    @property
    def shows_unknown(self) -> bool:
        """Whether tags that no table knows are of interest, if only to tell about them."""
        # a writer has the option, but prints for itself
        is_verbose = self.verbose is not None or self.has_option("Verbose")
        return is_verbose or self.unknown_level > 0

    @property
    def names_unknown(self) -> bool:
        """Whether tags that no table knows get a name."""
        return self.shows_unknown or self.page is not None

    @property
    def base(self) -> int:
        value = self.fields["BASE"]
        return value if isinstance(value, int) else 0

    def _lens_names(self, tag_name: str) -> VmScalar:
        """Return the PrintConv of a tag, for code that looks up lens names in it."""
        tag = self.tags.get(tag_name)
        conversion = tag.info.print_conv if tag is not None else None
        if isinstance(conversion, Lookup):
            return conversion.reference
        if isinstance(conversion, list):
            return ArrayReferenceValue(
                [item.reference if isinstance(item, Lookup) else None for item in conversion]
            )
        return "code" if conversion is not None else None

    def lens_types(self) -> dict[str, str] | None:
        """Return the names in the PrintConv of the LensType tag that was found."""
        tag = self.tags.get("LensType")
        conversion = tag.info.print_conv if tag is not None else None
        if isinstance(conversion, list) and conversion:
            conversion = conversion[0]
        return conversion.entries if isinstance(conversion, Lookup) else None

    def warn(self, message: str, minor: int = 0) -> bool:
        """Store a warning as a tag, with the number of times it occurs.

        ``minor`` has ExifTool's levels. With 4 added to them, it is not counted. Returns
        ``False`` if minor errors are to be ignored, and so a reader should go on.

        Source: ../exiftool/lib/Image/ExifTool.pm, sub Warn.
        """
        if minor and self.has_option("IgnoreMinorErrors"):
            return False
        if minor & 3 == 3 and self.validation is not None:
            return False
        unwanted = self.option("NoWarning")
        if unwanted and re.search(str(unwanted), message):
            return True
        if minor:
            message = f"{'[Minor]' if minor & 3 == 2 else '[minor]'} {message}"
        if message not in self.warnings:
            self.warnings.append(message)
            if self.verbose is not None:
                self.verbose.value("Warning", message)
            if self.on_warning is not None:
                self.on_warning(message)
            key = self.found(tag_table(_EXTRA_TABLE).tags("Warning")[0], message)
            if key is not None:
                self._warning_tags[message] = self.tags[key]
        elif not self.counts_warnings or minor & 4:
            return True
        elif (tag := self._warning_tags.get(message)) is not None:
            self._blocks[message] += 1
            tag.raw = f"{message} [x{self._blocks[message] + 1}]"
        return True

    def stop_counting_warnings(self) -> None:
        """Do not count warnings any more that came more than once.

        ExifTool adds the numbers to them after each file, also after one that is inside another
        one, and then it does not find them again.
        """
        self._warning_tags = {
            message: tag for message, tag in self._warning_tags.items() if not self._blocks[message]
        }

    def show_trailer(self, name: str, start: int, data: FileData, size: int) -> None:
        """Tell where data after the end of an image are. Source: Writer.pl, sub DumpTrailer."""
        if self.page is not None:
            meaning = "[Unknown trailer]" if name == "Unknown" else f"{name} trailer"
            shown = min(size, len(data) - start) if start >= 0 else 0
            if shown > 0:
                self.page.show(start, shown, meaning, flags=DumpFlag.SHORT)
        elif self.verbose is not None:
            self.verbose.trailer(name, data, start, size)

    def warn_if_validating(self, message: str, minor: int = 0) -> None:
        """Warn of something that matters only for the option Validate."""
        if self.validation is not None:
            self.warn(message, minor)

    def override_file_type(
        self, file_type: str, mime_type: str = "", usual: str | None = None
    ) -> None:
        override_file_type(self, file_type, mime_type, usual)
        self.fields["FileType"] = file_type

    def set_priority_directory(self) -> None:
        self.fields["PRIORITY_DIR"] = self.text("DIR_NAME")

    def add_extra_tag(self, name: str, value: VmValue) -> str | None:
        """Store one of the tags that do not belong to a format, such as ``ImageWidth``."""
        if self.verbose is not None:
            self.verbose.value(name, value)
        table = tag_table(_EXTRA_TABLE)
        if entries := table.tags(name):
            return self.found(entries[0], value)
        info = new_tag_info(table, name, name)
        info.properties["Groups"] = dict.fromkeys("012", "ExifTool")
        return self.found(info, value, group0="ExifTool", group1="ExifTool")

    def value_of(self, key: str, *, is_printed: bool = False) -> VmValue:
        """Return a tag's value after ValueConv, or as it is printed, by ExifTool's key."""
        tag = self.tags.get(key)
        return None if tag is None else self.value_and_print(tag)[is_printed]

    def raw_value_in_document(self, name: str, number: int, group1: str = "") -> VmValue:
        """Return the value of the first tag in a document, such as ``Doc1``, of the file."""
        for tag in self.tags.values():
            if tag.info.name == name and tag.document == str(number):
                if group1 in {"", tag.group1}:
                    return tag.raw
        return None

    def video_matrix(self) -> str:
        """Return the transformation matrix of the video track, if there is one."""
        by_name: dict[str, list[FoundTag]] = {"HandlerType": [], "MatrixStructure": []}
        for tag in self.tags.values():
            if tag.info.name in by_name:
                by_name[tag.info.name].append(tag)
        groups = [tag.group1 for tag in by_name["HandlerType"] if tag.raw == "vide"]
        matrices = {tag.group1: tag for tag in by_name["MatrixStructure"]}
        if not groups or groups[0] not in matrices:
            return ""
        return perl_string(self.value_and_print(matrices[groups[0]])[0])

    def evaluate(self, source: str, inputs: EvaluateInputs) -> VmValue:
        """Run an expression. One that fails gives ``undef``, as with ``eval`` in Perl."""
        try:
            value = evaluate(self, source, inputs)
        except ExpressionError as error:
            self.note_failure(error, source)
            return None
        # a list in scalar context is its last item
        return (value[-1] if value else None) if isinstance(value, list) else value

    def note_failure(self, error: ExpressionError, source: str) -> None:
        """Count an expression that failed, unless Perl cannot run it either."""
        text = str(error)
        if not _PERL_ERROR_RE.match(text) and not _OUTSIDE_RE.match(text):
            summary = " ".join(source.split())[:_SOURCE_LENGTH]
            self.unsupported[f"{error} in: {summary}"] += 1

    def _evaluate_telling(
        self, kind: str, info: TagInfo, source: str, inputs: EvaluateInputs
    ) -> VmValue:
        """Run a part of a tag table, and warn of what Perl warns of if someone looks for that.

        That is with -v and -b, and always for what decides whether there is a tag. ExifTool
        converts the others only when it prints them. Then only -b prints a warning, which comes
        too late for a tag. While it writes, only conditions matter.
        """
        is_condition = kind == "Condition"
        is_wanted = self.verbose is not None or kind == "RawConv"
        # binary output is of values that are not printed
        is_wanted = is_wanted or (kind == "ValueConv" and self.has_option("Binary"))
        if not is_condition and (self.mutes_conversions or not is_wanted):
            return self.evaluate(source, inputs)
        self.heard, self.known_texts, self.uses_warnings = None, set(), True
        try:
            value = evaluate(self, source, inputs)
        except ExpressionError as error:
            if not _PERL_ERROR_RE.match(str(error)):
                return self.evaluate(source, inputs)
            self.heard, value = str(error), None
        finally:
            self.uses_warnings = False
        # nobody asks why a condition is true
        if self.heard is not None and not (is_condition and perl_truthy(value)):
            heard = clean_warning(self.heard)
            self.warn(f"{kind} {self._converted_key or info.name}: {heard}")
        return (value[-1] if value else None) if isinstance(value, list) else value

    def number(self, source: str, inputs: EvaluateInputs) -> int | None:
        """Run an expression that gives a whole number, or return ``None``."""
        value = self.evaluate(source, inputs)
        text = perl_string(value)
        return to_integer(value) if is_integer(text) else None

    # --- choosing and storing tags ---------------------------------------------

    def choose(
        self,
        table: TagTable,
        tag_id: str,
        value: str | None = None,
        format_name: str = "",
        count: int = 0,
    ) -> TagInfo | Choice:
        """Return the entry that applies to a tag, by trying each one's condition."""
        entries = table.tags(tag_id)
        if tag_id == _ARTIST and self.uses_mwg and table.name == "Image::ExifTool::Exif::Main":
            if self._artists is None:
                self._artists = artist_list(entries[0])
            return self._artists
        for info in entries:
            condition = info.text("Condition")
            if condition:
                if value is None and _needs_value(condition):
                    return Choice.NEEDS_VALUE
                inputs: EvaluateInputs = {
                    "$valPt": ScalarReferenceValue(value or ""),
                    "$format": format_name,
                    "$count": count,
                }
                if not perl_truthy(self._evaluate_telling("Condition", info, condition, inputs)):
                    continue
            if info.unknown and not self.names_unknown:
                # they can be written, and are checked, without being asked for
                is_used = self.validation is not None or self.fields.get("IsWriting")
                if not is_used or info.has("AddedUnknown"):
                    return Choice.NONE
            return info
        if not self.hide_unknown and tag_id.isdigit() and self.names_unknown:
            info = _unknown_tag(table, tag_id)
            if not entries:
                table.add(info)
            return info
        return Choice.NONE

    def found(
        self,
        info: TagInfo,
        value: VmValue,
        *,
        group0: str = "",
        group1: str = "",
        rational: str | None = None,
        inputs: dict[int, FoundTag] | None = None,
        is_converted: bool = False,
        format_name: str = "",
    ) -> str | None:
        """Store a value and return its key, or ``None`` if the tag does not want it."""
        if self._ignored_groups:
            # ExifTool sets the group of a tag's directory after this
            is_set_later = bool(info.table.text("SET_GROUP1"))
            location = info.group(1) if is_set_later else group1 or self._group1(info)
            names = (group0 or self.group0 or info.group(0), location)
            for family, name in enumerate(names):
                if {name.lower(), f"{family}{name.lower()}"} & self._ignored_groups:
                    return None
        if info.raw_conv is not None and not is_converted:
            value = self.raw_conversion(info, value, inputs)
            if value is None:
                return None
            if not isinstance(value, HashReferenceValue):
                inputs = None  # RawConv replaced them
        key = info.name
        if self._ignored_tags and self._is_ignored(key, self._ignored_tags):
            return None
        is_flat_item = False
        if key in self.tags:
            if list_key := self._list_tags.get(id(info)):
                stored = self.tags[list_key]
                items = _items_of(stored.raw)
                added = _items_of(value)
                if not self.splits_lists:
                    stored.raw = [*items, *added]
                    return list_key
                self.flat_lists.setdefault(id(stored), [*items]).extend(added)
                is_flat_item = True
            key = self._key_for_duplicate(info, stays_behind=is_flat_item)
        elif priority := self._priority(info):
            self._priorities[key] = priority
        self._found += 1
        document = self.text("DOC_NUM")
        if document:
            self._documents = max(self._documents, int(document.partition("-")[0]))
        tag = self.tags[key] = FoundTag(
            info=info,
            raw=value,
            order=self._found,
            directory=self.text("DIR_NAME"),
            group0=group0 or self.group0 or info.group(0),
            group1=group1 or self._group1(info),
            document=document,
            rational=rational,
            inputs=inputs,
            path="-".join(self.path),
            format=format_name,
        )
        if is_flat_item:
            self.flat_items.add(id(tag))
        elif info.has("List") and (not self.splits_lists or self.keeps_flat_tags):
            self._list_tags[id(info)] = key
        if info.table.name not in self._used_tables:
            self._used_tables.add(info.table.name)
            self.modules |= modules_loaded_with(info.table.name)
        if self.validation is not None and not _is_reference(value):
            self.validation.check_value(self.tags[key])
        return key

    def _is_ignored(self, name: str, ignored: frozenset[str]) -> bool:
        if "all" in ignored:
            return not self.is_requested(name)
        return name.lower() in ignored

    def _group1(self, info: TagInfo) -> str:
        if self.group1.startswith("+"):
            # a number for the group that the tag has anyway
            return info.group(1) + self.group1[1:]
        return self.group1 or info.group(1) + self.group1_suffix

    def found_structure(self, info: TagInfo, content: StructureItem) -> None:
        """Store a structure as it is in the file, or add it to the list for its tag."""
        list_key = self._list_tags.get(id(info)) if info.name in self.tags else None
        if list_key is not None:
            tag = self.tags[list_key]
            items = tag.structure if tag.structure is not None else tag.raw
            known = items if isinstance(items, list) else [items]
            tag.set_structure([*known, content])
        elif (key := self.found(info, "")) is not None:
            self.tags[key].set_structure(content)
            self.tags[key].keeps_order = True

    def remove(self, key: str) -> None:
        self.tags.pop(key, None)
        self._priorities.pop(key, None)

    def swap(self, first: str, second: str) -> None:
        """Exchange the tags with two keys, so that the other one is preferred."""
        self.tags[first], self.tags[second] = self.tags[second], self.tags[first]
        priorities = self.priority_of(first), self.priority_of(second)
        self._priorities[second], self._priorities[first] = priorities

    def priority_of(self, key: str) -> int:
        return self._priorities.get(key, 1)

    def _priority(self, info: TagInfo) -> int | None:
        text = info.text("Priority") or info.table.text("PRIORITY")
        if text:
            return int(text)
        return 0 if info.has("Avoid") else None

    def _key_for_duplicate(self, info: TagInfo, *, stays_behind: bool = False) -> str:
        name, directory = info.name, self.text("DIR_NAME")
        self._duplicates[name] += 1
        next_key = f"{name} ({self._duplicates[name]})"
        previous, document = self.tags[name], self.text("DOC_NUM")
        # the first warning stays, also when it is that of a document inside the file
        is_kept = bool(document) or name == "Warning" or not previous.document
        old_priority = self._priorities.get(name) or int(is_kept)
        priority = self._priority(info)
        if priority is None:
            low = self.fields.get("LOW_PRIORITY_DIR")
            is_low = isinstance(low, dict) and ("*" in low or directory in low)
            priority = 0 if is_low else 1
        elif not priority and directory and directory == self.text("PRIORITY_DIR"):
            priority = 1
        is_elsewhere = bool(document) and document != previous.document
        if stays_behind or priority < old_priority or is_elsewhere:
            self._priorities[next_key] = priority
            return next_key
        if name in self._priorities:
            self._priorities[next_key] = self._priorities[name]
        self.tags[next_key] = previous
        for identity, key in self._list_tags.items():
            if key == name:
                self._list_tags[identity] = next_key
        self._priorities[name] = priority
        return name

    def find_tag(self, name: str, group: str = "", document: str | None = None) -> FoundTag | None:
        """Return the preferred tag with a name, in a group of any family if one is given."""
        keys = [name, *(f"{name} ({n})" for n in range(self._duplicates[name], 0, -1))]
        if not group and document is None:
            return self.tags.get(name)
        for key in keys if group else reversed(keys):
            tag = self.tags.get(key)
            if tag is None or (document is not None and tag.document != document):
                continue
            if not group or self.is_in_groups(tag, group):
                return tag
        return None

    def is_in_groups(self, tag: FoundTag, names: str) -> bool:
        """Whether a tag is in all of some groups, such as ``Doc1:XMP``, of any family."""
        groups = {tag.group0.lower(), tag.group1.lower(), tag.group2.lower()}
        groups.add(f"doc{tag.document}" if tag.document else "main")
        if self.option("SavePath"):
            groups.add(tag.path.lower())
        return all(name.lower() in groups for name in names.split(":") if name)

    def adopt(
        self,
        name: str,
        value: VmValue,
        printed: VmValue,
        groups: tuple[str, str, str],
        table_name: str = "",
    ) -> FoundTag | None:
        """Add a tag that another reader found, so that Composite tags can use it."""
        self.modules |= modules_loaded_with(table_name)
        priority = tag_priority(table_name, name)
        table = TagTable("", {"GROUPS": {str(i): group for i, group in enumerate(groups)}})
        info = new_tag_info(table, name, name)
        if priority is not None:
            info.properties["Priority"] = str(priority)
        key = self.found(info, value)
        if key is None:
            return None
        self.tags[key].converted = (value, printed)
        return self.tags[key]

    @property
    def document_count(self) -> int:
        return self._documents

    def raw_conversion(
        self, info: TagInfo, value: VmValue, inputs: dict[int, FoundTag] | None = None
    ) -> VmValue:
        conversion = info.raw_conv
        if isinstance(conversion, PerlCode):
            return self._run_code(conversion, value, None)
        assert isinstance(conversion, str)
        if "RIFFStreamCodec" in conversion:
            number = self.fields.get("RIFFStreamNum")
            index = number - 1 if isinstance(number, int) else 0
            self.riff_codecs += ["Unknown"] * (index + 1 - len(self.riff_codecs))
            self.riff_codecs[index] = value if isinstance(value, str) else "Unknown"
            return value
        if "SystemTimeList" in conversion:
            # times of a GoPro camera by which other ones are converted
            pair = words(perl_string(value))
            if len(pair) == 2:
                self.system_times.append((to_number(pair[0]), to_number(pair[1])))
            return value
        if "ProcessGPSLog(" in conversion:
            text = perl_string(value).rstrip("\0")
            if text and self.has_option("ExtractEmbedded"):
                process_gps_log(self, text)
            return text
        if "ExtractInfo(" in conversion:
            return read_image_value(self, info, perl_string(value))
        variables = {**_value_inputs(value), "$tag": info.name}
        if "$tagInfo" in conversion:
            variables["$tagInfo"] = properties_for_perl(info.properties)
        if inputs is not None:
            raw = _in_order(inputs, [tag.raw for tag in inputs.values()])
            keys = [HashReferenceEntry(str(i), tag.info.name) for i, tag in inputs.items()]
            variables |= {"$val": HashReferenceValue(tuple(keys)), "@val": raw}
        result = self._evaluate_telling("RawConv", info, conversion, variables)
        if result is not None and "require Image::" in conversion:
            for module in _REQUIRED_MODULE_RE.findall(conversion):
                self.modules |= modules_loaded_with(f"{module}::Main")
        if "gleByteOrder(" in conversion or "SetByteOrder(" in conversion:
            # these change the order for everything that follows
            order = self.evaluate(f"{conversion}; GetByteOrder()", variables)
            if order in {"II", "MM"}:
                self.byte_order = "II" if order == "II" else "MM"
        return result

    # --- directories -----------------------------------------------------------

    @contextmanager
    def directory(self, name: str, *, in_path: bool = True) -> Iterator[None]:
        """Read a directory, then restore what belongs to the one around it.

        One that is all of a file is not ``in_path``: the path starts with the file's reader.
        """
        order = self.byte_order
        saved = {key: self.fields.get(key) for key in _DIRECTORY_FIELDS}
        self._list_tags = {}
        self.fields["DIR_NAME"] = name
        if self.validation is not None:
            self.validation.directories.add(name)
        self.depth += 1
        is_shown = self.verbose is not None and in_path
        indent = "" if self.verbose is None else self.verbose.indent
        if self.verbose is not None and is_shown:
            self.verbose.enter()
        path = [*self.path]
        if in_path:
            self.path.append(name)
        try:
            yield
        finally:
            self.path[:] = path
            self.depth -= 1
            if self.verbose is not None:
                self.verbose.indent = indent
            self.fields.update(saved)
            self.byte_order = order

    @contextmanager
    def indented(self) -> Iterator[None]:
        """Indent verbose output for tags that are in no directory of their own."""
        verbose = self.verbose
        if verbose is None:
            yield
            return
        indent = verbose.indent
        verbose.enter()
        try:
            yield
        finally:
            verbose.indent = indent

    @contextmanager
    def without_unknown_tags(self) -> Iterator[None]:
        """Do not make up tags for data that a table does not know."""
        hidden, self.hide_unknown = self.hide_unknown, True
        try:
            yield
        finally:
            self.hide_unknown = hidden

    @contextmanager
    def numbered_groups(self, kind: str, *, first: int) -> Iterator[None]:
        """Count blocks of a kind, and give the groups of repeated ones their number.

        ``first`` is how many there may be without a number.
        """
        self._blocks[kind] += 1
        number = self._blocks[kind]
        saved = self.group1_suffix
        if number > first:
            self.group1_suffix = str(number if first else number + 1)
        try:
            yield
        finally:
            self.group1_suffix = saved

    @contextmanager
    def low_priority(self, name: str) -> Iterator[None]:
        """Prefer other tags to those in directories with a name, or ``*`` for all."""
        low = self.fields["LOW_PRIORITY_DIR"]
        assert isinstance(low, dict)
        self.fields["LOW_PRIORITY_DIR"] = {**low, name: 1}
        try:
            yield
        finally:
            self.fields["LOW_PRIORITY_DIR"] = low

    @contextmanager
    def new_document(self) -> Iterator[None]:
        """Give the tags found inside a document number of their own."""
        self.fields["DOC_NUM"] = self.next_document()
        try:
            yield
        finally:
            self.fields.pop("DOC_NUM", None)

    @contextmanager
    def document_if_used(self) -> Iterator[None]:
        """Give the tags found inside a document number, which is free again without any."""
        outer, found = self.fields.get("DOC_NUM"), self._found
        self.fields["DOC_NUM"] = self.next_document()
        try:
            yield
        finally:
            if outer is None:
                self.fields.pop("DOC_NUM", None)
            else:
                self.fields["DOC_NUM"] = outer
            if self._found == found:
                self._documents -= 1

    def set_document(self, number: int) -> None:
        self.fields["DOC_NUM"] = str(number)
        self._documents = max(self._documents, number)

    def next_document(self) -> str:
        self._documents += 1
        return str(self._documents)

    @property
    def found_count(self) -> int:
        return self._found

    def set_group1(self, group: str) -> None:
        """Give all tags found from now on a group in family 1. An empty one ends that."""
        self.group1 = group
        if group:
            self.fields["SET_GROUP1"] = group
        else:
            self.fields.pop("SET_GROUP1", None)

    def regroup(self, first: int, group: str) -> None:
        """Change the group in family 1 of the tags after the first ones found."""
        for tag in reversed(self.tags.values()):
            if tag.order > first:
                tag.group1 = group

    def start_file(self, data: bytes) -> dict[int, str]:
        """Read a file inside this one. Return the directories read so far, for later."""
        processed, self._processed = self._processed, {}
        self.file = data
        return processed

    def end_file(self, outer: FileData | None, processed: dict[int, str]) -> None:
        self.file, self._processed = outer, processed

    @contextmanager
    def own_positions(self) -> Iterator[None]:
        """Read directories whose positions count from the start of a part of the file.

        They may be the same as those of directories in other parts.
        """
        processed, self._processed = self._processed, {}
        try:
            yield
        finally:
            self._processed = processed

    def forget_directories(self) -> None:
        """Do not take directories that are read from now on for repeated ones."""
        self._processed = {}

    def end_lists(self, info: TagInfo | None = None) -> None:
        """Values found from now on, of one tag or all, start new lists."""
        if info is None:
            self._list_tags = {}
        else:
            self._list_tags.pop(id(info), None)

    def is_repeated(self, address: int, name: str, table: TagTable) -> bool:
        """Note a directory, and tell whether its data was read before."""
        previous = self._processed.get(address)
        if previous is not None:
            self.warn(f"{name} pointer references previous {previous} directory")
            if name != "GPS" or previous != "InteropIFD":
                return True
        if not table.variables.get("ALLOW_REPROCESS"):
            self._processed[address] = name
        return False

    # --- conversion ------------------------------------------------------------

    def value_and_print(self, tag: FoundTag) -> tuple[VmValue, VmValue]:
        """Return a tag after ValueConv, and after PrintConv. ``None`` means no value."""
        if tag.converted is None:
            if self.verbose is not None:
                keys = (key for key, stored in self.tags.items() if stored is tag)
                self._converted_key = next(keys, "")
            tag.converted = self._convert(tag)
            self._converted_key = ""
        return tag.converted

    def number_of(self, tag: FoundTag) -> VmValue:
        """Return a tag after ValueConv, as for -n. ExifTool does not run PrintConv then either."""
        if tag.converted is not None:
            return tag.converted[0]
        return self._convert(tag, prints=False)[0]

    def _convert(self, tag: FoundTag, *, prints: bool = True) -> tuple[VmValue, VmValue]:
        if tag.inputs is not None:
            return self._convert_composite(tag.info, tag.inputs, prints=prints)
        if tag.structure is not None:
            value, printed = self.structure_and_print(tag)
            return as_vm_value(value), as_vm_value(printed)
        self.units = tag.units
        return self.convert_value(tag.info, tag.raw, prints=prints)

    def structure_and_print(self, tag: FoundTag) -> tuple[StructureItem, StructureItem]:
        """Return a structure after the conversions, as ``value_and_print`` does for values."""

        def convert(*, is_print: bool) -> StructureItem:
            return convert_structure(
                self,
                tag.info,
                tag.structure,
                self._find_entry,
                is_print=is_print,
                keeps_order=tag.keeps_order,
            )

        return convert(is_print=False), convert(is_print=True)

    def _find_entry(self, table: TagTable, tag_id: str) -> TagInfo | None:
        if self.xmp is not None and (made := self.xmp.made.get((table.name, tag_id))):
            return made
        choice = self.choose(table, tag_id)
        return choice if isinstance(choice, TagInfo) else None

    def convert_value(
        self, info: TagInfo, value: VmValue, *, prints: bool = True
    ) -> tuple[VmValue, VmValue]:
        """Return a value after ValueConv, and after PrintConv. ``None`` means no value."""
        conversion = info.value_conv
        if conversion is None and info.has("Binary"):
            conversion = r"\$val"
        if conversion is not None and not self._is_final(info, value):
            converted = self.convert(info, conversion, value, is_print=False)
            if converted is None:
                return None, None
            value = converted
        printed = value
        if prints and info.print_conv is not None and not self._is_final(info, value):
            printed = self.convert(info, info.print_conv, value, is_print=True)
        return value, printed

    def _convert_composite(
        self, info: TagInfo, inputs: dict[int, FoundTag], *, prints: bool = True
    ) -> tuple[VmValue, VmValue]:
        """Conversions of a Composite tag use its inputs' raw, converted and printed values."""
        pairs = [self.value_and_print(tag) for tag in inputs.values()]
        for index, (converted, _printed) in zip(inputs, pairs, strict=True):
            if converted is None and index in info.requires:
                return None, None
        values = _in_order(inputs, [converted for converted, _printed in pairs])
        variables: dict[str, VmValue] = {
            "$val": values[0] if values else None,
            "@val": values,
            "@prt": _in_order(inputs, [printed for _converted, printed in pairs]),
            "@raw": _in_order(inputs, [tag.raw for tag in inputs.values()]),
            "$tag": info.name,
        }
        value: VmValue = values[0] if values else None
        if info.value_conv is not None:
            if isinstance(info.value_conv, PerlCode):
                # a subroutine gets all inputs at once
                value = self._run_code(info.value_conv, values, None)
            else:
                value = self._convert_with(info, info.value_conv, variables, is_print=False)
            if value is None:
                return None, None
            variables["$val"] = value
        if info.print_conv is None or not prints:
            return value, value
        if info.value_conv is None and isinstance(info.print_conv, PerlCode):
            return value, self._run_code(info.print_conv, values, None)
        return value, self._convert_with(info, info.print_conv, variables, is_print=True)

    def _convert_with(
        self,
        info: TagInfo,
        conversion: Conversion,
        variables: dict[str, VmValue],
        *,
        is_print: bool,
    ) -> VmValue:
        if isinstance(conversion, str):
            kind = "PrintConv" if is_print else "ValueConv"
            return self._evaluate_telling(kind, info, conversion, variables)
        value = variables["$val"]
        if isinstance(value, list) or value is None:
            return value
        return self.convert(info, conversion, value, is_print=is_print)

    def _is_final(self, info: TagInfo, value: VmValue) -> bool:
        return isinstance(value, ScalarReferenceValue) and not info.has("ConvertBinary")

    def convert(
        self, info: TagInfo, conversion: Conversion, value: VmValue, *, is_print: bool
    ) -> VmValue:
        """Apply ValueConv or PrintConv to a value, or to each item of a list."""
        per_item = isinstance(conversion, list)
        if isinstance(value, ArrayReferenceValue):
            value = list(value.values)
        if per_item:
            items: list[VmScalar] = (
                value if isinstance(value, list) else [*words(perl_string(value))]
            )
            if info.relist:
                items = _relisted(info, items)
            if not items:
                return None
            value = items
        if not isinstance(value, list):
            assert not isinstance(conversion, list)
            return self._convert_item(info, conversion, value, is_print=is_print)
        if info.properties.get("RawJoin") is not None:
            assert not isinstance(conversion, list)
            joined = " ".join(map(perl_string, value))
            return self._convert_item(info, conversion, joined, is_print=is_print)
        results: list[VmScalar] = []
        for index, item in enumerate(value):
            step = _item_conversion(conversion, index)
            converted = (
                item if step is None else self._convert_item(info, step, item, is_print=is_print)
            )
            if converted is not None:
                results.extend(_items_of(converted))
        if not results:
            return None
        repeats = isinstance(conversion, list) and "REPEAT" in conversion[: len(value)]
        if per_item and not repeats:
            return ("; " if is_print else " ").join(map(perl_string, results))
        return results

    def _convert_item(
        self, info: TagInfo, conversion: Conversion, value: VmScalar, *, is_print: bool
    ) -> VmValue:
        if isinstance(conversion, Lookup):
            return self._look_up(info, conversion, value, is_print=is_print)
        if isinstance(conversion, PerlCode):
            return self._run_code(conversion, value, None)
        assert isinstance(conversion, str)
        inputs = {**_value_inputs(value), "$tag": info.name}
        kind = "PrintConv" if is_print else "ValueConv"
        return self._evaluate_telling(kind, info, conversion, inputs)

    def _look_up(
        self, info: TagInfo, lookup: Lookup, value: VmScalar, *, is_print: bool
    ) -> VmValue:
        shown = self._look_up_untranslated(info, lookup, value, is_print=is_print)
        language = self.option("Lang")
        if not is_print or not language or not isinstance(shown, str):
            return shown
        entry = translations(str(language)).get(info.name)
        if entry is None:
            return shown
        if lookup.bits is not None and perl_string(value) not in lookup.entries:
            return ", ".join(entry.values.get(name, name) for name in shown.split(", "))
        translated = entry.values.get(shown)
        return shown if translated is None else decode_text(translated, "UTF8", "MM")

    def _look_up_untranslated(
        self, info: TagInfo, lookup: Lookup, value: VmScalar, *, is_print: bool
    ) -> VmValue:
        # no table has binary data, which only its subroutine can name
        text = "" if isinstance(value, ScalarReferenceValue) else perl_string(value)
        known = lookup.entries.get(text)
        if known is not None:
            return known
        if lookup.bits is not None:
            return bit_names(text, lookup.bits, info.number("BitsPerWord") or 32)
        if lookup.other is not None:
            other = self._run_code(lookup.other, value, lookup)
            if other is not None:
                return other
        if info.has("PrintHex") and is_print and is_integer(text):
            return f"Unknown (0x{int(text) & 0xFFFFFFFFFFFFFFFF:x})"
        return f"Unknown ({text})"

    def _run_code(self, code: PerlCode, value: VmValue, lookup: Lookup | None) -> VmValue:
        if code.name == "Image::ExifTool::FlashPix::ProcessHyperlinks":
            links = hyperlinks(self, perl_string(value))
            return None if links is None else [*links]
        if code.name == _STRING_TO_LIST:
            return string_list(self, perl_string(value))
        if code.name == "Image::ExifTool::ASF::StreamProperties/0/RawConv":
            self.fields["ASF_STREAM_TYPE"] = stream_type(perl_string(value))
            return value
        if code.name == "Image::ExifTool::GoPro::ConvertSystemTime":
            return system_time(self, perl_string(value))
        if code.name == _CONVERT_PLIST and self.has_option("Struct"):
            data = perl_string(value).encode("latin-1")
            return as_vm_value(BinaryPlist(data, warn=self.warn).read())
        if (shorten := _WITH_LIMIT.get(code.name)) is not None:
            return shorten(perl_string(value), to_integer(self.option("LimitLongValues")))
        if code.name == "Image::ExifTool::ConvertFileSize":
            return perl_string(convert_file_size(perl_string(value), str(self.option("ByteUnit"))))
        port = CODE_CONVERSIONS.get(code.name)
        if port is not None:
            result = port(perl_string(value), lookup)
            return list(result) if isinstance(result, list) else result
        argument = ArrayReferenceValue(value) if isinstance(value, list) else value
        # only a subroutine for what a lookup does not know gets that lookup
        rest = [None] if lookup is None else [None, lookup.reference]
        return self.evaluate(code.source, {"@_": [argument, *rest]})


_WITH_LIMIT = {
    "Image::ExifTool::LimitLongValues": limit_long_values,
    "Image::ExifTool::Nikon::FormatString": nikon_format_string,
}


def _flat_value(content: StructureItem) -> VmValue:
    if isinstance(content, list):
        return [item for item in content if not isinstance(item, (dict, list))]
    return None if isinstance(content, dict) else content


_SOURCE_LENGTH = 80
_ARTIST = "315"
_CONVERT_PLIST = "Image::ExifTool::Apple::ConvertPLIST"
_STRING_TO_LIST = "Image::ExifTool::MWG::StringToList"
# an expression fails with one of these in Perl too, and with others only here
_PERL_ERROR_RE = re.compile(
    r"Illegal (division|modulus)|Can't (use|take)|'\w' outside of string"
    r"|Undefined subroutine &|\w+ '-?\d+' out of range"
    r"|Cannot (pack|printf)|Modification of non-creatable"
)
# Perl fails here too, but says it in another way
_OUTSIDE_RE = re.compile(r"Offset -?\d+ is outside")
_REQUIRED_MODULE_RE = re.compile(r"require (Image::ExifTool::\w+)")
_EXTRA_TABLE = "Image::ExifTool::Extra"
# Source: ../exiftool/lib/Image/ExifTool.pm, @availableOptions. Those not here are undefined.
_DEFAULT_OPTIONS: dict[str, OptionValue] = {
    "WriteMode": "wcg",
    "ByteUnit": "SI",
    "Charset": "UTF8",
    "CharsetID3": "Latin",
    "CharsetIPTC": "Latin",
    "CharsetPhotoshop": "Latin",
    "CharsetQuickTime": "MacRoman",
    "CharsetRIFF": "0",
    "Composite": 1,
    "ExtendedXMP": "1",
    "LargeFileSupport": 1,
    "LimitLongValues": 60,
    "QuickTimeHandler": 1,
    "StrictXMP": 1,
    "Unknown": 0,
    "XMPAutoConv": 1,
}
# a shift that begins with the tag whose date tells how much time it is
_IMAGE_START = re.compile(rb"(.|.{33})\xd8\xff", re.DOTALL)
_TAG_SHIFT_RE = re.compile(
    r"((?:\d?[A-Z][-\w]*\w:)*)([A-Z][-\w]*\w)([-+])", re.ASCII | re.IGNORECASE
)
_DIRECTORY_FIELDS = ("DIR_NAME", "Compression", "SubfileType")


def _needs_value(condition: str) -> bool:
    return any(name in condition for name in ("$valPt", "$$valPt", "$format", "$count"))


def _unknown_tag(table: TagTable, tag_id: str) -> TagInfo:
    print_conv = table.print_conv
    if "PRINT_CONV" not in table.properties:
        print_conv = PerlCode("Image::ExifTool::LimitLongValues", "")
    name = f"{table.text('TAG_PREFIX')}_0x{int(tag_id):04x}"
    info = new_tag_info(table, tag_id, name, unknown=1, print_conv=print_conv)
    # not for verbose output of binary data. Source: sub AddTagToTable
    info.properties["Hidden"] = "1"
    return info


def _in_order(inputs: dict[int, FoundTag], values: list[VmValue]) -> list[VmScalar]:
    """Return a Perl array that has each value at its input's number."""
    result: list[VmScalar] = [None] * (max(inputs, default=-1) + 1)
    for index, value in zip(inputs, values, strict=True):
        result[index] = ArrayReferenceValue(value) if isinstance(value, list) else value
    return result or [None]


def _items_of(value: VmValue) -> list[VmScalar]:
    """Return the items of a list, also of one that Perl code made. ExifTool nests the latter."""
    if isinstance(value, ArrayReferenceValue):
        return [*value.values]
    return value if isinstance(value, list) else [value]


def properties_for_perl(properties: JsonObject) -> HashReferenceValue:
    """Return the entry of a tag as Perl code gets it, without the parts that are tables."""
    texts = ((key, value) for key, value in properties.items() if isinstance(value, str))
    return HashReferenceValue(tuple(HashReferenceEntry(key, value) for key, value in texts))


def _value_inputs(value: VmValue) -> dict[str, VmValue]:
    return {"$val": ArrayReferenceValue(value) if isinstance(value, list) else value}


def _item_conversion(conversion: Conversion, index: int) -> Conversion | None:
    """Return the conversion of one item. "REPEAT" uses the entry before it from then on."""
    if not isinstance(conversion, list):
        return conversion
    if "REPEAT" in conversion:
        index = min(index, conversion.index("REPEAT") - 1)
    # after the last entry, items stay as they are
    return conversion[index] if index < len(conversion) else None


def _relisted(info: TagInfo, items: list[VmScalar]) -> list[VmScalar]:
    result: list[VmScalar] = []
    for source in info.relist:
        if isinstance(source, int):
            result.extend(items[source : source + 1])
        elif joined := [perl_string(items[i]) for i in source if i < len(items)]:
            result.append(" ".join(joined))
    return result


def _is_reference(value: VmValue) -> bool:
    kinds = (list, ScalarReferenceValue, ArrayReferenceValue, HashReferenceValue)
    return isinstance(value, kinds)


def _reference(value: FieldValue) -> VmScalar:
    if isinstance(value, dict):
        return HashReferenceValue(
            tuple(HashReferenceEntry(key, _reference(item)) for key, item in value.items())
        )
    return value


def artist_list(info: TagInfo) -> TagInfo:
    """Make a list of the artists, which are in one string. Source: MWG.pm, sub Load."""
    properties = {**info.properties, "List": "1"}
    return replace(info, properties=properties, raw_conv=PerlCode(_STRING_TO_LIST, ""))


def string_list(session: Session, text: str) -> VmValue:
    """Split a list whose items may have quotes. Source: MWG.pm, sub StringToList."""
    if not text:
        return None
    items: list[str] = []
    in_quotes = False
    for part in text.split("; "):
        was_in_quotes = in_quotes
        if not in_quotes and part.startswith('"'):
            part, in_quotes = part[1:], True
        if in_quotes:
            # an odd number of quotes ends the item
            if (len(part) - len(part.rstrip('"'))) & 1:
                part, in_quotes = part[:-1], False
            part = part.replace('""', '"')
        if was_in_quotes:
            items[-1] += f"; {part}"
        else:
            items.append(part)
    if in_quotes:
        session.warn("Incorrectly quoted MWG string-list value")
    return [*items] if len(items) > 1 else items[0]
