"""Choose the extension of a file that gets a binary value.

Source: ../exiftool/exiftool, sub SuggestedExtension.
"""

from __future__ import annotations

lazy import re

_FLAGS = re.DOTALL
# tried in this order; a pattern or the name of a tag may decide
_TYPES: tuple[tuple[str, re.Pattern[bytes] | None, str], ...] = (
    ("jpg", re.compile(rb"\xff\xd8\xff"), ""),
    (
        "jp2",
        re.compile(rb"\0\0\0\x0cjP(  |\x1a\x1a)\x0d\x0a\x87\x0a|\xff\x4f\xff\x51\0"),
        "",
    ),
    ("png", re.compile(rb"(\x89P|\x8aM|\x8bJ)NG\r\n\x1a\n"), ""),
    ("gif", re.compile(rb"GIF8[79]a"), ""),
    ("xmp", re.compile(rb"<\?xpacket"), "XMP"),
    ("xml", re.compile(rb"<\?xml"), "XML"),
    ("wav", re.compile(rb"RIFF....WAVE", _FLAGS), ""),
    ("exif", None, "EXIF"),
    ("icc", None, "ICC_Profile"),
    ("tiff", re.compile(rb"MM\0\x2a|II\x2a\0"), ""),
    ("mov", re.compile(rb".{4}ftypqt  ", _FLAGS), ""),
    ("3gp", re.compile(rb".{4}ftyp3gp", _FLAGS), ""),
    ("mp4", re.compile(rb".{4}ftypmp4", _FLAGS), ""),
    ("f4v", re.compile(rb".{4}ftypf4v", _FLAGS), ""),
    ("html", re.compile(rb"<(!DOCTYPE )?html", re.IGNORECASE), ""),
    ("rtf", re.compile(rb"[\n\r]*\{[\n\r]*\\rtf"), ""),
    ("txt", re.compile(rb"(?!.{0,4096}\0)", _FLAGS), ""),
    ("bmp", re.compile(rb"BM.{15}\0", _FLAGS), ""),
    ("vrd", re.compile(rb"CANON OPTIONAL DATA\0"), ""),
    ("dr4", re.compile(rb"IIII\x04\0\x04\0"), ""),
    ("pict", re.compile(rb"(.{10}|.{522})(\x11\x01|\x00\x11)", _FLAGS), ""),
    ("jxl", re.compile(rb"\xff\x0a|\0\0\0\x0cJXL \x0d\x0a......ftypjxl", _FLAGS), ""),
    ("c2pa", re.compile(rb".{4}jumb\0.{3}jumdc2pa", _FLAGS), ""),
    ("jumbf", None, "JUMBF"),
)


_AFTER_NAME = "exif"


def suggested_extension(data: bytes, tag_name: str, raw_name: str | None = None) -> str:
    """Return the extension for a value. ``raw_name`` is that of the raw file in a DNG image."""
    for extension, pattern, name in _TYPES:
        if extension == _AFTER_NAME and tag_name == "OriginalRawImage" and raw_name is not None:
            return raw_name.rpartition(".")[2].lower() or "raw"
        if tag_name == name or (pattern is not None and pattern.match(data)):
            return extension
    return "dat"
