"""Python ports of the ExifTool subroutines that the VM cannot run.

Each function names its source, relative to ../exiftool/lib/Image/ExifTool. Values are text
as Perl would print it.
"""

from __future__ import annotations

lazy import re
lazy import struct
lazy from collections.abc import Callable
lazy from contextlib import suppress
lazy from datetime import datetime

lazy from exifmodern.exiftool_compat.core import convert_file_size, convert_unix_time
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.external_functions import (
    ExternalFunctionError,
    ExternalHashReference,
    ExternalValue,
)
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    VmScalar,
)
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import to_integer
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.expressions import CURRENT_CONTEXT
lazy from exifmodern.table_engine.numbers import words
lazy from exifmodern.table_engine.plist import convert_plist
lazy from exifmodern.table_engine.tables import (
    Lookup,
    PerlData,
    package_hash,
    package_variable,
    user_lenses,
)
lazy from exifmodern.table_engine.xmp import convert_rational_list

type FunctionHandler = Callable[[list[ExternalValue]], ExternalValue]
type CodeConversion = Callable[[str, Lookup | None], VmScalar | list[VmScalar] | list[str]]

# What Decipher makes of each byte. It is its own table rather than a formula in ExifTool.
SONY_DECIPHER: bytes = bytes.fromhex(
    "000132b10a0e872802cccaad1bdc08ed6486f04f8c6cb8cb69c42c0397b6937c"
    "14f3e23e308ed7601ca1ab37ec75be23156a593fd0b996b5502788e38194e0c0"
    "045cc6e85f4b70389f8280512bc545499b21525354850b5d61da7b552624076e"
    "365b47b7d94aa2dfbf1225bc1e7f56ea10e6cf674d3c9183e131b36ff4058a46"
    "c8187668bdac922a13e90fa37adb3dd4e73a1a57af2042b29ec38bf2d5d3a47e"
    "1f989cee74a5a6a7d85eb0b434cea879775ac189ae9a11339df5391965781671"
    "d2a944634029baa08fe4d63b840dc24e58dd99226bc9bb1706e57d664362f6cd"
    "35902e418d6daa0973950cf11dde4c2f2df7d172ebef48c7f8f9fafbfcfdfeff"
)


def limit_long_values(text: str, limit: int) -> str:
    """Source: ../ExifTool.pm, sub LimitLongValues."""
    return f"{text[: limit - 5]}[...]" if len(text) > limit >= len("[...]") else text


def is_integer(text: str) -> bool:
    """Source: ../ExifTool.pm, sub IsInt."""
    return re.fullmatch(r"[+-]?\d+", text, re.ASCII) is not None


def bit_names(text: str, names: dict[str, str] | None, width: int = 32) -> str:
    """Source: ../ExifTool.pm, sub DecodeBits."""
    found = []
    for word, item in enumerate(words(text)):
        value = to_integer(item)
        for bit in range(width):
            if value & 1 << bit:
                key = str(word * width + bit)
                found.append(key if names is None else names.get(key) or f"[{key}]")
    if not found:
        return "(none)"
    return ("," if names is None else ", ").join(found)


def _media_summary(text: str, lookup: Lookup | None) -> str:
    """Explain the codes in a PLUS license. Source: PLUS.pm, %mediaMatrix."""
    text = re.sub(r"[a-z]+", lambda match: match[0].upper(), text)
    match = re.match(r"\|PLUS\|(.*?)\|(.*?)\|(.*)", text, re.DOTALL)
    if match is None:
        return text
    version, count, codes = match.groups()
    if numbers := re.search(r"V0*(\d+)(\d{2})$", version, re.ASCII):
        version += f" (LDF Version {numbers[1]}.{numbers[2]})"
    if number := re.search(r"U0*(\d+)", count, re.ASCII):
        count += f" ({number[1]} Media Usages:)"
    names = lookup.entries if lookup is not None else {}
    shown = f"PLUS {version} {count}"
    for code in re.findall(r"[0-9][A-Z]{3}", re.sub(r"[^0-9A-Z|]", "", codes)):
        if code in names:
            shown += f" {code} ({names[code]})"
        elif code.startswith("1I"):
            items = (ord(code[2]) - 65) * 26 + ord(code[3]) - 65 + 1
            shown += f"; {code} ({items} Usage Items:)"
        elif code.startswith("1UN"):
            shown += f" (Usage Number {code[3]})"
        else:
            shown += f" {code}"
    return shown


def sony_decipher(data: str, _lookup: Lookup | None = None) -> str:
    """Source: Sony.pm, sub Decipher."""
    return data.encode("latin-1").translate(SONY_DECIPHER).decode("latin-1")


def nikon_format_string(text: str, limit: int) -> str:
    """Source: Nikon.pm, sub FormatString."""
    if (shortened := limit_long_values(text, limit)) != text:
        return shortened
    text = re.sub(r"[ \t\n\r\f\v]+\Z", "", text)
    if not re.search("[AEIOUY]", text):
        return text
    lowered, count = re.subn(
        r"\b([AEIOUY])([A-Z]+)", lambda m: m[1] + m[2].lower(), text, flags=re.ASCII
    )
    if count:
        text = re.sub(r"\bAf\b", "AF", lowered, count=1, flags=re.ASCII)
        text = re.sub(r"  +.\Z", "", text, count=1, flags=re.DOTALL)
    lowered, count = re.subn(
        r"\b([A-Z])([A-Z]*[AEIOUY][A-Z]*)",
        lambda m: m[1] + m[2].lower(),
        text,
        flags=re.ASCII,
    )
    return re.sub(r"\bRaw\b", "RAW", lowered, count=1, flags=re.ASCII) if count else text


def _adapted_lens(text: str, _lookup: Lookup | None) -> str | None:
    """Name a lens of another make by its number on an adapter.

    Source: Minolta.pm, in %minoltaLensTypes, which Sony uses, too.
    """
    number = to_integer(text)
    adapters = package_hash("Image::ExifTool::Minolta::metabonesID")
    start = number & 0xFF00
    if adapter := adapters.get(str(start)):
        if adapter.isdigit():
            # the number of a lens above 255 goes on from that of the adapter
            start, adapter = int(adapter), adapters[adapter]
        lenses = package_hash("Image::ExifTool::Canon::canonLensTypes")
    else:
        start, adapter = 0x4900, "MC-11 SA-E"
        lenses = package_hash("Image::ExifTool::Sigma::sigmaLensTypes")
    lens = lenses.get(str(number - start))
    return f"{lens} + {adapter}" if lens else None


def _nikon_lens_id(text: str, lookup: Lookup | None) -> str | None:
    """Source: Nikon.pm, sub LensIDConv."""
    lenses = lookup.entries if lookup is not None else {}
    if f"{text}.1" in lenses:
        names: list[str] = []
        while name := lenses.get(f"{text}.{len(names) + 1}"):
            names.append(name)
        own = [name for name in names if name in user_lenses()]
        return " or ".join(own or names)
    # ignore LensIDNumber, LensFStops and bits 4-7 of LensType
    loose = re.sub(r"^\w+ \w+", ".. ..", text, flags=re.ASCII)
    loose = re.sub(r"\w(\w)$", r".\1", loose, flags=re.ASCII)
    similar = sorted(key for key in lenses if re.fullmatch(loose, key))
    if not similar:
        return None
    same_id = re.sub(r" \w+", " ..", text, count=1, flags=re.ASCII)
    for key in similar:
        if re.fullmatch(same_id, key):
            return lenses[key]
    for pattern in (
        re.sub(r"^\w+", "..", text, flags=re.ASCII),
        re.sub(r"\w(\w)$", r".\1", text, flags=re.ASCII),
    ):
        for key in similar:
            if re.fullmatch(pattern, key):
                return f"Unknown ({text}) {lenses[key]} ?"
    return None


def _nikon_af_points(values: list[ExternalValue]) -> ExternalValue:
    """Source: Nikon.pm, sub PrintAFPoints."""
    data = bytes.fromhex(perl_string(_scalar(values[0])).replace(" ", ""))
    points = values[1]
    names: list[str] = []
    for bit in range(len(data) * 8):
        if not data[bit // 8] & 1 << bit % 8:
            continue
        if isinstance(points, ExternalHashReference):
            name = points.get(str(bit + 1))
        else:
            name = points[bit] if isinstance(points, tuple) and bit < len(points) else None
        if name is not None:
            names.append(perl_string(_scalar(name)))
    # "A2" sorts before "A10"
    names.sort(key=lambda name: f"{name[0]}0{name[1]}" if len(name) == 2 else name)
    return ",".join(names) or "(none)"


def _pentax_filter(text: str, lookup: Lookup | None) -> list[str]:
    """Source: Pentax.pm, sub PrintFilter."""
    settings = package_variable("Image::ExifTool::Pentax::filterSettings")
    assert isinstance(settings, dict)
    kind, *rest = words(text) or [""]
    names = lookup.entries if lookup is not None else {}
    result = [names.get(kind) or f"Unknown ({kind})"]
    for setting, value in zip(rest[::2], rest[1::2], strict=False):
        if setting in {"", "0"}:
            continue
        known = settings.get(setting)
        if isinstance(known, list):
            result.append(f"{known[0]}={_filter_value(known[1], value)}")
        else:
            result.append(f"Unknown({setting})={value}")
    return result


def _filter_value(style: PerlData, value: str) -> str:
    if isinstance(style, dict):
        return str(style.get(value) or f"Unknown({value})")
    return str(style) % to_integer(value) if style and value not in {"", "0"} else value


def _pentax_af_areas(text: str, _lookup: Lookup | None) -> str | list[str]:
    """Source: Pentax.pm, sub AFAreasK3III."""
    if text in {"", "0"}:
        return "(none)"
    values = words(text)
    areas = []
    for start in range(0, len(values) - 6, 7):
        bits = to_integer(values[start + 6])
        flags = [
            name
            for mask, wanted, name in (
                (0x10, 0x10, "central"),
                (0x08, 0, "peripheral"),
                (0x04, 0x04, "in-focus"),
            )
            if bits & mask == wanted
        ]
        suffix = f"({','.join(flags)})" if flags else ""
        areas.append(f"{values[start + 2]},{values[start + 3]}{suffix}")
    return areas


def _components_configuration(text: str, lookup: Lookup | None) -> str:
    """Source: Exif.pm, ComponentsConfiguration."""
    if not text:
        return ""
    names = lookup.entries if lookup is not None else {}
    return ", ".join(
        names.get(item) or f"Err ({item})" for item in re.split(r",?\s+", text, flags=re.ASCII)
    )


def _file_size(text: str, _lookup: Lookup | None) -> str:
    """Source: ../ExifTool.pm, sub ConvertFileSize."""
    return perl_string(convert_file_size(text))


def _scalar(value: ExternalValue) -> str | int | float | None:
    if value is None or isinstance(value, (str, int, float)):
        return value
    raise ExternalFunctionError("Expected a number or text")


def _decode_bits(values: list[ExternalValue]) -> ExternalValue:
    names = values[1] if len(values) > 1 else None
    entries = (
        {entry.key: perl_string(_scalar(entry.value)) for entry in names.entries}
        if isinstance(names, ExternalHashReference)
        else None
    )
    width = to_integer(_scalar(values[2])) if len(values) > 2 else 0
    return bit_names(perl_string(_scalar(values[0])), entries, width or 32)


def _convert_file_size(values: list[ExternalValue]) -> ExternalValue:
    return convert_file_size(_scalar(values[0]))


_RTF_START = (
    b"{\\rtf1\\ansi\\mac\\deff0\\deftab720{\\fonttbl;}{\\f0\\fnil \\froman \\fswiss \\fmodern "
    b"\\fscript \\fdecor MS Sans SerifSymbolArialTimes New RomanCourier{\\colortbl\\red0\\green0"
    b"\\blue0\r\n\\par \\pard\\plain\\f0\\fs20\\b\\i\\u\\tab\\tx"
)
_RTF_WINDOW = 4096


def _decompress_rtf(values: list[ExternalValue]) -> ExternalValue:
    """Source: TNEF.pm, sub DecompressRTF."""
    data = perl_string(_scalar(values[1])).encode("latin-1", "replace")
    if len(data) <= 16:
        return ""
    if data[8:12] == b"MELA":
        return data[16:].decode("latin-1")
    if data[8:12] != b"LZFu":
        kind = int.from_bytes(data[8:12], "little")
        CURRENT_CONTEXT.get().warn(f"Unknown RTF compression 0x{kind:x}")
        return ""
    text, start, position = bytearray(_RTF_START), len(_RTF_START), 16
    while position < len(data):
        control = data[position]
        position += 1
        for bit in range(8):
            if position >= len(data):
                break
            if not control >> bit & 1:
                text.append(data[position])
                position += 1
                continue
            pair = int.from_bytes(data[position : position + 2])
            offset, length = pair >> 4, (pair & 0x0F) + 2
            position += 2
            here = len(text) % _RTF_WINDOW
            if position > len(data) or offset == here or offset >= len(text):
                return text[start:].decode("latin-1")
            # offsets are places in a window that is written round and round
            distance = (here - offset) % _RTF_WINDOW
            for _byte in range(length):
                text.append(text[-distance])
    return text[start:].decode("latin-1")


def _local_time(text: str, _lookup: Lookup | None) -> str:
    """Source: MacOS.pm, sub MDItemLocalTime."""
    text = re.sub(
        r" ?([-+]\d{2}):?(\d{2})", r"\1:\2", text.replace("-", ":"), count=1, flags=re.ASCII
    )
    if text.endswith("+00:00"):
        with suppress(ValueError):
            moment = datetime.strptime(text, "%Y:%m:%d %H:%M:%S%z")
            return str(convert_unix_time([int(moment.timestamp()), 1]))
    return text


_AF_TARGETS = ("n/a", "None", "Head", "Body", "Face", "Eye")
_AF_EYES = ("", "; Left eye", "; Right eye", "; Unresolved eye")
_AF_PARTS = ("Head", "Body", "Face", "Eye", "Both Eyes")
_AF_RECORD_SIZE = 168
_AF_INFINITY = 65500


def _canon_af_history(values: list[ExternalValue]) -> ExternalValue:
    """Describe the records of focus tracking, newest first, with the time before that.

    Source: Canon.pm, sub AFTrackingHistory. It sets the byte order for functions that it calls,
    which the VM cannot do.
    """
    data = perl_string(_scalar(values[0])).encode("latin-1", "replace")
    newest: int | None = None
    lines: list[ExternalValue] = []
    for start in range(0, len(data) - _AF_RECORD_SIZE + 1, _AF_RECORD_SIZE):
        record = data[start : start + _AF_RECORD_SIZE]
        # others have another layout
        if record[:2] not in {b"\x15\0", b"\x15\1"} or record[0x57] or record[0x78]:
            continue
        (time, position, distance, *samples) = struct.unpack_from("<8xi2xh72xH6xhh4xh", record)
        frame_time, focus_time, x, y = struct.unpack_from("<HHhh", record, 0x6C)
        parts, left, top, width, height = struct.unpack_from("<5H", record, 0x92)
        newest = time if newest is None else newest
        target = record[0x8F] & 0x0F
        name = _AF_TARGETS[target] if target < len(_AF_TARGETS) else f"Unknown ({target})"
        seen = [part for bit, part in enumerate(_AF_PARTS) if parts >> 2 & 1 << bit]
        focus = "n/a" if not distance else "inf" if distance >= _AF_INFINITY else f"{distance} mm"
        lines.append(
            f"{(time - newest) / 1000:+.1f} ms: {name} {width}x{height} at ({left} {top})"
            f"{_AF_EYES[record[0x9D] & 3]}; parts {'+'.join(seen) or 'none'}; "
            f"raw centre {x:+d} {y:+d}; focus {focus} {position:+d}; "
            f"samples {' '.join(f'{sample:+d}' for sample in samples)}; "
            f"timers {focus_time} {frame_time} ms"
        )
    return tuple(lines) or None


# Functions that expressions call: name -> (handler, minimum, maximum arguments)
VENDOR_FUNCTIONS: dict[str, tuple[FunctionHandler, int, int]] = {
    "ConvertFileSize": (_convert_file_size, 1, 1),
    "DecodeBits": (_decode_bits, 1, 3),
    "Image::ExifTool::ConvertFileSize": (_convert_file_size, 1, 1),
    "Image::ExifTool::DecodeBits": (_decode_bits, 1, 3),
    "Image::ExifTool::Canon::AFTrackingHistory": (_canon_af_history, 1, 1),
    "Image::ExifTool::TNEF::DecompressRTF": (_decompress_rtf, 2, 2),
    "Image::ExifTool::Nikon::PrintAFPoints": (_nikon_af_points, 2, 2),
}

# Subroutines used directly as a conversion
CODE_CONVERSIONS: dict[str, CodeConversion] = {
    # these are in modules that most files do not need, and naming one here would load it
    "Image::ExifTool::XMP::ConvertRationalList": lambda text, lookup: convert_rational_list(
        text, lookup
    ),
    "Image::ExifTool::Apple::ConvertPLIST": lambda text, lookup: convert_plist(text, lookup),
    "Image::ExifTool::ConvertFileSize": _file_size,
    "Image::ExifTool::Exif::Main/37121/PrintConv/OTHER": _components_configuration,
    # it only tells the character set to the reader, which finds that itself
    "Image::ExifTool::HTML::SetHTMLCharset": lambda text, _lookup: text,
    "Image::ExifTool::MacOS::MDItemLocalTime": _local_time,
    "Image::ExifTool::Minolta::Main/268/PrintConv/OTHER": _adapted_lens,
    "Image::ExifTool::Nikon::LensIDConv": _nikon_lens_id,
    "Image::ExifTool::PLUS::XMP/MediaSummaryCode/PrintConv/OTHER": _media_summary,
    "Image::ExifTool::Pentax::AFAreasK3III": _pentax_af_areas,
    "Image::ExifTool::Pentax::PrintFilter": _pentax_filter,
    "Image::ExifTool::Sony::Main/36944/RawConv": sony_decipher,
}
