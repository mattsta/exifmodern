"""Read the XMP in InDesign files. Source: ../exiftool/lib/Image/ExifTool/InDesign.pm."""

from __future__ import annotations

lazy import re

lazy from exifmodern.table_engine.directories import Directory, process_directory
lazy from exifmodern.table_engine.file_types import set_file_type
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import tag_table
lazy from exifmodern.table_engine.values import ByteOrder, FileData, Stream, get_integer

PAGE = 4096
MASTER_PAGE = bytes.fromhex("0606edf5d81d46e5bd31efe7fe74b71d")
OBJECT_HEADER = bytes.fromhex("de39397951884b6c8e63eef8aee0dd38")
OBJECT_TRAILER = bytes.fromhex("fdcedb70f7864b4fa4d3c728b3417106")
XMP_START = re.compile(
    rb"....<\?xpacket begin=(['\"])\xef\xbb\xbf\1 id=(['\"])W5M0MpCehiHzreSzNTczkc9d\2", re.DOTALL
)
MAX_XMP = 300 * 1024 * 1024


class IndesignError(ValueError):
    """The file is damaged. The message is ExifTool's."""


# of an object, for verbose output
_MAX_SHOWN = 1024000


def read_indesign(session: Session, file: FileData, extension: str) -> bool:
    """Source: sub ProcessIND."""
    head = file[0:24]
    if len(head) < 24 or not head.startswith(MASTER_PAGE):
        return False
    set_file_type(session, extension, "INDD" if head[16:] == b"DOCUMENT" else "IND")
    session.byte_order = "II"
    try:
        stream = Stream(file)
        stream.position, order = first_object(file)
        while _read_object(session, stream, order):
            pass
    except IndesignError as error:
        session.warn(str(error))
    return True


def first_object(file: FileData) -> tuple[int, ByteOrder]:
    """Return where the objects start, and the byte order of their sizes."""
    first, second = file[0:PAGE], file[PAGE : 2 * PAGE]
    if len(second) < PAGE:
        raise IndesignError("Unexpected end of file")
    if not second.startswith(MASTER_PAGE):
        raise IndesignError("Second master page is invalid")
    # the page that was written last has the higher number
    is_second = get_integer(second, 264, 8, "II") > get_integer(first, 264, 8, "II")
    newest = second if is_second else first
    if newest[24] not in {1, 2}:
        raise IndesignError("Invalid stream byte order")
    pages = get_integer(newest, 280, 4, "II")
    if pages < 2:
        raise IndesignError("Invalid page count")
    return pages * PAGE, "II" if newest[24] == 1 else "MM"


def _read_object(session: Session, stream: Stream, order: ByteOrder) -> bool:
    header = stream.read(32)
    if not header:
        return False
    if len(header) < 32 or not header.startswith(OBJECT_HEADER):
        rest = header + stream.read(8192)
        if not header.strip(b"\0"):
            return False
        if len(rest) > 8190 or len(rest.rstrip(b"\0")) > PAGE - 1:
            raise IndesignError("Corrupt file or unsupported InDesign version")
        session.warn("Non-null padding at end of file", 1)
        return False
    size = get_integer(header, 24, 4, "II")
    end = stream.position + size
    if session.verbose is not None:
        place = f"offset 0x{stream.position:x} ({size} bytes)"
        session.verbose.say(f"Contiguous object at {place}:")
        shown = stream.data[stream.position : stream.position + min(size, _MAX_SHOWN)]
        session.verbose.dump(shown, position=stream.position)
    if size > 56:
        start = stream.read(56)
        if len(start) < 56:
            raise IndesignError("Unexpected end of file")
        if XMP_START.match(start):
            stream.position -= 52
            xmp_size = get_integer(start, 0, 4, order)
            if not _read_xmp(session, stream, size - 4, xmp_size):
                return False
    stream.position = end
    trailer = stream.read(32)
    if len(trailer) < 32:
        raise IndesignError("Unexpected end of file")
    if not trailer.startswith(OBJECT_TRAILER):
        raise IndesignError("Invalid object trailer")
    return True


def _read_xmp(session: Session, stream: Stream, size: int, xmp_size: int) -> bool:
    """Read XMP. Return whether to go on after it."""
    if size > MAX_XMP:
        message = f"Insanely large XMP ({size / 1024 / 1024:.0f} MiB)"
        if session.has_option("IgnoreMinorErrors"):
            session.warn(message)
        else:
            session.warn(f"{message}. Ignored.", 1)
            return False
    data = stream.read(size)
    if len(data) < size:
        raise IndesignError("Error reading XMP stream")
    directory = Directory(data=data, length=min(size, xmp_size), name="XMP", parent="IND")
    process_directory(session, directory, tag_table("Image::ExifTool::XMP::Main"))
    if xmp_size > size:
        raise IndesignError(f"Truncated XMP stream (missing {xmp_size - size} bytes)")
    return True
