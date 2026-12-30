"""What the arguments of one command ask for."""

from __future__ import annotations

lazy from dataclasses import field
lazy from typing import Literal

lazy from exifmodern.exiftool_command.options import CommandOptions
lazy from exifmodern.light_dataclasses import dataclass

type FilterRule = bool
# the formats of which the last one counts, unless there are templates or a table
type MainFormat = Literal["", "json", "php", "xml", "html", "html_dump"]
# the tags for a file, by names in the order of the file, with None for those to delete
type FileValues = dict[str, ImportedValue]
type ImportedValue = str | list[ImportedValue] | dict[str, ImportedValue] | None


@dataclass(slots=True)
class CopyList:
    """The tags to copy from a file. What is set later stays."""

    protect_saved: int | None = None
    replaces: bool = True
    requests: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class SavePoint:
    """A place among the assignments where new values are saved."""

    number: int


@dataclass(frozen=True, slots=True)
class ListRequest:
    """A list to print, such as that of all tags.

    The kind is ``ver``, ``lang``, ``charset``, ``api``, or what follows ``-list``.
    """

    kind: str
    group: str | None = None


@dataclass(slots=True)
class Command:
    """The options of a command, by what they do."""

    options: CommandOptions = field(default_factory=CommandOptions)
    files: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    exclusions: list[str] = field(default_factory=list)
    # tags that conditions and formats need
    requested: list[str] = field(default_factory=list)

    # --- new values
    assignments: list[str | SavePoint] = field(default_factory=list)
    # by the names of the files, with those that are named again
    copies: dict[str, CopyList] = field(default_factory=dict)
    earlier_copies: dict[str, list[CopyList]] = field(default_factory=dict)
    may_rename: bool = False
    uses_mwg: bool = False
    # the copy that ExifTool adds for a track without a time
    usual_geotime: str = ""
    # CSV or JSON, and the values by file
    import_kind: str = ""
    imports: list[tuple[str, str]] = field(default_factory=list)
    database: dict[str, FileValues] = field(default_factory=dict)
    adds_imports: bool = False
    import_exclusions: list[str] = field(default_factory=list)
    import_save: int = 0

    # --- output files
    output: str | None = None
    # whether nothing is written there if nothing changes, as with -o-
    output_needs_change: bool = False
    # 1 to replace the file, and 2 to keep it and replace what is in it
    overwrites: int = 0
    keeps_times: bool = False
    # 0 to restore, 1 to delete after a question, and 2 to delete
    originals: int | None = None

    # --- which files
    conditions: list[str] = field(default_factory=list)
    condition_speed: int | None = None
    # set if a condition cannot hold after what the command before did
    fails_condition: bool = False
    recursion: int = 0
    ignored: set[str] = field(default_factory=set)
    ignores_hidden: bool = False
    # by extension, "*" for all: whether to take files with it
    filters: dict[str, FilterRule] = field(default_factory=dict)
    only_filtered: bool = False
    treats_directory_as_file: bool = False
    source_formats: list[str] = field(default_factory=list)
    order: list[str] = field(default_factory=list)
    order_speed: int = 0
    # by group, such as File1
    alternate_files: dict[str, str] = field(default_factory=dict)

    # --- what is printed
    verbosity: int | None = None
    quietness: int = 0
    escapes_c: bool = False
    is_binary: bool = False
    # --b was given, which leaves out binary data
    hides_binary: bool = False
    # lists of tags and such, which need no files
    lists: list[ListRequest] = field(default_factory=list)
    # that of -lang, also if it is English
    language: str = ""
    main_format: MainFormat = ""
    is_csv: bool = False
    is_plotting: bool = False
    is_tab_separated: bool = False
    # each tag as an argument that would write it
    is_argument_format: bool = False
    # the lines of -p, with their ends
    templates: list[str] = field(default_factory=list)
    # 1 for -s, 2 for -S and so on, and below 0 for -l
    shortness: int = 0
    # the families of groups to show, or None for no groups
    group_families: tuple[int, ...] | None = None
    # -G:0:1 and not -G0:1
    keeps_empty_groups: bool = False
    # the groups go before each tag, and not above several
    names_groups: bool = False
    # "D" or "H" to show the IDs of tags as decimal or hexadecimal numbers
    tag_ids: str = ""
    # -sort and --sort
    is_sorted: bool | None = None
    # -sep was given, so lists are always one text
    joins_lists: bool = False
    # what goes between the values of a list with -b, and after each tag
    binary_separators: list[str] = field(default_factory=list)
    # what a missing tag has, with -f
    forced_value: str | None = None
    is_forced: bool = False
    # the character set of -charset, if that was given
    given_charset: str = ""
    escapes_html: bool = False
    escapes_xml: bool = False
    reads_compressed: bool = False
    # with -W, whether to write files with an extension, "*" for all others
    text_extensions: dict[str, bool] = field(default_factory=dict)
    text_output: str = ""
    # 1 to replace, 2 to append and 3 for both
    text_overwrites: int = 0
    is_text_by_tag: bool = False
    # whether the output is the name of a file, also without codes, and not an extension
    is_text_name_whole: bool = False
    compares_with: str | None = None
    # None without, 0 to count only and 1 to show
    progress: int | None = None
    progress_step: int = 1
    window_title: str | None = None
    # files with lists of files: with errors, unchanged, not chosen, updated and created
    lists_of_files: dict[int, str] = field(default_factory=dict)
    stdout_after: list[str] = field(default_factory=list)
    stderr_after: list[str] = field(default_factory=list)
    uses_stdin: bool = False

    @property
    def is_verbose(self) -> bool:
        return bool(self.verbosity)

    @property
    def has_own_format(self) -> bool:
        """Whether what is read goes out in a format for programs, such as JSON."""
        return bool(
            self.main_format
            or self.is_csv
            or self.import_kind
            or self.templates
            or self.is_plotting
        )

    @property
    def asks_for_a_place(self) -> bool:
        """Whether the option Geolocation has a place to look for, and needs no file."""
        place = self.options.get("Geolocation")
        is_place = place not in {None, "", "0", 0, "1", 1}
        return is_place and not (self.files or self.writes)

    @property
    def writes(self) -> bool:
        """Whether the command changes files."""
        return bool(self.assignments) or self.output is not None or self.originals is not None


def finish_options(command: Command, *, has_failed_before: bool) -> None:
    """Set the options that depend on others."""
    options = command.options
    is_table = command.is_csv and not command.writes
    is_for_programs = command.main_format in {"json", "php"} and not is_table
    if is_for_programs:
        options.set("Charset", "UTF8")
    if command.escapes_html and command.main_format != "xml":
        options.set("Escape", "HTML")
    elif command.escapes_xml and command.main_format != "xml" and not is_for_programs:
        options.set("Escape", "XML")
    if not has_failed_before:
        options.set("UserParam", "OK=1")
    if command.uses_mwg:
        options.set("MWG", 1)
        if options.get("CharsetEXIF") is None:
            options.set("CharsetEXIF", "UTF8")
    if command.verbosity and not command.is_text_by_tag:
        options.set("Verbose", command.verbosity)


def unsuitable_format(command: Command) -> str:
    """Return what is wrong if a format does not work with -W or -diff."""
    is_page = command.is_verbose and command.main_format in {"html", "html_dump"}
    has_data = command.main_format in {"json", "php", "xml"} or command.is_csv
    is_unsuitable = (
        has_data
        or is_page
        or bool(command.import_kind or command.templates)
        or command.is_tab_separated
        or command.is_plotting
    )
    is_special = command.is_text_by_tag or command.compares_with is not None
    if not (is_unsuitable and is_special):
        return ""
    option = "-W" if command.is_text_by_tag else "-diff"
    return f"Sorry, {option} may not be combined with -csv, -htmlDump, -j, -p, -t or -X"
