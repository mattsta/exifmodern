"""Read the GPS and sensor records that cameras in cars and on helmets write in video files.

Source: ../exiftool/lib/Image/ExifTool/QuickTimeStream.pl.
"""

from __future__ import annotations

lazy import binascii
lazy import json
lazy import re
lazy import struct

lazy from exifmodern.exiftool_compat.core import convert_unix_time
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import (
    to_string,
)
lazy from exifmodern.table_engine.binary_data import process_binary_data
lazy from exifmodern.table_engine.directories import Directory, handle_tag
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagTable, tag_table
lazy from exifmodern.table_engine.timed_metadata import (
    ALL_GPS,
    KNOTS,
    METERS_PER_SECOND,
    MILES_PER_HOUR,
    MORE_TAGS,
    RMC,
    StreamValue,
    date_text,
    degrees,
    documents,
    full_year,
    joined,
    nmea_degrees,
    number,
    signed_values,
    start_document,
    store,
    store_estimated_date,
    with_sign,
)
lazy from exifmodern.table_engine.timed_text import read_text
lazy from exifmodern.table_engine.values import FileData, Stream, read_value

_GPS_RECORD, _ACCELERATION_RECORD, _CIPHERED_RECORD, _3GF_RECORD = 32, 3, 311, 10
_CIPHERED = re.compile(rb".{2}\xf2\xe1\xf0\xeeTT\x98", re.DOTALL)
_GGA = re.compile(
    r"(\d{2})(\d{2})(\d+(?:\.\d*)?),(\d*?)(\d{1,2}\.\d+),([NS]),(\d*?)(\d{1,2}\.\d+),([EW]),"
    r"[1-6]?,(\d+)?,(\.\d+|\d+\.?\d*)?,(-?\d+\.?\d*)?,M?",
    re.ASCII,
)
_DENVER = re.compile(
    r"\b(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})\[1\]\[([NS])\]\[(\d{8})\]\[([EW])\]\[(\d{9})\]"
    r"\[([-+]?\d*)\]\[(\d*)\]\[(\d*)\]\[C?(\d*)\](([-+]\d{3})+)",
    re.ASCII,
)


def _wanted_length(session: Session, directory: Directory, size: int) -> int:
    """Return how much to read: just one record unless all are wanted."""
    if directory.length > size and not session.option("ExtractEmbedded"):
        session.warn(MORE_TAGS, 3)
        return size
    return directory.length


def process_gps0(session: Session, directory: Directory, _table: TagTable) -> bool:
    """Source: sub Process_gps0."""
    data, start = directory.data, directory.start
    if session.verbose is not None:
        session.verbose.directory("gps0", size=directory.length)
    if _CIPHERED.match(data):
        with documents(session):
            # ExifTool reads every other record
            for position in range(0, directory.length - _CIPHERED_RECORD + 1, 2 * _CIPHERED_RECORD):
                record = data[position : position + _CIPHERED_RECORD]
                if _CIPHERED.match(record) is None:
                    break
                start_document(session)
                read_text(session, record)
        return True
    end = start + _wanted_length(session, directory, _GPS_RECORD)
    session.byte_order = "II"
    with documents(session):
        for position in range(start, end - _GPS_RECORD + 1, _GPS_RECORD):
            latitude, longitude, altitude, speed, year, *date, track = struct.unpack_from(
                "<ddiH6BB", data, position
            )
            start_document(session)
            if abs(latitude) > 9000 or abs(longitude) > 18000:
                continue
            store(
                session,
                {
                    "GPSDateTime": date_text((year + 2000, *date)),
                    "GPSLatitude": degrees(latitude),
                    "GPSLongitude": degrees(longitude),
                    "GPSSpeed": speed,
                    "GPSTrack": track * 2,
                    "GPSAltitude": altitude,
                },
            )
    session.byte_order = "MM"
    return True


def process_gsen(session: Session, directory: Directory, _table: TagTable) -> bool:
    """Source: sub Process_gsen."""
    data, start = directory.data, directory.start
    if session.verbose is not None:
        session.verbose.directory("gsen", size=directory.length)
    end = start + _wanted_length(session, directory, _ACCELERATION_RECORD)
    with documents(session):
        for position in range(start, end - _ACCELERATION_RECORD + 1, _ACCELERATION_RECORD):
            axes = struct.unpack_from("3b", data, position)
            start_document(session)
            store(session, {"Accelerometer": joined(axis / 16 for axis in axes)})
    return True


def process_3gf(session: Session, directory: Directory, _table: TagTable) -> bool:
    """Read the acceleration records of Pittasoft cameras. Source: sub Process_3gf."""
    if session.verbose is not None:
        session.verbose.directory("3gf", size=directory.length)
    end = _wanted_length(session, directory, _3GF_RECORD)
    with documents(session):
        for position in range(0, end - _3GF_RECORD + 1, _3GF_RECORD):
            start_document(session)
            moment, *axes = struct.unpack_from(">I3h", directory.data, position)
            if moment == 0xFFFFFFFF:
                break
            shown = joined(axis / 10 for axis in axes)
            store(session, {"TimeCode": moment / 1000, "Accelerometer": shown})
    return True


def process_gdat(session: Session, directory: Directory, _table: TagTable) -> bool:
    """Read the JSON of Nextbase software. Source: sub Process_gdat."""
    if not session.has_option("ExtractEmbedded"):
        session.warn("Use the ExtractEmbedded option to extract timed GPSData", 3)
        return False
    text = re.sub(rb"[^A-Za-z0-9+/]", b"", directory.data)
    try:
        content = binascii.a2b_base64(text[: len(text) - (len(text) % 4 == 1)] + b"===")
        info = json.loads(content.decode("latin-1"), parse_float=str, parse_int=str)
    except ValueError:
        return False
    if not isinstance(info, dict):
        return False
    if info.get("cameraModel"):
        store(session, {"CameraModel": str(info["cameraModel"])})
    fixes = info.get("gpsData")
    if not isinstance(fixes, list):
        return False
    with documents(session):
        for fix in fixes:
            if isinstance(fix, dict) and fix.get("gpsStatus") == "A":
                start_document(session)
                store(session, _nextbase_tags(fix))
    return True


def _nextbase_tags(fix: dict[str, str]) -> dict[str, StreamValue | None]:
    axes = [fix.get(f"{axis}Acc") for axis in "xyz"]
    date = fix.get("datetime")
    return {
        "GPSDateTime": date.replace("-", ":").replace("T", " ") if date else None,
        "GPSLatitude": fix.get("lat"),
        "GPSLongitude": fix.get("lon"),
        "GPSSpeed": number(fix["speed"]) * MILES_PER_HOUR if "speed" in fix else None,
        "GPSTrack": fix.get("bearing"),
        "Accelerometer": None if None in axes else " ".join(axis or "" for axis in axes),
    }


def process_kenwood(session: Session, directory: Directory, _table: TagTable) -> bool:
    """Source: sub ProcessKenwood."""
    text = directory.data.decode("latin-1")
    date = r"(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})."
    record = re.compile(
        date + r"\d{14}.([NS])(\d+)([EW])(\d+)(?:([-+]\d{4})(\d+))?", re.ASCII | re.DOTALL
    )
    with documents(session):
        for part in re.finditer(r"\xfe\xfe([^\xfe]+)", text):
            match = record.match(part[1])
            if match is None:
                continue
            values = [int(value) for value in match.groups()[:6]]
            start_document(session)
            store(
                session,
                {
                    "GPSDateTime": date_text(values, zone=""),
                    "GPSLatitude": with_sign(degrees(int(match[8]) / 1e4), match[7]),
                    "GPSLongitude": with_sign(degrees(int(match[10]) / 1e4), match[9]),
                },
            )
            if match[11] is None:
                continue
            store(session, {"GPSAltitude": int(match[11]), "GPSSpeed": match[12]})
            axes, position = [], match.end()
            triple = re.compile(r"([-+]\d+)([-+]\d+)([-+]\d+)", re.ASCII)
            while found := triple.match(part[1], position):
                axes += [int(axis) / 1000 for axis in found.groups()]
                position = found.end()
            if axes:
                store(session, {"Accelerometer": joined(axes)})
            if not session.has_option("ExtractEmbedded"):
                session.warn(ALL_GPS, 3)
                break
    return True


def process_gps_log(session: Session, data: str) -> None:
    """Read a log with NMEA sentences, or that of a Denver camera. Source: sub ProcessGPSLog."""
    _read_nmea_log(session, data)
    with documents(session):
        for match in _DENVER.finditer(data):
            latitude = int(match[8][:2]) + int(match[8][2:]) / 600000
            longitude = int(match[10][:3]) + int(match[10][3:]) / 600000
            start_document(session)
            store(
                session,
                {
                    "GPSDateTime": "20{}:{}:{} {}:{}:{}Z".format(*match.groups()[:6]),
                    "GPSLatitude": with_sign(latitude, match[7]),
                    "GPSLongitude": with_sign(longitude, match[9]),
                    "GPSAltitude": number(match[11]) / 10 if match[11] else None,
                    "GPSSpeed": int(match[12]) if match[12] else None,
                    "GPSTrack": int(match[13]) if match[13] else None,
                    "KiloCalories": int(match[14]) / 10 if match[14] else None,
                    "Accelerometer": match[15],
                },
            )


def _read_nmea_log(session: Session, text: str) -> None:
    """Combine the sentences of each moment. Source: sub ProcessNMEA."""
    sentence = re.compile(r"(?:\[(\d+)\])?\$[A-Z]{2}(RMC|GGA),(\d{2}\d{2}\d+(?:\.\d*)?),", re.ASCII)
    fix: dict[str, StreamValue | None] = {}
    moment: str | None = None
    code: str | None = None
    position = 0

    def finish() -> None:
        if not (fix.get("GPSDateTime") and "GPSLatitude" in fix and "GPSLongitude" in fix):
            return
        started = session.text("StartTime")
        time = (int(code) - number(started)) / 1000 if code and started else None
        start_document(session, time)
        names = ("DateTime", "Latitude", "Longitude", "Speed", "Track", "Altitude")
        store(session, {f"GPS{n}": fix.get(f"GPS{n}") for n in (*names, "Satellites", "DOP")})

    with documents(session):
        while match := sentence.search(text, position):
            if moment is not None and number(match[3]) != number(moment):
                finish()
                fix, code = {}, None
            moment = match[3]
            position = match.end()
            if match[2] == "RMC":
                # the pattern begins with the name of the sentence
                fields = RMC.match(text, match.start(2) - 2)
                if fields is None:
                    continue
                code = match[1]
                date = f"{full_year(fields[14]):04d}:{fields[13]}:{fields[12]}"
                fix["GPSDateTime"] = f"{date} {fields[1]}:{fields[2]}:{fields[3]}Z"
                if fields[10]:
                    fix["GPSSpeed"] = number(fields[10]) * KNOTS
                if fields[11]:
                    fix["GPSTrack"] = fields[11]
            else:
                fields = _GGA.match(text, match.start(3))
                if fields is None:
                    continue
                fix["GPSSatellites"] = int(fields[10]) if fields[10] else None
                fix["GPSDOP"], fix["GPSAltitude"] = fields[11], fields[12]
            position = fields.end()
            fix["GPSLatitude"] = nmea_degrees(fields[4], fields[5], fields[6])
            fix["GPSLongitude"] = nmea_degrees(fields[7], fields[8], fields[9])
        if moment is not None:
            finish()


# --- records at the end of a file ----------------------------------------------------------------


def read_riff_trailer(session: Session, file: FileData, position: int) -> None:
    """Read the records of Auto-Vox cameras. Source: sub ProcessRIFFTrailer."""
    stream = Stream(file, position)
    session.byte_order = "II"
    with documents(session):
        while len(header := stream.read(8)) == 8:
            tag, length = header[:4], int.from_bytes(header[4:], "little")
            if tag == bytes(4):
                break
            if re.match(rb"[\w ]{4}", tag) is None or length >= 0x2000000:
                session.warn("Bad RIFF trailer")
                break
            data = stream.read(length)
            if len(data) < length:
                session.warn(f"Truncated {tag.decode('latin-1')} record in RIFF trailer")
                break
            verbose, name = session.verbose, tag.decode("latin-1")
            if verbose is not None:
                verbose.say(f"  - RIFF trailer '{name}' ({length} bytes)")
                verbose.dump(data, position=stream.position - length)
            with session.indented():
                if verbose is not None and name in {"gps0", "gsen"}:
                    verbose.directory(name, size=length)
                if name == "gps0":
                    _read_riff_gps(session, data)
                elif name == "gsen":
                    _read_riff_acceleration(session, data)
    session.byte_order = "MM"


def _read_riff_acceleration(session: Session, data: bytes) -> None:
    for at in range(0, len(data) - 12, 12):
        if data[at : at + 4] != b"AITS":
            session.warn("Unrecognized gsen record")
            return
        axes = struct.unpack_from("3b", data, at + 4)
        start_document(session)
        moment = int.from_bytes(data[at + 8 : at + 12], "little") / 1000
        shown = joined(axis / 24 for axis in axes)
        store(session, {"SampleTime": moment, "Accelerometer": shown})


def _read_riff_gps(session: Session, data: bytes) -> None:
    for at in range(0, len(data) - 0x28, 0x28):
        if data[at : at + 4] != b"AITG":
            session.warn("Unrecognized gps0 record")
            return
        latitude, longitude, speed, year, *date, track, north, east, moment = struct.unpack_from(
            "<4x2d4xH6B3BxI", data, at
        )
        start_document(session)
        if abs(latitude) > 9000 or abs(longitude) > 18000:
            session.warn("Bad gps0 record")
            return
        store(
            session,
            {
                "SampleTime": moment / 1000,
                "GPSDateTime": date_text((year + 1900, *date)),
                "GPSLatitude": degrees(latitude) * (-1 if north == 2 else 1),
                "GPSLongitude": degrees(longitude) * (-1 if east == 2 else 1),
                "GPSSpeed": speed * KNOTS,
                "GPSTrack": track * 2,
            },
        )


def read_kenwood_trailer(session: Session, file: FileData, position: int) -> None:
    """Read what follows 14 times the letter C. Source: sub ProcessKenwoodTrailer."""
    stream = Stream(file, position)
    if stream.read(14) != b"C" * 14:
        return
    if session.verbose is not None:
        session.verbose.directory("Kenwood trailer")
    if not session.has_option("ExtractEmbedded"):
        session.warn(
            "Use the ExtractEmbedded option to extract timed GPSData from Kenwood trailer", 3
        )
        return
    names = ("GPSLatitude", "GPSLongitude", "GPSSpeed", "", "x", "y", "z")
    with documents(session):
        while record := stream.read(121).decode("latin-1"):
            date = re.match(r"GPSDATA--(\d{4})" + r"(\d{2})" * 5, record, re.ASCII)
            if date is None:
                break
            start_document(session)
            store(session, {"GPSDateTime": "{}:{}:{} {}:{}:{}".format(*date.groups())})
            axes = []
            for index, name in enumerate(names):
                field = record[23 + 14 * index : 37 + 14 * index]
                match = re.fullmatch(r"([NSEW]?)([-+]?\d+\.\d+)\n?", field, re.ASCII)
                if match is None or not name:
                    continue
                if len(name) == 1:
                    axes.append(match[2])
                    continue
                is_negative = match[1] in {"S", "W"}
                store(session, {name: -number(match[2]) if is_negative else match[2]})
            if len(axes) == 3:
                store(session, {"Accelerometer": " ".join(axes)})


# --- records of one maker ------------------------------------------------------------------------

_CAMM_SIZES = {1: 12, 2: 16, 3: 16, 4: 16, 5: 28, 6: 60, 7: 16}
_TOMTOM_SIZES = {0: 12, 1: 4, 2: 12, 3: 12, 5: 92, 0xFF: 4}
_TOMTOM_START, _MAX_SKIPPED = 76, 0x100
_WANTED_TOMTOM = frozenset({0, 3, 5})


def process_camm(session: Session, directory: Directory, _table: TagTable) -> bool:
    """Source: sub ProcessCAMM."""
    data, position = directory.data, directory.start
    end, is_read = position + directory.length, False
    while position + 4 < end:
        kind = int.from_bytes(data[position + 2 : position + 4], "little")
        size = _CAMM_SIZES.get(kind)
        if size is None:
            session.warn(f"Unknown camm record type {kind}")
            break
        if position + size > end:
            session.warn(f"Truncated camm record {kind}")
            break
        record = directory.copy()
        record.start, record.length = position, size
        table = tag_table(f"Image::ExifTool::QuickTime::camm{kind}")
        is_read |= process_binary_data(session, record, table)
        position += size
    return is_read


def process_garmin_gps(session: Session, directory: Directory, _table: TagTable) -> bool:
    """Source: sub ProcessGarminGPS."""
    data, group = directory.data, session.group1
    if session.verbose is not None:
        session.verbose.directory("GarminGPS")
    session.set_group1("Garmin")
    with documents(session):
        for position in range(33, len(data) - 19, 20):
            moment, speed, latitude, longitude = struct.unpack_from(">IH6x2i", data, position)
            start_document(session)
            date = convert_unix_time([moment - 2082844800])
            store(session, {"GPSDateTime": f"{to_string(date)}Z"})
            if latitude != -(1 << 31) or longitude != -(1 << 31):
                scale = 180 / (1 << 31)
                store(
                    session,
                    {
                        "GPSLatitude": latitude * scale,
                        "GPSLongitude": longitude * scale,
                        "GPSSpeed": speed,
                        "GPSSpeedRef": "M",
                    },
                )
    session.set_group1(group)
    return True


def process_360_fly(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: sub Process360Fly."""
    data, last_time = directory.data, -1
    with documents(session):
        for position in range(16, len(data) - 31, 32):
            kind = data[position]
            moment = int.from_bytes(data[position + 2 : position + 10])
            if table.tags(str(kind)) and moment != last_time:
                start_document(session)
                last_time = moment
            handle_tag(session, table, str(kind), data=data, start=position, size=32)
            if kind == 5:
                store_estimated_date(session, moment / 1e6)
    return True


def process_fmas(session: Session, directory: Directory, _table: TagTable) -> bool:
    """Read the records of a Vantrue N2S. Source: sub ProcessFMAS."""
    data = directory.data
    if len(data) < 160 or not re.match(rb"FMAS\0\0\0\0.{72}SAMM.{36}A", data, re.DOTALL):
        return False
    if session.verbose is not None:
        session.verbose.directory("FMAS", size=len(data))
    # these are big-endian where the format of the rest is not
    year, month, day, hour, minute, second = struct.unpack_from("<H5B", data, 96)
    _valid, east, north, *numbers = struct.unpack_from("<3c3BH2B3H", data, 120)
    degree, minutes, _zero, parts, degree2, minutes2, parts2, speed, track = numbers
    acceleration, _rational = read_value(data, 0x6C, "float", 3, 12, "II")
    store(
        session,
        {
            "GPSDateTime": date_text((year, month, day, hour, minute, second), zone=""),
            "GPSLatitude": with_sign(
                degree2 + (minutes2 + parts2 / 6000) / 60, "S" if north == b"S" else ""
            ),
            "GPSLongitude": with_sign(
                degree + (minutes + parts / 6000) / 60, "W" if east == b"W" else ""
            ),
            "GPSSpeed": speed * MILES_PER_HOUR,
            "GPSTrack": track,
            "Accelerometer": acceleration,
        },
    )
    return True


def process_wolfbox(session: Session, directory: Directory, _table: TagTable) -> bool:
    """Read the records of a Wolfbox G900 or Redtiger F9. Source: sub ProcessWolfbox."""
    data = directory.data
    if len(data) < 0xF8:
        return False
    if session.verbose is not None:
        session.verbose.directory("Wolfbox", size=len(data))
    day, month, year = struct.unpack_from("<3I", data, 104)
    clock = struct.unpack_from("<3I", data, 160)
    values = []
    for position in (0x48, 0x58, 0xB0, 0xC0, 0xE8):
        value, scale = struct.unpack_from("<2q", data, position)
        values.append(value / (scale or 1))
    speed, track, latitude, longitude, altitude = values
    store(
        session,
        {
            "GPSDateTime": date_text((year, month, day, *clock)),
            "GPSLatitude": degrees(latitude),
            "GPSLongitude": degrees(longitude),
            "GPSSpeed": speed * KNOTS,
            "GPSTrack": track,
            "GPSAltitude": altitude,
        },
    )
    return True


def process_ttad(session: Session, directory: Directory, _table: TagTable) -> bool:
    """Read the records of a TomTom Bandit. Source: sub ProcessTTAD."""
    data, end = directory.data, directory.length
    if end < _TOMTOM_START:
        return False
    if session.verbose is not None:
        session.verbose.directory("TTAD", size=end)
    wants_all = session.has_option("ExtractEmbedded")
    position, moment, found = _TOMTOM_START, 0, set[int]()
    is_lost, has_warned, skipped = True, False, 0
    session.byte_order = "II"
    with documents(session):
        while position < end:
            kind = data[position]
            position += 1
            if is_lost and kind != 0xFF:
                skipped += 1
                if skipped > _MAX_SKIPPED:
                    session.warn("Unrecognized or bad TTAD data", 1)
                    break
                continue
            size = _TOMTOM_SIZES.get(kind)
            if size is None:
                if not has_warned:
                    session.warn(f"Unknown TTAD record type {kind}", 1)
                is_lost = has_warned = True
                skipped += 1
                continue
            if position + size > end:
                break
            if kind == 0xFF:
                next_moment = int.from_bytes(data[position : position + 4], "little")
                if is_lost:
                    if not moment <= next_moment <= moment + 250:
                        skipped += 1
                        continue
                    is_lost, skipped = False, 0
                position, moment = position + size, next_moment
                continue
            if not wants_all and kind in found:
                position += size
                continue
            found.add(kind)
            _store_tomtom_record(session, data, position, kind, moment / 1000)
            if not wants_all and found >= _WANTED_TOMTOM:
                session.warn(MORE_TAGS, 3)
                break
            position += size
    session.byte_order = "MM"
    return True


def _store_tomtom_record(
    session: Session, data: bytes, position: int, kind: int, moment: float
) -> None:
    if kind in {0, 3}:
        start_document(session, moment)
        axes = joined(value / 1000 for value in signed_values(data, position))
        store(session, {"Accelerometer" if kind else "AngularVelocity": axes})
    elif kind == 5:
        time, speed, altitude, latitude, longitude, track, *others = struct.unpack_from(
            "<d4x4d4x4d", data, position
        )
        start_document(session, moment)
        store(
            session,
            {
                "GPSDateTime": f"{to_string(convert_unix_time([time, None, 3]))}Z",
                "GPSLatitude": latitude,
                "GPSLongitude": longitude,
                "GPSAltitude": altitude,
                "GPSSpeed": speed * METERS_PER_SECOND,
                "GPSTrack": track,
            },
        )
        if session.unknown_level:
            store(session, {"Unknown03": joined(others)})
    elif session.unknown_level:
        start_document(session, moment)
        count = 1 if kind == 1 else 3
        store(session, {f"Unknown0{kind}": joined(signed_values(data, position, count))})


def read_gps_atom(session: Session, data: bytes) -> None:
    """Read an atom "GPS " at the top of a file. Source: sub ParseTag."""
    with documents(session):
        for position in range(0, len(data) - 36, 36):
            record = data[position : position + 36]
            if record == bytes(36):
                break
            fields = struct.unpack_from("<8x2IcIcI", record)
            moment, speed, north, latitude, east, longitude = fields
            start_document(session)
            store_estimated_date(session, moment)
            shown = degrees(latitude / 1e3), degrees(longitude / 1e3)
            store(
                session,
                {
                    "GPSLatitude": -shown[0] if north == b"S" else shown[0],
                    "GPSLongitude": -shown[1] if east == b"W" else shown[1],
                    "GPSSpeed": speed / 1e3,
                },
            )
