"""Read the records of Kandao cameras, in KVAR files and in their videos.

Source: ../exiftool/lib/Image/ExifTool/Kandao.pm.
"""

from __future__ import annotations

lazy import re

lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ScalarReferenceValue,
    VmValue,
)
lazy from exifmodern.table_engine.directories import (
    Directory,
    handle_tag,
    new_tag,
    process_directory,
    sub_table,
)
lazy from exifmodern.table_engine.file_types import set_file_type
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagInfo, TagTable, tag_name, tag_table
lazy from exifmodern.table_engine.values import (
    FORMAT_SIZES,
    FileData,
    Stream,
    get_integer,
    read_value,
)

_FORMATS = {
    "CHAR": "string",
    "BOOL": "int8u",
    **{f"{sign}{bits}": f"int{bits}{sign.lower()}" for sign in "US" for bits in (8, 16, 32, 64)},
    "FLOAT": "float",
    "DOUBLE": "double",
}
_START = re.compile(rb".{2}\0\0[A-Z].{31}(CHAR|BOOL|[US](8|16|32|64)|FLOAT|DOUBLE)\0", re.DOTALL)
_HEADER, _MAX_RECORDS = 0x2C, 10000


def read_kandao(session: Session, file: FileData, extension: str) -> bool:
    """Source: sub ProcessKVAR."""
    if not _START.match(file[0:44]):
        return False
    set_file_type(session, extension, "KVAR", "application/x-kandaostudio")
    data = file[0 : len(file)]
    directory = Directory(data=data, length=len(data), name="KVAR")
    return process_directory(session, directory, tag_table("Image::ExifTool::Kandao::Main"))


def process_kandao(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: sub ProcessKandao."""
    data = directory.data[directory.start : directory.start + directory.length]
    if (block := directory.tag_info) is not None and block.has("BlockExtract"):
        level = int(session.option("BlockExtract") or 0)
        if level or session.is_requested(block.name):
            session.found(block, ScalarReferenceValue(data.decode("latin-1")))
        if level > 1:
            return True
    if len(data) < 4:
        return False
    session.byte_order = "II"
    stream, problem = Stream(data, 4), ""
    offset = directory.start + directory.data_position + directory.base
    records, verbose = get_integer(data, 0, 4, "II"), session.verbose
    if verbose is not None:
        verbose.directory(directory.name, records)
    for index in range(records):
        header = stream.read(_HEADER)
        if len(header) < _HEADER:
            problem = f"Truncated {directory.name} record"
            break
        tag, kind = (part.rstrip(b"\0").decode("latin-1") for part in (header[:32], header[32:40]))
        if kind not in _FORMATS:
            problem = f"Unknown Kandao format '{kind}'"
            break
        count = get_integer(header, 0x28, 4, "II")
        size, position = count * FORMAT_SIZES[_FORMATS[kind]], stream.position + offset
        content = stream.read(size)
        if len(content) < size:
            problem = f"Truncated {directory.name} record"
            break
        if verbose is not None and not table.tags(tag):
            verbose.note(f"[adding {directory.name} '{tag}']")
        info = _entry(session, table, tag, content)
        if info is None:
            continue
        if width := info.number("RecordSize"):
            if verbose is not None:
                name = _FORMATS[kind]
                verbose.tag(
                    tag, info, data=content, position=position, index=index, format_name=name
                )
            _read_records(session, info, content, position, int(width))
            continue
        name, wanted = _FORMATS[kind], info.text("Format")
        value = _value(info, content, kind, count)
        key = handle_tag(
            session,
            table,
            tag,
            value,
            info=info,
            data=content,
            data_position=position,
            index=index,
            format_name=f"{name} read as {wanted}" if wanted else name,
        )
        if key is not None and directory.name != "KVAR":
            session.tags[key].group1 = directory.name
    if problem:
        session.warn(problem)
    return True


def _entry(session: Session, table: TagTable, tag: str, data: bytes) -> TagInfo | None:
    if not table.tags(tag):
        name = re.sub(r"_([a-z])", lambda match: f"_{match[1].upper()}", tag.lower())
        return new_tag(table, tag, tag_name(name))
    choice = session.choose(table, tag, data[:1024].decode("latin-1"))
    return choice if isinstance(choice, TagInfo) else None


def _value(info: TagInfo, data: bytes, kind: str, count: int) -> VmValue:
    wanted = info.text("Format")
    if kind == "U8" and count > 1 and not wanted:
        return ScalarReferenceValue(data.decode("latin-1"))
    name = wanted or _FORMATS[kind]
    number = len(data) // FORMAT_SIZES[name]
    return read_value(data, 0, name, number, len(data), "II")[0]


def _read_records(session: Session, info: TagInfo, data: bytes, position: int, width: int) -> None:
    """Read records with a time, each as a document of its own, or just the first one."""
    table = sub_table(info, tag_table("Image::ExifTool::Kandao::Main"))
    start = int((info.sub_directory or {}).get("Start") or 0)
    reads_all, end = bool(session.option("ExtractEmbedded")), len(data)
    if (
        reads_all
        and (end - start) // width > _MAX_RECORDS
        and session.warn(f"Extracting only the first {_MAX_RECORDS} {info.name} records", 2)
    ):
        end = start + width * _MAX_RECORDS
    while start + width <= end:
        session.fields["DOC_NUM"] = session.next_document()
        directory = Directory(
            data=data, start=start, length=width, data_position=position, name=info.tag_id
        )
        process_directory(session, directory, table)
        if not reads_all:
            session.warn("Use the ExtractEmbedded option to extract all timed metadata", 7)
            break
        start += width
    session.fields.pop("DOC_NUM", None)
