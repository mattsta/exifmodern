"""Read Photoshop files, and the layers that they and TIFF files contain.

Source: ../exiftool/lib/Image/ExifTool/Photoshop.pm.
"""

from __future__ import annotations

lazy from collections import Counter
lazy from dataclasses import replace

lazy from exifmodern.table_engine.charsets import decode_text
lazy from exifmodern.table_engine.directories import (
    Directory,
    handle_tag,
    process_directory,
    sub_table,
)
lazy from exifmodern.table_engine.file_types import set_file_type
lazy from exifmodern.table_engine.metadata_blocks import process_photoshop
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagTable, tag_table
lazy from exifmodern.table_engine.trailers import read_trailers
lazy from exifmodern.table_engine.values import (
    ByteOrder,
    FileContent,
    FileData,
    Stream,
    get_integer,
)

_PREFIX = "Image::ExifTool::Photoshop::"
_FILE_TYPES = {b"8BPS\0\x01": "PSD", b"8BPS\0\x02": "PSB"}
# how a resource begins in either byte order, which goes for all that follows. The second name
# is for sizes of 8 bytes.
_SIGNATURES: dict[bytes, tuple[ByteOrder, bool]] = {
    b"8BIM": ("MM", False),
    b"8B64": ("MM", True),
    b"MIB8": ("II", False),
    b"46B8": ("II", True),
}
# resources whose size always takes 8 bytes in a PSB file
_LONG_RESOURCES = frozenset(
    [
        "LMsk",
        "Lr16",
        "Lr32",
        "Layr",
        "Mt16",
        "Mt32",
        "Mtrn",
        "Alph",
        "FMsk",
        "lnk2",
        "FEid",
        "FXid",
        "PxSD",
    ]
)
_DOCUMENT_HEADER_SIZE = 36
_DOCUMENT_HEADERS = {
    b"Adobe Photoshop Document Data Block\0": False,
    b"Adobe Photoshop Document Data V0002\0": True,
}


_MOST_NOTES_BYTES = 0x1000000
# the parts of a note: up to its rectangle, all numbers, and the header of its text
_NOTE_RECTANGLE, _NOTE_HEAD, _TEXT_HEAD = 12, 54, 12
_NOTE_KINDS = {"txtA": "Text", "sndA": "Sound"}


class _BadResource(Exception):
    """The header of a resource is damaged. The text is ExifTool's warning."""


def read_psd(session: Session, file: FileData, extension: str) -> bool:
    """Source: sub ProcessPSD."""
    header = file[0:30]
    file_type = _FILE_TYPES.get(header[:6])
    if len(header) < 30 or file_type is None:
        return False
    session.byte_order = "MM"
    set_file_type(session, extension, file_type)
    top = Directory(data=header, length=30, name="Photoshop")
    process_directory(session, top, tag_table(f"{_PREFIX}Header"))
    position = 30 + get_integer(header, 26, 4, "MM")
    size = file[position : position + 4]
    resources = file[position + 4 : position + 4 + int.from_bytes(size)]
    if len(size) < 4 or len(resources) < int.from_bytes(size):
        session.warn("File format error")
        return True
    # ExifTool gives no position here, and so shows offsets within this block
    blocks = Directory(data=resources, length=len(resources), name="Photoshop")
    process_photoshop(session, blocks, tag_table(f"{_PREFIX}Main"))
    stream = Stream(file, position + 4 + len(resources))
    if session.verbose is not None:
        session.verbose.enter()
    # what the extension tells counts: files of CS1 have no layers, and only PSB has long sizes
    shown_type = session.text("FileType")
    if shown_type in {"PSD", "PSB"} and _read_layers_and_mask(
        session, stream, is_large=shown_type == "PSB"
    ):
        compression = stream.read(2)
        if len(compression) == 2:
            directory = Directory(data=compression, length=2, data_position=stream.position - 2)
            process_directory(session, directory, tag_table(f"{_PREFIX}ImageData"))
    if session.verbose is not None:
        session.verbose.leave()
    read_trailers(session)
    return True


def _read_layers_and_mask(session: Session, stream: Stream, *, is_large: bool) -> bool:
    """Source: sub ProcessLayersAndMask. Leaves the stream after this section."""
    width = 8 if is_large else 4
    start = stream.position
    head = stream.read(width * 2 + 2)
    if len(head) < width * 2 + 2:
        return False
    total = int.from_bytes(head[:width])
    if not total:
        # what was read of a layer is the start of the picture
        stream.position = start + width
        return True
    length, count = int.from_bytes(head[width : width * 2]), head[width * 2 :]
    after_layers = stream.position - 2 + length
    if not length and count == b"\0\0":
        # layers of 16 bits come later, possibly after an empty resource
        head = stream.read(10)
        if len(head) < 10:
            return False
        name = head[2:]
        if name == b"8BIMMt16":
            name = stream.read(width + 8)[width:]
        if len(name) < 8:
            return False
        if name == b"8BIMLr16":
            sizes = stream.read(width + 2)
            if len(sizes) < width + 2:
                return False
            length = int.from_bytes(sizes[:width])
        else:
            stream.position = start + width * 2 + 2
    stream.position -= 2
    _read_layers(session, stream, length + 2, tag_table(f"{_PREFIX}Layers"), is_large=is_large)
    end = start + width + total
    _read_notes(session, stream, after_layers, end, is_large=is_large)
    stream.position = end
    return stream.position <= len(stream.data)


def _read_notes(session: Session, stream: Stream, start: int, end: int, *, is_large: bool) -> None:
    """Look for notes in the resources of the whole image, which follow the global layer mask."""
    stream.position = start
    mask_size = stream.read(4)
    if len(mask_size) < 4:
        return
    position = start + 4 + get_integer(mask_size, 0, 4, session.byte_order)
    while position + 12 <= end:
        stream.position = position
        try:
            tag, size = _read_resource_header(session, stream, position, end, is_large=is_large)
        except _BadResource as error:
            session.warn(str(error))
            return
        position = stream.position
        if tag == "Anno":
            data = stream.read(size) if size < _MOST_NOTES_BYTES else b""
            if size < _MOST_NOTES_BYTES and len(data) == size:
                notes = Directory(
                    data=data, length=size, data_position=position, name="Annotations",
                    may_repeat=True,
                )  # fmt: skip
                process_directory(session, notes, tag_table(f"{_PREFIX}Annotations"))
            return
        position += size + -size % 4


def process_annotations(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read the notes on an image. Source: sub ProcessAnnotations."""
    data, order = directory.data, session.byte_order
    version = tuple(get_integer(data, start, 2, order) for start in (0, 2))
    if len(data) < 8 or version != (2, 1):
        return False
    count = get_integer(data, 4, 4, order)
    if session.verbose is not None:
        session.verbose.directory("Annotations", count, len(data))
    handle_tag(session, table, "NoteCount", count)
    position = 8
    for _ in range(count):
        if position + _NOTE_HEAD > len(data):
            break
        size = get_integer(data, position, 4, order)
        if size < _NOTE_HEAD or position + size > len(data):
            break
        _read_note(session, table, data[position : position + size])
        position += size
    return True


def _read_note(session: Session, table: TagTable, note: bytes) -> None:
    order = session.byte_order
    charset = str(session.option("CharsetPhotoshop") or "Latin")
    kind = note[4:8].decode("latin-1")
    corners = [get_integer(note, _NOTE_RECTANGLE + 4 * index, 4, order) for index in range(4)]
    corners = [corner - 0x100000000 if corner & 0x80000000 else corner for corner in corners]
    # the author, the name and the date
    texts: list[bytes] = []
    position = _NOTE_HEAD
    for _ in range(3):
        size = note[position] if position < len(note) else 0
        text = note[position + 1 : position + 1 + size]
        texts.append(text if len(text) == size else b"")
        # each has an even length together with its size
        position += 1 + size + (size + 1) % 2
    handle_tag(session, table, "NoteTypes", _NOTE_KINDS.get(kind, kind))
    author = decode_text(texts[0].decode("latin-1"), charset, order)
    handle_tag(session, table, "NoteAuthors", author)
    handle_tag(session, table, "NoteDates", texts[2].decode("latin-1"))
    handle_tag(session, table, "NoteRectangles", " ".join(map(str, corners)))
    handle_tag(session, table, "NoteTexts", _note_text(note, position, charset, order))


def _note_text(note: bytes, position: int, charset: str, order: ByteOrder) -> str:
    start = position + _TEXT_HEAD
    if start > len(note) or note[position + 4 : position + 8] != b"txtC":
        return ""
    size = get_integer(note, position + 8, 4, order)
    text = note[start : start + size].decode("latin-1")
    if text.startswith("\xfe\xff"):
        text = decode_text(text[2:], "UTF16", "MM")
    else:
        text = decode_text(text, charset, order)
    return text.replace("\r", "\n")


def process_layers(session: Session, directory: Directory, table: TagTable) -> bool:
    stream = _stream_of(directory)
    is_large = session.text("IsPSB") == "1"
    return _read_layers(session, stream, directory.length, table, is_large=is_large)


def _stream_of(directory: Directory) -> Stream:
    """Return where to read a directory, which is in the file itself if its data is empty."""
    if directory.file is not None and not directory.data:
        return Stream(directory.file, directory.address)
    return Stream(directory.data, directory.start)


def _read_layers(
    session: Session, stream: Stream, length: int, table: TagTable, *, is_large: bool
) -> bool:
    """Source: sub ProcessLayers."""
    start = stream.position
    end = start + length
    head = stream.read(2)
    if length < 2 or len(head) < 2:
        return False
    layers = int.from_bytes(head, "little" if session.byte_order == "II" else "big", signed=True)
    # a negative number says that the first channel is transparency
    layers = abs(layers)
    verbose = session.verbose
    if verbose is not None:
        verbose.directory("Layers", layers, length)
    handle_tag(session, table, "_xcnt", layers, data=head, data_position=start)
    if verbose is not None:
        verbose.enter()
    counts: Counter[str] = Counter()
    position = stream.position
    for index in range(layers):
        if verbose is not None:
            verbose.say(f"{verbose.outer_indent}+ [Layer {index + 1} of {layers}]")
        following = _read_layer(
            session, stream, position, end, table, counts, index, is_large=is_large
        )
        if following is None:
            break
        position = following
    for tag in sorted(counts):
        for _missing in range(layers - counts[tag]):
            handle_tag(session, table, tag, _no_value(tag))
    if verbose is not None:
        verbose.leave()
    return True


def _no_value(tag: str) -> str | int:
    """The value of a layer that lacks a tag, so that all lists have the same length."""
    return 0 if tag == "lsct" else ""


def _read_layer(
    session: Session,
    stream: Stream,
    position: int,
    end: int,
    table: TagTable,
    counts: Counter[str],
    index: int,
    *,
    is_large: bool,
) -> int | None:
    """Read the layer at ``position`` and return where the next one should be.

    ExifTool goes on where it stopped to read, which is another place if a layer is damaged.
    """
    if position + 18 > end or len(head := stream.read(18)) < 18:
        return None
    handle_tag(session, table, "_xrct", data=head, size=16, data_position=position)
    channels = (10 if is_large else 6) * get_integer(head, 16, 2, session.byte_order)
    stream.position += channels
    position += 18 + channels
    if position + 20 > end or len(head := stream.read(20)) < 20:
        return None
    if head[:4] not in {b"8BIM", b"MIB8"}:
        return None
    for tag, start, size in (("_xbnd", 4, 4), ("_xopc", 8, 1), ("_xvis", 10, 1)):
        handle_tag(session, table, tag, data=head, start=start, size=size, data_position=position)
    following = position + 16 + get_integer(head, 12, 4, session.byte_order)
    # skip the layer mask and the blending ranges
    mask_size = get_integer(head, 16, 4, session.byte_order)
    stream.position += mask_size
    position += 20 + mask_size
    if position + 4 > end or len(ranges := stream.read(4)) < 4:
        return None
    ranges_size = get_integer(ranges, 0, 4, session.byte_order)
    stream.position += ranges_size
    position += 4 + ranges_size
    if position + 1 > end or not (name_size := stream.read(1)):
        return None
    size = name_size[0]
    if position + 1 + size > end or len(name := stream.read(size)) < size:
        return None
    handle_tag(session, table, "_xnam", data=name, size=size, data_position=position + 1)
    padding = -(size + 1) % 4
    stream.position += padding
    _read_layer_resources(
        session,
        stream,
        position + 1 + size + padding,
        following,
        table,
        counts,
        index,
        is_large=is_large,
    )
    return following


def _read_layer_resources(
    session: Session,
    stream: Stream,
    position: int,
    end: int,
    table: TagTable,
    counts: Counter[str],
    index: int,
    *,
    is_large: bool,
) -> None:
    while position + 12 <= end:
        start = stream.position
        try:
            tag, size = _read_resource_header(session, stream, position, end, is_large=is_large)
        except _BadResource as error:
            session.warn(str(error))
            return
        position += stream.position - start
        if position + size > end:
            return
        padding = -size % 4
        if table.tags(tag) or session.verbose is not None:
            data = stream.read(size)
            if len(data) < size:
                return
            for _missing in range(counts[tag], index):
                handle_tag(session, table, tag, _no_value(tag))
            handle_tag(session, table, tag, data=data, size=size, data_position=position)
            counts[tag] = max(counts[tag], index) + 1
            stream.position += padding
        else:
            stream.position += size + padding
        position += size + padding


def _read_resource_header(
    session: Session, stream: Stream, position: int, end: int, *, is_large: bool
) -> tuple[str, int]:
    """Return the tag and the size of the resource at ``position``.

    It also sets the byte order. Source: sub ReadResource.
    """
    head = stream.read(8)
    if len(head) < 8:
        raise _BadResource("Error reading resource")
    if (known := _SIGNATURES.get(head[:4])) is None:
        raise _BadResource("Bad resource type")
    session.byte_order, is_long = known
    name = head[4:] if session.byte_order == "MM" else head[7:3:-1]
    tag = name.decode("latin-1")
    is_long = is_long or (is_large and tag in _LONG_RESOURCES)
    if is_long and position + 16 > end:
        raise _BadResource("Short PSB resource")
    width = 8 if is_long else 4
    size = stream.read(width)
    if len(size) < width:
        raise _BadResource("Truncated PSB resource")
    return tag, get_integer(size, 0, width, session.byte_order)


def process_document_data(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read the layers of a TIFF file. Source: sub ProcessDocumentData."""
    verbose, info = session.verbose, directory.tag_info
    if verbose is not None:
        verbose.directory("Photoshop Document Data", size=directory.length)
    if directory.file is not None and info is not None and info.has("ReadFromRAF"):
        directory = replace(directory, data=b"")
    elif verbose is not None:
        verbose.dump(directory.data, directory.start, directory.length, position=directory.base)
    stream = _stream_of(directory)
    is_large = _DOCUMENT_HEADERS.get(stream.read(_DOCUMENT_HEADER_SIZE))
    if is_large is None:
        session.warn("Invalid Photoshop Document Data")
        return False
    session.fields["IsPSB"] = "1" if is_large else ""
    outer_order = session.byte_order
    end = stream.position - _DOCUMENT_HEADER_SIZE + directory.length
    while stream.position + 12 <= end:
        try:
            tag, size = _read_resource_header(
                session, stream, stream.position, end, is_large=is_large
            )
        except _BadResource as error:
            # ExifTool warns twice
            session.warn(str(error))
            session.warn(str(error))
            break
        position = stream.position
        if position + size > end:
            session.warn("Truncated photoshop resource")
            break
        info = next(iter(table.tags(tag)), None)
        if info is not None and info.sub_directory is not None:
            # a damaged layer may end after its resource
            inner = Directory(
                data=b"" if isinstance(stream.data, FileContent) else stream.data,
                start=position,
                length=size,
                name=info.name,
                file=stream.data,
                tag_info=info,
                may_repeat=True,
            )
            process_directory(session, inner, sub_table(info, table))
        elif info is not None or verbose is not None:
            handle_tag(
                session, table, tag, data=stream.read(size), size=size, data_position=position
            )
        stream.position = position + size + -size % 4
    session.byte_order = outer_order
    return True
