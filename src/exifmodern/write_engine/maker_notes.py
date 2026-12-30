"""Write maker notes, whose offsets follow the habits of each maker.

Source: lib/Image/ExifTool/WriteExif.pl (sub WriteExif, "write maker notes", and sub
RebuildMakerNotes), MakerNotes.pm (sub WriteUnknownOrPreview).
"""

from __future__ import annotations

lazy from exifmodern.table_engine.fixups import Fixup
lazy from exifmodern.table_engine.maker_notes import locate_ifd
lazy from exifmodern.table_engine.tables import TagInfo, TagTable, tag_table
lazy from exifmodern.table_engine.values import ByteOrder
lazy from exifmodern.write_engine.exif import ExifWriter, Ifd, write_exif
lazy from exifmodern.write_engine.ifd_entry import NewEntry
lazy from exifmodern.write_engine.rules import table_rule, write_rule
lazy from exifmodern.write_engine.tag_names import extra_rule
lazy from exifmodern.write_engine.writer import OldDirectory, Writer

_JPEG_START = b"\xff\xd8\xff"
_BINARY_DATA = "Image::ExifTool::ProcessBinaryData"
UNKNOWN_OR_PREVIEW = "Image::ExifTool::MakerNotes::WriteUnknownOrPreview"


def named_order(name: str, order: ByteOrder) -> ByteOrder:
    """Return the byte order that a table names, or ``order`` if it is any."""
    lower = name.lower()
    if lower.startswith(("little", "ii")):
        return "II"
    return "MM" if lower.startswith(("big", "mm")) else order


def write_maker_notes(owner: ExifWriter, ifd: Ifd, entry: NewEntry) -> bool:
    """Write the value of a maker note tag. Return ``False`` if it is deleted."""
    writer, info = owner.writer, entry.info
    assert info is not None
    level = writer.values.deleted_groups.get("MakerNotes")
    if level and (level != 2 or not entry.is_new):
        in_exif = writer.raw_level == 2 and ifd.name == "ExifIFD"
        if not writer.raw_level or in_exif:
            if not entry.is_new:
                writer.changes += 1
                writer.say(0, "  Deleting MakerNotes")
            return False
        writer.warn(f"Can't delete MakerNotes from {writer.kind}", 1)
    if entry.overwrites:
        change = writer.values.find(write_rule(info), ifd.name)
        if change is not None and change.fixup is not None:
            fixup = change.fixup.copy()
            fixup.start += len(ifd.values)
            ifd.value_fixups.append(fixup)
        return True
    order = writer.session.byte_order
    try:
        return _MakerNotes(owner, ifd, entry, info).write()
    finally:
        writer.session.byte_order = order


class _MakerNotes:
    """Maker notes that are in the file already."""

    def __init__(self, owner: ExifWriter, ifd: Ifd, entry: NewEntry, info: TagInfo) -> None:
        self._owner = owner
        self._writer = owner.writer
        self._ifd = ifd
        self._entry = entry
        self._info = info
        old = entry.old
        assert old is not None
        self._old = old
        details = info.sub_directory or {}
        self._details = details
        self._directory = OldDirectory(
            old.data,
            old.start,
            old.size,
            data_position=old.data_position,
            base=ifd.directory.base,
            name="MakerNotes",
            name_in_table=info.name,
            parent=ifd.name,
            tag_info=info,
            file=ifd.directory.file,
            fix_base=1 if details.get("FixBase") not in {None, "", "0"} else 0,
            fix_offsets=details.get("FixOffsets", ""),
            entry_based=details.get("EntryBased") not in {None, "", "0"},
            no_fix_base="Base" in details,
            auto_fix=details.get("AutoFix") not in {None, "", "0"},
            is_maker_note=True,
            has_address=True,
        )
        session = owner.session
        session.byte_order = named_order(details.get("ByteOrder", ""), session.byte_order)

    def write(self) -> bool:
        table, writer_name = self._table()
        header, data = self._write_data(table, writer_name)
        if data is None:
            return True
        if not data:
            return False
        old = self._old
        fixup = self._directory.fixup or Fixup()
        self._entry.value = old.value[:header] + data
        self._entry.keeps_old = False
        self._move_offsets(fixup, header)
        return True

    def _table(self) -> tuple[TagTable, str]:
        name = self._details.get("TagTable")
        table = tag_table(name) if name else self._owner.table
        writer_name = write_rule(self._info).text("WriteProc")
        return table, writer_name or table_rule(table).text("WRITE_PROC")

    def _write_data(self, table: TagTable, writer_name: str) -> tuple[int, bytes | None]:
        """Return the size of the header before the data, and the new data if it changed."""
        writer, directory, old = self._writer, self._directory, self._old
        has_ifd = False
        if writer_name == UNKNOWN_OR_PREVIEW and old.value.startswith(_JPEG_START):
            has_ifd = True
        elif not self._info.has("NotIFD"):
            has_ifd = locate_ifd(writer.session, directory)
        header = directory.start - old.start
        if has_ifd:
            directory.fixup = Fixup()
            changes = writer.changes
            data = writer.write_directory(directory, table, writer_name)
            if changes == writer.changes and directory.fixup.is_empty():
                return header, None
            return header, data
        if table.text("PROCESS_PROC") == _BINARY_DATA:
            if expression := self._details.get("Start"):
                inputs = {"$valuePtr": old.start}
                start = writer.session.number(expression, inputs) or 0
                header = start - old.start
                directory.start, directory.length = start, old.size - header
            return header, writer.write_directory(directory, table)
        if self._info.has("NotIFD"):
            return 0, writer.write_directory(directory, table) if writer_name else None
        problem = "Maker notes could not be parsed"
        if writer.file_type == "JPEG":
            writer.warn(problem, 1)
        else:
            writer.error(problem, 1)
        return header, None

    def _move_offsets(self, fixup: Fixup, header: int) -> None:
        """Prepare the offsets for their new place."""
        directory, writer = self._directory, self._writer
        preview, base = writer.preview, self._ifd.directory.base
        before = len(self._ifd.values)
        if directory.relative:
            # they count from the maker notes, and so they are right from now on
            old = self._old
            shift = old.data_position + old.start + base - directory.base
            fixup.start += header
            fixup.shift += shift
            data = bytearray(self._entry.value)
            fixup.apply(data)
            if preview is not None:
                # only this one may still move. Zero shows how far.
                fixup.keep_only("PreviewImage")
                fixup.set_pointers(data, "PreviewImage", 0)
                fixup.start += before
                self._ifd.value_fixups.append(fixup)
                preview.base_shift, preview.is_relative = shift, True
            self._entry.value = bytes(data)
        elif directory.relative is None:
            shift = self._base_shift(base - directory.base)
            fixup.start += before + header
            fixup.shift += shift + directory.fixed_by
            self._ifd.value_fixups.append(fixup)
            if preview is not None and preview.has_base_shift:
                preview.base_shift = shift

    def _base_shift(self, shift: int) -> int:
        """Return how much the base of the old offsets was off, if that is to stay."""
        directory, writer = self._directory, self._writer
        if directory.auto_fix:
            return 0
        lowest = directory.min_offset
        if not directory.fix_base or shift >= 0 or (lowest and lowest + shift >= 0):
            return shift
        # these offsets would become negative
        option = writer.session.option("FixBase")
        if option is None:
            is_lenient = writer.session.has_option("IgnoreMinorErrors")
            what = "ignored" if is_lenient else "fix or ignore?"
            writer.error(f"MakerNotes offsets may be incorrect ({what})", 1)
        elif option == "":
            writer.warn("Fixed incorrect MakerNotes offsets")
            return 0
        return shift


def write_unknown_or_preview(
    writer: Writer, directory: OldDirectory, table: TagTable
) -> bytes | None:
    """Source: MakerNotes.pm, sub WriteUnknownOrPreview."""
    data = directory.old_data
    if len(data) <= 6 or not data.startswith(_JPEG_START):
        return write_exif(writer, directory, table)
    rule = extra_rule("PreviewImage")
    if rule is None or not writer.values.for_rule(rule):
        return data
    value = writer.new_value(rule)
    new = value.encode("latin-1") if isinstance(value, str) else b""
    writer.say_value("- MakerNotes:PreviewImage", data)
    if new:
        writer.say_value("+ MakerNotes:PreviewImage", new)
    writer.changes += 1
    return new
