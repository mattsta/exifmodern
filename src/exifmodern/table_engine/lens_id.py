"""Work out which lens a camera used from its lens type and the picture's settings.

Source: ../exiftool/lib/Image/ExifTool, sub PrintLensID in Exif.pm, Canon.pm and XMP.pm.
"""

from __future__ import annotations

lazy import math
lazy import re
lazy from collections.abc import Callable
lazy from itertools import count

lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.external_functions import (
    ExternalHashEntry,
    ExternalHashReference,
    ExternalValue,
)
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import (
    to_integer,
    to_number,
)
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.tables import package_variable, user_lenses

type LensNames = dict[str, str]
type LensRange = tuple[float, float, float, float]

_NUMBER = r"\d+(?:\.\d+)?"
_LENS_RE = re.compile(
    rf"({_NUMBER})(?:-({_NUMBER}))?\s*mm.*?(?:[fF]/?\s*)({_NUMBER})(?:-({_NUMBER}))?"
)
_CANON_LENS_RE = re.compile(rf"(\d+)(?:-(\d+))?mm.*?(?:[fF]/?)({_NUMBER})(?:-({_NUMBER}))?")
_FOCAL_AND_APERTURE_RE = re.compile(
    rf"({_NUMBER}(?:-{_NUMBER})?) ?mm ?f/?({_NUMBER}(?:-{_NUMBER})?)", re.IGNORECASE
)
_TELECONVERTERS = ("1", "1.4", "2", "2.8")
_CANON = "Image::ExifTool::Canon::canonLensTypes"
_SIGMA = "Image::ExifTool::Sigma::sigmaLensTypes"
_SONY_E = "Image::ExifTool::Sony::sonyLensTypes2"


def lens_names(variable: str) -> LensNames:
    """Return one of ExifTool's lens tables."""
    data = package_variable(variable)
    assert isinstance(data, dict)
    return {key: name for key, name in data.items() if isinstance(name, str)}


def print_lens_id(
    make: str,
    model: str,
    names: LensNames | None,
    values: list[ExternalValue],
    warn: Callable[[str], None],
) -> str | None:
    """Source: Exif.pm. ``values`` are the arguments after the ExifTool object.

    They are the printed lens type, a table, the printed lens specification, the lens type,
    focal length, two maximum apertures, focal range, lens model, focal range as text. ``warn`` gets
    what Perl warns of.
    """
    (
        printed, _table, specification, lens_type, focal_length,
        aperture, aperture_value, shortest, longest, lens_model, range_text,
    ) = [_text(value) for value in [*values, *[None] * 11][:11]]  # fmt: skip
    if values[3] is None:
        return None
    if (entries := _entries(values[1])) is not None:
        names = entries
    if names is None:
        if "mm" in printed:
            return printed
        printed, count = re.subn(r"(\d)/F", r"\1mm F", printed, count=1)
        return printed if count else None
    aperture = aperture if _is_true(aperture) else aperture_value
    if match := re.search(r"^(\d+)(?: (?:to )?(\d+))?$", range_text):
        shortest, longest = match[1], match[2] or match[1]
    if make == "SONY":
        if lens_type == "65535":
            if names.get(lens_type) and not _is_true(focal_length) and _number(aperture) == 1:
                return names[lens_type]
            if re.search("NEX|ILCE", model):
                names = _sony_e_mount_names()
        elif _number(lens_type) != 0xFF00:
            names, lens_type, printed = _adapted_lens(names, lens_type, printed)
    elif _is_true(shortest) and _is_true(longest) and not re.search(r"^TAMRON.*-\d+mm", lens_model):
        if values[9:10] in ([], [None]) and f"{lens_type}.1" in names:
            warn("Use of uninitialized value $lensModel in pattern match (m//)")
        return print_canon_lens_id(names, lens_type, shortest, longest, aperture, lens_model)
    return _match_lens(
        names, lens_type, printed, specification, _number(focal_length), _number(aperture),
        lens_model,
    )  # fmt: skip


def _match_lens(
    names: LensNames,
    lens_type: str,
    printed: str,
    specification: str,
    focal_length: float,
    aperture: float,
    lens_model: str,
) -> str:
    """Pick the lenses of a shared lens type that could have taken the picture."""
    lens = names.get(lens_type)
    if not lens:
        return lens_model or printed
    if f"{lens_type}.1" not in names:
        return lens
    known = _lens_range(specification)
    matches: list[str] = []
    best: list[str] = []
    difference: float | None = None
    for candidate in _candidates(names, lens_type):
        limits = _lens_range(candidate)
        if limits is None:
            continue
        if known is not None and known[2]:
            tolerances = zip(limits, known, (0.5, 0.5, 0.15, 0.15), strict=True)
            if any(abs(one - other) > tolerance for one, other, tolerance in tolerances):
                continue
            if re.search(rf" {re.escape(specification)}( \(| GM$|$)", candidate):
                best = [candidate]
                break
            if not candidate.startswith("Sony "):
                best.append(candidate)
            continue
        if match := re.search(rf" \+ .*? ({_NUMBER})x( |$)", candidate):
            factor = float(match[1])
            limits = (
                limits[0] * factor, limits[1] * factor, limits[2] * factor, limits[3] * factor,
            )  # fmt: skip
        if focal_length and not limits[0] - 0.5 <= focal_length <= limits[1] + 0.5:
            continue
        if aperture:
            if not limits[2] - 0.15 <= aperture <= limits[3] + 0.15:
                continue
            distance = abs(aperture - _expected_aperture(limits, focal_length))
            if difference is not None:
                if distance > difference + 0.15:
                    continue
                if distance < difference - 0.15:
                    best.clear()
            difference = distance
            best.append(candidate)
        matches.append(candidate)
    own = [candidate for candidate in _candidates(names, lens_type) if candidate in user_lenses()]
    if own:
        # the user knows which lenses there are
        chosen = [lens for lens in best if lens in own] or [lens for lens in matches if lens in own]
        return " or ".join((chosen if len(own) > 1 else []) or own)
    found = _match_model(best or matches, lens_model)
    if found:
        return " or ".join(found)
    return lens_model if lens_model and " or " in lens else lens


def _expected_aperture(limits: LensRange, focal_length: float) -> float:
    """Estimate the maximum aperture of a zoom lens at a focal length."""
    shortest, longest, wide, narrow = limits
    if shortest == longest or wide == narrow or focal_length <= shortest:
        return wide
    if focal_length >= longest:
        return narrow
    position = math.log(focal_length / shortest) / math.log(longest / shortest)
    return math.exp(math.log(wide) + math.log(narrow / wide) * position)


def _candidates(names: LensNames, lens_type: str) -> list[str]:
    """Return every lens with a type: 26, 26.1, 26.2 and so on."""
    lenses = [re.sub(r" or .*", "", names[lens_type], flags=re.DOTALL)]
    for number in count(1):
        lens = names.get(f"{lens_type}.{number}")
        if not lens:
            break
        lenses.append(lens)
    return lenses


def _adapted_lens(names: LensNames, lens_type: str, printed: str) -> tuple[LensNames, str, str]:
    """Recognize lenses of other makes on an adapter for Sony cameras."""
    number = to_integer(lens_type)
    metabones = package_variable("Image::ExifTool::Minolta::metabonesID")
    if isinstance(metabones, dict) and metabones.get(str(number & 0xFF00)):
        first = 0xEF00 if number >= 0xEF00 else 0xBC00 if number >= 0xBC00 else 0x7700
        names, number = lens_names(_CANON), number - first
    elif 0x4900 <= number <= 0x590A:
        names, number = lens_names(_SIGMA), number - 0x4900
    return names, str(number), names.get(str(number), printed)


def _sony_e_mount_names() -> LensNames:
    """Return all E-mount lenses under the type 65535, which they share."""
    result: LensNames = {}
    seen: set[str] = set()
    table = lens_names(_SONY_E)
    for key in sorted(table):
        lens = re.sub(r" or .*", "", table[key], flags=re.DOTALL)
        if lens not in seen:
            result[f"65535.{len(result)}" if result else "65535"] = lens
            seen.add(lens)
    return result


def _match_model(lenses: list[str], model: str) -> list[str]:
    """Prefer lenses that share something with the lens model. Source: sub MatchLensModel."""
    patterns = []
    if match := re.search(r"((\d+-)?\d+mm)", model):
        patterns.append(re.compile(re.escape(match[1])))
    if match := re.search(rf"(?:F/?|1:)({_NUMBER})", model, re.IGNORECASE):
        patterns.append(re.compile(rf"(F/?|1:){match[1]}(\b|[A-Z])", re.IGNORECASE))
    for word in ("I+", "USM"):
        if match := re.search(rf"\b({word})\b", model):
            patterns.append(re.compile(rf"\b{match[1]}\b"))
    for pattern in patterns:
        if len(lenses) > 1:
            lenses = [lens for lens in lenses if pattern.search(lens)] or lenses
    return lenses


def print_canon_lens_id(
    names: LensNames,
    lens_type: str,
    shortest: str,
    longest: str,
    aperture: str,
    lens_model: str,
) -> str:
    """Source: Canon.pm, sub PrintLensID."""
    is_unknown = lens_type in {"-1", "65535"}
    lens = None if is_unknown else names.get(lens_type)
    if lens:
        if f"{lens_type}.1" not in names:
            return _with_teleconverter(lens, _number(shortest))
        found = _canon_matches(
            _candidates(names, lens_type), _number(shortest), _number(longest),
            _number(aperture), lens_model,
        )  # fmt: skip
        if found:
            return " or ".join(found)
    elif re.search(r"\d", lens_model):
        return f"Canon {lens_model}" if names == lens_names(_CANON) else lens_model
    text = ""
    if _is_true(shortest):
        text = f" {to_integer(shortest)}"
        if _is_true(longest) and _number(longest) != _number(shortest):
            text += f"-{to_integer(longest)}"
        text += "mm"
    return f"Unknown{text}" if is_unknown else f"Unknown ({lens_type}){text}"


def _canon_matches(
    lenses: list[str], shortest: float, longest: float, aperture: float, lens_model: str
) -> list[str]:
    converters: tuple[str, ...] = _TELECONVERTERS
    # what the camera calls its extender. It does not always scale the settings by that.
    extender = ""
    if match := re.search(r" \+ ((EXTENDER )?RF)?(\d+(\.\d*)?)x\b", lens_model):
        converters = (match[3], "1")
        extender = f"{'RF' if match[1] else ''}{match[3]}x"
    maybe: list[str] = []
    likely: list[str] = []
    matches: list[str] = []
    for converter in converters:
        factor = float(converter)
        for lens in lenses:
            limits = _canon_range(lens)
            if limits is None or abs(shortest - limits[0] * factor) > 0.9:
                continue
            name = lens
            if match := re.search(r"^(.*) \+ (RF)?(\d+(\.\d*)?)x$", lens):
                if match[3] != converter:
                    continue
                for found in (maybe, likely, matches):
                    # a name with a "|" is a pattern with two alternatives here
                    if found and re.search(f"^{match[1]}", found[-1]):
                        found.pop()
            elif factor > 1:
                name += f" + {converter}x"
            elif extender:
                name += f" + {extender}"
            maybe.append(name)
            if abs(longest - limits[1] * factor) > 0.9:
                continue
            likely.append(name)
            low, high = limits[2] * factor - 0.18, limits[3] * factor + 0.18
            if not aperture or low <= aperture <= high:
                matches.append(name)
        if maybe:
            break
    if of_user := [lens for lens in lenses if lens in user_lenses()]:
        return _own_canon_lenses(of_user, (matches, likely, maybe), shortest)
    if len(matches) > 1 and (match := re.search(r"(\| [ACS])", lens_model)):
        matches = [lens for lens in matches if match[1] in lens] or matches
    matches = matches or likely or maybe
    if len(matches) > 1 and (match := _FOCAL_AND_APERTURE_RE.search(lens_model)):
        same = [
            lens
            for lens in matches
            if (own := _FOCAL_AND_APERTURE_RE.search(lens)) and own.groups() == match.groups()
        ]
        matches = same or matches
    return _match_model(matches, lens_model)


def _own_canon_lenses(own: list[str], found: tuple[list[str], ...], shortest: float) -> list[str]:
    """Return the lenses of the user among those that fit, or else the first one."""
    for lenses in found if len(own) > 1 else ():
        chosen = [
            lens
            for lens in lenses
            if lens in own or re.sub(r" \+ \d+(\.\d+)?x$", "", lens, flags=re.ASCII) in own
        ]
        if chosen:
            return chosen
    return [_with_teleconverter(own[0], shortest)]


def _canon_range(lens: str) -> LensRange | None:
    match = _CANON_LENS_RE.search(lens)
    if match is None:
        return None
    factor = 1.0
    if converter := re.search(r" \+ (\d+(\.\d+)?)x$", lens):
        factor = float(converter[1])
    shortest, longest, wide, narrow = match.groups()
    return (
        float(shortest) * factor,
        float(longest or shortest) * factor,
        float(wide) * factor,
        float(narrow or wide) * factor,
    )


def _with_teleconverter(lens: str, shortest: float) -> str:
    """Source: Canon.pm, sub LensWithTC."""
    match = re.search(r"\d+", lens)
    if match is None or lens.endswith("x"):
        return lens
    for converter in _TELECONVERTERS:
        if abs(shortest - int(match[0]) * float(converter)) <= 0.9:
            return lens if converter == "1" else f"{lens} + {converter}x"
    return lens


def _lens_range(text: str) -> LensRange | None:
    """Return focal lengths and apertures in a lens name. Source: sub GetLensInfo."""
    match = _LENS_RE.search(text)
    if match is None:
        return None
    shortest, longest, wide, narrow = match.groups()
    return float(shortest), float(longest or shortest), float(wide), float(narrow or wide)


def _entries(value: ExternalValue) -> LensNames | None:
    if not isinstance(value, ExternalHashReference):
        return None
    return {entry.key: _text(entry.value) for entry in value.entries}


def _text(value: ExternalValue) -> str:
    return perl_string(value) if isinstance(value, (str, int, float)) else ""


def _number(text: str) -> float:
    return float(to_number(text))


def _is_true(text: str) -> bool:
    return text not in {"", "0"}


# make: (names it goes by, its lens table)
_XMP_LENS_TABLES = (
    (("canon",), _CANON),
    (("nikon",), "Image::ExifTool::Nikon::nikonLensIDs"),
    (("pentax", "ricoh"), "Image::ExifTool::Pentax::pentaxLensTypes"),
    (("sony",), "Image::ExifTool::Sony::sonyLensTypes"),
    # ExifTool looks for this table in SigmaRaw.pm, where it is not
    (("sigma",), _SIGMA),
    (("samsung",), "Image::ExifTool::Samsung::samsungLensTypes"),
    (("leica",), "Image::ExifTool::Panasonic::leicaLensTypes"),
)


def print_xmp_lens_id(camera_make: str, camera_model: str, values: list[ExternalValue]) -> str:
    """Source: XMP.pm. ``values`` are lens ID, make, lens info, focal length, model, aperture."""
    lens_id, make, info, focal_length, lens_model, aperture = [
        _text(value) for value in [*values, *[None] * 6][:6]
    ]
    known = [item for item in _XMP_LENS_TABLES if any(name in make.lower() for name in item[0])]
    if not known:
        return f"Unknown ({lens_id})"
    aliases, variable = known[0]
    names = lens_names(variable)
    limits: list[str | None] = [item if item != "undef" else None for item in info.split()]
    limits = [*limits, None, None, None, None][:4]
    if aliases == ("sony",) and _is_outside(limits, _number(focal_length), _number(aperture)):
        limits = [None] * 4
    elif _is_true(aperture):
        limits[2] = None
    if "pentax" in aliases and lens_id.isdigit():
        lens_id = f"{int(lens_id) >> 8 & 0xFF} {int(lens_id) & 0xFF}"
    if aliases == ("nikon",):
        lens_id = " ".join(re.findall("..", f"{to_integer(lens_id):X}".zfill(16)))
        lens_id = re.sub(r"^(?:00 )+(?=(?:.. )*..$)", "", lens_id)
        lenses = dict.fromkeys(name for key, name in names.items() if key.startswith(lens_id))
        names = {f"{lens_id}.{i}" if i else lens_id: name for i, name in enumerate(lenses)}
    printed = names.get(lens_id) or f"Unknown ({lens_id})"
    table = ExternalHashReference(tuple(ExternalHashEntry(k, v) for k, v in names.items()))
    arguments: list[ExternalValue] = [
        *(printed, table, None, lens_id, focal_length, limits[2], aperture),
        *(limits[0], limits[1], lens_model),
    ]
    return print_lens_id(camera_make, camera_model, None, arguments, lambda _text: None) or ""


def _is_outside(limits: list[str | None], focal_length: float, aperture: float) -> bool:
    """Whether the picture's settings do not fit the lens."""
    shortest, longest, wide, narrow = (_number(limit or "0") for limit in limits)
    is_focal_length_wrong = focal_length and (
        (shortest and focal_length < shortest - 0.5) or (longest and focal_length > longest + 0.5)
    )
    is_aperture_wrong = aperture and (
        (wide and aperture < wide - 0.15) or (narrow and aperture > narrow + 0.15)
    )
    return bool(is_focal_length_wrong or is_aperture_wrong)
