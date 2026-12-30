"""Read GPS and other values from the text of subtitles, in the ways that cameras write them.

Source: ../exiftool/lib/Image/ExifTool/QuickTimeStream.pl, subs Process_text and Process_tx3g.
"""

from __future__ import annotations

lazy import re
lazy import struct

lazy from exifmodern.table_engine.directories import Directory, handle_tag
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagTable
lazy from exifmodern.table_engine.timed_metadata import (
    KNOTS,
    METERS_PER_SECOND,
    RMC,
    StreamValue,
    documents,
    full_year,
    joined,
    nmea_degrees,
    number,
    store,
)
lazy from exifmodern.table_engine.values import read_value

_FLAGS = re.ASCII | re.DOTALL
_MAX_UNKNOWN_TEXTS = 100
_SENTENCE = re.compile(r"\$(\w+)([^$\0]*)", _FLAGS)
_RMC_FIELDS = re.compile(
    r",(\d{2})(\d{2})(\d+(?:\.\d*)),A?,(\d*?)(\d{1,2}\.\d+),([NS]),(\d*?)(\d{1,2}\.\d+),([EW]),"
    r"(\d*\.?\d*),(\d*\.?\d*),(\d{2})(\d{2})(\d+)",
    re.ASCII,
)
_GGA_FIELDS = re.compile(
    r",(\d{2})(\d{2})(\d+(?:\.\d*)?),(\d*?)(\d{1,2}\.\d+),([NS]),(\d*?)(\d{1,2}\.\d+),([EW]),"
    r"[1-6]?,(\d+)?,(\.\d+|\d+\.?\d*)?,(-?\d+\.?\d*)?,M?",
    _FLAGS,
)
_G_FIELDS = re.compile(
    r":(\d{4})-(\d{2})-(\d{2}) (\d{2}:\d{2}:\d{2})-([NS])(\d+\.\d+)-([EW])(\d+\.\d+)-S(\d+)",
    re.ASCII,
)
_ROADHAWK = b"-I8XQWRVNZOYPUTA0B1C2SJ9K.L,M$D3E4F5G6H7"
_XOR = bytes(byte ^ 0xAA for byte in range(256))

type _Tags = dict[str, StreamValue | None]


def process_text(session: Session, directory: Directory, _table: TagTable) -> bool:
    if session.verbose is not None:
        session.verbose.directory(directory.name, size=len(directory.data))
    read_text(session, directory.data)
    return True


def _store_sorted(session: Session, tags: _Tags) -> None:
    """Source: sub HandleTextTags."""
    if tags.get("GPSDateTime"):
        tags.pop("GPSTimeStamp", None)
    store(session, dict(sorted(tags.items())))
    session.timed.unknown_texts = 0
    tags.clear()


def _start_time(session: Session, moment: str, tags: _Tags) -> None:
    """Put a sentence with another time in a document of its own. Source: sub HandleNewTime."""
    state = session.timed
    if state.last_time == moment:
        session.fields["DOC_NUM"] = state.last_document
    elif state.last_time and tags:
        _store_sorted(session, tags)
        session.set_document(int(session.text("DOC_NUM") or 0) + 1)
    state.last_time, state.last_document = moment, session.text("DOC_NUM")


def read_text(session: Session, data: bytes, *, is_stored: bool = False) -> None:
    """Find values in a text. ``is_stored`` tells that there is a tag with all of it already.

    Source: sub Process_text.
    """
    state = session.timed
    if state.unknown_texts > _MAX_UNKNOWN_TEXTS:
        return
    text = data.decode("latin-1")
    tags, is_known = _sentences(session, text, is_stored=is_stored)
    if tags or is_known:
        if "Accelerometer" not in tags:
            tags |= _nextbase_acceleration(data)
        if tags.get("GPSTimeStamp") and not tags.get("GPSDateTime") and state.last_date:
            tags["GPSDateTime"] = f"{state.last_date} {tags['GPSTimeStamp']}Z"
        _store_sorted(session, tags)
        return
    tags = _ciphered(data) or _drone_values(session, text) or _mini_0806_values(text)
    if not tags:
        text = _roadhawk_text(data, tags) or text
        tags |= _thinkware_values(text)
    if tags:
        _store_sorted(session, tags)
    else:
        state.unknown_texts += 1


def _sentences(session: Session, text: str, *, is_stored: bool) -> tuple[_Tags, bool]:
    """Return the values of sentences like those of NMEA, and whether there is one."""
    tags: _Tags = {}
    is_known = False
    for match in _SENTENCE.finditer(text):
        name, content = match.groups()
        if re.fullmatch(r"[A-Z]{2}RMC", name):
            if fields := _RMC_FIELDS.match(content):
                _add_rmc(session, tags, fields)
                continue
            if re.match(r",\d+\.?\d*,V,", content, re.ASCII):
                # there may be any number of these without a position
                session.timed.unknown_texts = 0
            if is_stored:
                continue
        elif re.fullmatch(r"[A-Z]{2}GGA", name) and (fields := _GGA_FIELDS.match(content)):
            moment = f"{fields[1]}:{fields[2]}:{fields[3]}"
            _start_time(session, moment, tags)
            tags |= {
                "GPSTimeStamp": moment,
                "GPSLatitude": nmea_degrees(fields[4], fields[5], fields[6]),
                "GPSLongitude": nmea_degrees(fields[7], fields[8], fields[9]),
            }
            for key, value in zip(
                ("GPSSatellites", "GPSDOP", "GPSAltitude"), fields.groups()[9:], strict=True
            ):
                if value is not None:
                    tags[key] = value
            continue
        elif name == "G" and (fields := _G_FIELDS.search(content)):
            latitude, longitude = number(fields[6]), number(fields[8])
            tags |= {
                "GPSDateTime": f"{fields[1]}:{fields[2]}:{fields[3]} {fields[4]}",
                "GPSLatitude": -latitude if fields[5] == "S" else latitude,
                "GPSLongitude": -longitude if fields[7] == "W" else longitude,
                "GPSSpeed": fields[9],
            }
            continue
        elif name == "GS" and (
            fields := re.search(r":([-+]?\d+),([-+]?\d+),([-+]?\d+)", content, re.ASCII)
        ):
            first, second, third = (int(value) for value in fields.groups())
            axes = (second + 2432) / 1000, (third + 361) / 1000, (first - 3708) / 1000
            tags["Accelerometer"] = joined(axes)
            continue
        elif name == "BEGINGSENSOR" and (
            fields := re.match(r":" + r":".join([r"([-+]\d+\.\d+)"] * 3), content, re.ASCII)
        ):
            tags["Accelerometer"] = " ".join(fields.groups())
            continue
        elif name == "TIME" and (fields := re.match(r":(\d+)", content, re.ASCII)):
            tags["TimeCode"] = int(fields[1]) / (number(session.text("MediaTS")) or 1)
            continue
        elif name == "BEGIN":
            is_known = True
            if content:
                tags["Text"] = content
            continue
        elif name == "END" or is_stored:
            continue
        tags["Text"] = f"{tags.get('Text') or ''}${name}{content}"
    return tags, is_known


def _add_rmc(session: Session, tags: _Tags, fields: re.Match[str]) -> None:
    moment = f"{fields[1]}:{fields[2]}:{fields[3]}"
    _start_time(session, moment, tags)
    date = f"{full_year(fields[14]):04d}:{fields[13]}:{fields[12]}"
    session.timed.last_date = date
    tags |= {
        "GPSDateTime": f"{date} {moment}Z",
        "GPSLatitude": nmea_degrees(fields[4], fields[5], fields[6]),
        "GPSLongitude": nmea_degrees(fields[7], fields[8], fields[9]),
    }
    if fields[10]:
        tags["GPSSpeed"] = number(fields[10]) * KNOTS
    if fields[11]:
        tags["GPSTrack"] = fields[11]


def _nextbase_acceleration(data: bytes) -> _Tags:
    match = re.match(rb"\0{4}(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})\0\0.{2}", data, re.DOTALL)
    if match is None:
        return {}
    year, month, day, hour, minute, second = (part.decode() for part in match.groups())
    tags: _Tags = {"DateTimeStamp": f"{year}:{month}:{day} {hour}:{minute}:{second}"}
    count = int.from_bytes(data[20:22], "little")
    if count and count * 12 + 22 < len(data):
        tags["AccelerometerData"] = joined(struct.unpack_from(f"<{count * 6}h", data, 22))
    return tags


def _ciphered(data: bytes) -> _Tags:
    """Read the records of BlueSkySea and Ambarella, whose bytes are all changed."""
    if len(data) < 282 or not re.match(rb"\0\0(..\xaa\xaa|\xf2\xe1\xf0\xee)", data, re.DOTALL):
        return {}
    plain = data.translate(_XOR).decode("latin-1")
    date = re.fullmatch(r"(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})", plain[8:22], re.ASCII)
    if date is None:
        return {}
    tags: _Tags = {"GPSDateTime": "{}:{}:{} {}:{}:{}".format(*date.groups())}
    for name, start, end, pattern in (
        ("GPSLatitude", 38, 47, r"([NS])(\d{2})(\d+)"),
        ("GPSLongitude", 47, 57, r"([EW])(\d{3})(\d+)"),
    ):
        if match := re.fullmatch(pattern, plain[start:end], re.ASCII):
            value = int(match[2]) + int(match[3]) / 600000
            tags[name] = -value if match[1] in {"S", "W"} else value
    if re.fullmatch(r"[-+]\d+", plain[0x39:0x3E], re.ASCII):
        tags["GPSAltitude"] = int(plain[0x39:0x3E])
    if re.fullmatch(r"\d+", plain[0x3E:0x41], re.ASCII):
        tags["GPSSpeed"] = int(plain[0x3E:0x41])
    axes = r"([-+]\d{3})([-+]\d{3})([-+]\d{3})"
    if data[4:6] == b"\xaa\xaa":
        if match := re.fullmatch(axes, plain[0xAD:0xB9], re.ASCII):
            tags["Accelerometer"] = " ".join(match.groups())
            values = plain[0xBA : 0xBA + 96].encode("latin-1")
            shown, _rational = read_value(values, 0, "float", None, len(values), "II")
            tags["AccelerometerData"] = shown
        return tags
    found: list[str] = []
    position = 0
    readings, pattern_ = plain[0x41 : 0x41 + 195], re.compile(axes, re.ASCII)
    while match := pattern_.match(readings, position):
        found += match.groups()
        position = match.end()
    if found:
        tags["Accelerometer"] = " ".join(found)
    return tags


def _drone_values(session: Session, text: str) -> _Tags:
    """Read text such as ``F/3.5, SS 1000, ISO 100, EV 0, GPS (8.6499, 53.1665, 18)``."""
    position = re.search(r"GPS \(([-+]?\d*\.\d+),\s*([-+]?\d*\.\d+)", text, re.ASCII)
    if position is None:
        return {}
    session.timed.is_dated_at_end = True

    def find(pattern: str) -> str | None:
        match = re.search(pattern, text, re.ASCII)
        return None if match is None else match[1]

    def scaled(value: str | None) -> float | None:
        return None if value is None else number(value) * METERS_PER_SECOND

    exposure = find(r"\bSS\s+(\d+\.?\d*)")
    compensation = re.search(r"\bEV\s+([-+]?\d+\.?\d*)(?:/(\d+))?", text, re.ASCII)
    steps = None
    if compensation is not None:
        steps = number(compensation[1]) / (number(compensation[2] or "") or 1)
    tags: _Tags = {
        "GPSLatitude": position[2],
        "GPSLongitude": position[1],
        "GPSAltitude": find(r",\s*H\s+([-+]?\d+\.?\d*)m"),
        "GPSSpeed": scaled(find(r",\s*H.S\s+([-+]?\d+\.?\d*)")),
        "Distance": scaled(find(r",\s*D\s+(\d+\.?\d*)m")),
        "VerticalSpeed": find(r",\s*V.S\s+([-+]?\d+\.?\d*)"),
        "FNumber": find(r"\bF/(\d+\.?\d*)"),
        "ExposureTime": 1 / number(exposure) if exposure and number(exposure) else None,
        "ExposureCompensation": steps,
        "ISO": find(r"\bISO\s+(\d+\.?\d*)"),
    }
    return {name: value for name, value in tags.items() if value is not None}


def _mini_0806_values(text: str) -> _Tags:
    """Read text such as ``A,270519,201555.000,3356.8925,N,08420.2071,W,000.0,331.0M,...``."""
    date = re.match(r"A,(\d{2})(\d{2})(\d{2}),(\d{2})(\d{2})(\d{2}(?:\.\d+)?)", text, re.ASCII)
    if date is None:
        return {}
    day, month, year, *clock = date.groups()
    tags: _Tags = {"GPSDateTime": f"20{year}:{month}:{day} {':'.join(clock)}Z"}
    if match := re.match(r"A,.*?,.*?,(\d{2})(\d+\.\d+),([NS])", text, re.ASCII):
        tags["GPSLatitude"] = nmea_degrees(match[1], match[2], match[3])
    if match := re.match(r"A,.*?,.*?,.*?,.*?,(\d{3})(\d+\.\d+),([EW])", text, re.ASCII):
        tags["GPSLongitude"] = nmea_degrees(match[1], match[2], match[3])
    fields = text.split(",")
    if len(fields) > 8 and fields[8].endswith("M"):
        tags["GPSAltitude"] = fields[8][:-1]
    if len(fields) > 7 and re.fullmatch(r"\d+\.\d+", fields[7], re.ASCII):
        tags["GPSSpeed"] = fields[7]
    if len(fields) > 11 and (match := re.fullmatch(r"(.*);\s*", fields[11], _FLAGS)):
        tags["Accelerometer"] = f"{fields[9]} {fields[10]} {match[1]}"
    return tags


def _roadhawk_text(data: bytes, tags: _Tags) -> str:
    """Return the text of a Roadhawk dashcam, which uses other characters, or nothing."""
    if re.search(rb"\*[0-9A-F]{2}~\n?\Z", data) is None:
        return ""
    last = len(_ROADHAWK) + 43
    text = bytes(_ROADHAWK[byte - 43] if 43 <= byte < last else byte for byte in data[:-4]).decode(
        "latin-1"
    )
    match = re.search(r"X(.*?)Y(.*?)Z(.*?)G(.*?)\$", text)
    if match is None:
        return ""
    tags["Accelerometer"] = " ".join(match.groups())
    return text


def _thinkware_values(text: str) -> _Tags:
    tags: _Tags = {}
    if (match := RMC.search(text)) and (
        int(match[12]) <= 31 and int(match[13]) <= 12 and int(match[14]) <= 99
    ):
        date = f"{full_year(match[14]):04d}:{match[13]}:{match[12]}"
        second = int(number(match[3]))
        tags |= {
            "GPSDateTime": f"{date} {match[1]}:{match[2]}:{second:02d}Z",
            "GPSLatitude": nmea_degrees(match[4], match[5], match[6]),
            "GPSLongitude": nmea_degrees(match[7], match[8], match[9]),
        }
        if match[10]:
            tags["GPSSpeed"] = number(match[10]) * KNOTS
        if match[11]:
            tags["GPSTrack"] = match[11]
    if match := re.search(r"\bgsensori,(.*?)(;|\n?\Z)", text, re.ASCII):
        tags["GSensor"] = match[1]
    if match := re.search(r"\bCAR,(.*?)(;|\n?\Z)", text, re.ASCII):
        tags["Car"] = match[1]
    return tags


def process_nbmt(session: Session, directory: Directory, _table: TagTable) -> bool:
    """Read the text of Nextbase cameras. Source: sub Process_nbmt."""
    if not session.has_option("ExtractEmbedded"):
        session.warn("Use the ExtractEmbedded option to extract timed GPSData", 3)
        return True
    group = session.group1
    with documents(session):
        session.fields["DOC_NUM"] = str(session.document_count + 1)
        session.timed.unknown_texts = 0
        session.set_group1("Nextbase")
        if session.verbose is not None:
            session.verbose.directory(directory.name, size=len(directory.data))
        read_text(session, directory.data, is_stored=True)
        session.set_group1(group)
        session.timed.unknown_texts = 0
    return True


# --- text with names --------------------------------------------------------------------------

_DEGREE = r"(-?[\d.]+)\xc2\xb0"


def process_tx3g(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read text like that of Yuneec and Autel drones. Source: sub Process_tx3g."""
    data = directory.data
    if len(data) < 2:
        return False
    if session.verbose is not None:
        session.verbose.directory("tx3g", size=len(data) - 2)
    text = data[2:].decode("latin-1")
    handle_tag(session, table, "Text", text)
    if text.startswith("HOME("):
        for line in text.split("\n"):
            _read_autel_line(session, table, line)
    elif match := re.fullmatch(
        r"\w{3} (\d{4})-(\d{2})-(\d{2}) (\d{2}:\d{2}:\d{2}) ?([-+])(\d{2}):?(\d{2})\n?",
        text,
        re.ASCII,
    ):
        year, month, day, clock, sign, hours, minutes = match.groups()
        date = f"{year}:{month}:{day} {clock}{sign}{hours}:{minutes}"
        handle_tag(session, table, "DateTime", date)
    else:
        for match in re.finditer(r"(\w+):([^:]*[^:\s])(\s|\Z)", text, re.ASCII):
            handle_tag(session, table, match[1], match[2])
    return True


def _read_autel_line(session: Session, table: TagTable, line: str) -> None:
    coordinates = r"\(([EW]):\s*(\d+\.\d+),\s*([NS]):\s*(\d+\.\d+)"
    tags: _Tags = {}
    if match := re.match(rf"HOME{coordinates}\)\s*(.*)", line, re.ASCII):
        tags["GPSDateTime"] = match[5].replace("-", ":")
        names = "HomeLat", "HomeLon"
    elif match := re.match(rf"GPS{coordinates},\s*(.*)m", line, re.ASCII):
        names = "Lat", "Lon"
    elif match := re.match(rf"F\.PRY\s*\({_DEGREE},\s*{_DEGREE},\s*{_DEGREE}", line, re.ASCII):
        tags = dict(zip(("Yaw", "Pitch", "Roll"), match.groups(), strict=True))
        if match := re.search(rf"G\.PRY\s*\({_DEGREE},\s*{_DEGREE},\s*{_DEGREE}", line, re.ASCII):
            tags |= dict(zip(("GimYaw", "GimPitch", "GimRoll"), match.groups(), strict=True))
        store(session, tags, table)
        return
    else:
        for match in re.finditer(r"([-\w]+):([^:]*[^:\s])(\s|\Z)", line, re.ASCII):
            handle_tag(session, table, match[1], match[2])
        return
    tags[names[0]] = f"-{match[4]}" if match[3] == "S" else match[4]
    tags[names[1]] = f"-{match[2]}" if match[1] == "W" else match[2]
    if names[0] == "Lat":
        tags["Alt"] = match[5]
    store(session, tags, table)
