"""Read Canon's own file formats: CRW, and the recipes of Digital Photo Professional.

Source: ../exiftool/lib/Image/ExifTool/CanonRaw.pm, subs ProcessCRW and ProcessCanonRaw, and
CanonVRD.pm, subs ProcessCanonVRD, ProcessEditData, ProcessIHL and ProcessDR4.
"""

from __future__ import annotations

lazy import re
lazy from dataclasses import replace

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ScalarReferenceValue,
    VmValue,
)
lazy from exifmodern.table_engine.canon_raw_notes import CanonRawNotes
lazy from exifmodern.table_engine.directories import (
    Directory,
    handle_tag,
    process_directory,
    sub_table,
)
lazy from exifmodern.table_engine.exif_directory import directory_is_valid
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import (
    TagInfo,
    TagTable,
    modules_loaded_with,
    new_tag_info,
    tag_table,
)
lazy from exifmodern.table_engine.tiff import process_tiff
lazy from exifmodern.table_engine.timed_metadata import documents
lazy from exifmodern.table_engine.values import FORMAT_SIZES, FileData, get_integer, read_value
lazy from exifmodern.table_engine.verbose import VerboseOutput

_PREFIX = "Image::ExifTool::"
# what an older ExifTool left at the end of maker notes
_OLD_TRAILER = re.compile(rb"(II\x2a\0|MM\0\x2a)\0{4,10}\Z")
CRW_FORMATS = {0x00: "int8u", 0x08: "string", 0x10: "int16u", 0x18: "int32u"}
_RAW_DATA = 0x2005
CRW_DIRECTORIES = frozenset({0x28, 0x30})
VRD_FORMATS = {
    1: "int32u",
    2: "string",
    8: "int32u",
    9: "int32s",
    13: "double",
    24: "int32s",
    33: "int32u",
    38: "double",
    255: "undef",
}
_MAX_LOADED = 0x1000000
# of an image that verbose output shows as numbers
_MAX_SHOWN = 0x10000
VRD_SIGNATURE: bytes = b"CANON OPTIONAL DATA\0"


def read_crw(session: Session, data: FileData) -> bool:
    """Read a CRW file, or the same structure in a JPEG segment."""
    header = data[0:14]
    if header[:2] not in {b"II", b"MM"} or header[6:14] not in {b"HEAPCCDR", b"HEAPJPGM"}:
        return False
    session.byte_order = "II" if header.startswith(b"II") else "MM"
    start = get_integer(header, 2, 4, session.byte_order)
    reader = _CanonRawReader(session, data)
    order = session.byte_order
    if session.verbose is not None:
        session.verbose.enter()
    if not reader.read(start, len(data) - start, "CanonRaw", 0):
        session.warn("CRW file format error")
    if session.verbose is not None:
        session.verbose.leave()
    if reader.notes is not None:
        session.byte_order = order
        reader.notes.store()
    return True


@dataclass(slots=True)
class _CrwSource:
    """Which entry of a directory a value belongs to, and where in the file it is."""

    tag_id: str
    index: int
    offset: int


class _CanonRawReader:
    def __init__(self, session: Session, data: FileData) -> None:
        self._session = session
        self._data = data
        self._table = tag_table(f"{_PREFIX}CanonRaw::Main")
        self._seen: set[int] = set()
        # where the directory that is being read starts
        self._directory = 0
        self.notes = CanonRawNotes(session) if session.has_option("MakerNotes") else None

    def read(self, start: int, size: int, name: str, depth: int) -> bool:
        """Read a block, which has its directory at the end."""
        session, data, order = self._session, self._data, self._session.byte_order
        footer = data[max(0, start + size - 4) : start + size]
        if len(footer) < 4 or depth > 20:
            return False
        directory = get_integer(footer, 0, 4, order) + start
        if directory in self._seen:
            with session.directory(name, in_path=depth > 0):
                session.warn(f"Not processing double-referenced {name} directory")
            return False
        self._seen.add(directory)
        head = data[directory : directory + 2]
        if len(head) < 2:
            return False
        count = get_integer(head, 0, 2, order)
        entries = data[directory + 2 : directory + 2 + 10 * count]
        if len(entries) < 10 * count:
            return False
        with session.directory(name, in_path=depth > 0):
            if session.verbose is not None:
                session.verbose.directory("CIFF", count)
            for position in range(0, len(entries), 10):
                session.byte_order, self._directory = order, directory
                tag = get_integer(entries, position, 2, order)
                if tag & 0x8000:
                    session.warn("Bad CRW directory entry")
                    return True
                self._read_entry(tag, entries[position : position + 10], start, depth, position)
        return True

    def _read_entry(self, tag: int, entry: bytes, start: int, depth: int, position: int) -> None:
        """Read an entry at ``position`` in its directory."""
        session, order = self._session, self._session.byte_order
        size, offset = get_integer(entry, 2, 4, order), get_integer(entry, 6, 4, order) + start
        kind, is_inside = tag >> 8 & 0x38, bool(tag & 0x4000)
        tag_id = str(tag & 0x3FFF)
        choice = session.choose(self._table, tag_id)
        info = choice if isinstance(choice, TagInfo) else None
        if kind in CRW_DIRECTORIES and not is_inside:
            name = info.name if info is not None else f"CanonRaw_0x{tag:04x}"
            if session.verbose is not None:
                self._show_directory(session.verbose, name, tag_id, size, position // 10)
            self.read(offset, size, name, depth + 1)
            return
        if tag == _RAW_DATA and not is_inside and session.wants_image_hash:
            session.hash_image(self._data[offset : offset + size], "raw", size)
        if self.notes is not None:
            is_large = size > 512 and (info is None or info.sub_directory is None)
            if is_inside or not is_large:
                value = entry[2:10] if is_inside else self._data[offset : offset + size]
                self._add_note(self.notes, tag, info, value)
        if info is None:
            return
        source = _CrwSource(tag_id, position // 10, offset)
        name = info.text("Format") or CRW_FORMATS.get(kind, "")
        count = info.number("Count")
        if is_inside:
            value, source.offset = entry[2:10], self._directory + position + 4
            if not count and name and name != "string" and info.sub_directory is None:
                count = 1
        elif size > 512 and info.sub_directory is None:
            self._store_large(info, source, size, name, count)
            return
        else:
            value = self._data[offset : offset + size]
            if len(value) < size:
                session.warn(f"Error reading {size} bytes from 0x{offset:x}")
                return
        shown, rational = None, None
        if name:
            count = count or len(value) // FORMAT_SIZES.get(name, 1)
            shown, rational = read_value(value, 0, name, count, len(value), order)
        if session.verbose is not None:
            text = value.decode("latin-1") if shown is None else shown
            self._show(session.verbose, info, source, value, text, name, count)
        if info.sub_directory is not None:
            if "TagTable" not in info.sub_directory:
                # its type says that it is a directory, but it is stored like a short value
                return
            directory = Directory(
                data=value,
                length=len(value),
                data_position=source.offset,
                name=info.name,
                parent="CanonRaw",
                tag_name=info.name,
                tag_info=info,
            )
            validate = info.sub_directory.get("Validate", "")
            if validate and not directory_is_valid(session, validate, directory):
                session.warn(f"Invalid {info.name} data")
                return
            reader = info.sub_directory.get("ProcessProc", "")
            process_directory(session, directory, sub_table(info, self._table), reader)
            return
        if not name:
            session.found(info, value.decode("latin-1"))
            return
        session.found(info, shown, rational=rational)

    def _add_note(self, notes: CanonRawNotes, tag: int, info: TagInfo | None, value: bytes) -> None:
        name = CRW_FORMATS.get(tag >> 8 & 0x38, "")
        count, has_directory = 0, False
        if info is not None:
            name = info.text("Format") or name
            count, has_directory = info.number("Count"), info.sub_directory is not None
        if tag & 0x4000 and name != "string" and not has_directory:
            count = count or 1
        notes.add(tag & 0x3FFF, info, name, count, value)

    def _show_directory(
        self, verbose: VerboseOutput, name: str, tag_id: str, size: int, index: int
    ) -> None:
        info = replace(new_tag_info(self._table, tag_id, name), sub_directory={})
        verbose.tag(tag_id, info, size=size, index=index)

    def _show(
        self,
        verbose: VerboseOutput,
        info: TagInfo,
        source: _CrwSource,
        data: bytes,
        value: VmValue,
        format_name: str,
        count: int,
    ) -> None:
        verbose.tag(
            source.tag_id,
            info,
            value,
            table=self._table,
            data=data,
            size=len(data),
            position=source.offset,
            index=source.index,
            format_name=format_name,
            count=count,
        )

    def _store_large(
        self, info: TagInfo, source: _CrwSource, size: int, format_name: str, count: int
    ) -> None:
        """Store an image, or only its size if it is raw data."""
        verbose, offset = self._session.verbose, source.offset
        text = f"Binary data {size} bytes"
        if size <= _MAX_LOADED or verbose is not None:
            data = self._data[offset : offset + size]
            if len(data) == size:
                text = data.decode("latin-1")
            elif self._session.wants_data(info.name) or verbose is not None:
                self._session.warn(f"Error reading {size} bytes from 0x{offset:x}")
                return
            if verbose is not None:
                self._show_large(verbose, info, source, data, format_name, count)
        if info.raw_conv is not None:
            image = self._session.valid_image(text, info.name)
            if image is None:
                return
            text = image
        self._session.found(replace(info, raw_conv=None), ScalarReferenceValue(text))

    def _show_large(
        self,
        verbose: VerboseOutput,
        info: TagInfo,
        source: _CrwSource,
        data: bytes,
        format_name: str,
        count: int,
    ) -> None:
        """Show an image. From level 3 on, ExifTool reads one that is not too long as a value."""
        value: VmValue = data.decode("latin-1")
        if verbose.level > 2 and len(data) <= _MAX_SHOWN and format_name:
            order = self._session.byte_order
            count = count or len(data) // FORMAT_SIZES.get(format_name, 1)
            value, _rational = read_value(data, 0, format_name, count, len(data), order)
        else:
            format_name, count = "", 0
        self._show(verbose, info, source, data, value, format_name, count)


# --- VRD ------------------------------------------------------------------------------------


def vrd_start(session: Session, file: FileData, end: int) -> int | None:
    """Return where the VRD data starts that stops at ``end``, or ``None`` if it is broken."""
    footer = file[max(0, end - 0x40) : end]
    if len(footer) < 0x40 or not footer.startswith(VRD_SIGNATURE):
        return None
    start = end - int.from_bytes(footer[20:24]) - 0x5C
    if start < 0 or file[start : start + 20] != VRD_SIGNATURE:
        # the module is loaded all the same, and with it the calculated tags of Canon
        session.modules |= modules_loaded_with(f"{_PREFIX}CanonVRD::Main")
        session.warn("Bad CanonVRD trailer")
        return None
    return start


def read_vrd(session: Session, file: FileData, end: int) -> int | None:
    """Read a VRD file or trailer that stops at ``end``, and return where it starts."""
    start = vrd_start(session, file, end)
    if start is None:
        return None
    data = file[start:end]
    table = tag_table(f"{_PREFIX}CanonVRD::Main")
    session.show_trailer("CanonVRD", start, file, len(data))
    session.byte_order = "MM"
    position, stop = 0x1C, len(data) - 0x40
    while position != stop:
        if position + 8 > stop:
            session.warn("Possibly corrupt CanonVRD block")
            break
        kind = int.from_bytes(data[position : position + 4])
        length = int.from_bytes(data[position + 4 : position + 8])
        position += 8
        if position + length > stop:
            session.warn("Possibly corrupt CanonVRD block")
            break
        if session.verbose is not None:
            place = f"{length} bytes at offset 0x{position + start:x}"
            session.verbose.say(f"  CanonVRD block 0x{kind:08x} ({place})", above=1)
            session.verbose.dump(data, position, length, position=start)
        entries = table.tags(str(kind))
        session.byte_order = "MM"
        if entries and entries[0].sub_directory is not None:
            directory = Directory(
                data=data,
                start=position,
                length=length,
                data_position=start,
                name=entries[0].name,
                parent="CanonVRD",
            )
            process_directory(session, directory, sub_table(entries[0], table))
        elif entries or session.unknown_level:
            if entries:
                info = entries[0]
            else:
                name = f"CanonVRD_0x{kind:08x}"
                info = new_tag_info(table, str(kind), name)
                info.properties |= {"Description": name.replace("_", " "), "Binary": "1"}
            value = data[position : position + length].decode("latin-1")
            handle_tag(session, table, str(kind), value, info=info)
        position += length
    session.add_block("CanonVRD", data)
    return start


def process_edit_data(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read the first record, which has all edits. The others have copies of older ones."""
    data, position = directory.data, directory.start
    end = position + directory.length
    verbose = session.verbose
    if verbose is not None:
        verbose.directory("VRD Edit Data", 0, directory.length)
    if position == end:
        return True
    length = get_integer(data, position, 4, session.byte_order) if position + 4 <= end else 0
    if not length and position + 4 == end:
        return True
    position += 4
    if position + length > end:
        session.warn("Possibly corrupt CanonVRD Edit record")
        return False
    if verbose is not None:
        _show_edit_record(verbose, directory, position, length)
    start, index = 0, 0
    while entries := table.tags(str(index)):
        info = entries[0]
        index += 1
        size = left = length - start
        if "Size" in info.properties:
            size = info.number("Size")
            if not size:
                if start + 4 > length:
                    break
                size = get_integer(data, position + start, 4, session.byte_order)
                start += 4
        size = min(size, left)
        if size:
            inner = replace(
                directory,
                start=position + start,
                length=size,
                name=info.name,
                tag_info=info,
            )
            if verbose is not None:
                verbose.note(f"{info.name} (SubDirectory) -->")
                verbose.dump(data, inner.start, size, position=directory.data_position)
            process_directory(session, inner, sub_table(info, table))
        start += size
    position += length
    while position != end:
        length = get_integer(data, position, 4, session.byte_order) if position + 4 <= end else 0
        if not length and position + 4 == end:
            break
        position += 4
        if position + length > end:
            session.warn("Possibly corrupt CanonVRD Edit record")
            return False
        if verbose is not None:
            # the records after the first have no tags
            _show_edit_record(verbose, directory, position, length)
            verbose.dump(data, position, length, position=directory.data_position)
        position += length
    return True


def _show_edit_record(
    verbose: VerboseOutput, directory: Directory, position: int, length: int
) -> None:
    place = f"{length} bytes at offset 0x{position + directory.data_position:x}"
    verbose.note(f"CanonVRD Edit record ({place})", above=1)


def process_ihl(session: Session, directory: Directory, table: TagTable) -> bool:
    data, position = directory.data, directory.start
    end = position + directory.length
    if session.verbose is not None:
        session.verbose.directory("VRD IHL", 0, directory.length)
    session.byte_order = "II"
    while position + 48 <= end:
        if not data[position:].startswith(b"IHL Created Optional Item Data\0\0"):
            session.warn("Possibly corrupted VRD IHL data")
            break
        tag, size, full = (get_integer(data, position + at, 4, "II") for at in (36, 40, 44))
        if size > full or position + 48 + full > end:
            session.warn(f"Bad size for VRD IHL tag 0x{tag:04x}")
            break
        position += 48
        value = data[position : position + size].decode("latin-1")
        handle_tag(
            session,
            table,
            str(tag),
            value,
            data=data,
            start=position,
            size=size,
            data_position=directory.data_position,
        )
        position += full
    return True


def process_ihl_exif(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read the EXIF of an edited image. Source: sub ProcessIHLExif."""
    # its maker notes look wrong, but the offsets in them are not
    option = session.option("FixBase")
    session.options["FixBase"] = "0"
    with documents(session):
        session.set_document(1)
        is_read = process_tiff(session, directory, table)
    session.options["FixBase"] = option
    return is_read


def process_dr4(session: Session, directory: Directory, table: TagTable) -> bool:
    data = directory.data[directory.start : directory.start + directory.length]
    if len(data) < 32 or data[:2] not in {b"II", b"MM"}:
        session.warn("Invalid DR4 directory")
        return False
    session.add_block("CanonDR4", data)
    order = session.byte_order = "II" if data.startswith(b"II") else "MM"
    header = Directory(data=data, length=32, name="DR4Header", may_repeat=True)
    if session.verbose is not None:
        session.verbose.directory("DR4Header", size=32)
    process_directory(session, header, tag_table(f"{_PREFIX}CanonVRD::DR4Header"))
    count = get_integer(data, 28, 4, order)
    if len(data) < 36 + 28 * count:
        session.warn("Invalid DR4 directory")
        return False
    if session.verbose is not None:
        session.verbose.directory("DR4", count, len(data))
    for index in range(count):
        entry = 36 + 28 * index
        tag, kind, *flags, offset, length = (
            get_integer(data, entry + 4 * field, 4, order) for field in range(7)
        )
        if offset + length >= len(data):
            continue
        value: VmValue = None
        extra = f", fmt={kind} flags={','.join(map(str, flags))}"
        name = VRD_FORMATS.get(kind)
        if name is None:
            value, name = data[offset : offset + length].hex(), "undef"
        elif name == "double" and length == 8:
            number, _rational = read_value(data, offset, name, None, length, order)
            value = 0 if isinstance(number, float) and abs(number) < 1e-100 else number
        session.byte_order = order
        handle_tag(
            session,
            table,
            str(tag),
            value,
            data=data,
            start=offset,
            size=length,
            data_position=directory.start + directory.data_position,
            format_name=name,
            index=index,
            extra=extra,
        )
        for number, flag in enumerate(flags):
            flag_id = f"0x{tag:x}.{number}"
            if table.tags(flag_id):
                handle_tag(session, table, flag_id, flag)
    return True


def process_raw_maker_notes(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read the maker notes of a CR3 file. Source: Canon.pm, sub ProcessCMT3."""
    info = directory.tag_info
    if info is not None and directory.length > 8 and session.wants_block("MakerNoteCanon"):
        end = directory.start + directory.length
        data = _OLD_TRAILER.sub(b"", directory.data[directory.start : end])
        directory = replace(directory, data=data, start=0, length=len(data))
        # with the TIFF header at the end, offsets are right in files of other types
        session.found(info, ScalarReferenceValue((data[8:] + data[:8]).decode("latin-1")))
    return process_tiff(session, directory, table)
