"""Read the "freeGPS" blocks of dashcams, which have a different layout for nearly each maker.

Source: ../exiftool/lib/Image/ExifTool/QuickTimeStream.pl, sub ProcessFreeGPS. Examples of all
layouts are in the comments there.
"""

from __future__ import annotations

lazy import binascii
lazy import re
lazy import struct
lazy import time
lazy from dataclasses import field

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.table_engine.directories import Directory, new_tag
lazy from exifmodern.table_engine.ligo_gps import read_ligo_gps
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagTable
lazy from exifmodern.table_engine.timed_metadata import (
    KNOTS,
    METERS_PER_SECOND,
    RMC,
    StreamValue,
    date_text,
    degrees,
    full_year,
    joined,
    number,
    signed_values,
    start_document,
    store,
    store_estimated_date,
    stream_table,
)

_MIN_SIZE = 82
_FLAGS = re.DOTALL | re.ASCII
_XOR = bytes(byte ^ 0xAA for byte in range(256))
_RING_RECORD = 52
_LATEST_DATE = (24, 59, 59, 2200, 12, 31)
_LUCKY_KEYS = ("luckychip gps", "customer ## gps")
_NO_ACCELERATION = frozenset({bytes(12), bytes.fromhex("010002000300040005000600")})
_KODAK_WITH_SCALE = "3.01.054"

_GGA = re.compile(
    r"\$[A-Z]{2}GGA,(\d{2})(\d{2})(\d+(?:\.\d*)?),(\d+\.\d+),([NS]),(\d+\.\d+),([EW]),[1-6]?,"
    r"(\d+)?,(\.\d+|\d+\.?\d*)?,(-?\d+\.?\d*)?,M?",
    _FLAGS,
)


@dataclass(slots=True)
class _Fix:
    """A position and what else a block tells. Coordinates may be degrees with minutes."""

    # hour, minute and second
    clock: tuple[int, int, str] | None = None
    # year, month and day
    date: tuple[int, int, int] | None = None
    latitude: float | None = None
    longitude: float | None = None
    latitude_direction: str = ""
    longitude_direction: str = ""
    is_decimal: bool = False
    altitude: StreamValue | None = None
    speed: StreamValue | None = None
    track: StreamValue | None = None
    acceleration: str = ""
    more: list[tuple[str, StreamValue | None]] = field(default_factory=list)

    def set_date(self, values: tuple[int, ...]) -> None:
        """Take a date from its hour, minute, second, year, month and day."""
        hour, minute, second, year, month, day = values
        self.clock, self.date = (hour, minute, str(second)), (year, month, day)

    def set_directions(self, directions: str) -> None:
        self.latitude_direction, self.longitude_direction = directions[0], directions[1]


# what a layout returns if its tags are stored already, or if there are none
type _Result = _Fix | bool


def process_free_gps(session: Session, directory: Directory, _table: TagTable) -> bool:
    return read_free_gps(session, directory.data, position=directory.address)


def read_free_gps(
    session: Session,
    data: bytes,
    sample_time: float | None = None,
    duration: float | None = None,
    *,
    position: int = 0,
) -> bool:
    """Read a block that starts at ``position`` in the file."""
    if len(data) < _MIN_SIZE:
        return False
    order, session.byte_order = session.byte_order, "II"
    session.timed.has_free_gps = True
    result = _read_layout(session, data, sample_time, position)
    session.byte_order = order
    if isinstance(result, bool):
        return bool(session.text("DOC_NUM")) if result else False
    if result.date is not None and not 1 <= result.date[1] <= 12:
        return False
    start_document(session, sample_time, duration)
    _store_fix(session, result)
    return True


def _store_fix(session: Session, fix: _Fix) -> None:
    if fix.clock is not None:
        hour, minute, second = fix.clock
        if re.match(r"\d{2}", second, re.ASCII) is None:
            second = f"0{second}"
        if fix.date is None:
            store(session, {"GPSTimeStamp": f"{hour:02d}:{minute:02d}:{second}Z"})
        else:
            year, month, day = fix.date
            date = (year + 2000 if year < 2000 else year, month, day, hour, minute)
            store(session, {"GPSDateTime": date_text(date, second)})
    if fix.latitude is not None and fix.longitude is not None:
        latitude, longitude = fix.latitude, fix.longitude
        if not fix.is_decimal:
            latitude, longitude = degrees(latitude), degrees(longitude)
        store(
            session,
            {
                "GPSLatitude": latitude * (-1 if fix.latitude_direction == "S" else 1),
                "GPSLongitude": longitude * (-1 if fix.longitude_direction == "W" else 1),
            },
        )
    store(session, {"GPSAltitude": fix.altitude, "GPSSpeed": fix.speed, "GPSTrack": fix.track})
    for name, value in fix.more:
        if value is None:
            session.warn(f"Error extracting value for {name}")
        store(session, {name: value})
    if fix.acceleration:
        store(session, {"Accelerometer": fix.acceleration})


def _scaled(data: bytes, position: int, divisor: int, count: int = 3) -> str:
    values = signed_values(data, position, count)
    return joined(value / divisor if divisor > 1 else value for value in values)


def _floats(data: bytes, position: int, count: int) -> tuple[float, ...]:
    return struct.unpack_from(f"<{count}f", data, position)


def _double(data: bytes, position: int) -> float:
    value: float = struct.unpack_from("<d", data, position)[0]
    return value


def _integers(data: bytes, position: int, count: int) -> tuple[int, ...]:
    return struct.unpack_from(f"<{count}I", data, position)


def _read_layout(
    session: Session, data: bytes, sample_time: float | None, data_position: int
) -> _Result:
    """Find the layout of a block, and read it."""

    def starts(pattern: bytes) -> re.Match[bytes] | None:
        return re.match(pattern, data, re.DOTALL)

    if data[18:26] == b"\xaa\xaa\xf2\xe1\xf0\xee\x54\x54":
        return _read_azdome(session, data)
    if starts(rb".{52}\d{14}"):
        return _read_nextbase(data)
    if match := starts(rb"(.{37}|.{85})\0\0\0A([NS][EW])\0"):
        # there are 48 bytes more in the header of a Kenwood camera
        start = 48 if len(match[1]) == 85 else 0
        return _read_viofo_or_e_ace(session, data[start:], match[2].decode())
    match = starts(rb"(.{16}|.{48}|.{80}|.{116})LIGOGPSINFO\0")
    if match is not None and len(data) >= len(match[1]) + 0x84:
        position = len(match[1])
        if position == 16 and starts(rb".{12}\xf0\x03\0\0.{16}\0{4}"):
            session.timed.ligo_scale = 3
        read_ligo_gps(session, data, f"LigoGPS_{position}", position)
        return True
    if match := starts(rb".{60}A\0{3}.{4}([NS])\0{3}.{4}([EW])\0{3}"):
        return _read_akaso(data, (match[1] + match[2]).decode())
    if starts(rb".{60}4W`b]S<") and len(data) >= 140:
        return _read_shifted_nmea(data)
    if starts(rb".{64}[\x01-\x0c]\0{3}[\x01-\x1f]\0{3}A[NS][EW]\0{5}"):
        return _read_akaso_v1(session, data)
    if starts(rb".{12}\xac\0\0\0.{44}.{72}"):
        session.warn("Can't yet decrypt EACHPAI timed GPS", 1)
        return True
    if match := starts(rb".{64}A([NS][EW])\0"):
        return _read_vantrue_s1(data, match[1].decode())
    if data[0x45:0x48] == b"ATC":
        _read_ring_buffer(session, data, data_position)
        return True
    match = starts(rb".{60}A\0.{10}([NS])\0.{14}([EW])\0")
    if match is not None and len(data) >= 0x88:
        return _read_doubles(data, (match[1] + match[2]).decode())
    return _read_other_layout(session, data, sample_time)


def _read_other_layout(session: Session, data: bytes, sample_time: float | None) -> _Result:
    def starts(pattern: bytes) -> re.Match[bytes] | None:
        return re.match(pattern, data, re.DOTALL)

    if starts(rb".{16}A([NS])([EW])\0"):
        _store_innovv_records(session, data)
        return True
    if starts(rb".{20}[\0-\x18][\0-\x3b]{2}[\0-\x09]A([NS])([EW])"):
        _store_xbht_records(session, data)
        return True
    if match := starts(rb".{28}A.{11}([NS]).{15}([EW])"):
        return _read_vantrue_n4(data, (match[1] + match[2]).decode())
    if starts(rb".{72}A[NS][EW]\0"):
        return _read_novatek(session, data)
    if match := starts(rb".{23}(\d{4})/(\d{2})/(\d{2}) (\d{2}):(\d{2}):(\d{2}) [N|S]"):
        return _read_xgody(data, match)
    # this one has no newline in the first bytes
    if re.match(rb".{30}A.{20}VV", data):
        store_estimated_date(session, sample_time)
        latitude, longitude = signed_values(data, 31, 2)
        return _Fix(
            latitude=latitude / 1e5, longitude=longitude / 1e5, speed=signed_values(data, 43, 1)[0]
        )
    _store_nextbase_records(session, data)
    return True


# --- layouts with one position ------------------------------------------------------------------


def _read_azdome(session: Session, data: bytes) -> _Fix:
    fix, plain = _Fix(), data[18 : 18 + 0x101].translate(_XOR)
    if session.verbose is not None:
        session.verbose.say("[decrypted freeGPS data]", above=1)
        session.verbose.dump(plain)
    text = plain.decode("latin-1")
    label: str | None = None
    if match := re.match(
        r".{8}(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2}).(.{15})([NS])(\d{8})([EW])(\d{9})(\d{8})?",
        text,
        _FLAGS,
    ):
        year, month, day, hour, minute = (int(part) for part in match.groups()[:5])
        fix.date, fix.clock, label = (year, month, day), (hour, minute, match[6]), match[7]
        fix.set_directions(match[8] + match[10])
        fix.latitude, fix.longitude = int(match[9]) / 1e4, int(match[11]) / 1e4
        if match[12] is not None:
            fix.speed = int(match[12])
        elif speed := re.match(r".{57}[-+]\d{4}(\d{3})", text, _FLAGS):
            fix.speed = int(speed[1])
    axis = r"([-+]\d{3})"
    if match := re.match(rf".{{65}}({axis}{axis}{axis}{axis}*)", text, _FLAGS):
        fix.acceleration = joined(int(match[index]) / 100 for index in (2, 3, 4))
        fix.more.append(("AccelerometerData", re.sub(r"(?<=.)([-+])", r" \1", match[1])))
    elif match := re.match(rf".{{173}}{axis}{axis}{axis}", text, _FLAGS):
        fix.acceleration = joined(int(part) / 100 for part in match.groups())
        if fix.date is None and (
            date := re.match(
                r".{8}(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2}).(.{15})", text, _FLAGS
            )
        ):
            year, month, day, hour, minute = (int(part) for part in date.groups()[:5])
            fix.date, fix.clock, label = (year, month, day), (hour, minute, date[6]), date[7]
    if label and (label := re.sub(r"\s+\Z", "", label.partition("\0")[0], flags=re.ASCII)):
        fix.more.append(("UserLabel", label))
    return fix


def _read_nextbase(data: bytes) -> _Fix:
    fix, text = _Fix(), data.decode("latin-1")
    clock = [text[at : at + size] for at, size in ((52, 4), *((56 + 2 * n, 2) for n in range(5)))]
    fix.more = [("CameraDateTime", f"{':'.join(clock[:3])} {':'.join(clock[3:])}")]
    if match := re.search(
        r"\$[A-Z]{2}RMC,(\d{2})(\d{2})(\d+(?:\.\d*)?),A?,(\d+\.\d+),([NS]),(\d+\.\d+),([EW]),"
        r"(\d*\.?\d*),(\d*\.?\d*),(\d{2})(\d{2})(\d+)",
        text,
        _FLAGS,
    ):
        fix.clock = int(match[1]), int(match[2]), match[3]
        fix.date = full_year(match[12]), int(match[11]), int(match[10])
        fix.latitude, fix.longitude = number(match[4]), number(match[6])
        fix.set_directions(match[5] + match[7])
        fix.speed = number(match[8]) * KNOTS if match[8] else None
        fix.track = match[9] or None
    if match := _GGA.search(text):
        if fix.date is None:
            fix.clock = int(match[1]), int(match[2]), match[3]
            fix.latitude, fix.longitude = number(match[4]), number(match[6])
            fix.set_directions(match[5] + match[7])
        fix.altitude = match[10]
        fix.more = [("GPSDOP", match[9]), ("GPSSatellites", match[8]), *fix.more]
    if fix.latitude is not None and len(data) >= 80:
        fix.acceleration = _scaled(data, 68, 256)
    return fix


def _read_viofo_or_e_ace(session: Session, data: bytes, directions: str) -> _Fix:
    fix = _Fix()
    fix.set_directions(directions)
    fix.set_date(_integers(data, 16, 6))
    texts = data[0x2C:0x40], data[0x40:0x54]
    is_long = len(data) >= 0x78
    is_encrypted = is_long and all(
        re.fullmatch(rb"[A-Za-z0-9+/]{8,20}={0,2}\0*\n?", text) for text in texts
    )
    is_text = is_long and all(re.fullmatch(rb"\d{1,5}\.\d+\0*\n?", text) for text in texts)
    if not is_encrypted and not is_text:
        _use_utc(session, fix)
        fix.latitude, fix.longitude, speed, fix.track = _floats(data, 0x2C, 4)
        fix.speed = speed * KNOTS
        if data[60:72] not in _NO_ACCELERATION:
            fix.acceleration = _scaled(data, 60, 256)
        return fix
    speed, fix.track = _floats(data, 0x54, 2)
    fix.speed = speed * KNOTS
    fix.acceleration = _scaled(data, 92, 1)
    if not is_encrypted:
        fix.latitude, fix.longitude = (
            number(text.rstrip(b"\0").decode("latin-1")) for text in texts
        )
        return fix
    found = _decrypted_coordinates(*(_from_base64(text) for text in texts))
    if found is None:
        session.warn("Unknown encryption for latitude/longitude")
    else:
        fix.latitude, fix.longitude = found
    return fix


def _use_utc(session: Session, fix: _Fix) -> None:
    """Convert a date, which is in local time if it has the whole year."""
    if fix.date is None or fix.clock is None or fix.date[0] < 2000:
        return
    (year, month, day), (hour, minute, second) = fix.date, fix.clock
    try:
        moment = time.mktime((year, month, day, hour, minute, int(second), 0, 0, -1))
    except OverflowError, ValueError:
        return
    utc = time.gmtime(moment)
    fix.date, fix.clock = (
        (utc.tm_year, utc.tm_mon, utc.tm_mday),
        (utc.tm_hour, utc.tm_min, str(utc.tm_sec)),
    )
    session.warn("Converting GPSDateTime to UTC based on local time zone", 1)


def _from_base64(text: bytes) -> bytes:
    text = re.sub(rb"[^A-Za-z0-9+/]", b"", text)
    return binascii.a2b_base64(text[: len(text) - (len(text) % 4 == 1)] + b"===")


def _decrypted_coordinates(latitude: bytes, longitude: bytes) -> tuple[float, float] | None:
    """Try the known keys, one of which has a letter that differs."""
    keys = [_LUCKY_KEYS[0], *(_LUCKY_KEYS[1].replace("#", chr(97 + n)) for n in range(19))]
    for key in keys:
        first = _decrypted_lucky(latitude, key.encode())
        second = _decrypted_lucky(longitude, key.encode())
        if re.fullmatch(r"\d{1,4}\.\d+\n?", first, re.ASCII) and re.fullmatch(
            r"\d{1,5}\.\d+\n?", second, re.ASCII
        ):
            return number(first), number(second)
    return None


def _decrypted_lucky(data: bytes, key: bytes) -> str:
    """Source: sub DecryptLucky, which is RC4."""
    state, j = [*range(256)], 0
    for i in range(256):
        j = (j + state[i] + key[i % len(key)]) & 0xFF
        state[i], state[j] = state[j], state[i]
    result, k = bytearray(data), 0
    for index in range(len(data)):
        j = (index + 1) & 0xFF
        k = (k + state[j]) & 0xFF
        state[j], state[k] = state[k], state[j]
        result[index] ^= state[(state[j] + state[k]) & 0xFF]
    return result.decode("latin-1")


def _read_akaso(data: bytes, directions: str) -> _Fix:
    fix = _Fix()
    fix.set_directions(directions)
    values = struct.pack("<9I", *_integers(data, 48, 3), *_integers(data.ljust(112, b"\0"), 88, 6))
    fix.set_date(struct.unpack_from("<6I", values))
    fix.latitude, fix.longitude = _floats(data, 0x40, 1)[0], _floats(data, 0x48, 1)[0]
    speed, track = _floats(data.ljust(112, b"\0"), 0x50, 2)
    fix.speed = speed
    if data[16:20] == b"x.xx":
        track += 180
        track -= 360 if track >= 360 else 0
    else:
        fix.acceleration = _scaled(values, 24, 1000)
    fix.track = track
    return fix


def _read_shifted_nmea(data: bytes) -> _Result:
    """Read a sentence whose characters are 16 too high."""
    text = bytes(byte - 16 if byte >= 16 else byte for byte in data[60:140]).decode("latin-1")
    match = RMC.search(text)
    if match is None:
        return True
    fix = _Fix(clock=(int(match[1]), int(match[2]), match[3]))
    fix.date = full_year(match[14]), int(match[13]), int(match[12])
    fix.latitude, fix.longitude = number(match[4] + match[5]), number(match[7] + match[8])
    fix.set_directions(match[6] + match[9])
    fix.speed = number(match[10]) * KNOTS if match[10] else None
    fix.track = match[11] or None
    return fix


def _read_akaso_v1(session: Session, data: bytes) -> _Fix:
    fix = _Fix(is_decimal=True)
    fix.set_date(_integers(data, 48, 6))
    fix.set_directions(data[73:75].decode())
    session.warn("GPSLatitude/Longitude encryption is not yet known, so these will be wrong")
    data = data.ljust(0x68, b"\0")
    fix.speed, track = _floats(data, 0x60, 2)
    fix.track = track + 180
    fix.latitude, fix.longitude = _double(data, 0x50), _double(data, 0x58)
    return fix


def _read_vantrue_s1(data: bytes, directions: str) -> _Result:
    data = data.ljust(0x70, b"\0")
    year, month, day, hour, minute, second = _integers(data, 68, 6)
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return True
    fix = _Fix()
    fix.set_date((hour, minute, second, year, month, day))
    fix.set_directions(directions)
    fix.acceleration = _scaled(data.ljust(124, b"\0"), 112, 1000)
    fix.longitude, fix.latitude, speed, fix.track, fix.altitude = _floats(data, 0x5C, 5)
    fix.speed = speed * KNOTS
    return fix


def _read_doubles(data: bytes, directions: str) -> _Fix:
    fix = _Fix()
    fix.set_directions(directions)
    fix.set_date((*_integers(data, 48, 3), *_integers(data, 112, 3)))
    fix.acceleration = _scaled(data, 124, 1000)
    fix.latitude, fix.longitude = _double(data, 0x40), _double(data, 0x50)
    fix.speed, fix.track = _double(data, 0x60) * KNOTS, _double(data, 0x68)
    return fix


def _read_vantrue_n4(data: bytes, directions: str) -> _Fix:
    data = data.ljust(104, b"\0")
    fix = _Fix()
    fix.set_directions(directions)
    fix.set_date((*_integers(data, 16, 3), *_integers(data, 80, 3)))
    fix.acceleration = _scaled(data, 92, 1000)
    fix.latitude, fix.longitude = abs(_double(data, 32)), abs(_double(data, 48))
    fix.speed, fix.track = _double(data, 64) * KNOTS, _double(data, 72)
    return fix


def _read_novatek(session: Session, data: bytes) -> _Fix:
    data = data.ljust(0x5C, b"\0") if len(data) < 0x5C else data
    fix = _Fix()
    fix.set_date(_integers(data, 48, 6))
    fix.set_directions(data[73:75].decode())
    if data[16:19] == b"IQS":
        latitude, longitude, speed = signed_values(data, 0x4C)
        fix.is_decimal = True
        fix.latitude, fix.longitude = abs(latitude / 1e7), abs(longitude / 1e7)
        fix.speed = speed / 100 * METERS_PER_SECOND
        fix.altitude = _floats(data, 0x58, 1)[0] / 1000
    else:
        fix.latitude, fix.longitude, speed_, fix.track = _floats(data, 0x4C, 4)
        fix.speed = speed_ * KNOTS
        if session.text("KodakVersion") == _KODAK_WITH_SCALE:
            fix.latitude = (fix.latitude - 187.982162849635) / 3
            fix.longitude = (fix.longitude - 2199.19873715495) / 2
            fix.is_decimal = True
        elif (
            _integers(data, 0, 1)[0] == 0x400000
            and abs(fix.latitude) <= 90
            and abs(fix.longitude) <= 180
        ):
            fix.is_decimal = True
            fix.speed = speed_ * KNOTS / KNOTS
    if len(data) >= 0xB0:
        # some have more precise numbers, too
        latitude_, longitude_ = _double(data, 0x70), _double(data, 0x80)
        if abs(latitude_ - fix.latitude) < 0.001 and abs(longitude_ - fix.longitude) < 0.001:
            fix.latitude, fix.longitude = latitude_, longitude_
            fix.altitude = _double(data, 0xA0)
    return fix


def _read_xgody(data: bytes, match: re.Match[bytes]) -> _Fix:
    fix = _Fix(is_decimal=True)
    year, month, day, hour, minute, second = (part.decode() for part in match.groups())
    fix.date, fix.clock = (int(year), int(month), int(day)), (int(hour), int(minute), second)
    axes, table = [], stream_table()
    for item in data[43:].rstrip(b"\0").decode("latin-1").split():
        pair = re.fullmatch(r"([A-Z]):([-+]?\d+(?:\.\d+)?)", item, re.ASCII | re.IGNORECASE)
        if pair is None:
            is_number = re.fullmatch(r"\d+\.\d+", item, re.ASCII)
            if fix.longitude is not None and fix.speed is None and is_number:
                fix.speed = number(item) * KNOTS
            continue
        match pair[1]:
            case "N" | "S":
                fix.latitude, fix.latitude_direction = number(pair[2]), pair[1]
            case "E" | "W":
                fix.longitude, fix.longitude_direction = number(pair[2]), pair[1]
            case "x" | "y" | "z":
                axes.append(pair[2])
            case "A":
                fix.track = pair[2]
            case name:
                if not table.tags(name):
                    new_tag(table, name, f"Unknown_{name}", unknown=1)
                fix.more.append((name, pair[2]))
    fix.acceleration = " ".join(axes)
    return fix


# --- layouts with several positions -------------------------------------------------------------


def _store_innovv_records(session: Session, data: bytes) -> None:
    for match in re.finditer(rb"A([NS])([EW])\0(.{28})", data, re.DOTALL):
        latitude, longitude, speed, track = _floats(match[3], 0, 4)
        start_document(session)
        store(
            session,
            {
                "GPSLatitude": degrees(abs(latitude)) * (-1 if match[1] == b"S" else 1),
                "GPSLongitude": degrees(abs(longitude)) * (-1 if match[2] == b"W" else 1),
                "GPSSpeed": speed * KNOTS,
                "GPSTrack": track,
                "Accelerometer": _scaled(match[3], 16, 1),
            },
        )


def _store_xbht_records(session: Session, data: bytes) -> None:
    for match in re.finditer(rb".{7}[\0-\x09]A[NS][EW].{25}", data, re.DOTALL):
        _, *date, tenth = match[0][:8]
        latitude, longitude, speed = struct.unpack_from("<2I4xH", match[0], 16)
        directions = match[0][9:11]
        start_document(session)
        store(
            session,
            {
                "GPSDateTime": f"{date_text((date[0] + 2000, *date[1:]), zone='')}.{tenth}",
                "GPSLatitude": degrees(latitude / 1e4) * (-1 if directions[:1] == b"S" else 1),
                "GPSLongitude": degrees(longitude / 1e4) * (-1 if directions[1:] == b"W" else 1),
                "GPSSpeed": speed,
            },
        )


def _store_nextbase_records(session: Session, data: bytes) -> None:
    """Read the records of 32 bytes, up to the first without a date."""
    position = 0x32
    while position + 0x15 <= len(data):
        speed, track, year, month, day, hour, minute, tenths, latitude, longitude = (
            struct.unpack_from(">HhH4BHx2i", data, position)
        )
        if not (
            2000 <= year <= 2200
            and 1 <= month <= 12
            and 1 <= day <= 31
            and hour <= 59
            and minute <= 59
            and tenths <= 600
        ):
            return
        start_document(session)
        second = f"{tenths / 10:04.1f}"
        store(
            session,
            {
                "GPSDateTime": date_text((year, month, day, hour, minute), second),
                "GPSLatitude": latitude / 1e7,
                "GPSLongitude": longitude / 1e7,
                "GPSSpeed": speed / 100 * METERS_PER_SECOND,
                "GPSTrack": track / 100 + (360 if track < 0 else 0),
            },
        )
        position += 0x20
        if position > len(data) - 0x1E:
            return


def _read_ring_buffer(session: Session, data: bytes, data_position: int) -> None:
    """Read the new records of a buffer that a camera stores as a whole each time.

    New ones come after the newest one of the block before.
    """
    state = session.timed
    position, newest, is_new = 0x30, 0, False
    while position + _RING_RECORD < len(data):
        record = bytearray(data[position : position + _RING_RECORD])
        first, second = record[0x14], record[0x1C]
        for index in (*range(0x15), *range(0x18, 0x1C)):
            record[index] ^= first
        for index in (0x1C, *range(0x20, 0x33)):
            record[index] ^= second
        hour, minute, second_ = record[13:16]
        year, month, day = struct.unpack_from("<HBB", record, 0x2C)
        now = [(hour + 1) & 0xFF, minute, second_, year, month, day]
        if any(value > limit for value, limit in zip(now, _LATEST_DATE, strict=True)):
            session.warn("Invalid GPS date/time")
            position += _RING_RECORD
            continue
        current, before = [*now[3:], *now[:3]], [*state.ring_time[3:], *state.ring_time[:3]]
        if current < before and is_new:
            break
        if current > before:
            state.ring_time = now
            if session.verbose is not None:
                session.verbose.say("  + [encrypted GPS record]", above=2)
                session.verbose.dump(data, position, _RING_RECORD, position=data_position)
                session.verbose.say("  + [decrypted GPS record]", above=2)
                session.verbose.dump(bytes(record))
            _store_ring_record(session, bytes(record), now)
            newest, is_new = position, True
            state.ring_position = 0
        if state.ring_position and position < state.ring_position:
            position = state.ring_position
        position += _RING_RECORD
    state.ring_position = newest


def _store_ring_record(session: Session, record: bytes, now: list[int]) -> None:
    (latitude,), (longitude,), (speed, track) = (
        struct.unpack_from("<i", record, 0x10),
        struct.unpack_from("<i", record, 0x18),
        struct.unpack_from("<ih", record, 0x20),
    )
    track = track / 100
    start_document(session)
    store(
        session,
        {
            "GPSDateTime": date_text((*now[3:], *now[:3])),
            "GPSLatitude": latitude / 1e7,
            "GPSLongitude": longitude / 1e7,
            "GPSSpeed": speed / 100 * METERS_PER_SECOND,
            "GPSTrack": track + 360 if track < 0 else track,
            "GPSAltitude": struct.unpack_from("<i", record, 0x28)[0] / 1000,
        },
    )
