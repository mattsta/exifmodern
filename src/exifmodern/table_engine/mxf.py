"""Read MXF video files.

Source: ../exiftool/lib/Image/ExifTool/MXF.pm.
"""

from __future__ import annotations

lazy import re
lazy from collections import Counter
lazy from dataclasses import field

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    VmScalar,
    VmValue,
)
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.charsets import decode_text
lazy from exifmodern.table_engine.directories import Directory, handle_tag, new_tag
lazy from exifmodern.table_engine.file_types import set_file_type
lazy from exifmodern.table_engine.session import Fields, FoundTag, Session
lazy from exifmodern.table_engine.tables import TagInfo, TagTable, new_tag_info, tag_table
lazy from exifmodern.table_engine.values import FileData, Stream, get_integer

_MAIN = "Image::ExifTool::MXF::Main"
_SET_READER = "Image::ExifTool::MXF::ProcessLocalSet"
_START = b"\x06\x0e\x2b\x34\x02\x05\x01\x01\x0d\x01\x02"
_MAX_RUN_IN = 65547
_MAX_UNSIGNED, _MAX_SIGNED = (1 << 64) - 1, (1 << 63) - 1
_MAX_LOADED, _MAX_SHOWN = 10000000, 65536
_MAX_EMPTY_ITEMS = 1000
_BEST_DURATION = "060e2b34.0101.0102.07020201.01030000"
# sets of tags that organizations make for themselves, and those for experiments
_OWN_SET = re.compile(r"060e2b34\.0253\.0101\.0([df])")
_TYPES = frozenset(
    [
        "Alt",
        "Lon",
        "UL",
        "AUID",
        "PackageID",
        "UMID",
        "BatchOfUL",
        "Position",
        "UTF-16",
        "Boolean",
        "ProductVersion",
        "UUID",
        "GUID",
        "StrongReference",
        "VersionType",
        "Hex",
        "StrongReferenceArray",
        "WeakReference",
        "Label",
        "StrongReferenceBatch",
        "Lat",
        "Timestamp",
        "Length",
        "UID",
    ]
)
_RELEASES = ("unknown", "released", "debug", "patched", "beta", "private build")
_DATE_LIMITS = (3000, 12, 31, 24, 59, 59, 249)


@dataclass(slots=True)
class _Object:
    """A set of tags, which refers to others that belong to it."""

    name: str = ""
    references: list[str] = field(default_factory=list)
    tags: list[FoundTag] = field(default_factory=list)
    language: str = ""
    track: str | None = None
    rate: float = 0
    is_done: bool = False


@dataclass(slots=True)
class MxfState:
    """What was read of a file, which gets its order only at the end."""

    # the full keys of tags, by their short ones
    primer: dict[int, str] = field(default_factory=dict)
    objects: dict[str, _Object] = field(default_factory=dict)
    prefaces: list[str] = field(default_factory=list)
    # names of tracks, and how many units a second has in each
    tracks: dict[str, str] = field(default_factory=dict)
    rates: dict[str, float] = field(default_factory=dict)
    # the set that each tag is from, by the order in which it was found
    owners: dict[float, str] = field(default_factory=dict)
    # the time codes that tell the duration best, in the source and elsewhere
    source_time: str = ""
    other_time: str = ""


def read_mxf(session: Session, file: FileData, extension: str) -> bool:
    """Source: sub ProcessMXF."""
    start = file[0:_MAX_RUN_IN].find(_START)
    if start < 0:
        return False
    set_file_type(session, extension)
    session.byte_order = "MM"
    header: Fields = {}
    session.fields["MXFInfo"] = header
    state = session.mxf = MxfState()
    session.set_group1("MXF")
    _read_items(session, file, start, header)
    for preface in state.prefaces:
        _set_groups(state, preface, ["MXF"], Counter(), None, in_source=False)
    _convert_durations(session, state)
    _remove_repeated(session, state)
    session.set_group1("")
    session.mxf = None
    return True


def _read_items(session: Session, file: FileData, start: int, header: Fields) -> None:
    table, stream = tag_table(_MAIN), Stream(file, start)
    header_end, footer, verbose = 0, 0, session.verbose
    while True:
        position = stream.position
        if header_end and position >= header_end:
            if header.get("HeaderType") == "ClosedCompleteHeader" and verbose is None:
                return
            header_end = 0
            if footer > position and (verbose is None or not session.unknown_level):
                if verbose is not None:
                    hint = "Use Unknown option to parse body partitions"
                    verbose.say(f"[Skipping to footer. {hint}]")
                position = stream.position = footer
        key = stream.read(17)
        if len(key) < 17:
            return
        length, count = key[16], 0
        if length >= 0x80:
            count = length & 0x7F
            digits = stream.read(count)
            if len(digits) < count:
                return
            length = int.from_bytes(digits)
        tag = _label(key[:16])
        info = _entry(session, table, tag)
        if verbose is None and (info is None or (info.unknown and not session.unknown_level)):
            if not _skip(stream, length):
                return
            continue
        value: VmValue = None
        if info is not None and not info.unknown and length < _MAX_LOADED:
            if info.name == "Primer" and (size := _number(header, "HeaderSize")):
                if offset := _number(header, "FooterPos"):
                    footer = start + offset
                header_end = position + size
            elif info.has("IsHeader"):
                start = position
            data = stream.read(length)
            if len(data) < length:
                return
            if info.text("Type") in _TYPES:
                value = _value(session, data, info.text("Type"))
        else:
            if info is None:
                number = key[:16].hex()
                info = new_tag_info(table, tag, f"MXF_{number}")
                info.properties["Description"] = f"MXF {number}"
            _mark_binary(info)
            size = min(length, _MAX_SHOWN)
            data = stream.read(size)
            if len(data) < size:
                return
            value = data.decode("latin-1")
            if not _skip(stream, length - size):
                return
        place = position + 17 + count
        handle_tag(
            *(session, table, tag, value),
            data=data,
            size=length,
            data_position=place,
            info=info,
            reader=_SET_READER,
        )


def _skip(stream: Stream, size: int) -> bool:
    """Go on after a value, and return whether that is possible.

    Perl takes a size with more than 64 bits for -1. In a damaged file this finds the next set
    of tags most of the time, where going on after the value would leave nothing to read.
    """
    if size > _MAX_UNSIGNED:
        size = -1
    stream.position += size
    return stream.position <= _MAX_SIGNED


def _entry(session: Session, table: TagTable, tag: str) -> TagInfo | None:
    if entries := table.tags(tag):
        return entries[0]
    match = _OWN_SET.match(tag)
    if match is None or (match[1] == "f" and not session.shows_unknown):
        return None
    name = "UserOrganizationPublicUse" if match[1] == "d" else "Experimental"
    info = new_tag(table, tag, name)
    info.sub_directory = {"TagTable": _MAIN}
    return info


def _number(header: Fields, name: str) -> int:
    value = header.get(name)
    return int(value) if isinstance(value, (int, float)) else 0


def _mark_binary(info: TagInfo) -> None:
    """Show a value of an unknown format as binary data."""
    if info.unknown and not info.has("Format") and info.text("Type") not in _TYPES:
        info.properties.setdefault("Binary", "1")


# --- values ---------------------------------------------------------------------------------------


def _groups_of_digits(data: bytes, sizes: tuple[int, ...], separator: str) -> str:
    parts, position = [], 0
    for size in sizes:
        parts.append(data[position : position + size].hex())
        position += size
    return separator.join(parts)


def _label(data: bytes) -> str:
    """Source: sub UL."""
    return _groups_of_digits(data, (4, 2, 2, 4, 4), ".")


def _identifier(data: bytes) -> str:
    return _groups_of_digits(data, (4, 2, 2, 2, 6), "-")


def _value(session: Session, data: bytes, kind: str) -> VmValue:
    """Source: sub ReadMXFValue."""
    match kind:
        case "UTF-16":
            return decode_text(data.decode("latin-1"), "UTF16", session.byte_order)
        case "ProductVersion":
            numbers = [get_integer(data, at, 2, "MM") for at in range(0, len(data) - 1, 2)]
            *version, release = (numbers + [0] * 5)[:5]
            known = release < len(_RELEASES)
            name = _RELEASES[release] if known else f"unknown {release}"
            return f"{'.'.join(map(str, version))} {name}"
        case "VersionType":
            return ".".join(map(str, data))
        case "Timestamp":
            return _date(data)
        case "Position" | "Length":
            high, low = (data[at : at + 4] for at in (0, 4))
            return ((int.from_bytes(high) << 32) if len(high) == 4 else 0) + (
                int.from_bytes(low) if len(low) == 4 else 0
            )
        case "Boolean":
            return "False" if data == b"\0" else "True"
        case "Alt" | "Lat" | "Lon" if len(data) == 4:
            return _coordinate(data[::-1].hex(), kind)
    if ("Array" in kind or "Batch" in kind) and len(data) > 16:
        return _list(session, data, kind)
    if len(data) == 32:
        first = _groups_of_digits(data, (4, 2, 2, 4), ".")
        return f"{first} {data[12:13].hex()} {data[13:16].hex()} {_identifier(data[16:])}"
    if len(data) == 16:
        if kind in {"UL", "WeakReference"}:
            if not data[0] & 0x80:
                return _label(data)
            # the two halves of a GUID are the other way around here
            data = data[8:] + data[:8]
        return _identifier(data)
    return data.hex()


def _date(data: bytes) -> str:
    numbers = [get_integer(data, 0, 2, "MM"), *data[2:]] if len(data) >= 2 else []
    is_valid = len(numbers) >= len(_DATE_LIMITS) and all(
        number <= limit for number, limit in zip(numbers, _DATE_LIMITS, strict=False)
    )
    if not is_valid:
        return f"Invalid (0x{data.hex()})"
    year, month, day, hour, minute, second, fraction = numbers[:7]
    date = f"{year:04d}:{month:02d}:{day:02d}"
    return f"{date} {hour:02d}:{minute:02d}:{second:02d}.{fraction * 4:03d}"


def _coordinate(digits: str, kind: str) -> str:
    """Convert a number whose first digits tell more than the value."""
    if kind == "Alt":
        if digits[0] in "abc":
            return digits[3:]
        return f"-{digits[3:]}" if digits[0] in "def" else f"{digits} (from earth centre)"
    text = f"{digits[:3]}.{digits[3:]}"
    if text.startswith("f"):
        return f"-{'' if kind == 'Lat' else '1'}{text[1:]}"
    return f"-{text[1:]}" if kind == "Lon" and text.startswith("e") else text


def _list(session: Session, data: bytes, kind: str) -> list[VmScalar]:
    count, size = get_integer(data, 0, 4, "MM"), get_integer(data, 4, 4, "MM")
    if len(data) != 8 + count * size:
        session.warn("Bad array or batch size")
    if size:
        ends = range(8 + size, len(data) + 1, size)
        items = [data[end - size : end] for _item, end in zip(range(count), ends, strict=False)]
    else:
        # these would go on for as long as their number says
        items = [b""] * (count if count <= _MAX_EMPTY_ITEMS else 0)
    if kind.startswith("StrongReference"):
        return [_identifier(item) for item in items]
    if kind == "BatchOfUL":
        return [perl_string(_value(session, item, "UL")) for item in items]
    return [item.decode("latin-1") for item in items]


# --- sets of tags ---------------------------------------------------------------------------------


def process_primer(session: Session, directory: Directory, _table: TagTable) -> bool:
    """Read the list of short keys. Source: sub ProcessPrimer."""
    data, state = directory.data, session.mxf
    if state is None or len(data) <= 8:
        return False
    count, size = get_integer(data, 0, 4, "MM"), get_integer(data, 4, 4, "MM")
    if size < 18:
        return False
    verbose = session.verbose
    if verbose is not None:
        verbose.directory("MXF Primer", count)
    for index, position in zip(range(count), range(8, len(data) - size + 1, size), strict=False):
        key = get_integer(data, position, 2, "MM")
        label = state.primer[key] = _label(data[position + 2 : position + 18])
        if verbose is not None:
            verbose.say(f"  | {f'{index})':<3} 0x{key:04x} => '{label}'")
    return True


def process_local_set(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: sub ProcessLocalSet."""
    data, state = directory.data, session.mxf
    if state is None:
        return False
    if session.verbose is not None:
        session.verbose.directory("MXF LocalSet", size=len(data))
    found = _Object(name=directory.name)
    instance = text_language = ""
    position = 0
    while position + 4 < len(data):
        key, length = (get_integer(data, position + at, 2, "MM") for at in (0, 2))
        position += 4
        if position + length > len(data):
            break
        tag, extra = state.primer.get(key, ""), f", Local 0x{key:04x}"
        if not table.tags(tag):
            tag, extra = str(key), ", NOT IN PRIMER!"
        entries = table.tags(tag)
        kind = entries[0].text("Type") if entries else ""
        choice = session.choose(table, tag)
        info = choice if isinstance(choice, TagInfo) else None
        value: VmValue = None
        if kind in _TYPES:
            value = _value(session, data[position : position + length], kind)
            if kind.startswith("StrongReference"):
                found.references += map(str, value if isinstance(value, list) else [value])
            if entries[0].name == "InstanceUID":
                instance = str(value)
                known = state.objects.get(instance)
                text_language = "" if known is None else known.language
            elif kind == "UTF-16" and text_language:
                info = _in_language(entries[0], text_language)
        if info is not None:
            _mark_binary(info)
        if info is not None or session.verbose is not None:
            place = directory.data_position
            stored = handle_tag(
                *(session, table, tag, value),
                data=data,
                start=position,
                size=length,
                data_position=place,
                info=info,
                reader=_SET_READER,
                extra=extra,
            )
            if stored is not None:
                _note_tag(state, found, session.tags[stored])
        position += length
    if instance:
        _add_object(state, instance, found)
    return True


def _in_language(info: TagInfo, code: str) -> TagInfo:
    return info.in_language(code)


def _note_tag(state: MxfState, found: _Object, tag: FoundTag) -> None:
    found.tags.append(tag)
    if tag.info.has("IsDuration"):
        return
    if tag.info.has("LanguageCode"):
        found.language = perl_string(tag.raw)
    elif tag.info.name == "EditRate":
        found.rate = _float(tag.raw)
    elif tag.info.name.endswith("TrackID"):
        found.track = perl_string(tag.raw)
        state.tracks.setdefault(found.track, f"Track{len(state.tracks) + 1}")


def _float(value: VmValue) -> float:
    try:
        return float(perl_string(value))
    except ValueError:
        return 0


def _add_object(state: MxfState, instance: str, found: _Object) -> None:
    """Add a set of tags to what is known of the object that it describes."""
    known = state.objects.setdefault(instance, found)
    if known is not found:
        known.references += found.references
        known.tags += found.tags
        known.name = found.name
        known.track = known.track if found.track is None else found.track
        known.rate = found.rate or known.rate
        known.language = found.language or known.language
    state.owners |= {tag.order: instance for tag in found.tags}
    if known.language:
        # the texts of all objects that belong to this one are in the same language
        for reference in known.references:
            inner = state.objects.setdefault(reference, _Object(name="XXX"))
            inner.language = known.language
    if found.name == "Preface":
        state.prefaces.append(instance)


# --- at the end -----------------------------------------------------------------------------------


def _set_groups(
    state: MxfState,
    instance: str,
    path: list[str],
    names: Counter[str],
    track: str | None,
    *,
    in_source: bool,
) -> None:
    """Name the groups of tags after their tracks. Source: sub SetGroups."""
    item = state.objects.get(instance)
    if item is None or item.is_done:
        return
    item.is_done = True
    track = track if item.track is None else item.track
    group = "" if track is None else state.tracks.get(track, "")
    if track is not None:
        if item.rate:
            state.rates[group] = item.rate
        if item.name == "TimecodeComponent":
            if in_source:
                state.source_time = instance
            else:
                state.other_time = instance
    in_source = in_source or item.name == "SourcePackage"
    names[item.name] += 1
    path = [*path, f"{item.name}{names[item.name]}"]
    for tag in item.tags:
        tag.group1 = group or tag.group1
        tag.path = "-".join(path)
    inner_names: Counter[str] = Counter()
    for reference in item.references:
        _set_groups(state, reference, path, inner_names, track, in_source=in_source)


def _convert_durations(session: Session, state: MxfState) -> None:
    """Convert units of time to seconds. Source: sub ConvertDurations."""
    for tag in session.tags.values():
        if tag.info.has("IsDuration") and (rate := state.rates.get(tag.group1)):
            tag.raw = _float(tag.raw) / rate


def _remove_repeated(session: Session, state: MxfState) -> None:
    """Keep the last of each tag of an object, which the footer has again."""
    best = state.source_time or state.other_time
    seen: set[tuple[str, str]] = set()
    for key, tag in sorted(session.tags.items(), key=lambda item: item[1].order, reverse=True):
        instance = state.owners.get(tag.order)
        if instance is None:
            continue
        name = key.partition(" ")[0]
        if (name, instance) in seen:
            session.remove(key)
            continue
        seen.add((name, instance))
        if name == "Duration" and instance == best:
            handle_tag(session, tag_table(_MAIN), _BEST_DURATION, tag.raw)
