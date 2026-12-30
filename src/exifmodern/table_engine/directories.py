"""Directories: where one is, and which reader a table uses for it."""

from __future__ import annotations

lazy from collections.abc import Callable
lazy from dataclasses import field, replace

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.perl_text import upper_first
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ScalarReferenceValue,
    VmValue,
)
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.readers import find_reader
lazy from exifmodern.table_engine.session import Choice, Session
lazy from exifmodern.table_engine.tables import (
    PerlCode,
    TagInfo,
    TagTable,
    modules_loaded_with,
    new_tag_info,
    tag_table,
)
lazy from exifmodern.table_engine.values import (
    FORMAT_SIZES,
    ByteOrder,
    FileData,
    get_integer,
    read_value,
)
lazy from exifmodern.table_engine.verbose import VerboseOutput

_MAX_CONDITION_BYTES = 1024
_MAX_DEPTH = 30

type Reader = Callable[[Session, Directory, TagTable], bool]


@dataclass(slots=True)
class Directory:
    """ExifTool's directory information. ``data[start:start + length]`` is the directory.

    An offset in the directory counts from ``base`` in the file, and ``data`` starts at
    offset ``data_position``. ``file`` supplies values outside ``data``.
    """

    data: bytes
    start: int = 0
    length: int = 0
    data_position: int = 0
    base: int = 0
    name: str = ""
    tag_name: str = ""
    parent: str = ""
    file: FileData | None = None
    tag_info: TagInfo | None = None
    fix_base: int = 0
    fix_offsets: str = ""
    entry_based: bool = False
    is_sub_ifd: bool = False
    is_maker_note: bool = False
    no_fix_base: bool = False
    # offsets count from the directory. None if that is not known.
    relative: bool | None = None
    # the base was corrected by this much, and the lowest offset before that
    fixed_by: int = 0
    min_offset: int | None = None
    # follow the link to the next directory; None if that does not apply
    follows_links: bool | None = None
    may_repeat: bool = False
    # the second part of XMP that is too large for one segment
    is_extended: bool = False
    zero_offset_is_valid: bool = False
    # for the page of -htmlDump: the offsets that lead here and to the next directory, where the
    # maker notes start if this is their first directory, and whether the number of entries is not
    # at its usual place
    offset_name: str = ""
    link_name: str = ""
    maker_notes_at: int | None = None
    counts_elsewhere: bool = False
    # lengths of the directories inside this one, by tag, where a header gives them
    sub_lengths: dict[str, int] = field(default_factory=dict)

    @property
    def address(self) -> int:
        return self.start + self.data_position + self.base

    def copy(self) -> Directory:
        return replace(self)


_DEFAULT_READER = "Image::ExifTool::Exif::ProcessExif"


def read_directory(
    session: Session, directory: Directory, table: TagTable, reader_name: str = ""
) -> bool:
    """Read data with a table, as a part of the directory that is being read.

    ExifTool does this where it calls the function that reads a directory itself.
    """
    name = reader_name or table.text("PROCESS_PROC") or _DEFAULT_READER
    reader = find_reader(name)
    if reader is None:
        session.unsupported[f"Unsupported directory format: {name}"] += 1
        return False
    session.modules |= modules_loaded_with(table.name)
    return reader(session, directory, table)


def process_directory(
    session: Session, directory: Directory, table: TagTable, reader_name: str = ""
) -> bool:
    """Read a directory with the reader its table asks for.

    Source: ../exiftool/lib/Image/ExifTool.pm, sub ProcessDirectory.
    """
    if not directory.name:
        directory.name = table.group(0)
        if directory.name.startswith("APP") and directory.name[3:].isdigit():
            directory.name = table.group(1)
    if (
        directory.length
        and not directory.may_repeat
        and session.is_repeated(directory.address + session.base, directory.name, table)
    ):
        return False
    if session.depth >= _MAX_DEPTH:
        session.warn(f"{directory.name} is nested too deeply")
        return False
    with session.directory(directory.name):
        return read_directory(session, directory, table, reader_name)


def sub_table(info: TagInfo, default: TagTable) -> TagTable:
    name = (info.sub_directory or {}).get("TagTable")
    return tag_table(name) if name else default


def handle_tag(
    session: Session,
    table: TagTable,
    tag_id: str,
    value: VmValue = None,
    *,
    data: bytes | None = None,
    start: int | None = None,
    size: int | None = None,
    format_name: str = "",
    count: int = 0,
    data_position: int | None = None,
    base: int = 0,
    info: TagInfo | None = None,
    reader: str = "",
    index: int | str | None = None,
    extra: str = "",
    address: int | None = None,
) -> str | None:
    """Store a tag, or read the directory it stands for.

    Without a ``value``, it is read from ``data``. ``reader`` is for directories whose entry
    does not name one. Only verbose output needs the others: ``index`` is the tag's number in its
    directory, ``extra`` is a remark, and ``address`` is where the value is, if that is not what
    the positions tell. Source: ../exiftool/lib/Image/ExifTool.pm, sub HandleTag.
    """
    # without a position, there is no telling whether a directory was read before
    has_position = start is not None and data_position is not None
    start, verbose = start or 0, session.verbose
    if verbose is not None:
        position = (data_position or 0) + base if address is None else address - start
        source = _Source(data, start, size, position, index, extra)
    data = data or b""
    size = len(data) - start if size is None else size
    if info is None:
        is_plain = isinstance(value, (str, int, float))
        text = perl_string(value) if is_plain else None
        choice = session.choose(table, tag_id, text, format_name, count)
        if choice is Choice.NEEDS_VALUE:
            prefix = data[start : start + min(size, _MAX_CONDITION_BYTES)].decode("latin-1")
            choice = session.choose(table, tag_id, prefix, format_name, count)
        if not isinstance(choice, TagInfo):
            if verbose is not None:
                source.show_unknown(session, verbose, table, tag_id, value, format_name, count)
            return None
        info = choice
    rational: str | None = None
    # a directory that can be written as a whole is a tag, too
    is_block = info.sub_directory is not None and info.text("Writable") not in {"", "0"}
    is_read = value is None
    if is_read and (info.sub_directory is None or is_block or info.raw_conv is not None):
        if start < 0 or start + size > len(data):
            session.warn(f"Error extracting value for {info.name}")
            return None
        value, rational = _value_of(session, info, data, start, size, format_name)
        if verbose is not None and (used := _format_of(info, format_name)):
            format_name, count = f"{used}[{(source.size or 0) // FORMAT_SIZES.get(used, 1)}]", 0
    if verbose is not None:
        source.show(verbose, table, tag_id, info, value, rational, format_name, count)
    if info.sub_directory is None:
        key = session.found(info, value, rational=rational)
        if is_read:
            session.keep_stored(key, data, start, size)
        return key
    if info.raw_conv is not None and not is_block:
        value = session.raw_conversion(info, value)
        if value is None:
            return None
        data = _bytes_of(value)
        start, size = 0, len(data)
    elif not data:
        data = _bytes_of(value)
        start, size = 0, len(data)
    details = info.sub_directory
    if "Start" in details:
        offset = session.number(details["Start"], {"$valuePtr": 0, "$val": value}) or 0
        start, size = start + offset, size - offset
    order = session.byte_order
    session.byte_order = sub_directory_order(details.get("ByteOrder", ""), data, start, order)
    directory = Directory(
        data=data,
        start=start,
        length=size,
        data_position=data_position or 0,
        base=base,
        may_repeat=not has_position,
        name=details.get("DirName") or info.name,
        tag_name=info.name,
        tag_info=info,
        follows_links=True if "Multi" in details else None,
    )
    reader = details.get("ProcessProc", "") or reader
    process_directory(session, directory, sub_table(info, table), reader)
    session.byte_order = order
    return session.found(info, value, rational=rational) if is_block else None


@dataclass(slots=True)
class _Source:
    """Where a tag comes from, as its reader told, for verbose output."""

    data: bytes | None
    start: int
    size: int | None
    position: int
    index: int | str | None
    extra: str

    def show(
        self,
        verbose: VerboseOutput,
        table: TagTable,
        tag_id: str,
        info: TagInfo | None,
        value: VmValue,
        rational: str | None,
        format_name: str,
        count: int,
    ) -> None:
        if rational is not None:
            value = f"{perl_string(value)} ({rational})"
        verbose.tag(
            tag_id,
            info,
            value,
            table=table,
            data=self.data,
            start=self.start,
            size=self.size,
            position=self.position,
            index=self.index,
            extra=self.extra,
            format_name=format_name,
            count=count,
        )

    def show_unknown(
        self,
        session: Session,
        verbose: VerboseOutput,
        table: TagTable,
        tag_id: str,
        value: VmValue,
        format_name: str,
        count: int,
    ) -> None:
        """Tell about a tag that no table has. It is not stored."""
        rational: str | None = None
        if value is None:
            data = self.data or b""
            size = len(data) if self.size is None else self.size
            if self.start < 0 or self.start + size > len(data):
                session.warn(f"Error extracting value for tag {tag_id}")
                return
            info = new_tag_info(table, tag_id, tag_id)
            value, rational = _value_of(session, info, data, self.start, size, format_name)
            if used := _format_of(info, format_name):
                format_name, count = f"{used}[{(self.size or 0) // FORMAT_SIZES.get(used, 1)}]", 0
        self.show(verbose, table, tag_id, None, value, rational, format_name, count)


def _format_of(info: TagInfo, format_name: str) -> str:
    """Return the format of a value that ``handle_tag`` reads, or an empty string for bytes."""
    wanted = info.text("Format") or info.table.text("FORMAT")
    return wanted or (format_name if format_name in FORMAT_SIZES else "")


def _value_of(
    session: Session, info: TagInfo, data: bytes, start: int, size: int, format_name: str
) -> tuple[VmValue, str | None]:
    wanted = _format_of(info, format_name)
    if not wanted:
        return data[start : start + size].decode("latin-1"), None
    count = info.number("Count") or None
    order = sub_directory_order(info.text("ByteOrder"), data, start, session.byte_order)
    return read_value(data, start, wanted, count, size, order)


def _bytes_of(value: VmValue) -> bytes:
    if isinstance(value, ScalarReferenceValue):
        value = value.value
    return perl_string(value).encode("latin-1", "replace")


def sub_directory_order(wanted: str, data: bytes, start: int, order: ByteOrder) -> ByteOrder:
    """Return the byte order that a SubDirectory asks for."""
    if wanted.lower().startswith("little"):
        return "II"
    if wanted.lower().startswith("big"):
        return "MM"
    if wanted in {"II", "MM"}:
        return "II" if wanted == "II" else "MM"
    if wanted and start + 2 <= len(data):
        # the first word is a small number in the right byte order
        number = get_integer(data, start, 2, order)
        if number & 0xFF00 and number >> 8 > number & 0xFF:
            return "MM" if order == "II" else "II"
    return order


def new_tag(table: TagTable, tag_id: str, name: str, *, unknown: int = 0) -> TagInfo:
    """Add an entry for a tag that the table does not have, as AddTagToTable does."""
    name = upper_first(name)
    if len(name) < 2 or not name[0].isalpha():
        name = f"Tag{name}"
    print_conv = PerlCode("Image::ExifTool::LimitLongValues", "") if unknown else None
    info = new_tag_info(table, tag_id, name, unknown=unknown, print_conv=print_conv)
    table.add(info)
    return info
