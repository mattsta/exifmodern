"""Convert text between character sets, as ExifTool's Decode does.

Source: ../exiftool/lib/Image/ExifTool/Charset.pm. Text is a Perl byte string, with one
character for each byte, both before and after. The result is UTF-8.
"""

from __future__ import annotations

lazy from collections.abc import Callable, Mapping
lazy from contextvars import ContextVar
lazy from functools import cache

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.table_engine.tables import CodePoints, character_set

# sets of 2 or 4 bytes for each character; the first ones are Unicode
_WIDE = {"UCS2": 2, "Unicode": 2, "UTF16": 2, "UCS4": 4}
_WIDE_WITH_LOOKUP = frozenset({"JIS", "Symbol"})
# sets where some codes below 0x80 are not ASCII
_WITHOUT_ASCII = frozenset({"MacJapanese", "PDFDoc", "ShiftJIS"})


# other names of the character sets. Source: ../exiftool/lib/Image/ExifTool.pm, %charsetName
_ALIASES = {
    "cp65001": "UTF8",
    "utf-8": "UTF8",
    "cp1252": "Latin",
    "latin1": "Latin",
    "cp1250": "Latin2",
    "cp1251": "Cyrillic",
    "russian": "Cyrillic",
    "cp1253": "Greek",
    "cp1254": "Turkish",
    "cp1255": "Hebrew",
    "cp1256": "Arabic",
    "cp1257": "Baltic",
    "cp1258": "Vietnam",
    "cp874": "Thai",
    "cp437": "DOSLatinUS",
    "cp850": "DOSLatin1",
    "cp866": "DOSCyrillic",
    "cp10000": "MacRoman",
    "mac": "MacRoman",
    "roman": "MacRoman",
    "cp10029": "MacLatin2",
    "cp10007": "MacCyrillic",
    "cp10006": "MacGreek",
    "cp10081": "MacTurkish",
    "cp10010": "MacRomanian",
    "cp10079": "MacIceland",
    "cp10082": "MacCroatian",
}
_NAMES = frozenset(
    {
        "UTF8",
        "Latin",
        "Latin2",
        "Cyrillic",
        "Greek",
        "Turkish",
        "Hebrew",
        "Arabic",
        "Baltic",
        "Vietnam",
        "Thai",
        "DOSLatinUS",
        "DOSLatin1",
        "DOSCyrillic",
        "MacRoman",
        "MacLatin2",
        "MacCyrillic",
        "MacGreek",
        "MacTurkish",
        "MacRomanian",
        "MacIceland",
        "MacCroatian",
    }
)


def character_set_name(name: str) -> str | None:
    """Return ExifTool's name of a character set that a user asks for, if it has one."""
    key = name.lower()
    return _ALIASES.get(key) or next((known for known in _NAMES if known.lower() == key), None)


@dataclass(slots=True)
class _Output:
    """The character set that text is converted to."""

    charset: str = "UTF8"
    warn: Callable[[str], bool] | None = None
    # whether there was text that is not UTF-8, which is told only once
    has_bad_text: bool = False


# set while a file is read, for all that is read from it
_OUTPUT: ContextVar[_Output | None] = ContextVar("exifmodern_output_charset", default=None)


def set_output_charset(charset: str, warn: Callable[[str], bool]) -> None:
    """Convert text to a character set from now on. ``warn`` gets one warning at most."""
    _OUTPUT.set(None if charset == "UTF8" else _Output(charset, warn))


def decode_text(text: str, charset: str, byte_order: str, *, guess_order: bool = False) -> str:
    """Return ``text`` in the character set for output, which is UTF-8 unless one was set.

    Raises LookupError for an unsupported character set. ``guess_order`` tells that 16-bit
    text may have the other byte order.
    """
    output = _OUTPUT.get()
    if not text or charset == (output.charset if output else "UTF8"):
        return text
    if charset in {"UTF8", "ASCII"}:
        if output is None or text.isascii():
            return text
        known = _utf8_characters(text.encode("latin-1", "replace"), output)
        return _encoded(known.partition("\0")[0], output)
    characters = _characters(text, charset, byte_order, guess_order=guess_order)
    if characters is None:
        return text
    characters = characters.partition("\0")[0]
    if output is not None:
        return _encoded(characters, output)
    return characters.encode("utf-8", "surrogatepass").decode("latin-1")


def _utf8_characters(data: bytes, output: _Output) -> str:
    """Return the characters of a text, up to the first bytes that are none."""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as error:
        if output.warn is not None and not output.has_bad_text:
            output.has_bad_text = True
            output.warn("Malformed UTF-8 character(s)")
        return data[: error.start].decode("utf-8")


def _characters(text: str, charset: str, byte_order: str, *, guess_order: bool) -> str | None:
    """Return the characters of a text, or ``None`` if its bytes are they."""
    data = text.encode("latin-1", "replace")
    if width := _WIDE.get(charset):
        if guess_order and width == 2 and _is_swapped(data, byte_order):
            byte_order = "MM" if byte_order == "II" else "II"
        return _decode_wide(data, width, byte_order)
    if max(data) < 0x80 and charset not in _WITHOUT_ASCII | _WIDE_WITH_LOOKUP:
        return None
    lookup = character_set(charset)
    if lookup is None:
        raise LookupError(charset)
    if charset in _WIDE_WITH_LOOKUP:
        if guess_order and is_in_other_order(text, byte_order, charset):
            byte_order = "MM" if byte_order == "II" else "II"
        return _translated(_decode_wide(data, 2, byte_order), lookup)
    return _decode_bytes(data, lookup)


def recode_text(
    text: str,
    source: str,
    target: str,
    byte_order: str,
    warn: Callable[[str], bool] | None = None,
) -> str:
    """Return text in another character set, for a file. ``byte_order`` is that of the file.

    Raises LookupError for an unsupported character set. Source: subs Decode and Recompose.
    """
    if not text or source == target or (text.isascii() and target not in _WIDE):
        return text
    if source in {"UTF8", "ASCII"}:
        characters = _decode_utf8(text.encode("latin-1"), warn)
    else:
        characters = _characters(text, source, byte_order, guess_order=False) or text
    if target not in _WIDE:
        # ExifTool ends other text at the first null
        characters = characters.partition("\0")[0]
    if target in {"UCS2", "Unicode"}:
        # these have no pairs for characters that do not fit, so they lose their upper bits
        characters = "".join(chr(ord(character) & 0xFFFF) for character in characters)
    if width := _WIDE.get(target):
        codec = f"utf-{width * 8}-{'le' if byte_order == 'II' else 'be'}"
        return characters.encode(codec, "surrogatepass").decode("latin-1")
    characters = characters.partition("\0")[0]
    if target == "UTF8":
        return characters.encode("utf-8", "surrogatepass").decode("latin-1")
    if character_set(target) is None:
        raise LookupError(target)
    return _encoded(characters, _Output(target, warn))


def utf8_text(text: str) -> str:
    """Return text in the character set for output as UTF-8. Source: ExifTool.pm, sub Encode."""
    output = _OUTPUT.get()
    lookup = None if output is None or text.isascii() else character_set(output.charset)
    if lookup is None:
        return text
    characters = _decode_bytes(text.encode("latin-1", "replace"), lookup)
    return characters.encode("utf-8", "surrogatepass").decode("latin-1")


def _decode_utf8(data: bytes, warn: Callable[[str], bool] | None) -> str:
    """Return the characters of UTF-8. As in Perl, what is no character becomes a zero."""
    parts: list[str] = []
    while True:
        try:
            parts.append(data.decode("utf-8", "surrogatepass"))
            break
        except UnicodeDecodeError as error:
            parts += [data[: error.start].decode("utf-8", "surrogatepass"), "\0"]
            data = data[error.end :]
    if len(parts) > 1 and warn is not None:
        warn("Malformed UTF-8 character(s)")
    return "".join(parts)


@cache
def _codes(charset: str) -> dict[str, int]:
    """Return the codes of the characters outside ASCII in a set of single bytes."""
    lookup = character_set(charset) or {}
    codes = {chr(code): code for code in range(0x80, 0x100) if code not in lookup}
    codes |= {points: code for code, points in lookup.items() if isinstance(points, str)}
    return codes


def encoded_text(text: str, charset: str) -> str:
    """Return text whose bytes in UTF-8, with surrogates for others, are those in ``charset``."""
    if charset == "UTF8" or text.isascii():
        return text
    data = _encoded(text, _Output(charset)).encode("latin-1")
    return data.decode("utf-8", "surrogateescape")


def _encoded(characters: str, output: _Output) -> str:
    """Source: sub Recompose."""
    codes = _codes(output.charset)
    result = []
    for character in characters:
        code = ord(character) if character < "\x80" else codes.get(character)
        if code is None and output.warn is not None:
            output.warn(f"Some character(s) could not be encoded in {output.charset}")
            output.warn = None
        result.append("?" if code is None else chr(code))
    return "".join(result)


def is_in_other_order(text: str, byte_order: str, charset: str = "") -> bool:
    """Whether 16-bit text seems to have the other byte order."""
    data = text.encode("latin-1", "replace")
    lookup = character_set(charset) if charset else None
    if lookup is None:
        return _is_swapped(data, byte_order)
    if data.startswith((b"\xfe\xff", b"\xff\xfe")):
        return False
    # the order in which the set has more of the codes
    wrong, wrong_in_other = (
        sum(ord(character) not in lookup for character in _decode_wide(data, 2, order))
        for order in (byte_order, "MM" if byte_order == "II" else "II")
    )
    return wrong_in_other < wrong


def _is_swapped(data: bytes, byte_order: str) -> bool:
    """Text uses fewer different high bytes than low ones. Source: sub Decompose."""
    if data.startswith((b"\xfe\xff", b"\xff\xfe")):
        return False
    first, second = data[: len(data) & ~1 : 2], data[1::2]
    high, low = (second, first) if byte_order == "II" else (first, second)
    if len(set(high)) != len(set(low)):
        return len(set(high)) > len(set(low))
    return low.count(0) > high.count(0)


def _translated(text: str, lookup: Mapping[int, CodePoints]) -> str:
    points = (lookup.get(ord(character), character) for character in text)
    return "".join(item for item in points if isinstance(item, str))


def _decode_bytes(data: bytes, lookup: Mapping[int, CodePoints]) -> str:
    """Decode characters of one or two bytes. Source: sub Decompose."""
    characters, position = [], 0
    while position < len(data):
        # a code without an entry stands for itself
        points = lookup.get(data[position]) or chr(data[position])
        position += 1
        if isinstance(points, dict):
            second = points.get(data[position]) if position < len(data) else None
            # an invalid second byte is read again
            position += second is not None
            points = second if isinstance(second, str) else "?"
        characters.append(points)
    return "".join(characters)


def _decode_wide(data: bytes, width: int, byte_order: str) -> str:
    big, little = (b"\xfe\xff", b"\xff\xfe") if width == 2 else (b"\0\0\xfe\xff", b"\xff\xfe\0\0")
    is_little = byte_order == "II"
    if data.startswith((big, little)):
        is_little = data.startswith(little)
        data = data[width:]
    data = data[: len(data) - len(data) % width]
    codec = f"utf-{width * 8}-{'le' if is_little else 'be'}"
    return data.decode(codec, "surrogatepass" if width == 2 else "replace")
