"""Read the information in Rich Text Format documents.

Source: ../exiftool/lib/Image/ExifTool/RTF.pm.
"""

from __future__ import annotations

lazy import re

lazy from exifmodern.table_engine.charsets import decode_text
lazy from exifmodern.table_engine.directories import handle_tag, new_tag
lazy from exifmodern.table_engine.flashpix import CODE_PAGES
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagTable, package_hash, tag_name, tag_table
lazy from exifmodern.table_engine.values import FileData

_PREFIX = "Image::ExifTool::RTF::"
_START = re.compile(rb"[\n\r]*\{[\n\r]*\\rtf[^a-zA-Z]")
_ENCODINGS = {"ansi": "Latin", "mac": "MacRoman", "pc": "DOSLatinUS", "pca": "DOSLatin1"}
_INFORMATION = re.compile(r"[^\\]\{[\n\r]*\\info([^a-zA-Z])")
_USER_PROPERTIES = re.compile(r"[^\\]\{[\n\r]*\\\*[\n\r]*\\userprops([^a-zA-Z])")
_GROUP = re.compile(r"\{[\n\r]*(?:\\\*[\n\r]*)?\\([a-zA-Z]+)([^a-zA-Z])")
_BRACKET = re.compile(r"(\\*)([{}])")
_DATE_PARTS = ("yr", "mo", "dy", "hr", "min", "sec")
_COMMAND = re.compile(r"([a-zA-Z]+)(-?\d+)? ?", re.ASCII)
_SKIPPED = re.compile(r"[^\\]|\\([a-zA-Z]+)(-?\d+)? ?|\\'.{2}|\\.", re.ASCII)
_MAX_SIZE = 0x8000000
# ExifTool reads so much at a time, and looks again at the end of what it had
_BLOCK, _OVERLAP = 65536, 16


def read_rtf(session: Session, file: FileData) -> bool:
    """Source: sub ProcessRTF."""
    start = file[0:64]
    if not _START.match(start):
        return False
    charset = _charset(session, start.decode("latin-1"))
    text = file[0 : min(len(file), _MAX_SIZE)].decode("latin-1")
    table = tag_table(f"{_PREFIX}Main")
    for group in _information_groups(session, text):
        _read_information(session, table, group, charset)
    if match := _USER_PROPERTIES.search(text):
        content = _group_content(text, match.end() - (match[1] != " "))
        if content is None:
            session.warn("Unterminated user properties")
        else:
            _read_user_properties(session, content, charset)
    return True


def _information_groups(session: Session, text: str) -> list[str]:
    """Return the groups with information. ExifTool takes the first one in each block of a file."""
    found, position = list[str](), 0
    while position < len(text):
        # the start of a group can be in the block before
        start = max(0, position - _OVERLAP)
        position += _BLOCK
        match = _INFORMATION.search(text, start, position)
        if match is None:
            continue
        first = match.end() - (match[1] != " ")
        content = _group_content(text, first)
        if content is None:
            session.warn("Unterminated information group")
            break
        found.append(content)
        # the group can be longer than its block
        while position <= first + len(content):
            position += _BLOCK
    return found


def _read_information(session: Session, table: TagTable, content: str, charset: str) -> None:
    for tag, value in _groups(content):
        entries = table.tags(tag)
        if entries and entries[0].text("Format") == "date":
            shown = _date(value)
        else:
            shown = _unescaped(session, value, charset)
        if not entries:
            new_tag(table, tag, tag_name(tag))
        handle_tag(session, table, tag, shown)


def _charset(session: Session, start: str) -> str:
    if page := re.search(r"\\ansicpg(\d*)", start, re.ASCII):
        charset, name = CODE_PAGES.get(int(page[1] or 0)), f"cp{page[1]}"
    elif encoding := re.search(r"\\(ansi|mac|pc|pca)[^a-zA-Z]", start):
        charset, name = _ENCODINGS[encoding[1]], encoding[1]
    else:
        session.warn("Unspecified RTF encoding. Will assume Latin")
        return "Latin"
    if charset is None:
        session.warn(f"Unsupported RTF encoding {name}. Will assume Latin.")
    return charset or "Latin"


def _group_content(text: str, position: int) -> str | None:
    """Return the text up to the bracket that closes a group. Source: sub ReadToNested."""
    depth, start = 1, position
    while match := _BRACKET.search(text, position):
        position = match.end()
        if len(match[1]) & 1:
            continue
        depth += 1 if match[2] == "{" else -1
        if not depth:
            return text[start : position - 1]
    return None


def _groups(text: str) -> list[tuple[str, str]]:
    result, position = [], 0
    while match := _GROUP.search(text, position):
        start = match.end() - (match[2] != " ")
        content = _group_content(text, start)
        if content is None:
            break
        result.append((match[1], content))
        position = start + len(content) + 1
    return result


def _date(text: str) -> str:
    parts = dict.fromkeys(_DATE_PARTS, 0)
    for match in re.finditer(r"\\([a-z]+)(\d+)", text, re.ASCII):
        if match[1] in parts:
            parts[match[1]] = int(match[2])
    year, month, day, hour, minute, second = parts.values()
    return f"{year:04d}:{month:02d}:{day:02d} {hour:02d}:{minute:02d}:{second:02d}"


def _read_user_properties(session: Session, text: str, charset: str) -> None:
    table, tag = tag_table(f"{_PREFIX}UserProps"), ""
    for kind, content in _groups(text):
        value = _unescaped(session, content, charset)
        if kind == "propname":
            tag = value
        elif kind == "staticval" and tag:
            tag = re.sub(r"\s(.)", lambda match: match[1].upper(), tag, flags=re.ASCII)
            tag = re.sub(r"[^-\w]", "", tag, flags=re.ASCII)
            if not tag:
                continue
            if not table.tags(tag):
                new_tag(table, tag, tag_name(tag))
            handle_tag(session, table, tag, value)


def _beyond_unicode(number: int) -> str:
    """Return the bytes that Perl's extended UTF-8 has for numbers which are no characters."""
    count = 3 if number < 1 << 21 else 4 if number < 1 << 26 else 5
    if number >= 1 << 31:
        return "?"
    lead = (0xFFF00 >> (count + 1)) & 0xFF | number >> 6 * count
    rest = (0x80 | number >> 6 * index & 0x3F for index in reversed(range(count)))
    return bytes((lead, *rest)).decode("latin-1")


def _character(number: int) -> str:
    if number > 0x10FFFF:
        return _beyond_unicode(number)
    text = chr(number).encode("utf-8", "surrogatepass").decode("latin-1")
    return decode_text(text, "UTF8", "MM")


def _unescaped(session: Session, text: str, charset: str) -> str:
    """Source: sub UnescapeRTF."""
    if "\\" not in text:
        return re.sub(r"[\n\r]", "", text)
    text = re.sub(
        r"\\(?:([a-zA-Z]+(?:-?\d+)?)[\n\r]|(.))",
        lambda match: f"\\{match[1]} " if match[1] else f"\\{match[2]}",
        text,
        flags=re.DOTALL | re.ASCII,
    )
    text = re.sub(r"(\\[\n\r])|(\\.)", lambda match: match[2] or "\\par ", text, flags=re.DOTALL)
    text = re.sub(r"[\n\r]", "", text)
    symbols = package_hash("Image::ExifTool::RTF::rtfEntity")
    result: list[str] = []
    position, skip = 0, 1
    while True:
        found = text.find("\\", position)
        if found < 0:
            result.append(text[position:])
            break
        result.append(text[position:found])
        position = found + 1
        if position >= len(text):
            break
        if command := _COMMAND.match(text, position):
            position = command.end()
            name, number = command[1], int(command[2] or 0)
            if name == "uc":
                skip = number
            elif name == "u" and number < 0:
                session.warn("Invalid Unicode character(s) in text")
                result.append("?")
            elif name == "u":
                result.append(_character(number))
                # what follows is for programs without Unicode
                for _index in range(skip):
                    other = _SKIPPED.match(text, position)
                    if other is None:
                        return "".join(result)
                    position = other.end()
            elif name in symbols:
                result.append(_character(int(symbols[name])))
            continue
        if text[position] != "'":
            result.append(text[position])
            position += 1
            continue
        if position + 3 > len(text):
            break
        digits = text[position + 1 : position + 3]
        if re.fullmatch(r"[0-9a-fA-F]{2}", digits):
            result.append(decode_text(chr(int(digits, 16)), charset, "MM"))
        position += 3
    return "".join(result)
