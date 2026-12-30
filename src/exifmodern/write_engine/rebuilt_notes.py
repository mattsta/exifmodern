"""Put maker notes together as one block, to copy them to another file.

Values that they lead to may be anywhere in the file, so the directory is written again, next to
all its values. Source: lib/Image/ExifTool/WriteExif.pl, sub RebuildMakerNotes.
"""

from __future__ import annotations

lazy import re

lazy from exifmodern.table_engine.directories import Directory
lazy from exifmodern.table_engine.fixups import Fixup
lazy from exifmodern.table_engine.maker_notes import locate_ifd
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagInfo, TagTable
lazy from exifmodern.write_engine.new_values import NewValues
lazy from exifmodern.write_engine.old_ifd import LOAD_PREVIEW
lazy from exifmodern.write_engine.phase_one import write_phase_one
lazy from exifmodern.write_engine.rules import write_rule
lazy from exifmodern.write_engine.writer import OldDirectory, Writer

_BINARY_DATA = "Image::ExifTool::ProcessBinaryData"
_EXIF_READER = "Image::ExifTool::Exif::ProcessExif"
_PHASE_ONE = "Image::ExifTool::PhaseOne::Main"
_JPEG_START = b"\xff\xd8\xff"
_DNG_HEADER = re.compile(rb"(PENTAX |SAMSUNG)\0")
# these have other maker notes in JPEG images than in DNG files
_PENTAX_MODELS = re.compile(r"\b(K(-[57mrx]|(10|20|100|110|200)D|2000)|GX(10|20))\b")
# what ExifTool loads to find the tag PreviewImage for writing. EXIFTOOL_MODULES_FILE of
# ExifToolFixes.pm names a file to which it writes them
_LOADED_MODULES = frozenset(
    {
        *("APP12", "Canon", "Casio", "FotoStation", "GPS", "HP", "MIE", "Minolta", "Nikon"),
        *("NikonCustom", "Olympus", "Panasonic", "Pentax", "QuickTime", "Ricoh", "Samsung"),
        *("Sigma", "Sony", "XMP"),
    }
)
_COPIED_OPTIONS = ("IgnoreMinorErrors", "FixBase")

# the data, and what to change in them at another place if the offsets are not relative
type RebuiltNotes = tuple[bytes, Fixup | None]


def is_rebuilt(info: TagInfo) -> bool:
    """Whether maker notes have offsets that ExifTool can follow."""
    return not info.has("NotIFD") or _is_phase_one(info)


def _is_phase_one(info: TagInfo) -> bool:
    return (info.sub_directory or {}).get("TagTable") == _PHASE_ONE


def rebuild_maker_notes(
    session: Session, directory: Directory, table: TagTable
) -> RebuiltNotes | None:
    """Return maker notes as a block, or ``None`` if they cannot be understood."""
    info = directory.tag_info
    assert info is not None
    old = directory.data[directory.start : directory.start + directory.length]
    if _is_phase_one(info):
        # ExifTool takes another object for all others, whose errors are lost
        writer = Writer(session, NewValues(), drops_tags=True, holds_preview=True)
        phase_one = write_phase_one(writer, _copy(directory), table)
        for message in writer.errors:
            session.add_extra_tag("Error", message)
        return None if phase_one is None else (phase_one, None)
    reader = (info.sub_directory or {}).get("ProcessProc") or table.text("PROCESS_PROC")
    reader = reader or _EXIF_READER
    is_preview = write_rule(info).has("PossiblePreview") and old.startswith(_JPEG_START)
    if (
        (reader != _EXIF_READER and "Text" in info.name)
        or reader == _BINARY_DATA
        or (is_preview and len(old) > 6)
    ):
        return old, None
    order = session.byte_order
    try:
        return _rebuild(session, directory, table)
    finally:
        session.byte_order = order


def _rebuild(session: Session, directory: Directory, table: TagTable) -> RebuiltNotes | None:
    inner = _copy(directory)
    if not locate_ifd(session, inner):
        return None
    header_size = inner.start - directory.start
    fixup = inner.fixup = Fixup()
    values = NewValues({name: session.option(name) for name in _COPIED_OPTIONS})
    # a preview is not copied
    values.set("PreviewImage", "")
    # their Composite tags change the order of all others
    session.modules |= _LOADED_MODULES
    writer = _new_writer(session, values)
    new = writer.write_directory(inner, table)
    if not new:
        return None if new is None else (new, None)
    data = bytearray(new)
    if (preview := writer.preview) is not None:
        fixup.set_pointers(data, "PreviewImage", len(data))
        data += LOAD_PREVIEW if preview.data is None else preview.data
    is_absolute = not inner.relative
    header = directory.data[directory.start : directory.start + header_size]
    if directory.parent == "IFD0" and _DNG_HEADER.match(header):
        if _PENTAX_MODELS.search(session.text("Model")):
            header = _DNG_HEADER.sub(b"AOC\0", header, count=1)
            is_absolute = True
    if header:
        data[:0] = header
        fixup.start += len(header)
    position = directory.data_position + directory.start
    fixup.shift += position + directory.base - inner.base + inner.fixed_by
    fixup.apply(data)
    if not inner.relative:
        # from now on, all offsets count from the start of the maker notes
        fixup.shift -= position
    return bytes(data), fixup if is_absolute else None


def _copy(directory: Directory) -> OldDirectory:
    return OldDirectory(
        directory.data,
        directory.start,
        directory.length,
        data_position=directory.data_position,
        base=directory.base,
        name=directory.name,
        tag_name=directory.tag_name,
        name_in_table=directory.tag_name,
        parent=directory.parent,
        file=directory.file,
        tag_info=directory.tag_info,
        fix_base=directory.fix_base,
        fix_offsets=directory.fix_offsets,
        entry_based=directory.entry_based,
        has_address=True,
    )


def _new_writer(session: Session, values: NewValues) -> Writer:
    """Return a writer that knows what the reader found out about the camera."""
    other = Session(session.file_type, session.tiff_type, options=values.session.options)
    known = {name: value for name, value in session.fields.items() if not name.isupper()}
    other.fields |= known
    for name in ("FILE_TYPE", "TIFF_TYPE"):
        other.fields[name] = session.fields[name]
    other.byte_order = session.byte_order
    # large values are left out, and the place of a preview is noted
    return Writer(other, values, drops_tags=True, holds_preview=True)
