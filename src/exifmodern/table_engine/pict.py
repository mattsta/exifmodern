"""Read the drawing commands of PICT files, for verbose output or if unknown tags are wanted.

Source: ../exiftool/lib/Image/ExifTool/PICT.pm.
"""

from __future__ import annotations

lazy import re
lazy from collections.abc import Callable

lazy from exifmodern.safe_expression.vm import ScalarReferenceValue, perl_string
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagInfo, tag_table
lazy from exifmodern.table_engine.values import FORMAT_SIZES, FileData, RawValue, read_value

type _Value = RawValue | bytes | _Values | list[_Values]
type _Values = dict[str, _Value]
type _Count = Callable[[_Values], int]
# the name of a field, its format, and how many of these there are, if not one
type _Field = tuple[str, str] | tuple[str, str, int | _Count]

_END_OF_PICTURE = 0xFF
_RESERVED = (
    *((first, first + 2) for first in (0x17, 0x35, 0x3D, 0x45, 0x4D, 0x55, 0x5D, 0x65, 0x6D)),
    *((first, first + 2) for first in (0x75, 0x7D, 0x85, 0x8D)),
    *((0x24, 0x27), (0x92, 0x97), (0xA2, 0xAF), (0xB0, 0xCF), (0xD0, 0xFE), (0x100, 0x1FF)),
    *((0x300, 0xBFE), (0xC01, 0x7EFF), (0x7F00, 0x7FFF), (0x8000, 0x80FF), (0x8100, 0x81FF)),
    (0x8201, 0xFFFF),
)
_ROW_BYTES = 0x3FFF
_PIXELS = "pixels"


def _number(values: _Values, name: str) -> int:
    value = values.get(name)
    return value if isinstance(value, int) else 0


def _count(name: str, more: int = 0) -> _Count:
    return lambda values: _number(values, name) + more


def _is_set(name: str) -> _Count:
    return lambda values: int(_number(values, name) != 0)


def _size_inside(values: _Values, name: str) -> int:
    inner = values.get(name)
    return _number(inner, "size") if isinstance(inner, dict) else 0


def _image_size(values: _Values) -> int:
    used = 68 + _number(values, "maskSize") + _size_inside(values, "imageDescr")
    return _number(values, "size") - used - _size_inside(values, "matteDescr")


_BITS: tuple[_Field, ...] = (("srcRect", "Rect"), ("dstRect", "Rect"), ("mode", "int16u"))
_PACKED: tuple[_Field, ...] = (
    ("dataSize", "int16u"),
    ("bitData", "binary", _count("dataSize")),
)
_REGION: _Field = ("maskRgn", "Rgn")
_PIXEL_DATA: _Field = ("pixData", _PIXELS)
_PIXEL_MAP: tuple[_Field, ...] = (("pixMap", "PixMap"), ("colorTable", "ColorTable"))
_DIRECT: tuple[_Field, ...] = (("baseAddr", "int32u"), ("pixMap", "PixMap"))
_STRUCTURES: dict[str, tuple[_Field, ...]] = {
    "Arc": (("rect", "Rect"), ("startAng", "int16s"), ("arcAng", "int16s")),
    "BitMap": (("rowBytes", "int16u"), ("bounds", "Rect")),
    "BitsRect1": (("bitMap", "BitMap"), *_BITS, *_PACKED),
    "BitsRect2": (*_PIXEL_MAP, *_BITS, _PIXEL_DATA),
    "BitsRgn1": (("bitMap", "BitMap"), *_BITS, _REGION, *_PACKED),
    "BitsRgn2": (*_PIXEL_MAP, *_BITS, _REGION, _PIXEL_DATA),
    "ColorSpec": (("value", "int16u"), ("rgb", "RGBColor")),
    "ColorTable": (
        ("ctSeed", "int32u"),
        ("ctFlags", "int16u"),
        ("ctSize", "int16u"),
        ("ctTable", "ColorSpec", _count("ctSize", 1)),
    ),
    "CompressedQuickTime": (
        ("size", "int32u"),
        ("version", "int16u"),
        ("matrix", "int32u", 9),
        ("matteSize", "int32u"),
        ("matteRect", "Rect"),
        ("mode", "int16u"),
        ("srcRect", "Rect"),
        ("accuracy", "int32u"),
        ("maskSize", "int32u"),
        ("matteDescr", "Int32uData", _is_set("matteSize")),
        ("matteData", "int8u", _count("matteSize")),
        ("maskRgn", "int8u", _count("maskSize")),
        ("imageDescr", "ImageDescription"),
        ("imageData", "binary", _image_size),
    ),
    "DirectBitsRect": (*_DIRECT, *_BITS, _PIXEL_DATA),
    "DirectBitsRgn": (*_DIRECT, *_BITS, _REGION, _PIXEL_DATA),
    "FontName": (
        ("size", "int16u"),
        ("oldFontID", "int16u"),
        ("nameLen", "int8u"),
        ("fontName", "string", _count("nameLen")),
        (
            "padding",
            "binary",
            lambda values: _number(values, "size") - _number(values, "nameLen") - 3,
        ),
    ),
    "ImageDescription": (
        ("size", "int32u"),
        ("cType", "string", 4),
        ("res1", "int32u"),
        ("res2", "int16u"),
        ("dataRefIndex", "int16u"),
        ("version", "int16u"),
        ("revision", "int16u"),
        ("vendor", "string", 4),
        ("temporalQuality", "int32u"),
        ("quality", "int32u"),
        ("width", "int16u"),
        ("height", "int16u"),
        ("hRes", "fixed32u"),
        ("vRes", "fixed32u"),
        ("dataSize", "int32u"),
        ("frameCount", "int16u"),
        ("nameLen", "int8u"),
        ("compressor", "string", 31),
        ("depth", "int16u"),
        ("clutID", "int16u"),
        ("clutData", "binary", _count("size", -86)),
    ),
    "Int8uText": (("val", "int8u"), ("count", "int8u"), ("text", "string", _count("count"))),
    "Int8u2Text": (("val", "int8u", 2), ("count", "int8u"), ("text", "string", _count("count"))),
    "Int16Data": (("size", "int16u"), ("data", "int8u", _count("size"))),
    "Int32uData": (("size", "int32u"), ("data", "int8u", _count("size"))),
    "LongComment": (("kind", "int16u"), ("size", "int16u"), ("data", "binary", _count("size"))),
    "PixMap": (
        ("rowBytes", "int16u"),
        ("bounds", "Rect"),
        ("pmVersion", "int16u"),
        ("packType", "int16u"),
        ("packSize", "int32u"),
        ("hRes", "fixed32s"),
        ("vRes", "fixed32s"),
        ("pixelType", "int16u"),
        ("pixelSize", "int16u"),
        ("cmpCount", "int16u"),
        ("cmpSize", "int16u"),
        ("planeBytes", "int32u"),
        ("pmTable", "int32u"),
        ("pmReserved", "int32u"),
    ),
    "PixPat": (
        ("patType", "int16u"),
        ("pat1Data", "int8u", 8),
        ("RGB", "RGBColor", lambda values: int(_number(values, "patType") == 2)),
        ("nonDithered", "PixPatNonDithered", lambda values: int(_number(values, "patType") != 2)),
    ),
    "PixPatNonDithered": (*_PIXEL_MAP, _PIXEL_DATA),
    "Point": (("v", "int16s"), ("h", "int16s")),
    "PointText": (("txLoc", "Point"), ("count", "int8u"), ("text", "string", _count("count"))),
    "Polygon": (
        ("polySize", "int16u"),
        ("polyBBox", "Rect"),
        ("polyPoints", "int16u", lambda values: (_number(values, "polySize") - 10) // 2),
    ),
    "Rect": (("topLeft", "Point"), ("botRight", "Point")),
    "RGBColor": (("red", "int16u"), ("green", "int16u"), ("blue", "int16u")),
    "Rgn": (("rgnSize", "int16u"), ("rgnBBox", "Rect"), ("data", "int8u", _count("rgnSize", -10))),
    "ShortLine": (("pnLoc", "Point"), ("dh", "int8s"), ("dv", "int8s")),
}


def read_commands(
    session: Session, file: FileData, position: int, version: int, *, is_extended: bool
) -> None:
    """Read the commands from ``position`` on. Source: the end of sub ProcessPICT."""
    verbose, reader = session.verbose, _CommandReader(session, file, position, version)
    if verbose is None:
        problem = reader.read()
    else:
        verbose.say(f"PICT version {version}{' extended' if is_extended else ''}")
        problem = reader.read()
    if problem:
        session.warn(problem)
    if not reader.is_at_end:
        session.warn("End of picture not found")


class _CommandReader:
    def __init__(self, session: Session, file: FileData, position: int, version: int) -> None:
        self._session = session
        self._file = file
        self._position = position
        self._version = version
        self.is_at_end = False

    def read(self) -> str:
        """Read all commands. Return what is wrong, or an empty text."""
        session, width = self._session, self._version
        while True:
            if width == 2:
                # these commands start at even positions
                self._position += self._position & 1
            data = self._take(width)
            if data is None:
                return ""
            code = int.from_bytes(data)
            info = self._entry(code)
            if info is None:
                return ""
            if code == _END_OF_PICTURE:
                self._say("End of picture")
                self.is_at_end = True
                return ""
            name = info.text("Format")
            if not name:
                return f"Missing format for {info.name}"
            if name.endswith("#"):
                name = f"{name[:-1]}{self._version}"
            match = re.fullmatch(r"(.+)\[(\d+)\]", name)
            name, count = (match[1], int(match[2])) if match else (name, 1)
            start = f"Tag 0x{code:0{2 * self._version}x}, "
            value = self._read_value(start + info.name, name, count, depth=0)
            if value is None:
                return f"Error reading {info.name} information"
            if info.name == "CompressedQuickTime" and isinstance(value, dict):
                description, image = value.get("imageDescr"), value.get("imageData")
                is_jpeg = (
                    isinstance(description, dict)
                    and description.get("compressor") == "Photo - JPEG"
                )
                if is_jpeg and isinstance(image, bytes):
                    preview = session.valid_image(image.decode("latin-1"), "PreviewImage")
                    if preview is not None:
                        session.add_extra_tag("PreviewImage", ScalarReferenceValue(preview))

    def _entry(self, code: int) -> TagInfo | None:
        table = tag_table("Image::ExifTool::PICT::Main")
        if not table.tags(str(code)):
            # only the first of several reserved codes is in the table
            first = next((pair[0] for pair in _RESERVED if pair[0] <= code <= pair[1]), None)
            if first is None:
                return None
            code = first
        choice = self._session.choose(table, str(code))
        return choice if isinstance(choice, TagInfo) else None

    def _take(self, size: int) -> bytes | None:
        data = self._file[self._position : self._position + size] if size >= 0 else b""
        if len(data) != size:
            return None
        self._position += size
        return data

    def _say(self, text: str) -> None:
        if self._session.verbose is not None:
            self._session.verbose.say(text)

    def _show_binary(self, start: str, data: bytes) -> None:
        verbose = self._session.verbose
        if verbose is not None:
            verbose.say(f"{start} = <binary data>")
            indent, verbose.indent = verbose.indent, ""
            verbose.dump(data, limits=(96, None))
            verbose.indent = indent

    def _read_value(self, start: str, name: str, count: int, depth: int) -> _Value | None:
        """Read a value of any format. ``start`` begins its line. Source: sub ReadPictValue."""
        shown = name if count == 1 else f"{name}[{count}]"
        size = 0 if name == "null" or not count else FORMAT_SIZES.get(name)
        if size is None:
            self._say(f"{start} ({shown}):")
            return self._read_structures(name, count, depth)
        if not size:
            self._say(f"{start} ({shown})")
            return ""
        data = self._take(size * count)
        if data is None:
            if not depth and self._session.verbose is not None:
                # ExifTool has begun the line already
                self._session.verbose.begin(start[: start.index(", ") + 2])
            return None
        if name == "binary":
            self._show_binary(f"{start} ({shown})", data)
            return data
        value, _rational = read_value(data, 0, name, count, len(data), "MM")
        self._say(f"{start} ({shown}) = {perl_string(value)}")
        return value

    def _read_structures(self, name: str, count: int, depth: int) -> _Value | None:
        fields = _STRUCTURES.get(name)
        if fields is None:
            return None
        indent, found = "  " * (depth + 1), list[_Values]()
        for _structure in range(count):
            values: _Values = {}
            for field, kind, *counts in fields:
                if kind == _PIXELS:
                    pixels = self._read_pixels(values)
                    if pixels is not None:
                        self._show_binary(f"{indent}{field} (binary[{len(pixels)}])", pixels)
                    value: _Value | None = pixels
                else:
                    wanted = counts[0] if counts else 1
                    number = wanted if isinstance(wanted, int) else wanted(values)
                    value = self._read_value(indent + field, kind, number, depth + 1)
                if value is None:
                    return None
                values[field] = value
            found.append(values)
        return found[0] if count == 1 else found

    def _read_pixels(self, values: _Values) -> bytes | None:
        """Source: sub GetPixData."""
        pixel_map = values.get("pixMap")
        if not isinstance(pixel_map, dict):
            return None
        kind, row_size = _number(pixel_map, "packType"), _number(pixel_map, "rowBytes") & _ROW_BYTES
        height = _edge(pixel_map, "botRight") - _edge(pixel_map, "topLeft")
        if kind == 1 or row_size < 8:
            return self._take(row_size * height)
        if kind == 2:
            # without a byte that is not used
            return self._take(int(row_size * height * 3 / 4 + 0.5))
        rows = []
        for _row in range(height):
            head = self._take(2 if row_size > 250 else 1)
            row = None if head is None else self._take(int.from_bytes(head))
            if head is None or row is None:
                return None
            rows += [head, row]
        return b"".join(rows)


def _edge(pixel_map: _Values, corner: str) -> int:
    bounds = pixel_map.get("bounds")
    point = bounds.get(corner) if isinstance(bounds, dict) else None
    return _number(point, "v") if isinstance(point, dict) else 0
