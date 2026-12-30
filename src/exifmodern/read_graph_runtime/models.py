"""The read graph: tags, their values and where they come from."""

from __future__ import annotations

lazy import json
lazy from collections.abc import Callable
lazy from contextvars import ContextVar, Token
lazy from dataclasses import field
lazy from typing import Literal

lazy from exifmodern.json_types import JsonObject
lazy from exifmodern.light_dataclasses import dataclass, record
lazy from exifmodern.read_graph_runtime.serialization import (
    read_graph_to_json_value as _runtime_read_graph_to_json_value,
)
lazy from exifmodern.read_graph_runtime.wanted_tags import ALL_TAGS, WantedTags
lazy from exifmodern.table_engine.session import Session

type GroupName = str


type TableName = str


type TagName = str


type TagId = str


type ScalarTagValue = str | int | float | bool | None


type ScalarTagArray = (
    list[ScalarTagValue] | list[str] | list[int] | list[float] | list[bool] | list[None]
)


type ReadGraphUnknownTagLevel = Literal[0, 1, 2]


@dataclass(frozen=True)
class BinaryTagValue:
    data: bytes
    media_type: str | None = None
    file_extension: str | None = None
    # the size to report for data that is too large to load or missing from the file
    reported_size: int | None = None

    @property
    def byte_count(self) -> int:
        return len(self.data) if self.reported_size is None else self.reported_size


@dataclass(frozen=True)
class BinaryTagListValue:
    # most have binary data only, but texts can be among them
    items: tuple[BinaryTagValue | str, ...]

    @property
    def byte_count(self) -> int:
        sizes = (len(item) if isinstance(item, str) else item.byte_count for item in self.items)
        return sum(sizes)

    @property
    def item_count(self) -> int:
        return len(self.items)


# what a structure can have in its fields, and a list of structures in its items
type StructuredData = (
    ScalarTagValue | BinaryTagValue | list[StructuredData] | dict[str, StructuredData]
)


@dataclass(frozen=True)
class StructureValue:
    """A structure, a list of structures or a list of lists."""

    content: list[StructuredData] | dict[str, StructuredData]


type TagValue = (
    ScalarTagValue | ScalarTagArray | BinaryTagValue | BinaryTagListValue | StructureValue
)


@record
class TagProvenance:
    group: GroupName
    table_name: TableName
    tag_id: TagId | None
    source: str
    family_0_group: GroupName | None = None
    family_1_group: GroupName | None = None
    family_2_group: GroupName | None = None
    family_3_group: GroupName | None = None
    family_4_instance_group: GroupName | None = None
    duplicate_instance_ordinal: int | None = None
    family_5_group: GroupName | None = None
    family_6_group: GroupName | None = None
    # of a tag in another file, such as "File1"
    family_8_group: GroupName | None = None
    # of a tag in another language than the usual one, such as "fr" or "de_DE"
    language: str | None = None


@dataclass(frozen=True)
class ReadTagSchema:
    matched: bool
    schema_name: str | None
    schema_tag_id: str | None
    writable: str | None
    write_group: str | None
    operation_count: int
    operations: list[str]
    runtime_dynamic: bool


@record
class ReadTag:
    name: TagName
    value: TagValue
    provenance: TagProvenance
    schema: ReadTagSchema | None
    # the value before its conversion to text, if that differs: what ``-n`` prints
    numeric_value: TagValue = None
    # whether another tag of this name takes precedence, by ExifTool's rules
    is_duplicate: bool = False
    # whether that other tag was asked for but has no value. Then this one does not replace it
    lacks_original: bool = False
    # which of several tags is preferred: the last one with the highest priority
    priority: int = 1
    # whether ExifTool calls it unsafe to write, as it does for blocks of data
    is_protected: bool = False
    # the words for its name, or nothing if they follow from it. ``None`` if that is not known
    description: str | None = None
    # its place among the alternatives for a tag in its table, if there are several
    table_index: int | None = None
    # with the option SaveBin: the bytes of the value in the file, and a rational number as a
    # fraction
    stored: bytes | None = None
    rational: str | None = None


@dataclass(frozen=True)
class ReadGraph:
    schema_version: int
    generated_at_epoch: int
    source_file: str
    tags: list[ReadTag]
    diagnostics: list[str]
    # what the readers told about the file, if a verbose level asked for it, and the page of the
    # option HtmlDump
    verbose_text: str = ""
    # whether repeated tags have copy numbers, and the Composite tags are there
    is_finished: bool = False
    # what comes before the tags in the output, with the option PrintCSV
    printed_lines: tuple[str, ...] = ()
    # returns what the reader found, for conditions and formats
    open_session: Callable[[], Session] | None = field(default=None, compare=False, repr=False)
    # the same for other files, by names such as File1
    alternates: tuple[tuple[str, Callable[[], Session]], ...] = field(
        default=(), compare=False, repr=False
    )

    def to_json(self) -> str:
        return json.dumps(read_graph_to_json_value(self), indent=2, sort_keys=True) + "\n"


@dataclass(frozen=True)
class ReadGraphRuntimeOptions:
    unknown_tag_level: ReadGraphUnknownTagLevel = 0
    request_all_level: int = 0
    extract_embedded_level: int = 0
    # how much to tell about what is read, from 0 to 5
    verbose_level: int = 0
    include_dynamic_unknown_ifd_tags: bool = True
    # other options, by their names in ExifTool
    exiftool_options: tuple[tuple[str, str], ...] = ()
    # which tags to convert. Reading has them all, because others are calculated from them
    wanted_tags: WantedTags = field(default_factory=lambda: ALL_TAGS)

    @property
    def engine_options(self) -> dict[str, str | int | None]:
        """Return the options as the table engine takes them."""
        return {
            "ExtractEmbedded": self.extract_embedded_level,
            **dict(self.exiftool_options),
            "Unknown": self.unknown_tag_level,
            "RequestAll": self.request_all_level,
        }

    @property
    def fast_level(self) -> int:
        """How much of a file may be left out: 1 for ExifTool's -fast, 2 for -fast2 and so on."""
        return int(dict(self.exiftool_options).get("FastScan") or 0)

    @property
    def requests_process_binarydata_unknowns(self) -> bool:
        return self.unknown_tag_level > 1

    @property
    def requests_request_all_hidden_tags(self) -> bool:
        return self.request_all_level > 2


_DISPATCH_RUNTIME_OPTIONS: ContextVar[ReadGraphRuntimeOptions | None] = ContextVar(
    "exifmodern_dispatch_runtime_options",
    default=None,
)


def set_dispatch_read_graph_runtime_options(
    runtime_options: ReadGraphRuntimeOptions,
) -> Token[ReadGraphRuntimeOptions | None]:
    return _DISPATCH_RUNTIME_OPTIONS.set(runtime_options)


def reset_dispatch_read_graph_runtime_options(
    token: Token[ReadGraphRuntimeOptions | None],
) -> None:
    _DISPATCH_RUNTIME_OPTIONS.reset(token)


# which file of a request is being read, from 0
file_number: ContextVar[int] = ContextVar("file_number", default=0)


def current_dispatch_read_graph_runtime_options() -> ReadGraphRuntimeOptions:
    runtime_options = _DISPATCH_RUNTIME_OPTIONS.get()
    return runtime_options if runtime_options is not None else ReadGraphRuntimeOptions()


def read_graph_to_json_value(graph: ReadGraph) -> JsonObject:
    return _runtime_read_graph_to_json_value(graph)
