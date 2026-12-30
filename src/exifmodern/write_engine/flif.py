"""Write FLIF images. Source: lib/Image/ExifTool/FLIF.pm, sub WriteFLIF."""

from __future__ import annotations

lazy from typing import BinaryIO

lazy from exifmodern.table_engine.image_files import flif_header, flif_number, inflate_flif
lazy from exifmodern.table_engine.tables import TagInfo, tag_table
lazy from exifmodern.table_engine.values import FileData, Stream
lazy from exifmodern.write_engine.compression import deflate
lazy from exifmodern.write_engine.files import copy_data
lazy from exifmodern.write_engine.groups import CHUNK_EXIF_MAP, DirectoryMap
lazy from exifmodern.write_engine.rules import table_rule, write_rule
lazy from exifmodern.write_engine.writer import OldDirectory, Writer

_TABLE = "Image::ExifTool::FLIF::Main"
_MAP: DirectoryMap = {
    **CHUNK_EXIF_MAP,
    **dict.fromkeys(("EXIF", "XMP", "ICC_Profile"), "FLIF"),
    "IFD0": "EXIF",
}
_NEW_CHUNKS = ("eXif", "eXmp", "iCCP")
# the image begins with a number below this instead of the name of a chunk
_FIRST_LETTER = ord(" ")


def write_flif(writer: Writer, data: FileData, output: BinaryIO) -> bool:
    stream = Stream(data)
    if flif_header(stream) is None:
        return False
    output.write(data[0 : stream.position])
    writer.choose_directories(_MAP)
    done: set[str] = set()
    while True:
        name = stream.read(4)
        if len(name) < 4:
            writer.error("Unexpected EOF")
            return True
        if name[0] < _FIRST_LETTER:
            break
        tag, size = name.decode("latin-1"), flif_number(stream) or 0
        info = _edited(writer, tag)
        if info is not None:
            done.add(tag)
            content = stream.read(size)
            if len(content) < size:
                writer.error(f"Truncated FLIF {tag} chunk")
                return True
            if not _write_chunk(writer, info, content, output):
                return True
            stream.position = writer.place_after_directory(stream.position, len(data))
            continue
        output.write(name + _number(size))
        if copy_data(data, stream.position, size, output) < size:
            writer.error("Error writing output file")
            return True
        stream.position += size
    image = stream.position - len(name)
    for tag in _NEW_CHUNKS:
        info = _edited(writer, tag)
        if info is not None and writer.added.get(info.name) and tag not in done:
            _write_chunk(writer, info, b"", output)
    copy_data(data, image, len(data) - image, output)
    return True


def _edited(writer: Writer, tag: str) -> TagInfo | None:
    """Return the entry of a chunk if something changes in it."""
    for rule in table_rule(tag_table(_TABLE)).rules(tag):
        if rule.info.sub_directory is not None and rule.info.name in writer.edited:
            return rule.info
    return None


def _write_chunk(writer: Writer, info: TagInfo, content: bytes, output: BinaryIO) -> bool:
    """Write a chunk again, or a new one without content. Return ``False`` after an error."""
    details, data = info.sub_directory or {}, b""
    if content:
        inflated = inflate_flif(content)
        if inflated is None:
            writer.error(f"Error inflating FLIF {info.tag_id} chunk")
            return False
        data = inflated
    start = int(details.get("Start") or 0) if data else 0
    directory = OldDirectory(data, start, max(0, len(data) - start), name=info.name)
    directory.is_read_only = True
    table = tag_table(details["TagTable"])
    new = writer.write_directory(directory, table, write_rule(info).text("WriteProc"))
    if new == b"":
        return True
    if new is not None:
        header = details.get("Header", "").encode("latin-1")
        content = deflate(header + new, has_header=False)
    output.write(info.tag_id.encode("latin-1") + _number(len(content)) + content)
    return True


def _number(value: int) -> bytes:
    """Return a number with seven bits in each byte. Source: sub SetVarInt."""
    parts = [value & 0x7F]
    while value := value >> 7:
        parts.insert(0, value & 0x7F | 0x80)
    return bytes(parts)
