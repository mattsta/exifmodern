"""The functions that expressions in tag tables may call.

There are three sources, in this order: Python ports with exact ExifTool names, methods of
the ExifTool object (``$self->Decode``), and exported Perl source that the VM runs.
"""

from __future__ import annotations

lazy import math
lazy import re
lazy import struct
lazy from collections.abc import Callable, Sequence
lazy from functools import cache, partial

lazy from exifmodern.exiftool_compat.core import (
    convert_unix_time,
    get_unix_time,
    time_zone_string,
)
lazy from exifmodern.exiftool_compat.gps import gps_to_dms
lazy from exifmodern.exiftool_compat.id3 import print_genre
lazy from exifmodern.exiftool_compat.tiff import make_tiff_header
lazy from exifmodern.exiftool_compat.time_shift import TimeShiftError, shift_time
lazy from exifmodern.exiftool_compat.xmp import convert_xmp_date
lazy from exifmodern.geolocation.database import GeolocationError, city_database
lazy from exifmodern.geolocation.search import CitySearch, Limits
lazy from exifmodern.perl_text import upper_first
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.external_functions import (
    ExternalFunctionError,
    ExternalFunctionSignature,
    ExternalHashReference,
    ExternalScalar,
    ExternalScalarReference,
    ExternalValue,
    FunctionRegistry,
)
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.builtins import (
    BUILTIN_FUNCTIONS,
)
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ArrayReferenceValue,
    VmValue,
)
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import (
    to_integer,
    to_number,
)
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.convert import external_from_vm
lazy from exifmodern.safe_expression.vm import perl_string, perl_truthy
lazy from exifmodern.table_engine.charsets import decode_text, is_in_other_order
lazy from exifmodern.table_engine.exif_directory import is_plausible_directory
lazy from exifmodern.table_engine.expressions import (
    CURRENT_CONTEXT,
    ExpressionContext,
    ExpressionError,
    evaluate,
)
lazy from exifmodern.table_engine.lens_id import print_lens_id, print_xmp_lens_id
lazy from exifmodern.table_engine.numbers import is_rational, rationalize, words
lazy from exifmodern.table_engine.perl_warnings import WARNING_CHECK, warning_for
lazy from exifmodern.table_engine.tables import (
    perl_function_names,
    perl_function_source,
    user_changes,
)
lazy from exifmodern.table_engine.user_functions import (
    days_in_month,
    file_type_description,
    time_now,
)
lazy from exifmodern.table_engine.values import get_integer, read_value
lazy from exifmodern.table_engine.vendor_functions import VENDOR_FUNCTIONS
lazy from exifmodern.table_engine.xmp import decode_base64
lazy from exifmodern.write_engine.functions import WRITE_FUNCTIONS

_MAX_ARGUMENTS = 1000
_PRINTABLE_LENGTH = 60
_TEXT_HEADER_LENGTH = 8
_LARGEST_RATIONAL = 0x7FFFFFFF


@cache
def engine_functions(*, for_writing: bool) -> FunctionRegistry:
    """Return what expressions can call. Those of the write engine are slow to load."""
    registry = FunctionRegistry()
    methods = {**_METHODS, **VENDOR_FUNCTIONS, **(WRITE_FUNCTIONS if for_writing else {})}
    for name, (handler, minimum, maximum) in methods.items():
        registry.register_reference(
            name, handler, minimum_arguments=minimum, maximum_arguments=maximum, replace=True
        )
    registry.register(
        ExternalFunctionSignature(
            perl_name="ReadValue",
            vm_function="ReadValue",
            minimum_arguments=3,
            maximum_arguments=5,
            kind="reference",
            handler=_read_value,
            implicit_inputs=("$byte_order",),
        )
    )
    registry.register_list("Rationalize", _rationalize, minimum_arguments=1, maximum_arguments=2)
    for name, function in (("Geolocate", _geolocate), ("GetEntry", _city)):
        full = f"Image::ExifTool::Geolocation::{name}"
        registry.register_list(full, function, minimum_arguments=1, maximum_arguments=2)
    changes = user_changes()
    of_user = set() if changes is None else {*changes.names("Support", "functions")}
    for name in of_user:
        # nobody knows whether these return one value or several
        registry.register_list(
            name,
            partial(_run_user_function, name),
            minimum_arguments=0,
            maximum_arguments=_MAX_ARGUMENTS,
        )
    for name in sorted(perl_function_names()):
        if name not in registry and name not in BUILTIN_FUNCTIONS:
            registry.register_reference(
                name,
                partial(_run_perl_function, name),
                minimum_arguments=0,
                maximum_arguments=_MAX_ARGUMENTS,
            )
    return registry


def _run_perl_function(name: str, arguments: list[ExternalValue]) -> ExternalValue:
    try:
        value = evaluate(CURRENT_CONTEXT.get(), perl_function_source(name), {"@_": arguments})
    except ExpressionError as error:
        raise ExternalFunctionError(f"{name}: {error}") from error
    if isinstance(value, list) and len(value) != 1:
        return tuple(external_from_vm(item) for item in value)
    # a list of one item is that item where Perl wants a single value
    return external_from_vm(value[0] if isinstance(value, list) else value)


def _run_user_function(name: str, arguments: list[ExternalValue]) -> ExternalValue:
    value = _run_perl_function(name, arguments)
    return value if isinstance(value, tuple) else (value,)


def _days_in_month(values: list[ExternalValue]) -> ExternalValue:
    month, year = (to_integer(_text(value)) for value in values)
    return days_in_month(month, year)


def _text(value: ExternalValue) -> str:
    if isinstance(value, ExternalScalarReference):
        return perl_string(value.value)
    if value is None or isinstance(value, (str, int, float)):
        return perl_string(value)
    raise ExternalFunctionError("Expected text")


def _session() -> ExpressionContext:
    return CURRENT_CONTEXT.get()


def _options(values: list[ExternalValue]) -> ExternalValue:
    """Return an option. With a value, set it, and return the one before. Source: sub Options."""
    session, name = _session(), _text(values[0])
    if len(values) < 2:
        return session.option(name)
    value = None if values[1] is None else _text(values[1])
    if name == "UserParam" and value is not None and "=" not in value:
        # this only asks for a value of the user
        return session.option(f"UserParam:{value.lower()}")
    return session.set_option(name, value)


def _group_of_tag(values: list[ExternalValue]) -> ExternalValue:
    """Source: ../exiftool/lib/Image/ExifTool.pm, sub GetGroup, for a tag that was found."""
    family = to_integer(_text(values[1])) if len(values) > 1 else 0
    return _session().group_of_tag(_text(values[0]), family)


def _geolocate(values: list[ExternalValue]) -> ExternalValue:
    """Source: Geolocation.pm, sub Geolocate. Each city is a list: number, distance, bearing."""
    session = _session()
    search = CitySearch(city_database(str(session.option("GeoDir") or "")))
    try:
        found = search.find(_text(values[0]), Limits())
    except GeolocationError as error:
        session.warn(str(error))
        return ()
    places: Sequence[tuple[str | int, ...]] = found.distances or [()] * len(found.cities)
    return tuple((city, *place) for city, place in zip(found.cities, places, strict=True))


def _city(values: list[ExternalValue]) -> ExternalValue:
    """Source: Geolocation.pm, sub GetEntry."""
    language = _text(values[1]) if len(values) > 1 else ""
    city = city_database(str(_session().option("GeoDir") or "")).city(
        to_integer(_text(values[0])), language
    )
    return (
        *(city.name, city.region, city.subregion, city.country_code, city.country),
        *(city.time_zone, city.feature_code, city.population, city.latitude, city.longitude),
    )


# the templates of Perl's unpack that functions such as Get32s use, as Python has them
_UNPACKED = {"c": "b", "C": "B", "s": "h", "S": "H", "l": "i", "L": "I", "f": "f", "d": "d"}


def _unpack_number(template: str, reference: ExternalValue, position: int) -> ExternalValue:
    kind = _UNPACKED.get(template)
    if kind is None or not isinstance(reference, ExternalScalarReference):
        raise ExternalFunctionError(f"Unsupported number format: {template}")
    order = "<" if _session().byte_order == "II" else ">"
    data = _text(reference).encode("latin-1")[position:]
    size = struct.calcsize(kind)
    if len(data) < size:
        return None
    number: int | float = struct.unpack_from(order + kind, data)[0]
    return number


def _unpack_swapped(values: list[ExternalValue]) -> ExternalValue:
    """Source: ../exiftool/lib/Image/ExifTool.pm, sub DoUnpack."""
    return _unpack_number(_text(values[1]), values[2], to_integer(_text(values[3])))


def _unpack_standard(values: list[ExternalValue]) -> ExternalValue:
    """Source: ../exiftool/lib/Image/ExifTool.pm, subs DoUnpackStd and DoUnpackDbl.

    ExifTool looks for the byte order in private variables, which our copy of its code cannot see.
    """
    position = to_integer(_text(values[2])) if len(values) > 2 else 0
    return _unpack_number(_text(values[0]), values[1], position)


def _decode(values: list[ExternalValue]) -> ExternalValue:
    if values[0] is None:
        return None
    charset = _text(values[1]) if len(values) > 1 else ""
    order = _text(values[2]) if len(values) > 2 else ""
    own_order = _session().byte_order
    is_known = order != "Unknown"
    try:
        return decode_text(
            _text(values[0]),
            charset or "UTF8",
            order if order and is_known else own_order,
            guess_order=not is_known,
        )
    except LookupError as error:
        raise ExternalFunctionError(f"Unsupported character set: {charset}") from error


def _end(name: str, _values: list[ExternalValue]) -> ExternalValue:
    """Source: ../exiftool/exiftool, subs End and EndDir, for the option -if."""
    _session().called_ends.add(name)
    return 1


def _warn(values: list[ExternalValue]) -> ExternalValue:
    _session().warn(_text(values[0]), int(_text(values[1]) or 0) if len(values) > 1 else 0)
    return 1


def _hear(values: list[ExternalValue]) -> ExternalValue:
    _session().heard = "".join(map(_text, values))
    return 1


def _hear_perl(values: list[ExternalValue]) -> ExternalValue:
    session = _session()
    if (warning := warning_for(values, session.known_texts)) is not None:
        session.heard = warning
    return None


def _read_value(values: list[ExternalValue]) -> ExternalValue:
    """Source: ../exiftool/lib/Image/ExifTool.pm, sub ReadValue. The byte order comes last."""
    data, offset, name, *rest, order = values
    count, size = [*rest, None, None][:2]
    content, start = _text(data).encode("latin-1"), int(_text(offset))
    value, _rational = read_value(
        content,
        start,
        _text(name),
        None if count is None else int(_text(count)),
        len(content) - start if size is None else int(_text(size)),
        "II" if _text(order) == "II" else "MM",
    )
    return value


def _convert_exif_text(values: list[ExternalValue]) -> ExternalValue:
    """Source: ../exiftool/lib/Image/ExifTool/Exif.pm, sub ConvertExifText."""
    text = _text(values[1])
    if len(text) < _TEXT_HEADER_LENGTH:
        return values[1]
    header, text = text[:_TEXT_HEADER_LENGTH], text[_TEXT_HEADER_LENGTH:]
    session = _session()
    name = next((_text(value) for value in values[2:] if _text(value) not in {"", "1"}), "")
    if spaced := re.fullmatch(r"(ASCII|UNICODE|JIS)?\0* \0*", header):
        place = f" for {_text(values[3]) if len(values) > 3 else ''}".removesuffix(" for ")
        session.warn_if_validating(
            f"{spaced[1] or 'Undefined'} text header{place} has spaces instead of nulls"
        )
    is_swapped, kind = False, ""
    if re.match(r"(ASCII)?(\0|[\0 ]+$)", header):
        text = text.partition("\0")[0]
    elif re.match(r"UNICODE[\0 ]$", header):
        is_swapped, kind = is_in_other_order(text, session.byte_order), " UNICODE"
        text = decode_text(text, "UTF16", session.byte_order, guess_order=True)
    elif re.match(r"JIS[\0 ]{5}$", header):
        is_swapped, kind = is_in_other_order(text, session.byte_order, "JIS"), " JIS"
        text = decode_text(text, "JIS", session.byte_order, guess_order=True)
    else:
        session.warn(f"Invalid EXIF text encoding{f' for {name}' if name else ''}")
        text = header + text
    if is_swapped:
        place = f" {_text(values[3])}" if len(values) > 3 else ""
        session.warn_if_validating(f"Wrong byte order for EXIF{place}{kind} text")
    return text.rstrip(" ")


def _scalars(values: list[ExternalValue]) -> list[ExternalScalar]:
    """Return arguments for a function of ``exiftool_compat``. It does not get objects."""
    return [
        value if value is None or isinstance(value, (str, int, float)) else None for value in values
    ]


def _convert_date_time(values: list[ExternalValue]) -> ExternalValue:
    return None if values[0] is None else _session().shown_date(_text(values[0]))


def _convert_unix_time(values: list[ExternalValue]) -> ExternalValue:
    session, arguments = _session(), _scalars(values)
    digits = session.option("SystemTimeRes")
    if len(arguments) < 3 and digits:
        arguments = [arguments[0], arguments[1] if len(arguments) > 1 else None, digits]
    keeps_utc = session.option("KeepUTCTime") not in {None, "", "0"}
    return convert_unix_time(arguments, keeps_utc=keeps_utc)


def _get_unix_time(values: list[ExternalValue]) -> ExternalValue:
    return get_unix_time(_scalars(values))


def _rationalize(values: list[ExternalValue]) -> ExternalValue:
    """Source: Writer.pl, sub Rationalize. Text that is no number counts as zero."""
    text, *more = _scalars(values)
    text = perl_string(text)
    if text not in {"inf", "undef"} and not is_rational(text):
        text = perl_string(to_number(text))
    limit = to_integer(more[0]) if more else 0
    return rationalize(text, limit or _LARGEST_RATIONAL)


def _time_zone_string(values: list[ExternalValue]) -> ExternalValue:
    return time_zone_string(_scalars(values)[0])


def _to_dms(values: list[ExternalValue]) -> ExternalValue:
    if _session().uses_warnings and values[1] != "":
        compares = len(values) > 3 or (len(values) > 2 and _text(values[2]) == "3")
        _hear_perl(["number", "numeric lt (<)" if compares else "abs", "$val", values[1]])
    return gps_to_dms(_scalars(values), str(_session().option("CoordFormat") or ""))


def _printable(values: list[ExternalValue]) -> ExternalValue:
    """Source: ../exiftool/lib/Image/ExifTool.pm, sub Printable."""
    if values[0] is None:
        return "(undef)"
    if isinstance(values[0], ExternalScalarReference):
        return f"(Binary data {len(_text(values[0]))} bytes)"
    text = re.sub(r"[\x01-\x1f\x7f-\xff]", ".", _text(values[0])).replace("\0", "")
    limit = int(_text(values[1])) if len(values) > 1 else _PRINTABLE_LENGTH
    limit = max(limit, 20) if limit else len(text)
    return text if len(text) <= limit else f"{text[: limit - 6]}[snip]"


def _set_arw(values: list[ExternalValue]) -> ExternalValue:
    """Source: ../exiftool/lib/Image/ExifTool/Sony.pm, sub SetARW.

    Tells whether a SubIFD entry really is one. In A100 files it points to the raw data.
    """
    session = _session()
    session.update_field(["TIFF_TYPE"], "ARW")
    session.override_file_type("ARW")
    pointer = _text(values[1]).encode("latin-1")
    if session.text("Model") != "DSLR-A100" or len(pointer) != 4:
        return 1
    offset = get_integer(pointer, 0, 4, session.byte_order)
    return int(is_plausible_directory(session.file, offset, session.byte_order, in_order=False))


def _canon_firmware(values: list[ExternalValue]) -> ExternalValue:
    """Find the versions of the firmware and of the MPU in the CameraInfo of a Canon camera.

    Tags have other places in other versions. The third argument tells which set of places goes
    with a version, by the position of its text. Source: Canon.pm, sub FindFirmVer.
    """
    found = _CANON_FIRMWARE_RE.search(_text(values[1]))
    if found is None:
        return None
    position = found.start()
    if len(values) > 2 and isinstance(places := values[2], ExternalHashReference):
        session = _session()
        session.update_field(["CanonFirmVer"], found[1])
        known = places.get(str(position))
        if known is None:
            session.warn("Unrecognized CameraInfo firmware version")
        session.update_field(["CanonFirm"], 0 if known is None else _text(known))
    return f"{found[1]} {found[2]} at offset 0x{position:x}"


_CANON_FIRMWARE_RE = re.compile(
    r"(\d+\.\d+\.\d+)[ \0]([0-9A-F]{2}(?:[.(][.)a-zA-Z0-9]+)?)", re.ASCII
)


def _print_lens_id(values: list[ExternalValue]) -> ExternalValue:
    session = _session()
    names = session.lens_types()

    def warn(text: str) -> None:
        if session.uses_warnings:
            session.heard = text

    return print_lens_id(session.text("Make"), session.text("Model"), names, values[1:], warn)


def _print_xmp_lens_id(values: list[ExternalValue]) -> ExternalValue:
    session = _session()
    return print_xmp_lens_id(session.text("Make"), session.text("Model"), values[1:])


def _override_file_type(values: list[ExternalValue]) -> ExternalValue:
    file_type, mime_type, usual = [*map(_text, values), "", ""][:3]
    _session().override_file_type(file_type, mime_type, usual or None)
    return None


def _set_priority_directory(_values: list[ExternalValue]) -> ExternalValue:
    _session().set_priority_directory()
    return None


def _validate_image(values: list[ExternalValue]) -> ExternalValue:
    image = _session().valid_image(_text(values[0]), _text(values[1]))
    return None if image is None else ExternalScalarReference(image)


def _decode_base64(values: list[ExternalValue]) -> ExternalValue:
    return ExternalScalarReference(decode_base64(_text(values[0])))


def _found_tag(values: list[ExternalValue]) -> ExternalValue:
    value = values[1]
    if isinstance(value, ExternalScalarReference) or not isinstance(value, (str, int, float)):
        value = _text(value)
    return _session().add_extra_tag(_text(values[0]), value)


def _print_genre(values: list[ExternalValue]) -> ExternalValue:
    return print_genre(_scalars(values)[0])


def _convert_xmp_date(values: list[ExternalValue]) -> ExternalValue:
    return convert_xmp_date(_scalars(values))


def _film_duration(values: list[ExternalValue]) -> ExternalValue:
    """Return the length of an AVI film in seconds. A long one has several parts.

    Source: RIFF.pm, sub CalcDuration. The number of frames in the header is that of all tracks
    together, so if it is two or three times that of the video, the video counts.
    """
    session, total, part = _session(), 0.0, 0
    rate, count, video_rate, video_count = [*_scalars(values)[1:], None, None][:4]
    while True:
        duration = _quotient(count, rate) if perl_truthy(rate) else 0.0
        if perl_truthy(video_rate) and perl_truthy(video_count):
            video_duration = _quotient(video_count, video_rate)
            if 1.9 < _quotient(duration, video_duration) < 3.1:
                duration = video_duration
        total += duration
        part += 1
        found = [
            _scalar(session.raw_value_in_document(name, part, group)) for name, group in _FILM_TAGS
        ]
        if part > session.document_count or found[0] is None or found[1] is None:
            return total
        rate, count, video_rate, video_count = found


_FILM_TAGS = (
    ("FrameRate", "RIFF"),
    ("FrameCount", "RIFF"),
    ("VideoFrameRate", ""),
    ("VideoFrameCount", ""),
)


def _quotient(first: ExternalScalar, second: ExternalScalar) -> float:
    divisor = to_number(second)
    if not divisor:
        raise ExternalFunctionError("Illegal division by zero")
    return to_number(first) / divisor


def _scalar(value: VmValue) -> ExternalScalar:
    return value if isinstance(value, (str, int, float)) else None


def _samsung_crypt(values: list[ExternalValue]) -> ExternalValue:
    """Encrypt or decrypt numbers. Source: Samsung.pm, sub Crypt.

    A salt tells where in the key to begin, and with a minus sign to subtract. Several are for
    the parts of an array, whose first number is the size of a part.
    """
    entry = values[2]
    key = _session().field(("EncryptionKey",))
    if not isinstance(key, ArrayReferenceValue) or not isinstance(entry, ExternalHashReference):
        return None
    limits = _SAMSUNG_LIMITS.get(_text(entry.get("Writable")) or _text(entry.get("Format")))
    if limits is None:
        return None
    least, most = limits
    codes = [to_number(item) for item in key.values]
    items = words(_text(values[1]))
    salts = [_text(value) for value in values[3:]]
    next_part = int(len(salts) > 1)
    start = salt = 0
    for index in range(next_part, len(items)):
        if index == next_part:
            sign = -1 if salts[0].startswith("-") else 1
            start, salt = index, to_integer(salts.pop(0).removeprefix("-"))
            next_part += to_integer(items[0]) if salts else 0
        number = to_number(items[index]) + sign * codes[(salt + index - start) % len(codes)]
        if sign > 0 and number > most:
            number -= most - least + 1
        elif sign < 0 and number < least:
            number += most - least + 1
        items[index] = perl_string(number)
    return " ".join(items)


_SAMSUNG_LIMITS = {
    "int16u": (0, 0xFFFF),
    "int32u": (0, 0xFFFFFFFF),
    "int16s": (-0x8000, 0x7FFF),
    "int32s": (-0x80000000, 0x7FFFFFFF),
}


def _next_tag_key(values: list[ExternalValue]) -> ExternalValue:
    name, _, number = _text(values[0]).removesuffix(")").partition(" (")
    key = f"{name} ({int(number or 0) + 1})"
    return None if _session().value_of(key) is None else key


def _get_value(values: list[ExternalValue]) -> ExternalValue:
    form = _text(values[1]) if len(values) > 1 else ""
    if form not in {"", "PrintConv", "ValueConv"}:
        raise ExternalFunctionError(f"GetValue does not support {form}")
    is_raw = form == "ValueConv" or (not form and str(_session().option("PrintConv")) == "0")
    value = _session().value_of(_session().key_of(_text(values[0])), is_printed=not is_raw)
    if value is None:
        return None
    return perl_string(value[-1] if isinstance(value, list) else value)


def _format_date(values: list[ExternalValue]) -> ExternalValue:
    """Source: Writer.pl, sub DateFmt. The first argument is ``$_``."""
    if values[0] is None:
        return None
    shown = _session().shown_date(_text(values[0]), _text(values[1]))
    if shown is None:
        _session().heard = "Error converting date/time"
    return shown


def _without_duplicates(values: list[ExternalValue]) -> ExternalValue:
    """Source: Writer.pl, sub NoDups. The first argument is ``$_``."""
    text = _text(values[0])
    separator = str(_session().option("ListSep") or ", ")
    kept = separator.join(dict.fromkeys(text.split(separator)))
    has_to_change = len(values) > 1 and _text(values[1]) not in {"", "0"}
    return None if has_to_change and kept == text else kept


def _shift_time(values: list[ExternalValue]) -> ExternalValue:
    """Return a date after a shift. Source: Shift.pl, sub ShiftTime with one argument."""
    text = _text(values[0])
    try:
        return shift_time(text, _text(values[1]))
    except TimeShiftError:
        # a format does not look at the message that ExifTool returns
        return text


def _make_tag_name(values: list[ExternalValue]) -> ExternalValue:
    """Source: ../exiftool/lib/Image/ExifTool.pm, sub MakeTagName."""
    name = re.sub(r"[^-_a-zA-Z0-9]", "", _text(values[0]))
    name = upper_first(name)
    return f"Tag{name}" if len(name) < 2 or name[0] in "-0123456789" else name


def _set_tags(values: list[ExternalValue]) -> ExternalValue:
    """Return an image with tags of the file. Source: Writer.pl, sub SetTags."""
    image, *names = map(_text, values)
    write = _session().write_image
    return image if write is None else write(image, names)


def _add_units(values: list[ExternalValue]) -> ExternalValue:
    """Source: ../exiftool/lib/Image/ExifTool/GoPro.pm, sub AddUnits."""
    units = _session().units
    names = units if isinstance(units, list) else [] if units is None else [units]
    numbers = words(_text(values[1]))
    if len(names) != len(numbers):
        return values[1]
    pairs = zip(numbers, map(perl_string, names), strict=True)
    return " ".join(f"{number} {name}" if name else number for number, name in pairs)


def _flir_image_type(values: list[ExternalValue]) -> ExternalValue:
    """Keep an image as a file of its own, and return its type.

    Source: ../exiftool/lib/Image/ExifTool/FLIR.pm, sub GetImageType.
    """
    session, data, tag = _session(), _text(values[1]), _text(values[2])
    width, height = (to_integer(session.text(f"{tag}{side}")) for side in ("Width", "Height"))
    kind = "DAT"
    if data.startswith("\x89PNG\r\n\x1a\n"):
        kind = "PNG"
    elif data.startswith("\xff\xd8\xff"):
        kind = "JPG"
    elif len(data) != width * height * 2:
        session.warn(f"Unrecognized FLIR {tag} data format")
    elif session.byte_order == "II":
        header = make_tiff_header([width, height, 1, 16])
        data = _text(header) + data
        kind = "TIFF"
    else:
        session.warn(f"Don't yet support big-endian TIFF {tag}")
    session.update_field([tag], data)
    return kind


def _rotation(_values: list[ExternalValue]) -> ExternalValue:
    """Source: ../exiftool/lib/Image/ExifTool/QuickTime.pm, subs CalcRotation, GetRotationAngle."""
    numbers = [float(number) for number in _session().video_matrix().split()[:2]]
    if len(numbers) < 2 or not any(numbers):
        return None
    angle = math.atan2(numbers[1], numbers[0]) * 180 / 3.14159
    return int((angle + 360 if angle < 0 else angle) * 1000 + 0.5) / 1000


# ExifTool's own source runs instead of an older port, except where the VM cannot run it.
# name: (minimum, maximum arguments)

type Handler = Callable[[list[ExternalValue]], ExternalValue]


def _make_tiff_header(values: list[ExternalValue]) -> ExternalValue:
    """Return a header with the byte order of Intel, whatever that of the file is.

    Source: ../exiftool/lib/Image/ExifTool/Writer.pl, sub MakeTiffHeader.
    """
    colour_map = _text(values[5]) if len(values) > 5 else ""
    width, height, colours, bits, resolution = (
        to_integer(_text(value) or 0) for value in (*values, "")[:5]
    )
    header = make_tiff_header([width, height, colours, bits, resolution or 72, colour_map])
    return _text(header)


_METHODS: dict[str, tuple[Handler, int, int]] = {
    "ConvertDateTime": (_convert_date_time, 1, 3),
    "ConvertUnixTime": (_convert_unix_time, 1, 3),
    "GetUnixTime": (_get_unix_time, 1, 2),
    "Image::ExifTool::ConvertUnixTime": (_convert_unix_time, 1, 3),
    "Image::ExifTool::Exif::ConvertExifText": (_convert_exif_text, 2, 4),
    "Image::ExifTool::GPS::ToDMS": (_to_dms, 2, 4),
    "Image::ExifTool::GetUnixTime": (_get_unix_time, 1, 2),
    "Image::ExifTool::TimeZoneString": (_time_zone_string, 1, 1),
    "TimeZoneString": (_time_zone_string, 1, 1),
    # in Perl, a sub sees the byte order that its caller has set, and not that of the file
    "MakeTiffHeader": (_make_tiff_header, 4, 6),
    "DateFmt": (_format_date, 2, 2),
    "Decode": (_decode, 1, 5),
    "DoUnpack": (_unpack_swapped, 4, 4),
    "DoUnpackDbl": (_unpack_standard, 2, 3),
    "DoUnpackStd": (_unpack_standard, 2, 3),
    "End": (partial(_end, "End"), 0, 0),
    "EndDir": (partial(_end, "EndDir"), 0, 0),
    "Error": (_warn, 1, 2),
    "Image::ExifTool::MakeTiffHeader": (_make_tiff_header, 4, 6),
    "Image::ExifTool::Canon::FindFirmVer": (_canon_firmware, 2, 3),
    "Image::ExifTool::Exif::PrintLensID": (_print_lens_id, 2, 20),
    "Image::ExifTool::XMP::PrintLensID": (_print_xmp_lens_id, 2, 8),
    "Image::ExifTool::ID3::PrintGenre": (_print_genre, 1, 1),
    "Image::ExifTool::RIFF::CalcDuration": (_film_duration, 3, _MAX_ARGUMENTS),
    "Image::ExifTool::Samsung::Crypt": (_samsung_crypt, 4, _MAX_ARGUMENTS),
    "Image::ExifTool::XMP::ConvertXMPDate": (_convert_xmp_date, 1, 2),
    "Image::ExifTool::Sony::SetARW": (_set_arw, 2, 2),
    "FoundTag": (_found_tag, 2, 2),
    "GetValue": (_get_value, 1, 2),
    "Image::ExifTool::FLIR::GetImageType": (_flir_image_type, 3, 3),
    "Image::ExifTool::GoPro::AddUnits": (_add_units, 3, 3),
    "Image::ExifTool::QuickTime::CalcRotation": (_rotation, 1, 1),
    "NextTagKey": (_next_tag_key, 1, 1),
    "NoDups": (_without_duplicates, 1, 2),
    "Options": (_options, 1, 2),
    "GetGroup": (_group_of_tag, 1, 2),
    "GetFileType": (lambda values: file_type_description(_text(values[0])), 2, 2),
    "DaysInMonth": (_days_in_month, 2, 2),
    "TimeNow": (lambda _values: time_now(), 0, 1),
    "OverrideFileType": (_override_file_type, 1, 3),
    "Printable": (_printable, 1, 2),
    "MakeTagName": (_make_tag_name, 1, 1),
    "SetTags": (_set_tags, 1, _MAX_ARGUMENTS),
    "ShiftTime": (_shift_time, 2, 2),
    "SetPriorityDir": (_set_priority_directory, 0, 0),
    "Image::ExifTool::XMP::DecodeBase64": (_decode_base64, 1, 1),
    "ValidateImage": (_validate_image, 2, 2),
    "Warn": (_warn, 1, 2),
    "warn": (_hear, 0, _MAX_ARGUMENTS),
    WARNING_CHECK: (_hear_perl, 2, _MAX_ARGUMENTS),
}
