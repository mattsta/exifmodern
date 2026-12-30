"""Calculate ExifTool's Composite tags from the tags that were read.

Source: ../exiftool/lib/Image/ExifTool.pm, sub BuildCompositeTags.
"""

from __future__ import annotations

lazy import re
lazy from collections.abc import Callable, Mapping
lazy from enum import Enum

lazy from exifmodern.json_types import JsonObject
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ScalarReferenceValue,
    VmValue,
)
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import to_integer
lazy from exifmodern.safe_expression.vm import perl_string, perl_truthy
lazy from exifmodern.table_engine.html_dump import DumpFlag
lazy from exifmodern.table_engine.raw_previews import rebuild_tiff_images
lazy from exifmodern.table_engine.session import FoundTag, Session
lazy from exifmodern.table_engine.tables import TagInfo, TagTable, new_tag_info, tag_table
lazy from exifmodern.table_engine.trailers import find_hidden_data
lazy from exifmodern.table_engine.values import FileData, get_integer
lazy from exifmodern.table_engine.whole_files import read_inner_file

type Inputs = dict[int, FoundTag]
type ImageReader = Callable[[Session, TagInfo, Inputs], None]

_TABLE = "Image::ExifTool::Composite"
_EXTRA_TABLE = "Image::ExifTool::Extra"
_JPEG_START = b"\xff\xd8\xff"
# how far the thumbnail can be from the place that its tag tells
_A100_SHIFT = 0x10000
_JXL_START_RE = re.compile(rb"\xff\x0a|\0\0\0\x0cJXL \x0d\x0a......ftypjxl ", re.DOTALL)
_END_NUMBER_RE = re.compile(r"\d+$", re.ASCII)
_DOCUMENT_PREFIX_RE = re.compile(r"\b(?:Main|Doc(\d+)):")
_FILE_PREFIX_RE = re.compile(r"\b(File\d+):", re.ASCII | re.IGNORECASE)


class _Result(Enum):
    BUILT = "built"
    IMPOSSIBLE = "a required tag is missing"
    EMPTY = "none of the tags it can use is there"
    INHIBITED = "an inhibiting tag is present"
    DEFERRED = "needs a composite tag that is not built yet"


@dataclass(slots=True)
class _Pass:
    """One round over the tags that are left."""

    names: set[str]
    ignores_inhibitors: bool


def build_composite_tags(session: Session) -> None:
    """Add every Composite tag whose inputs are present to ``session``."""
    table = tag_table(_TABLE)
    # ExifTool knows the Composite tags of the modules it has loaded: "Canon-ISO" and so on
    modules = session.modules - {"MWG"} | ({"MWG"} if session.uses_mwg else set())
    remaining = sorted(
        tag_id
        for tag_id in table.tag_ids
        if "-" not in tag_id or tag_id.partition("-")[0] in {*modules, "UserDefined"}
    )
    ignores_inhibitors = False
    while remaining:
        state = _Pass({table.tags(tag_id)[0].name for tag_id in remaining}, ignores_inhibitors)
        deferred = []
        for tag_id in remaining:
            info = session.choose(table, tag_id)
            if isinstance(info, TagInfo) and _build(session, info, state) is _Result.DEFERRED:
                deferred.append(tag_id)
        if len(deferred) == len(remaining):
            if ignores_inhibitors:
                session.warn("Circular dependency in Composite tags")
                return
            ignores_inhibitors = True
        remaining = deferred


def build_tags_of_several_files(session: Session, others: Mapping[str, Session]) -> list[str]:
    """Add Composite tags of the user that need tags of other files, such as ``File1:Make``.

    ``others`` are the files by the names of their groups. Return the keys of the new tags.
    """
    table, known = tag_table(_TABLE), {*session.tags}
    for tag_id in table.tag_ids:
        info = session.choose(table, tag_id)
        if not isinstance(info, TagInfo):
            continue
        names = info.requires | info.desires | info.inhibits
        if any(_other_file(name, others) for name in names.values()):
            _build_from_files(session, info, names, others)
    return [key for key in session.tags if key not in known]


def _other_file(name: str, others: Mapping[str, Session]) -> Session | None:
    found = _FILE_PREFIX_RE.search(name)
    return others.get(found[1].capitalize()) if found is not None else None


def _build_from_files(
    session: Session, info: TagInfo, names: dict[int, str], others: Mapping[str, Session]
) -> None:
    inputs: Inputs = {}
    for index, name in sorted(names.items()):
        other = _other_file(name, others)
        group, _, plain = name.rpartition(":")
        if other is None:
            tag = session.find_tag(plain, group)
        else:
            group = _FILE_PREFIX_RE.sub("", f"{group}:").rstrip(":")
            tag = other.find_tag(plain, group)
        if (tag is None and index in info.requires) or (tag is not None and index in info.inhibits):
            return
        if tag is not None:
            inputs[index] = tag
    if inputs:
        _store(session, info, inputs)


def _build(session: Session, info: TagInfo, state: _Pass) -> _Result:
    inputs, result = _find_inputs(session, info, state)
    if result is _Result.DEFERRED:
        return result
    # a tag that lacks a required one still counts as not built during this round
    if result in {_Result.BUILT, _Result.EMPTY}:
        state.names.discard(info.name)
    if result is _Result.BUILT:
        _store(session, info, inputs)
    if info.has("SubDoc") and session.document_count:
        for number in range(1, session.document_count + 1):
            inputs, result = _find_document_inputs(session, info, number)
            if result is _Result.BUILT:
                session.fields["DOC_NUM"] = str(number)
                _store(session, info, inputs)
                session.fields.pop("DOC_NUM", None)
    return result


def _store(session: Session, info: TagInfo, inputs: Inputs) -> None:
    reader = _IMAGES.get(info.tag_id)
    if reader is not None:
        reader(session, info, inputs)
    else:
        session.found(info, None, inputs=inputs)


def _find_inputs(session: Session, info: TagInfo, state: _Pass) -> tuple[Inputs, _Result]:
    requires, desires, inhibits = info.requires, info.desires, info.inhibits
    uses_documents = info.has("SubDoc") and session.document_count > 0
    names = requires | desires | inhibits
    inputs: Inputs = {}
    found = not names
    for index in range(len(names)):
        name = names.get(index, "")
        if not name:
            break
        group, _, plain = name.rpartition(":")
        if uses_documents:
            tag = _document_tag(session, name, 0)
        else:
            is_pending = plain in state.names and group in {"", "Composite"}
            if is_pending and not (index in inhibits and (not group or state.ignores_inhibitors)):
                return {}, _Result.DEFERRED
            tag = session.find_tag(plain, group)
        if tag is None:
            if index in requires:
                return {}, _Result.IMPOSSIBLE
            continue
        if index in inhibits:
            return {}, _Result.INHIBITED
        found = True
        inputs[index] = tag
    return inputs, _Result.BUILT if found else _Result.EMPTY


def _find_document_inputs(session: Session, info: TagInfo, number: int) -> tuple[Inputs, _Result]:
    requires, inhibits = info.requires, info.inhibits
    inputs: Inputs = {}
    for index, name in sorted((requires | info.desires | inhibits).items()):
        tag = _document_tag(session, name, number)
        if tag is None and index in requires:
            return {}, _Result.IMPOSSIBLE
        if tag is not None:
            if index in inhibits:
                return {}, _Result.INHIBITED
            inputs[index] = tag
    return inputs, _Result.BUILT if inputs else _Result.IMPOSSIBLE


def _document_tag(session: Session, name: str, number: int) -> FoundTag | None:
    """Find a tag of one sub-document. A name can ask for another one: ``Main:GPSLatitude``."""
    match = _DOCUMENT_PREFIX_RE.search(name)
    if match is not None:
        number = int(match[1] or 0)
        name = name[: match.start()] + name[match.end() :]
    group, _, plain = name.rpartition(":")
    return session.find_tag(plain, group, document=str(number or ""))


# --- images whose place in the file two tags give ----------------------------------------


def _read_image(session: Session, info: TagInfo, inputs: Inputs) -> None:
    """Store an image, in the groups of the tag that says where it is."""
    offset = inputs[0]
    data = _extract(session, offset.raw, inputs[1].raw, info.name)
    if data is not None:
        session.found(
            info,
            ScalarReferenceValue(data),
            group0=offset.group0,
            group1=offset.group1,
            is_converted=True,
        )


def _extract(
    session: Session, offset: VmValue, length: VmValue, name: str, *, is_needed: bool = False
) -> str | None:
    """Return the data of an image, or only its size if nobody asked for the data.

    Source: Exif.pm, sub ExtractImage, and ExifTool.pm, sub ExtractBinary.
    """
    start, size = to_integer(offset), to_integer(length)
    if not size or session.text("FILE_TYPE") == "XMP":
        return None
    block, block_start = session.exif_block or b"", start - session.exif_position
    if block_start >= 0 and size > 0 and block_start + size <= len(block):
        data = block[block_start : block_start + size]
    else:
        is_told = session.validation is not None or session.verbose is not None
        if not (is_needed or is_told or session.wants_data(name)):
            return f"Binary data {size} bytes"
        data = session.file[start : start + size] if session.file and start >= 0 else b""
        if len(data) != size:
            session.warn(f"Error reading {name} from file", int(name == "PreviewImage"))
            return None
        if name == "ThumbnailImage":
            data = _thumbnail_of_a100(session, start, data)
    return session.valid_image(data.decode("latin-1"), name)


def _thumbnail_of_a100(session: Session, start: int, data: bytes) -> bytes:
    """Return the thumbnail, which some ARW files of the A100 have 64 kB after its place."""
    is_arw = session.text("TIFF_TYPE") == "ARW" and session.text("Model") == "DSLR-A100"
    if not is_arw or start >= _A100_SHIFT or data.startswith(_JPEG_START):
        return data
    begin = start + _A100_SHIFT
    other = session.file[begin : begin + len(data)] if session.file else b""
    if len(other) != len(data):
        session.warn("Error reading ThumbnailImage from file")
    elif other.startswith(_JPEG_START):
        if (tag := session.tags.get("ThumbnailOffset")) is not None:
            tag.raw = to_integer(tag.raw) + _A100_SHIFT
        session.warn("Adjusted incorrect A100 ThumbnailOffset", 1)
        return other
    return data


def _read_preview(session: Session, info: TagInfo, inputs: Inputs) -> None:
    """Some files have two previews. An index in Desire has the second one."""
    is_valid = 2 not in inputs or perl_string(inputs[2].raw) not in {"", "0"}
    if 3 in inputs and 4 in inputs:
        if perl_string(inputs[0].raw) != perl_string(inputs[3].raw) and is_valid:
            _read_image(session, info, {0: inputs[3], 1: inputs[4]})
    if is_valid:
        _read_image(session, info, inputs)


def _read_jxl_previews(session: Session, info: TagInfo, inputs: Inputs) -> None:
    _read_all_images(session, info, inputs, read=_read_jxl_image)


def _read_jxl_image(session: Session, info: TagInfo, inputs: Inputs) -> None:
    offset = inputs[0]
    start, size = to_integer(offset.raw), to_integer(inputs[1].raw)
    is_shown = session.validation is not None or session.verbose is not None
    if is_shown or session.wants_data(info.name):
        data = b"" if session.file is None or start < 0 else session.file[start : start + size]
        if len(data) != size:
            session.warn(f"Error reading {info.name} from file")
        if len(data) != size or not _JXL_START_RE.match(data):
            session.warn(f"{info.name} is not a valid JXL image", 1)
            return
        image = data.decode("latin-1")
    else:
        image = f"Binary data {size} bytes"
    session.found(
        info,
        ScalarReferenceValue(image),
        group0=offset.group0,
        group1=offset.group1,
        is_converted=True,
    )


def _read_all_images(
    session: Session, info: TagInfo, inputs: Inputs, *, read: ImageReader = _read_image
) -> None:
    names = [inputs[index].info.name for index in (0, 1)]
    number = 1
    while True:
        pair = [session.tags.get(f"{name} ({number})") for name in names]
        if pair[0] is None or pair[1] is None:
            break
        read(session, info, {0: pair[0], 1: pair[1]})
        number += 1
    read(session, info, inputs)


def _read_original_decision_data(session: Session, info: TagInfo, inputs: Inputs) -> None:
    offset, file = to_integer(inputs[0].raw), session.file
    if not offset or file is None:
        return
    if data := read_decision_data(session, file, offset):
        session.found(info, ScalarReferenceValue(data.decode("latin-1")), is_converted=True)


def read_decision_data(session: Session, file: FileData, offset: int) -> bytes | None:
    """Return the data by which Canon can tell whether an image was changed.

    Source: Canon.pm, sub ReadODD.
    """
    head = file[offset : offset + 8]
    if not head.startswith(b"\xff\xff\xff\xff") or head[5:7] != b"\0\0":
        session.warn("Invalid original decision data")
        return None
    order = session.byte_order
    version = get_integer(head, 4, 4, order)
    if version > 20:
        order = "MM" if order == "II" else "II"
        version = get_integer(head, 4, 4, order)
    size = 0
    if version in {1, 2}:
        count = get_integer(file[offset + 28 : offset + 32], 0, 4, order)
        size = 32 + 32 * count if 0 < count < 20 else 0
    elif version == 3:
        size = 8
        for index in range(3):
            length = get_integer(file[offset + size : offset + size + 4], 0, 4, order)
            # the last length includes its own four bytes
            size += length if index == 2 and length >= 4 else length + 4
    data = file[offset : offset + size]
    if not size or len(data) != size:
        session.warn("Invalid original decision data")
        return None
    if session.page is not None:
        session.page.show(offset, size, "[OriginalDecisionData]")
    return data


def _read_hidden_data(session: Session, info: TagInfo, inputs: Inputs) -> None:
    """Read what some Sony cameras store after an image."""
    is_requested, page = session.is_requested("HiddenData"), session.page
    is_looked_at = is_requested or session.validation is not None or page is not None
    if session.file is None or not is_looked_at:
        return
    start, size = (to_integer(inputs[index].raw) for index in (0, 1))
    place = find_hidden_data(session, session.file, start, size)
    if page is not None and place is not None:
        meaning = "(Sony HiddenData)" + (" <span class=V>(fixed)</span>" if place != start else "")
        page.show(place, size, meaning, flags=DumpFlag.SHORT)
    if is_requested and place is not None:
        data = session.file[place : place + size]
        session.found(info, ScalarReferenceValue(data.decode("latin-1")), is_converted=True)


def _rebuild_images(session: Session, info: TagInfo, _inputs: Inputs) -> None:
    for marker, data, is_thumbnail in rebuild_tiff_images(session):
        tag = info if is_thumbnail else tag_table(_EXTRA_TABLE).tags("PreviewTIFF")[0]
        session.found(
            tag,
            ScalarReferenceValue(data.decode("latin-1")),
            group0=marker.group0,
            group1=marker.group1,
            is_converted=True,
        )


def _read_screen_nail(session: Session, info: TagInfo, inputs: Inputs) -> None:
    """Extract the JPEG image in a FlashPix ScreenNail, and keep the groups of that."""
    source = inputs[0]
    data = perl_string(source.raw) if isinstance(source.raw, str) else ""
    start = data.find("\xff\xd8\xff")
    if start >= 0:
        session.found(
            info, data[start:], group0=source.group0, group1=source.group1, is_converted=True
        )


def _read_mp_images(session: Session, _info: TagInfo, _inputs: Inputs) -> None:
    """Extract the images that an MPF index lists. Source: MPF.pm, sub ExtractMPImages."""
    number, has_preview, key = 1, False, "MPImageStart (1)"
    reads_images = session.has_option("ExtractEmbedded")
    while True:
        is_last = key not in session.tags
        suffix = "" if is_last else f" ({number})"
        start = session.tags.get(f"MPImageStart{suffix}")
        offset, length, kind = (
            session.value_of(f"MPImage{part}{suffix}") for part in ("Start", "Length", "Type")
        )
        if start is not None and to_integer(offset) and to_integer(length):
            name = f"MPImage{number}"
            if not has_preview and to_integer(kind) & 0x0F0000 == 0x010000:
                name, has_preview = "PreviewImage", True
            data = _extract(session, offset, length, name, is_needed=reads_images)
            if data is not None:
                _add_preview(session, name, data, start)
                if reads_images:
                    _read_image_file(session, data.encode("latin-1"), to_integer(offset), number)
        if is_last:
            return
        number += 1
        key = f"MPImageStart ({number})"


def _read_idc_previews(session: Session, info: TagInfo, inputs: Inputs) -> None:
    """Extract the images of each directory of Sony's program. Source: sub ExtractPreviews."""
    preview, number, key = None, 1, "IDCPreviewStart (1)"
    while True:
        is_last = key not in session.tags
        suffix = "" if is_last else f" ({number})"
        start = session.tags.get(f"IDCPreviewStart{suffix}")
        offset, length = (
            session.value_of(f"IDCPreview{part}{suffix}") for part in ("Start", "Length")
        )
        if start is None or not (perl_truthy(offset) and perl_truthy(length)):
            break
        # the first directory has no number
        digits = _END_NUMBER_RE.search(start.group1)
        name = f"IDCPreviewImage{digits[0] if digits is not None else ''}"
        data = _extract(session, offset, length, name)
        if digits is None:
            preview = data
        elif data is not None:
            _add_preview(session, name, data, start)
        if is_last:
            break
        number += 1
        key = f"IDCPreviewStart ({number})"
    if preview is not None:
        session.found(
            info,
            ScalarReferenceValue(preview),
            group0=inputs[0].group0,
            group1=inputs[0].group1,
            is_converted=True,
        )


def _add_preview(session: Session, name: str, data: str, start: FoundTag) -> None:
    """Store one of several images under a name that no table has."""
    image = ScalarReferenceValue(data)
    if session.verbose is not None:
        session.verbose.value(name, image)
    groups: JsonObject = {"0": "Composite", "1": "Composite", "2": "Preview"}
    info = new_tag_info(TagTable("", {"GROUPS": groups}), name, name)
    session.found(info, image, group0=start.group0, group1=start.group1)


def _read_image_file(session: Session, data: bytes, position: int, number: int) -> None:
    """Read the tags of an image inside the file, which make up a document of their own."""
    base = session.fields["BASE"]
    session.fields |= {"BASE": position, "DOC_NUM": str(number)}
    read_inner_file(session, data)
    session.fields["BASE"] = base
    session.fields.pop("DOC_NUM")


_IMAGES: dict[str, ImageReader] = {
    "FlashPix-PreviewImage": _read_screen_nail,
    "MPF-MPImage": _read_mp_images,
    "Canon-OriginalDecisionData": _read_original_decision_data,
    "Exif-JpgFromRaw": _read_image,
    "Exif-OtherImage": _read_all_images,
    "Exif-PreviewImage": _read_preview,
    "Exif-PreviewJXL": _read_jxl_previews,
    "Exif-ThumbnailImage": _read_image,
    "Exif-ThumbnailTIFF": _rebuild_images,
    "Olympus-ZoomedPreviewImage": _read_image,
    "Sony-HiddenData": _read_hidden_data,
    "SonyIDC-IDCPreviewImage": _read_idc_previews,
}
