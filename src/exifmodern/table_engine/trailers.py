"""Read what programs add after the end of an image.

Source: ../exiftool/lib/Image/ExifTool.pm, subs IdentifyTrailer and ProcessTrailers, and the
modules named after the trailers.
"""

from __future__ import annotations

lazy import json
lazy import re
lazy import struct
lazy from collections.abc import Callable

lazy from exifmodern.json_types import JsonValue
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ScalarReferenceValue,
    VmScalar,
    VmValue,
)
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import to_integer
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.canon_files import read_vrd
lazy from exifmodern.table_engine.directories import (
    Directory,
    handle_tag,
    process_directory,
    read_directory,
)
lazy from exifmodern.table_engine.insta360 import read_insta360
lazy from exifmodern.table_engine.mie import read_mie
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagTable, new_tag_info, tag_name, tag_table
lazy from exifmodern.table_engine.values import ByteOrder, FileData, get_integer

_PREFIX = "Image::ExifTool::"
_FLAGS = re.DOTALL
_FOOTERS = (
    ("AFCP", re.compile(rb"AXS[!*].{8}$", _FLAGS)),
    ("FotoStation", re.compile(rb"\xa1\xb2\xc3\xd4$")),
    ("PhotoMechanic", re.compile(rb"cbipcbbl$")),
    ("CanonVRD", re.compile(rb"^CANON OPTIONAL DATA\0")),
    (
        "MIE",
        re.compile(rb"~\0\x04\0zmie~\0\0(\x06.{4}[\x10\x18]\x04|\x0a.{8}[\x10\x18]\x08)$", _FLAGS),
    ),
    ("Samsung", re.compile(rb"\0\0(QDIOBS|SEFT)$")),
    ("Insta360", re.compile(rb"8db42d694ccc418790edff439fe026bf$")),
    ("NikonApp", re.compile(rb"\0{6}/NIKON APP$")),
    ("Vivo", re.compile(rb"\xff{4}\x1b\*9HWfu\x84\x93\xa2\xb1$")),
    ("OnePlus", re.compile(rb"jxrs...\0$", _FLAGS)),
)
_HIDDEN_DATA_START = b"\x55\x26\x11\x05\0"
_MAX_TRAILERS = 50
_MAX_VIVO = 10_000_000


def read_trailers(session: Session, *, is_inside_image: bool = False) -> int | None:
    """Read all trailers, from the end of the file backwards.

    Some can only be found from where the image ends, which is the field TrailerStart. If one of
    them comes while ``is_inside_image``, this returns its end, to go on with it later.
    """
    assert session.file is not None
    waiting, _first = _read_before(session, len(session.file), is_inside_image=is_inside_image)
    return waiting


def read_other_trailers(session: Session, end: int) -> int:
    """Read the trailers before ``end`` after the image. Return where the first starts."""
    return _read_before(session, end, is_inside_image=False)[1]


def _read_before(
    session: Session, end: int | None, *, is_inside_image: bool
) -> tuple[int | None, int]:
    """Return the end of the trailer that has to wait, and where the first of the others is."""
    file = session.file
    assert file is not None
    first = len(file) if end is None else end
    for _trailer in range(_MAX_TRAILERS):
        name = "" if end is None else trailer_name(file, end)
        reader = _READERS.get(name)
        if end is None or reader is None:
            break
        if is_inside_image and _depends_on_image(name, file, end):
            return end, first
        session.path += ["Trailer", name]
        order = session.byte_order
        start = reader(session, file, end)
        session.byte_order = order
        del session.path[-2:]
        if start is None:
            end = None
            break
        first = start
        if start <= _image_end(session) or start >= end:
            return None, first
        end = start
    if end is None or not session.text("ProcessGoogleTrailer"):
        return None, first
    if not _has_google_items(session):
        del session.fields["ProcessGoogleTrailer"]
        return None, first
    if is_inside_image:
        return end, first
    del session.fields["ProcessGoogleTrailer"]
    session.path += ["Trailer", "Google"]
    first -= _read_google(session, file)
    del session.path[-2:]
    return None, first


def _depends_on_image(name: str, file: FileData, end: int) -> bool:
    return name in {"OnePlus", "Vivo"} or (name == "AFCP" and _afcp_start(file, end) is None)


def _image_end(session: Session) -> int:
    """Return where the trailers begin, or 0 if that is not known."""
    return int(session.text("TrailerStart") or 0)


def show_unknown_trailer(session: Session, file: FileData, start: int, end: int) -> None:
    """Tell about images after the end of a file, and what is between them.

    Source: Writer.pl, sub DumpUnknownTrailer.
    """
    images: dict[int, tuple[str, int]] = {}
    keys = [("PreviewImage", "PreviewImageStart", "PreviewImageLength")]
    number = 1
    while f"MPImageStart ({number})" in session.tags:
        keys.append((f"MPImage{number}", f"MPImageStart ({number})", f"MPImageLength ({number})"))
        number += 1
    keys.append((f"MPImage{number}", "MPImageStart", "MPImageLength"))
    hidden, length = (_number_of(session, f"HiddenData{part}") for part in ("Offset", "Length"))
    if hidden and length:
        place = find_hidden_data(session, file, hidden, length)
        if place is not None:
            images[place] = "HiddenData", length
    for name, start_key, length_key in keys:
        position, length = (_number_of(session, key) for key in (start_key, length_key))
        if position and length and position + length > start:
            images[position] = name, length
    images[end] = "", 0
    for position, (name, length) in sorted(images.items()):
        if start < position:
            session.show_trailer("Unknown", start, file, position - start)
        if not length:
            break
        if session.page is None:
            session.show_trailer(name, position, file, length)
        start = position + length


def find_hidden_data(session: Session, file: FileData, start: int, size: int) -> int | None:
    """Return where the data of some Sony cameras are, if there are any.

    Source: Sony.pm, sub ReadHiddenData.
    """
    data = file[start : start + size]
    if len(data) == size and data.startswith(_HIDDEN_DATA_START):
        return start
    trailer = _image_end(session)
    found = file[trailer : trailer + 4096].find(_HIDDEN_DATA_START) if trailer else -1
    start = trailer + found
    if found < 0 or len(file[start : start + size]) != size:
        session.warn("Error reading HiddenData", 1)
        return None
    session.warn_if_validating("Fixed incorrect HiddenDataOffset", 1)
    return start


def _number_of(session: Session, key: str) -> int:
    tag = session.tags.get(key)
    return to_integer(perl_string(tag.raw)) if tag is not None else 0


def trailer_name(file: FileData, end: int) -> str:
    """Return the kind of trailer that ends at ``end``, or an empty string."""
    footer = file[max(0, end - 64) : end]
    return next((name for name, pattern in _FOOTERS if pattern.search(footer)), "")


def trailer_start(session: Session, file: FileData, name: str, end: int) -> int | None:
    """Return where a trailer begins, or ``None`` if only its end can be found."""
    return _READERS[name](session, file, end)


def _read_photo_mechanic(session: Session, file: FileData, end: int) -> int | None:
    size = int.from_bytes(file[end - 12 : end - 8])
    start = end - 12 - size
    if start < 0:
        session.warn("Bad PhotoMechanic trailer")
        return None
    directory = Directory(
        data=file[start : end - 12], length=size, data_position=start, parent="PhotoMechanic"
    )
    session.show_trailer("PhotoMechanic", start, file, end - start)
    process_directory(session, directory, tag_table(f"{_PREFIX}PhotoMechanic::Main"))
    return start


def _read_foto_station(session: Session, file: FileData, end: int) -> int | None:
    """Source: FotoStation.pm, sub ProcessFotoStation."""
    table = tag_table(f"{_PREFIX}FotoStation::Main")
    session.byte_order = "MM"
    found = False
    while end >= 10:
        tag, size, signature = struct.unpack(">HII", file[end - 10 : end])
        if signature != 0xA1B2C3D4 or size < 10 or size > end:
            break
        start = end - size
        data = file[start : end - 10]
        session.show_trailer(f"FotoStation_{tag}", start, file, size)
        handle_tag(
            session,
            table,
            str(tag),
            data.decode("latin-1"),
            data=data,
            size=len(data),
            data_position=start,
        )
        end, found = start, True
    return end if found else None


def _afcp_order(footer: bytes) -> ByteOrder:
    return "MM" if footer.startswith(b"AXS!") else "II"


def _afcp_start(file: FileData, end: int) -> int | None:
    """Return where the trailer begins, if its footer has the right place."""
    footer = file[end - 12 : end]
    start = get_integer(footer, 4, 4, _afcp_order(footer))
    return start if file[start : start + 12].startswith(footer[:4]) else None


def _read_afcp(session: Session, file: FileData, end: int) -> int | None:
    """Source: AFCP.pm, sub ProcessAFCP."""
    footer = file[end - 12 : end]
    order = _afcp_order(footer)
    declared = get_integer(footer, 4, 4, order)
    start = _afcp_start(file, end)
    if start is None:
        window = _image_end(session) or max(0, end - 0x1000000)
        # the footer itself, if there is no header
        found = file[window:end].find(footer[:4])
        if found < 0:
            return None
        start = window + found
    session.byte_order = order
    count = get_integer(file[start : start + 12], 6, 2, order)
    entries = file[start + 12 : start + 12 + 12 * count]
    session.show_trailer("AFCP", start, file, end - start)
    if len(entries) < 12 * count:
        problem = "Error reading AFCP directory"
        if session.has_option("IgnoreMinorErrors"):
            session.warn(problem)
        else:
            session.add_extra_tag("Error", f"[minor] {problem}")
        return start
    if session.verbose is not None:
        session.verbose.say("  AFCP Directory:", above=2)
        session.verbose.dump(file[start : start + 12 + 12 * count], position=start, width=12)
    if start != declared:
        session.warn(f"Adjusted AFCP offsets by {start - declared}", 1)
    table = tag_table(f"{_PREFIX}AFCP::Main")
    for index in range(count):
        tag = entries[index * 12 : index * 12 + 4].decode("latin-1")
        size = get_integer(entries, index * 12 + 4, 4, order)
        offset = get_integer(entries, index * 12 + 8, 4, order) + start - declared
        data = file[offset : offset + size] if offset >= 0 else b""
        if len(data) != size:
            session.warn("Bad AFCP directory")
            break
        handle_tag(
            session,
            table,
            tag,
            data.decode("latin-1"),
            data=data,
            size=size,
            index=index,
            data_position=offset,
        )
        session.byte_order = order
    return start


def mie_trailer_start(file: FileData, end: int) -> int | None:
    """Return where the first of the MIE documents before ``end`` begins."""
    start: int | None = None
    position = end
    while position > 12:
        footer = file[max(0, position - 14) : position]
        if match := re.search(rb"~\0\0\x06(.{4})([\x10\x18])\x04$", footer, _FLAGS):
            size = 4
        elif match := re.search(rb"~\0\0\x0a(.{8})([\x10\x18])\x08$", footer, _FLAGS):
            size = 8
        else:
            break
        order: ByteOrder = "MM" if match[2] == b"\x10" else "II"
        length = get_integer(match[1], 0, size, order)
        # what tells of a long size is longer itself
        if length < size + 6 or length < 12 or length > position:
            break
        position -= length
        start = position
    return start


def _read_mie_trailer(session: Session, file: FileData, end: int) -> int | None:
    start = mie_trailer_start(file, end)
    if start is not None:
        session.show_trailer("MIE", start, file, end - start)
        if not read_mie(session, file, start, end):
            return None
    return start


def _read_vivo(session: Session, file: FileData, end: int) -> int | None:
    window = _image_end(session)
    if not window or end - window >= _MAX_VIVO:
        return None
    data = file[window:end]
    match = re.search(rb'streamdata|vivo\{"', data)
    if match is None:
        return None
    start = match.start()
    session.show_trailer("Vivo", window + start, file, end - window - start)
    table = tag_table(f"{_PREFIX}Trailer::Vivo")
    rest = data[start:]
    if rest.startswith(b"streamdata\xff\xd8\xff"):
        if image := re.search(rb"\xff\xd9stream(info|coun)", rest):
            text = rest[10 : image.end() - 10].decode("latin-1")
            handle_tag(session, table, "HDRImage", text)
    if information := re.search(rb'vivo(\{".*?\})\0', rest, _FLAGS):
        handle_tag(session, table, "JSONInfo", information[1].decode("latin-1"))
    return window + start


def process_samsung_box(session: Session, directory: Directory, _table: TagTable) -> bool:
    """Read an atom that has what is after the image in other files. Source: sub ProcessSamsung."""
    if session.verbose is not None:
        session.verbose.directory("SamsungTrailer")
    data = directory.data
    if not data.endswith((b"QDIOBS", b"\0\0SEFT")):
        return False
    return _read_samsung(session, data, len(data), is_box=True) is not None


def _read_samsung(
    session: Session, file: FileData, end: int, *, is_box: bool = False
) -> int | None:
    """Source: Samsung.pm, sub ProcessSamsung."""
    table = tag_table(f"{_PREFIX}Samsung::Trailer")
    session.byte_order = "II"
    block_end = end - 2 if file[end - 6 : end] == b"QDIOBS" else end
    while block_end >= 8:
        size, kind = struct.unpack("<I4s", file[block_end - 8 : block_end])
        if not re.fullmatch(rb"\w+", kind) or not 4 <= size < 0x10000 or size + 8 >= block_end:
            break
        position: int = block_end - 8 - size
        block = file[position : block_end - 8]
        block_end = position
        if kind != b"SEFT":
            continue
        if not block.startswith(b"SEFH") or size < 12:
            other = block.find(b"\0\0SEFT")
            if other < 0:
                break
            session.warn("Trailer likely corrupted by Samsung Gallery")
            block_end += other + 6
            continue
        count = get_integer(block, 8, 4, "II")
        if 12 + 12 * count > size:
            break
        entries: list[tuple[int, int, int]] = [
            struct.unpack_from("<2xHII", block, 12 + 12 * n) for n in range(count)
        ]
        first = min([position, *(position - offset for _number, offset, _length in entries)])
        if not is_box:
            session.show_trailer("Samsung", first, file, end - first)
            if session.page is not None:
                return first
        for number, offset, length in entries:
            if offset > position or not 8 <= length <= offset:
                session.warn("Error processing Samsung trailer", 1)
                return None
            start = position - offset
            data = file[start : start + length]
            if not _read_samsung_block(session, table, f"0x{number:04x}", data, start):
                break
        return first
    session.warn("Error processing Samsung trailer", 1)
    return None


def _read_samsung_block(
    session: Session, table: TagTable, tag: str, data: bytes, position: int
) -> bool:
    name_size = get_integer(data, 4, 4, "II")
    if name_size + 8 > len(data):
        return False
    start = 8 + name_size
    known = bool(table.tags(tag))
    if not known and not session.shows_unknown:
        return True
    session.fields["SamsungTagName"] = data[8:start].decode("latin-1")
    parts = ((f"{tag}-name", 8, name_size, "Name"), (tag, start, len(data) - start, ""))
    for tag_id, begin, size, suffix in parts:
        info = None
        if not table.tags(tag_id):
            if not session.shows_unknown:
                continue
            info = new_tag_info(table, tag_id, f"SamsungTrailer_{tag}{suffix}")
            info.properties["Unknown"] = "1"
            info.properties["Description"] = f"Samsung Trailer {tag} {suffix}".rstrip()
            if not suffix:
                info.properties["Binary"] = "1"
        handle_tag(
            session,
            table,
            tag_id,
            data=data,
            start=begin,
            size=size,
            data_position=position,
            info=info,
        )
    session.fields.pop("SamsungTagName", None)
    return True


def _read_nikon_app(session: Session, file: FileData, end: int) -> int | None:
    size = int.from_bytes(file[end - 20 : end - 16])
    if size > end:
        session.warn("Bad NikonApp trailer size")
        return None
    start = end - size
    data = file[start:end]
    session.show_trailer("NikonApp", start, file, size)
    if size < 0x40 or b"NIKON APP\0" not in data[:0x40]:
        session.warn("Error reading NikonApp trailer")
        return None
    group0, session.group0 = session.group0, "NikonApp"
    position = 0x40
    while position + 8 <= len(data):
        kind, length = struct.unpack_from(">II", data, position)
        position += 8
        if kind == 0 and length == 0:
            break
        if length & 0x80000000:
            session.warn("Invalid NikonApp record length")
            break
        if position + length > len(data):
            session.warn("Truncated NikonApp record")
            break
        if kind != 1:
            session.warn(f"Unknown NikonApp record {kind}")
            break
        packet = Directory(data=data[position : position + length], length=length)
        read_directory(session, packet, tag_table(f"{_PREFIX}XMP::Main"))
        position += length
    session.group0 = group0
    return start


def _read_insta360(session: Session, file: FileData, end: int) -> int | None:
    length = read_insta360(session, file, end)
    return end - length if length else None


def _read_one_plus(session: Session, file: FileData, end: int) -> int | None:
    """Source: Trailer.pm, sub ProcessOnePlus."""
    if not _image_end(session):
        return None
    size = int.from_bytes(file[end - 4 : end], "little")
    table = tag_table(f"{_PREFIX}Trailer::OnePlus")
    if not 8 < size < end - _image_end(session):
        return None
    text = file[end - size : end - 8].rstrip(b"\0")
    try:
        found: JsonValue = json.loads(text)
    except ValueError, RecursionError:
        found = None
    if not isinstance(found, list):
        handle_tag(session, table, "JSONInfo", text.decode("latin-1"))
        session.warn("Error parsing OnePlus JSON information")
        return None
    parts = [
        (str(part.get("name") or ""), _number(part.get("offset")), _number(part.get("length")))
        for part in found
        if isinstance(part, dict)
    ]
    start = end - size - max((offset for _name, offset, _length in parts), default=0)
    session.show_trailer("OnePlus", start, file, end - start)
    handle_tag(session, table, "JSONInfo", text.decode("latin-1"))
    for name, offset, length in parts:
        begin = end - size - offset
        data = file[begin : begin + length] if begin >= 0 else b""
        if name and offset and length > 0 and len(data) == length:
            handle_tag(session, table, name, data.decode("latin-1"), data=data, data_position=begin)
    return start


def _number(value: JsonValue) -> int:
    """Return a number that JSON may have as a text."""
    return to_integer(value) if isinstance(value, (str, int, float)) else 0


# --- Google ---------------------------------------------------------------------------------

_GOOGLE_TYPES = {
    "image/jpeg": re.compile(rb"\xff\xd8\xff[\xdb\xe0\xe1]"),
    "video/mp4": re.compile(rb"\0\0\0.ftyp(mp42|isom)", _FLAGS),
}


def _items(session: Session, name: str) -> list[VmScalar]:
    tag = session.tags.get(name)
    if tag is None:
        return []
    return [*tag.raw] if isinstance(tag.raw, list) else [_text(tag.raw)]


def _text(value: VmValue) -> VmScalar:
    return perl_string(value) if isinstance(value, (str, int, float)) else None


def _google_items(session: Session) -> tuple[str, str, list[VmScalar], list[VmScalar]] | None:
    """Return the names and types of images, with the parts of the tags that have them."""
    for prefix, name in (("DirectoryItem", "Semantic"), ("ContainerDirectoryItem", "DataURI")):
        names, types = _items(session, prefix + name), _items(session, f"{prefix}Mime")
        if len(names) > 1 and len(types) > 1:
            return prefix, name, names, types
    return None


def _has_google_items(session: Session) -> bool:
    return _google_items(session) is not None


def _read_google(session: Session, file: FileData) -> int:
    """Read the images and videos that the XMP lists, and return the size of all.

    Source: Trailer.pm, sub ProcessGoogle.
    """
    items, start = _google_items(session), _image_end(session)
    if items is None or not start:
        return 0
    prefix, name, names, types = items
    lengths = _items(session, f"{prefix}Length")
    pads = _items(session, "DirectoryItemPadding") if name == "Semantic" else []
    # the one of the main image may be missing
    lengths = [0] * (len(types) - len(lengths)) + lengths
    position, index, end = start, 1, len(file)
    table = tag_table(f"{_PREFIX}Trailer::Google")
    while index < len(types):
        label = perl_string(names[index]) if index < len(names) else ""
        kind, length = perl_string(types[index]), to_integer(perl_string(lengths[index]))
        if end - position < 16 or (label and length > end - position):
            break
        if label and length > 0:
            pattern = _GOOGLE_TYPES.get(kind)
            if pattern is None:
                session.warn(f"Google trailer {label} {kind} not handled")
                index += 1
                continue
            if not pattern.match(file[position : position + 16]):
                match = None if position > start else pattern.search(file[position:end])
                if match is None:
                    break
                position += match.start()
                if length > end - position:
                    break
            data = ScalarReferenceValue(file[position : position + length].decode("latin-1"))
            if entries := table.tags(label):
                info = entries[0]
            else:
                is_image = kind == "image/jpeg"
                info = new_tag_info(
                    table, label, tag_name(label) + ("Image" if is_image else "Video")
                )
                info.properties["Groups"] = {"2": "Preview" if is_image else "Video"}
            if session.verbose is not None and not entries:
                session.verbose.note(f"[adding Google:{tag_name(label)}]")
            session.show_trailer(label, position, file, length)
            image = file[position : position + length]
            handle_tag(session, table, label, data, info=info, data=image, data_position=position)
            position += length
            position += to_integer(perl_string(pads[index])) if index < len(pads) else 0
        index += 1
    if index < min(len(names), len(types)):
        label, kind = perl_string(names[index]), perl_string(types[index])
        session.warn(f"Error reading {label} {kind} from trailer", 1)
    return position - start


_READERS: dict[str, Callable[[Session, FileData, int], int | None]] = {
    "AFCP": _read_afcp,
    "CanonVRD": read_vrd,
    "FotoStation": _read_foto_station,
    "MIE": _read_mie_trailer,
    "Insta360": _read_insta360,
    "NikonApp": _read_nikon_app,
    "OnePlus": _read_one_plus,
    "PhotoMechanic": _read_photo_mechanic,
    "Samsung": _read_samsung,
    "Vivo": _read_vivo,
}
