"""The requests of the Python API, and what they give back."""

from __future__ import annotations

lazy from pathlib import Path
lazy from typing import Literal

lazy from exifmodern.geolocation.listing import ListedCity
lazy from exifmodern.json_types import JsonObject
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.public_api.output_files import OutputFiles
lazy from exifmodern.public_api.tag_selection import OutputTag
lazy from exifmodern.public_api.tag_texts import FormattedFile
lazy from exifmodern.public_api.user_params import PublicUserParam
lazy from exifmodern.read_graph_runtime.models import ReadGraphUnknownTagLevel
lazy from exifmodern.renderer import JsonRecord

type PublicOperationStatus = Literal[
    "ok",
    "unsupported",
    "not_yet_implemented",
    "condition_failed",
]


type UnsupportedReason = Literal[
    "native_read_service_not_connected",
    "native_write_service_not_connected",
    "native_inspect_service_not_connected",
    "renderer_not_connected",
]


type RenderFormat = Literal["text", "json", "xml", "csv", "tab", "html", "php", "html_dump", "plot"]


type ExtensionFilterMode = Literal["include", "exclude", "include_extra"]


# ExifTool's group families: 0 information type, 1 location, 2 category, 3 document,
# 4 instance, 5 path, 6 format, 7 tag ID
type PublicReadGroupFamily = int


type PublicReadAlternateFileSlot = int


type PublicReadGroupWildcardMode = Literal["literal", "all_instances"]


type PublicReadDuplicateInstanceMode = Literal["default", "primary", "copy"]


type PublicReadConditionPass = int


type XmlTagIdFormat = Literal["none", "decimal", "hex"]


type OutputFileOverwritePolicy = Literal[
    "error_if_exists",
    "overwrite_existing",
    "append_existing",
    "overwrite_new_then_append",
]


type OutputTagFileExtensionFilterMode = Literal["include", "exclude"]


type UnsafeBinaryOutputPolicy = Literal[
    "explicit_tags_only",
    "suppress_binary_tags",
    "request_all_allows_unsafe",
]


type PublicPrintFormatSourceKind = Literal["inline", "file"]


type PublicRecord = JsonRecord


@dataclass(frozen=True)
class Diagnostic:
    code: str
    message: str
    details: JsonObject | None = None


@dataclass(frozen=True)
class OutputTagFileExtensionFilter:
    extension: str
    mode: OutputTagFileExtensionFilterMode = "include"


@dataclass(frozen=True)
class OutputPerSourceFileRouting:
    format_template: str
    overwrite_policy: OutputFileOverwritePolicy = "error_if_exists"
    # the template is the name of a file, even if it has no codes, and not an extension
    is_whole_name: bool = False


@dataclass(frozen=True)
class OutputPerTagFileRouting:
    format_template: str
    overwrite_policy: OutputFileOverwritePolicy = "error_if_exists"
    extension_filters: tuple[OutputTagFileExtensionFilter, ...] = ()


@dataclass(frozen=True)
class OutputFileRoutingRequest:
    unsafe_binary_policy: UnsafeBinaryOutputPolicy = "explicit_tags_only"
    per_source_file: OutputPerSourceFileRouting | None = None
    per_tag_file: OutputPerTagFileRouting | None = None


@dataclass(frozen=True)
class PublicPrintFormatTemplate:
    source_kind: PublicPrintFormatSourceKind
    raw_argument: str
    lines: tuple[str, ...]
    append_inline_newline: bool = True


# how -E and -ex escape values
type OutputEscape = Literal["", "HTML", "XML"]


@dataclass(frozen=True)
class OutputRenderRequest:
    format: RenderFormat = "text"
    include_group_names: bool = False
    # each tag as an argument that would write it
    argument_format: bool = False
    include_unknown_tags: bool = False
    unknown_tag_level: ReadGraphUnknownTagLevel = 0
    allow_duplicate_tags: bool = False
    group_name_families: tuple[PublicReadGroupFamily, ...] = ()
    # name the groups of all these families, also without content or like the one before
    keeps_empty_groups: bool = False
    # -g instead of -G: a heading for each group, not its name on each line
    group_headings: bool = False
    # 1 for -s, 2 for -S or -s2 and so on, and below 0 for -l
    short_output_level: int = 0
    short_tag_names: bool = False
    very_short_output: bool = False
    sort_output: bool = False
    # tags with groups are in the order of these, unless this is off
    sorts_by_group: bool = True
    # the order without it, by the names of ExifTool's option Sort, such as "Tag" or "Group1"
    sort_order: str = ""
    # read what is in files whose names end in .gz and .bz2
    reads_compressed_files: bool = False
    # tell which file is read, for each file or every few ones
    progress_step: int = 0
    numeric_output: bool = False
    csv_delimiter: str = ","
    list_separator: str = ", "
    join_list_values: bool = False
    binary_output: bool = False
    # what goes between the values of a list then, and after each tag
    binary_separator: str = "\n"
    binary_terminator: str = ""
    suppress_binary_tags: bool = False
    output_file_routing: OutputFileRoutingRequest = OutputFileRoutingRequest()
    xml_tag_id_format: XmlTagIdFormat = "none"
    xml_include_table_metadata: bool = False
    structured_output: bool = False
    list_item_index: int | None = None
    missing_tag_value: str | None = None
    # in templates and conditions
    missing_value_in_expressions: str | None = None
    ignore_minor_errors: bool = False
    print_format_templates: tuple[PublicPrintFormatTemplate, ...] = ()
    verbose_level: int = 0
    # the option -v replaces the list of tags, but -api Verbose does not
    keeps_tags_with_verbose: bool = False
    # ExifTool's option HtmlDump: a page with all bytes of the file, longer ones at each level
    html_dump_level: int = 0
    extract_embedded_level: int = 0
    request_all_level: int = 0
    scan_for_xmp: bool = False
    # options of ExifTool's API that change values, such as ("DateFormat", "%Y")
    exiftool_options: tuple[tuple[str, str], ...] = ()
    escape: OutputEscape = ""
    # -ec: control characters as in the language C
    escapes_c: bool = False
    output_filter: str | None = None
    output_charset: str = "UTF8"
    # in a table, values with control characters are in base64 if this is set, and with "UTF8"
    # also those that are no UTF-8
    checked_charset: str = ""
    # print bytes, for a terminal or a file: rendered text then has surrogates for those that
    # are not UTF-8, and is to be written with the error handler "surrogateescape"
    prints_bytes: bool = False
    language_code: str = "en"
    # as for ExifTool's option Plot, such as "Type=Histogram,NBins=10"
    plot_settings: str = ""


@dataclass(frozen=True)
class PublicReadGroupSelector:
    raw: str
    name: str
    family: PublicReadGroupFamily | None = None
    wildcard_mode: PublicReadGroupWildcardMode = "literal"
    duplicate_instance_mode: PublicReadDuplicateInstanceMode = "default"
    duplicate_instance_number: int | None = None


@dataclass(frozen=True)
class PublicReadTagSelector:
    raw: str
    tag_name: str
    group_chain: tuple[PublicReadGroupSelector, ...] = ()
    tag_wildcard: bool = False
    all_tag: bool = False
    value_conversion_disabled: bool = False

    @property
    def has_group_chain(self) -> bool:
        return len(self.group_chain) > 1

    @property
    def has_family_selector(self) -> bool:
        return any(group.family is not None for group in self.group_chain)

    @property
    def has_all_instances_group(self) -> bool:
        return any(group.wildcard_mode == "all_instances" for group in self.group_chain)

    @property
    def has_duplicate_instance_selector(self) -> bool:
        return any(group.duplicate_instance_mode != "default" for group in self.group_chain)


@dataclass(frozen=True)
class PublicReadTagExclusion:
    raw: str


@dataclass(frozen=True)
class PublicReadCondition:
    raw_option: str
    expression: str
    pass_number: PublicReadConditionPass = 0


@dataclass(frozen=True)
class PublicReadFileOrder:
    raw_option: str
    tag: str
    fast_pass: PublicReadConditionPass = 0


@dataclass(frozen=True)
class PublicReadAlternateFile:
    raw_option: str
    path: Path
    slot: PublicReadAlternateFileSlot


@dataclass(frozen=True)
class PublicReadSourceFile:
    raw_option: str
    path: Path


@dataclass(frozen=True)
class MetadataReadRequest:
    paths: tuple[Path, ...]
    tags: tuple[str, ...] = ()
    tag_exclusions: tuple[PublicReadTagExclusion, ...] = ()
    recursive: bool = False
    recurse_dot_directories: bool = False
    ignore_directories: tuple[str, ...] = ()
    fast_scan_level: int | None = None
    extension_filters: tuple[ExtensionFilter, ...] = ()
    conditions: tuple[PublicReadCondition, ...] = ()
    file_order: tuple[PublicReadFileOrder, ...] = ()
    alternate_files: tuple[PublicReadAlternateFile, ...] = ()
    source_files: tuple[PublicReadSourceFile, ...] = ()
    user_params: tuple[PublicUserParam, ...] = ()
    render: OutputRenderRequest = OutputRenderRequest()
    # show the tags of the option Geolocation, whose value has the place, and read no file
    geolocation_only: bool = False


@dataclass(frozen=True)
class ExtensionFilter:
    extension: str
    mode: ExtensionFilterMode = "include"


@dataclass(frozen=True)
class MetadataReadRecord:
    path: Path
    values: PublicRecord
    rendered_text: str
    rendered_binary: bytes = b""
    lines: tuple[OutputTag, ...] = ()
    # the lines and those with binary data that --b hides
    found_lines: tuple[OutputTag, ...] = ()
    # the warnings and errors of the file, such as "Warning: ..."
    messages: tuple[str, ...] = ()
    # which one of the files this is, from 1
    position: int = 1
    # what the readers told about the file, with a verbose level. It comes before the tags
    verbose_text: str = ""
    # what the file says it was called, for names of output files
    original_name: str = ""
    # the same, but only of the raw file that a DNG image was made of
    raw_name: str | None = None
    # the parts of what -p gives for the file, to put them together with those of others
    formatted: FormattedFile | None = None


@dataclass(frozen=True)
class MetadataReadResult:
    request: MetadataReadRequest
    status: PublicOperationStatus
    diagnostics: tuple[Diagnostic, ...]
    records: tuple[MetadataReadRecord, ...] = ()
    rendered_text: str = ""
    rendered_binary: bytes = b""
    # with the options -w and -W
    output_files: OutputFiles | None = None
    condition_failed_count: int = 0
    file_count: int = 0
    # the files that failed a condition: which ones they were, their names, and warnings of Perl
    failed_condition: tuple[tuple[int, str, str], ...] = ()


@dataclass(frozen=True)
class PublicGeolocationListRequest:
    """Which cities to list, as with ExifTool's option -listgeo."""

    # where another Geolocation.dat is, and perhaps AltNames.dat
    folder: Path | None = None
    sort_by_city: bool = False
    min_population: float = 0
    # codes of features to list, or to leave out after a minus sign
    feature_option: str = ""
    include_alternate_names: bool = True
    include_title: bool = True
    # for the names, such as zh_cn
    language: str = ""


@dataclass(frozen=True)
class PublicGeolocationListResult:
    request: PublicGeolocationListRequest
    database: Path
    cities: tuple[ListedCity, ...]
    has_alternate_names: bool
    rendered_text: str
    warning: str = ""


def parse_public_read_tag_selector(requested_tag: str) -> PublicReadTagSelector:
    raw = requested_tag.removeprefix("-")
    tag_spec = raw.removesuffix("#")
    parts = tag_spec.split(":")
    tag_name = parts[-1]
    return PublicReadTagSelector(
        raw=raw,
        tag_name=tag_name,
        group_chain=tuple(_parse_public_read_group_selector(part) for part in parts[:-1] if part),
        tag_wildcard=_is_public_tag_wildcard(tag_name),
        all_tag=tag_name.lower() in {"all", "*"},
        value_conversion_disabled=raw.endswith("#"),
    )


def _parse_public_read_group_selector(group: str) -> PublicReadGroupSelector:
    family: PublicReadGroupFamily | None = None
    name = group
    if name and name[0].isdigit():
        family = _public_read_group_family_from_prefix(name[0])
        name = name[1:]
    normalized = name.lower()
    duplicate_mode: PublicReadDuplicateInstanceMode = "default"
    duplicate_instance_number: int | None = None
    if normalized == "copy0":
        duplicate_mode = "primary"
        duplicate_instance_number = 0
    elif normalized.startswith("copy") and normalized[4:].isdecimal():
        duplicate_mode = "copy"
        duplicate_instance_number = int(normalized[4:])
    return PublicReadGroupSelector(
        raw=group,
        name=name,
        family=family,
        wildcard_mode="all_instances" if normalized in {"all", "*"} else "literal",
        duplicate_instance_mode=duplicate_mode,
        duplicate_instance_number=duplicate_instance_number,
    )


def _public_read_group_family_from_prefix(
    prefix: str,
) -> PublicReadGroupFamily | None:
    match prefix:
        case "0":
            return 0
        case "1":
            return 1
        case "2":
            return 2
        case "4":
            return 4
    return None


def _is_public_tag_wildcard(tag_name: str) -> bool:
    return tag_name.lower() in {"all", "*"} or any(marker in tag_name for marker in ("*", "?"))


def _public_read_tag_selector_to_json_value(selector: PublicReadTagSelector) -> JsonObject:
    return {
        "raw": selector.raw,
        "tag_name": selector.tag_name,
        "tag_wildcard": selector.tag_wildcard,
        "all_tag": selector.all_tag,
        "value_conversion_disabled": selector.value_conversion_disabled,
        "group_chain": [
            {
                "raw": group.raw,
                "name": group.name,
                "family": group.family,
                "wildcard_mode": group.wildcard_mode,
                "duplicate_instance_mode": group.duplicate_instance_mode,
                "duplicate_instance_number": group.duplicate_instance_number,
            }
            for group in selector.group_chain
        ],
    }
