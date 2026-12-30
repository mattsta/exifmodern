"""Remove what a file tells about its owner, and check that it is gone.

Everything is deleted, and only tags that are known to be harmless are copied back. A list of what
to delete would miss what nobody knows, such as fields of maker notes without a name.

Some formats keep metadata when everything is deleted, for example the times in a movie, or IFD0 of
a TIFF file. So the new file is read again completely, and what is still private is deleted by name.
If that does not help, there is no new file. Its bytes are also searched for the private texts of
the original, which finds them in places that no reader knows.
"""

from __future__ import annotations

lazy import re
lazy import shutil
lazy import tempfile
lazy from collections.abc import Iterable, Iterator, Sequence
lazy from pathlib import Path
lazy from typing import Literal

lazy from exifmodern.exiftool_command.file_names import file_name_from_format
lazy from exifmodern.given_path import GivenPath
lazy from exifmodern.json_types import JsonArray, JsonObject
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.perl_text import readable, words
lazy from exifmodern.public_api.privacy_hdr import GainMap, attach_gain_map, find_gain_map
lazy from exifmodern.public_api.privacy_movies import clean_movie
lazy from exifmodern.public_api.privacy_photoshop import (
    clean_photoshop,
    has_layers,
    has_picture,
    is_photoshop,
)
lazy from exifmodern.public_api.privacy_pictures import clean_picture
lazy from exifmodern.public_api.privacy_unwritable import clean_unwritable, is_unwritable
lazy from exifmodern.public_api.reading import read_metadata
lazy from exifmodern.public_api.requests import MetadataReadRequest, OutputRenderRequest
lazy from exifmodern.public_api.tag_selection import OutputTag
lazy from exifmodern.public_api.writing import (
    MetadataAssignment,
    MetadataChange,
    MetadataCopy,
    MetadataWriteRequest,
    write_metadata,
)
lazy from exifmodern.read_graph_runtime.models import TagProvenance
lazy from exifmodern.read_graph_runtime.value_text import scalar_text

type PrivateKind = Literal[
    "position", "time", "serial number", "person", "identifier", "text", "preview", "maker notes",
    "other metadata",
]  # fmt: skip
type PrivacyStatus = Literal["ok", "failed"]

# what a picture needs to look right
DISPLAY_TAGS = ("Orientation", "ColorSpaceTags")
# how it was taken, which is the same for all cameras of a model
CAMERA_TAGS = (
    *("Make", "Model", "LensMake", "LensModel", "LensInfo"),
    *("ExposureTime", "FNumber", "ISO", "SensitivityType", "ExposureProgram", "ExposureMode"),
    *("ExposureCompensation", "MeteringMode", "LightSource", "Flash", "WhiteBalance"),
    *("FocalLength", "FocalLengthIn35mmFormat", "DigitalZoomRatio", "SceneCaptureType"),
)
# the tags of the shortcut ColorSpaceTags, as they are read
_COLOR_TAGS = ("ColorSpace", "Gamma", "InteropIndex")

# groups of family 0 with what somebody or some program has said about the picture
_DESCRIBING_GROUPS = frozenset({"XMP", "IPTC", "Photoshop", "JUMBF", "MIE", "FotoStation"})
# their tags about how the picture is stored, and what a writer always adds
_HARMLESS = frozenset(
    {
        *("XMPToolkit", "ApplicationRecordVersion", "EnvelopeRecordVersion", "CodedCharacterSet"),
        *("IPTCDigest", "CurrentIPTCDigest", "ColorMode", "BitDepth", "NumChannels", "Compression"),
        *("ImageHeight", "ImageWidth", "XResolution", "YResolution", "ResolutionUnit"),
        *(
            "DisplayedUnitsX",
            "DisplayedUnitsY",
            "LayerCount",
            "HasRealMergedData",
            "PixelAspectRatio",
            "ICC_Untagged",
            *("LayerRectangles", "LayerBlendModes", "LayerOpacities", "LayerVisible"),
        ),
    }
)
# how the map for HDR displays belongs to a picture
_HARMLESS_GROUPS = frozenset({"XMP-HDRGainMap", "XMP-hdrgm", "XMP-GContainer", "XMP-apdi"})
# calculated from other tags, about the file and not in it, or of the colour profile
# what a photo needs for HDR displays, see privacy_hdr.py
_BRIGHTNESS_TAGS = frozenset({"HDRHeadroom", "HDRGain"})
_IGNORED_GROUPS = frozenset({"Composite", "ExifTool", "File", "System", "ICC_Profile"})
_SERIAL = re.compile(
    r"Serial|ShutterCount|ActuationCount|^(Image|File|Frame|Sequence)Number$|^Image(Count|Counter)$"
)
_IDENTIFIER = re.compile(
    r"UniqueID|UUID|GUID|(Content|Document|Instance|Original|Burst|Media|Asset|Device)\w*Identifier"
    r"|^(DocumentID|InstanceID|OriginalDocumentID|BurstID|ContentIdentifier|DeviceID)$"
)
_PERSON = re.compile(
    r"Artist|Author|Creator(?!Tool)|Copyright|Owner|By-?line|Person|Face\w*Name|RegionName"
    r"|Credit|Rights|Publisher|Performer|Director|Producer|Contact|Email|Phone"
)
# without those of subtitles, which are about their fonts
_UNKNOWN = re.compile(r"(?<!_tx3g)_0x[0-9a-f]+$")
# types of raw files of cameras, such as image/x-canon-cr2
_RAW = re.compile(
    r"image/x-(adobe-dng|canon|epson|fujifilm|gopro|hasselblad|kodak|leica|light-|lytro|mamiya"
    r"|minolta|nikon|olympus|panasonic|pentax|raw|samsung|sigma|sony-(arw|sr2|srf))"
)
_TEXT = re.compile(
    r"Comment|(?<!Handler)(?<!Group)Description|Title|Caption|Keywords?$|Subject$|Notes?$|DocumentName|PageName"
    r"|HostComputer|^Software$|FileName$|SSID|History|BabyName|PetName|City|Country|State$"
)
_ZONE = re.compile(r"^(OffsetTime|SubSecTime|TimeZone|DaylightSavings|GPSTime|TimeCode)")
_DATE = re.compile(r"(?:1[89]|20)\d\d[:/-](?:0\d|1[0-2])[:/-](?:[0-2]\d|3[01])")
_PREVIEW = re.compile(r"(Preview|Thumbnail|JpgFromRaw|OtherImage|EmbeddedImage|CoverArt)\w*$")
# values that say nothing: zeros, dates of zeros, and words for them
_EMPTY = re.compile(r"[\s0:.+-]*|unknown|none|n/a|undef", re.IGNORECASE)
_KINDS_OF_TEXT = frozenset({"time", "serial number", "person", "identifier", "text"})
_CHUNK = 1 << 24
_MAP_TAGS = (
    *("GeoTiffDirectory", "GeoTiffDoubleParams", "GeoTiffAsciiParams"),
    *("PixelScale", "ModelTiePoint", "ModelTransform"),
)


@dataclass(frozen=True)
class PrivateItem:
    """A tag of a file that tells about its owner."""

    kind: PrivateKind
    group: str
    name: str
    value: str


@dataclass(frozen=True)
class PrivacyRequest:
    """Which files to clean, and where the new ones go. One of the last two must be given."""

    paths: tuple[Path, ...]
    # more tags to copy back, such as "Copyright"
    keep: tuple[str, ...] = ()
    # copy back only what a picture needs to look right, and not how it was taken
    is_strict: bool = False
    # a file, a folder that exists or ends with a slash, or a format such as "%d%f_public.%e"
    output_path: str | None = None
    in_place: bool = False


@dataclass(frozen=True)
class PrivacyFileResult:
    """What was in a file, and what came of it. Nothing is written if something remains."""

    path: Path
    status: PrivacyStatus
    output_path: Path | None = None
    found: tuple[PrivateItem, ...] = ()
    remaining: tuple[PrivateItem, ...] = ()
    messages: tuple[str, ...] = ()


@dataclass(frozen=True)
class PrivacyResult:
    request: PrivacyRequest
    status: PrivacyStatus
    files: tuple[PrivacyFileResult, ...]


@dataclass(frozen=True)
class _Rules:
    """Which tags may stay: names that were asked for, and those of the camera or not."""

    kept: frozenset[str]
    is_strict: bool = False


def find_private_data(path: Path, *, keep: Sequence[str] = ()) -> tuple[PrivateItem, ...]:
    """Return what a file tells about its owner, except for tags with the names in ``keep``."""
    return tuple(_private_items(_tags_of(path), _Rules(_names(keep))))


def remove_private_data(request: PrivacyRequest) -> PrivacyResult:
    """Write files without private data. A file is only written after the new one was checked."""
    if request.in_place == (request.output_path is not None):
        raise ValueError("either an output path or in_place is needed, and not both")
    files = tuple(_cleaned(path, request) for path in request.paths)
    has_failed = any(file.status == "failed" for file in files)
    return PrivacyResult(request, "failed" if has_failed else "ok", files)


def _cleaned(path: Path, request: PrivacyRequest) -> PrivacyFileResult:
    if not path.is_file():
        reason = "This is a folder" if path.is_dir() else "File not found"
        return PrivacyFileResult(path, "failed", messages=(f"Error: {reason} - {path}",))
    # the file that a link leads to is the one with the data
    target = path.resolve() if request.in_place else _target(path, request.output_path or "")
    if not request.in_place and target.exists():
        return PrivacyFileResult(path, "failed", messages=(f"Error: {target} already exists",))
    rules = _Rules(_names(request.keep), request.is_strict)
    tags = _tags_of(path)
    found = tuple(_private_items(tags, rules))
    if (refusal := _reason_to_refuse(path, tags, in_place=request.in_place)) is not None:
        return PrivacyFileResult(path, "failed", None, found, (), (f"Error: {refusal}",))
    target.parent.mkdir(parents=True, exist_ok=True)
    # in the same folder, so that the new file can take the place of the old one at once
    with tempfile.TemporaryDirectory(prefix=".privacy-", dir=target.parent) as folder:
        output = Path(folder) / f"new{path.suffix}"
        errors = (
            _write_in_place(path, output, tags, request.keep)
            if is_unwritable(path)
            else _write(path, output, request)
        )
        if not output.exists():
            return PrivacyFileResult(path, "failed", None, found, (), errors)
        if is_photoshop(output):
            clean_photoshop(output)
        if not is_unwritable(output):
            clean_movie(output)
        clean_picture(output)
        remaining = tuple(_private_items(_tags_of(output), rules))
        if remaining:
            second = Path(folder) / f"second{path.suffix}"
            _delete_by_name(output, second, remaining)
            if second.exists():
                output = second
                remaining = tuple(_private_items(_tags_of(output), rules))
        remaining = remaining or tuple(_still_in_bytes(output, found, _kept_values(tags, rules)))
        if remaining:
            return PrivacyFileResult(path, "failed", None, found, remaining, errors)
        shutil.copymode(path, output)
        output.replace(target)
    is_merged = not request.in_place and is_photoshop(path) and has_layers(path)
    notes = (f"Warning: The copy has no layers, but the picture of them - {path}",)
    return PrivacyFileResult(path, "ok", target, found, (), notes if is_merged else ())


def _reason_to_refuse(path: Path, tags: Iterable[OutputTag], *, in_place: bool) -> str | None:
    """Tell why files of a type cannot be clean, whatever is deleted from them."""
    values = {tag.tag.name: _text(tag) for tag in tags if tag.tag is not None}
    if values.get("FileType") == "PDF":
        return "Metadata that is deleted from a PDF file stays in it, and can be restored"
    if is_photoshop(path) and has_layers(path) and (in_place or not has_picture(path)):
        return (
            "The layers of a Photoshop file can have names, texts and whole files in them."
            " Write a copy, which has only the picture that they make up"
            if in_place and has_picture(path)
            else " Export a picture from it, and clean that"
        )
    if _RAW.match(values.get("MIMEType", "")):
        return (
            "A raw file has data of this one camera that cannot be removed, such as its"
            " calibration and unknown fields. Export a picture from it, and clean that"
        )
    return None


def _target(path: Path, output_path: str) -> Path:
    if output_path.endswith("/") or Path(output_path).is_dir():
        return Path(output_path) / path.name
    if "%" not in output_path:
        return Path(output_path)
    name = file_name_from_format(words(output_path), words(path.as_posix()))
    if name is None:
        raise ValueError(f"{output_path!r} gives no name for {path}")
    return GivenPath(readable(name))


def _write_in_place(
    path: Path, output: Path, tags: Iterable[OutputTag], keep: Sequence[str]
) -> tuple[str, ...]:
    """Write a movie made of fragments, or an encrypted one. No tag can be written in these."""
    names = {name.rpartition(":")[2].lower() for name in keep}
    if any(tag.tag is not None and tag.tag.name.lower() in names for tag in tags):
        return ("Error: No tag can be kept in a movie that is encrypted or made of fragments",)
    shutil.copyfile(path, output)
    if clean_unwritable(output):
        return ()
    output.unlink()
    return ("Error: The structure of this movie is not understood",)


def _write(path: Path, output: Path, request: PrivacyRequest) -> tuple[str, ...]:
    """Write a file with only the tags that may stay."""
    # with the group, a tag is not copied to XMP as well
    camera = () if request.is_strict else tuple(f"EXIF:{name}" for name in CAMERA_TAGS)
    kept = (*DISPLAY_TAGS, *camera, *request.keep)
    changes: tuple[MetadataChange, ...]
    changes = (MetadataAssignment("All", operation="delete"), MetadataCopy(path, kept))
    gain_map = find_gain_map(path)
    if gain_map is not None:
        changes += tuple(_changes_for_map(gain_map, output.parent))
    errors = _written(path, output, changes)
    if gain_map is not None and output.exists():
        attach_gain_map(output, gain_map)
    return errors


def _changes_for_map(gain_map: GainMap, folder: Path) -> Iterator[MetadataAssignment]:
    """Yield what a photo needs in its metadata for the brightness on HDR displays."""
    if gain_map.maker_note:
        note = folder / "maker_note"
        note.write_bytes(gain_map.maker_note)
        yield MetadataAssignment("MakerNotes", str(note), "set_from_file")
    if gain_map.has_directory:
        yield MetadataAssignment("XMP-hdrgm:Version", gain_map.version)
        size = len(gain_map.picture)
        items = (
            "{Item={Mime=image/jpeg,Semantic=Primary}}",
            f"{{Item={{Length={size},Mime=image/jpeg,Semantic=GainMap}}}}",
        )
        yield MetadataAssignment("XMP-GContainer:ContainerDirectory", f"[{','.join(items)}]")


def _delete_by_name(path: Path, output: Path, remaining: Iterable[PrivateItem]) -> tuple[str, ...]:
    """Delete tags that are still there after all were deleted, or set them to zero."""
    changes: dict[str, MetadataChange] = {}
    if any(item.group == "GeoTiff" for item in remaining):
        # the place on a map is in these, and what is read from them has no other name
        for name in _MAP_TAGS:
            changes[name] = MetadataAssignment(f"IFD0:{name}", operation="delete")
    for item in remaining:
        name = f"{item.group}:{item.name}"
        # the times of a movie are fields that always exist
        is_field = item.kind == "time" and re.match(r"QuickTime$|Track\d+$", item.group)
        changes[name] = (
            MetadataAssignment(name, "0000:00:00 00:00:00")
            if is_field
            else MetadataAssignment(name, operation="delete")
        )
    return _written(path, output, tuple(changes.values()))


def _written(path: Path, output: Path, changes: tuple[MetadataChange, ...]) -> tuple[str, ...]:
    """Write a file, and return the errors. What a warning is about is found by reading again."""
    result = write_metadata(MetadataWriteRequest((path,), changes, output_path=str(output)))
    return tuple(f"Error: {item.message}" for item in result.diagnostics if item.code == "error")


def _tags_of(path: Path) -> tuple[OutputTag, ...]:
    """Return all tags that can be read, also unknown ones and those of embedded files."""
    render = OutputRenderRequest(
        allow_duplicate_tags=True,
        include_unknown_tags=True,
        unknown_tag_level=1,
        extract_embedded_level=3,
        include_group_names=True,
        group_name_families=(1,),
    )
    result = read_metadata(MetadataReadRequest((path,), render=render))
    return tuple(tag for record in result.records for tag in record.lines)


def _names(keep: Sequence[str]) -> frozenset[str]:
    """Return the names of tags that may stay, without their groups, in small letters."""
    return frozenset(name.rpartition(":")[2].lower() for name in (*keep, *_COLOR_TAGS))


def _kept_values(tags: Iterable[OutputTag], rules: _Rules) -> frozenset[str]:
    names = rules.kept | {name.lower() for name in CAMERA_TAGS}
    return frozenset(_text(tag) for tag in tags if tag.tag and tag.tag.name.lower() in names)


def _private_items(tags: Iterable[OutputTag], rules: _Rules) -> Iterator[PrivateItem]:
    camera = {name.lower() for name in CAMERA_TAGS}
    allowed = {name.lower() for name in DISPLAY_TAGS} | (set() if rules.is_strict else camera)
    for tag in tags:
        name = "" if tag.tag is None else tag.tag.name
        if tag.tag is None or name.lower() in rules.kept:
            continue
        origin = tag.tag.provenance
        text = _text(tag)
        if origin.family_0_group in _IGNORED_GROUPS or origin.family_1_group in _HARMLESS_GROUPS:
            continue
        if _EMPTY.fullmatch(text):
            continue
        kind = _kind(name, text, origin, is_allowed=name.lower() in allowed)
        if kind is None and rules.is_strict and name.lower() in camera:
            kind = "other metadata"
        if kind is not None:
            yield PrivateItem(kind, origin.family_1_group or "", name, text)


def _kind(name: str, text: str, origin: TagProvenance, *, is_allowed: bool) -> PrivateKind | None:
    """Tell why a tag is private, by its name, its value and what ExifTool says about it."""
    topic = origin.family_2_group
    if topic == "Location" or name.startswith("GPS"):
        return "position"
    if _SERIAL.search(name):
        return "serial number"
    if _DATE.search(text) or _ZONE.match(name):
        return "time"
    if _IDENTIFIER.search(name):
        return "identifier"
    if topic == "Author" or _PERSON.search(name):
        return "person"
    if _PREVIEW.match(name) and topic == "Preview":
        return "preview"
    if origin.family_0_group == "MakerNotes" and name not in _BRIGHTNESS_TAGS:
        # these have fields that nobody knows
        return "maker notes"
    if _TEXT.search(name):
        return "text"
    if _UNKNOWN.search(name):
        return "other metadata"
    if origin.family_0_group in _DESCRIBING_GROUPS and not is_allowed and name not in _HARMLESS:
        return "other metadata"
    return None


def _text(tag: OutputTag) -> str:
    return scalar_text(tag.value).strip()


def _still_in_bytes(
    path: Path, found: Iterable[PrivateItem], kept_values: frozenset[str]
) -> Iterator[PrivateItem]:
    """Return the private texts of the original that are anywhere in a file."""
    searched: dict[bytes, PrivateItem] = {}
    for item in found:
        text = item.value
        # a short or simple text can be there by chance
        is_telling = len(text) >= 6 and len(set(text)) >= 4 and text.isprintable()
        if item.kind not in _KINDS_OF_TEXT or not is_telling:
            continue
        if any(text in value for value in kept_values):
            continue
        for encoding in ("utf-8", "utf-16-le", "utf-16-be"):
            searched.setdefault(text.encode(encoding, "surrogateescape"), item)
    if not searched:
        return
    longest = max(map(len, searched))
    pattern = re.compile(b"|".join(map(re.escape, sorted(searched, key=len, reverse=True))))
    there: dict[PrivateItem, None] = {}
    with path.open("rb") as file:
        before = b""
        while chunk := file.read(_CHUNK):
            data = before + chunk
            for match in pattern.finditer(data):
                there[searched[match[0]]] = None
            before = data[-longest:]
    yield from there


def privacy_result_to_json_value(result: PrivacyResult) -> JsonObject:
    """Return a result as JSON has it. It has the private values, so keep it to yourself."""
    return {
        "status": result.status,
        "files": [
            {
                "path": file.path.as_posix(),
                "status": file.status,
                "output_path": None if file.output_path is None else file.output_path.as_posix(),
                "found": private_items_to_json_value(file.found),
                "remaining": private_items_to_json_value(file.remaining),
                "messages": [*file.messages],
            }
            for file in result.files
        ],
    }


def private_items_to_json_value(items: Iterable[PrivateItem]) -> JsonArray:
    return [
        {"kind": item.kind, "group": item.group, "name": item.name, "value": item.value}
        for item in items
    ]
