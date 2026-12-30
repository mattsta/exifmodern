"""Values that contain an image, and digests of blocks. Text has a character for each byte."""

from __future__ import annotations

lazy import math
lazy import re
lazy import struct

lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import (
    to_integer,
    to_number,
)
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.expressions import ExpressionContext
lazy from exifmodern.table_engine.file_types import candidate_types
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import Lookup
lazy from exifmodern.table_engine.whole_files import whole_file_reader

_TYPE_LENGTH = 1024


def _described(context: ExpressionContext, text: str) -> dict[str, str]:
    """Return the type and size of an image. Source: ExifTool.pm, sub ImageInfo."""
    data = text.encode("latin-1")
    for file_type in candidate_types(data[:_TYPE_LENGTH], ""):
        reader = whole_file_reader(file_type)
        if reader is None:
            continue
        session = Session("", "", file=data, options={"Charset": context.option("Charset")})
        session.try_type(file_type)
        if reader(session, data, ""):
            names = ("ImageWidth", "ImageHeight")
            sizes = {name: found.raw for name in names if (found := session.tags.get(name))}
            return {name: perl_string(value) for name, value in sizes.items()} | {
                "FileType": session.text("FileType")
            }
    return {}


def sony_preview(context: ExpressionContext, text: str, _lookup: Lookup | None) -> str | None:
    """Put a header with the size before an image. Source: Sony.pm, tag PreviewImage."""
    if text in {"", "0"}:
        return "none"
    image = _described(context, text)
    width, height = int(image.get("ImageWidth", 0)), int(image.get("ImageHeight", 0))
    if not width or not height:
        return None
    size = struct.pack(_with_order(context, "2I"), width, height)
    length = struct.pack(_with_order(context, "I"), len(text))
    return (length + size + bytes(8) + size + bytes(4)).decode("latin-1") + text


def _with_order(context: ExpressionContext, numbers: str) -> str:
    return ("<" if context.byte_order == "II" else ">") + numbers


def photoshop_thumbnail(
    context: ExpressionContext, text: str, _lookup: Lookup | None
) -> str | None:
    """Put a header with the size before an image. Source: Photoshop.pm, %thumbnailInfo."""
    image = _described(context, text)
    width, height = int(image.get("ImageWidth", 0)), int(image.get("ImageHeight", 0))
    if not width or not height or image["FileType"] != "JPEG":
        context.heard = "Not a valid JPEG image\n"
        return None
    row = (width * 24 + 31) // 32 * 4
    header = struct.pack(">6I2H", 1, width, height, row, row * height, len(text), 24, 1)
    return header.decode("latin-1") + text


def track_matrix(context: ExpressionContext, text: str, _lookup: Lookup | None) -> str | None:
    """Move a turned picture back into view. Source: QuickTime.pm, sub GetMatrixStructure."""
    numbers = text.split()
    if any(to_number(number) for number in numbers[6:8]):
        return text
    sizes = [to_integer(size) for size in context.text("ImageSizeLookahead").split()[12:14]]
    if len(sizes) < 2 or not all(sizes):
        return None
    # one of 16 bits with a fraction is taken for one of 32 bits
    width, height = (size >> 16 if size & 0xFFF00000 else size for size in sizes)
    x, y = (float(to_number(number)) for number in [*numbers, "0", "0"][:2])
    if not x and not y:
        return None
    angle = math.atan2(y, x) * 180 / 3.14159
    turn = int((angle + 360 if angle < 0 else angle) * 1000 + 0.5) / 1000
    if place := {90.0: (height, 0), 180.0: (width, height), 270.0: (0, width)}.get(turn):
        numbers[6:8] = map(str, place)
    return " ".join(numbers)


def iptc_digest(context: ExpressionContext, text: str, _lookup: Lookup | None) -> str | None:
    """Return the bytes of a digest, or "new" or "old". Source: Photoshop.pm, tag IPTCDigest."""
    if text.lower() in {"new", "old"}:
        return text.lower()
    if re.fullmatch(r"[0-9a-f]{32}\n?", text, re.IGNORECASE):
        return bytes.fromhex(text.strip()).decode("latin-1")
    context.heard = "Value must be 'new', 'old' or 32 hexadecimal digits\n"
    return None
