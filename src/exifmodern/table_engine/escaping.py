"""Escape values for HTML, XML or C, as ExifTool's -E, -ex and -ec options do."""

from __future__ import annotations

lazy import re
lazy from collections.abc import Mapping
lazy from html.entities import codepoint2name, name2codepoint

lazy from exifmodern.perl_text import readable
lazy from exifmodern.table_engine.charsets import recode_text

_XML_NAMES = {'"': "quot", "&": "amp", "'": "#39", "<": "lt", ">": "gt"}
_XML_CODES = {"quot": 34, "amp": 38, "apos": 39, "lt": 60, "gt": 62}
_ENTITY = re.compile(r"&(#?\w+);", re.ASCII)
_C_NAMES = {"\n": r"\n", "\r": r"\r", "\t": r"\t", "\\": "\\\\"}


def escape_xml(text: str) -> str:
    """Source: ../exiftool/lib/Image/ExifTool/XMP.pm, sub EscapeXML."""
    return re.sub(r"[\"&'<>]", lambda match: f"&{_XML_NAMES[match[0]]};", text)


def escape_html(text: str, charset: str = "UTF8") -> str:
    """Escape text for HTML. Bytes that are no UTF-8 can be characters of another ``charset``.

    Source: ../exiftool/lib/Image/ExifTool/HTML.pm, sub EscapeHTML.
    """
    if charset != "UTF8":
        data = text.encode("utf-8", "surrogateescape").decode("latin-1")
        text = readable(recode_text(data, charset, "UTF8", "MM"))

    def character(match: re.Match[str]) -> str:
        number = ord(match[0])
        return f"&{codepoint2name.get(number, f'#x{number:x}')};"

    return re.sub(r"[^\x00-\x7f\udc80-\udcff]", character, escape_xml(text))


def unescape_xml(text: str) -> str:
    """Undo ``escape_xml`` for text that has a character for each byte."""
    return _unescaped(text, _XML_CODES, "UTF8")


def unescape_html(text: str, charset: str) -> str:
    """Undo ``escape_html`` for text in a character set, with a character for each byte."""
    return _unescaped(text, {"apos": 39, **name2codepoint}, charset)


def _unescaped(text: str, codes: Mapping[str, int], charset: str) -> str:
    """Source: ../exiftool/lib/Image/ExifTool/XMP.pm, subs UnescapeXML and UnescapeChar."""

    def character(match: re.Match[str]) -> str:
        name = match[1]
        code = codes.get(name)
        if code is None:
            if number := re.fullmatch(r"#x([0-9a-fA-F]+)", name):
                code = int(number[1], 16)
            elif number := re.fullmatch(r"#(\d+)", name):
                code = int(number[1])
            else:
                return match[0]
        found = chr(code).encode("utf-8", "surrogatepass").decode("latin-1")
        return recode_text(found, "UTF8", charset, "MM")

    return _ENTITY.sub(character, text)


def escape_c(text: str) -> str:
    """Escape what a terminal cannot show, for text output."""
    return re.sub(
        r"[\x00-\x1f\\\x7f]", lambda match: _C_NAMES.get(match[0], f"\\x{ord(match[0]):02x}"), text
    )
