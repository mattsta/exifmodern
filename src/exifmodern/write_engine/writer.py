"""Write the metadata of one file: which directories change, and how each is written.

Source: lib/Image/ExifTool/Writer.pl, subs InitWriteDirs, GetAddDirHash, IsOverwriting and
WriteDirectory.
"""

from __future__ import annotations

lazy import hashlib
lazy import re
lazy from collections.abc import Iterator
lazy from contextlib import contextmanager
lazy from dataclasses import field
lazy from functools import cache

lazy from exifmodern.exiftool_compat.time_shift import (
    ShiftOffsets,
    TimeShiftError,
    shift_time,
)
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ScalarReferenceValue,
    VmValue,
)
lazy from exifmodern.safe_expression.vm import perl_string, perl_truthy
lazy from exifmodern.table_engine.charsets import recode_text
lazy from exifmodern.table_engine.directories import Directory
lazy from exifmodern.table_engine.file_types import set_file_type
lazy from exifmodern.table_engine.fixups import Fixup
lazy from exifmodern.table_engine.leica import LeicaTrailer
lazy from exifmodern.table_engine.numbers import decimal
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import PerlCode, TagTable
lazy from exifmodern.table_engine.values import ByteOrder
lazy from exifmodern.write_engine.binary_data import HiddenData, PreviewData
lazy from exifmodern.write_engine.conversions import (
    NewItem,
    PerlWarning,
    as_text,
    run,
    run_inverse,
)
lazy from exifmodern.write_engine.directory_writers import find_writer
lazy from exifmodern.write_engine.groups import (
    DIRECTORY_MAPS,
    GROUPS_WITH_OWN_PLACE,
    PERMANENT_DIRECTORIES,
    DirectoryMap,
)
lazy from exifmodern.write_engine.jpeg2000 import NewBoxes
lazy from exifmodern.write_engine.new_values import NewValue, NewValues
lazy from exifmodern.write_engine.quicktime_atoms import MovieChanges
lazy from exifmodern.write_engine.rules import WriteRule, table_rule, write_rule
lazy from exifmodern.write_engine.tag_names import extra_rule

TIFF_WRITER = "Image::ExifTool::WriteTIFF"
JPEG_WRITER = "Image::ExifTool::WriteJPEG"
# as an alias, this does not load the modules of video files for every other file
type _MovieState = MovieChanges | None
_MIE_GROUP = re.compile(r"MIE\d*(-[a-z]+)?\d*", re.IGNORECASE)
# -v up to this level cuts long values
_MOST_CUT_LEVEL, _LONGEST_SHOWN = 3, 2048
_LINE_LENGTH = 90
_MAX_CONDITION_BYTES = 0x100000
_FORCED = ("EXIF", "IPTC", "XMP", "PNG", "FixBase")
# 2 for those whose maker notes can be deleted from the ExifIFD
_RAW_TYPES = {
    **dict.fromkeys(
        [
            "3FR",
            "IIQ",
            "NEF",
            "RW2",
            "ARQ",
            "CRW",
            "K25",
            "NRW",
            "RWL",
            "ARW",
            "DCR",
            "KDC",
            "ORF",
            "SR2",
            "ERF",
            "MEF",
            "PEF",
            "SRF",
            "CR2",
            "FFF",
            "MOS",
            "RAW",
            "SRW",
        ],
        1,
    ),
    "CR3": 2,
}
# files where EXIF can be written as it is
_TYPES_WITH_EXIF_BLOCK = frozenset(
    ["JPEG", "PNG", "JP2", "JXL", "MIE", "EXIF", "FLIF", "MOV", "MP4", "RIFF"],
)


def printable(text: str, longest: int = 60) -> str:
    """Return text on one line, for -v. Source: ExifTool.pm, sub Printable."""
    text = re.sub(r"[^ -~]", ".", text.replace("\0", ""))
    return text if len(text) <= longest else f"{text[: longest - 6]}[snip]"


@dataclass(slots=True)
class ImageBlock:
    """Image data that is copied from the old file after the directories are written."""

    position: int
    size: int
    padding: int = 0
    # where the directory entry is that leads here, if its offset is not set yet
    entry: int | None = None
    fixup: Fixup | None = None
    # the length of the directory data that comes before it
    block_length: int | None = None


@dataclass(slots=True)
class OldDirectory(Directory):
    """The directory to write again, or one that ``exists`` not yet."""

    exists: bool = True
    # for offsets that change when the new directory gets its place. None at the top.
    fixup: Fixup | None = None
    # ExifTool's name of the tag that is the directory
    name_in_table: str = ""
    # keep it, but empty
    no_delete: bool = False
    permanent: bool = False
    # its place in the file is known, and it is written only once
    has_address: bool = False
    # set if new data replaced it as a whole
    was_block: bool = False
    # whether directories follow in a chain, and None to decide by the name
    has_chain: bool | None = None
    # leave image data for later: "Main" or "SubIFD". The list says where it is.
    image_data: str = ""
    image_blocks: list[ImageBlock] | None = None
    keeps_image_padding: bool = False
    # the header before the directory, to which some values are added
    header: bytearray | None = None
    new_position: int = 0
    last_ifd: int | None = None
    # XMP is split if it is longer than this, and this is the second part
    max_length: int | None = None
    extended_data: bytes = b""
    extended_guid: str = ""
    # XMP keeps its length, and with 2 it may get longer
    in_place: int = 0
    # XMP without room for changes: one that says so, and one that does not
    is_read_only: bool = False
    is_compact: bool = False
    # write only the tags that belong to this group
    write_group: str = ""
    auto_fix: bool = False

    @property
    def old_data(self) -> bytes:
        # a negative length of damaged data counts from the end, as in Perl
        end = self.length + (self.start if self.length >= 0 else len(self.data))
        return self.data[self.start : end]


class _DirectoryStays(Exception):
    """A directory is kept as it is."""


@dataclass(slots=True, eq=False)
class Writer:
    """The state while a file is written. It shares a ``Session`` with the code that reads."""

    session: Session
    values: NewValues
    # directories where something changes, or is added, with the one that each is in
    edited: dict[str, str | None] = field(default_factory=dict)
    added: dict[str, str | None] = field(default_factory=dict)
    # groups that are written even if nothing changes
    forced: set[str] = field(default_factory=set)
    preferred_group: str = ""
    changes: int = 0
    # tags of the file system that were written
    written: set[str] = field(default_factory=set)
    errors: list[str] = field(default_factory=list)
    # what Perl prints to standard error at once, which is neither an error nor a warning of a file
    notes: list[str] = field(default_factory=list)
    # what -v prints
    messages: list[str] = field(default_factory=list)
    _open_line: bool = False
    # what warnings among them begin with
    indent: str = "  "
    # directories by their address in the file
    processed: dict[int, str] = field(default_factory=dict)
    recreated: set[str] = field(default_factory=set)
    # the end of what a TIFF file was seen to use, or None if nobody asks
    tiff_end: int | None = None
    # the group that binary data is written for, if it is not that of the tags
    write_group: str = ""
    # data that is outside the directories
    preview: PreviewData | None = None
    deletes_preview: bool = False
    hidden_data: HiddenData | None = None
    # what is added to a list of boxes, unless it is found there
    new_boxes: NewBoxes | None = None
    leica_trailer: LeicaTrailer | None = None
    # the size and place of a preview that two tags of the Sony A100 lead to
    a100_preview_length: int = 0
    a100_preview_start: int = 0
    # maker notes are only copied: leave out large tags, and tell where the preview is
    drops_tags: bool = False
    holds_preview: bool = False
    # ExifTool goes on at the end of the file after it could not copy an image, and finds nothing
    lost_place: bool = False
    # trailers that are written as a whole already
    added_trailers: set[str] = field(default_factory=set)
    # what the atoms of a movie share
    movie: _MovieState = None
    # errors in metadata that is only a part of a file are warnings. This counts them, from 1.
    demoted_errors: int = 0
    had_demoted_error: bool = False

    def __post_init__(self) -> None:
        # conversions see the file that is written
        self.values.session = self.session
        if self.values.maker_note_order:
            self.session.fields["MAKER_NOTE_BYTE_ORDER"] = self.values.maker_note_order
        self.session.fields["IsWriting"] = 1
        self.session.new_value_of = self._new_text
        self.session.on_warning = lambda text: self._say_found("Warning", text)

    # --- what happens ------------------------------------------------------------------

    @property
    def file_type(self) -> str:
        """The type that says which writer has the file. ``kind`` is more exact."""
        return self.session.text("FILE_TYPE")

    @property
    def kind(self) -> str:
        return self.session.text("FileType")

    @property
    def tiff_type(self) -> str:
        return self.session.text("TIFF_TYPE") or self.file_type

    @property
    def raw_level(self) -> int:
        """Whether this is a raw file. Source: sub IsRawType."""
        return _RAW_TYPES.get(self.kind, 0)

    @property
    def byte_order(self) -> ByteOrder:
        return self.session.byte_order

    def warn(self, message: str, minor: int = 0) -> bool:
        return self.session.warn(message, minor)

    def error(self, message: str, minor: int = 0) -> bool:
        """Store an error. Return ``False`` for a minor one that is ignored, and so go on."""
        if self.demoted_errors and not self.session.has_option("StrictWrite"):
            self.warn(f"[error] {message}")
            self.demoted_errors += 1
            self.had_demoted_error = True
            return True
        if minor:
            if self.session.has_option("IgnoreMinorErrors"):
                self.warn(message)
                return False
            message = f"[minor] {message}"
        self.errors.append(message)
        self._say_found("Error", message)
        return True

    def _say_found(self, name: str, text: str) -> None:
        """Tell of something that becomes a tag. Source: sub VerboseInfo."""
        start = f"{self.indent}{name}"
        self.say(0, f"{start} = {printable(text, _LINE_LENGTH - len(start))}")

    def set_file_type(self, extension: str = "", kind: str = "") -> None:
        """Take note of the type of the file, unless it is known. Source: sub SetFileType."""
        known = self.session.tags.keys()
        before = len(known)
        set_file_type(self.session, extension, kind)
        for name in [*known][before:]:
            self.say(0, f"  {name} = {perl_string(self.session.tags[name].raw)}")

    @contextmanager
    def in_place(self, name: str) -> Iterator[None]:
        """Write something inside a part of the file that is not a directory itself."""
        self.session.path.append(name)
        try:
            yield
        finally:
            self.session.path.pop()

    @contextmanager
    def inside(self, name: str) -> Iterator[None]:
        """Look into a directory that is not written as a whole. Source: sub ProcessDirectory."""
        indent = self.indent
        self.indent += "| "
        try:
            with self.session.directory(name):
                yield
        finally:
            self.indent = indent

    @contextmanager
    def own_positions(self) -> Iterator[None]:
        """Write directories whose positions count from the start of a part of the file.

        They may be the same as those of directories in other parts.
        """
        processed, self.processed = self.processed, {}
        try:
            yield
        finally:
            self.processed = processed

    def place_after_directory(self, position: int, end: int) -> int:
        """Return where the file is read on, which is its ``end`` if the place was lost."""
        position = end if self.lost_place else position
        self.lost_place = False
        return position

    def say(self, level: int, text: str, *, ends: bool = True) -> None:
        """Tell what is done, for the option -v. If a line does not end, the next text joins it."""
        if int(self.session.option("Verbose") or 0) > level:
            self._add_message(text)
            self._open_line = not ends

    def _add_message(self, text: str) -> None:
        if self._open_line:
            self.messages[-1] += text
            self._open_line = False
        else:
            self.messages.append(text)

    def say_value(self, change: str, value: VmValue | bytes, more: str = "") -> None:
        """Tell of a value that is written or deleted. Source: sub VerboseValue."""
        if int(self.session.option("Verbose") or 0) <= 1:
            return
        text = value.decode("latin-1") if isinstance(value, bytes) else perl_string(value)
        text = "(undef)" if value is None else text
        longest = max(20, 81 - len(change) - len(more))
        if int(self.session.option("Verbose") or 0) > _MOST_CUT_LEVEL:
            longest = _LONGEST_SHOWN
        self._add_message(f"    {change} = '{printable(text, longest)}'{more}")

    # --- new values --------------------------------------------------------------------

    def rules_for(self, table: TagTable) -> list[WriteRule]:
        """Return the tags of a table that have new values. Source: sub GetNewTagInfoList."""
        return [rule for rule in self.values.rules() if rule.info.table is table]

    def new_data(self, entry: NewValue | None) -> bytes | None:
        """Return a new value as bytes, or ``None`` if there is none and the tag goes away."""
        value = self.values.value(entry)
        return value.encode("latin-1") if isinstance(value, str) else None

    def rule_for(self, table: TagTable, tag_id: str, data: bytes | None = None) -> WriteRule | None:
        """Return the entry that applies to a tag, which may be an unknown one.

        ``data`` is what the file has for it. Source: sub GetTagInfo.
        """
        text = None if data is None else data[:_MAX_CONDITION_BYTES].decode("latin-1")
        for rule in table_rule(table).rules(tag_id):
            if condition := rule.info.text("Condition"):
                if text is None and "$valPt" in condition:
                    return None
                value = ScalarReferenceValue(text or "")
                if not perl_truthy(self.session.evaluate(condition, {"$valPt": value})):
                    continue
            return rule
        return None

    def encoded(self, text: str, charset: str, order: ByteOrder | None = None) -> str:
        """Return a new value in the character set of a file. Source: sub Encode."""
        source = str(self.session.option("Charset") or "UTF8")
        try:
            return recode_text(text, source, charset, order or self.byte_order, self.session.warn)
        except LookupError as error:
            self.warn(f"Unsupported character set ({error.args[0]})")
            return text

    def new_value(self, rule: WriteRule, group: str = "") -> NewItem | None:
        return self.values.value(self.values.find(rule, group))

    def value_by_name(self, name: str) -> NewItem | None:
        return self.values.value(self.values.find_by_name(name))

    def _new_text(self, name: str) -> str | None:
        value = self.value_by_name(name)
        return value if isinstance(value, str) else None

    def use_preferred_byte_order(self, default: str = "") -> ByteOrder:
        """Choose the byte order of something new. Source: sub SetPreferredByteOrder."""
        maker_notes = self.session.text("MAKER_NOTE_BYTE_ORDER")
        option = str(self.session.option("ByteOrder") or "")
        wanted = option or self.value_by_name("ExifByteOrder") or default or maker_notes
        order = _byte_order(str(wanted or "MM"))
        if order is None:
            if self.session.has_option("Verbose"):
                self.notes.append(f"Invalid byte order '{wanted}'")
            order = _byte_order(maker_notes) or "MM"
        self.session.byte_order = order
        return order

    def is_overwriting(self, entry: NewValue | None, old: VmValue = None) -> int:
        """Whether an old value is replaced: 1 for yes, 0 for no, -1 if that depends on it."""
        if entry is None:
            return 0
        if entry.old_values is None:
            return 1
        if not entry.old_values and entry.shift is None:
            return 0
        if old is None:
            return -1
        info = entry.rule.info
        if info.raw_conv is not None:
            old = self.session.raw_conversion(info, old)
            if old is None:
                return -1
        if entry.only_creates:
            return 0
        text = perl_string(old)
        if entry.shift is not None:
            return self._shift(entry, text)
        return int(text in entry.old_values)

    def _shift(self, entry: NewValue, old: str) -> int:
        """Set the new value to the shifted old one. Return whether it is another one."""
        info = entry.rule.info
        is_time = entry.rule.text("Shift") == "Time"
        if not is_time and decimal(old) is None:
            try:
                old = self._after_checked_conversion(entry.rule, old)
            except PerlWarning as error:
                self.warn(f"ValueConv {info.name}: {error}")
                return 0
            if decimal(old) is None:
                self.warn(f"Can't shift {info.name} (not a number)")
                return 0
        try:
            entry.values = [self._shifted(entry, old, is_time=is_time)]
        except (PerlWarning, TimeShiftError) as error:
            self.warn(f"{error} when shifting {info.name}")
            return 0
        # it may not fit its format
        return int(self.values.value(entry) is not None and entry.values != [old])

    def _shifted(self, entry: NewValue, old: str, *, is_time: bool) -> NewItem:
        """Source: Shift.pl, sub ApplyShift."""
        shift = entry.shift or ""
        sign, amount = (-1 if shift.startswith("-") else 1), shift.lstrip("+-")
        value = self._after_value_conversion(entry.rule, old)
        if is_time:
            entry.shift_offsets = entry.shift_offsets or ShiftOffsets()
            value = shift_time(value, amount, sign, entry.shift_offsets)
        else:
            value = perl_string(float(decimal(value) or 0) + sign * float(decimal(amount) or 0))
        inverse = entry.rule.value_inverse
        if not isinstance(inverse, (str, PerlCode)):
            return value
        result = run_inverse(self.session, entry.rule, "ValueConvInv", inverse, value, {})
        return "" if result is None else as_text(result)

    def _after_checked_conversion(self, rule: WriteRule, value: str) -> str:
        """Raise ``PerlWarning`` for a value that does not fit the expression."""
        conversion = rule.info.value_conv
        if not isinstance(conversion, str):
            return self._after_value_conversion(rule, value)
        converted = run(self.session, conversion, {"$val": value, "$tag": rule.info.name})
        return "" if converted is None else perl_string(converted)

    def _after_value_conversion(self, rule: WriteRule, value: str) -> str:
        if rule.info.value_conv is None:
            return value
        converted, _ = self.session.convert_value(rule.info, value)
        return "" if converted is None else perl_string(converted)

    # --- directories -------------------------------------------------------------------

    def choose_directories(
        self, places: str | DirectoryMap, preferred: str = "", other: str = ""
    ) -> None:
        """Find out which directories change. ``places`` is a file type, or a map of its own.

        ``preferred`` is the group in family 0 where this format has its tags, and ``other`` one
        that may be added as well. Source: sub InitWriteDirs.
        """
        self.edited, self.added = {}, {}
        found = DIRECTORY_MAPS.get(places) if isinstance(places, str) else places
        if found is None:
            return
        self.preferred_group = preferred
        for entry in self.values:
            creates = self._creates_directory(entry, preferred, other)
            name = entry.write_group
            if match := _MIE_GROUP.fullmatch(name):
                name = f"MIE{match[1] or ''}"
            if name == "QuickTime":
                name = entry.rule.info.group(1)
            for start in self._forced_directories(entry) if name == "*" else [name]:
                self._add_way_to(start, found, is_new=creates)
        for name in self.values.deleted_groups:
            if name.startswith("-"):
                continue
            name = GROUPS_WITH_OWN_PLACE.get(name, name)
            self._add_way_to("XMP" if name.startswith("XMP-") else name, found, is_new=False)
        if self.edited.get("IFD0") and "JFIF" in found:
            # to learn the resolution
            self.edited["JFIF"] = "IFD1"
            self.edited["APP0"] = None
        self.say(0, f"  Editing tags in: {''.join(f'{name} ' for name in sorted(self.edited))}")
        self.say(1, f"  Creating tags in: {''.join(f'{name} ' for name in sorted(self.added))}")

    def _creates_directory(self, entry: NewValue, preferred: str, other: str) -> bool:
        group = entry.rule.info.group(0)
        if entry.creates:
            is_left_to_other = (
                preferred
                and preferred != group
                and preferred in entry.create_groups
                and other != group
            )
            return entry.creates_groups and not is_left_to_other
        return bool(
            preferred
            and preferred == group
            and entry.values
            and not entry.only_edits
            and "g" in self.values.option("WriteMode")
        )

    def _forced_directories(self, entry: NewValue) -> list[str]:
        """Return the groups that the tag ForceWrite names."""
        text = str(entry.values[0]) if entry.values else ""
        names = [name for name in _FORCED if re.search(rf"\b({name}|All)\b", text, re.IGNORECASE)]
        self.forced.update(names)
        return [*names, "EXIF"] if "FixBase" in names else names

    def _add_way_to(self, name: str, places: DirectoryMap, *, is_new: bool) -> None:
        """Take note of a directory and all those that it is in."""
        waiting = [name]
        while waiting:
            name = waiting.pop(0)
            parents = places.get(name)
            if isinstance(parents, tuple):
                parent: str | None = parents[0]
                waiting.extend(parents[1:])
            else:
                parent = parents
            self.edited[name] = parent
            if is_new:
                self.added[name] = parent
            if parent:
                waiting.insert(0, parent)

    def directories_to_add(self, table: TagTable, parent: str) -> dict[str, WriteRule]:
        """Return the tags for directories to add in ``parent``, by ID. Source: GetAddDirHash."""
        return {
            tag_id: rule
            for tag_id, name, rule in _directory_tags(table)
            if name in self.added and self.edited.get(name) == parent
        }

    def directories_to_edit(self, table: TagTable, parent: str) -> dict[str, WriteRule]:
        return {
            tag_id: rule
            for tag_id, name, rule in _directory_tags(table)
            if self.edited.get(name) == parent
        }

    def write_directory(
        self, directory: OldDirectory, table: TagTable, writer_name: str = ""
    ) -> bytes | None:
        """Return new data for a directory: none to delete it, or ``None`` after an error."""
        directory.name = directory.name or table.group(0)
        had_data = directory.exists and bool(directory.data)
        deleted = self._deleted(directory, table)
        if deleted is not None:
            return deleted
        writer_name = writer_name or table_rule(table).text("WRITE_PROC")
        if not writer_name:
            return None
        # one that is deleted to begin again counts as well
        was_there = (
            had_data or directory.file is not None or (directory.exists and directory.length > 0)
        )
        try:
            block = self._written_as_block(directory, writer_name, was_there)
        except _DirectoryStays:
            return None
        if block is not None:
            return block
        if previous := self._repeated_address(directory):
            name = directory.name
            if self.error(f"{name} pointer references previous {previous} directory", 2):
                return None
            self.warn(f"Deleting duplicate {name} directory")
            self.say(0, f"  Deleting {name}")
            return b""
        name = directory.name
        if name == "MakerNotes" and directory.tag_info is not None:
            name = directory.tag_info.name
        if self.session.text("DIR_NAME") != name:
            self.say(0, f"  {'Rewriting' if was_there else 'Creating'} {name}")
        before = self.changes
        write = find_writer(writer_name)
        if write is None:
            self.error(f"{writer_name} is not there to write {directory.name}")
        with self.session.directory(directory.name):
            data = None if write is None else write(self, directory, table)
        # nothing changed if there was an error or nothing to add
        if data is None or not (data or was_there):
            self.changes = before
        if data == b"":
            self.say(0, f"  Deleting {name}")
        if self.changes == before:
            self.say(2, f"    [nothing changed in {name}]")
        return data

    def _deleted(self, directory: OldDirectory, table: TagTable) -> bytes | None:
        """Return empty data if a directory is deleted, or ``None`` to go on writing it."""
        name, group = directory.name, table.group(0)
        groups = self.values.deleted_groups
        level = groups.get(group) or groups.get(name)
        info = directory.tag_info
        rule = write_rule(info) if info is not None else None
        if not level or (
            group in PERMANENT_DIRECTORIES and not (rule is not None and rule.has("Deletable"))
        ):
            return None
        if directory.permanent:
            self.warn(f"Not deleting permanent {name} directory")
            return None
        is_vital = group == "MakerNotes" or name in {"IFD0", "ExifIFD", "MakerNotes"}
        is_ours = rule is not None and rule.defines("Permanent") and not rule.has("Permanent")
        in_exif = self.raw_level == 2 and directory.parent == "ExifIFD"
        if is_vital and self.raw_level and not is_ours and not in_exif:
            what = "MakerNotes" if group == "MakerNotes" else name
            self.warn(f"Can't delete {what} from {self.kind}", 1)
            return None
        if self.file_type not in _TYPES_WITH_EXIF_BLOCK and self._must_stay(name, group):
            return None
        if directory.exists or directory.file is not None:
            self.changes += 1
            self.say(0, f"  Deleting {name}")
            if name == "ICC_Profile":
                self.warn("ICC_Profile deleted. Image colors may be affected")
            if "IFD" in name:
                self.tiff_end = None
        parent = self.added.get(name)
        if not parent and name == "EXIF":
            parent = self.added.get("IFD0")
        if level != 2 or not parent:
            return None if directory.no_delete else b""
        if directory.parent and directory.parent not in {parent, self.added.get(parent)}:
            self.warn(f"Not recreating {name} in {directory.parent} (should be in {parent})", 1)
            return b""
        path = "-".join([*self.session.path, name])
        if path in self.recreated:
            place = f" in {directory.parent}" if directory.parent else ""
            self.warn(f"Not recreating duplicate {name}{place}", 1)
            return b""
        self.recreated.add(path)
        # write it again from nothing
        directory.data, directory.start, directory.length = b"", 0, 0
        directory.base = directory.data_position = 0
        directory.has_address = False
        directory.file = None
        return None

    def _must_stay(self, name: str, group: str) -> bool:
        """Whether a file would be broken without a directory."""
        groups = self.values.deleted_groups
        if self.file_type == "PSD":
            return group == "Photoshop"
        if self.file_type in {"EPS", "PS"}:
            return False
        if name == "IFD0":
            if "IFD0" in groups:
                self.warn(f"Can't delete IFD0 from {self.tiff_type}", 1)
            return True
        return group == "EXIF" and "EXIF" in groups and name not in groups and name != "ExifIFD"

    def _written_as_block(
        self, directory: OldDirectory, writer_name: str, was_there: bool
    ) -> bytes | None:
        """Return data that replaces a directory as a whole, or ``None`` if there is none."""
        name = "EXIF" if directory.name == "IFD0" else directory.name
        rule = extra_rule(name)
        if rule is None and directory.tag_info is not None:
            rule = write_rule(directory.tag_info)
        entry = next(iter(self.values.for_rule(rule)), None) if rule is not None else None
        if rule is None or entry is None or not self.is_overwriting(entry):
            return None
        if entry.only_creates and was_there:
            return None
        if name == "EXIF":
            if self.file_type not in _TYPES_WITH_EXIF_BLOCK:
                self.warn(f"Can't write EXIF as a block to {self.file_type} file")
                return None
            if writer_name != TIFF_WRITER:
                return None
        if not self.is_overwriting(entry, directory.data.decode("latin-1")):
            return None
        value = self.values.value(entry)
        data = value.encode("latin-1") if isinstance(value, str) else b""
        if data and rule.info.name == "MakerNoteCanon" and rule.info.tag_id == "CMT3":
            order = b"MM\0\x2a\0\0\0\x08" if data[:1] == b"\0" else b"II\x2a\0\x08\0\0\0"
            data = order + data
        if not data:
            if not (directory.exists or directory.file is not None):
                return b""
            in_exif = self.raw_level == 2 and directory.parent == "ExifIFD"
            if name == "MakerNotes" and self.raw_level and not in_exif:
                self.warn(f"Can't delete MakerNotes from {self.kind}", 1)
                raise _DirectoryStays
        directory.was_block = True
        self.say(0, f"  {'Writing' if data else 'Deleting'} {name} as a block")
        if name == "IPTC":
            # the digest of a new block is known here only
            if directory.parent == "IFD0":
                data += bytes(-len(data) % 4)
            digest = hashlib.md5(data, usedforsecurity=False).digest()
            self.session.fields["NewIPTCDigest"] = digest.decode("latin-1")
        self.changes += 1
        return data

    def _repeated_address(self, directory: OldDirectory) -> str:
        """Return the name of the directory that was written from the same place already."""
        if not directory.exists or not directory.has_address:
            return ""
        name = directory.name
        address = directory.address + self.session.base
        previous = self.processed.get(address, "")
        if not previous or (name == "ICC_Profile" and self.tiff_type == "IIQ"):
            self.processed[address] = name
            return ""
        # two may be at the same place if one is known to be empty
        is_empty = not directory.length and directory.file is None
        return "" if is_empty and name != previous else previous


@cache
def _directory_tags(table: TagTable) -> list[tuple[str, str, WriteRule]]:
    """Return the tags of a table that are directories, with the names of these."""
    rules = table_rule(table)
    return [
        (tag_id, (rule.info.sub_directory.get("DirName") or rule.info.name), rule)
        for tag_id in table.tag_ids
        for rule in rules.rules(tag_id)
        if rule.info.sub_directory is not None
    ]


def _byte_order(name: str) -> ByteOrder | None:
    if name == "MM" or name.lower().startswith("big"):
        return "MM"
    return "II" if name == "II" or name.lower().startswith("little") else None
