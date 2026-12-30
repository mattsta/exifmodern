"""Read GPS and accelerometer data that dashcams store in chunks of AVI files.

Source: ../exiftool/lib/Image/ExifTool/RIFF.pm.
"""

from __future__ import annotations

lazy import re
lazy import struct
lazy from collections.abc import Iterator
lazy from contextlib import contextmanager

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.table_engine.directories import Directory
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagTable
lazy from exifmodern.table_engine.timed_metadata import (
    StreamValue,
    date_text,
    degrees,
    documents,
    joined,
    number,
    store,
    with_sign,
)

_BIKE_GPS = struct.Struct(">IBHIHIHHBBBHBBcc")
_BIKE_MOVES = struct.Struct(">IBBIBIBI")
_LUCAS_RECORD = re.compile(rb"0GDA|0GPS")
_LUCAS_SIZES = {b"0GDA": 24, b"0GPS": 48}
_LUCAS_SENTENCE = re.compile(r"\$(GC|GA),(\d+),", re.ASCII)
_LUCAS_STATUS = re.compile(r"(\d+),\d*,\d*,(\d+),([-\d.]+),(\d+),\d*,A", re.ASCII)
_LUCAS_PLACE = re.compile(r"A,([\d.]+),([\d.]+),(\d+),([NS]),([EW])", re.ASCII)
_SIX_DIGITS = re.compile(r"(\d{2})(\d{2})(\d{2})", re.ASCII)


@contextmanager
def _riff_documents(session: Session) -> Iterator[None]:
    """Read several documents, with tags in the group of the file and not of videos."""
    session.group0 = "RIFF"
    session.set_group1("RIFF")
    with documents(session):
        yield
    session.group0 = ""
    session.set_group1("")


def process_sglt(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read the accelerometer data of a BikeBro camera. Source: sub ProcessSGLT."""
    with _riff_documents(session):
        for position in range(0, len(directory.data) - _BIKE_MOVES.size + 1, _BIKE_MOVES.size):
            frame, _kind, *axes = _BIKE_MOVES.unpack_from(directory.data, position)
            session.fields["DOC_NUM"] = session.next_document()
            values = [
                (-size if is_negative else size) / 1e5
                for is_negative, size in zip(axes[::2], axes[1::2], strict=True)
            ]
            store(session, {"FrameNumber": frame, "Accelerometer": joined(values)}, table)
            if not session.option("ExtractEmbedded"):
                session.warn("Use ExtractEmbedded option to extract all accelerometer data", 3)
                break
    return False


def process_sllt(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read the GPS data of a BikeBro camera. Source: sub ProcessSLLT."""
    with _riff_documents(session):
        for position in range(0, len(directory.data) - _BIKE_GPS.size + 1, _BIKE_GPS.size):
            fields = _BIKE_GPS.unpack_from(directory.data, position)
            frame, _kind, east, east_part, north, north_part, altitude, speed = fields[:8]
            hour, minute, second, year, month, day, longitude_ref, latitude_ref = fields[8:]
            session.fields["DOC_NUM"] = session.next_document()
            tags: dict[str, StreamValue | None] = {
                "FrameNumber": frame,
                "GPSDateTime": date_text((year, month, day, hour, minute, second)),
                "GPSLatitude": _coordinate(north, north_part, latitude_ref == b"S"),
                "GPSLongitude": _coordinate(east, east_part, longitude_ref == b"W"),
                "GPSAltitude": altitude,
                "GPSSpeed": speed,
                "GPSSpeedRef": "K",
            }
            store(session, tags, table)
            if not session.option("ExtractEmbedded"):
                session.warn("Use ExtractEmbedded option to extract timed GPS", 3)
                break
    return True


def _coordinate(whole: int, part: int, is_negative: bool) -> float:
    value = whole + part / 1e8
    return -value if is_negative and value else value


@dataclass(slots=True)
class _LucasPosition:
    """What the sentences of one moment tell. The date stays until there is another one."""

    date: str = ""
    satellites: str = ""
    dilution: str = ""
    altitude: str | None = None
    latitude: float | None = None
    longitude: float = 0
    speed: str = ""

    def read(self, kind: str, text: str, position: int) -> int:
        """Read the rest of a sentence. Return where it ends, or 0 if it has another form."""
        pattern = _LUCAS_STATUS if kind == "GC" else _LUCAS_PLACE
        match = pattern.match(text, position)
        if match is None:
            return 0
        if kind == "GC":
            self.date, self.satellites, self.dilution, self.altitude = match.groups()
        else:
            self.latitude = with_sign(degrees(number(match[1])), match[4]) + 0.0
            self.longitude = with_sign(degrees(number(match[2])), match[5]) + 0.0
            self.speed = match[3]
        return match.end()

    def store(self, session: Session, table: TagTable, time: str) -> None:
        time = _SIX_DIGITS.sub(r"\1:\2:\3Z", time, count=1)
        if self.date not in {"", "0"}:
            self.date = _SIX_DIGITS.sub(r"20\3:\2:\1", self.date, count=1)
            store(session, {"GPSDateTime": f"{self.date} {time}"}, table)
        else:
            store(session, {"GPSTimeStamp": time}, table)
        if self.latitude is not None:
            place = {"GPSLatitude": self.latitude, "GPSLongitude": self.longitude}
            store(session, place | {"GPSSpeed": self.speed}, table)
        if self.altitude is not None:
            store(session, {"GPSAltitude": self.altitude}, table)
            store(session, {"GPSSatellites": self.satellites, "GPSDOP": self.dilution}, table)
        self.latitude = self.altitude = None


def process_lucas(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read the junk of Lucas dashcams, which is no such thing. Source: sub ProcessLucas."""
    if not session.has_option("ExtractEmbedded"):
        session.warn("Use ExtractEmbedded option to extract timed GPS", 3)
        return True
    data, end, position = directory.data, 0, _LucasPosition()
    with _riff_documents(session):
        while match := _LUCAS_RECORD.search(data, end):
            start, kind = match.end(), match[0]
            end = start + _LUCAS_SIZES[kind]
            if end > len(data):
                session.warn(f"Truncated {kind.decode()} record")
                break
            session.fields["DOC_NUM"] = session.next_document()
            milliseconds, size = struct.unpack_from("<QI", data, start)
            store(session, {"SampleDateTime": milliseconds / 1000}, table)
            if kind == b"0GDA":
                axes = struct.unpack_from("<3i", data, start + 8)
                store(session, {"Accelerometer": joined(axis / 256 for axis in axes)}, table)
                continue
            text = data[end : end + size].decode("latin-1")
            end += size
            if end > len(data):
                session.warn("Truncated 0GPS record")
                break
            _read_lucas_sentences(session, table, text, position)
    return True


def _read_lucas_sentences(
    session: Session, table: TagTable, text: str, position: _LucasPosition
) -> None:
    after = 0
    while match := _LUCAS_SENTENCE.search(text, after):
        after = match.end()
        kind, time = match.groups()
        # after a sentence of another form, ExifTool searches from the beginning again
        searched = position.read(kind, text, after)
        if not re.compile(rf"\$(GC|GA),{time},").search(text, searched):
            position.store(session, table, time)
