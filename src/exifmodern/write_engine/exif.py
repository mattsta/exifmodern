"""Write image file directories (IFD), which EXIF and most maker notes consist of.

Source: lib/Image/ExifTool/WriteExif.pl, sub WriteExif. The new data has:

1. the directory and its values,
2. SubIFDs, each with its values, thumbnail and image,
3. the ExifIFD, GPS, interoperability and other directories with their values,
4. the directories that follow in the chain (IFD1, …) with their values,
5. thumbnails and image data, those of the first directory last.
"""

from __future__ import annotations

lazy import re
lazy from dataclasses import replace

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import to_integer
lazy from exifmodern.safe_expression.vm import perl_string, perl_truthy
lazy from exifmodern.table_engine.charsets import recode_text
lazy from exifmodern.table_engine.exif_directory import (
    FORMAT_NUMBERS,
    PROFILE_MAGIC,
    TIFF_HEADER_SIZE,
)
lazy from exifmodern.table_engine.fixups import Fixup, PointerKind
lazy from exifmodern.table_engine.maker_notes import expected_offsets, fix_base
lazy from exifmodern.table_engine.numbers import integer, write_value
lazy from exifmodern.table_engine.session import Choice
lazy from exifmodern.table_engine.tables import TagInfo, TagTable
lazy from exifmodern.table_engine.values import FORMAT_SIZES, ByteOrder, get_integer, read_value
lazy from exifmodern.write_engine.artist_lists import changed_artists, is_artist_list
lazy from exifmodern.write_engine.ifd_entry import NewEntry, SubDirectoryData
lazy from exifmodern.write_engine.ifd_images import ImageDataWriter, OffsetTag, check_image_size
lazy from exifmodern.write_engine.ifd_parts import EntryParts
lazy from exifmodern.write_engine.new_values import NewValue
lazy from exifmodern.write_engine.old_ifd import (
    ENTRY_SIZE,
    LOAD_PREVIEW,
    Abandoned,
    OldEntry,
    OldIfd,
    is_valid_ifd,
)
lazy from exifmodern.write_engine.rules import WriteRule, table_rule, write_rule
lazy from exifmodern.write_engine.writer import ImageBlock, OldDirectory, Writer

EXIF_TABLE = "Image::ExifTool::Exif::Main"
MAKER_NOTE_TAG = 0x927C
# a tag that is set in one of these is deleted in the other
_OTHER_PLACE = {"ExifIFD": "IFD0", "IFD0": "ExifIFD"}
# the tags that a new directory has to have
_MANDATORY: dict[str, dict[int, str]] = {
    "IFD0": {0x0213: "1"},
    "IFD1": {0x0103: "6", 0x011A: "72", 0x011B: "72", 0x0128: "2"},
    "ExifIFD": {0x9000: "0232", 0x9101: "1 2 3 0", 0xA001: "65535"},
    "GPS": {0x0000: "2 3 0 0"},
    "InteropIFD": {0x0002: "0100"},
}
_IMAGE_SIZE_TAGS = frozenset({0x100, 0x101, 0x102, 0x103, 0x115})
_LARGEST_JPEG_VALUE = 65436
_EMPTY_IFD = bytes(2)
_SMALLEST_IFD = 12
_SONY_RAW_TYPES = frozenset({"ARW", "ARQ", "SR2"})
_EXIF_IFD_TAG = str(0x8769)


def write_exif(writer: Writer, directory: OldDirectory, table: TagTable) -> bytes | None:
    try:
        return ExifWriter(writer, directory, table).write()
    except Abandoned as abandoned:
        return abandoned.result


def write_profile(writer: Writer, directory: OldDirectory, table: TagTable) -> bytes | None:
    """Write a camera profile, which has a header like that of a TIFF file.

    Source: WriteExif.pl, sub ProcessTiffIFD.
    """
    base, file = directory.base, directory.file
    head = file[base : base + TIFF_HEADER_SIZE] if file is not None and base >= 0 else b""
    if len(head) < TIFF_HEADER_SIZE:
        return None
    order: ByteOrder = "II" if head.startswith(b"II") else "MM"
    if head[:2] not in {b"II", b"MM"} or get_integer(head, 2, 2, order) != PROFILE_MAGIC:
        writer.error(f"Invalid {directory.name} header")
        return None
    writer.session.byte_order = order
    start = get_integer(head, 4, 4, order)
    inner = OldDirectory(
        data=head,
        start=start,
        length=len(head) - start,
        base=base,
        name=directory.name,
        parent=directory.parent,
        file=file,
        new_position=TIFF_HEADER_SIZE,
    )
    data = write_exif(writer, inner, table)
    if not data:
        return data
    header = integer(PROFILE_MAGIC, 2, order) + integer(TIFF_HEADER_SIZE, 4, order)
    return order.encode() + header + data


class ExifWriter:
    """Writes a chain of directories."""

    def __init__(self, writer: Writer, directory: OldDirectory, table: TagTable) -> None:
        self.writer = writer
        self.session = writer.session
        self.table = table
        # the directory that was asked for, which gets the results
        self.original = directory
        self.directory = replace(directory)
        self.first_base = directory.base
        self.fixup = directory.fixup if directory.fixup is not None else Fixup()
        self.in_maker_notes = table.group(0) == "MakerNotes"
        self.data = bytearray()
        self.name = directory.name or "unknown"
        shown = directory.name_in_table
        keeps_name = shown and self.name == "MakerNotes" and not shown.startswith("MakerNote")
        self.shown_name = shown if keeps_name else self.name
        if self.name in {"IFD0", "ExifIFD"}:
            self.session.fields["SaveExifByteOrder"] = writer.byte_order
        self.charset = writer.values.option("CharsetEXIF") if table.group(0) == "EXIF" else ""
        if directory.has_chain is None:
            self.directory.has_chain = self.name in {"IFD0", "SubIFD"}
        # the pointer to the next directory, in the new data
        self.next_pointer: int | None = None
        # new data for pointers, such as a thumbnail, by its name
        self.pointed_data: dict[str, bytes] = {}
        self.cross_deleted: set[int] = set()
        self.offsets: list[dict[int, OffsetTag]] = []
        self.image_blocks: list[ImageBlock] = []
        # the number of directories that have only mandatory tags, or None if one has others
        self.only_mandatory: int | None = 0
        self.parts = EntryParts(self)

    def kind(self, marker: str = "", size: int = 4) -> PointerKind:
        return PointerKind(self.writer.byte_order, marker, size)

    def write(self) -> bytes | None:
        number = 0
        while self._write_ifd(number):
            number += 1
        self.fixup.apply(self.data)
        ImageDataWriter(self).write()
        self._finish()
        if len(self.data) < _SMALLEST_IFD:
            return b""
        if "EXIF" in self.writer.forced:
            self.writer.changes += 1
        return bytes(self.data)

    # --- the chain of directories ------------------------------------------------------

    def _write_ifd(self, number: int) -> bool:
        """Write one directory with its values. Return whether another one follows."""
        writer = self.writer
        self.offsets.append({})
        ifd = Ifd(self, number)
        ifd.write_entries()
        old = ifd.old
        self.directory = old.directory
        following = old.next_offset
        # some types of files have no place for IFD1, which makes this empty
        adds_ifd1 = self.name == "IFD0" and writer.added.get("IFD1") and writer.file_type != "TIFF"
        has_next = bool(self.directory.has_chain and (following or adds_ifd1))
        if not ifd.finish(has_next=has_next):
            writer.say(0, "  Deleting IFD1")
            return False
        return has_next and self._go_to_next(old, following)

    def _go_to_next(self, old: OldIfd, offset: int) -> bool:
        writer, directory = self.writer, self.directory
        if offset:
            directory.start = offset - directory.data_position
        else:
            writer.say(0, "  Creating IFD1")
            self._begin_empty()
        found = re.search(r"\d+$", self.name)
        number = int(found[0]) + 1 if found else 1
        self.name = f"{re.sub(r'[0-9]+$', '', self.name)}{number}"
        self.shown_name = f"{re.sub(r'[0-9]+$', '', self.shown_name)}{number}"
        self.session.fields["DIR_NAME"] = self.session.path[-1] = self.name
        if not offset:
            return True
        address = offset + directory.base
        if previous := writer.processed.get(address):
            problem = f"{self.shown_name} pointer references previous {previous} directory"
            writer.error(problem, 1)
            return False
        writer.processed[address] = self.shown_name
        if self.name == "SubIFD1" and not is_valid_ifd(writer, directory, directory.start):
            problem = "Ignored bad IFD linked from SubIFD"
            if writer.tiff_type == "TIFF":
                writer.error(problem, 1)
            elif writer.values.option("Verbose") not in {"", "0"}:
                writer.warn(problem)
            return False
        level = writer.values.deleted_groups.get(self.name)
        if not level:
            writer.say(0, f"  Rewriting {self.shown_name}")
            return True
        writer.say(0, f"  Deleting {self.name}")
        if directory.file is not None:
            what = "deletes subsequent IFD's and possibly image data"
            writer.error(f"Deleting {self.name} also {what}", 1)
        writer.changes += 1
        if level != 2 or not writer.added.get(self.name):
            return False
        self._begin_empty()
        return True

    def _begin_empty(self) -> None:
        self.directory.data, self.directory.start = _EMPTY_IFD, 0
        self.directory.length = len(_EMPTY_IFD)

    # --- after all directories ---------------------------------------------------------

    def _finish(self) -> None:
        """Move the offsets to where the data will be, if nobody else does that later."""
        writer, original, data = self.writer, self.original, self.data
        if original.fixup is not None:
            return
        header = original.header
        position = len(header) if header is not None else original.new_position
        blocks = sum(block.size + block.padding for block in self.image_blocks)
        self.fixup.set_pointers(data, "CanonVRD", len(data) + blocks)
        if position:
            self.fixup.shift += position
            self.fixup.apply(data)
        for later in (writer.leica_trailer, writer.hidden_data):
            if later is not None:
                later.fixup.include(self.fixup)
        if writer.preview is not None:
            self._place_preview(position)
        elif self.only_mandatory:
            data.clear()
        elif writer.a100_preview_length:
            found = self.fixup.pointers(data, "PreviewImage")
            writer.a100_preview_start = found[0] if found else 0
        chain = self.fixup.pointers(data, "NextIFD")
        original.last_ifd = chain[-1] if chain else None
        self.parts.encrypt_sr2(self.fixup, data)

    def _place_preview(self, position: int) -> None:
        """Put the preview at the end of EXIF if it fits, and otherwise leave it for later."""
        writer, preview, data = self.writer, self.writer.preview, self.data
        assert preview is not None
        image = preview.data
        # with the headers of EXIF and TIFF, it must be less than a segment
        fits = image is not None and len(image) + len(data) + 14 <= 0xFFFD
        if (fits and not preview.is_trailer) or preview.is_short:
            place = len(data) + position + preview.base_shift
            if preview.is_relative:
                place -= next(iter(self.fixup.pointers(data, "PreviewImage")), 0)
            self.fixup.set_pointers(data, "PreviewImage", place)
            data += image if image is not None else LOAD_PREVIEW
            writer.deletes_preview = writer.deletes_preview or not preview.was_contained
            writer.preview = None
        else:
            preview.fixup.include(self.fixup)


@dataclass(slots=True)
class _Mandatory:
    """The tags that a directory must have, and how many of its tags are only these."""

    values: dict[int, str]
    # None if there are other tags or values
    count: int | None = 0
    added: int = 0


class Ifd:
    """One directory: merges the old entries with the new ones, by their IDs."""

    def __init__(self, owner: ExifWriter, number: int) -> None:
        self.owner = owner
        self.number = number
        writer, table = owner.writer, owner.table
        self.writer, self.session, self.table = writer, owner.session, table
        self.in_maker_notes = owner.in_maker_notes
        # conditions of tags may ask for these
        self.session.fields["Compression"] = self.session.fields["SubfileType"] = ""
        # where this directory begins in the new data
        self.start = len(owner.data)
        self.old = OldIfd(
            writer,
            owner.directory,
            table,
            owner.shown_name,
            copies_large_values=bool(owner.original.image_data),
        )
        self.rules = writer.rules_for(table)
        # what to write, by ID. None if that depends on data that is read later.
        self.chosen: dict[int, WriteRule | None] = {}
        for rule in self.rules:
            tag_id = int(rule.info.tag_id)
            is_open = len(table.tags(rule.info.tag_id)) > 1 or rule.info.text("Condition")
            self.chosen[tag_id] = None if is_open else rule
        self.new_ids = set(self.chosen)
        self._fix_maker_notes()
        self.mandatory = self._mandatory_tags()
        self.added: dict[int, WriteRule] = {}
        self.waiting = self._tags_to_add()
        # tags that may have to be deleted when their value is known
        self.may_delete: set[int] = set()
        self.entries, self.values = bytearray(), bytearray()
        self.value_fixups: list[Fixup] = []
        self.entry_fixup = Fixup()
        # for offsets that count from their entry
        self.relative_fixup = Fixup()
        self.sub_directories: list[SubDirectoryData] = []
        self.checked: dict[int, str] = {}
        if self.in_maker_notes and self.session.text("Model") == "Canon EOS 40D":
            # the first firmware counted one entry too many
            if self.old.count and not 1 <= self.old.last_format() <= 13:
                self.old.drop_last()

    @property
    def name(self) -> str:
        return self.owner.name

    @property
    def shown_name(self) -> str:
        return self.owner.shown_name

    @property
    def directory(self) -> OldDirectory:
        return self.old.directory

    # --- what there is to do -----------------------------------------------------------

    def _fix_maker_notes(self) -> None:
        """Correct the base of offsets that some cameras write wrongly."""
        writer, directory, fields = self.writer, self.old.directory, self.session.text
        if self.name != "MakerNotes" or directory.parent not in {"ExifIFD", "IFD0"}:
            return
        if writer.tiff_type in {"ARW", "SR2"} or fields("LeicaTrailerPos"):
            return
        base = directory.base
        fix_base(self.session, directory)
        if directory is self.owner.directory:
            # the maker notes were not read from the file, so the caller has to know
            original = self.owner.original
            original.base, original.fixed_by = directory.base, directory.fixed_by
            original.relative, original.min_offset = directory.relative, directory.min_offset
            original.fix_base = directory.fix_base
        if directory.base == base:
            return
        if "FixBase" in writer.forced:
            writer.changes += 1
        model = (writer.tiff_type, fields("Make"), fields("Model"))
        if model == ("SRW", "SAMSUNG", "EK-GN120"):
            writer.error("EK-GN120 SRW files are too buggy to write")

    def _mandatory_tags(self) -> _Mandatory | None:
        if self.session.has_option("NoMandatory") or self.name not in _MANDATORY:
            self.owner.only_mandatory = None
            return None
        values = _MANDATORY[self.name]
        fields = self.session.fields
        if self.name == "IFD0" and fields.get("JFIFYResolution") is not None:
            unit = to_integer(self.session.field(("JFIFResolutionUnit",))) + 1
            values = {
                **values,
                0x011A: self.session.text("JFIFXResolution"),
                0x011B: self.session.text("JFIFYResolution"),
                0x0128: str(unit),
            }
        if not self.old.count:
            rules = table_rule(self.table)
            for tag_id in values:
                if tag_id not in self.chosen and (known := rules.rules(str(tag_id))):
                    self.chosen[tag_id] = known[0]
        return _Mandatory(values)

    def _tags_to_add(self) -> list[int]:
        """Return the IDs of what may be new, in order."""
        if self.in_maker_notes:
            # only tags that are marked for it can be added there
            return sorted(
                tag_id
                for tag_id, rule in self.chosen.items()
                if rule is not None and rule.defines("Permanent") and not rule.has("Permanent")
            )
        found = self.writer.directories_to_add(self.table, self.name)
        self.added = {int(tag_id): rule for tag_id, rule in found.items()}
        return sorted({*self.chosen, *self.added})

    # --- entries -----------------------------------------------------------------------

    def write_entries(self) -> None:
        old = self._next_old()
        while old is not None or self.waiting:
            tag_id = self.waiting[0] if self.waiting else None
            order = self._order(old, tag_id)
            if old is not None and order < 0:
                tag_id = old.tag_id
            elif old is not None and order == 0:
                tag_id = old.tag_id
                if not self.waiting or self.waiting[0] != tag_id:
                    # maker notes have no list of new tags, only changes
                    self.waiting.insert(0, tag_id)
            assert tag_id is not None
            self._write_entry(old, tag_id, order)
            if order <= 0:
                old = self._next_old()
        check_image_size(self.owner, self.checked, self.owner.offsets[self.number], self.name)
        if ignored := self.old.ignored:
            verb = "Ignored" if self.directory.fix_base else "Removed"
            ending = "ies" if ignored > 1 else "y"
            text = f"{verb} {ignored} invalid entr{ending} from {self.shown_name}"
            self.writer.warn(text, 1)
        if fixed := self.old.fixed:
            ending = "s" if fixed > 1 else ""
            text = f"Fixed invalid count{ending} for {fixed} {self.shown_name} tag{ending}"
            self.writer.warn(text, 1)

    def _next_old(self) -> OldEntry | None:
        """Return the next old entry that is not only copied."""
        while isinstance(entry := self.old.next_entry(), bytes):
            self.entries += entry
        if entry is None:
            return None
        if entry.tag_id in self.may_delete and entry.info is not None:
            self._delete_after_all(entry)
        if entry.is_duplicate and entry.tag_id in self.chosen:
            self.waiting.insert(0, entry.tag_id)
        return entry

    def _delete_after_all(self, entry: OldEntry) -> None:
        """Delete a tag now that its value tells which one it is."""
        assert entry.info is not None
        if self.waiting and self.waiting[0] == entry.tag_id:
            return
        rule = write_rule(entry.info)
        change = self.writer.values.find(rule, self.name)
        other = _OTHER_PLACE.get(self.name)
        if change is None and other is not None:
            change = self.writer.values.find(rule, other)
            if change is not None:
                self.owner.cross_deleted.add(entry.tag_id)
        if change is not None:
            self.chosen[entry.tag_id] = rule
            self.waiting.insert(0, entry.tag_id)

    def _order(self, old: OldEntry | None, tag_id: int | None) -> int:
        """Return 1 for a new tag, 0 for one that changes, and -1 for an old one."""
        if old is None:
            return 1
        if tag_id is None:
            return 0 if old.tag_id in self.chosen else -1
        order = (old.tag_id > tag_id) - (old.tag_id < tag_id)
        if self.old.is_unsorted and order:
            if order > 0 and tag_id in self.old.ids:
                # it is there, but later
                order = -1
            if order < 0 and old.tag_id in self.new_ids:
                if old.tag_id in self.waiting:
                    self.waiting.remove(old.tag_id)
                order = 0
        return order

    def _write_entry(self, old: OldEntry | None, tag_id: int, order: int) -> None:
        if order >= 0:
            self.waiting.pop(0)
        previous = old if old is not None and order <= 0 else None
        entry = NewEntry(tag_id, is_new=order > 0, old=previous, keeps_old=order < 0)
        if order >= 0 and not self._change(entry, old):
            return
        if entry.keeps_old:
            entry.restore()
            if entry.block is not None:
                entry.block.entry = self.start + len(self.entries) + 2
                self.owner.image_blocks.append(entry.block)
                self.owner.original.image_blocks = self.owner.image_blocks
        if entry.info is not None and not self.owner.parts.complete(self, entry):
            return
        self._add(entry)

    def _change(self, entry: NewEntry, following: OldEntry | None) -> bool:
        """Find the new value of a tag. Return ``False`` if nothing is written for it."""
        if entry.tag_id == MAKER_NOTE_TAG and entry.is_new and self.writer.kind == "CR3":
            return False
        rule = self._rule_for(entry, following)
        change: NewValue | None = None
        if rule is not None:
            change, is_wanted = self._change_for(entry.tag_id, rule)
            if not is_wanted:
                return self._keep(entry)
        elif entry.tag_id not in self.added:
            return self._keep(entry)
        chosen = self.chosen.get(entry.tag_id)
        if chosen is not None:
            return self._set_value(entry, chosen, change)
        if entry.is_new:
            return self._create_directory(entry)
        rule = write_rule(entry.info) if entry.info is not None else None
        if rule is not None and entry.info is not None and entry.info.text("Format"):
            if (name := rule.text("Writable")) in FORMAT_NUMBERS:
                entry.format_name = name
                return True
        # this kind of file may have something else there
        entry.keeps_old = rule is not self.added[entry.tag_id]
        return True

    def _keep(self, entry: NewEntry) -> bool:
        """Keep an old entry as it is, and do not write a new one."""
        self.chosen.pop(entry.tag_id, None)
        entry.keeps_old = True
        return not entry.is_new

    def _rule_for(self, entry: NewEntry, following: OldEntry | None) -> WriteRule | None:
        """Return the tag that applies to an ID, now that all before it are known."""
        tag_id = entry.tag_id
        rule = self.chosen.get(tag_id)
        if rule is not None or tag_id in self.added:
            return rule
        choice = self.session.choose(self.table, str(tag_id))
        if isinstance(choice, TagInfo):
            rule = write_rule(choice)
        elif choice is Choice.NEEDS_VALUE:
            rule = self._rule_by_value(tag_id, following)
            if rule is None:
                self.may_delete.add(tag_id)
        if rule is None or not self.writer.values.for_rule(rule):
            return None
        self.chosen[tag_id] = rule
        return rule

    def _rule_by_value(self, tag_id: int, following: OldEntry | None) -> WriteRule | None:
        """Try all new values for an ID, because the condition asks for the value."""
        for rule in self.rules:
            if int(rule.info.tag_id) != tag_id:
                continue
            value = self.writer.new_value(rule)
            if isinstance(value, str) and (
                name := rule.info.text("Format") or rule.text("Writable")
            ):
                data = write_value(value, name, rule.info.number("Count"), self.writer.byte_order)
                value = None if data is None else data.decode("latin-1")
            if not isinstance(value, str):
                self.may_delete.add(tag_id)
                continue
            name = "" if following is None else following.format_name
            count = 0 if following is None else following.count
            if self.session.choose(self.table, str(tag_id), value, name, count) is rule.info:
                return rule
        return None

    def _change_for(self, tag_id: int, rule: WriteRule) -> tuple[NewValue | None, bool]:
        """Return the new value for this directory, and whether there is anything to do."""
        condition = rule.code("WriteCondition")
        if isinstance(condition, str) and not perl_truthy(self.session.evaluate(condition, {})):
            return None, False
        values = self.writer.values
        change = values.find(rule, self.name)
        if change is not None or (self.mandatory and tag_id in self.mandatory.values):
            return change, True
        other = _OTHER_PLACE.get(self.name)
        change = values.find(rule, other) if other is not None else None
        if change is None or not self.writer.is_overwriting(change):
            return None, False
        is_only_there = (change.want_group or "").lower() == str(other).lower()
        if change.values is None and is_only_there:
            return None, False
        self.owner.cross_deleted.add(tag_id)
        return change, True

    def _set_value(self, entry: NewEntry, rule: WriteRule, change: NewValue | None) -> bool:
        """Give an entry its new value. Return ``False`` if it is deleted or not added."""
        writer, info = self.writer, rule.info
        is_moved = entry.tag_id in self.owner.cross_deleted
        entry.info, entry.count = info, info.number("Count")
        value: str | None = None
        old_text: str | None = None
        if entry.is_new:
            if change is None or (is_moved and writer.values.find(rule, self.name) is None):
                if is_moved or self.mandatory is None:
                    return False
                change = None
                value = self.mandatory.values[entry.tag_id]
                overwrites = True
            elif not change.creates:
                return False
            elif is_artist_list(rule):
                overwrites, value = changed_artists(self.session, change, None)
            else:
                overwrites = bool(writer.is_overwriting(change))
            if not entry.set_new_format(rule):
                writer.warn(f"No format for {self.shown_name} {info.name}")
                return False
        elif change is None:
            return self._keep_value(entry)
        else:
            old = entry.old
            assert old is not None
            found = self.old.read(old)
            old_text = None if found is None else perl_string(found)
            entry.set_changed_format(rule, in_maker_notes=self.in_maker_notes)
            if is_artist_list(rule):
                overwrites, value = changed_artists(self.session, change, old_text)
            else:
                overwrites = bool(writer.is_overwriting(change, found))
        if not overwrites:
            return self._keep_value(entry)
        label = f"{self.name}:{info.name}"
        if value is None:
            assert change is not None
            new = None if is_artist_list(rule) else writer.values.value(change)
            value = new if isinstance(new, str) else None
            if value is None and rule.raw_inverse is not None and change.values is not None:
                # it could not be converted
                return self._keep_value(entry)
            if value is None or (is_moved and change.shift is None):
                if not entry.is_new:
                    writer.changes += 1
                    writer.say_value(f"- {label}", old_text)
                return False
        if not self._encode(entry, value):
            return self._keep_value(entry)
        writer.changes += 1
        if self.mandatory is not None and self.mandatory.count is not None:
            if change is not None:
                self.mandatory.count = self.owner.only_mandatory = None
            else:
                self.mandatory.added += 1
        if old_text is not None:
            writer.say_value(f"- {label}", old_text)
        if info.text("OffsetPair") and value == "4277010157":
            writer.say(1, f"    + {label} = <tbd>")
        else:
            writer.say_value(f"+ {label}", value, "" if change is not None else " (mandatory)")
        entry.overwrites = True
        entry.use_directory_format()
        return True

    def _keep_value(self, entry: NewEntry) -> bool:
        entry.keeps_old = True
        return not entry.is_new

    def _encode(self, entry: NewEntry, value: str) -> bool:
        """Turn a value into bytes, with a warning if that is not possible."""
        writer, info = self.writer, entry.info
        assert info is not None
        count = len(value.split()) if entry.count < 0 else entry.count
        data = write_value(value, entry.format_name, count, writer.byte_order)
        if data is None and entry.format_name == "utf8":
            writer.notes.append("Sorry, Can't write utf8 values on this platform")
        if data is None or not entry.is_whole:
            writer.warn(f"Invalid value for {self.name}:{info.name}")
            return False
        if not data:
            writer.warn(f"Can't write zero length {info.name} in {self.table.group(1)}")
            return False
        is_large = len(data) > _LARGEST_JPEG_VALUE and info.name != "PreviewImage"
        if writer.file_type == "JPEG" and is_large:
            name = "MakerNotes" if info.has("MakerNotes") else info.name
            writer.warn(f"Writing large value for {name}", 1)
        if self.owner.charset and entry.format_name == "string":
            source = writer.values.option("Charset") or "UTF8"
            text = recode_text(
                data.decode("latin-1"), source, self.owner.charset, "MM", self.session.warn
            )
            data = text.encode("latin-1")
        entry.value = data
        entry.count = len(data) // FORMAT_SIZES[entry.format_name]
        return True

    def _create_directory(self, entry: NewEntry) -> bool:
        """Add a directory that a tag leads to, such as the ExifIFD."""
        rule = self.added[entry.tag_id]
        info = entry.info = rule.info
        # maker notes cannot be made from nothing
        if info.has("MakerNotes") or info.name == "SubIFD":
            return False
        return self.owner.parts.create_directory(self, entry, rule)

    def _add(self, entry: NewEntry) -> None:
        """Write a directory entry, and its value if that does not fit in it."""
        size, info = FORMAT_SIZES[entry.format_name], entry.info
        old = entry.old
        has_fixed_size = old is not None and old.info is not None and old.info.has("FixedSize")
        if not has_fixed_size:
            entry.count = (len(entry.value) + size - 1) // size
        order = self.writer.byte_order
        if entry.tag_id in _IMAGE_SIZE_TAGS and self.table.name == EXIF_TABLE:
            found, _ = read_value(
                entry.value, 0, entry.format_name, entry.count, len(entry.value), order
            )
            self.checked[entry.tag_id] = perl_string(found)
        value = entry.value
        if len(value) > 4:
            # EXIF wants an even number of bytes
            wanted = max(len(value), entry.count * size)
            value = entry.value = value.ljust(wanted + (wanted & 1), b"\0")
            pointer = self._place_value(entry)
        else:
            pointer = value.ljust(4, b"\0")
        self.entries += integer(entry.tag_id, 2, order)
        self.entries += integer(FORMAT_NUMBERS[entry.format_name], 2, order)
        self.entries += integer(entry.count, 4, order) + pointer
        if self.mandatory is not None and self.mandatory.count is not None:
            wanted_value = self.mandatory.values.get(entry.tag_id)
            name = (info.text("Format") if info is not None else "") or entry.format_name
            if wanted_value is not None and (
                write_value(wanted_value, name, entry.count, order) == value
            ):
                self.mandatory.count += 1
            else:
                self.mandatory.count = self.owner.only_mandatory = None

    def _place_value(self, entry: NewEntry) -> bytes:
        """Put a value after the directory, and return the offset for its entry."""
        order, info = self.writer.byte_order, entry.info
        is_relative = self.directory.entry_based or (info is not None and info.has("EntryBased"))
        offset = len(self.values) - (len(self.entries) if is_relative else 0)
        value = entry.value
        marker, rule = "", None
        if info is not None:
            marker, rule = info.text("DataTag"), write_rule(info)
            value = self.owner.parts.set_aside(entry, info)
        header = self.owner.original.header
        if rule is not None and rule.has("PutFirst") and header is not None:
            # right after the header of the file
            offset = len(header)
            header += value
            return integer(offset, 4, order)
        self.values += value
        fixup = self.relative_fixup if is_relative else self.entry_fixup
        fixup.add(len(self.entries) + 8, self.owner.kind(marker))
        return integer(offset, 4, order)

    # --- the end of the directory ------------------------------------------------------

    def finish(self, *, has_next: bool) -> bool:
        """Add the directory to the new data. Return ``False`` if it is left out."""
        owner, writer, order = self.owner, self.writer, self.writer.byte_order
        count = len(self.entries) // ENTRY_SIZE
        fixup: Fixup | None = self.entry_fixup
        mandatory = self.mandatory
        is_smaller = count < self.old.count or not self.old.count
        if mandatory is not None and mandatory.count and not has_next and is_smaller:
            # nothing is left that anybody asked for
            count = 0
            self.entries.clear()
            self.values.clear()
            fixup = None
            if owner.only_mandatory is not None:
                owner.only_mandatory += 1
            writer.say(1, f"    - {mandatory.count} mandatory tag(s)")
            writer.changes -= mandatory.added
        if self.number and not count:
            return False
        self.relative_fixup.shift = len(self.entries) + 4
        self.relative_fixup.apply(self.entries)
        link = bytes(self._link_size())
        data = owner.data
        data += integer(count, 2, order) + self.entries + link
        values_start = len(data)
        if owner.next_pointer is not None:
            position = owner.next_pointer
            data[position : position + 4] = integer(self.start, 4, order)
            owner.fixup.add(position, owner.kind("NextIFD"))
        owner.next_pointer = values_start - len(link) if link else None
        data += self.values
        for inner in self._in_file_order(self.sub_directories):
            self._append(inner, len(self.entries) + 4)
        if fixup is not None:
            fixup.start = self.start + 2
            fixup.shift = values_start - fixup.start
            owner.fixup.include(fixup)
        for value_fixup in self.value_fixups:
            value_fixup.start += values_start
            owner.fixup.include(value_fixup)
        return True

    def _in_file_order(self, directories: list[SubDirectoryData]) -> list[SubDirectoryData]:
        """Return the directories as they follow each other in the file.

        That is the order of their tags, but Sony's programs do not open a raw file whose SubIFD
        comes before ExifIFD. Directories with images stay where they are.
        """
        if self.session.text("FileType") not in _SONY_RAW_TYPES:
            return directories
        return sorted(
            directories, key=lambda inner: inner.tag_id != _EXIF_IFD_TAG or bool(inner.blocks)
        )

    def _link_size(self) -> int:
        """Some cameras have more or less than one pointer after their maker notes."""
        if self.name == "MakerNotes" and self.directory.parent in {"ExifIFD", "IFD0"}:
            _, offsets = expected_offsets(self.session)
            if offsets and (offsets[0] == 0 or 4 < offsets[0] <= 32):
                return offsets[0]
        return 4

    def _append(self, inner: SubDirectoryData, values_offset: int) -> None:
        """Put a directory after the values, and set the pointer to it."""
        owner, data = self.owner, self.owner.data
        position = len(data)
        if inner.fixup is not None:
            inner.fixup.start += position
            owner.fixup.include(inner.fixup)
        blocks = 0
        for block in inner.blocks:
            if block.fixup is not None:
                block.fixup.start += position
                block.block_length = len(inner.data) + blocks
            blocks += block.size + block.padding
        data += inner.data
        offset = inner.offset + (values_offset if inner.is_in_values else 0) + self.start + 2
        if get_integer(data, offset, 4, self.writer.byte_order) != SubDirectoryData.PLACEHOLDER:
            # several directories whose offsets count from themselves, which no camera has
            self.writer.error(f"Internal error while rewriting {self.shown_name}")
            raise Abandoned
        data[offset : offset + 4] = integer(position, 4, self.writer.byte_order)
        owner.fixup.add(offset, owner.kind())
