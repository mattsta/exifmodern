"""Read the annotations of DjVu documents.

Source: ../exiftool/lib/Image/ExifTool/DjVu.pm.
"""

from __future__ import annotations

lazy import re

lazy from exifmodern.table_engine.bzz import BzzDecodeError, decode_bzz
lazy from exifmodern.table_engine.directories import Directory, handle_tag, new_tag, sub_table
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagInfo, TagTable, tag_name

type Expression = str | list[Expression]

_MAX_DEPTH = 100
_TOKEN = re.compile(r'\s*(?:([()])|"((?:[^"\\]|\\.)*)"|([^\s()"]+))', re.ASCII | re.DOTALL)
_ESCAPES = {
    "a": "\a",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    '"': '"',
    "\\": "\\",
}


def process_annotations(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: sub ProcessAnt."""
    data = directory.data[directory.start : directory.start + directory.length]
    text = data.decode("latin-1")
    if not re.search(r'\(\s*(metadata|xmp)[\s("]', text, re.ASCII):
        return True
    for annotation in _expressions(text):
        if not isinstance(annotation, list) or len(annotation) < 2:
            continue
        tag, *values = annotation
        if not isinstance(tag, str) or not table.tags(tag):
            continue
        if tag == "metadata":
            info = session.choose(table, tag)
            if isinstance(info, TagInfo):
                if session.verbose is not None:
                    session.verbose.tag(tag, info)
                with session.directory(info.name):
                    _read_metadata(session, values, sub_table(info, table))
        elif isinstance(values[0], str):
            handle_tag(session, table, tag, values[0])
    return True


def process_compressed_annotations(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: sub ProcessBZZ."""
    # as in ExifTool, with the byte that fills up a chunk of an odd length
    data = directory.data[directory.start :]
    try:
        content = decode_bzz(data).decoded
    except BzzDecodeError, IndexError:
        session.warn(f"Error decoding {directory.name}")
        return False
    if session.verbose is not None and session.verbose.level > 2:
        session.verbose.directory(f"Decoded {directory.name}", 0, len(content))
        session.verbose.dump(content)
    inner = Directory(data=content, length=len(content), name=directory.name)
    return process_annotations(session, inner, table)


def _expressions(text: str) -> list[Expression]:
    """Read nested lists. Lists that do not end are left out. Source: sub ParseAnt."""
    open_lists: list[list[Expression]] = [[]]
    position = 0
    while match := _TOKEN.match(text, position):
        position = match.end()
        if match[1] == "(":
            if len(open_lists) > _MAX_DEPTH:
                break
            open_lists.append([])
        elif match[1] == ")":
            if len(open_lists) == 1:
                break
            if finished := open_lists.pop():
                open_lists[-1].append(finished)
        elif match[2] is not None:
            unescaped = re.sub(
                r"\\(.)", lambda m: _ESCAPES.get(m[1], m[0]), match[2], flags=re.DOTALL
            )
            open_lists[-1].append(unescaped)
        else:
            open_lists[-1].append(match[3])
    while len(open_lists) > 1:
        unfinished = open_lists.pop()
        if unfinished:
            open_lists[-1].append(unfinished)
    return open_lists[0]


def _read_metadata(session: Session, items: list[Expression], table: TagTable) -> None:
    """Source: sub ProcessMeta."""
    has_error = False
    if session.verbose is not None:
        session.verbose.directory("Metadata", len(items))
    for item in items:
        match item:
            case [str(name), str(value), *_others] if usable := re.sub(
                r"[^-\w]", "", name, flags=re.ASCII
            ):
                if not table.tags(name):
                    new_tag(table, name, tag_name(usable))
                handle_tag(session, table, name, value)
            case _:
                has_error = True
    if has_error:
        session.warn("Ignored invalid metadata entry(s)")
