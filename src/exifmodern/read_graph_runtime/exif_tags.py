"""Add the tags of an EXIF block, its maker notes, and the Composite tags to a read graph."""

from __future__ import annotations

lazy import codecs
lazy import re
lazy import struct
lazy import time
lazy from collections.abc import Callable, Iterable, Mapping
lazy from contextlib import suppress
lazy from dataclasses import field, replace
lazy from functools import partial
lazy from pathlib import Path

lazy from exifmodern.exiftool_compat.core import convert_file_size
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.perl_text import readable, words
lazy from exifmodern.read_graph_runtime.models import (
    BinaryTagListValue,
    BinaryTagValue,
    ReadGraphRuntimeOptions,
    ReadTag,
    StructuredData,
    StructureValue,
    TagProvenance,
    TagValue,
    file_number,
)
lazy from exifmodern.read_graph_runtime.tags_by_name import (
    add_file_tags,
    add_program_tags,
)
lazy from exifmodern.read_graph_runtime.wanted_tags import WantedTags
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ArrayReferenceValue,
    HashReferenceValue,
    ScalarReferenceValue,
    VmValue,
)
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.charsets import recode_text
lazy from exifmodern.table_engine.composites import (
    build_composite_tags,
    build_tags_of_several_files,
)
lazy from exifmodern.table_engine.directories import Directory, process_directory
lazy from exifmodern.table_engine.file_types import (
    ONLY_NAME,
    ONLY_TYPE,
    TEST_LENGTH,
    TYPES_FOR_READERS,
    TypeIsKnownError,
    candidate_types,
    file_extension,
    is_known_by_name,
    set_file_type,
    types_of_extension,
    unreadable_reason,
)
lazy from exifmodern.table_engine.geolocation_tags import add_geolocation_tags
lazy from exifmodern.table_engine.session import FoundTag, Session
lazy from exifmodern.table_engine.structures import from_vm_value
lazy from exifmodern.table_engine.tables import (
    TagInfo,
    general_group,
    tag_table,
    value_before_printing,
)
lazy from exifmodern.table_engine.tiff import process_tiff
lazy from exifmodern.table_engine.values import FileContent, FileData, StructureItem
lazy from exifmodern.table_engine.verbose import VerboseOutput
lazy from exifmodern.table_engine.whole_files import (
    read_after_unknown_header,
    read_inner_file,
    whole_file_reader,
)
lazy from exifmodern.table_engine.xmp import scan_for_xmp

TAG_TABLE_SOURCE = "exiftool-tag-table"
_BLOCK_SOURCE = "metadata-block"
UNKNOWN_TAG_SOURCE = "jpeg-app1-tiff-dynamic-unknown"
_INTEGER_RE = re.compile(r"-?[1-9][0-9]{0,14}|0")
# JSON output has numbers with more decimals than this in quotes
_NUMBER_RE = re.compile(r"-?(?:0|[1-9][0-9]*)\.[0-9]{1,16}")
_FRACTION_RE = re.compile(r"(\d+)/([1-9]\d*)")
_DUPLICATE_KEY_RE = re.compile(r" \((\d+)\)$")
_SIZE_ONLY_RE = re.compile(r"Binary data ([0-9]+) bytes")
_OPTIONS_FOR_TAGS_BY_NAME = (
    *("RequestTags", "RequestAll", "SystemTags"),
    *("MDItemTags", "XAttrTags"),
)
# what readers raise if data is not as its format requires
DAMAGED_FILE_ERRORS = (
    ArithmeticError,
    LookupError,
    RecursionError,
    SyntaxError,  # includes xml.etree.ElementTree.ParseError
    ValueError,
    struct.error,
)
# an option that ExifTool does not have, to find out where they come from
RAISE_EXCEPTIONS = "RaiseExceptions"
_TYPE_TAGS = frozenset({"FileType", "FileTypeExtension", "MIMEType", "ExifByteOrder"})
_MAKE_AND_MODEL = {"Make": "Make", "Model": "Model"}


@dataclass(slots=True)
class PrintedText:
    """What ExifTool prints while it reads a file, before its tags."""

    # is told what is read
    verbose: VerboseOutput | None = None
    # what a reader prints itself, because of the option PrintCSV
    lines: list[str] = field(default_factory=list)
    # the page of the option HtmlDump, and how that calls the file
    page: str = ""
    file_name: str = ""


def read_whole_file(
    tags: list[ReadTag],
    file: FileData,
    name: str,
    options: ReadGraphRuntimeOptions,
    printed: PrintedText | None = None,
) -> tuple[list[ReadTag], Callable[[], Session]]:
    """Return ``tags`` with those of a file, and a function that returns the session.

    ``name`` is the file's name, whose extension tells some types apart.
    """
    printed = PrintedText() if printed is None else printed
    session, originals = _whole_file_session(tags, file, name, options, printed)

    def open_session() -> Session:
        return _with_shown_system_tags(session, originals)

    return _tags_in_order(session, originals, options.wanted_tags), open_session


def whole_file_tags(
    tags: list[ReadTag], file: FileData, name: str, options: ReadGraphRuntimeOptions
) -> list[ReadTag]:
    """Return ``tags`` with those of a file."""
    return read_whole_file(tags, file, name, options)[0]


def whole_file_session(
    tags: list[ReadTag], file: FileData, name: str, options: ReadGraphRuntimeOptions
) -> Session:
    """Return the session that has read a file, for those who need the tags as ExifTool has them."""
    return _with_shown_system_tags(*_whole_file_session(tags, file, name, options, PrintedText()))


def _with_shown_system_tags(session: Session, originals: dict[int, ReadTag]) -> Session:
    """Let the session show the tags of the file system as they are printed."""
    for tag in session.tags.values():
        original = originals.get(id(tag))
        if original is not None and original.provenance.source == "filesystem":
            value, _ = session.value_and_print(tag)
            tag.converted = value, _engine_value(_shown_system_tag(session, original).value)
    return session


def _whole_file_session(
    tags: list[ReadTag],
    file: FileData,
    name: str,
    options: ReadGraphRuntimeOptions,
    printed: PrintedText,
) -> tuple[Session, dict[int, ReadTag]]:
    """Read a file. Also return the tags that others have read, by the identity of ours."""
    extension = file_extension(name)
    fast_level = options.fast_level
    if fast_level >= ONLY_NAME:
        types = types_of_extension(extension)
        return _session_of_type(tags, types[0] if types else "", extension, options, printed, file)
    only_type = fast_level == ONLY_TYPE
    session: Session | None = None
    originals: dict[int, ReadTag] = {}
    for file_type in candidate_types(file[0:TEST_LENGTH], extension, by_signature=only_type):
        if only_type and file_type not in TYPES_FOR_READERS:
            return _session_of_type(tags, file_type, extension, options, printed, file)
        reader = whole_file_reader(file_type)
        if session is None:
            session = _file_session(tags, originals, file, options, printed)
        session.try_type(file_type)
        try:
            if reader is None:
                _tell_only_type(session, extension)
                is_read = True
            else:
                is_read = reader(session, file, extension)
        except TypeIsKnownError:
            is_read = True
        except DAMAGED_FILE_ERRORS as error:
            _warn_of_exception(session, error)
            is_read = True
        if is_read:
            _finish(session, printed)
            return session, originals
    is_known = is_known_by_name(extension)
    if only_type and is_known:
        return _session_of_type(tags, extension, extension, options, printed, file)
    if session is None:
        session = _file_session(tags, originals, file, options, printed)
    if is_known:
        session.try_type(extension)
        _tell_only_type(session, extension)
    elif not read_after_unknown_header(session, file, extension):
        if only_type:
            return _session_of_type(tags, "", extension, options, printed, file)
        _add_reason(session, file, name)
    _finish(session, printed)
    return session, originals


def _tell_only_type(session: Session, extension: str) -> None:
    """Add the type of a file of which ExifTool knows the name, and no more."""
    set_file_type(session, extension)
    session.warn("Unsupported file type")


def _file_session(
    tags: list[ReadTag],
    originals: dict[int, ReadTag],
    file: FileData,
    options: ReadGraphRuntimeOptions,
    printed: PrintedText,
) -> Session:
    session = Session(
        file_type="", tiff_type="", file=file, byte_order="MM", options=options.engine_options
    )
    _adopt(session, originals, tags)
    session.verbose, session.printed_lines = printed.verbose, printed.lines
    return session


def directory_session(tags: list[ReadTag], options: ReadGraphRuntimeOptions) -> Session:
    """Return a session with what is known of a directory of the file system."""
    return _session_without_content(tags, {}, options, PrintedText(), _TAGS_OF_DIRECTORY)


def _session_without_content(
    tags: list[ReadTag],
    originals: dict[int, ReadTag],
    options: ReadGraphRuntimeOptions,
    printed: PrintedText,
    extra: Mapping[str, str],
) -> Session:
    session = Session(file_type="", tiff_type="", options=options.engine_options)
    _adopt(session, originals, tags)
    session.verbose = printed.verbose
    for name, value in extra.items():
        session.add_extra_tag(name, value)
    if session.has_option("Composite"):
        build_composite_tags(session)
    return session


def tags_of_several_files(session: Session, others: Mapping[str, Session]) -> list[ReadTag]:
    """Return new Composite tags that need tags of other files, by the groups of these."""
    keys = build_tags_of_several_files(session, others)
    tags = [_read_tag(session, session.tags[key], key) for key in keys]
    return [tag for tag in tags if tag is not None]


def read_directory(
    tags: list[ReadTag], options: ReadGraphRuntimeOptions, printed: PrintedText
) -> tuple[list[ReadTag], Callable[[], Session]]:
    """Return the tags of a directory, as ``read_whole_file`` does."""
    return _read_without_content(tags, options, printed, _TAGS_OF_DIRECTORY)


def read_closed_file(
    tags: list[ReadTag], options: ReadGraphRuntimeOptions, printed: PrintedText
) -> tuple[list[ReadTag], Callable[[], Session]]:
    """Return the tags of a file that cannot be opened."""
    return _read_without_content(tags, options, printed, {"Error": "Error opening file"})


def _read_without_content(
    tags: list[ReadTag],
    options: ReadGraphRuntimeOptions,
    printed: PrintedText,
    extra: Mapping[str, str],
) -> tuple[list[ReadTag], Callable[[], Session]]:
    originals: dict[int, ReadTag] = {}
    session = _session_without_content(tags, originals, options, printed, extra)
    tags = _tags_in_order(session, originals, options.wanted_tags)
    return tags, partial(_with_shown_system_tags, session, originals)


_TAGS_OF_DIRECTORY = {"FileType": "DIR", "FileTypeExtension": ""}


def _add_reason(session: Session, file: FileData, name: str) -> None:
    """Add an error that tells why a file cannot be read."""
    session.path.clear()
    is_fast = session.fast_level > 0
    reason = unreadable_reason(file, file_extension(name), is_fast=is_fast)
    session.add_extra_tag("Error", reason)


def tags_by_name(
    path: Path, options: ReadGraphRuntimeOptions, verbose: VerboseOutput | None = None
) -> tuple[list[ReadTag], ...]:
    """Return tags about the program and about a file that were asked for by name."""
    session = Session(file_type="", tiff_type="", options=options.engine_options)
    # most of the time there is nothing to look for
    if not any(session.has_option(name) for name in _OPTIONS_FOR_TAGS_BY_NAME):
        return [], []
    add_program_tags(session, file_number.get())
    program_tags = _read_tags(session)
    session.tags.clear()
    add_file_tags(session, path, verbose)
    return program_tags, _read_tags(session)


def _read_tags(session: Session) -> list[ReadTag]:
    tags = (_read_tag(session, tag) for tag in session.tags.values())
    return [tag for tag in tags if tag is not None]


def _session_of_type(
    tags: list[ReadTag],
    file_type: str,
    extension: str,
    options: ReadGraphRuntimeOptions,
    printed: PrintedText,
    file: FileData,
) -> tuple[Session, dict[int, ReadTag]]:
    """Return ``tags`` with the type of a file that is not read, or an error without one."""
    session = Session(file_type=file_type, tiff_type="", file=file, options=options.engine_options)
    originals: dict[int, ReadTag] = {}
    _adopt(session, originals, tags)
    session.verbose = printed.verbose
    if file_type:
        with suppress(TypeIsKnownError):
            set_file_type(session, extension)
    elif options.fast_level == ONLY_TYPE:
        session.add_extra_tag("Error", unreadable_reason(file, extension, is_fast=True))
    else:
        session.add_extra_tag("Error", "Unknown file type")
    _finish(session, printed)
    return session, originals


def _finish(session: Session, printed: PrintedText | None = None) -> None:
    """Add the Composite tags, and others that need all that was found."""
    if (
        session.has_option("ScanForXMP")
        and session.file is not None
        and not session.fast_level
        and "FoundXMP" not in session.fields
    ):
        scan_for_xmp(session, session.file)
    session.path.clear()
    session.add_exif_block()
    session.add_image_hash()
    if session.validation is not None and session.fast_level <= ONLY_NAME:
        session.validation.finish()
    if session.has_option("Geolocation"):
        add_geolocation_tags(session)
    if session.fast_level <= ONLY_NAME and session.has_option("Composite"):
        build_composite_tags(session)
    for finish in session.at_end:
        finish(session)
    if session.page is not None and printed is not None:
        printed.page = session.page.finish(printed.file_name)
    if session.has_option("ExtractEmbedded") and "ResourceForkSize" in session.tags:
        _read_resource_fork(session)
    if session.has_option("RequestAll") or session.is_requested("ProcessingTime"):
        session.path.clear()
        session.add_extra_tag("ProcessingTime", time.perf_counter() - session.started)


def _read_resource_fork(session: Session) -> None:
    """Read the second part of a file on macOS, as a document of its own."""
    fork = session.file.resource_fork() if isinstance(session.file, FileContent) else None
    if fork is None:
        session.warn("Error opening resource fork")
        return
    try:
        with session.new_document():
            session.fields["IN_RESOURCE"] = "1"
            read_inner_file(session, fork)
    except DAMAGED_FILE_ERRORS as error:
        _warn_of_exception(session, error)


def _tags_in_order(
    session: Session, originals: dict[int, ReadTag], wanted: WantedTags
) -> list[ReadTag]:
    """Return the tags that are wanted, in the order in which they were found."""
    result = []
    # a conversion may add a warning, which comes too late to be shown, as in ExifTool
    found = list(session.tags.items())
    # copies that are only shown if the main tag of their name has no value
    repeated: dict[str, list[tuple[str, FoundTag]]] = {}
    without_value: set[str] = set()
    for key, tag in found:
        if not wanted.includes(key, tag):
            continue
        name, is_copy, _number = key.partition(" (")
        first = session.tags.get(name) if is_copy and name not in without_value else None
        if first is not None and wanted.repeats(tag, first):
            repeated.setdefault(name, []).append((key, tag))
            continue
        # ExifTool does not convert those that it does not print
        is_hidden = " (" in key and not session.has_option("Duplicates")
        session.mutes_conversions = is_hidden
        try:
            read_tag: ReadTag | None
            if original := originals.get(id(tag)):
                if original.provenance.source == "filesystem":
                    original = _shown_system_tag(session, original)
                read_tag = _numbered(original, key, session)
            else:
                read_tag = _read_tag(session, tag, key, has_text=wanted.has_text)
        except DAMAGED_FILE_ERRORS as error:
            # the others are fine, and the loop goes on to this warning
            count = len(session.tags)
            _warn_of_exception(session, error, tag.info.name)
            found.extend(list(session.tags.items())[count:])
            continue
        if read_tag is None:
            without_value.add(key)
            found.extend(repeated.pop(key, ()))
        else:
            result.append((tag.order, read_tag))
    result.sort(key=lambda item: item[0])
    return [
        replace(tag, lacks_original=True) if tag.is_duplicate and tag.name in without_value else tag
        for _order, tag in result
    ]


def _warn_of_exception(session: Session, error: Exception, tag_name: str = "") -> None:
    """Go on with what was found, if a reader or a conversion met data that it does not expect."""
    if session.has_option(RAISE_EXCEPTIONS):
        raise error
    place = f"{tag_name}: " if tag_name else ""
    session.warn(f"File format error ({place}{type(error).__name__}: {error})")


def _shown_system_tag(session: Session, tag: ReadTag) -> ReadTag:
    """Print a file's name, dates and size as the options ask for."""
    if tag.name.endswith("Date") and isinstance(tag.value, str):
        shown = session.shown_date(tag.value)
        text = "" if shown is None else readable(shown)
        return replace(tag, value=text, numeric_value=tag.value)
    if tag.name in {"FileName", "Directory"} and isinstance(tag.value, str):
        charset = session.option("Charset")
        if not (charset and session.has_option("CharsetFileName")) or tag.value.isascii():
            return tag
        return replace(
            tag, value=readable(recode_text(words(tag.value), "UTF8", str(charset), "MM"))
        )
    size = tag.numeric_value
    if tag.name == "FileSize" and isinstance(size, int) and session.option("ByteUnit") == "Binary":
        return replace(tag, value=str(convert_file_size(size, "Binary")))
    return tag


def _copy_number(key: str) -> int:
    """Return 2 for ``Name (2)``, a tag that another of the same name takes precedence over."""
    match = _DUPLICATE_KEY_RE.search(key) if key.endswith(")") else None
    return 0 if match is None else int(match[1])


def _numbered(tag: ReadTag, key: str, session: Session) -> ReadTag:
    """Give a tag of another reader its number as a copy, which is its group in family 4."""
    copy, priority = _copy_number(key), session.priority_of(key)
    provenance = tag.provenance
    if copy != (provenance.duplicate_instance_ordinal or 0):
        provenance = replace(
            provenance,
            family_4_instance_group=f"Copy{copy}" if copy else "",
            duplicate_instance_ordinal=copy,
        )
    elif tag.priority == priority and tag.is_duplicate == bool(copy):
        return tag
    return replace(tag, provenance=provenance, is_duplicate=bool(copy), priority=priority)


def _read_block(session: Session, block: ReadTag) -> None:
    assert isinstance(block.value, BinaryTagValue)
    offset, data = int(block.provenance.tag_id or 0), block.value.data
    directory = Directory(
        data=data, length=len(data), base=offset, name="" if block.name == "EXIF" else block.name
    )
    table = tag_table(block.provenance.table_name)
    if block.name == "EXIF":
        process_tiff(session, directory, table)
    else:
        process_directory(session, directory, table)


def _adopt(session: Session, originals: dict[int, ReadTag], tags: Iterable[ReadTag]) -> None:
    for tag in tags:
        provenance = tag.provenance
        if provenance.source == _BLOCK_SOURCE:
            _read_block(session, tag)
            continue
        if (
            isinstance(tag.value, list)
            and len(tag.value) == 1
            and "::XMP::" in provenance.table_name
        ):
            # a list with one item is no list to ExifTool
            tag = replace(tag, value=tag.value[0])
        printed = _engine_value(tag.value)
        number = _numeric_value(tag)
        value = printed if number is None else _engine_value(number)
        if number is not None and number != tag.value:
            tag = replace(tag, numeric_value=number)
        if tag.name in _TYPE_TAGS and session.path and session.has_option("SavePath"):
            provenance = replace(provenance, family_5_group=session.path[0])
            tag = replace(tag, provenance=provenance)
        groups = (
            provenance.family_0_group
            or general_group(provenance.table_name, tag.name)
            or provenance.group,
            provenance.family_1_group or provenance.group,
            provenance.family_2_group or "Other",
        )
        document = (provenance.family_3_group or "").removeprefix("Doc")
        if document[:1].isdigit():
            session.fields["DOC_NUM"] = document
        found = session.adopt(tag.name, value, printed, groups, provenance.table_name)
        session.fields.pop("DOC_NUM", None)
        if found is not None:
            if provenance.family_0_group is None:
                provenance = replace(provenance, family_0_group=groups[0], family_1_group=groups[1])
                tag = replace(tag, provenance=provenance)
            originals[id(found)] = tag
        if tag.name in _MAKE_AND_MODEL and not session.text(tag.name):
            session.fields[tag.name] = perl_string(value) if isinstance(value, str) else ""


def _numeric_value(tag: ReadTag) -> TagValue:
    """Return the value that Composite tags need, if a reader gives only a tag's text."""
    if tag.numeric_value is not None or not isinstance(tag.value, str):
        return tag.numeric_value
    if tag.name == "FileTypeExtension":
        return tag.value.upper()
    if fraction := _FRACTION_RE.fullmatch(tag.value):
        return int(fraction[1]) / int(fraction[2])
    return value_before_printing(tag.provenance.table_name, tag.name, tag.value)


def _read_tag(
    session: Session, tag: FoundTag, key: str = "", *, has_text: bool = True
) -> ReadTag | None:
    """Convert a tag. ``key`` tells whether it is a copy, as for ``_numbered``."""
    text: TagValue
    number: TagValue
    keeps_bytes = session.has_option(KEEP_BYTES)
    if tag.structure is None:
        if has_text:
            value, printed = session.value_and_print(tag)
        else:
            value = printed = session.number_of(tag)
        if printed is None:
            return None
        if isinstance(printed, HashReferenceValue):
            text = number = _public_structure(from_vm_value(printed), keeps_bytes=keeps_bytes)
        else:
            text = _public_value(printed, keeps_bytes=keeps_bytes)
            # most tags have no PrintConv, and an image is large
            number = text if value is printed else _public_value(value, keeps_bytes=keeps_bytes)
    else:
        value_of_fields, printed_fields = session.structure_and_print(tag)
        text = _public_structure(printed_fields, keeps_bytes=keeps_bytes)
        number = _public_structure(value_of_fields, keeps_bytes=keeps_bytes)
    info, table = tag.info, tag.info.table
    # the prefix of a namespace may have any characters
    group1 = tag.group1 if tag.group1.isascii() else _text(tag.group1, keeps_bytes=keeps_bytes)
    is_unknown_ifd_tag = bool(info.unknown) and table.group(0) == "EXIF"
    copy = _copy_number(key)
    return ReadTag(
        name=info.name,
        value=text,
        provenance=TagProvenance(
            group=group1,
            table_name=table.name,
            tag_id=_tag_id_of(info),
            source=UNKNOWN_TAG_SOURCE if is_unknown_ifd_tag else TAG_TABLE_SOURCE,
            family_0_group=tag.group0,
            family_1_group=group1,
            family_2_group=tag.group2,
            family_3_group=f"Doc{tag.document}" if tag.document else None,
            family_4_instance_group=f"Copy{copy}" if copy else None,
            duplicate_instance_ordinal=copy or None,
            # names of these two are only groups if they were asked for
            family_5_group=(tag.path or None) if session.has_option("SavePath") else None,
            family_6_group=(tag.format or None) if session.has_option("SaveFormat") else None,
            language=info.text("LangCode") or None,
        ),
        schema=None,
        numeric_value=None if number == text else number,
        is_duplicate=bool(copy),
        priority=session.priority_of(key),
        is_protected=info.has("Protected"),
        description=info.text("Description"),
        table_index=info.index,
        stored=tag.stored,
        rational=tag.rational if session.has_option("SaveBin") else None,
    )


# --- values ---------------------------------------------------------------------------


def _tag_id_of(info: TagInfo) -> str:
    if info.tag_id.isdigit():
        return info.text("KeysID") or f"0x{int(info.tag_id):04x}"
    tag_id = info.text("KeysID") or info.tag_id
    try:
        return tag_id.encode("latin-1").decode("utf-8")
    except UnicodeError:
        return tag_id


def _question_mark(error: UnicodeError) -> tuple[str, int]:
    """Replace each byte that is not valid UTF-8, as ExifTool's FixUTF8 does."""
    assert isinstance(error, UnicodeDecodeError)
    return "?", error.start + 1


# an option of our own: text output has the bytes of text that is not UTF-8, as in ExifTool
KEEP_BYTES = "KeepBytes"
TEXT_ERRORS = "exifmodern.question-mark"
codecs.register_error(TEXT_ERRORS, _question_mark)


def _text(value: str, *, keeps_bytes: bool = False) -> str:
    """Return text. What is not UTF-8 becomes surrogates that stand for the bytes, or marks."""
    errors = "surrogateescape" if keeps_bytes else TEXT_ERRORS
    try:
        return value.encode("latin-1").decode("utf-8", errors)
    except UnicodeEncodeError:
        return value


def _public_value(value: VmValue, *, keeps_bytes: bool = False) -> TagValue:
    if isinstance(value, (list, ArrayReferenceValue)):
        items = value if isinstance(value, list) else value.values
        if any(isinstance(item, ArrayReferenceValue) for item in items):
            return _public_structure([*map(_nested, items)], keeps_bytes=keeps_bytes)
        if any(isinstance(item, ScalarReferenceValue) for item in items):
            return BinaryTagListValue(
                tuple(
                    _binary_value(perl_string(item.value).encode("latin-1", "replace"))
                    if isinstance(item, ScalarReferenceValue)
                    else _text(perl_string(item), keeps_bytes=keeps_bytes)
                    for item in items
                )
            )
        return [_text(perl_string(item), keeps_bytes=keeps_bytes) for item in items]
    if isinstance(value, ScalarReferenceValue):
        data = perl_string(value.value)
        if match := _SIZE_ONLY_RE.fullmatch(data):
            return BinaryTagValue(b"", reported_size=int(match[1]))
        return _binary_value(data.encode("latin-1", "replace"))
    if value is None or isinstance(value, HashReferenceValue):
        return None
    text = _text(perl_string(value), keeps_bytes=keeps_bytes)
    # A number has the type of one if it prints the same. "0100" and "14.0" stay text.
    if _INTEGER_RE.fullmatch(text):
        return int(text)
    if _NUMBER_RE.fullmatch(text) and perl_string(float(text)) == text:
        return float(text)
    return text


def _nested(item: VmValue) -> StructureItem:
    """Return an item of a list that has other lists in it."""
    if isinstance(item, ArrayReferenceValue):
        return [*map(_nested, item.values)]
    return [*item] if isinstance(item, list) else item


def _public_structure(value: StructureItem, *, keeps_bytes: bool) -> TagValue:
    content = _structured_data(value, keeps_bytes=keeps_bytes)
    return StructureValue(content) if isinstance(content, (dict, list)) else content


def _structured_data(value: StructureItem, *, keeps_bytes: bool) -> StructuredData:
    if isinstance(value, dict):
        return {
            _text(name): _structured_data(item, keeps_bytes=keeps_bytes)
            for name, item in value.items()
        }
    if isinstance(value, list):
        return [_structured_data(item, keeps_bytes=keeps_bytes) for item in value]
    result = _public_value(value, keeps_bytes=keeps_bytes)
    if isinstance(result, (list, BinaryTagListValue, StructureValue)):
        return None
    return result


def _binary_value(data: bytes) -> BinaryTagValue:
    if data.startswith(b"\xff\xd8\xff"):
        return BinaryTagValue(data, media_type="image/jpeg", file_extension="jpg")
    if data[:4] in {b"II*\0", b"MM\0*"}:
        return BinaryTagValue(data, media_type="image/tiff", file_extension="tif")
    return BinaryTagValue(data)


def _engine_value(value: TagValue) -> VmValue:
    if isinstance(value, str):
        return value.encode("utf-8", "surrogatepass").decode("latin-1")
    if isinstance(value, BinaryTagValue):
        return ScalarReferenceValue(value.data.decode("latin-1"))
    if isinstance(value, list):
        return [
            item.encode("utf-8", "surrogatepass").decode("latin-1")
            if isinstance(item, str)
            else item
            for item in value
        ]
    return value if isinstance(value, (int, float)) else None
