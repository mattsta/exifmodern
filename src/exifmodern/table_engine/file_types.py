"""Tell file types apart, by their beginning and their extension.

Source: ../exiftool/lib/Image/ExifTool.pm, subs GetFileType, ExtractInfo and SetFileType. Its
tables are exported with the tag tables.
"""

from __future__ import annotations

lazy import re
lazy from collections.abc import Iterator
lazy from functools import cache
lazy from pathlib import PurePath

lazy from exifmodern.exiftool_compat.core import convert_file_size
lazy from exifmodern.json_types import JsonObject, JsonValue
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import file_type_tables
lazy from exifmodern.table_engine.values import FileData

# the fast levels at which only the type of a file is wanted, and only that of its name
ONLY_TYPE = 3
ONLY_NAME = 4
# types that take more than a signature to tell
TYPES_FOR_READERS = frozenset(
    {"JPEG", "TIFF", "XMP", "AIFF", "EXE", "Font", "PS", "Real", "VCard", "TXT"}
)
# how much of a file the signatures look at
TEST_LENGTH = 1024
# a file with fewer characters is not called one of all the same
_MIN_REPEATED = 16
# these count for less than a known extension
_UNSUPPORTED = "0"
_NO_MAGIC_TEST = frozenset({"DV", "MXF"})


class TypeIsKnownError(Exception):
    """Ends reading a file of which only the type is wanted."""


def _table(name: str) -> JsonObject:
    value = file_type_tables()[name]
    assert isinstance(value, dict)
    return value


def _text(value: JsonValue | None) -> str:
    return value if isinstance(value, str) else ""


def file_extension(path: PurePath | str) -> str:
    """Return the extension as ExifTool uses it: in capitals, and TIFF for TIF."""
    name = path if isinstance(path, str) else path.name
    _stem, dot, extension = name.rpartition(".")
    if not dot or not extension or "/" in extension:
        return ""
    extension = extension.upper()
    return "TIFF" if extension == "TIF" else extension


def _entry(extension: str) -> list[JsonValue] | None:
    """Follow aliases to an entry: the type, or a list of possible ones, and a description."""
    value = _table("lookup").get(extension)
    while isinstance(value, str) and value:
        value = _table("lookup").get(value)
    return value if isinstance(value, list) else None


def types_of_extension(extension: str) -> tuple[str, ...]:
    """Return the types that files with an extension may have, if ExifTool reads them."""
    entry = _entry(extension)
    if entry is None:
        return ()
    kinds = entry[0]
    if isinstance(kinds, str):
        return () if _table("modules").get(kinds) == _UNSUPPORTED else (kinds,)
    return tuple(_text(kind) for kind in kinds) if isinstance(kinds, list) else ()


def is_alias_of_extension(extension: str, other: str) -> bool:
    """Whether an extension just stands for another one, such as TIF for TIFF."""
    return _table("lookup").get(extension) == other


def is_supported_name(name: str) -> bool:
    return bool(types_of_extension(file_extension(name) or name.upper()))


def is_known_by_name(extension: str) -> bool:
    """Whether ExifTool knows the type of a file only from its extension, and cannot read it."""
    return (
        bool(extension)
        and _table("modules").get(extension) == _UNSUPPORTED
        and _signature(extension) is None
    )


def has_signature(start: bytes, file_type: str) -> bool:
    """Whether a file begins as its type says, or the type does not say how."""
    signature = _signature(file_type)
    return signature is None or signature.match(start) is not None


@cache
def _signature(file_type: str) -> re.Pattern[bytes] | None:
    pattern = _table("magic").get(file_type)
    if not isinstance(pattern, str):
        return None
    # Perl lets a flag begin in the middle
    before, flag, after = pattern.partition("(?i)")
    if flag:
        pattern = f"{before}(?i:{after})"
    return re.compile(pattern.encode("latin-1"), re.DOTALL)


def candidate_types(start: bytes, extension: str, *, by_signature: bool = False) -> Iterator[str]:
    """Yield the types that a file may have, the most likely one first.

    A reader may still refuse a file, and then the next one is tried. ``by_signature``
    leaves out the types that only their reader can tell.
    """
    likely = types_of_extension(extension)
    order = file_type_tables()["order"]
    assert isinstance(order, list)
    others = [_text(name) for name in order if name not in likely]
    is_known = is_known_by_name(extension)
    for file_type in (*likely, *others):
        signature = _signature(file_type)
        if signature is None:
            if _table("modules").get(file_type) == _UNSUPPORTED:
                continue
            if by_signature:
                continue
        elif not signature.match(start) and (
            by_signature or not likely or file_type not in _NO_MAGIC_TEST
        ):
            continue
        if file_type in _table("weak_magic") and is_known:
            continue
        yield file_type


def unreadable_reason(file: FileData, extension: str, *, is_fast: bool = False) -> str:
    """Tell why no reader took a file. Source: sub ExtractInfo."""
    start = file[0:TEST_LENGTH]
    if not start:
        return "File is empty"
    if len(start) < _MIN_REPEATED or start.strip(start[:1]):
        types = types_of_extension(extension)
        if types and extension == "RAW":
            return "Unsupported RAW file type"
        return "File format error" if types else "Unknown file type"
    first, position = start[:1], 0
    while (block := file[position : position + 65536]) and not block.strip(first):
        position += len(block)
    position += len(block) - len(block.lstrip(first))
    if is_fast:
        extent = "File header is all"
    elif position < len(file):
        extent = f"First {convert_file_size(position)} of file is"
    else:
        extent = "Entire file is"
    if first == b"\0":
        return f"{extent} binary zeros"
    if first == b" ":
        return f"{extent} ASCII spaces"
    if first.isalnum():
        return f"{extent} ASCII '{first.decode()}' characters"
    return f"{extent} binary 0x{first[0]:02x}'s"


def set_file_type(
    session: Session,
    extension: str,
    file_type: str = "",
    mime_type: str = "",
    usual: str | None = None,
) -> None:
    """Add the tags about the type of a file. ``usual`` is the type's own extension.

    Does nothing if the type was set before.
    """
    is_inside = bool(session.text("DOC_NUM"))
    if session.tags.get("FileType") is not None and not is_inside:
        return
    base_type = session.text("FILE_TYPE")
    file_type = file_type or base_type
    if extension and extension != file_type and not is_inside:
        own, other = _table("lookup").get(file_type), _table("lookup").get(extension)
        # a kind of file that only its extension tells, such as NEF for TIFF
        if (
            isinstance(own, list)
            and isinstance(other, list)
            # several types are never the same for ExifTool
            and isinstance(own[0], str)
            and own[0] == other[0]
            and (own[0] == file_type or _text(own[0]) not in _table("lookup"))
        ):
            file_type = extension
    mime_types = _table("mime_types")
    mime_type = mime_type or _text(mime_types.get(file_type))
    if not mime_type and base_type != "TIFF":
        mime_type = _text(mime_types.get(base_type))
    if not is_inside:
        session.fields["FileType"] = file_type
    session.add_extra_tag("FileType", file_type)
    session.add_extra_tag("FileTypeExtension", _extension(file_type, usual))
    session.add_extra_tag("MIMEType", mime_type or "application/unknown")
    if session.fast_level == ONLY_TYPE:
        raise TypeIsKnownError


def modify_mime_type(session: Session, kind: str) -> None:
    """Combine the MIME type of a file with that of its contents. Source: sub ModifyMimeType."""
    if "/" not in kind:
        kind = _text(_table("mime_types").get(kind))
    shown = session.tags.get("MIMEType")
    if not kind or shown is None or not isinstance(shown.raw, str):
        return
    main, _, inner = kind.partition("/")
    shown.raw = f"{main}/{shown.raw.partition('/')[2]}-{inner.removeprefix('x-')}"
    if session.verbose is not None:
        session.verbose.say(f"  Modified MIMEType = {shown.raw}")


def mime_type_of(file_type: str) -> str:
    return _text(_table("mime_types").get(file_type))


def usual_extension(file_type: str) -> str:
    extension = _table("extensions").get(file_type)
    return extension if isinstance(extension, str) else file_type


def _extension(file_type: str, usual: str | None) -> str:
    return (usual_extension(file_type) if usual is None else usual).upper()


def override_file_type(
    session: Session, file_type: str, mime_type: str = "", usual: str | None = None
) -> None:
    """Correct the type of a file, once its contents are known. Source: sub OverrideFileType."""
    shown = session.tags.get("FileType")
    if shown is None or shown.raw == file_type:
        return
    session.fields["FileType"] = file_type
    shown.raw = file_type
    mime_type = mime_type or _text(_table("mime_types").get(file_type))
    values = {"FileTypeExtension": _extension(file_type, usual)}
    if mime_type:
        values["MIMEType"] = mime_type
    for name, value in values.items():
        if (tag := session.tags.get(name)) is not None:
            tag.raw = value
    if session.verbose is not None:
        for name, value in {"FileType": file_type, **values}.items():
            session.verbose.note(f"{name} [override] = {value}")
