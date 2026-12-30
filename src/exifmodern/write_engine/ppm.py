"""Write the comment of PPM, PGM and PBM images. Source: ExifTool's PPM.pm."""

from __future__ import annotations

lazy import re
lazy from typing import BinaryIO

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.table_engine.values import FileData
lazy from exifmodern.write_engine.files import copy_data
lazy from exifmodern.write_engine.tag_names import extra_rule
lazy from exifmodern.write_engine.writer import Writer

# ExifTool reads this much more as long as the header does not end in what it has
_STEP = 1024
_START = re.compile(rb"P([1-6])\s+")
_COMMENT = re.compile(rb"# ?(.*[\n\r]+(?:#.*[\n\r]+)*)\s*")
_SIZES = re.compile(rb"(\S+)\s+(\S+)\s+")
_LARGEST = re.compile(rb"(\S+)\s")
_TYPES = ("PPM", "PBM", "PGM")
_SEAL = b"<seal seal="


@dataclass(frozen=True, slots=True)
class _Header:
    number: bytes
    # width, height and, unless there are only two colours, the largest value
    sizes: list[bytes]
    comment: bytes | None
    # where the image starts
    end: int


def write_ppm(writer: Writer, data: FileData, output: BinaryIO) -> bool:
    """Source: sub ProcessPPM."""
    header = _read_header(data)
    if header is None or not all(size.isdigit() for size in header.sizes):
        return False
    writer.set_file_type(kind=_TYPES[int(header.number) % 3])
    comment = _new_comment(writer, header.comment)
    output.write(b"P" + header.number + b"\n")
    if comment is not None:
        output.write(b"# " + comment.replace(b"\n", b"\n# ") + b"\n")
    width, height, *largest = header.sizes
    output.write(b"".join(line + b"\n" for line in (width + b" " + height, *largest)))
    copy_data(data, header.end, len(data) - header.end, output)
    return True


def _read_header(data: FileData) -> _Header | None:
    if not _START.match(data[0:_STEP]):
        return None
    known = 0
    while known < len(data):
        known += _STEP
        if header := _whole_header(data[0:known]):
            return header
    return None


def _whole_header(data: bytes) -> _Header | None:
    """Return the header, or ``None`` if it goes on after ``data``."""
    start = _START.match(data)
    if start is None:
        return None
    comments: list[bytes] = []
    sizes: list[bytes] = []
    position = start.end()
    has_largest = start[1] not in {b"1", b"4"}
    for pattern in (_SIZES, _LARGEST) if has_largest else (_SIZES,):
        if data[position : position + 1] == b"#":
            comment = _COMMENT.match(data, position)
            if comment is None or data[comment.end() : comment.end() + 1] == b"#":
                return None
            comments.append(comment[1])
            position = comment.end()
        found = pattern.match(data, position)
        if found is None:
            return None
        sizes += found.groups()
        position = found.end()
    text = re.sub(rb"^# ?", b"", b"".join(comments), flags=re.MULTILINE).rstrip(b"\r\n")
    return _Header(start[1], sizes, text if comments else None, position)


def _new_comment(writer: Writer, old: bytes | None) -> bytes | None:
    """Return the comment to write, or ``None`` for none."""
    rule = extra_rule("Comment")
    entry = writer.values.find(rule) if rule is not None else None
    new: bytes | None = None
    if writer.is_overwriting(entry, None if old is None else old.decode("latin-1")):
        new = writer.new_data(entry)
    elif not (old and old.startswith(_SEAL) and "SEAL" in writer.values.deleted_groups):
        return old
    if old is not None:
        writer.say_value("- Comment", old)
    if new is not None:
        writer.say_value("+ Comment", new)
    writer.changes += 1
    return new
