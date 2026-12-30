"""What the readers of metadata with times share: documents, units, dates and NMEA text.

Source: ../exiftool/lib/Image/ExifTool/QuickTimeStream.pl.
"""

from __future__ import annotations

lazy import re
lazy import struct
lazy import time
lazy from collections.abc import Iterable, Iterator, Mapping, Sequence
lazy from contextlib import contextmanager
lazy from dataclasses import field

lazy from exifmodern.exiftool_compat.core import convert_unix_time
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import (
    to_number,
    to_string,
)
lazy from exifmodern.table_engine.directories import handle_tag
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagTable, tag_table

STREAM_TABLE = "Image::ExifTool::QuickTime::Stream"
KNOTS, METERS_PER_SECOND, MILES_PER_HOUR = 1.852, 3.6, 1.60934
ALL_GPS = "Use the ExtractEmbedded option to extract all timed GPS"
MORE_TAGS = "The ExtractEmbedded option may find more tags in the media data"
_COORDINATES = frozenset({"GPSLatitude", "GPSLongitude"})

type StreamValue = str | int | float
type StreamTags = Mapping[str, StreamValue | None]


@dataclass(slots=True)
class TimedState:
    """What is known from the metadata before, in one file."""

    # how many texts in a row meant nothing
    unknown_texts: int = 0
    last_time: str = ""
    last_document: str = ""
    last_date: str = ""
    # the newest record of a ring buffer, and where it was
    ring_time: list[int] = field(default_factory=lambda: [0] * 6)
    ring_position: int = 0
    # whether the date of the file is that of its end
    is_dated_at_end: bool = False
    has_free_gps: bool = False
    was_scanned: bool = False
    # whether a transport stream has GPS packets
    has_good_gps: bool = False
    ligo_scale: int = 1
    ligo_cipher: LigoCipher | None = None


@dataclass(slots=True)
class LigoCipher:
    """What is known about the characters that a dashcam uses instead of others."""

    waiting: list[str] = field(default_factory=list)
    # the characters that followed each last digit of the seconds
    following: dict[str, list[str]] = field(default_factory=dict)
    last_digit: str = ""
    meanings: dict[int, int] | None = None


def stream_table() -> TagTable:
    return tag_table(STREAM_TABLE)


def store(session: Session, tags: StreamTags, table: TagTable | None = None) -> None:
    """Store tags of the current document, those that have a value."""
    table = table or stream_table()
    for name, value in tags.items():
        if value == 0 and name in _COORDINATES:
            # Perl has no zero with a sign for the west and the south
            value = 0
        if value is not None:
            handle_tag(session, table, name, value)


def start_document(
    session: Session, sample_time: float | None = None, duration: float | None = None
) -> None:
    """Give what follows a document number. Source: sub FoundSomething."""
    session.fields["DOC_NUM"] = session.next_document()
    store(session, {"SampleTime": sample_time, "SampleDuration": duration})


@contextmanager
def documents(session: Session) -> Iterator[None]:
    """Read several documents, after which there is none."""
    try:
        yield
    finally:
        session.fields.pop("DOC_NUM", None)


def number(text: str) -> float:
    """Return a number the way Perl reads it from text."""
    return float(to_number(text))


def joined(values: Iterable[StreamValue]) -> str:
    return " ".join(to_string(value) for value in values)


def signed_values(data: bytes, position: int, count: int = 3) -> tuple[int, ...]:
    return struct.unpack_from(f"<{count}i", data, position)


def degrees(value: float) -> float:
    """Convert degrees and minutes in one number, such as 4259.1234."""
    whole = int(value / 100)
    return whole + (value - whole * 100) / 60


def nmea_degrees(whole: str, minutes: str, direction: str) -> float:
    """Return a coordinate of an NMEA sentence, which is negative for south and west."""
    value = number(whole or "0") + number(minutes) / 60
    return value if direction in {"N", "E"} else -value


def with_sign(value: float, direction: str) -> float:
    return -value if direction in {"S", "W"} else value


def date_text(date: Sequence[int], second: str = "", zone: str = "Z") -> str:
    """Return a date from its year, month, day, hour, minute and second."""
    second = second or f"{date[5]:02d}"
    return f"{date[0]:04d}:{date[1]:02d}:{date[2]:02d} {date[3]:02d}:{date[4]:02d}:{second}{zone}"


def full_year(text: str) -> int:
    year = int(text)
    return year + (1900 if year >= 70 else 2000)


def _raw_number(session: Session, name: str) -> float:
    tag = session.tags.get(name)
    return float(to_number(tag.raw)) if tag is not None else 0


def store_estimated_date(
    session: Session, sample_time: float | None, *, is_utc: bool = False
) -> None:
    """Add the date of a sample, from that of the file. Source: sub SetGPSDateTime."""
    created = _raw_number(session, "CreateDate")
    if sample_time is None or not created:
        return
    moment = sample_time + created
    if session.timed.is_dated_at_end:
        scale, duration = _raw_number(session, "TimeScale"), _raw_number(session, "Duration")
        if not scale or not duration:
            return
        moment -= duration / scale
        session.warn("Approximating GPSDateTime as CreateDate - Duration + SampleTime", 1)
    else:
        session.warn("Approximating GPSDateTime as CreateDate + SampleTime", 1)
    option = session.option("QuickTimeUTC")
    if not (is_utc if option is None else option not in {"", "0", 0}):
        moment -= time.localtime(created).tm_gmtoff // 60 * 60
    group, session.group0 = session.group0, "Composite"
    store(session, {"GPSDateTime": f"{to_string(convert_unix_time([moment, 0, 3]))}Z"})
    session.group0 = group


RMC = re.compile(
    r"[A-Z]{2}RMC,(\d{2})(\d{2})(\d+(?:\.\d*)?),A?,(\d*?)(\d{1,2}\.\d+),([NS]),"
    r"(\d*?)(\d{1,2}\.\d+),([EW]),(\d*\.?\d*),(\d*\.?\d*),(\d{2})(\d{2})(\d+)",
    re.ASCII,
)
