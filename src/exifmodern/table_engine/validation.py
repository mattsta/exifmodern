"""Check metadata against its specifications, for the option Validate.

Source: ../exiftool/lib/Image/ExifTool/Validate.pm, and WriteExif.pl, sub ValidateImageData, and
WriteXMP.pl, sub ValidateProperty. A session has a ``Validator`` only if the option is set, so
that readers ask ``if session.validation is not None`` where ExifTool has a check of its own.
"""

from __future__ import annotations

lazy import re
lazy from collections.abc import Callable
lazy from dataclasses import field
lazy from functools import cache

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    VmValue,
)
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import (
    to_integer,
    to_number,
)
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.directories import Directory
lazy from exifmodern.table_engine.exif_directory import FORMAT_NUMBERS, INTEGER_FORMATS
lazy from exifmodern.table_engine.file_types import (
    is_alias_of_extension,
    types_of_extension,
)
lazy from exifmodern.table_engine.session import FoundTag, Session
lazy from exifmodern.table_engine.tables import (
    Lookup,
    PerlData,
    TagInfo,
    TagTable,
    package_variable,
    tag_table,
)
lazy from exifmodern.table_engine.values import FORMAT_SIZES

_EXIF_TABLE, _GPS_TABLE = "Image::ExifTool::Exif::Main", "Image::ExifTool::GPS::Main"
_FIRST_DNG_TAG, _LAST_DNG_TAG = 0xC612, 0xCD48
_IMAGE_WIDTH, _IMAGE_HEIGHT, _BITS_PER_SAMPLE, _COMPRESSION = 0x100, 0x101, 0x102, 0x103
_INTERPRETATION, _SAMPLES_PER_PIXEL, _EXTRA_SAMPLES = 0x106, 0x115, 0x152
_STRIP_SIZES, _TILE_SIZES = 0x117, 0x145
# values of these help to check the size of the image
VALUES_FOR_SIZES = frozenset(
    {_IMAGE_WIDTH, _IMAGE_HEIGHT, _BITS_PER_SAMPLE, _COMPRESSION, _SAMPLES_PER_PIXEL}
)
_MAX_BITS_PER_SAMPLE = 32
# in these, a property that ExifTool does not know is wrong
_COMPLETE_NAMESPACES = frozenset({"tiff", "exif", "exifEX"})
_QUALIFIED_RE = re.compile(r"(\w+):(\w+)", re.ASCII)
_INVALID_OFFSET = 0xFFFFFFFF
# their images have other sizes than their tags say, or their offsets count from elsewhere
_TYPES_WITH_ODD_SIZES = frozenset({"K25", "KDC", "MEF", "ORF", "SRF"})
# an image does not have more colours, so its other numbers cannot be trusted either
MOST_SAMPLES = 1000
_TYPES_WITH_ODD_OFFSETS = frozenset({"3FR", "RWL", "RW2"})

_DATE_FIELDS = (
    ("Month", 1, 12),
    ("Day", 1, 31),
    ("Hour", 0, 23),
    ("Minutes", 0, 59),
    ("Seconds", 0, 59),
    ("TZhr", 0, 14),
    ("TZmin", 0, 59),
)
_FLAGS = re.ASCII
_EXIF_DATE_RE = re.compile(r"\d{4}:(\d{2}):(\d{2}) (\d{2}):(\d{2}):(\d{2})\n?", _FLAGS)
_EMPTY_DATES = frozenset({"    :  :     :  :  ", " " * 19})
_XMP_DATE_RE = re.compile(
    r"\d{4}(?::(\d{2})(?::(\d{2})(?: (\d{2}):(\d{2})"
    r"(?::(\d{2})\.?\d*)?(?:Z|[-+](\d{2}):(\d{2}))?)?)?)?\n?",
    _FLAGS,
)


# QuickTime atoms that may occur several times, and those that may contain any atom twice
_REPEATED_ATOMS = frozenset(
    {
        *("mdat", "trak", "free", "infe", "sgpd", "dimg", "CCDT"),
        *("sbgp", "csgm", "uuid", "cdsc", "maxr", "moof", "----"),
    }
)
_LOOSE_PARENTS = frozenset({"ipco", "iref", "sdpd", "moof", "traf", "----"})


# --- rules about values -------------------------------------------------------------------

type Values = dict[int, VmValue]
# returns True, or False for a wrong value, or a message of its own
type Rule = Callable[[VmValue, Values], bool | str]


def _exists(value: VmValue, _values: Values) -> bool:
    return value is not None


def _matches(pattern: str, *, is_optional: bool = False) -> Rule:
    expression = re.compile(f"(?:{pattern})\\n?", _FLAGS)

    def is_valid(value: VmValue, _values: Values) -> bool:
        if value is None:
            return is_optional
        return expression.fullmatch(perl_string(value)) is not None

    return is_valid


def _is_one_of(*numbers: int) -> Rule:
    return lambda value, _values: to_number(value) in numbers


def _is_tiff_compression(value: VmValue, values: Values) -> bool:
    if value is None or re.fullmatch(r"(1|5|6|32773)\n?", perl_string(value)):
        return True
    bits = values.get(_BITS_PER_SAMPLE)
    return to_number(value) == 2 and (bits is None or to_number(bits) == 1)


def _is_number_of_samples(value: VmValue, values: Values) -> bool:
    interpretation = to_number(values.get(_INTERPRETATION))
    extra = len(perl_string(values.get(_EXTRA_SAMPLES)).split())
    wanted = {2: 3, 6: 3, 5: 4}.get(int(interpretation))
    return wanted is None or to_number(value) == wanted + extra


def _is_color_map(value: VmValue, values: Values) -> bool | str:
    """Only an image with a palette has one, with as many colors as its bits can tell apart."""
    if (to_number(values.get(_INTERPRETATION)) == 3) != (value is not None):
        return False
    bits = to_integer(values.get(_BITS_PER_SAMPLE))
    if value is None or len(perl_string(value)) == 6 * 2**bits:
        return True
    return "Invalid count for"


_GPS_VERSION, _GPS_METHOD = r"\d \d \d \d", r"GPS|CELLID|WLAN|MANUAL"
_IS_COLOR_SPACE = _is_one_of(1, 0xFFFF)
# by type of file, directory and tag. ``None`` is for tags that must not exist.
_VALUE_RULES: dict[str, dict[str, dict[int, Rule | None]]] = {
    "JPEG": {
        "ExifIFD": {
            0x9000: _matches(r"\d{4}"),
            0x9101: _exists,
            0xA001: _IS_COLOR_SPACE,
            0xA002: _exists,
            0xA003: _exists,
        },
        "GPS": {0x00: _matches(_GPS_VERSION), 0x1B: _matches(_GPS_METHOD, is_optional=True)},
        "IFD0": {
            **dict.fromkeys((0x100, 0x101, 0x102, 0x103, 0x106, 0x111, 0x115, 0x116, 0x117)),
            **dict.fromkeys((0x11C, 0x201, 0x202, 0x212)),
            0x213: _matches("[12]"),
        },
        "IFD1": {
            **dict.fromkeys((0x100, 0x101, 0x102, 0x106, 0x111, 0x115, 0x116, 0x117)),
            **dict.fromkeys((0x11C, 0x212)),
            0x103: _is_one_of(6),
            0x11A: _exists,
            0x11B: _exists,
            0x128: _matches("[123]"),
            0x201: _exists,
            0x202: _exists,
        },
        "InteropIFD": {},
    },
    "TIFF": {
        "ExifIFD": {
            0x9000: _exists,
            **dict.fromkeys((0x9101, 0x9102, 0xA002, 0xA003)),
            0xA000: _exists,
            0xA001: _IS_COLOR_SPACE,
        },
        "GPS": {0x00: _matches(_GPS_VERSION), 0x1B: _matches(_GPS_METHOD)},
        "IFD0": {
            **dict.fromkeys((0x100, 0x101, 0x111, 0x116, 0x117, 0x11A, 0x11B), _exists),
            0x103: _is_tiff_compression,
            0x106: _matches("[0123]"),
            0x115: _is_number_of_samples,
            0x128: _matches("[123]", is_optional=True),
            0x140: _is_color_map,
            **dict.fromkeys((0x201, 0x202)),
        },
        "InteropIFD": {0x0001: None},
    },
}


@cache
def _rules(name: str) -> dict[str, PerlData]:
    """Return one of Validate.pm's own lookups."""
    value = package_variable(f"Image::ExifTool::Validate::{name}")
    assert isinstance(value, dict)
    return value


def _rule(name: str, key: str) -> dict[str, PerlData]:
    value = _rules(name).get(key)
    return value if isinstance(value, dict) else {}


def _has_right_format(name: str, pattern: str) -> bool:
    return re.search(f"^{pattern}$", name) is not None


# --- dates --------------------------------------------------------------------------------


def _date_problem(value: str) -> str:
    """Source: sub ValidateExifDate."""
    match = _EXIF_DATE_RE.fullmatch(value)
    if match is None:
        return "" if value in _EMPTY_DATES else "Invalid date/time format"
    return _fields_out_of_range(match.groups())


def _xmp_date_problem(value: str) -> str:
    """Source: sub ValidateXMPDate."""
    match = _XMP_DATE_RE.fullmatch(value)
    return "Invalid date/time format" if match is None else _fields_out_of_range(match.groups())


def _fields_out_of_range(fields: tuple[str | None, ...]) -> str:
    wrong = [
        name
        for value, (name, least, most) in zip(fields, _DATE_FIELDS, strict=False)
        if value is not None and not least <= int(value) <= most
    ]
    return f"{'+'.join(wrong)} out of range" if wrong else ""


_CHECKS_OF_VALUES = {
    "ValidateExifDate($val)": _date_problem,
    "ValidateXMPDate($val)": _xmp_date_problem,
}


# --- one file -----------------------------------------------------------------------------


@dataclass(eq=False, slots=True)
class Validator:
    """What the checks of one file have to remember."""

    session: Session
    # names of all directories that were read
    directories: set[str] = field(default_factory=set)
    # tags whose format is wrong already need no other warning: (directory, name)
    wrong_formats: set[tuple[str, str]] = field(default_factory=set)
    # atoms of a QuickTime file, by their path
    atoms: set[str] = field(default_factory=set)

    def check_value(self, tag: FoundTag) -> None:
        """Check a tag's raw value when it is found. Source: sub ValidateRaw."""
        info, value, session = tag.info, tag.raw, self.session
        text = perl_string(value)
        if check := _CHECKS_OF_VALUES.get(info.text("Validate")):
            if problem := check(text):
                session.warn(f"{problem} for {info.table.group(0)}:{info.name}", 1)
        problem = ""
        is_standard = info.table.name == _GPS_TABLE or (
            info.table.name == _EXIF_TABLE and info.tag_id in _rules("exifSpec")
        )
        if is_standard and isinstance(info.print_conv, Lookup):
            printed = session.convert_value(info, value)[1]
            if isinstance(printed, str) and printed.startswith("Unknown ("):
                problem = "Unknown value for"
        if text == "undef":
            problem = "Undefined value for"
        if problem:
            session.warn(f"{problem} {session.text('DIR_NAME')}:{info.name}", 1)

    # --- other formats -----------------------------------------------------------------

    def check_atom(self, tag: str, label: str, size: int, parent: str) -> None:
        """Check an atom by its path. Source: QuickTime.pm, sub ProcessMOV."""
        session = self.session
        if tag == "wide" and size:
            session.warn("Invalid 'wide' atom size")
        path = "-".join([*session.path, tag])
        if session.group1:
            path = path.replace("-Track-", f"-{session.group1}-", 1)
        if path in self.atoms and tag not in _REPEATED_ATOMS and parent not in _LOOSE_PARENTS:
            number = int.from_bytes(tag.encode("latin-1")[:4].ljust(4, b"\0"))
            what = f"index {number}" if number < 255 else f"tag '{label}'"
            path = re.sub(r"-[^-+]\n?$", "", path)
            session.warn(f"Duplicate {what} at {path}")
            if path == "MOV-moov":
                # no more warnings for all that is in it
                self.atoms.clear()
        self.atoms.add(path)

    def check_iptc_length(self, info: TagInfo, length: int) -> None:
        """Source: IPTC.pm, sub ProcessIPTC."""
        match = re.match(r"(.*)\[(\d+)(?:,(\d+))?\]", info.text("Format"))
        name = info.text("Format") if match is None else match[1]
        size = FORMAT_SIZES.get(name, 1)
        least = 1 if match is None else int(match[2])
        most = least if match is None else int(match[3] or least)
        if least * size <= length <= most * size:
            return
        kind = "short" if length < size * least * size else "long"
        limit = str(least * size)
        if least != most:
            limit = f"{least * size} min" if length < least * size else f"{most * size} max"
        self.session.warn(f"IPTC {info.name} too {kind} ({length} bytes; should be {limit})", 1)

    # --- directory entries ------------------------------------------------------------

    def check_entry(
        self,
        table: TagTable,
        tag_id: int,
        info: TagInfo | None,
        directory: str,
        count: int,
        format_name: str,
        *,
        is_certain: bool,
    ) -> None:
        """Check one entry of a directory. Source: sub ValidateExif.

        If it is not ``is_certain``, the entry may have another definition than ``info``.
        """
        if info is None:
            if not self._is_usual_for_type(tag_id) and not _rule("otherSpec", directory):
                self.session.warn(f"Unknown {directory} tag 0x{tag_id:04x}", 1)
            return
        key, label = str(tag_id), f"0x{tag_id:04x} {info.name}"
        formats = _rule("stdFormat", directory) or _rule("stdFormat", "IFD")
        group = info.text("WriteGroup") or table.text("WRITE_GROUP")
        is_exif = table.name == _EXIF_TABLE
        writable = info.has("Writable") or info.has("WriteGroup")
        wrong_place = f"Wrong IFD for {label} (should be {group} not {directory})"
        is_dng_tag = _FIRST_DNG_TAG <= tag_id <= _LAST_DNG_TAG and key not in formats
        if table.name == _GPS_TABLE or (
            is_exif and (key in _rules("exifSpec") or formats.get(key) or is_dng_tag)
        ):
            is_image_directory = re.match(r"(Sub|Profile)?IFD\d*$", directory) is not None
            if (
                group not in {"", directory, "All"}
                and not info.has("OffsetPair")
                and is_image_directory != (re.match(r"(Sub)?IFD\d*$", group) is not None)
                and writable
                and not re.match(r"SRF\d+$", directory)
            ):
                self.session.warn(wrong_place)
            wanted = str(formats.get(key) or "") or info.text("Writable")
            if (
                wanted not in {"", "0"}
                and not _has_right_format(format_name, wanted)
                and not (is_certain and info.has("IsOffset") and format_name not in INTEGER_FORMATS)
            ):
                place = f"{directory} {label}"
                self.session.warn(f"Non-standard format ({format_name}) for {place}")
        elif _rules("stdFormatAnyIFD").get(key):
            if writable and group not in {"", directory}:
                self.session.warn(wrong_place)
        elif not self._is_usual_for_type(tag_id) and (is_exif or info.has("Unknown")):
            if not _rule("otherSpec", directory):
                self.session.warn(f"Non-standard {directory} tag {label}", 1)
        wanted_count = _expected_count(info)
        if wanted_count > 0 and count != wanted_count:
            self.session.warn(f"Non-standard count ({count}) for {directory} {label}")

    def _is_usual_for_type(self, tag_id: int) -> bool:
        """Whether a tag that no specification has is normal in this type of file."""
        usual = _rule("otherSpec", self.session.text("FileType"))
        return "All" in usual or str(tag_id) in usual

    # --- places of images -------------------------------------------------------------

    def check_image_data(
        self, places: dict[str, tuple[TagInfo, str]], values: Values, directory: str, minor: int
    ) -> None:
        """Check where the images of a directory are. Source: sub ValidateOffsetInfo."""
        session = self.session
        tiff_type, file_size = session.text("TIFF_TYPE"), self.file_size()
        if (
            session.fields.get("DontValidateImageData")
            or not file_size
            or tiff_type in _TYPES_WITH_ODD_OFFSETS
            or (
                tiff_type == "MRW"
                and directory == "IFD0"
                and session.text("Model").startswith("DiMAGE A200")
            )
        ):
            return
        self._check_image_size(places, values, directory)
        remaining = {key: places[key] for key in sorted(places)}
        while remaining:
            first = next(iter(remaining))
            info, offsets = remaining.pop(first)
            pair = info.text("OffsetPair")
            if pair not in remaining:
                if not info.has("NotRealPair") and pair != "-1" and not minor:
                    missing = "size" if info.has("IsOffset") else "offset"
                    session.warn(
                        f"{directory}:{info.name} is missing the corresponding {missing} tag"
                    )
                continue
            other, sizes = remaining.pop(pair)
            if other.has("IsOffset"):
                info, offsets, other, sizes = other, sizes, info, offsets
            self._check_places(info, offsets.split(), other, sizes.split(), directory, minor)

    def file_size(self) -> int:
        tag = self.session.tags.get("FileSize")
        return 0 if tag is None else to_integer(tag.raw)

    def _check_places(
        self,
        info: TagInfo,
        offsets: list[str],
        size_info: TagInfo,
        sizes: list[str],
        directory: str,
        minor: int,
    ) -> None:
        warn, file_size = self.session.warn, self.file_size()
        name, size_name = f"{directory}:{info.name}", f"{directory}:{size_info.name}"
        if len(offsets) != len(sizes):
            label = f"{directory} 0x{int(info.tag_id):04x} {info.name}"
            warn(f"Wrong number of values in {label}", minor)
            return
        for offset, size in zip(reversed(offsets), reversed(sizes), strict=True):
            start = to_number(offset)
            end = start + to_number(size)
            if not start:
                warn(f"{name} is zero", minor)
            if start == end:
                warn(f"{size_name} is zero", minor)
            if end <= file_size:
                continue
            if start < file_size:
                warn(f"{name}+{size_info.name} runs past end of file", minor)
            elif start == _INVALID_OFFSET:
                warn(f"{name} is invalid (0xffffffff)", minor)
            else:
                warn(f"{name} is past end of file", minor)
            return

    def _check_image_size(
        self, places: dict[str, tuple[TagInfo, str]], values: Values, directory: str
    ) -> None:
        """Compare the size of an image without compression with its dimensions.

        Source: WriteExif.pl, sub ValidateImageData.
        """
        width, height = values.get(_IMAGE_WIDTH), values.get(_IMAGE_HEIGHT)
        compression = values.get(_COMPRESSION)
        stored = places.get(str(_STRIP_SIZES)) or places.get(str(_TILE_SIZES))
        if perl_string(compression) not in {"", "1"} or stored is None:
            return
        if not to_number(width) or not to_number(height):
            return
        session = self.session
        file_type = session.text("FILE_TYPE")
        minor = int(bool(session.text("DOC_NUM")) or file_type != "TIFF")
        samples = perl_string(values.get(_SAMPLES_PER_PIXEL) or 1)
        count = to_integer(samples)
        if count > MOST_SAMPLES:
            session.warn("Invalid SamplesPerPixel")
            return
        given = perl_string(values.get(_BITS_PER_SAMPLE) or "").split() or ["1"] * count
        bits = [to_number(item) for item in given]
        if len(bits) != count:
            if file_type != "EPS" or len(bits) != 1:
                ending = "" if samples == "1" else "s"
                session.warn(
                    f"{directory} BitsPerSample should have {samples} value{ending}", minor
                )
            bits += bits[:1] * (count - len(bits))
            for item in bits:
                if item != bits[0]:
                    session.warn(f"{directory} BitsPerSample values are different", minor)
                if not 1 <= item <= _MAX_BITS_PER_SAMPLE:
                    session.warn(f"Invalid {directory} BitsPerSample value", minor)
        total = sum(to_integer(item) for item in stored[1].split())
        expected = int((to_number(width) * to_number(height) * sum(bits) + 7) // 8)
        if expected == total or session.text("TIFF_TYPE") in _TYPES_WITH_ODD_SIZES:
            return
        kind = "Under" if expected > total else "Over"
        extent = f"{total} bytes, but expected {expected}"
        session.warn(f"{kind}sized {directory} {stored[0].name} ({extent})", int(expected < total))

    # --- at the end of the file -------------------------------------------------------

    def finish(self) -> None:
        """Check what the file as a whole must have. Source: sub FinishValidate."""
        session = self.session
        file_type = session.text("FILE_TYPE")
        if file_type == "TIFF":
            file_type = session.text("TIFF_TYPE")
        for directory, rules in _VALUE_RULES.get(file_type, {}).items():
            if directory in self.directories:
                self._check_directory(file_type, directory, rules)
        self._check_extension(file_type)
        if session.fast_level:
            session.warn("Validation incomplete because FastScan option used")
        if session.is_requested("Validate"):
            session.add_extra_tag("Validate", self._summary())

    def _check_directory(
        self, file_type: str, directory: str, rules: dict[int, Rule | None]
    ) -> None:
        session = self.session
        values: Values = {}
        names: dict[int, str] = {}
        version_tag, versions = next(iter(_rule("verCheck", directory).items()), ("", None))
        version = self._version(version_tag)
        for key in sorted(session.tags):
            tag = session.tags[key]
            if tag.group1 != directory or tag.document or not tag.info.tag_id.isdigit():
                continue
            tag_id = int(tag.info.tag_id)
            values[tag_id], names[tag_id] = tag.raw, tag.info.name
            introduced = versions.get(tag.info.tag_id) if isinstance(versions, dict) else None
            if not version or not isinstance(introduced, str) or introduced == "1":
                continue
            if version < int(introduced):
                is_gps = version_tag == "GPSVersionID"
                shown = ".".join(introduced) if is_gps else f"{int(introduced):04}"
                session.warn(
                    f"{directory} tag 0x{tag_id:04x} {tag.info.name} "
                    f"requires {version_tag} {shown} or higher"
                )
        # once a tag that is not allowed was found, all other problems are minor, too
        minor = 0
        for tag_id, rule in sorted(rules.items()):
            value = values.get(tag_id)
            before = after = ""
            if rule is not None:
                result = rule(value, values)
                if result is True:
                    continue
                missing = f"Missing required {file_type}"
                before = result or (missing if value is None else "Invalid value for")
                before += " "
            elif value is None:
                continue
            else:
                after, minor = f" is not allowed in {file_type}", 1
            name = names.get(tag_id) or _name_of(directory, tag_id)
            if (directory, name) not in self.wrong_formats:
                session.warn(f"{before}{directory} tag 0x{tag_id:04x} {name}{after}", minor)

    def _version(self, name: str) -> int:
        """Return the version of a specification as a number, or 0."""
        tag = self.session.tags.get(name)
        digits = "" if tag is None else re.sub(r"[^0-9]", "", perl_string(tag.raw))
        return int(digits) if len(digits) == 4 else 0

    def _check_extension(self, file_type: str) -> None:
        file_name = self.session.tags.get("FileName")
        name = "" if file_name is None else perl_string(file_name.raw)
        extension = name.rpartition(".")[2].upper() if "." in name else ""
        types = types_of_extension("TIFF" if extension == "TIF" else extension)
        shown = self.session.tags.get("FileTypeExtension")
        usual = "" if shown is None else perl_string(shown.raw)
        # an extension for files of several types stands for itself
        expected = types[0] if len(types) == 1 else extension
        if not types or expected == file_type or usual in {"", extension}:
            return
        if not is_alias_of_extension(extension, usual):
            self.session.warn(f"File has wrong extension (should be {usual}, not {extension})")

    def _summary(self) -> str:
        """Return the numbers of errors, warnings and minor warnings."""
        found = {
            name: [tag for tag in self.session.tags.values() if tag.info.name == name]
            for name in ("Error", "Warning")
        }
        texts = [perl_string(tag.raw).lower() for tag in found["Warning"]]
        minor = [text for text in texts if text.startswith("[minor]")]
        return f"{len(found['Error'])} {len(found['Warning'])} {len(minor)}"


@dataclass(eq=False, slots=True)
class DirectoryCheck:
    """Checks one directory of the kind that EXIF has. Source: Exif.pm, sub ProcessExif.

    Only its images are checked if it is not ``is_strict``, as in maker notes.
    """

    validator: Validator
    is_strict: bool
    # of the tags in ``VALUES_FOR_SIZES``
    values: Values = field(default_factory=dict)
    # where values are: start, size and label
    _spans: list[tuple[int, int, str]] = field(default_factory=list)
    _last_id: int = -1

    def check_entry(
        self,
        table: TagTable,
        tag_id: int,
        info: TagInfo | None,
        directory: str,
        count: int,
        format_name: str,
        *,
        is_certain: bool,
    ) -> None:
        if self.is_strict:
            if tag_id <= self._last_id:
                self.validator.session.warn(f"Entries in {directory} are out of order")
            self.validator.check_entry(
                *(table, tag_id, info, directory, count, format_name), is_certain=is_certain
            )

    def is_valid_offset(
        self, directory: Directory, end: int, offset: int, size: int, label: str
    ) -> bool:
        """Check where a value is. ``end`` is that of the entries in the directory's data."""
        if not self.is_strict:
            return True
        warn, after = self.validator.session.warn, offset + size
        if offset & 1:
            warn(f"Odd offset for {label}", 1)
        if offset < 8 or after > max(len(directory.data), self.validator.file_size()):
            warn(f"Invalid offset for {label}")
            return False
        name = label.partition(" ")[2]
        first, last = directory.start, end + 4
        if after > first + directory.data_position and offset < last + directory.data_position:
            warn(f"Value for {label} overlaps IFD")
        for other, other_size, other_name in self._spans:
            if other < after and other + other_size > offset:
                warn(f"Value for {label} overlaps {other_name}")
        self._spans.append((offset, size, name))
        return True

    def check_order(self, tag_id: int, name: str, directory: str) -> None:
        if self.is_strict and tag_id <= self._last_id:
            label = f"0x{tag_id:04x}" + (f" {name}" if name else "")
            if tag_id == self._last_id:
                self.validator.session.warn(f"Duplicate tag {label} in {directory}")
            else:
                self.validator.session.warn(f"Tag ID {label} out of sequence in {directory}")
        self._last_id = tag_id

    def note_wrong_format(self, directory: str, name: str) -> None:
        self.validator.wrong_formats.add((directory, name))

    def check_image_data(self, places: dict[str, tuple[TagInfo, str]], directory: str) -> None:
        minor = int(not self.is_strict)
        self.validator.check_image_data(places, self.values, directory, minor)


def _expected_count(info: TagInfo) -> int:
    """Return how many values an entry should have, in the format in which it is written."""
    count = int(info.text("Count") or 0)
    read, written = info.text("Format"), info.text("Writable")
    if count and read in FORMAT_NUMBERS and written in FORMAT_NUMBERS:
        count = int(count * FORMAT_SIZES[read] / FORMAT_SIZES[written])
    return count


def _name_of(directory: str, tag_id: int) -> str:
    entries = tag_table(_GPS_TABLE if directory == "GPS" else _EXIF_TABLE).tags(str(tag_id))
    return entries[0].name if entries else "<unknown>"


# --- XMP ----------------------------------------------------------------------------------

_ENVELOPE_RE = re.compile(r"x:x[ma]pmeta\n?")
_DESCRIPTION_RE = re.compile(r"rdf:Description( |$)")
_LIST_RE = re.compile(r"rdf:(Bag|Seq|Alt)\n?")


def start_xmp_check(session: Session) -> XmpCheck | None:
    """Return the checks for a packet, unless it belongs to a document inside the file."""
    return None if session.text("DOC_NUM") else XmpCheck(session)


@dataclass(eq=False, slots=True)
class XmpCheck:
    """Checks the properties and namespaces of one XMP packet."""

    session: Session
    about: str = ""
    _properties: set[str] = field(default_factory=set)
    # by the path of a list of alternatives
    _languages: dict[str, set[str]] = field(default_factory=dict)
    # whether a prefix is defined now. Those not here never were.
    _prefixes: dict[str, bool] = field(default_factory=dict)
    # for each open element: the prefixes that it uses, and those that it defines
    _open: list[tuple[set[str], set[str]]] = field(default_factory=list)

    def start_element(self) -> None:
        self._open.append((set(), set()))

    def use(self, prefix: str) -> None:
        self._open[-1][0].add(prefix)

    def define(self, prefix: str) -> None:
        if not self._prefixes.get(prefix):
            self._prefixes[prefix] = True
            self._open[-1][1].add(prefix)

    def end_element(self) -> None:
        used, defined = self._open.pop()
        for prefix in sorted(used):
            if self._prefixes.get(prefix) or prefix == "xml":
                continue
            if prefix in self._prefixes:
                self.session.warn(f"XMP namespace {prefix} is used out of scope")
            else:
                self.session.warn(f"Undefined XMP namespace: {prefix}")
            # one warning is enough
            self._prefixes[prefix] = True
        self._prefixes |= dict.fromkeys(defined, False)

    def check_about(self, value: str) -> None:
        if not self.about:
            self.about = value
        elif self.about != value:
            self.session.warn("Different 'rdf:about' attributes")

    def check_boolean(self, value: str, name: str) -> None:
        # Perl reads the patterns of ExifTool like this
        if value.startswith("True") or re.search(r"False$", value):
            return
        if value.startswith("true") or re.search(r"false$", value):
            self.session.warn(f"Boolean value for {name} should be capitalized", 1)
        else:
            self.session.warn(f'Boolean value for {name} should be "True" or "False"', 1)

    def check_property(self, path: list[str], language: str | None = None) -> None:
        """Check a property by its path. Source: sub ValidateProperty."""
        if len(path) <= 2:
            return
        is_enclosed = path[1] == "rdf:RDF" and _DESCRIPTION_RE.search(path[2])
        if not (_ENVELOPE_RE.fullmatch(path[0]) and is_enclosed):
            if path[0] != "rdf:RDF" or not _DESCRIPTION_RE.search(path[1]):
                self.session.warn(f"Improperly enclosed XMP property: {'/'.join(path)}")
            return
        if len(path) == 3:
            return
        if _LIST_RE.fullmatch(path[-1]):
            self.session.warn(f"Ignored empty {path[-1]} list for {path[-2]}", 1)
            return
        if path[-2] == "rdf:Alt" and language and len(path) >= 5:
            parent = "/".join(path[3:-2])
            known = self._languages.setdefault(parent, set())
            if language in known:
                self.session.warn(f"Duplicate language ({language}) in lang-alt list: {parent}")
            known.add(language)
        found = _QUALIFIED_RE.match(path[-1] if path[-1] != "rdf:li" else path[-3])
        if found and found[1] in _COMPLETE_NAMESPACES:
            known_ids = tag_table(f"Image::ExifTool::XMP::{found[1]}").tag_ids
            if found[2] not in known_ids:
                self.session.warn(f"Non-standard XMP property: {found[0]}")
        name = "/".join(path[3:])
        if name in self._properties:
            self.session.warn(f"Duplicate XMP property: {name}")
        self._properties.add(name)
