"""Make Canon maker notes from the values of a CRW file, to copy them to other files.

Source: ../exiftool/lib/Image/ExifTool/WriteCanonRaw.pl, subs BuildMakerNotes and SaveMakerNotes.
"""

from __future__ import annotations

lazy from dataclasses import field

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.exif_directory import FORMAT_NUMBERS
lazy from exifmodern.table_engine.fixups import Fixup, PointerKind
lazy from exifmodern.table_engine.numbers import integer
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagInfo, tag_table
lazy from exifmodern.table_engine.values import FORMAT_SIZES

_EXIF_TABLE = "Image::ExifTool::Exif::Main"
_MAKER_NOTES, _ORIENTATION = "37500", "274"
# the tags in maker notes for those in a CRW file
_NOTE_TAGS = {
    0x080B: 0x07,
    0x0810: 0x09,
    0x0815: 0x06,
    0x1028: 0x03,
    0x1029: 0x02,
    0x102A: 0x04,
    0x102D: 0x01,
    0x1033: 0x0F,
    0x1038: 0x12,
    0x1039: 0x13,
    0x1093: 0x93,
    0x10A8: 0xA8,
    0x10A9: 0xA9,
    0x10AA: 0xAA,
    0x10AE: 0xAE,
    0x10B4: 0xB4,
    0x10B5: 0xB5,
    0x10C0: 0xC0,
    0x10C1: 0xC1,
    0x180B: 0x0C,
    0x1817: 0x08,
    0x1834: 0x10,
    0x183B: 0x15,
}
_ORIENTATIONS = {"0": "1", "90": "6", "180": "3", "270": "8"}


@dataclass(slots=True)
class CanonRawNotes:
    """Maker notes that are being put together."""

    session: Session
    _entries: dict[int, bytes] = field(default_factory=dict)
    _with_offset: set[int] = field(default_factory=set)
    # the values follow the directory and its link to another one, which is not there
    _values: bytearray = field(default_factory=lambda: bytearray(4))

    def add(
        self, tag_id: int, info: TagInfo | None, format_name: str, count: int, value: bytes
    ) -> None:
        """Add a value of the CRW file, if maker notes have it. ``count`` may be 0."""
        note_tag = _NOTE_TAGS.get(tag_id)
        if note_tag is None or not format_name:
            return
        if info is not None and info.name == "UserComment":
            # it has the same ID as another tag, and is in EXIF anyway
            return
        size = FORMAT_SIZES[format_name]
        count = count or len(value) // size
        if len(value) < count * size:
            return
        value, order = value[: count * size], self.session.byte_order
        place = value.ljust(4, b"\0")
        if len(value) > 4:
            place = integer(len(self._values), 4, order)
            self._values += value + bytes(len(value) & 1)
            self._with_offset.add(note_tag)
        head = integer(note_tag, 2, order) + integer(FORMAT_NUMBERS[format_name], 2, order)
        self._entries[note_tag] = head + integer(count, 4, order) + place

    def store(self) -> None:
        """Store the maker notes, and the orientation, which other files have in EXIF."""
        if not self._entries:
            return
        session, order = self.session, self.session.byte_order
        data = bytearray(integer(len(self._entries), 2, order))
        fixup = Fixup()
        for tag_id, entry in sorted(self._entries.items()):
            data += entry
            if tag_id in self._with_offset:
                fixup.add(len(data) - 4, PointerKind(order))
        fixup.shift = len(data)
        session.fields["MAKER_NOTE_BYTE_ORDER"] = order
        text = (data + self._values).decode("latin-1")
        table = tag_table(_EXIF_TABLE)
        info = session.choose(table, _MAKER_NOTES, text)
        if isinstance(info, TagInfo) and (key := session.found(info, text)) is not None:
            session.tags[key].fixup = fixup
        rotation = session.find_tag("Rotation")
        if rotation is None:
            return
        angle = perl_string(session.value_and_print(rotation)[0])
        if (orientation := _ORIENTATIONS.get(angle)) is not None:
            session.found(table.tags(_ORIENTATION)[0], orientation)
