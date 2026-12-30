"""Show EXIF directories on the page of ``-htmlDump``: their parts, and what the entries say.

Source: ../exiftool/lib/Image/ExifTool/Exif.pm, sub ProcessExif where it has ``$htmlDump``.
"""

from __future__ import annotations

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.directories import Directory
lazy from exifmodern.table_engine.file_page import FilePage
lazy from exifmodern.table_engine.html_dump import SAME_TIP, DumpFlag
lazy from exifmodern.table_engine.tables import TagInfo
lazy from exifmodern.table_engine.values import ByteOrder, RawValue, get_integer
lazy from exifmodern.table_engine.vendor_functions import is_integer

_MAKER_NOTES = 0x927C
_LONGEST_VALUE, _SHOWN_VALUE = 32, 28
_TEXT_FORMATS = ("string", "undef", "binary")
_DOTS = str.maketrans({code: "." for code in (*range(0x20), *range(0x7F, 0x100))})
# how the name of a tag looks, by what its offset is like
_USUAL, _WRONG, _SHIFTED = "H", "V", "F"


@dataclass(frozen=True, slots=True)
class ShownEntry:
    """An entry of a directory, with its value if it was read."""

    index: int
    tag_id: int
    info: TagInfo | None
    # where the entry is, and its value or offset as a number
    position: int
    offset: int
    # where the value is
    value_position: int
    size: int
    format_name: str
    # what the directory has for the format and the number of values, if others are used
    declared: str
    count: int
    # the format that the value was read with
    read_format: str
    value: RawValue | None
    rational: str | None
    is_wrong_format: bool
    is_out_of_order: bool


def show_tiff_header(
    page: FilePage, data: bytes, position: int, directory: str, kind: str = "TIFF"
) -> None:
    """Show the first bytes of a TIFF structure."""
    order: ByteOrder = "II" if data.startswith(b"II") else "MM"
    magic, offset = get_integer(data, 2, 2, order), get_integer(data, 4, 4, order)
    tip = (
        f"Byte order: {'Little' if order == 'II' else 'Big'} endian\n"
        f"Identifier: 0x{magic:04x}\n{directory} offset: 0x{offset:04x}"
    )
    page.show(position, 8, f"{kind} header", tip)


def show_directory(
    page: FilePage, directory: Directory, label: str, count: int, link: int | None
) -> str:
    """Show the number of entries, and the offset of the next directory. Return its name.

    ``link`` is that offset, or ``None`` if there is none.
    """
    name = directory.offset_name
    long_name = (directory.tag_name or label) if label == "MakerNotes" else label
    start = directory.address
    if directory.maker_notes_at is not None:
        size = start - directory.maker_notes_at
        if size > 0:
            page.show(directory.maker_notes_at, size, "MakerNotes header", long_name)
    if not directory.counts_elsewhere:
        page.show(start, 2, f"{long_name} entries", f"Entry count: {count}", directory=name)
    tip, css_class, next_name = None, name, ""
    if link is not None:
        kind = label.rstrip("0123456789")
        number = label.removeprefix(kind)
        following = f"{kind}{int(number) + 1}" if number else "Next IFD"
        tip = f"{following} offset: 0x{link:04x}"
        if link:
            offset = page.name_offset(name)
            css_class, next_name = offset.entry_class, offset.name
    page.show(start + 2 + 12 * count, 4, "Next IFD", tip, directory=css_class)
    return next_name


def show_invalid_entry(page: FilePage, directory: Directory, position: int, number: int) -> None:
    tip = f"Bad format type: {number}"
    place = position + directory.data_position + directory.base
    name = directory.offset_name
    page.show(place, 12, "[invalid IFD entry]", tip, DumpFlag.NEW_LINE, name)


def show_entry(page: FilePage, directory: Directory, label: str, entry: ShownEntry) -> str:
    """Show an entry and its value. Return the name of its offset, if it leads to a directory."""
    info, base = entry.info, directory.base
    if info is not None:
        name = info.name
    elif entry.tag_id == _MAKER_NOTES and directory.name == "ExifIFD":
        name = "MakerNotes"
    else:
        name = f"Tag 0x{entry.tag_id:04x}"
    format_name = f"{entry.format_name}[{entry.count}]"
    if entry.declared and entry.declared != format_name:
        format_name = f"{entry.declared} read as {format_name}"
    if entry.is_wrong_format:
        format_name += " <-- WRONG"
    tip = f"Tag ID: 0x{entry.tag_id:04x}\nFormat: {format_name}\nSize: {entry.size} bytes\n"
    shown_name = name
    if entry.size > 4:
        actual = _counted(page, entry.value_position)
        tip += f"Value offset: 0x{entry.offset:04x}\n"
        style = _USUAL if entry.value is not None else _WRONG
        if actual != entry.offset:
            tip += f"{_shift(actual, entry.offset)}\n"
            style = _SHIFTED if style == _USUAL else style
        tip += _file_offset(page, actual)
        shown_name = f"<span class={style}>{name}</span>"
        if entry.offset & 1:
            shown_name += " <span class=V>(odd)</span>"
    if entry.is_wrong_format:
        shown_name += " <span class=V>(err)</span>"
    if entry.is_out_of_order:
        shown_name += " <span class=V>(seq)</span>"
    value, more = _shown_value(page, entry, base)
    tip += f"{more}Value: {value}"
    css_class, value_class, next_name = directory.offset_name, "", ""
    if info is not None and info.has("SubIFD"):
        offset = page.name_offset(directory.offset_name)
        css_class, value_class, next_name = offset.entry_class, offset.value_class, offset.name
    title = f"{label}-{entry.index:02d} {shown_name}"
    page.show(entry.position, 12, title, tip, DumpFlag.NEW_LINE, css_class)
    if entry.size > 4:
        title, place = f"{name} value", entry.value_position
        page.show(place, entry.size, title, SAME_TIP, _nesting(info), value_class)
        if info is not None and info.sub_directory is not None:
            if info.has("MakerNotes") and info.has("NotIFD"):
                page.show(place, entry.size, title, directory=directory.offset_name)
    return next_name


# --- directories of BigTIFF files ---------------------------------------------------


def show_big_directory(
    page: FilePage, start: int, name: str, count: int, link: int | None, offset_name: str
) -> str:
    """Show the parts of a directory with 64-bit offsets. Return the name of the next one's.

    Source: BigTIFF.pm, sub ProcessBigIFD.
    """
    tip = f"Entry count: {count}"
    page.show(start, 8, f"{name} entries", tip, directory=offset_name)
    if link is None:
        return ""
    css_class, next_name = offset_name, ""
    if link:
        offset = page.name_offset(offset_name)
        css_class, next_name = offset.entry_class, offset.name
    tip = f"Offset: 0x{link:08x}"
    page.show(start + 8 + 20 * count, 8, "Next IFD", tip, directory=css_class)
    return next_name


def show_big_entry(page: FilePage, label: str, entry: ShownEntry, offset_name: str) -> str:
    """Show an entry with its value. Return the name of its offset, if it has directories."""
    info = entry.info
    name = info.name if info is not None else f"Tag 0x{entry.tag_id:04x}"
    if entry.tag_id == _MAKER_NOTES and label == "ExifIFD":
        name = "MakerNotes"
    tip = (
        f"Tag ID: 0x{entry.tag_id:04x}\nFormat: {entry.format_name}[{entry.count}]\n"
        f"Size: {entry.size} bytes\n"
    )
    shown_name = name
    if entry.size > 8:
        tip += f"Value offset: 0x{entry.offset:08x}\n"
        shown_name = f"<span class={_USUAL}>{name}</span>"
    tip += f"Value: {_shown_big_value(entry)}"
    css_class, value_class, next_name = offset_name, "", ""
    if info is not None and info.has("SubIFD"):
        offset = page.name_offset(offset_name)
        css_class, value_class, next_name = offset.entry_class, offset.value_class, offset.name
    title = f"{label}-{entry.index:02d} {shown_name}"
    page.show(entry.position, 20, title, tip, DumpFlag.NEW_LINE, css_class)
    if entry.size > 8:
        has_notes = info is not None and info.sub_directory is not None and info.has("MakerNotes")
        flags = DumpFlag.MAKER_NOTES if has_notes else DumpFlag.NONE
        page.show(entry.offset, entry.size, f"{name} value", SAME_TIP, flags, value_class)
    return next_name


def _shown_big_value(entry: ShownEntry) -> str:
    text, info = perl_string(entry.value), entry.info
    if entry.rational is not None:
        text += f" ({entry.rational})"
    if entry.read_format.startswith(_TEXT_FORMATS):
        return shown_text(text)
    text = _shortened(text)
    if info is None or not is_integer(text):
        return text
    if info.has("IsOffset"):
        return _hexadecimal(int(text))
    return _hexadecimal(int(text), digits=1) if info.has("PrintHex") else text


# --- values ------------------------------------------------------------------------


def _nesting(info: TagInfo | None) -> DumpFlag:
    """Return how to show a value that has parts which are shown too."""
    if info is None or info.sub_directory is None:
        return DumpFlag.NONE
    if info.has("MakerNotes"):
        return DumpFlag.MAKER_NOTES
    if info.has("NestedHtmlDump"):
        return DumpFlag.NESTED if info.number("NestedHtmlDump") == 2 else DumpFlag.MAKER_NOTES
    return DumpFlag.NONE


def _counted(page: FilePage, position: int) -> int:
    """Return a position as offsets usually count: from the start of the EXIF data."""
    return position - (page.exif_position or 0) + (page.base_fudge or page.session.base)


def _shift(actual: int, offset: int) -> str:
    sign = "-" if actual < offset else ""
    shift = abs(actual - offset)
    return f"Actual offset: {_hexadecimal(actual)}\nOffset base: {sign}0x{shift:04x}"


def _file_offset(page: FilePage, actual: int) -> str:
    if not page.exif_position or page.base_fudge:
        return ""
    return f"File offset:   {_hexadecimal(actual + page.exif_position)}\n"


def _shown_value(page: FilePage, entry: ShownEntry, base: int) -> tuple[str, str]:
    """Return a value as text, and where it leads to in the file if it is an offset."""
    if entry.value is None:
        return "<bad size/offset>", ""
    text, info = perl_string(entry.value), entry.info
    if entry.rational is not None:
        text += f" ({entry.rational})"
    if entry.read_format.startswith(_TEXT_FORMATS):
        return shown_text(text), ""
    text = _shortened(text)
    if info is None or not is_integer(text):
        return text, ""
    number = int(text)
    if info.has("IsOffset") or info.has("SubIFD"):
        actual = _counted(page, number + base)
        shown = _hexadecimal(number)
        if actual != number:
            shown += f"\n{_shift(actual, number)}"
        return shown, _file_offset(page, actual)
    return (_hexadecimal(number, digits=1), "") if info.has("PrintHex") else (text, "")


def shown_text(text: str) -> str:
    """Return a value in one line, with dots for what cannot be printed."""
    return _shortened(text).translate(_DOTS)


def _shortened(text: str) -> str:
    return f"{text[:_SHOWN_VALUE]}[...]" if len(text) > _LONGEST_VALUE else text


def _hexadecimal(number: int, digits: int = 4) -> str:
    """Perl prints negative numbers as those of 64 bits."""
    return f"0x{number & 0xFFFFFFFFFFFFFFFF:0{digits}x}"
