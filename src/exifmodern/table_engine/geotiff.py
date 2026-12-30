"""Turn the three GeoTIFF blocks of a TIFF file into tags.

Source: ../exiftool/lib/Image/ExifTool/GeoTiff.pm, sub ProcessGeoTiff.
"""

from __future__ import annotations

lazy import re

lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ScalarReferenceValue,
)
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.directories import handle_tag
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagInfo, tag_table
lazy from exifmodern.table_engine.values import FORMAT_SIZES, get_integer, read_value

_BLOCKS = ("GeoTiffDirectory", "GeoTiffDoubleParams", "GeoTiffAsciiParams")
# where a value is: (format, block)
_LOCATIONS = {
    0: ("int16u", 0),
    0x87AF: ("int16u", 0),
    0x87B0: ("double", 1),
    0x87B1: ("string", 2),
}


def read_geotiff(session: Session) -> None:
    if "GeoTiffDirectory" not in session.tags:
        return
    blocks = [_block(session, name) for name in _BLOCKS]
    order, directory = session.byte_order, blocks[0]
    for name in _BLOCKS:
        if not (session.has_option("RequestAll") or session.is_requested(name)):
            session.tags.pop(name, None)
    version, revision, minor, count = (get_integer(directory, i, 2, order) for i in (0, 2, 4, 6))
    if len(directory) < 8 or len(directory) < 8 * (count + 1):
        session.warn("Bad GeoTIFF directory")
        return
    table = tag_table("Image::ExifTool::GeoTiff::Main")
    verbose = session.verbose
    if verbose is not None:
        verbose.enter()
        verbose.directory("GeoTiff", count)
    version_tag = session.choose(table, "1")
    if isinstance(version_tag, TagInfo):
        session.found(version_tag, f"{version}.{revision}.{minor}")
    for entry in range(8, 8 * (count + 1), 8):
        tag_id, location, length, offset = (
            get_integer(directory, entry + part, 2, order) for part in (0, 2, 4, 6)
        )
        info = session.choose(table, str(tag_id))
        if not isinstance(info, TagInfo):
            continue
        if location not in _LOCATIONS:
            session.warn(f"Unknown GeoTiff location ({location}) for {info.name}")
            continue
        name, block = _LOCATIONS[location]
        if not location:
            # the value is in place of the offset
            length, offset = 1, (entry + 6) // 2
        data, size = blocks[block], FORMAT_SIZES[name]
        if len(data) < size * (offset + length):
            session.warn(f"Missing {name} data for {info.name}")
            continue
        start = offset * size
        value, _ = read_value(data, start, name, length, len(data) - start, order)
        if name == "string" and isinstance(value, str):
            value = re.sub(r"[\0|]\Z", "", value)
        handle_tag(
            session,
            table,
            str(tag_id),
            value,
            info=info,
            data=data,
            start=start,
            size=length * size,
            format_name=name,
            count=length,
            index=entry // 8 - 1,
        )
    if verbose is not None:
        verbose.leave()


def _block(session: Session, name: str) -> bytes:
    tag = session.tags.get(name)
    if tag is None:
        return b""
    value, _printed = session.value_and_print(tag)
    if isinstance(value, ScalarReferenceValue):
        value = value.value
    return perl_string(value).encode("latin-1")
