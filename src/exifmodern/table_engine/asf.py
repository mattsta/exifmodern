"""Read ASF files, which are those of Windows Media: WMV, WMA and some DIVX.

Source: ../exiftool/lib/Image/ExifTool/ASF.pm.
"""

from __future__ import annotations

lazy import re

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    VmValue,
)
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.charsets import decode_text
lazy from exifmodern.table_engine.directories import (
    Directory,
    Reader,
    handle_tag,
    process_directory,
    sub_table,
)
lazy from exifmodern.table_engine.file_types import set_file_type
lazy from exifmodern.table_engine.record_files import windows_id
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagInfo, TagTable, tag_table
lazy from exifmodern.table_engine.values import FileData, get_integer, read_value

_HEADER = "75B22630-668E-11CF-A6D9-00AA0062CE6C"
_OBJECTS = "Image::ExifTool::ASF::ProcessASF"
_LARGE = 0x7FFFFFFF
# from this level on, -v shows the data
_SHOWN_LEVEL = 3


@dataclass(frozen=True, slots=True)
class _Container:
    """An object made of other objects, and the table to go back to at its end."""

    end: int
    outer_table: TagTable


def read_asf(session: Session, file: FileData, extension: str) -> bool:
    """Source: sub ProcessASF."""
    if len(file) < 24 or windows_id(file[0:16]) != _HEADER:
        return False
    known = extension if extension in {"ASF", "WMV", "WMA", "DIVX"} else "ASF"
    set_file_type(session, extension, known)
    session.byte_order = "II"
    if problem := _read_objects(session, file):
        session.warn(problem)
    return True


def _read_objects(session: Session, file: FileData) -> str:
    """Read all objects, and return what is wrong with the file."""
    table, position = tag_table("Image::ExifTool::ASF::Main"), 0
    containers: list[_Container] = []
    verbose = session.verbose
    while len(head := file[position : position + 24]) == 24:
        position += 24
        size = get_integer(head, 16, 8, "II") - 24
        if size < 0 or size > _LARGE << 32:
            return "Invalid ASF object size"
        if size > _LARGE:
            if not session.has_option("LargeFileSupport"):
                return "Large ASF objects not supported (LargeFileSupport not set)"
            if str(session.option("LargeFileSupport")) == "2":
                session.warn("Skipping large ASF object (LargeFileSupport is 2)")
            if verbose is not None:
                verbose.say(f"  Skipped large ASF object ({size} bytes)")
            position += size
            continue
        if containers and position >= containers[-1].end:
            table = containers.pop().outer_table
            if verbose is not None:
                verbose.leave()
        tag = windows_id(head[:16])
        info = session.choose(table, tag)
        if verbose is not None:
            verbose.tag(tag, info if isinstance(info, TagInfo) else None)
        if isinstance(info, TagInfo) and info.sub_directory is not None:
            inner = sub_table(info, table)
            if inner.text("PROCESS_PROC") == _OBJECTS:
                if skipped := info.sub_directory.get("Size"):
                    # its objects follow, as if they were not inside
                    containers.append(_Container(position + size, table))
                    if verbose is not None:
                        start = file[position : position + int(str(skipped))]
                        if verbose.level >= _SHOWN_LEVEL and len(start) < int(str(skipped)):
                            return "Truncated file"
                        verbose.dump(start)
                        verbose.enter()
                        verbose.directory(info.name)
                    table, position = inner, position + int(str(skipped))
                    continue
            elif not _read_object(session, info, inner, file[position : position + size], size):
                return "Unexpected end of file"
            else:
                position += size
                continue
        if verbose is not None and verbose.level >= _SHOWN_LEVEL:
            data = file[position : position + size]
            if len(data) < size:
                return "Truncated file"
            verbose.dump(data)
        position += size
    return ""


def _read_object(session: Session, info: TagInfo, table: TagTable, data: bytes, size: int) -> bool:
    if len(data) < size:
        return False
    directory = Directory(data=data, length=size, name=info.name, may_repeat=True)
    if session.verbose is not None:
        session.verbose.dump(data)
    reader = str((info.sub_directory or {}).get("ProcessProc") or "")
    if not process_directory(session, directory, table, reader):
        session.warn(f"Error processing {info.name} directory")
    return True


def stream_type(data: str) -> str:
    """Name the type of a stream, on which its other tags depend.

    Source: the RawConv of StreamType.
    """
    names = {
        "F8699E40-5B4D-11CF-A8FD-00805F5C442B": "Audio",
        "BC19EFC0-5B4D-11CF-A8FD-00805F5C442B": "Video",
        "59DACFC0-59E6-11D0-A3AC-00A0C90348F6": "Command",
        "B61BE100-5B4E-11CF-A8FD-00805F5C442B": "JFIF",
        "35907DE0-E415-11CF-A917-00805F5C442B": "Degradable JPEG",
        "91BD222C-F21C-497A-8B6D-5AA86BFC0185": "File Transfer",
        "3AFB65E2-47EF-40F2-AC2C-70A90D71D343": "Binary",
    }
    return names.get(windows_id(data.encode("latin-1")), "")


def _text(data: bytes) -> str:
    return decode_text(data.decode("latin-1"), "UTF16", "II")


def _name(data: bytes) -> str:
    text = data.decode("utf-16-le", "replace").partition("\0")[0]
    return text.encode("latin-1", "replace").decode("latin-1").removeprefix("WM/")


def _process_description(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: sub ProcessContentDescription."""
    data, position = directory.data, 10
    if len(data) < position:
        return False
    for tag in range(5):
        length = get_integer(data, tag * 2, 2, "II")
        if not length:
            continue
        if position + length > len(data):
            return False
        handle_tag(session, table, str(tag), _text(data[position : position + length]))
        position += length
    return True


def _process_branding(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: sub ProcessContentBranding."""
    data, position = directory.data, 4
    if len(data) < 40:
        return False
    handle_tag(session, table, "0", get_integer(data, 0, 4, "II"))
    for tag in ("1", "2", "3"):
        if position + 4 > len(data):
            return False
        size, position = get_integer(data, position, 4, "II"), position + 4
        if not size:
            continue
        if position + size > len(data):
            return False
        handle_tag(session, table, tag, data[position : position + size].decode("latin-1"))
        position += size
    return True


_NUMBERS = {2: "int32u", 3: "int32u", 4: "int64u", 5: "int16u"}


def _value(data: bytes, kind: int) -> VmValue:
    """Source: sub ReadASF."""
    if kind == 0:
        return _text(data)
    if kind not in _NUMBERS:
        return data.decode("latin-1")
    values = read_value(data, 0, _NUMBERS[kind], None, len(data), "II")[0]
    if kind == 2:
        # one that is too short has no value, and that is false too
        flags = perl_string(values).split() or [""]
        return " ".join("False" if flag in {"0", ""} else "True" for flag in flags)
    return "" if values is None else values


def _process_extended(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: sub ProcessExtendedContentDescription."""
    data, position = directory.data, 2
    if len(data) < position:
        return False
    count = get_integer(data, 0, 2, "II")
    if session.verbose is not None:
        session.verbose.directory(directory.name, count, len(data))
    for _entry in range(count):
        if position + 6 > len(data):
            return False
        length, position = get_integer(data, position, 2, "II"), position + 2
        if position + length + 4 > len(data):
            return False
        tag, position = _name(data[position : position + length]), position + length
        kind, size = (get_integer(data, position + at, 2, "II") for at in (0, 2))
        position += 4
        if position + size > len(data):
            return False
        value = _value(data[position : position + size], kind)
        handle_tag(session, table, tag, value, data=data, start=position, size=size)
        position += size
    return True


def _process_metadata(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: sub ProcessMetadata."""
    data, position = directory.data, 2
    if len(data) < position:
        return False
    count = get_integer(data, 0, 2, "II")
    if session.verbose is not None:
        session.verbose.directory(directory.name, count, len(data))
    for _entry in range(count):
        if position + 12 > len(data):
            return False
        length, kind = (get_integer(data, position + at, 2, "II") for at in (4, 6))
        size, position = get_integer(data, position + 8, 4, "II"), position + 12
        if position + length + size > len(data):
            return False
        tag, position = _name(data[position : position + length]), position + length
        value = _value(data[position : position + size], kind)
        handle_tag(session, table, tag, value, data=data, start=position, size=size)
        position += size
    return True


def _process_picture(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: sub ProcessPicture."""
    data = directory.data[directory.start : directory.start + directory.length]
    if len(data) <= 9:
        return False
    if session.verbose is not None:
        session.verbose.directory("Picture")
    handle_tag(session, table, "0", data[0])
    length = len(data) - 5 - get_integer(data, 1, 4, "II")
    if length & 1 or length < 4:
        return False
    texts = re.match(rb"((?:..)*?)\0\0((?:..)*?)\0\0", data[5 : 5 + length], re.DOTALL)
    if texts:
        handle_tag(session, table, "1", _text(texts[1]))
        if texts[2]:
            handle_tag(session, table, "2", _text(texts[2]))
    handle_tag(session, table, "3", data[5 + length :].decode("latin-1"))
    return True


def _process_codecs(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: sub ProcessCodecList."""
    data, position = directory.data, 20
    if len(data) < position:
        return False
    count = get_integer(data, 16, 4, "II")
    if session.verbose is not None:
        session.verbose.directory(directory.name, count, len(data))
    for _entry in range(count):
        if position + 8 > len(data):
            return False
        kind = {1: "Video", 2: "Audio"}.get(get_integer(data, position, 2, "II"), "Other")
        position += 2
        for part in ("Name", "Description"):
            length, position = get_integer(data, position, 2, "II") * 2, position + 2
            if position + length + 2 > len(data):
                return False
            text = _text(data[position : position + length])
            handle_tag(session, table, f"{kind}Codec{part}", text)
            position += length
        position += 2 + get_integer(data, position, 2, "II")
    return True


def asf_reader(name: str) -> Reader | None:
    """Return the reader for one of the subs of ASF.pm."""
    match name:
        case "ProcessContentDescription":
            return _process_description
        case "ProcessContentBranding":
            return _process_branding
        case "ProcessExtendedContentDescription":
            return _process_extended
        case "ProcessMetadata":
            return _process_metadata
        case "ProcessPicture":
            return _process_picture
        case "ProcessCodecList":
            return _process_codecs
        case _:
            return None
