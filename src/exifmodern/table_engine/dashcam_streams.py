"""Read the GPS packets that dashcams put in transport streams.

Source: ../exiftool/lib/Image/ExifTool/M2TS.pm, sub ParsePID.
"""

from __future__ import annotations

lazy import re
lazy import struct

lazy from exifmodern.table_engine.free_gps import read_free_gps
lazy from exifmodern.table_engine.ligo_gps import read_ligo_gps
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.timed_metadata import (
    KNOTS,
    StreamValue,
    date_text,
    degrees,
    documents,
    full_year,
    joined,
    number,
    signed_values,
    start_document,
    store,
)

_FLAGS = re.ASCII | re.DOTALL
_VIIDURE = re.compile(
    r"Viidure(20\d{2})/(\d{2})/(\d{2}) (\d{2}:\d{2}:\d{2}) ([NS]):(\S+) ([EW]):(\S+) (\S+) km/h "
    r"(\S+) (\S+) (\S+) x:(\S+) y:(\S+) z:(\S+)",
    _FLAGS,
)
_JOMISE = re.compile(
    r"\$[A-Z]{2}RMC,(\d{2})(\d{2})(\d+(?:\.\d*)?),A?,(.{2})(\d{2}\.\d+),([NS]),(.{3})"
    r"(\d{2}\.\d+),([EW]),(\d*\.?\d*),(\d*\.?\d*),(\d{2})(\d{2})(\d+)",
    re.ASCII,
)
_JOMISE_KEY = (0x0E, 0x0E, 0x00, 0x05, 0x03)


def read_named_stream(session: Session, data: bytes) -> bool:
    """Read a packet of the stream that dashcams use most. Return whether it has a position."""
    if data.startswith(b"LIGOGPSINFO"):
        read_ligo_gps(session, data, "Ligo0x0300", is_exact=len(data) != 200)
        return True
    match = _VIIDURE.match(data.decode("latin-1"))
    if match is None:
        return False
    with documents(session):
        start_document(session)
        latitude, longitude = number(match[6]), number(match[8])
        store(
            session,
            {
                "GPSDateTime": f"{match[1]}:{match[2]}:{match[3]} {match[4]}Z",
                "GPSLatitude": -latitude if match[5] == "S" else latitude,
                "GPSLongitude": -longitude if match[7] == "W" else longitude,
                "GPSSpeed": match[9],
                "GPSTrack": match[10],
                "GPSAltitude": match[11],
                "Accelerometer": f"{match[13]} {match[14]} {match[15]}",
            },
        )
    return True


def read_unnamed_stream(session: Session, number_: int, data: bytes) -> bool:
    """Read a packet of a stream that no table lists, and return whether to read more."""
    timed = session.timed
    with documents(session):
        if match := re.match(rb"(.{164})?.{24}A[NS][EW]", data, re.DOTALL):
            read_free_gps(session, bytes(16) + data[len(match[1] or b"") :] + bytes(20))
            return True
        if re.match(rb"(?:V00|A[NS][EW])\0", data):
            _read_innovv(session, data)
            timed.has_good_gps = True
            return True
        text = data.decode("latin-1")
        if re.match(r"\$(GPSINFO|GSNRINFO),", text):
            _read_gps_info(session, text)
            return True
        if "$GPRMC," in text:
            _read_jomise(session, text)
            return False
        if match_ := re.search(r"\$GSENSORD,\s*(\d+),\s*(\d+),\s*(\d+),", text, re.ASCII):
            if session.document_count:
                session.fields["DOC_NUM"] = str(session.document_count)
            store(session, {"Accelerometer": " ".join(match_.groups())})
            return False
        match = re.match(rb".{44}A\0{3}.{4}([NS])\0{3}.{4}([EW])\0{3}", data, re.DOTALL)
        if match is not None and len(data) >= 84:
            _read_encrypted(session, data, match)
            return True
        if len(data) >= 64 and data[32:34] == b"$S":
            _read_ring(session, data)
            timed.has_good_gps = True
            return True
    if re.match(rb"skip.{4}LIGOGPSINFO\0", data, re.DOTALL):
        read_ligo_gps(session, data, f"Ligo0x{number_:04x}", 8, is_exact=True)
        timed.has_good_gps = True
        return False
    return timed.has_good_gps


def _read_innovv(session: Session, data: bytes) -> None:
    for match in re.finditer(rb"(V00|A[NS][EW])\0([^\n]{28})", data):
        start_document(session)
        kind, record = match.groups()
        tags: dict[str, StreamValue] = {}
        if kind != b"V00":
            latitude, longitude, speed, track = struct.unpack_from("<4f", record)
            tags = {
                "GPSLatitude": degrees(abs(latitude)) * (-1 if kind[1:2] == b"S" else 1),
                "GPSLongitude": degrees(abs(longitude)) * (-1 if kind[2:] == b"W" else 1),
                "GPSSpeed": speed * KNOTS,
                "GPSSpeedRef": "K",
                "GPSTrack": track,
                "GPSTrackRef": "T",
            }
        store(session, tags | {"Accelerometer": joined(signed_values(record, 16))})


def _read_gps_info(session: Session, text: str) -> None:
    """Read text such as ``$GPSINFO,0x0004,2021.08.09 13:27:36,2341.54561,12031.70135,8.0,...``."""
    lines = text.replace("\r", "\n").replace("\0", "").split("\n")
    last_time = ""
    for line in lines:
        if line.startswith("$GPSINFO"):
            # ExifTool takes the values of the first line, whichever this is
            fields = lines[0].split(",")
            if len(fields) <= 7 or (last_time and fields[2] == last_time):
                continue
            last_time = fields[2]
            start_document(session)
            store(
                session,
                {
                    "GPSDateTime": fields[2].replace(".", ":"),
                    "GPSLatitude": degrees(number(fields[3])),
                    "GPSLongitude": degrees(number(fields[4])),
                    "GPSSpeed": fields[5],
                    "GPSSpeedRef": "K",
                    "GPSTrack": fields[7],
                    "GPSTrackRef": "T",
                },
            )
        elif line.startswith("$GSNRINFO"):
            store(session, {"Accelerometer": " ".join(line.split(",")[1:])})


def _read_jomise(session: Session, text: str) -> None:
    for match in _JOMISE.finditer(text):
        day, month, year = int(match[12]), int(match[13]), int(match[14])
        if day > 31 or month > 12 or year > 99:
            break
        start_document(session)
        date = f"{full_year(match[14]):04d}:{match[13]}:{match[12]}"
        store(
            session,
            {
                "GPSDateTime": f"{date} {match[1]}:{match[2]}:{int(number(match[3])):02d}Z",
                "GPSSpeed": number(match[10]) * KNOTS if match[10] else None,
                "GPSTrack": match[11] or None,
            },
        )
        # what ExifTool found out from its only example
        digits = "".join(
            chr(ord(character) ^ key)
            for character, key in zip(match[4] + match[7], _JOMISE_KEY, strict=True)
        )
        if not (digits.isascii() and digits.isdigit()):
            session.warn("Error decrypting GPS degrees")
            continue
        session.warn(
            "Decryption of this GPS is highly experimental. More testing samples are required"
        )
        latitude = (number(match[5]) - 85.95194) / 2.43051724137931 + 42.2568
        longitude = (number(match[8]) - 70.14674) / 1.460987654320988 + 9.2028
        store(
            session,
            {
                "GPSLatitude": (int(digits[:2]) + latitude / 60) * (1 if match[6] == "N" else -1),
                "GPSLongitude": (int(digits[2:]) + longitude / 60) * (1 if match[9] == "E" else -1),
            },
        )


def _read_encrypted(session: Session, data: bytes, match: re.Match[bytes]) -> None:
    latitude, longitude = (abs(struct.unpack_from("<f", data, at)[0]) for at in (48, 56))
    speed, track = struct.unpack_from("<2f", data, 64)
    hour, minute, second = struct.unpack_from("<3I", data, 32)
    year, month, day = struct.unpack_from("<3I", data, 72)
    session.warn("GPSLatitude/Longitude encryption is not yet known, so these will be wrong")
    start_document(session)
    store(
        session,
        {
            "GPSDateTime": date_text((year + 2000, month, day, hour, minute, second), zone=""),
            "GPSLatitude": latitude * (-1 if match[1] == b"S" else 1),
            "GPSLongitude": longitude * (-1 if match[2] == b"W" else 1),
            "GPSSpeed": speed,
            "GPSSpeedRef": "K",
            "GPSTrack": track,
            "GPSTrackRef": "T",
        },
    )


def _read_ring(session: Session, data: bytes) -> None:
    """Read a buffer whose records go on at its beginning, from the oldest one."""
    end, position, last = len(data) - 32, 32, b"\0"
    for start in range(32, end, 32):
        if data[position : position + 2] != b"$S":
            break
        date = data[start + 6 : start + 14]
        if last > date:
            position = start
            break
        last = date
    for _index in range(32, end, 32):
        if position > end:
            position = 32
        if data[position : position + 2] != b"$S":
            break
        speed, track, year, *date_, tenths, latitude, longitude = struct.unpack_from(
            ">3H4BHx2I", data, position + 2
        )
        track += 36000 - 65536 if track & 0x8000 else 0
        start_document(session)
        store(
            session,
            {
                "GPSDateTime": date_text((year, *date_), f"{tenths / 10:04.1f}"),
                "GPSLatitude": latitude * 1e-7,
                "GPSLongitude": longitude * 1e-7,
                "GPSSpeed": speed * 0.036,
                "GPSTrack": track / 100,
            },
        )
        position += 32
