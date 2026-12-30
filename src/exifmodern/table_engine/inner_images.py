"""Read the tags of an image that a movie has as the value of a tag.

Some cameras store the thumbnail as a complete JPEG image with metadata of its own. ExifTool reads
that as a document inside the file.
"""

from __future__ import annotations

lazy import re

lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ScalarReferenceValue,
)
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagInfo
lazy from exifmodern.table_engine.whole_files import read_inner_file

_HEADER_RE = re.compile(r"substr\(\$val, (0x[\da-f]+)\)")
_BASE_RE = re.compile(r"\{BASE\} \+= (0x[\da-f]+)")


def read_image_value(session: Session, info: TagInfo, value: str) -> ScalarReferenceValue | None:
    """Return the image in a value, after its tags were read.

    Source: the RawConv of ThumbnailImage in Canon.pm (CNDA) and Samsung.pm (sec), and that of
    PreviewImage in QuickTime.pm (SIGM). They call sub ExtractInfo and differ in the size of the
    header before the image, and in whether it has to be a JPEG image.
    """
    conversion = str(info.raw_conv)
    header, base = (_number(pattern, conversion) for pattern in (_HEADER_RE, _BASE_RE))
    image: str | None = value[header:]
    if image is not None and "ValidateImage(" in conversion:
        image = session.valid_image(image, info.name)
    if image is None:
        return None
    start, block = session.fields["BASE"], (session.exif_block, session.exif_position)
    order = session.byte_order
    session.fields["BASE"] = int(session.text("BASE") or 0) + base
    with session.new_document():
        read_inner_file(session, image.encode("latin-1"))
    session.fields["BASE"], session.byte_order = start, order
    session.exif_block, session.exif_position = block
    return ScalarReferenceValue(image)


def _number(pattern: re.Pattern[str], conversion: str) -> int:
    match = pattern.search(conversion)
    return int(match[1], 16) if match is not None else 0
