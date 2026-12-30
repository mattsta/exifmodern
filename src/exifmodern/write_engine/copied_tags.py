"""Set new values from the tags of a file.

Source: lib/Image/ExifTool/Writer.pl, sub SetNewValuesFromFile.
"""

from __future__ import annotations

lazy import re
lazy from collections.abc import Callable, Iterable, Sequence
lazy from dataclasses import field, replace

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.read_graph_runtime.file_tags import (
    FileTags,
    FoundValue,
    SourceFileError,
    ValueForm,
    is_alternate,
    name_pattern,
    read_file_tags,
    requested_tags,
)
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.session import OptionValue
lazy from exifmodern.table_engine.tables import is_same_id
lazy from exifmodern.table_engine.tag_shortcuts import expand_shortcuts
lazy from exifmodern.write_engine.conversions import NewItem
lazy from exifmodern.write_engine.new_values import NewValues, SetOptions
lazy from exifmodern.write_engine.rules import write_rule
lazy from exifmodern.write_engine.tag_text import MissingTagError, TagText
lazy from exifmodern.write_engine.writer import printable

# options for reading that the source file has in common with the file to write
_SHARED_OPTIONS = [
    "ByteUnit",
    "Charset",
    "CharsetEXIF",
    "CharsetFileName",
    "CharsetID3",
    "CharsetIPTC",
    "CharsetPhotoshop",
    "CharsetQuickTime",
    "CharsetRIFF",
    "Composite",
    "DateFormat",
    "ExtendedXMP",
    "ExtractEmbedded",
    "FastScan",
    "Filter",
    "FixBase",
    "Geolocation",
    "GeolocAltNames",
    "GeolocFeature",
    "GeolocMinPop",
    "GeolocMaxDist",
    "GlobalTimeShift",
    "GPSQuadrant",
    "HexTagIDs",
    "IgnoreGroups",
    "IgnoreMinorErrors",
    "IgnoreTags",
    "ImageHashType",
    "KeepUTCTime",
    "Lang",
    "LargeFileSupport",
    "LigoGPSScale",
    "ListItem",
    "ListSep",
    "MDItemTags",
    "MissingTagValue",
    "MWG",
    "NoPDFList",
    "NoWarning",
    "Password",
    "QuickTimeUTC",
    "SaveFormat",
    "SavePath",
    "ScanForXMP",
    "StructFormat",
    "SystemTags",
    "SystemTimeRes",
    "TimeZone",
    "Unknown",
    "Validate",
    "XAttrTags",
    "XMPAutoConv",
]
# metadata that can be copied as a whole. ExifTool finds these blocks if they are not excluded.
_BLOCKS = ("Adobe", "CanonDR4", "CanonVRD", "EXIF", "ICC_Profile", "IPTC", "XMP")
_MESSAGE = re.compile(r"(Error|Warning)( |$)")
_REDIRECTION = re.compile(r"(.+?)\s*([<>=])(\s*)(.*)", re.DOTALL)
_SIGN_AT_END = re.compile(r"\s*([-+])$")
_SIGN_AT_START = re.compile(r"([-+])\s*")
_VALID_NAME = re.compile(r"(([-\w]*|\d*\*):)*[_a-zA-Z?*][-\w?*]*#?", re.ASCII)
_ALL = frozenset({"*", "all"})
_SAME_GROUP = re.compile(r"(\d*)(?:all|\*)", re.IGNORECASE | re.ASCII)
_COPY_COORDINATES = "%d %d %.8f"
_LONGEST_VALUE = 10_000_000
# in what -v tells
_LONGEST_WARNING = 83


@dataclass(frozen=True, slots=True)
class CopySettings:
    """How all tags from a file are set."""

    # the form of the values that are read and set, if it is not that of the options
    form: ValueForm | None = None
    # whether the values replace what was set before, and do not come after it
    replaces: bool = True
    adds_if_list: bool = False
    protect_saved: int | None = None


@dataclass(slots=True)
class CopyResult:
    """The tags that were set, and what ExifTool warns of."""

    names: set[str] = field(default_factory=set)
    warnings: list[str] = field(default_factory=list)
    error: str = ""


@dataclass(frozen=True, slots=True)
class _Request:
    """One of the arguments: which tags to copy, and where to."""

    # the groups that a tag has to be in, with their families
    groups: tuple[tuple[int | None, str], ...] = ()
    # in lower case, or the text with tags in it
    name: str = "*"
    # the groups and the name to set, or None to leave tags out
    destination: tuple[str, str] | None = None
    options: SetOptions = field(default_factory=SetOptions)
    source_form: ValueForm | None = None
    # the name has "*" or "?" and other characters
    pattern: re.Pattern[str] | None = None
    # other files, such as File1
    alternate: str = ""
    # set a text with tags in it
    is_text: bool = False
    # set a value that is no tag of the source, or delete the tag if it is None
    is_assignment: bool = False
    value: str | None = None


def copy_from_file(
    values: NewValues,
    source: str | bytes,
    requests: Sequence[str],
    settings: CopySettings,
    prepare: Callable[[FileTags], None] | None = None,
) -> CopyResult:
    """Set new values from a file, all that can be written if there are no requests.

    ``prepare`` may add the tags of other files, whose names may have tags of this one in them.
    """
    requests = expand_shortcuts(requests)
    try:
        tags = read_file_tags(source, _reading_options(values, requests, settings))
    except SourceFileError:
        return CopyResult(error="Error opening file")
    if prepare is not None:
        prepare(tags)
    return copy_tags(values, tags, requests, settings)


def _reading_options(
    values: NewValues, requests: Sequence[str], settings: CopySettings
) -> dict[str, OptionValue]:
    """Return the options for reading the source of the values."""
    known = values.session
    options: dict[str, OptionValue] = {
        name: known.options[name] for name in _SHARED_OPTIONS if name in known.options
    }
    excluded = {
        request[1:].rpartition(":")[2].rstrip("#").lower()
        for request in requests
        if request.startswith("-")
    }
    wanted = [str(known.option("RequestTags") or "")]
    wanted.append(requested_tags(_source_names(requests)))
    wanted += [block for block in _BLOCKS if block.lower() not in excluded]
    has_maker_notes = int(known.option("FastScan") or 0) <= 1
    structures = known.option("Struct")
    if structures is None:
        structures = "2" if requests else "1"
    if options.get("Geolocation") and not any("geolocation" in name.lower() for name in requests):
        values.say(0, "(resetting unnecessary Geolocation option)")
        del options["Geolocation"]
    return {
        **options,
        "PrintConv": int(_form(values, settings) == "PrintConv"),
        "Binary": 1,
        "Exclude": " ".join(excluded),
        "CoordFormat": known.option("CoordFormat") or _COPY_COORDINATES,
        "LimitLongValues": _LONGEST_VALUE,
        "MakerNotes": 1 if has_maker_notes else None,
        "RequestAll": known.option("RequestAll") or 1,
        "RequestTags": " ".join(filter(None, wanted)),
        "StrictDate": 1 if known.option("StrictDate") is None else known.option("StrictDate"),
        "Struct": structures,
    }


def _form(values: NewValues, settings: CopySettings) -> ValueForm:
    if settings.form is not None:
        return settings.form
    return "ValueConv" if str(values.session.option("PrintConv")) == "0" else "PrintConv"


def _source_names(requests: Iterable[str]) -> list[str]:
    """Return the tags that requests need."""
    names: list[str] = []
    for request in requests:
        if request.startswith("-"):
            continue
        if (found := _REDIRECTION.match(request)) and found[2] == "=":
            continue
        copy = re.fullmatch(r"(.+?)\s*([<>])\s*(.+)", request, re.DOTALL)
        if copy is None:
            names.append(request)
        elif copy[2] == ">":
            names.append(copy[1])
        elif "$" in copy[3]:
            names += re.findall(r"\$\{?((?:[-\w]+:)*[-\w?*]+)", copy[3], re.ASCII)
        else:
            names.append(copy[3])
    return names


def copy_tags(
    values: NewValues,
    tags: FileTags,
    requests: Sequence[str],
    settings: CopySettings,
    *,
    with_duplicates: bool = True,
) -> CopyResult:
    """Set new values from tags that were read.

    Of several tags with a name, only the preferred one is there without ``with_duplicates``.
    """
    result = CopyResult(error=tags.error())
    values.modules |= tags.session.modules
    keys = [key for key in tags.keys if with_duplicates or " " not in key]
    # those that others are preferred to come first, so that these replace them
    keys = [key for key in keys if " " in key] + [key for key in keys if " " not in key]
    tags.session.remove("Error")
    copier = _Copier(values, tags, settings, result, keys)
    if requests:
        copier.copy_requested(requests)
    else:
        copier.copy_all()
    return result


@dataclass(slots=True)
class _Copier:
    values: NewValues
    tags: FileTags
    settings: CopySettings
    result: CopyResult
    keys: list[str]

    def copy_all(self) -> None:
        """Set all tags to what the file has, in its order."""
        form = _form(self.values, self.settings)
        options = replace(self._usual_options(), protects_write_only=True)
        self._keep_messages()
        for key in self.keys:
            if _MESSAGE.match(key):
                continue
            value = self.tags.value(key, form)
            if value is None:
                continue
            chosen = self._with_offsets(key, options)
            if self.values.set(key, new_item(value), chosen).count:
                self.result.names.add(key)
        self._keep_byte_order()

    def _keep_messages(self) -> None:
        """Warn of what was wrong with the source."""
        tags = self.tags.session.tags
        self.result.warnings += [
            perl_string(tags[key].raw)
            for key in self.tags.keys
            if key.partition(" ")[0] == "Warning"
        ]

    def _with_offsets(self, key: str, options: SetOptions) -> SetOptions:
        """Add where the offsets in a block of maker notes are, which move with it."""
        tag = self.tags.session.tags.get(key)
        return options if tag is None or tag.fixup is None else replace(options, fixup=tag.fixup)

    def _keep_byte_order(self) -> None:
        """Remember the byte order of maker notes, which stay as they are."""
        self.values.maker_note_order = self.tags.session.text("MAKER_NOTE_BYTE_ORDER")

    def _usual_options(self) -> SetOptions:
        settings = self.settings
        return SetOptions(
            kind=settings.form,
            adds=settings.adds_if_list,
            adds_if_list=settings.adds_if_list,
            replace=int(settings.replaces),
            protect_saved=settings.protect_saved,
        )

    def copy_requested(self, requests: Sequence[str]) -> None:
        parsed: list[_Request] = []
        for text in requests:
            request = self._parse(text)
            if request is None:
                continue
            if request.destination is None and not parsed:
                # leaving out the first one means that all others are copied
                everything = _Request(destination=("", "*"), options=request.options)
                parsed.append(everything)
            parsed.append(request)
        matching = self._match(parsed) if parsed else {}
        for index, request in enumerate(parsed):
            if request.is_assignment:
                self._set_value(request, request.value)
            elif request.is_text:
                self._set_text(request)
            elif request.destination is not None:
                for key in matching.get(index, ()):
                    self._copy(key, request)

    def _warn(self, text: str) -> None:
        self.values.session.warn(text)
        # with -v, it is told like any other tag
        self.values.say(0, f"Warning = {printable(text, _LONGEST_WARNING)}")

    # --- the arguments -----------------------------------------------------------------

    def _parse(self, text: str) -> _Request | None:
        """Return what an argument means, or ``None`` with a warning if it is not valid."""
        options = self._usual_options()
        found = _REDIRECTION.match(text.lower())
        if found is None:
            name = text.lower()
            if name.startswith("+"):
                name, options = name[1:], replace(options, replace=0)
            return self._source(name, options, None)
        operator = found[2]
        sign = ""
        is_text = False
        is_assignment = operator == "="
        value: str | None = None
        if operator == ">":
            name, target = found[1], found[4]
            if match := _SIGN_AT_END.search(name):
                name, sign = name[: match.start()], match[1]
            elif match := _SIGN_AT_START.match(target):
                target, sign = target[match.end() :], match[1]
        else:
            target, name = found[1], found[4]
            if match := _SIGN_AT_END.search(target):
                target, sign = target[: match.start()], match[1]
            if is_assignment:
                value = text[found.end(2) :] or ("" if target.endswith("^") else None)
                target = target.removesuffix("^")
            elif "$" in name:
                # it keeps its letters, and all spaces but the first one
                is_text, name = True, text[found.end(2) :].removeprefix(" ")
            elif match := _SIGN_AT_START.match(name):
                name, sign = name[match.end() :], match[1]
        if target.startswith("+"):
            target, options = target[1:], replace(options, replace=0)
        if not is_text and not is_assignment and not _VALID_NAME.fullmatch(name):
            hint = "Use '=' not '<' to assign a tag value"
            self._warn(f"Invalid tag name '{name}'. {hint}")
            return None
        if not _VALID_NAME.fullmatch(target):
            self._warn(f"Invalid tag name '{target}'")
            return None
        if sign:
            options = replace(
                options, adds=options.adds or sign == "+", deletes=sign == "-", shift=0
            )
        groups, _, target = target.rpartition(":")
        if target.endswith("#"):
            target, options = target[:-1], replace(options, kind="ValueConv")
        target = "*" if target == "all" else target
        if is_assignment:
            return _Request(
                destination=(groups, target),
                options=options,
                is_assignment=True,
                value=value,
            )
        if is_text:
            return _Request(name=name, destination=(groups, target), options=options, is_text=True)
        return self._source(name, options, (groups, target))

    def _source(
        self, name: str, options: SetOptions, destination: tuple[str, str] | None
    ) -> _Request:
        """Return a request for the tags with a name, which may begin with their groups."""
        is_excluded = name.startswith("-") and destination is None
        name = name.removeprefix("-")
        groups, _, name = name.rpartition(":")
        source_form = self.settings.form
        if name.endswith("#"):
            name, source_form = name[:-1], "ValueConv"
            if destination is None:
                options = replace(options, kind="ValueConv")
        name = "*" if name == "all" else name
        pattern = name_pattern(name) if name != "*" and ("*" in name or "?" in name) else None
        wanted, alternate = self._wanted_groups(groups)
        if destination is None and not is_excluded:
            destination = groups, "*" if pattern else name
            options = replace(options, protects_write_only=True)
        return _Request(
            groups=wanted,
            name=name,
            destination=destination,
            options=options,
            source_form=source_form,
            pattern=pattern,
            alternate=alternate,
        )

    def _wanted_groups(self, groups: str) -> tuple[tuple[tuple[int | None, str], ...], str]:
        found: list[tuple[int | None, str]] = []
        alternate = ""
        for group in groups.split(":"):
            match = re.match(r"\d*", group, re.ASCII)
            assert match is not None
            family, name = int(match[0]) if match[0] else None, group[match.end() :]
            if not family or family == 7:
                without_id = name.removeprefix("id-")
                family = 7 if without_id != name else family
                name = without_id
            if is_alternate(group) and name.capitalize() in self.tags.alternates:
                family, alternate = 8, name.capitalize()
            if name and name not in _ALL:
                found.append((family, name))
        return tuple(found), alternate

    # --- finding the tags ----------------------------------------------------------------

    def _match(self, requests: Sequence[_Request]) -> dict[int, list[str]]:
        """Return the keys of the tags for each request. An exclusion counts for those before."""
        found: dict[int, list[str]] = {}
        self._keep_messages()
        for key in self.keys:
            if not _MESSAGE.match(key):
                self._match_tag(key, requests, found, "")
        for name in sorted({request.alternate for request in requests if request.alternate}):
            borrowed = self.tags.find([f"{name}:all"])
            for key in sorted(borrowed, reverse=True):
                if key.partition(" ")[0] not in {"Error", "Warning"}:
                    self._match_tag(key, requests, found, name)
        return found

    def _match_tag(
        self, key: str, requests: Sequence[_Request], found: dict[int, list[str]], alternate: str
    ) -> None:
        name = key.partition(" ")[0].lower()
        groups: list[str] | None = None
        for index in range(len(requests) - 1, -1, -1):
            request = requests[index]
            has_own_value = request.is_text or request.is_assignment
            if has_own_value or request.alternate != alternate:
                continue
            if request.pattern is not None:
                if not request.pattern.fullmatch(name):
                    continue
            elif request.name not in {"*", name}:
                continue
            if request.groups:
                groups = groups or [group.lower() for group in self.tags.groups(key)]
                if not self._is_in(key, groups, request.groups):
                    continue
            if request.destination is None:
                break
            if self.tags.value(key, _form(self.values, self.settings)) is None:
                return
            found.setdefault(index, []).append(key)

    def _is_in(
        self, key: str, groups: list[str], wanted: tuple[tuple[int | None, str], ...]
    ) -> bool:
        for family, name in wanted:
            if family is None:
                if name not in groups:
                    return False
            elif family == 7:
                if not is_same_id(self.tags.tag_id(key), name):
                    return False
            elif family >= len(groups) or groups[family] != name:
                return False
        return True

    # --- setting -------------------------------------------------------------------------

    def _set_text(self, request: _Request) -> None:
        """Set a tag to a text with values in it."""
        problems: list[str] = []
        ignores_missing = self.values.session.has_option("IgnoreMinorErrors")
        text = TagText(self.tags, self.keys, problems.append, ignores_missing=ignores_missing)
        value: str | None = None
        try:
            value = text.insert(request.name)
        except MissingTagError as missing:
            problems.append(f"[minor] {missing}")
        if problems:
            self._warn_of_text(problems[-1])
            if value is None:
                return
        self._set_value(request, value)

    def _set_value(self, request: _Request, value: str | None) -> None:
        assert request.destination is not None
        groups, name = request.destination
        options = request.options
        if name == "*" or not ("*" in name or "?" in name):
            options = replace(options, protected=1)
        if groups:
            options = replace(options, group=groups)
        done = self.values.set(name, value, options)
        if done.count:
            self.result.names.add(name)
        if done.message:
            self.result.warnings.append(done.message)

    def _warn_of_text(self, problem: str) -> None:
        unwanted = self.values.session.option("NoWarning")
        texts = (problem, problem.removeprefix("[minor] "))
        if not (unwanted and any(re.search(str(unwanted), text) for text in texts)):
            self.result.warnings.append(problem)

    def _copy(self, key: str, request: _Request) -> None:
        assert request.destination is not None
        groups, name = request.destination
        options = request.options
        is_quiet = name == "*"
        if groups:
            parts: list[str] = []
            for part in groups.split(":"):
                if same := _SAME_GROUP.fullmatch(part):
                    part = same[1] + self.tags.group(key, int(same[1] or 1))
                    is_quiet = True
                parts.append(part)
            options = replace(options, group=":".join(parts))
        name = key if name == "*" else name
        info = self.tags.info(key)
        if request.name == "*" or request.pattern is not None:
            if info is not None and info.has("Binary") and write_rule(info).has("Protected"):
                return
            structures = str(self.tags.session.option("Struct"))
            options = replace(options, no_flat=structures == "2")
        elif not ("*" in name or "?" in name):
            options = replace(options, protected=1)
        if info is not None and info.has("MakerNotes"):
            options = self._with_offsets(key, options)
            self._keep_byte_order()
        value = self.tags.value(key, request.source_form or _form(self.values, self.settings))
        done = self.values.set(name, None if value is None else new_item(value), options)
        if done.message and not is_quiet:
            self.result.warnings.append(done.message)
        if done.count:
            self.result.names.add(key)


def new_item(value: FoundValue) -> NewItem:
    """Return a value that was read as one to write."""
    if isinstance(value, dict):
        return {name: new_item(item) for name, item in value.items()}
    if isinstance(value, list):
        return [new_item(item) for item in value]
    return value.decode("latin-1") if isinstance(value, bytes) else value
