"""Print the tags of a file as text, as a table for spreadsheets, or as an HTML table.

Source: ../exiftool/exiftool, sub GetImageInfo. ``$outFormat`` there is the level here: below 0
for -l, 0 for descriptions, 1 for -s, and so on.
"""

from __future__ import annotations

lazy import re
lazy from collections.abc import Callable, Sequence

lazy from exifmodern.public_api.requests import OutputRenderRequest
lazy from exifmodern.public_api.tag_selection import OutputTag
lazy from exifmodern.table_engine.escaping import escape_c, escape_html

_CONTROL_CHARACTERS = {code: "." for code in (*range(1, 0x20), 0x7F)} | {0: None}
_LABEL_WIDTH = 32

# gives the description of a tag, and the text of a value
type Describe = Callable[[OutputTag], str]


def output_level(request: OutputRenderRequest) -> int:
    level = request.short_output_level
    if request.argument_format:
        return 3
    if request.very_short_output:
        return max(level, 2)
    return max(level, 1) if request.short_tag_names else level


def clean_text(text: str, request: OutputRenderRequest) -> str:
    """Replace what cannot be shown on one line."""
    if request.escapes_c:
        return escape_c(text)
    return text.translate(_CONTROL_CHARACTERS).rstrip(" \t\r\n\f\v")


def shown_tag_id(tag: OutputTag, request: OutputRenderRequest) -> str:
    """Return the ID that -D and -H show, or a dash for a tag whose ID is a name."""
    tag_id = "" if tag.tag is None else tag.tag.provenance.tag_id or ""
    if match := re.fullmatch(r"0x([0-9a-f]+)", tag_id):
        number, rest = int(match[1], 16), ""
    elif match := re.fullmatch(r"(\d+)(\.\d+)?", tag_id, re.ASCII):
        number, rest = int(match[1]), match[2] or ""
    else:
        return "-"
    return f"0x{number:04x}" if request.xml_tag_id_format == "hex" else f"{number}{rest}"


def full_tag_id(tag: OutputTag, request: OutputRenderRequest) -> str:
    """Return the ID for formats that show names too."""
    stored = "" if tag.tag is None else tag.tag.provenance.tag_id or ""
    shown = shown_tag_id(tag, request)
    if shown != "-" and "." not in stored:
        return shown
    if request.format == "xml":
        stored = re.sub(r"[\x00-\x1f\x80-\xff]", lambda match: f"\\x{ord(match[0]):02x}", stored)
    return stored or ("" if tag.tag is None else tag.name)


def render_tags(
    tags: Sequence[OutputTag],
    request: OutputRenderRequest,
    describe: Describe,
    value_text: Describe,
) -> str:
    level = output_level(request)
    is_html, is_tab = request.format == "html", request.format == "tab"
    has_id = request.xml_tag_id_format != "none"
    parts: list[str] = []
    row: list[str] = []
    last_group = ""
    for tag in tags:
        group = tag.group
        if request.argument_format and request.format == "text":
            before = "" if group is None else f"{group}:"
            value = clean_text(value_text(tag), request)
            parts.append(f"-{before}{tag.name}{'#' if tag.is_unconverted else ''}={value}\n")
            continue
        if request.group_headings and group is not None:
            if group != last_group:
                columns = 1 + (level in {0, 1}) + has_id
                parts.append(
                    f"<tr><td colspan={columns} bgcolor='#dddddd'>{group}</td></tr>\n"
                    if is_html
                    else f"---- {group} ----\n"
                )
                last_group = group
            group = None
        tag_id = shown_tag_id(tag, request) if has_id else None
        value = clean_text(value_text(tag), request)
        name = describe(tag) if level <= 0 else tag.name
        if is_html:
            cells = [group, tag_id, name if level <= 1 else None, value]
            columns_text = "".join(f"<td>{cell}</td>" for cell in cells if cell is not None)
            parts.append(f"<tr>{columns_text}</tr>\n")
        elif is_tab:
            before = "".join(f"{cell}\t" for cell in (group, tag_id) if cell is not None)
            if level <= 1:
                parts.append(f"{before}{name}\t{value}\n")
            else:
                # ExifTool writes these at once, but the row at the end
                parts.append(before)
                row.append(value)
        else:
            is_hex = request.xml_tag_id_format == "hex"
            parts.append(_text_line(group, tag_id, name, value, level, is_hex=is_hex))
    if is_html:
        return f"<table>\n{''.join(parts)}</table>\n"
    if is_tab and level > 1:
        parts.append("\t".join(row) + "\n")
    return "".join(parts)


def _text_line(
    group: str | None, tag_id: str | None, name: str, value: str, level: int, *, is_hex: bool
) -> str:
    if level in {0, 1}:
        line, used = "", 0
        if group is not None:
            line, used = f"{f'[{group}]':<15} ", 16
        if tag_id is not None:
            used += 7 if is_hex else 6
            line += f"{tag_id:>{max(used - len(line) - 1, 1)}} "
        # a long group name takes its extra characters from the space for the tag name
        padding = _LABEL_WIDTH - (len(line) - used)
        return f"{line}{name.ljust(max(padding, 0))}: {value}\n"
    before = "" if group is None else f"[{group}] " if level <= 2 else f"{group} "
    before += f"{tag_id} " if tag_id is not None else ""
    if level < 0:
        return f"{before}{name}\n      {value}\n"
    return f"{before}{name}: {value}\n" if level == 2 else f"{before}{value}\n"


def html_file_comment(path: str) -> str:
    return f"<!-- {escape_html(path)} -->\n"
