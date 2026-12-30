"""Read the arguments of a command as ExifTool does.

ExifTool goes over them twice: what needs all the options, such as reading a file with a character
set, is done the second time.

Source: exiftool, the loops that parse command-line options.
"""

from __future__ import annotations

lazy import glob
lazy import re
lazy from collections.abc import Callable
lazy from dataclasses import field

lazy from exifmodern.compatibility import EXIFTOOL_COMPATIBILITY_VERSION
lazy from exifmodern.exiftool_command.command import (
    Command,
    CopyList,
    ListRequest,
    MainFormat,
    SavePoint,
)
lazy from exifmodern.exiftool_command.file_names import file_name_from_format
lazy from exifmodern.exiftool_command.imports import read_csv, read_json
lazy from exifmodern.exiftool_command.lists import list_of_languages
lazy from exifmodern.exiftool_command.messages import Messages
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.perl_text import system_name, system_path, words
lazy from exifmodern.table_engine.charsets import recode_text

_MINUS = re.compile(r"-|\xe2\x88\x92")
_STARTS_WITH_MINUS = re.compile(r"-|\xe2\x88\x92")
_TAG_IN_TEXT = re.compile(r"\$\{?((?:[-_0-9A-Z]+:)*[-_0-9A-Z?*]+)", re.IGNORECASE)
_ASSIGNMENT = re.compile(r"[^<]+(<?)=(.*)", re.DOTALL)
_GROUPS = r"^(?:[-_0-9A-Z]+:)*"
_MWG = re.compile(_GROUPS + r"1?mwg:", re.IGNORECASE)
_FILE_TAG = re.compile(_GROUPS + r"(filename|directory|testname)\b", re.IGNORECASE)
_FILE_TAG_AT_END = re.compile(r"\b(filename|directory|testname)#?$", re.IGNORECASE)
_GEO_TAG = re.compile(r"^((?:[-_0-9A-Z]+:)*)(geotag|geotime|geosync|geolocate)\b", re.IGNORECASE)
_GEOTIME = re.compile(_GROUPS + r"geotime\b", re.IGNORECASE)
_GEOTIME_AT_END = re.compile(r"\bgeotime#?$", re.IGNORECASE)
# the time of an image for a track, with fractions of seconds if it has them
_USUAL_GEOTIME = (
    "Geotime<${DateTimeOriginal#;$_=$self->GetValue('SubSecDateTimeOriginal','ValueConv') || $_}"
)
_VALID_TAG = re.compile(r"([-_0-9A-Z*]+:)*([-_0-9A-Z*?]+)#?", re.IGNORECASE)
_MWG_SOURCE = re.compile(r"([^<]+<\s*(.*\$\{?)?)?([-_0-9A-Z]+:)*1?mwg:", re.IGNORECASE | re.DOTALL)
_MWG_TARGET = re.compile(r"(.*>\s*)?([-_0-9A-Z]+:)*1?mwg:", re.IGNORECASE | re.DOTALL)
_FAILED_CONDITION = re.compile(r"\s*(not\s*)\$ok\s*", re.IGNORECASE)
_FORMATS_BY_TAG = re.compile(r"%[-+]?\d*[.:]?\d*[lu]?[tgso]")
_SEPARATOR_ESCAPES = {"t": "\t", "n": "\n", "r": "\r"}
_ARGUMENT_ESCAPES = {"a": "\a", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}
_CHARSET_TYPES = {
    "id3": "ID3",
    "iptc": "IPTC",
    "exif": "EXIF",
    "filename": "FileName",
    "photoshop": "Photoshop",
    "quicktime": "QuickTime",
    "riff": "RIFF",
}
# options that only set one of the API, by names in lower case
_SETTINGS: dict[str, tuple[str, int]] = {
    "a": ("Duplicates", 1),
    "duplicates": ("Duplicates", 1),
    "-a": ("Duplicates", 0),
    "-duplicates": ("Duplicates", 0),
    "-composite": ("Composite", 0),
    "composite": ("Composite", 1),
    "m": ("IgnoreMinorErrors", 1),
    "ignoreminorerrors": ("IgnoreMinorErrors", 1),
    "n": ("PrintConv", 0),
    "-printconv": ("PrintConv", 0),
    "-n": ("PrintConv", 1),
    "printconv": ("PrintConv", 1),
    "scanforxmp": ("ScanForXMP", 1),
    "struct": ("Struct", 1),
    "-struct": ("Struct", 0),
}
# options that take the next argument as the value of one of the API, whatever it is
_SETTINGS_WITH_VALUE = {"globaltimeshift": "GlobalTimeShift", "password": "Password"}
# these belong to the loop over commands
_LOOP_OPTIONS = re.compile(r"execute\d*|common_args|-", re.IGNORECASE)
# Perl can forget its tables with this
_IGNORED = re.compile(r"purge\d*", re.IGNORECASE)
_GROUP_TO_LIST = re.compile(r"(?:-|\xe2\x88\x92)(.+):(all|\*)", re.IGNORECASE)
_FORMATS: dict[str, MainFormat] = {
    "h": "html",
    "htmlformat": "html",
    "php": "php",
    "x": "xml",
    "xmlformat": "xml",
}


class _Refused(Exception):
    """The command cannot go on. The argument is what to print."""


@dataclass(slots=True)
class ArgumentReader:
    """Reads the arguments of one command from those that are left.

    ``arguments`` is changed: what comes after the command stays in it.
    """

    arguments: list[str]
    messages: Messages
    # those for all commands, which come after the ones of each
    common: list[str] = field(default_factory=list)
    # others that wait until a file with arguments ends
    waiting: list[str] = field(default_factory=list)
    # whether the command before this one failed
    has_failed_before: bool = False
    # reads the arguments in a file, which may go on to be read by later commands
    read_file: Callable[[str], bool] = field(default=lambda name: False)
    # called when there are no more arguments. Returns whether there are more now.
    read_more: Callable[[], bool] = field(default=lambda: False)
    set_stay_open: Callable[[str], None] = field(default=lambda value: None)
    command: Command = field(default_factory=Command)
    execute_id: str | None = None
    was_executed: bool = False
    # an option that needs no files was there
    is_helped: bool = False
    is_bad: bool = False
    # the program has to wait at its end
    pauses: bool = False
    _is_second: bool = False
    _later: list[str] = field(default_factory=list)
    _has_only_files: bool = False
    _copy_file: str = ""
    # where names of tags go: "File", "CSV" or nothing
    _tags_from: str = ""
    _saves: int = 0
    # which time to look up in a track, or an empty text if the arguments tell it
    _geotime: str | None = None

    # --- the arguments -----------------------------------------------------------------

    def _next(self) -> str | None:
        return self.arguments.pop(0) if self.arguments else None

    def _value(self, problem: str, *, may_be_empty: bool = True) -> str:
        value = self._next()
        if value is None or not (value or may_be_empty):
            raise _Refused(problem)
        return value

    def _is_at_execute(self) -> bool:
        if not self.arguments or self._has_only_files:
            return False
        found = re.fullmatch(r"(?:-|\xe2\x88\x92)execute(\d+)?", self.arguments[0], re.IGNORECASE)
        if found is None:
            return False
        self.execute_id = found[1] or ""
        return True

    def read_first(self) -> None:
        """Take a first look at the arguments, up to -execute or the last one."""
        left: int | None = None
        while True:
            is_at_execute = self._is_at_execute()
            if self.arguments and not is_at_execute:
                self._take()
                continue
            if not is_at_execute and self.read_more():
                continue
            if self.is_bad and not is_at_execute:
                self.common.clear()
            if self.common and left is None and not self.is_bad:
                left = len(self.arguments) + len(self.waiting)
                self.arguments[:0] = self.common
                if not left:
                    self.common.clear()
                continue
            if left is not None:
                self._drop_repeated(left)
            self._finish_first()
            if is_at_execute:
                self.was_executed = self.is_helped = True
                # it may have been left out with those before
                del self.arguments[:1]
            return

    def _finish_first(self) -> None:
        """Set what the second look needs from all options of the first one."""
        command, options = self.command, self.command.options
        command.uses_mwg |= any(map(_MWG.match, [*command.tags, *command.requested]))
        if command.is_forced:
            if options.get("MissingTagValue") is None:
                options.set("MissingTagValue", "-")
            command.forced_value = str(options.get("MissingTagValue"))

    def _drop_repeated(self, left: int) -> None:
        """Leave out what common arguments would do again and again, after an -execute in them."""
        extra = len(self.arguments) + len(self.waiting) - left
        if extra > 0:
            first = self.arguments[0]
            self.messages.warn(
                f"Ignoring -common_args from {first} onwards to avoid infinite recursion"
            )
            del self.arguments[:extra]

    def read_again(self) -> None:
        """Do what had to wait for all options."""
        rest, self.arguments[:] = self.arguments[:], self._later
        self._is_second, self._has_only_files = True, False
        while self.arguments:
            self._take()
        self.arguments[:] = rest
        if self._geotime:
            self._take_usual_geotime(self._geotime)
        self._recode_names()

    def _recode_names(self) -> None:
        """Change the names of files from the character set of the user to that of the system.

        Source: ../exiftool/lib/Image/ExifTool.pm, sub EncodeFileName.
        """
        command = self.command
        charset = str(command.options.get("CharsetFileName") or "UTF8")
        if charset == "UTF8":
            return

        def recoded(name: str) -> str:
            return recode_text(name, charset, "UTF8", "MM")

        command.files = [*map(recoded, command.files)]
        command.output = None if command.output is None else recoded(command.output)
        command.text_output = recoded(command.text_output)
        command.copies = {recoded(name): copies for name, copies in command.copies.items()}
        prefix = "TagsFromFile="
        command.assignments = [
            recoded(assignment)
            if isinstance(assignment, str) and assignment.startswith(prefix)
            else assignment
            for assignment in command.assignments
        ]
        command.alternate_files = {
            group: recoded(name) for group, name in command.alternate_files.items()
        }

    def _take_usual_geotime(self, request: str) -> None:
        """Copy the time of each file to Geotime, if a track is given without any time."""
        if self._copy_file != "@":
            self._add_copies("@")
        self.command.copies["@"].requests.append(request)
        self.command.usual_geotime = request

    def _take(self) -> None:
        argument = self._next()
        assert argument is not None
        if self.is_bad:
            return
        try:
            self._take_argument(argument)
        except _Refused as refused:
            self.messages.fail(str(refused))
            self.is_bad = True

    def _take_argument(self, argument: str) -> None:
        minus = None if self._has_only_files else _STARTS_WITH_MINUS.match(argument)
        if minus is None:
            self._take_file(argument)
            return
        option = argument[minus.end() :]
        if second := re.match(r"\xe2\x88\x92", option):
            option = "-" + option[second.end() :]
        if option == "-":
            if not self._is_second:
                self._later.append("--")
            self._has_only_files = True
            return
        if self._take_known(option):
            return
        if option == "":
            self.command.files.append("-")
            self.command.uses_stdin = True
        elif len(option) == 1 and option != "*":
            raise _Refused(f"Unknown option -{option}")
        elif found := _ASSIGNMENT.match(option):
            self._take_assignment(option, found)
        else:
            self._take_tag(option)

    def _take_file(self, argument: str) -> None:
        if not self._is_second:
            self._later.append(argument)
            return
        self.command.files.append(argument)
        self.command.uses_stdin = self.command.uses_stdin or argument == "-"

    def _wait(self, *arguments: str) -> bool:
        """Leave something for the second time. Return ``False`` if this is it."""
        if self._is_second:
            return False
        self._later.extend(arguments)
        return True

    # --- options -----------------------------------------------------------------------

    def _take_known(self, option: str) -> bool:
        """Handle an option if it is one."""
        lower = option.lower()
        if lower in _SETTINGS:
            self.command.options.set(*_SETTINGS[lower])
            return True
        if lower in _SETTINGS_WITH_VALUE:
            self.command.options.set(_SETTINGS_WITH_VALUE[lower], self._next())
            return True
        for pattern, take in _OPTIONS:
            if found := pattern.fullmatch(option):
                take(self, option, found)
                return True
        return _IGNORED.fullmatch(option) is not None

    def _set(self, name: str, value: str | int | None) -> None:
        if problem := self.command.options.set(name, value):
            self.messages.warn(problem)

    def _take_copy_source(self, option: str, found: re.Match[str]) -> None:
        name = found[2][1:] if found[2] else self._next() or ""
        if not name:
            raise _Refused("File must be specified for -tagsFromFile option")
        self._add_copies(name, replaces=(found[1] or "").lower() != "add")

    def _add_copies(self, name: str, *, replaces: bool = True) -> None:
        """Begin a list of tags to copy from a file. Source: sub AddSetTagsFile."""
        command = self.command
        if name in command.copies:
            command.earlier_copies.setdefault(name, []).append(command.copies[name])
        self._saves += 1
        command.copies[name] = CopyList(self._saves, replaces)
        command.assignments += [SavePoint(self._saves), f"TagsFromFile={name}"]
        self._copy_file, self._tags_from = name, "File"

    def _take_argument_file(self, option: str, found: re.Match[str]) -> None:
        name = self._value("Expecting filename for -@ option", may_be_empty=False)
        if not self.read_file(name):
            raise _Refused(f"Error opening arg file {name}")

    def _take_api_option(self, option: str, found: re.Match[str]) -> None:
        setting = self._next()
        if not setting:
            self._take_list_of_values("api", setting)
            return
        name, equals, text = setting.partition("=")
        value: str | int | None = text if equals else 1
        if name.endswith("^"):
            name = name[:-1]
        elif value == "":
            value = None
        self._set(name, value)

    def _take_binary(self, option: str, found: re.Match[str]) -> None:
        self.command.is_binary = not found[1]
        self.command.hides_binary = bool(found[1])
        self._set("Binary", None if found[1] else 1)
        self._set("NoPDFList", None if found[1] else 1)

    def _take_format(self, option: str, found: re.Match[str]) -> None:
        name, what = ("CoordFormat", "coordinate") if option[0] in "cC" else ("DateFormat", "date")
        problem = f"Expecting {what} format for -{name[0].lower()} option"
        self._set(name, self._value(problem, may_be_empty=False))

    def _take_charset(self, option: str, found: re.Match[str]) -> None:
        charset = self._following_word()
        if not charset:
            self._take_list_of_values("charset", charset)
            return
        kind, equals, name = charset.partition("=")
        if not equals or kind.lower() == "exiftool":
            self._set("Charset", name if equals else charset)
            self.command.given_charset = str(self.command.options.get("Charset") or "UTF8")
        elif kind.lower() in _CHARSET_TYPES:
            self._set(f"Charset{_CHARSET_TYPES[kind.lower()]}", name)
        else:
            self.messages.warn(f"Unknown type for -charset option: {kind}")

    def _following_word(self) -> str | None:
        """Take the next argument, unless it is an option or there is none."""
        if not self.arguments or _MINUS.match(self.arguments[0]):
            return None
        return self._next()

    def _take_list_of_values(self, option: str, value: str | None) -> None:
        """Print what an option can have if it has no value."""
        if self._wait(f"-{option}", *([] if value is None else [value])):
            return
        self._ask_for_list(option)

    def _ask_for_list(self, kind: str, group: str | None = None) -> None:
        self.command.lists.append(ListRequest(kind, group))
        self.is_helped = True

    def _take_list(self, option: str, found: re.Match[str]) -> None:
        """Ask for a list, which may be about a group such as that in -EXIF:all."""
        kind = (found[1] or "").lower()
        group = None
        if kind in {"", "w", "x"} and self.arguments:
            group = _GROUP_TO_LIST.fullmatch(self.arguments[0])
        following = [] if group is None else [self.arguments.pop(0)]
        if self._wait(f"-{option}", *following):
            self.command.uses_mwg |= group is not None and group[1].lower() == "mwg"
            return
        # ExifTool compares these with their case
        is_for_all = group is None or group[1] in {"all", "*"}
        self._ask_for_list(kind, None if is_for_all or group is None else group[1])

    def _take_version(self, option: str, found: re.Match[str]) -> None:
        if not self._wait("-ver"):
            self._ask_for_list("ver")

    def _take_pause(self, option: str, found: re.Match[str]) -> None:
        self.pauses = True

    def _take_nothing(self, option: str, found: re.Match[str]) -> None:
        self.is_helped = True

    def _take_config(self, option: str, found: re.Match[str]) -> None:
        self.messages.warn("Ignored -config option (not first on command line)")
        self._next()

    def _take_import(self, option: str, found: re.Match[str]) -> None:
        command = self.command
        kind = "CSV" if found[1].lower() == "csv" else "JSON"
        if not found[2]:
            if kind == "JSON":
                command.main_format = "json"
                self._set("Duplicates", 1)
            else:
                command.is_csv = True
            return
        if not self._is_second:
            if command.tags:
                self.messages.warn(f"Tag arguments should come after the -{found[1]}= option")
            self._later.append(f"-{option}")
            self._saves += 1
            command.import_save = self._saves
            command.assignments.append(SavePoint(self._saves))
            self._tags_from = "CSV"
            return
        adds, name = found[2].startswith("+"), found[2].removeprefix("+")[1:]
        command.adds_imports = command.adds_imports or adds
        self.messages.says_on_stderr = self.messages.says_on_stderr or command.uses_stdin
        if command.is_verbose:
            self.messages.say(f"Reading {kind} file {name}")
        problem = self._read_import(kind, name)
        if problem:
            self.messages.warn(problem)
        command.import_kind = kind

    def _read_import(self, kind: str, name: str) -> str:
        """Read a file with tags for other files. Return what is wrong with it."""
        options, database = self.command.options, self.command.database
        marker = self.command.forced_value
        try:
            with system_path(name).open("rb") as file:
                text = file.read().decode("latin-1")
        except OSError:
            return f"Error opening {kind} file '{name}'"
        if kind == "CSV":
            return read_csv(text, database, marker, str(options.get("CSVDelim") or ","))
        return read_json(text, database, marker, str(options.get("Charset") or "UTF8"))

    def _take_delimiter(self, option: str, found: re.Match[str]) -> None:
        text = self._value("Expecting argument for -csvDelim option")
        if '"' in text:
            raise _Refused("CSV delimiter can not contain a double quote")
        escapes = {**_SEPARATOR_ESCAPES, "\\": "\\"}
        text = re.sub(r"\\(.)", lambda part: escapes.get(part[1], part[0]), text)
        self._set("CSVDelim", text)

    def _take_comparison(self, option: str, found: re.Match[str]) -> None:
        self.command.compares_with = self._value(f"Expecting file name for -{option} option")

    def _take_originals(self, option: str, found: re.Match[str]) -> None:
        deletes = option.lower().startswith("delete")
        self.command.originals = 0 if not deletes else 2 if option.endswith("!") else 1

    def _take_directory_as_file(self, option: str, found: re.Match[str]) -> None:
        self.command.treats_directory_as_file = True

    def _take_escape(self, option: str, found: re.Match[str]) -> None:
        match option.lower():
            case "ec" | "escapec":
                self.command.escapes_c = True
            case "ex" | "escapexml":
                self.command.escapes_xml = True
            case _:
                self.command.escapes_html = True

    def _take_no_composite(self, option: str, found: re.Match[str]) -> None:
        self._set("Composite", int(option == "-e"))

    def _take_echo(self, option: str, found: re.Match[str]) -> None:
        text = self._next()
        if text is None:
            return
        number = int(found[1] or 0) or 1
        if number > 4:
            self.messages.warn("Invalid -echo number")
            return
        self.is_helped = True
        match number:
            case 1:
                self.messages.print(f"{text}\n")
            case 2:
                self.messages.print_error(f"{text}\n")
            case 3:
                self.command.stdout_after.append(text)
            case _:
                self.command.stderr_after.append(text)

    def _take_embedded(self, option: str, found: re.Match[str]) -> None:
        self._set("ExtractEmbedded", int(found[2] or 0) or 1)
        self._set("Duplicates", 1)

    def _take_list_file(self, option: str, found: re.Match[str]) -> None:
        name = self._value(f"Expecting file name for -{option} option")
        kinds = int(found[1] or 0)
        # ExifTool has 0x016 for the last one, which overlaps with the others
        masks = (0x01, 0x02, 0x04, 0x08, 0x016)
        for index, mask in enumerate(masks):
            if kinds & mask or (index == 0 and not kinds):
                self.command.lists_of_files[index] = name
        if found[2] and (path := system_path(name)).exists():
            path.unlink()

    def _take_extension(self, option: str, found: re.Match[str]) -> None:
        extension = self._value("Expecting extension for -ext option").removeprefix(".")
        is_wanted = not option.startswith("-")
        self.command.filters[extension.upper()] = is_wanted
        self.command.only_filtered |= is_wanted and not found[1]

    def _take_force(self, option: str, found: re.Match[str]) -> None:
        self.command.is_forced = True

    def _take_base(self, option: str, found: re.Match[str]) -> None:
        self._set("FixBase", found[1])

    def _take_fast(self, option: str, found: re.Match[str]) -> None:
        self._set("FastScan", found[1] or 1)

    def _take_alternate_file(self, option: str, found: re.Match[str]) -> None:
        name = self._value("Expecting file name for -file option", may_be_empty=False)
        self.command.alternate_files[option.capitalize()] = name

    def _take_order(self, option: str, found: re.Match[str]) -> None:
        tag, number = self._next(), int(found[1] or 0)
        command = self.command
        command.order_speed = min(number, command.order_speed) if command.order else number
        if tag is not None:
            command.order.append(tag)

    def _take_groups(self, option: str, found: re.Match[str]) -> None:
        command, name = self.command, (found[2] or "").lower()
        text = found[3]
        command.group_families = tuple(map(int, re.findall(r"\d+", text))) or (0,)
        command.keeps_empty_groups = text.startswith(":")
        command.names_groups = name == "roupnames" if name else found[1] == "G"
        if re.search(r"\b5\b", text):
            self._set("SavePath", 1)
        if re.search(r"\b6\b", text):
            self._set("SaveFormat", 1)

    def _take_track(self, option: str, found: re.Match[str]) -> None:
        name = self._next() or ""
        if self._wait("-geotag", name):
            return
        if not name:
            raise _Refused("Expecting file name for -geotag option")
        names = [name]
        if re.search(r"[*?]", name):
            # ``Path.glob`` would also find hidden files, and change the names
            names = sorted(map(words, glob.glob(system_name(name))))  # noqa: PTH207
            if not names:
                raise _Refused("No matching file found for -geotag option")
        # only the last one goes before the other assignments
        self.command.assignments += [f"geotag={path}" for path in names[:-1]]
        assignment = f"geotag={names[-1]}"
        found_assignment = _ASSIGNMENT.match(assignment)
        assert found_assignment is not None
        self._take_assignment(assignment, found_assignment)

    def _take_main_format(self, option: str, found: re.Match[str]) -> None:
        """An option for the output of what is read, which replaces the one before it."""
        self.command.main_format = _FORMATS[option.lower()]
        if self.command.main_format == "html":
            self.command.escapes_html = True
        else:
            self._set("Duplicates", 1)

    def _take_html_dump(self, option: str, found: re.Match[str]) -> None:
        self.command.verbosity = (self.command.verbosity or 0) + 1
        self.command.main_format = "html_dump"
        if found[1]:
            self._set("HtmlDumpBase", found[1])

    def _take_plot(self, option: str, found: re.Match[str]) -> None:
        self.command.is_plotting = True

    def _take_tabs(self, option: str, found: re.Match[str]) -> None:
        self.command.is_tab_separated = True

    def _take_argument_format(self, option: str, found: re.Match[str]) -> None:
        self.command.is_argument_format = True

    def _take_ids(self, option: str, found: re.Match[str]) -> None:
        self.command.tag_ids = "H" if option == "H" or option.lower() == "hex" else "D"

    def _take_shortness(self, option: str, found: re.Match[str]) -> None:
        command = self.command
        if option == "l" or option.lower() == "long":
            command.shortness -= 1
        elif option == "S" or option.lower() == "veryshort":
            command.shortness += 2
        else:
            command.shortness = int(found[1]) if found[1] else command.shortness + 1

    def _take_sort(self, option: str, found: re.Match[str]) -> None:
        self.command.is_sorted = not option.startswith("-")

    def _take_ignored(self, option: str, found: re.Match[str]) -> None:
        name = self._value("Expecting directory name for -i option")
        self.command.ignored.add(name)
        self.command.ignores_hidden |= name == "HIDDEN"

    def _take_condition(self, option: str, found: re.Match[str]) -> None:
        condition = self._value("Expecting expression for -if option")
        command = self.command
        speed = int(found[1]) if found[1] else None
        known = command.condition_speed
        if not command.conditions or speed is None or (known is not None and known > speed):
            command.condition_speed = speed
        if _FAILED_CONDITION.fullmatch(condition) and not self.has_failed_before:
            command.fails_condition = True
        command.requested += _TAG_IN_TEXT.findall(condition)
        command.conditions.append(condition)

    def _take_language(self, option: str, found: re.Match[str]) -> None:
        language = self._following_word()
        self.command.language = ""
        if not language:
            self._take_list_of_values("lang", language)
            return
        code = re.sub(r"[-A-Z]", lambda part: "_" if part[0] == "-" else part[0].lower(), language)
        self.command.language = code
        self._set("Lang", code)
        if code != (self.command.options.get("Lang") or "en"):
            languages = words(list_of_languages(self.command))
            message = f"Invalid or unsupported language '{code}'.\n{languages}"
            raise _Refused(message.removesuffix("\n"))

    def _take_latin(self, option: str, found: re.Match[str]) -> None:
        self._set("Charset", "Latin")

    def _take_list_item(self, option: str, found: re.Match[str]) -> None:
        text = self._next()
        if text is None or not re.fullmatch(r"[+-]?\d+", text):
            self.messages.warn("Expecting integer for -listItem option")
            return
        self._set("ListItem", int(text))

    def _take_output(self, option: str, found: re.Match[str]) -> None:
        self.command.output_needs_change = bool(found[1])
        self.command.output = self._value("Expected output file or directory name for -o option")

    def _take_overwriting(self, option: str, found: re.Match[str]) -> None:
        self.command.overwrites = 2 if found[1] else 1

    def _take_print_format(self, option: str, found: re.Match[str]) -> None:
        text = self._next()
        if self._wait(f"-{option}", *([] if text is None else [text])):
            return
        if text is None:
            self.messages.fail("Must specify file or expression for -p option")
            return
        path = system_path(text)
        if "\n" not in text and path.is_file():
            with path.open("rb") as file:
                text = file.read().decode("latin-1")
        elif not (option.endswith("-") or self.command.is_binary):
            text += "\n"
        # only a line feed ends a line in Perl
        self.command.templates += re.findall(r"[^\n]*\n|[^\n]+$", text)
        requested = _TAG_IN_TEXT.findall(text)
        self.command.requested += requested
        self.command.uses_mwg |= any(map(_MWG.match, requested))

    def _take_keep_times(self, option: str, found: re.Match[str]) -> None:
        self.command.keeps_times = True

    def _take_progress(self, option: str, found: re.Match[str]) -> None:
        command = self.command
        command.progress_step = int(found[1] or 0) or 1
        if found[2]:
            title = found[2][1:] or "ExifTool %p%%"
            command.window_title = title
            if re.search(r"%\d*[bpr]", title) and command.progress is None:
                command.progress = 0
        else:
            command.progress = 1
            if command.verbosity is None:
                command.verbosity = 0

    def _take_quiet(self, option: str, found: re.Match[str]) -> None:
        self.messages.quietness += 1
        self.command.quietness += 1

    def _take_recursion(self, option: str, found: re.Match[str]) -> None:
        self.command.recursion = 2 if found[1] else 1

    def _take_requirement(self, option: str, found: re.Match[str]) -> None:
        version = self._next() or ""
        if not re.fullmatch(r"[+-]?(?=\d|\.\d)\d*(\.\d*)?([Ee]([+-]?\d+))?", version):
            raise _Refused("Expecting version number for -require option")
        if float(EXIFTOOL_COMPATIBILITY_VERSION) < float(version):
            raise _Refused(f"Requires ExifTool version {version} or later")

    def _take_separator(self, option: str, found: re.Match[str]) -> None:
        separator = self._value("Expecting list item separator for -sep option")
        self._set("ListSep", separator)
        self.command.joins_lists = True
        self.command.binary_separators.append(
            re.sub(
                r"\\(.)",
                lambda part: _SEPARATOR_ESCAPES.get(part[1], part[1]),
                separator,
                flags=re.DOTALL,
            )
        )
        # spaces match any white space, and none as well if there is something else
        pattern = re.sub(r"[^A-Za-z_0-9]", lambda part: f"\\{part[0]}", separator)
        pattern = re.sub(r"(\\ )+", r"\\s*", pattern)
        self._set("ListSplit", r"\s+" if pattern == r"\s*" else pattern)

    def _take_source_format(self, option: str, found: re.Match[str]) -> None:
        text = self._next()
        if text is None:
            self.messages.warn("Expecting FMT for -srcfile option")
            return
        self.command.source_formats.append(text)

    def _take_stay_open(self, option: str, found: re.Match[str]) -> None:
        value = self._next()
        if value is None:
            self.messages.warn("Expecting argument for -stay_open option")
            return
        self.set_stay_open(value)

    def _take_table(self, option: str, found: re.Match[str]) -> None:
        self.command.is_tab_separated = self.command.is_forced = True
        self.command.shortness += 2
        self._take_quiet(option, found)

    def _take_unknown(self, option: str, found: re.Match[str]) -> None:
        more = 2 if option.lower() == "unknown2" or option == "U" else 1
        self._set("Unknown", int(self.command.options.get("Unknown") or 0) + more)

    def _take_module(self, option: str, found: re.Match[str]) -> None:
        name = self._value("Expecting module name for -use option", may_be_empty=False)
        if name.lower() == "mwg":
            self.command.uses_mwg = True
            return
        if re.search(r"[^\w:]", name, re.ASCII):
            raise _Refused(f"Invalid module name: {name}")
        raise _Refused(f"Error using module {name}")

    def _take_user_value(self, option: str, found: re.Match[str]) -> None:
        text = self._value("Expected parameter for -userParam option")
        self._set("UserParam", text if "=" in text else f"{text}=1")

    def _take_verbosity(self, option: str, found: re.Match[str]) -> None:
        known = self.command.verbosity or 0
        self.command.verbosity = int(found[1]) if found[1] else known + 1

    def _take_text_output(self, option: str, found: re.Match[str]) -> None:
        text = self._next()
        if not text:
            self.messages.warn(f"Expecting argument for -{option} option")
        command = self.command
        command.text_output = text if text and text != "0" else ""
        command.text_overwrites = int("!" in found[2]) + 2 * int("+" in found[2])
        is_by_tag = found[1] == "W" or found[1].lower() == "tagout"
        appends = command.text_overwrites >= 2 and not _FORMATS_BY_TAG.search(command.text_output)
        command.is_text_by_tag = is_by_tag and not appends
        command.is_text_name_whole = is_by_tag

    def _take_text_extension(self, option: str, found: re.Match[str]) -> None:
        extension = self._value("Expecting extension for -wext option")
        is_wanted = not option.startswith("-")
        if not is_wanted:
            self.command.text_extensions["*"] = True
        self.command.text_extensions[extension.removeprefix(".").lower()] = is_wanted

    def _take_write_mode(self, option: str, found: re.Match[str]) -> None:
        mode = self._value(f"Expecting argument for -{option} option")
        if not re.fullmatch(r"[wcg]*", mode, re.IGNORECASE):
            raise _Refused(f"Invalid argument for -{option} option")
        self._set("WriteMode", mode)

    def _take_exclusion(self, option: str, found: re.Match[str]) -> None:
        tag = self._value("Expecting tag name for -x option")
        self._exclude(re.sub(r"\ball\b", "*", tag, flags=re.IGNORECASE))

    def _take_compression(self, option: str, found: re.Match[str]) -> None:
        self.command.reads_compressed = True
        self._set("Compress", 1)
        self._set("XMPShorthand", 1)

    # --- tags --------------------------------------------------------------------------

    def _exclude(self, tag: str) -> None:
        if not self._tags_from:
            self.command.exclusions.append(tag)
        elif self._tags_from == "CSV":
            self.command.import_exclusions.append(tag)
        else:
            self.command.copies[self._copy_file].requests.append(f"-{tag}")

    def _take_assignment(self, option: str, found: re.Match[str]) -> None:
        command, value = self.command, found[2]
        if found[1] and value and (value == "@" or file_name_from_format(value) is None):
            # what is set before a value from a file for each file is kept
            self._saves += 1
            command.assignments.append(SavePoint(self._saves))
        command.assignments.append(option)
        if _MWG.match(option):
            command.uses_mwg = True
        elif _FILE_TAG.match(option):
            command.may_rename = True
        elif geo := _GEO_TAG.match(option):
            name = geo[2].lower()
            if name == "geotime":
                self._geotime = ""
                return
            # these have to be set before the times
            command.assignments.insert(0, command.assignments.pop())
            if name == "geotag" and value and self._geotime != "":
                self._geotime = geo[1] + _USUAL_GEOTIME

    def _take_tag(self, option: str) -> None:
        command = self.command
        direction = re.search(r"[<>]", option)
        if not self._copy_file and self._tags_from != "CSV" and direction:
            self._add_copies("@")
        if self._tags_from == "CSV":
            tags = command.import_exclusions if option.startswith("-") else command.tags
            tags.append(option.removeprefix("-"))
            return
        if not self._copy_file:
            tags = command.exclusions if option.startswith("-") else command.tags
            option = option.removeprefix("-")
            if not _VALID_TAG.fullmatch(option):
                self.messages.warn(f'Invalid TAG name: "{option}"')
            tags.append(option)
            return
        command.copies[self._copy_file].requests.append(option)
        if direction and direction[0] == ">":
            command.uses_mwg |= _MWG_TARGET.match(option) is not None
            command.may_rename |= _FILE_TAG_AT_END.search(option) is not None
            self._geotime = "" if _GEOTIME_AT_END.search(option) else self._geotime
        else:
            command.uses_mwg |= _MWG_SOURCE.match(option) is not None
            command.may_rename |= _FILE_TAG.match(option) is not None
            self._geotime = "" if _GEOTIME.match(option) else self._geotime


type _Taker = Callable[[ArgumentReader, str, re.Match[str]], None]


def _any_case(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.IGNORECASE | re.ASCII | re.DOTALL)


# in ExifTool's order. Letters without another name have their case.
_OPTIONS: tuple[tuple[re.Pattern[str], _Taker], ...] = (
    (_any_case(r"list([wfrdx]|wf|g\d*|geo)?"), ArgumentReader._take_list),
    (_any_case("ver"), ArgumentReader._take_version),
    (_any_case(r"(all|add)?tagsfromfile(=.*)?"), ArgumentReader._take_copy_source),
    (re.compile("@"), ArgumentReader._take_argument_file),
    (_any_case("api"), ArgumentReader._take_api_option),
    (_any_case("arg(?:s|format)"), ArgumentReader._take_argument_format),
    (_any_case("(-?)b(?:inary)?"), ArgumentReader._take_binary),
    (_any_case("c(?:oordFormat)?"), ArgumentReader._take_format),
    (_any_case("charset"), ArgumentReader._take_charset),
    (_any_case("config"), ArgumentReader._take_config),
    (_any_case(r"(csv|j(?:son)?)(\+?=.*)?"), ArgumentReader._take_import),
    (_any_case("csvdelim"), ArgumentReader._take_delimiter),
    (re.compile("d|(?i:dateformat)"), ArgumentReader._take_format),
    (re.compile("D|(?i:decimal)|H|(?i:hex)"), ArgumentReader._take_ids),
    (_any_case("diff"), ArgumentReader._take_comparison),
    (_any_case("delete_original!?|restore_original"), ArgumentReader._take_originals),
    (_any_case("list_dir"), ArgumentReader._take_directory_as_file),
    (re.compile("-?e"), ArgumentReader._take_no_composite),
    (
        re.compile("E|(?i:escapehtml|eh|ec|escapec|ex|escapexml)"),
        ArgumentReader._take_escape,
    ),
    (_any_case(r"echo(\d)?"), ArgumentReader._take_echo),
    (_any_case(r"(ee|extractembedded)(\d*)"), ArgumentReader._take_embedded),
    (_any_case(r"efile(\d+)?(!)?"), ArgumentReader._take_list_file),
    (_any_case(r"-?ext(?:ension)?(\+)?"), ArgumentReader._take_extension),
    (re.compile("f|(?i:forceprint)"), ArgumentReader._take_force),
    (re.compile(r"(?:F|(?i:fixbase))([-+]?\d*)"), ArgumentReader._take_base),
    (_any_case(r"fast(\d*)"), ArgumentReader._take_fast),
    (_any_case(r"file\d+"), ArgumentReader._take_alternate_file),
    (_any_case(r"fileorder(\d*)"), ArgumentReader._take_order),
    (_any_case(r"(g)(roupHeadings|roupNames)?([\d:]*)"), ArgumentReader._take_groups),
    (_any_case("geotag"), ArgumentReader._take_track),
    (re.compile("h|X|(?i:htmlformat|php|xmlformat)"), ArgumentReader._take_main_format),
    (_any_case(r"htmldump([-+]?\d+)?"), ArgumentReader._take_html_dump),
    (_any_case("i(?:gnore)?"), ArgumentReader._take_ignored),
    (_any_case(r"if(\d*)"), ArgumentReader._take_condition),
    (re.compile("L|(?i:latin)"), ArgumentReader._take_latin),
    (_any_case("k|pause"), ArgumentReader._take_pause),
    (_any_case("lang"), ArgumentReader._take_language),
    (_any_case("listitem"), ArgumentReader._take_list_item),
    (_any_case("nop"), ArgumentReader._take_nothing),
    (_any_case("o(?:ut)?(-?)"), ArgumentReader._take_output),
    (_any_case("overwrite_original(_in_place)?"), ArgumentReader._take_overwriting),
    (_any_case("plot"), ArgumentReader._take_plot),
    (re.compile("p-?|(?i:printformat)-?"), ArgumentReader._take_print_format),
    (re.compile("P|(?i:preserve)"), ArgumentReader._take_keep_times),
    (_any_case(r"progress(\d*)(:.*)?"), ArgumentReader._take_progress),
    (_any_case("q(?:uiet)?"), ArgumentReader._take_quiet),
    (_any_case(r"r(?:ecurse)?(\.?)"), ArgumentReader._take_recursion),
    (_any_case("require"), ArgumentReader._take_requirement),
    (
        re.compile(r"l|S|(?i:long|veryshort|s(?:hort)?(\d*))"),
        ArgumentReader._take_shortness,
    ),
    (_any_case("sep(?:arator)?"), ArgumentReader._take_separator),
    (_any_case("-?sort"), ArgumentReader._take_sort),
    (_any_case("srcfile"), ArgumentReader._take_source_format),
    (_any_case("stay_open"), ArgumentReader._take_stay_open),
    (re.compile("t|tab"), ArgumentReader._take_tabs),
    (re.compile("T|(?i:table)"), ArgumentReader._take_table),
    (_any_case("u|unknown2?"), ArgumentReader._take_unknown),
    (_any_case("use"), ArgumentReader._take_module),
    (_any_case("userparam"), ArgumentReader._take_user_value),
    (_any_case(r"v(?:erbose)?(\d*)"), ArgumentReader._take_verbosity),
    (_any_case(r"(w|textout|tagout)([!+]*)"), ArgumentReader._take_text_output),
    (_any_case("-?(?:wext|tagoutext)"), ArgumentReader._take_text_extension),
    (_any_case("wm|writemode"), ArgumentReader._take_write_mode),
    (re.compile("x|(?i:exclude)"), ArgumentReader._take_exclusion),
    (_any_case("z(?:ip)?"), ArgumentReader._take_compression),
)


def is_option(name: str) -> bool:
    """Whether a name after a minus sign is not taken for a tag."""
    return (
        len(name) < 2
        or name.lower() in _SETTINGS
        or name.lower() in _SETTINGS_WITH_VALUE
        or any(pattern.fullmatch(name) for pattern, _take in _OPTIONS)
        or any(pattern.fullmatch(name) for pattern in (_LOOP_OPTIONS, _IGNORED))
    )


def argument_from_line(line: str) -> str | None:
    """Return the argument in a line of a file, or ``None`` for a comment or an empty line.

    Source: sub FilterArgfileLine.
    """
    if line.startswith("#"):
        if not line.startswith("#[CSTR]"):
            return None
        text = line.removeprefix("#[CSTR]").rstrip("\r\n")
        return re.sub(
            r"\\(.)",
            lambda part: _ARGUMENT_ESCAPES.get(part[1], part[1]),
            text,
            flags=re.DOTALL,
        )
    text = line.lstrip().rstrip("\r\n")
    text = re.sub(r"^(-[-_0-9A-Z:]+#?)\s*([-+<]?=) ?", r"\1\2", text, count=1, flags=re.IGNORECASE)
    return text or None
