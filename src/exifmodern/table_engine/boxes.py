"""Read files made of boxes: JPEG 2000 and JPEG XL, and the JUMBF data in other files.

Source: ../exiftool/lib/Image/ExifTool/Jpeg2000.pm, subs ProcessJpeg2000Box, ProcessJUMB,
ProcessJUMD and ProcessBrotli.
"""

from __future__ import annotations

lazy import re
lazy from dataclasses import replace

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.perl_text import upper_first
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ScalarReferenceValue,
)
lazy from exifmodern.table_engine.directories import (
    Directory,
    handle_tag,
    process_directory,
    sub_table,
)
lazy from exifmodern.table_engine.jxl import (
    COMPRESSED_BOX,
    IMAGE_BOX,
    METADATA_BOXES,
    PARTIAL_IMAGE_BOX,
    MetadataBox,
    is_last_part,
    read_reconstructed,
    uncompressed,
)
lazy from exifmodern.table_engine.session import Choice, Session
lazy from exifmodern.table_engine.tables import TagInfo, TagTable, tag_name, tag_table
lazy from exifmodern.table_engine.tiff import process_tiff
lazy from exifmodern.table_engine.values import FileData, read_value
lazy from exifmodern.table_engine.xmp import process_xmp

_MAIN_TABLE = "Image::ExifTool::Jpeg2000::Main"
_IMAGE_BOXES = frozenset({"jp2c", "jxlp", "jxlc"})
# what a "brob" box may have in it, by its name in small letters
BROTLI_KINDS = {"exif": "Exif", "xml ": "xml ", "jumb": "jumb"}
_MAX_BOX = 0x10000000
_CONDITION_BYTES = 128


def read_boxes(session: Session, file: FileData, start: int = 12, name: str = "JP2") -> None:
    """Read the boxes of a whole file."""
    session.byte_order = "MM"
    directory = Directory(data=b"", start=start, length=len(file) - start, file=file, name=name)
    process_directory(session, directory, tag_table(_MAIN_TABLE))


class _BadBoxError(Exception):
    """The boxes are damaged, so the others are not read."""


def process_boxes(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: sub ProcessJpeg2000Box."""
    if directory.name == "JUMBF" and directory.file is None:
        # the signed claims of C2PA as they are, if someone asks for them
        session.add_block("JUMBF", directory.data[directory.start :][: directory.length])
    if session.verbose is not None:
        session.verbose.directory(directory.name)
    if directory.name == "JUMBF" and directory.file is None:
        block = directory.data[directory.start : directory.start + directory.length]
        session.add_block("JUMBF", block)
    problem = ""
    try:
        _read_all_boxes(session, directory, table)
    except _BadBoxError as error:
        problem = str(error) or "Truncated JPEG 2000 box"
    if session.reconstruction is not None:
        # no image came. ExifTool tells that at the end of the boxes in another one, too
        session.add_extra_tag("Error", "JXL structural problem? jbrd not processed")
        session.end_reconstruction()
    if problem:
        session.warn(problem)
    return True


def _read_all_boxes(session: Session, directory: Directory, table: TagTable) -> None:
    content: FileData = directory.data if directory.file is None else directory.file
    position, end = directory.start, directory.start + directory.length
    base = directory.base + directory.data_position
    is_file, verbose = directory.file is not None, session.verbose
    while position < end:
        header = content[position : position + 16]
        # inside another box, one without content is not read at the end
        if position + (8 if is_file else 9) > end or len(header) < 8:
            raise _BadBoxError
        size, tag = int.from_bytes(header[:4]), header[4:8].decode("latin-1")
        position += 8
        if size == 1:
            if len(header) < 16 or position + 8 > end:
                raise _BadBoxError
            if int.from_bytes(header[8:12]):
                raise _BadBoxError("Can't currently handle JPEG 2000 boxes > 4 GB")
            position += 8
            size = int.from_bytes(header[12:16]) - 16
        elif size == 0:
            if is_file:
                if verbose is not None:
                    place = f"offset 0x{position + base:04x} to end of file"
                    verbose.note(f"- Tag '{tag}' ({place})")
                if tag in _IMAGE_BOXES and session.wants_image_hash:
                    session.hash_image(content[position:end], tag)
                return
            size = end - position
        else:
            size -= 8
        if size < 0:
            raise _BadBoxError("Invalid JPEG 2000 box length")
        choice = session.choose(table, tag)
        is_read = choice is not Choice.NONE or verbose is not None
        if is_read and (size > _MAX_BOX or position + size > end):
            raise _BadBoxError
        if is_file and tag in _IMAGE_BOXES and session.wants_image_hash:
            session.hash_image(content[position : position + size], tag, size)
        if is_read:
            data = content[position : position + size]
            if is_file and ends_reconstruction(session, tag, data):
                read_reconstructed(session)
            if choice is Choice.NEEDS_VALUE:
                text = data[:_CONDITION_BYTES].decode("latin-1")
                choice = session.choose(table, tag, text)
            inside, start = (data, 0) if is_file else (directory.data, position)
            if not isinstance(choice, TagInfo):
                if verbose is not None:
                    verbose.tag(tag, None, table=table, data=data, position=position + base)
            elif not _read_box(session, table, choice, _Box(data, position + base, inside, start)):
                raise _BadBoxError("JPEG 2000 format error")
        position += size
    if position > end and not is_file:
        raise _BadBoxError


def ends_reconstruction(session: Session, tag: str, data: bytes) -> bool:
    """Whether the JPEG image that a JPEG XL file was made from is complete before a box."""
    return session.reconstruction is not None and (
        tag == IMAGE_BOX or (tag == PARTIAL_IMAGE_BOX and is_last_part(data))
    )


def compressed_kind(data: bytes) -> str:
    """Return which box is compressed in another one, if it has EXIF or XMP."""
    kind = BROTLI_KINDS.get(data[:4].decode("latin-1").lower(), "")
    return kind if kind in METADATA_BOXES else COMPRESSED_BOX


def warn_of_place(session: Session, kind: str) -> None:
    """Tell that EXIF or XMP comes after the image that a file was made from.

    Others may have written it there, beside that of the JPEG image.
    """
    name = METADATA_BOXES[kind]
    session.warn(f"Out-of-place {name} box may result in duplicate metadata")


def _is_deferred(session: Session, tag: str, data: bytes) -> bool:
    """Keep EXIF and XMP that belong into a JPEG image, which is read as a whole later."""
    kind = compressed_kind(data) if tag == COMPRESSED_BOX else tag
    if session.is_reconstructed and kind in METADATA_BOXES:
        warn_of_place(session, kind)
    if session.reconstruction is None or kind not in METADATA_BOXES:
        return False
    session.reconstruction.boxes[kind] = MetadataBox(tag, data)
    if session.verbose is not None:
        session.verbose.note("  (deferred processing)", above=2)
    return True


@dataclass(frozen=True, slots=True)
class _Box:
    """A box in a file, or in ``holder``, which are all data that are in memory."""

    data: bytes
    # in the file
    position: int
    holder: bytes
    # in the holder
    start: int


def _read_box(
    session: Session,
    table: TagTable,
    info: TagInfo,
    box: _Box,
) -> bool:
    label = session.text("JUMBFLabel")
    if label and (info.sub_directory is None or info.has("BlockExtract")):
        # it is no longer protected, so that -j -b has it
        kept = {name: item for name, item in info.properties.items() if name != "Protected"}
        name = tag_name(label + info.text("JUMBF_Suffix"))
        info = replace(info, name=name, properties=kept)
    if session.verbose is not None:
        session.verbose.tag(info.tag_id, info, table=table, data=box.data, position=box.position)
    data, details = box.data, info.sub_directory
    if details is None:
        if name := info.text("Format"):
            value, rational = read_value(data, 0, name, None, len(data), session.byte_order)
            if value is not None:
                session.found(info, value, rational=rational)
        return True
    if _is_deferred(session, info.tag_id, data):
        return True
    start = 0
    if "Start" in details:
        content = ScalarReferenceValue(data.decode("latin-1"))
        start = session.number(details["Start"], {"$valuePtr": 0, "$dataPt": content}) or 0
        start = start if start <= len(data) else 0
    directory = Directory(
        data=box.holder,
        start=box.start + start,
        length=len(data) - start,
        data_position=-box.start - start,
        base=box.position + start,
        name=(details.get("DirName") or info.name).removeprefix("UUID-"),
        tag_name=info.name,
        tag_info=info,
        parent="JP2",
    )
    if info.name == "UUID-EXIF_bad":
        session.warn("Reading non-standard UUID-EXIF_bad box")
    inner = sub_table(info, table)
    order = session.byte_order
    success = process_directory(session, directory, inner, details.get("ProcessProc", ""))
    session.byte_order = order
    if not success and inner.name != table.name:
        session.warn(f"Error processing {info.name} box")
        return True
    return success


def process_jumb(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read a JUMBF box, whose tags belong to a document of their own."""
    group0, levels = session.group0, session.box_levels
    if levels:
        levels[-1] += 1
    else:
        levels.append(int(session.next_document()))
        session.group0 = "JUMBF"
    outer = session.fields.get("DOC_NUM")
    session.fields["DOC_NUM"] = "-".join(map(str, levels))
    levels.append(0)
    process_boxes(session, directory, table)
    session.fields.pop("DOC_NUM", None)
    session.fields.pop("JUMBFLabel", None)
    levels.pop()
    if len(levels) < 2:
        levels.clear()
        session.group0 = group0
        if outer:
            session.fields["DOC_NUM"] = outer
    return True


def process_jumd(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read the description of a JUMBF box, which names the tags in it."""
    data = directory.data[directory.start : directory.start + directory.length]
    if session.verbose is not None:
        session.verbose.directory("JUMD", 0, len(data))
    session.fields.pop("JUMBFLabel", None)
    if len(data) < 17:
        session.warn("Truncated JUMD directory")
        return False
    handle_tag(session, table, "type", data[:16].decode("latin-1"))
    flags, position = data[16], 17
    handle_tag(session, table, "toggles", flags)
    if flags & 2:
        # ExifTool also looks behind this directory
        end = directory.data.find(b"\0", directory.start + position) - directory.start
        if end < 0:
            session.warn("Missing JUMD label terminator")
            return False
        label = directory.data[directory.start :][position : end + 1].decode("latin-1")
        handle_tag(session, table, "label", label)
        position = end + 1
        session.fields["JUMBFLabel"] = _label_name(label)
    for flag, tag, size, kind in ((4, "id", 4, "ID"), (8, "sig", 32, "signature")):
        if flags & flag:
            if position + size > len(data):
                session.warn(f"Missing JUMD {kind}")
                return False
            value = data[position : position + size]
            shown = int.from_bytes(value) if tag == "id" else value.decode("latin-1")
            handle_tag(session, table, tag, shown)
            position += size
    left = len(data) - position
    if left >= 8:
        private = Directory(
            data=directory.data,
            start=directory.start + position,
            length=left,
            name="JUMDPrivate",
            may_repeat=True,
        )
        process_directory(session, private, tag_table(_MAIN_TABLE))
    elif left:
        session.warn(f"Extra data in JUMD box {left} bytes)", 1)
    return True


def _label_name(label: str) -> str:
    name = re.sub(r"[^-\w]([a-z])", lambda match: match[1].upper(), label, flags=re.ASCII)
    name = re.sub(r"[^-\w]", "", name, flags=re.ASCII).replace("__", "_", 1)
    name = upper_first(name).replace("C2pa", "C2PA", 1)
    return name if len(name) > 1 else f"Tag{name}"


def process_brotli(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read metadata in a box that is compressed. Source: sub ProcessBrotli."""
    data = directory.data[directory.start : directory.start + directory.length]
    if len(data) <= 4:
        return False
    if session.verbose is not None:
        session.verbose.directory(f"Uncompressed Brotli '{data[:4].decode('latin-1')}'")
    kind = data[:4].decode("latin-1")
    if (standard := BROTLI_KINDS.get(kind.lower())) is None:
        session.warn("Unknown Brotli box type", 1)
        return True
    if kind != standard:
        session.warn(f"Incorrect case for Brotli '{kind}' data (should be '{standard}')")
    content = uncompressed(data[4:], session.warn)
    if content is None:
        return False
    if session.verbose is not None:
        session.verbose.dump(content, prefix="  ")
    # what is inside has no positions in the file
    inner = Directory(data=content, length=len(content))
    match standard:
        case "xml ":
            inner.name = "XMP"
            process_xmp(session, inner, table)
        case "Exif":
            inner.name, inner.start = "EXIF", exif_start(content)
            inner.length -= inner.start
            if inner.length < 0:
                session.warn("Corrupted Brotli 'Exif' data")
            else:
                process_tiff(session, inner, table)
        case "jumb":
            process_jumb(session, inner, table)
    return True


def exif_start(content: bytes) -> int:
    """Return where the TIFF structure starts in an "Exif" box, whose first number tells that."""
    return 4 + (int.from_bytes(content[:4]) if len(content) > 4 else 0)
