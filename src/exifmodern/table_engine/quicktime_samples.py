"""Metadata that a track stores in its samples, such as that of each frame of a CR3 file.

Source: ../exiftool/lib/Image/ExifTool/QuickTimeStream.pl, subs ParseTag and ProcessSamples,
and Canon.pm, subs ProcessCTMD and ProcessExifInfo.
"""

from __future__ import annotations

lazy import re
lazy import struct
lazy from collections.abc import Iterator
lazy from contextlib import contextmanager
lazy from dataclasses import field

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import to_integer
lazy from exifmodern.table_engine.directories import Directory, handle_tag
lazy from exifmodern.table_engine.free_gps import read_free_gps
lazy from exifmodern.table_engine.h264 import read_h264
lazy from exifmodern.table_engine.quicktime import escaped_tag, marked_tag, printable_tag
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import (
    TagInfo,
    TagTable,
    new_tag_info,
    tag_name,
    tag_table,
)
lazy from exifmodern.table_engine.timed_metadata import (
    MILES_PER_HOUR,
    start_document,
    store,
    store_estimated_date,
)
lazy from exifmodern.table_engine.timed_text import read_text
lazy from exifmodern.table_engine.values import FileData, get_integer, read_value

_STREAM_TABLE = "Image::ExifTool::QuickTime::Stream"
_KEY_FORMATS = {
    1: "string",
    23: "float",
    24: "double",
    65: "int8s",
    66: "int16s",
    67: "int32s",
    70: "float",
    71: "float",
    72: "float",
    74: "int64s",
    75: "int8u",
    76: "int16u",
    77: "int32u",
    78: "int64u",
    79: "float",
    80: "float",
}
_HANDLERS_WITH_FORMATS = frozenset({"meta", "data", "sbtl", "ctbx"})


@dataclass(slots=True)
class SampleTables:
    """Where the samples of the current track are."""

    is_wanted: bool = False
    # whether the digest of images and sound is wanted
    is_hashed: bool = False
    # whether the samples of a video track are JPEG images
    has_jpeg: bool = False
    # None if the track has no such table
    sizes: list[int] | None = None
    chunk_offsets: list[int] | None = None
    # first chunk, samples in each chunk, and description, for each run of chunks
    chunk_runs: list[tuple[int, int, int]] = field(default_factory=list)
    # number of samples and their duration, for each run of samples
    time_runs: list[tuple[int, int]] = field(default_factory=list)
    keys: dict[bytes, TimedKey] = field(default_factory=dict)
    # where the samples are, for an atom that tells just that
    places: list[tuple[int, int]] = field(default_factory=list)
    # how H.264 video is stored
    video_settings: bytes = b""

    def add(self, session: Session, tag: str, data: bytes) -> None:
        """Read one of the tables. Source: sub ParseTag."""
        if tag == "avcC" and len(data) >= 7:
            self.video_settings = data
        if len(data) <= 8:
            return
        count = int.from_bytes(data[4:8])
        match tag:
            case "gps ":
                count = min(count, (len(data) - 8) // 8)
                self.places = [struct.unpack_from(">2I", data, 8 + i * 8) for i in range(count)]
            case "stsz" | "stz2" if len(data) >= 12:
                if int.from_bytes(data[8:12]) > _MAX_SAMPLES:
                    message = "Maximum sample count exceeded. Not extracting timed metadata"
                    session.warn(message)
                    self.sizes = []
                else:
                    self.sizes = sample_sizes(tag, data)
            case "stco":
                self.chunk_offsets = table_numbers(data, 8, 4, count)
            case "co64":
                self.chunk_offsets = table_numbers(data, 8, 8, count)
            case "stsc" if len(data) >= 8 + count * 12:
                self.chunk_runs = [
                    struct.unpack_from(">3I", data, 8 + i * 12) for i in range(count)
                ]
            case "stts" if len(data) >= 8 + count * 8:
                self.time_runs = [struct.unpack_from(">2I", data, 8 + i * 8) for i in range(count)]

    def clear(self) -> None:
        self.keys = {}
        self.sizes = self.chunk_offsets = None
        self.chunk_runs, self.time_runs = [], []
        self.has_jpeg = False
        self.places, self.video_settings = [], b""


# more than any real video has
_MAX_SAMPLES = 100_000_000


@dataclass(frozen=True, slots=True)
class TimedKey:
    """A tag that the samples of a track call by a number of their own."""

    tag_id: str
    format: str


@dataclass(frozen=True, slots=True)
class Sample:
    offset: int
    size: int
    # in units of the track's time scale; None if unknown
    time: int | None
    duration: int | None


def table_numbers(data: bytes, offset: int, size: int, count: int) -> list[int]:
    count = min(count, (len(data) - offset) // size)
    return list(struct.unpack_from(f">{count}{'BHIQ'[size.bit_length() - 1]}", data, offset))


def sample_sizes(tag: str, data: bytes) -> list[int]:
    size, count = struct.unpack_from(">2I", data, 4)
    if tag == "stsz":
        # damaged files can claim any number of samples of one size
        return [size] * min(count, 1 << 20) if size else table_numbers(data, 12, 4, count)
    size &= 0xFF
    if size == 4:
        pairs = table_numbers(data, 12, 1, (count + 1) // 2)
        # one byte has two sizes, and the last of them may be unused
        return [part for byte in pairs for part in (byte >> 4, byte & 0xF)][:count]
    return table_numbers(data, 12, size // 8, count) if size in {8, 16} else []


def _samples(session: Session, tables: SampleTables) -> list[Sample] | None:
    """Return the samples, or ``None`` if their number is wrong or a table is missing."""
    samples: list[Sample] = []
    sizes, offsets = tables.sizes, tables.chunk_offsets
    if sizes is None or offsets is None or not tables.chunk_runs:
        return None
    durations = (delta for count, delta in tables.time_runs for _sample in range(count))
    time = 0
    runs = [*tables.chunk_runs]
    per_chunk, next_chunk = 0, 0
    for number, offset in enumerate(offsets, 1):
        if number >= next_chunk and runs:
            _first, per_chunk, _description = runs.pop(0)
            next_chunk = runs[0][0] if runs else next_chunk
        if len(samples) + per_chunk > len(sizes):
            session.warn("Sample size error")
            break
        for _sample in range(max(1, per_chunk)):
            if len(samples) == len(sizes):
                break
            size, duration = sizes[len(samples)], next(durations, None)
            samples.append(Sample(offset, size, None if duration is None else time, duration))
            time += duration or 0
            offset += size
    if len(samples) != len(sizes):
        session.warn("Incorrect sample start/size count")
        return None
    return samples


def _hash_chunks(session: Session, tables: SampleTables, handler: str) -> None:
    """Add the data of a track to the digest of all image data."""
    samples, offsets = _samples(session, tables), tables.chunk_offsets or []
    if session.file is None or not samples:
        return
    first, size = (session.tags.get(f"MediaData{part}") for part in ("Offset", "Size"))
    position = total = 0
    runs = [*tables.chunk_runs]
    per_chunk, next_chunk = 0, 0
    for number, start in enumerate(offsets, 1):
        if number >= next_chunk and runs:
            _first, per_chunk, _description = runs.pop(0)
            next_chunk = runs[0][0] if runs else next_chunk
        count = max(1, per_chunk)
        length = sum(sample.size for sample in samples[position : position + count])
        position += count
        if first is not None and size is not None:
            begin = to_integer(first.raw)
            end = begin + to_integer(size.raw)
            if start < begin:
                session.warn(f"Sample {number - 1} for '{handler}' data is before start of mdat")
            elif start + length > end:
                session.warn(f"Sample {number - 1} for '{handler}' data runs off end of mdat")
                length = max(0, end - start)
        data = session.file[start : start + length]
        if len(data) < length:
            session.warn(f"Error reading {handler} data")
        session.hash_image(data)
        total += len(data)
        _show_sample(session, handler, "", (number, len(offsets)), data, start)
    if session.verbose is not None and total:
        name = "Audio" if handler == "soun" else "Video"
        session.verbose.note(f"(ImageDataHash: {total} bytes of {name} data)")


def _show_sample(
    session: Session, kind: str, format_name: str, number: tuple[int, int], data: bytes, start: int
) -> None:
    """Print a sample, if verbose output is wanted. ``number`` is which one of how many it is."""
    verbose = session.verbose
    if verbose is None or verbose.level < 2:
        return
    group = session.group1
    name = f"{group} Type='{kind}' Format='{format_name}'" if group else f"Type='{kind}'"
    verbose.say(f"{name}, Sample {number[0]} of {number[1]} ({len(data)} bytes)")
    verbose.dump(data, position=start)


def read_samples(session: Session, tables: SampleTables) -> None:
    """Read the metadata samples of a track. Source: sub ProcessSamples."""
    handler, format_name = session.text("HandlerType"), session.text("MetaFormat")
    if tables.is_hashed and handler in {"vide", "soun"}:
        with _shown_as_embedded(session):
            _hash_chunks(session, tables, handler)
    kind = handler
    if handler == "vide":
        kind = "avcC" if tables.video_settings else "JPEG" if tables.has_jpeg else ""
    if not tables.is_wanted or kind in {"", "soun"} or session.file is None:
        tables.clear()
        return
    samples: list[Sample] | None
    if tables.places:
        samples = [Sample(start, size, None, None) for start, size in tables.places]
    else:
        samples = _samples(session, tables)
    keys, settings = tables.keys, tables.video_settings
    tables.clear()
    if samples is not None:
        # samples can have keys, and may be movies themselves
        tables.keys = keys
        reader = _SampleReader(session, session.file, kind, format_name)
        with _shown_as_embedded(session):
            if kind == "avcC":
                reader.read_video(samples, (settings[4] & 3) + 1)
            else:
                reader.read(samples)
        tables.clear()
        session.fields.pop("DOC_NUM", None)
        session.fields["HandlerType"] = ""


@contextmanager
def _shown_as_embedded(session: Session) -> Iterator[None]:
    """Put lines around the verbose output about samples, which is not indented."""
    verbose = session.verbose
    if verbose is None:
        yield
        return
    verbose.say("---- Extract Embedded ----")
    indent, verbose.indent = verbose.indent, ""
    yield
    verbose.indent = indent
    verbose.say("--------------------------")


class _SampleReader:
    """Reads the samples of one track."""

    def __init__(self, session: Session, file: FileData, kind: str, format_name: str) -> None:
        self._session = session
        self._file = file
        self._kind = kind
        self._format = format_name
        self._stream = tag_table(_STREAM_TABLE)
        self._scale = int(session.text("MediaTS") or 0) or 1

    def _data(self, sample: Sample) -> bytes:
        data = self._file[sample.offset : sample.offset + sample.size]
        if len(data) < sample.size:
            self._session.warn(f"Error reading {self._kind} data")
        return data

    def read_video(self, samples: list[Sample], header_size: int) -> None:
        """Read the first frames with metadata, or with a higher level all of them."""
        session = self._session
        for sample in samples:
            data, position = self._data(sample), 0
            while position + header_size < len(data):
                length = int.from_bytes(data[position : position + header_size])
                position += header_size
                if position + length > len(data):
                    break
                read_h264(session, b"\0\0\0\1" + data[position : position + length])
                position += length
            if session.h264.frames and int(session.option("ExtractEmbedded") or 0) < 3:
                break

    def read(self, samples: list[Sample]) -> None:
        session = self._session
        for number, sample in enumerate(samples, 1):
            for name in ("FoundGPSLatitude", "FoundGPSDateTime"):
                session.fields.pop(name, None)
            data = self._data(sample)
            if not data and sample.size:
                continue
            _show_sample(
                session, self._kind, self._format, (number, len(samples)), data, sample.offset
            )
            time = duration = None
            if sample.time is not None and sample.duration is not None:
                time, duration = sample.time / self._scale, sample.duration / self._scale
            if self._kind == "gps ":
                if re.match(rb".{4}freeGPS ", data, re.DOTALL):
                    if session.timed.was_scanned:
                        break
                    read_free_gps(session, data, time, duration, position=sample.offset)
            elif self._kind == "text" or (
                self._kind == "sbtl"
                and self._format == "tx3g"
                and re.match(rb"..PNDM", data, re.DOTALL)
            ):
                start_document(session, time, duration)
                if not self._read_text(data, time):
                    continue
            else:
                self._read_with_format(data, sample, time, duration)
            if "FoundGPSLatitude" in session.fields and "FoundGPSDateTime" not in session.fields:
                store_estimated_date(session, time)

    def _read_text(self, data: bytes, time: float | None) -> bool:
        """Read a text. Return whether it is one that may need a date."""
        session, is_stored = self._session, False
        if not data.startswith(b"$BEGIN"):
            size = len(data)
            data = re.sub(rb"\0\0\0\x0cencd\0\0\x01\0\Z", b"", data)
            if len(data) >= 2 and int.from_bytes(data[:2]) == len(data) - 2:
                if len(data) == 2:
                    return False
                data = data[2:]
            is_ciphered = False
            if data.startswith(b"\0") and data.endswith(b"\n") and len(data) > 5:
                # the fourth character from the end is an asterisk
                shift = 0x2A - data[-4]
                plain = bytes((byte + shift) & 0xFF for byte in data[1:-1])
                if session.verbose is not None:
                    session.verbose.say("[decrypted text]", above=2)
                    session.verbose.dump(plain)
                if match := re.match(rb"(.*?)(\$[A-Z]{2}RMC.*)", plain, re.DOTALL):
                    is_ciphered, data = True, match[2]
                    if match[1]:
                        value = match[1].decode("latin-1").replace("\t", " ")
                        store(session, {"RawGSensor": value})
            elif match := re.match(rb"(?:\0.{3})?PNDM", data, re.DOTALL):
                start = match.end() - 4
                if size < 20 + start or len(data) < 20 + start:
                    return False
                speed, latitude, longitude = struct.unpack_from(">H2x2i", data, 8 + start)
                scale = 180 / 0x80000000
                store(
                    session,
                    {
                        "GPSLatitude": latitude * scale,
                        "GPSLongitude": longitude * scale,
                        "GPSSpeed": speed * MILES_PER_HOUR,
                    },
                )
                store_estimated_date(session, time, is_utc=True)
                return False
            if not is_ciphered and re.search(rb"\0[^\0]", data) is None:
                store(session, {"Text": data.decode("latin-1")})
                is_stored = True
        read_text(session, data, is_stored=is_stored)
        return True

    def _read_with_format(
        self, data: bytes, sample: Sample, time: float | None, duration: float | None
    ) -> None:
        """Read a sample by the format of the track, or by its handler."""
        session = self._session
        name = self._format if self._kind in _HANDLERS_WITH_FORMATS else self._kind
        verbose, has_format = session.verbose, self._kind in _HANDLERS_WITH_FORMATS
        if not self._stream.tags(name):
            if verbose is not None and has_format:
                verbose.say(f"Unknown {self._kind} format ({name})")
            return
        info = session.choose(self._stream, name, data.decode("latin-1"))
        level = session.unknown_level or int(verbose is not None and not has_format)
        if isinstance(info, TagInfo) and info.unknown <= level:
            start_document(session, time, duration)
            handle_tag(session, self._stream, name, data=data, base=sample.offset, info=info)
            if name == "djmd":
                fields = session.fields
                if "GPSLatitude" in fields and "GPSLongitude" in fields:
                    if not fields.get("GPSDateTime"):
                        store_estimated_date(session, time, is_utc=True)
                for key in ("GPSLatitude", "GPSLongitude", "GPSDateTime"):
                    fields.pop(key, None)
        elif name == "camm" and data.startswith(b"X"):
            start_document(session, time, duration)
            if match := re.search(r"X(.*?)Y(.*?)Z(.*?)G(.*?)\$", data.decode("latin-1")):
                store(session, {"Accelerometer": " ".join(match.groups())})
            read_text(session, data)


def process_timed_keys(session: Session, directory: Directory, table: TagTable) -> bool:
    """Note which tags the samples of a track use. Source: sub SaveMetaKeys."""
    data, position, verbose = directory.data, 0, session.verbose
    if len(data) <= 8 or session.movie is None or not session.option("ExtractEmbedded"):
        return False
    if verbose is not None:
        verbose.directory(directory.name, size=len(data))
    while position + 8 < len(data):
        size, number = struct.unpack_from(">I4s", data, position)
        end = min(position + size, len(data))
        with session.indented():
            if verbose is not None:
                name = printable_tag(number.decode("latin-1"))
                place = f"Metadata Key entry, Local ID={name}, {size} bytes"
                verbose.say(f"{verbose.outer_indent}+ [{place}]")
            _read_timed_key(session, directory, table, (position + 8, end), number)
        position = max(position + 8, end)
    return True


def _read_timed_key(
    session: Session, directory: Directory, table: TagTable, place: tuple[int, int], number: bytes
) -> None:
    """Read the name and format that the samples call by a number."""
    assert session.movie is not None
    data, verbose, (position, end) = directory.data, session.verbose, place
    tag_id = format_name = ""
    while position + 4 < end:
        length = int.from_bytes(data[position : position + 4])
        if length < 8 or position + length > end:
            break
        kind = data[position + 4 : position + 8]
        value = data[position + 8 : position + length]
        text, shown = value.decode("latin-1"), ""
        position += length
        if kind == b"keyd":
            tag_id = re.sub(r"^(mdta|fiel)com\.apple\.quicktime\.", "", text) or f"Tag_{text}"
            shown = f" = {text[:4]} {text[4:]}"
        elif kind == b"dtyp":
            if len(value) < 4:
                continue
            namespace, code = int.from_bytes(value[:4]), int.from_bytes(value[4:8])
            if namespace == 0 and len(value) < 8:
                session.warn("Short dtyp data")
                continue
            format_name = _KEY_FORMATS.get(code, "undef") if namespace == 0 else "undef"
            if namespace in {0, 1}:
                shown = f" = {code if namespace == 0 else text[4:]} ({format_name})"
        else:
            base = directory.base + position - len(value)
            handle_tag(session, table, kind.decode("latin-1"), data=value, base=base)
            continue
        if verbose is not None:
            shown = re.sub(r"[\0-\x1f\x7f-\xff]", ".", shown)
            name = escaped_tag(kind.decode("latin-1"))
            verbose.note(f"- Tag '{name}' ({len(value)} bytes){shown}", above=1)
            verbose.dump(value, position=directory.base + position - len(value))
    if tag_id and format_name:
        if verbose is not None:
            name = printable_tag(number.decode("latin-1"))
            verbose.note(f"Added Local ID {name} = {marked_tag(tag_id)} ({format_name})")
        session.movie.samples.keys[number] = TimedKey(tag_id, format_name)


def process_mebx(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read a sample whose tags the track describes. Source: sub Process_mebx."""
    keys = {} if session.movie is None else session.movie.samples.keys
    data, position = directory.data, 0
    if not keys:
        return False
    if session.verbose is not None:
        session.verbose.directory("mebx", size=len(data))
    while position + 8 < len(data):
        length, number = struct.unpack_from(">I4s", data, position)
        if length < 8 or position + length > len(data):
            break
        start, size = position + 8, length - 8
        position += length
        key = keys.get(number)
        if key is None:
            name = printable_tag(number.decode("latin-1"))
            session.warn(f"No key information for mebx ID {name}")
            continue
        value, _rational = read_value(data, start, key.format, None, size, "MM")
        if table.tags(key.tag_id):
            handle_tag(
                session,
                table,
                key.tag_id,
                value,
                data=data,
                start=start,
                size=size,
                base=directory.base,
            )
        elif re.fullmatch(r"[-\w.]+", key.tag_id, re.ASCII):
            name = re.sub(r"[-.](.)", lambda match: match[1].upper(), key.tag_id)
            info = new_tag_info(table, key.tag_id, tag_name(name))
            table.add(info)
            handle_tag(
                session,
                table,
                key.tag_id,
                value,
                data=data,
                start=start,
                size=size,
                base=directory.base,
            )
    return True


def process_canon_timed_metadata(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: sub ProcessCTMD."""
    data, position, verbose = directory.data, 0, session.verbose
    session.byte_order = "II"
    while position + 6 < len(data):
        size = get_integer(data, position, 4, "II")
        kind = get_integer(data, position + 4, 2, "II")
        if size < 12:
            session.warn("Short CTMD record")
            break
        if position + size > len(data):
            session.warn("Truncated CTMD record")
            break
        if verbose is not None:
            verbose.directory(f"CTMD type {kind}", size=size - 6)
            verbose.dump(data, position + 6, 6, position=directory.base)
            if not table.tags(str(kind)):
                verbose.dump(data, position + 12, size - 12, position=directory.base)
        if table.tags(str(kind)):
            handle_tag(
                session,
                table,
                str(kind),
                data=data,
                start=position + 12,
                size=size - 12,
                base=directory.base,
            )
        position += size
    if position != len(data):
        session.warn("Error parsing Canon CTMD data", 1)
    return True


def process_canon_exif_info(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: sub ProcessExifInfo."""
    data, end = directory.data, directory.start + directory.length
    position = directory.start
    while position + 8 < end:
        size = get_integer(data, position, 4, session.byte_order)
        tag = str(get_integer(data, position + 4, 4, session.byte_order))
        if size < 8 or position + size > end or not table.tags(tag):
            break
        if session.verbose is not None and position == directory.start:
            session.verbose.directory("ExifInfo", size=directory.length)
        # offsets in this TIFF structure count from its own start
        start = position + 8
        handle_tag(
            session,
            table,
            tag,
            data=data,
            start=start,
            size=size - 8,
            base=directory.base + start,
            data_position=-start,
        )
        position += size
    return True
