"""Directories and special values inside an image file directory.

Source: lib/Image/ExifTool/WriteExif.pl, the middle of sub WriteExif.
"""

from __future__ import annotations

lazy import re

lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import to_integer
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.composites import read_decision_data
lazy from exifmodern.table_engine.directories import sub_table
lazy from exifmodern.table_engine.exif_directory import FORMAT_NUMBERS
lazy from exifmodern.table_engine.fixups import Fixup
lazy from exifmodern.table_engine.numbers import integer, write_value
lazy from exifmodern.table_engine.sony import decrypt
lazy from exifmodern.table_engine.tables import TagInfo
lazy from exifmodern.table_engine.values import FORMAT_SIZES, get_integer, read_value
lazy from exifmodern.write_engine.binary_data import PreviewData
lazy from exifmodern.write_engine.exif import ExifWriter, Ifd
lazy from exifmodern.write_engine.ifd_entry import NewEntry, SubDirectoryData
lazy from exifmodern.write_engine.ifd_images import OffsetTag
lazy from exifmodern.write_engine.maker_notes import named_order, write_maker_notes
lazy from exifmodern.write_engine.old_ifd import LOAD_PREVIEW, Abandoned
lazy from exifmodern.write_engine.rules import WriteRule, write_rule
lazy from exifmodern.write_engine.tag_names import composite_rule, extra_rule
lazy from exifmodern.write_engine.writer import OldDirectory

_EMPTY_POINTER = bytes(4)
_EMPTY_DIRECTORY = bytes(6)
_NO_CHAIN = re.compile(r"\d*$")


class EntryParts:
    """Writes what entries lead to, or have in their values."""

    def __init__(self, owner: ExifWriter) -> None:
        self._owner = owner
        self._writer = owner.writer
        self._session = owner.session

    # --- new directories ---------------------------------------------------------------

    def create_directory(self, ifd: Ifd, entry: NewEntry, rule: WriteRule) -> bool:
        info = rule.info
        table = sub_table(info, self._owner.table)
        directory = OldDirectory(b"", parent=ifd.name, exists=False, fixup=Fixup())
        assert directory.fixup is not None
        if info.has("SubIFD"):
            directory.name = info.group(1)
        data = self._writer.write_directory(directory, table)
        if not data:
            return False
        if info.has("SubIFD"):
            offset = len(ifd.entries) + 8
            ifd.sub_directories.append(SubDirectoryData(data, directory.fixup, offset))
            entry.value = self._placeholder()
            entry.format_name = "int32u"
        else:
            directory.fixup.start += len(ifd.values)
            writable = rule.text("Writable")
            entry.value = data
            entry.format_name = writable if writable in FORMAT_NUMBERS else "undef"
            ifd.value_fixups.append(directory.fixup)
        return True

    def _placeholder(self) -> bytes:
        return integer(SubDirectoryData.PLACEHOLDER, 4, self._writer.byte_order)

    # --- entries -----------------------------------------------------------------------

    def complete(self, ifd: Ifd, entry: NewEntry) -> bool:
        """Write what belongs to an entry. Return ``False`` if it is left out."""
        info = entry.info
        assert info is not None
        rule = write_rule(info)
        if (marker := info.text("DataTag")) and not entry.keeps_old:
            if not self._load_pointed_data(ifd, entry, marker, info):
                return False
        if info.has("MakerNotes"):
            return write_maker_notes(self._owner, ifd, entry)
        is_edited = not entry.is_new and not entry.overwrites
        may_edit = not rule.defines("Writable") or rule.has("Writable")
        if (
            info.sub_directory is not None
            and is_edited
            and may_edit
            and not info.has("ReadFromRAF")
        ):
            if info.has("SubIFD"):
                return self._write_sub_ifds(ifd, entry, info, rule)
            start = info.sub_directory.get("Start")
            if (start is None or "$valuePtr" in start) and "TagTable" in info.sub_directory:
                return self._write_in_value(ifd, entry, info, rule)
        elif info.text("OffsetPair"):
            self._note_offset(ifd, entry, info)
        elif info.text("DataMember"):
            self._keep_member(entry, info)
        return True

    def _load_pointed_data(self, ifd: Ifd, entry: NewEntry, marker: str, info: TagInfo) -> bool:
        """Get new data such as a thumbnail, when the tag for its place or size is written."""
        known = self._owner.pointed_data
        if marker in known or marker == "LeicaTrailer":
            return True
        rule = composite_rule(marker, self._writer.values.modules)
        writer = self._writer
        value = writer.new_value(rule) if rule is not None else writer.value_by_name(marker)
        if isinstance(value, str):
            known[marker] = value.encode("latin-1")
            if marker == "PreviewImage" and len(value) <= 4:
                writer.deletes_preview = True
            return True
        if info.has("IsOffset"):
            writer.warn(f"{marker} not found")
        ifd.chosen.pop(entry.tag_id, None)
        return False

    def _keep_member(self, entry: NewEntry, info: TagInfo) -> None:
        """Remember a value that later tags depend on, such as the model."""
        name, count = entry.format_name, entry.count
        own = info.text("Format")
        if own and own != name:
            name = own
            if own in FORMAT_NUMBERS:
                count = len(entry.value) // FORMAT_SIZES[own]
        order = self._writer.byte_order
        value, _ = read_value(entry.value, 0, name, count, len(entry.value), order)
        if info.raw_conv is not None:
            self._session.raw_conversion(info, value)
        else:
            self._session.fields[info.text("DataMember")] = (
                value if isinstance(value, (int, str)) else perl_string(value)
            )

    # --- directories that are there ----------------------------------------------------

    def _write_sub_ifds(self, ifd: Ifd, entry: NewEntry, info: TagInfo, rule: WriteRule) -> bool:
        """Write the directories again that the offsets in an entry lead to."""
        writer, owner, old = self._writer, self._owner, entry.old
        assert old is not None and info.sub_directory is not None
        if not old.read_count:
            if writer.error(f"{ifd.shown_name} entry {old.index + 1} has zero count", 2):
                raise Abandoned
            return False
        name = self._sub_ifd_name(info)
        value = bytearray()
        count = 0
        size = FORMAT_SIZES[old.read_format]
        for index in range(old.read_count):
            if index:
                name = _NO_CHAIN.sub(str(index), name, count=1)
            offset, _ = read_value(
                old.data,
                old.start + index * size,
                old.read_format,
                1,
                old.size - index * size,
                writer.byte_order,
            )
            found = self._write_sub_ifd(ifd, info, rule, to_integer(offset), name)
            if found is None:
                # it could not be read, and that is not serious
                return False
            directory, data = found
            if not data:
                if not owner.in_maker_notes:
                    continue
                # programs may need the directory
                directory = OldDirectory(b"")
                data = _EMPTY_DIRECTORY
            blocks = directory.image_blocks or []
            if blocks:
                owner.image_blocks.extend(blocks)
                owner.original.image_blocks = owner.image_blocks
            is_list = old.read_count > 1
            place = len(ifd.values) + index * 4 if is_list else len(ifd.entries) + 8
            ifd.sub_directories.append(
                SubDirectoryData(data, directory.fixup, place, is_list, blocks, info.tag_id)
            )
            value += self._placeholder()
            count += 1
        if not value:
            return False
        if count < old.read_count and count == 1:
            # only one offset is left, which fits in the entry
            ifd.sub_directories[-1].is_in_values = False
            ifd.sub_directories[-1].offset = len(ifd.entries) + 8
        entry.format_name = rule.text("FixFormat") or "int32u"
        entry.value = bytes(value)
        return True

    def _sub_ifd_name(self, info: TagInfo) -> str:
        table = sub_table(info, self._owner.table)
        if table.group(0) == "MakerNotes":
            return "MakerNotes"
        groups = info.properties.get("Groups")
        own = groups.get("1") if isinstance(groups, dict) else None
        return str(own) if own else info.group(1) or info.name

    def _write_sub_ifd(
        self, ifd: Ifd, info: TagInfo, rule: WriteRule, offset: int, name: str
    ) -> tuple[OldDirectory, bytes] | None:
        writer, owner, parent = self._writer, self._owner, ifd.directory
        details = info.sub_directory or {}
        start, base = offset - parent.data_position, parent.base
        header = 0
        if expression := details.get("Start"):
            number = self._session.number(expression, {"$val": offset})
            if number is None:
                writer.error(f"Bad subdirectory start for {info.name}")
                raise Abandoned
            header = number - parent.data_position - start
            start += header
        if expression := details.get("Base"):
            inputs = {"$start": start + parent.data_position, "$base": base}
            base += self._session.number(expression, inputs) or 0
        directory = OldDirectory(
            parent.data,
            start,
            max(0, len(parent.data) - start),
            data_position=parent.data_position - base + parent.base,
            base=base,
            name=name,
            name_in_table=info.name,
            tag_info=info,
            parent=ifd.name,
            fixup=Fixup(),
            file=parent.file,
            # images are only left for later in directories of the main ones
            image_data="SubIFD" if owner.original.image_data == "Main" else "",
            header=owner.original.header if info.text("SubIFD") == "2" else None,
            has_address=True,
        )
        if details.get("RelativeBase"):
            directory.fixup, directory.image_data = None, ""
        table = sub_table(info, owner.table)
        if start < 0 or start + 2 > len(parent.data):
            if parent.file is None:
                problem = f"Can't read {name} data"
                if table.variables.get("MINOR_ERRORS"):
                    writer.warn(f"{problem}. Ignored.")
                elif writer.error(problem, int(owner.in_maker_notes)):
                    raise Abandoned
                return None
            directory.data, directory.length = b"", 0
        data = writer.write_directory(directory, table, rule.text("WriteProc"))
        if data is None:
            if not writer.errors:
                writer.error(f"Error writing {name}")
            raise Abandoned
        if header > 0 and start <= len(parent.data):
            data = parent.data[start - header : start] + data
            if directory.fixup is not None:
                directory.fixup.start += header
        return directory, data

    def _write_in_value(self, ifd: Ifd, entry: NewEntry, info: TagInfo, rule: WriteRule) -> bool:
        """Write a directory again that is the value of an entry, such as IPTC."""
        writer, old, parent = self._writer, entry.old, ifd.directory
        assert old is not None and info.sub_directory is not None
        details = info.sub_directory
        start, base = old.start, parent.base
        if expression := details.get("Start"):
            start = self._session.number(expression, {"$valuePtr": old.start}) or 0
        header = start - old.start
        size = old.size - header
        if expression := details.get("Base"):
            inputs = {"$start": start + old.data_position, "$base": base}
            base += self._session.number(expression, inputs) or 0
        fixup = Fixup()
        directory = OldDirectory(
            old.data,
            start,
            size,
            data_position=old.data_position - base + parent.base,
            base=base,
            # maker notes have no names for these
            name=details.get("DirName") or ("" if self._owner.in_maker_notes else info.name),
            parent=ifd.name,
            fixup=fixup,
            file=parent.file,
            tag_info=info,
            has_address=True,
        )
        if not size:
            directory.data, directory.start = b"", 0
            directory.data_position += start
        table = sub_table(info, self._owner.table)
        order = self._session.byte_order
        if wanted := details.get("ByteOrder"):
            self._session.byte_order = named_order(wanted, order)
        data = writer.write_directory(directory, table, rule.text("WriteProc"))
        self._session.byte_order = order
        if data is not None:
            entry.value = data
            if header:
                entry.value = old.data[old.start : start] + data
                fixup.start += header
        if not entry.value and (size or not self._owner.in_maker_notes):
            return False
        if not fixup.is_empty() and directory.base == parent.base:
            fixup.start += len(ifd.values)
            ifd.value_fixups.append(fixup)
        else:
            changed = bytearray(entry.value)
            fixup.apply(changed)
            entry.value = bytes(changed)
        return True

    # --- offsets -----------------------------------------------------------------------

    def _note_offset(self, ifd: Ifd, entry: NewEntry, info: TagInfo) -> None:
        """Take note of an offset to data or of its size, to copy the data later."""
        marker = info.text("DataTag")
        if marker == "CanonVRD":
            if self._has_vrd(entry):
                kind = self._owner.kind(marker)
                ifd.entry_fixup.add(len(ifd.entries) + 8, kind)
            else:
                entry.value = bytes(len(entry.value))
            return
        if marker == "OriginalDecisionData":
            self._write_decision_data(ifd, entry, info)
            return
        old, order = entry.old, self._writer.byte_order
        values: list[int] = []
        if old is not None:
            wanted = write_rule(info).text("ByteOrder")
            read_order = order
            if wanted:
                read_order = named_order(wanted, order)
            found, _ = read_value(
                old.value, 0, old.read_format, old.read_count, old.size, read_order
            )
            text = perl_string(found)
            values = [to_integer(item) for item in text.split()]
        entry.count = entry.count or 1
        if info.has("IsOffset") and FORMAT_SIZES[entry.format_name] != 4:
            # only offsets of 32 bits are written
            entry.format_name = "int32u"
            text = " ".join(map(str, values))
            data = write_value(text, entry.format_name, entry.count, order)
            if data is None:
                self._writer.error(f"Internal error writing offsets for {info.name}")
                raise Abandoned
            entry.value = data
        # there are two bytes before the first entry
        position = ifd.start + len(ifd.entries) + 10
        self._owner.offsets[ifd.number][entry.tag_id] = OffsetTag(
            info, position, entry.count, values, entry.format_name
        )

    def _has_vrd(self, entry: NewEntry) -> bool:
        """Whether there will be a CanonVRD trailer."""
        values = self._writer.values
        rule = extra_rule("CanonVRD")
        if rule is not None and values.for_rule(rule):
            return bool(self._writer.new_value(rule))
        if {"CanonVRD", "Trailer"} & values.deleted_groups.keys():
            return False
        return entry.value != _EMPTY_POINTER

    def _write_decision_data(self, ifd: Ifd, entry: NewEntry, info: TagInfo) -> None:
        """Keep the data that Canon uses to prove that an image was not changed."""
        writer = self._writer
        rule = composite_rule("OriginalDecisionData")
        data: bytes | None = None
        if rule is not None and writer.values.for_rule(rule):
            value = writer.new_value(rule)
            data = value.encode("latin-1") if isinstance(value, str) else None
            if entry.value != _EMPTY_POINTER:
                writer.say(1, f"    - {ifd.name}:OriginalDecisionData")
            if data:
                writer.say(1, f"    + {ifd.name}:OriginalDecisionData")
            writer.changes += 1
        elif entry.value != _EMPTY_POINTER:
            if len(entry.value) == 4:
                offset = get_integer(entry.value, 0, 4, writer.byte_order)
                # it is absolute in JPEG images only
                offset += 0 if writer.file_type == "JPEG" else ifd.directory.base
                data = self._old_decision_data(offset)
            else:
                writer.error(f"Invalid {info.name}", 1)
        entry.value = _EMPTY_POINTER
        if data:
            place = len(ifd.values)
            place += ifd.directory.base if writer.file_type == "JPEG" else 0
            entry.value = integer(place, 4, writer.byte_order)
            kind = self._owner.kind("OriginalDecisionData")
            ifd.entry_fixup.add(len(ifd.entries) + 8, kind)
            ifd.values += data

    def _old_decision_data(self, offset: int) -> bytes | None:
        file = self._session.file
        return None if file is None else read_decision_data(self._session, file, offset)

    # --- previews ----------------------------------------------------------------------

    def set_aside(self, entry: NewEntry, info: TagInfo) -> bytes:
        """Return a value to write here, or nothing if its place is only known later."""
        writer, marker = self._writer, info.text("DataTag")
        if marker == "LeicaTrailer" and writer.leica_trailer is not None:
            return b""
        if marker != "PreviewImage" or not (writer.file_type == "JPEG" or writer.holds_preview):
            return entry.value
        is_missing = entry.value == LOAD_PREVIEW
        if writer.preview is None:
            writer.preview = PreviewData(None if is_missing else entry.value)
        writer.preview.changes_base |= info.has("ChangeBase")
        if info.text("IsOffset") == "2":
            writer.preview.has_base_shift = False
        if is_missing and entry.old is not None:
            entry.count = entry.old.count
        return b""

    # --- Sony --------------------------------------------------------------------------

    def encrypt_sr2(self, fixup: Fixup, data: bytearray) -> None:
        """Encrypt the private directory of SR2 files again."""
        if not self._session.fields.get("SR2SubIFDKey"):
            return
        found = fixup.pointers(data, "SR2SubIFDOffset")
        length = to_integer(self._session.field(("SR2SubIFDLength",)))
        if found and found[0] and found[0] - 8 + length <= len(data):
            number = to_integer(perl_string(self._session.field(("SR2SubIFDKey",))))
            data[:] = decrypt(bytes(data), found[0] - 8, length, number)
