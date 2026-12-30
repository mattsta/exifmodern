"""Read the GPS records of many dashcams that start with LIGOGPSINFO.

Source: ../exiftool/lib/Image/ExifTool/LigoGPS.pm.
"""

from __future__ import annotations

lazy import json
lazy import re
lazy from dataclasses import replace

lazy from exifmodern.table_engine.directories import Directory
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagTable
lazy from exifmodern.table_engine.timed_metadata import (
    ALL_GPS,
    KNOTS,
    LigoCipher,
    StreamValue,
    degrees,
    documents,
    number,
    store,
)

_RECORD_SIZE = 0x84
_SCALES: dict[float, float] = {1: 1.524855137, 2: 1.456027985, 3: 1.15368}
_FUZZED_SPEED = 1.85407333
_RECORD = re.compile(
    r".{4}(\S+ \S+)\s+([NS?]):(-?)([.\d]+)\s+([EW?]):(-?)([.\d]+)\s+([.\d]+)", re.DOTALL | re.ASCII
)
_CIPHERED = re.compile(
    r"####.{4}([0-_])[0-_]{3}/[0-_]{2}/[0-_]{2} ..([0-_])..([0-_]).([0-_]) ", re.DOTALL
)
_PLAIN = re.compile(rb".{4}\d{4}/\d{2}/\d{2} ", re.DOTALL)
_CIPHER_CHARACTERS = range(0x30, 0x60)


def process_ligo_gps(session: Session, directory: Directory, _table: TagTable) -> bool:
    data = directory.data[: directory.start + directory.length]
    name = directory.name or "LigoGPS"
    # a directory of a tag is in the path already
    if directory.tag_info is not None:
        _read_records(session, data, name, directory.start)
    else:
        read_ligo_gps(session, data, name, directory.start)
    return True


def read_ligo_gps(
    session: Session, data: bytes, name: str, start: int = 0, *, is_exact: bool = False
) -> None:
    """Read records of data that no tag stands for. ``name`` is for the directory."""
    with session.directory(name):
        if session.verbose is not None:
            session.verbose.leave()
        _read_records(session, data, name, start, is_exact=is_exact)


def _read_records(
    session: Session, data: bytes, name: str, start: int, *, is_exact: bool = False
) -> None:
    """Read records whose coordinates are exact, or not quite. Source: sub ProcessLigoGPS."""
    verbose = session.verbose
    if verbose is not None:
        verbose.directory(name)
    position = start + 0x14
    if re.match(rb"\0\0\0[\x01\x14]", data[position - 8 : position - 4]):
        is_exact = True
    with documents(session):
        for at in range(position, len(data) - _RECORD_SIZE + 1, _RECORD_SIZE):
            record = data[at : at + _RECORD_SIZE]
            if not record.startswith(b"####"):
                if _PLAIN.match(record):
                    text = record.rstrip(b"\0").decode("latin-1")
                    _store_record(session, text, is_exact=True, speed_scale=1)
                continue
            text = record.decode("latin-1")
            cipher = session.timed.ligo_cipher
            if (
                cipher is not None
                and cipher.meanings is not None
                and _decipher(session, text, is_exact=is_exact)
            ):
                continue
            decrypted = _decrypted(record)
            if decrypted is None:
                _decipher(session, text, is_exact=is_exact)
            else:
                text = decrypted.decode("latin-1")
                if verbose is not None:
                    number = int.from_bytes(decrypted[:4], "little")
                    verbose.note(f"(Decrypted: {number} {text[4:]})", above=1)
                _store_record(session, text, is_exact=is_exact)


def _decrypted(record: bytes) -> bytes | None:
    """Return a record without its encryption, or None if that is another one.

    The upper bits of a byte tell how to change those after it. Source: sub DecryptLigoGPS.
    """
    size = int.from_bytes(record[4:8], "little")
    if size < 4:
        return None
    data, result, position = record[8 : 8 + min(size, _RECORD_SIZE)], bytearray(), 0
    while position < len(data):
        lead = data[position]
        kind = lead & 0xE0
        position += 1
        # the bits of the first byte that belong to each of the next ones
        match kind:
            case 0xC0 | 0xE0:
                masks: tuple[int | None, ...] = (0x01, 0x02, 0x0C, 0x30)
            case 0x40:
                masks = (None, 0x01, 0x06, 0x18)
            case 0x60:
                masks = (0x03, None, 0x04, 0x18)
            case 0x80:
                masks = (0x03, 0x0C, None, 0x10)
            case 0xA0:
                masks = (0x01, 0x06, 0x18, None)
            case 0x00:
                if position >= len(data):
                    return None
                result.append(data[position] | lead & 0x13)
                position += 1
                continue
            case _:
                return None
        needed = sum(mask is not None for mask in masks)
        if position + needed > len(data):
            return None
        for mask in masks:
            if mask is None:
                result.append(0x20)
                continue
            if mask == 0x30:
                # only these bits are added after the change of case
                result.append(data[position] ^ 0x20 | lead & mask)
            else:
                result.append((data[position] | lead & mask) ^ 0x20)
            position += 1
    return bytes(result)


def _digits_in_order(
    character: str, following: dict[str, list[str]], order: list[str], used: frozenset[str]
) -> bool:
    """Find an order of the ten digits in which each follows the one before it.

    GPS may skip seconds, so there can be several that follow. Source: sub OrderCipherDigits.
    """
    while choices := following.get(character):
        if len(order) >= 10:
            return len(order) == 10 and character == order[0]
        if character in used:
            return False
        order.append(character)
        used |= {character}
        if len(choices) == 1:
            character = choices[0]
            continue
        length = len(order)
        for choice in choices:
            if _digits_in_order(choice, following, order, used):
                return True
            del order[length:]
        return False
    return False


def _find_meanings(session: Session, cipher: LigoCipher, text: str, match: re.Match[str]) -> bool:
    """Work out the characters from the last digit of the seconds, which counts up."""
    millennium, colon, digit = match[1], match[2], match[4]
    last, cipher.last_digit = cipher.last_digit, digit
    if not last or last == digit:
        return False
    followers = cipher.following.setdefault(last, [])
    if digit in followers:
        return False
    followers.append(digit)
    if len(cipher.following) < 10:
        return False
    if len(cipher.following) > 10:
        cipher.following = {}
        return False
    order: list[str] = []
    if not _digits_in_order(last, cipher.following, order, frozenset()):
        return False
    if millennium not in order:
        session.warn("Problem deciphering LIGOGPSINFO")
        return False
    # the first digit of the year is a 2
    two = order.index(millennium)
    cipher.following = {}
    known = {colon: ":"}
    for value in range(10):
        known[order[(value + two + 8) % 10]] = str(value)
    signs = re.search(rf" ([0-_]){re.escape(colon)}(-?).*? ([0-_]){re.escape(colon)}(-?)", text)
    if signs is not None:
        known[signs[1]], known[signs[3]] = "S" if signs[2] else "N", "W" if signs[4] else "E"
        if not signs[2] and not signs[4]:
            quadrant = re.fullmatch(
                r"([NS])([EW])\n?", str(session.option("GPSQuadrant")), re.IGNORECASE
            )
            if quadrant is None:
                session.warn('May need to set API GPSQuadrant option (eg. "NW")')
            else:
                known[signs[1]], known[signs[3]] = quadrant[1].upper(), quadrant[2].upper()
    cipher.meanings = {code: ord(known.get(chr(code), "?")) for code in _CIPHER_CHARACTERS}
    return True


def _decipher(session: Session, text: str, *, is_exact: bool) -> bool:
    """Read a record with other characters, now or once they are known.

    Source: sub DecipherLigoGPS.
    """
    match = _CIPHERED.match(text)
    if match is None or match[2] != match[3]:
        return False
    state = session.timed
    if state.ligo_cipher is None:
        state.ligo_cipher = LigoCipher()
        session.at_end.append(_report_unknown_cipher)
    cipher = state.ligo_cipher
    cipher.waiting.append(text)
    if cipher.meanings is None and not _find_meanings(session, cipher, text, match):
        return True
    assert cipher.meanings is not None
    waiting, cipher.waiting = cipher.waiting, []
    for record in waiting:
        content = record[8:].rstrip("\0").translate(cipher.meanings)
        if session.verbose is not None:
            head = record[4:8].encode("latin-1").hex()
            session.verbose.note(f"(Deciphered: {head} {content})", above=1)
        _store_record(session, record[4:8] + content, is_exact=is_exact)
    return True


def _report_unknown_cipher(session: Session) -> None:
    """Source: sub CleanupCipher."""
    cipher = session.timed.ligo_cipher
    if cipher is not None and cipher.meanings is None:
        session.warn("Not enough GPS points to determine cipher for decoding LIGOGPSINFO")


def _store_record(
    session: Session, text: str, *, is_exact: bool, speed_scale: float | None = None
) -> None:
    """Store a record such as ``....2022/09/19 12:45:24 N:31.285065 W:124.759483 46.93 km/h``.

    Source: sub ParseLigoGPS.
    """
    match = _RECORD.match(text)
    if match is None:
        session.warn("LIGOGPSINFO format error")
        return
    if speed_scale is None:
        speed_scale = KNOTS if is_exact else _FUZZED_SPEED
    session.fields["DOC_NUM"] = session.next_document()
    latitude, longitude = number(match[4]), number(match[7])
    if re.match(r"\d{3}", match[4], re.ASCII):
        latitude, longitude, speed_scale = degrees(latitude), degrees(longitude), 1
    if not is_exact:
        # the dashcam exchanges the parts below ten degrees, and changes them
        wanted = number(str(session.option("LigoGPSScale") or 0)) or session.timed.ligo_scale
        scale = _SCALES.get(wanted, wanted)
        tens = int(latitude / 10) * 10, int(longitude / 10) * 10
        latitude, longitude = (
            tens[0] + (longitude - tens[1]) * scale,
            tens[1] + (latitude - tens[0]) * scale,
        )
    if latitude > 90 or longitude > 180:
        session.warn("LIGOGPSINFO coordinates out of range")
        return
    tags: dict[str, StreamValue | None] = {
        "GPSDateTime": match[1].replace("/", ":"),
        "GPSLatitude": -latitude if match[3] or match[2] == "S" else latitude,
        "GPSLongitude": -longitude if match[6] or match[5] == "W" else longitude,
        "GPSSpeed": number(match[8]) * speed_scale,
    }
    for letter, name in {"A": "GPSTrack", "H": "GPSAltitude", "M": "MagneticVariation"}.items():
        if found := re.search(rf"\b{letter}:(\S+)", text, re.ASCII):
            tags[name] = found[1]
    if found := re.search(r"x:(\S+)\sy:(\S+)\sz:(\S+)", text, re.ASCII):
        tags["Accelerometer"] = " ".join(found.groups())
    group = session.group1
    session.set_group1("LIGO")
    store(session, tags)
    session.set_group1(group)


def process_gku(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: sub ProcessGKU."""
    data = directory.data
    position = int.from_bytes(data[:4], "little")
    if data[position : position + 13] != b"LIGOGPSINFO {":
        return False
    return process_ligo_json(session, replace(directory, data=data[position:]), table)


def process_ligo_json(session: Session, directory: Directory, _table: TagTable) -> bool:
    """Source: sub ProcessLigoJSON."""
    if session.verbose is not None:
        session.verbose.directory("LIGO_JSON", size=len(directory.data))
    group = session.group1
    session.set_group1("LIGO")
    with documents(session):
        for match in re.finditer(rb"LIGOGPSINFO (\{[^\n]*?\})", directory.data):
            try:
                info = json.loads(match[1].decode("latin-1"), parse_float=str, parse_int=str)
            except ValueError:
                continue
            if info.get("status") != "A":
                continue
            session.fields["DOC_NUM"] = session.next_document()
            store(session, _json_tags(info))
            if not session.has_option("ExtractEmbedded"):
                session.warn(ALL_GPS, 3)
                break
    session.set_group1(group)
    return True


def _json_tags(info: dict[str, str]) -> dict[str, StreamValue | None]:
    def date(prefix: str, zone: str) -> str | None:
        names = ("Year", "Month", "Day", "Hour", "Minute", "Second")
        parts = [info.get(prefix + name) for name in names]
        if None in parts:
            return None
        year, month, day, hour, minute, second = (int(number(part or "0")) for part in parts)
        return f"{year:04d}:{month:02d}:{day:02d} {hour:02d}:{minute:02d}:{second:02d}{zone}"

    def coordinate(name: str, direction: str, negative: str) -> StreamValue | None:
        value = info.get(name)
        if value is None:
            return None
        return -number(value) if info.get(direction) == negative else value

    axes = [info.get(f"Gsensor{axis}") for axis in "XYZ"]
    tags: dict[str, StreamValue | None] = {"GPSDateTime": date("", "Z")}
    if info.get("Latitude") not in {None, "", "0"} and info.get("Longitude") not in {None, "", "0"}:
        tags["GPSLatitude"] = coordinate("Latitude", "NS", "S")
        tags["GPSLongitude"] = coordinate("Longitude", "EW", "W")
    if "Speed" in info:
        tags["GPSSpeed"] = number(info["Speed"]) * KNOTS
    if None not in axes:
        tags["Accelerometer"] = " ".join(axis or "" for axis in axes)
    tags["DateTimeOriginal"] = date("M", "")
    if "OLatitude" in info and "OLongitude" in info:
        tags["GPSLatitude2"] = coordinate("OLatitude", "NS", "S")
        tags["GPSLongitude2"] = coordinate("OLongitude", "EW", "W")
    return tags
