"""Package-local public read rendering helpers."""

from __future__ import annotations

lazy import json
lazy import re
lazy from base64 import b64encode
lazy from collections.abc import (
    Callable,
    Sequence,
)
lazy from functools import lru_cache
lazy from typing import Protocol, TypeGuard

lazy from exifmodern.json_types import JsonArray, JsonObject, JsonValue
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.public_api.csv_output import render_table
lazy from exifmodern.public_api.requests import (
    MetadataReadRecord,
    MetadataReadRequest,
    OutputRenderRequest,
)
lazy from exifmodern.public_api.tag_selection import OutputTag, without_repeated_keys
lazy from exifmodern.public_api.text_output import (
    full_tag_id,
    html_file_comment,
    output_level,
    render_tags,
)
lazy from exifmodern.public_api.xml_output import render_files
lazy from exifmodern.read_graph_runtime.models import (
    BinaryTagListValue,
    BinaryTagValue,
    ReadTag,
    StructuredData,
    StructureValue,
    TagValue,
)
lazy from exifmodern.read_graph_runtime.value_text import as_structure, number_text, scalar_text
lazy from exifmodern.renderer import JsonRecord
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import to_integer
lazy from exifmodern.table_engine.charsets import encoded_text
lazy from exifmodern.table_engine.escaping import escape_html, escape_xml
lazy from exifmodern.table_engine.tables import make_description, tag_description, translations

_EXIFTOOL_JSON_NUMBER_RE = re.compile(
    r"^-?(\d|[1-9]\d{1,14})(\.\d{1,16})?(e[-+]?\d{1,3})?$",
    re.IGNORECASE,
)

# the most characters of a value, unless the option LimitLongValues tells another number
_LONG_VALUE = 60

# bytes that are no text, and two numbers that are no characters
_NOT_UTF8 = re.compile("[\udc80-\udcff\ufffe\uffff]")
_LANGUAGE_SUFFIX_RE = re.compile(r"(\w+)-([a-z]{2,3}(?:[-_][A-Z]{2})?)")


# they stand for bytes that are not UTF-8


class _QuotedString(str):
    """Text that gets quotes even if it looks like a number."""


class _PhpBinaryString(str):
    """Internal marker for -php -b payloads that keep trailing NUL bytes."""


class _BinaryTagValueLike(Protocol):
    @property
    def byte_count(self) -> int: ...


@dataclass(frozen=True, slots=True)
class _TextRenderState:
    use_short_label: bool
    is_padded: bool
    translate_descriptions: bool
    list_separator: str


def render_records_json(
    records: list[MetadataReadRecord],
    request: OutputRenderRequest,
) -> bytes:
    if not records:
        return b""
    if len(records) == 1:
        return _render_exiftool_json_record(_json_output_record_for_render(records[0], request))
    lines = ["[{"]
    for index, record in enumerate(records):
        body = _render_exiftool_json_record_body(_json_output_record_for_render(record, request))
        if body:
            lines.extend(body)
        lines.append("},\n{" if index < len(records) - 1 else "}]")
    return ("\n".join(lines) + "\n").encode("utf-8")


def render_records_php(
    records: list[MetadataReadRecord],
    request: OutputRenderRequest,
) -> str:
    rendered_records = [
        _render_php_array(_php_output_record_for_render(record, request), indent="")
        for record in records
    ]
    if not rendered_records:
        return ""
    return rendered_text_for_charset("Array(" + ",\n".join(rendered_records) + ");\n", request)


def render_records_html(records: list[MetadataReadRecord], request: OutputRenderRequest) -> str:
    return "".join(
        html_file_comment(str(record.values["SourceFile"]))
        + render_lines([*_lines_of(record)], record.values, request)
        for record in records
    )


def json_record_for_render(record: JsonRecord, request: OutputRenderRequest) -> JsonRecord:
    if not request.join_list_values:
        return record
    return {
        key: text_value(value, list_separator=request.list_separator)
        if isinstance(value, list)
        else value
        for key, value in record.items()
    }


def _json_output_record_for_render(
    record: MetadataReadRecord,
    request: OutputRenderRequest,
) -> JsonObject:
    if _describes_tags(request) and record.lines:
        return _described_record(record, request)
    return {
        key: _json_value_for_tag_value(value, request)
        for key, value in json_record_for_render(
            record.values,
            request,
        ).items()
    }


def _lines_of(record: MetadataReadRecord) -> Sequence[OutputTag]:
    """Return the tags of a record. One that was made by hand may have only values."""
    if record.lines:
        return record.lines
    lines = []
    for key, value in record.values.items():
        group, separator, name = key.rpartition(":")
        if key != "SourceFile":
            lines.append(OutputTag(group if separator else None, name, value, None))
    return lines


def _describes_tags(request: OutputRenderRequest) -> bool:
    return (
        request.group_headings
        or request.xml_tag_id_format != "none"
        or request.xml_include_table_metadata
        or output_level(request) < 0
    )


def _described_record(record: MetadataReadRecord, request: OutputRenderRequest) -> JsonObject:
    """Return the tags with what -g, -D, -H, -l and -t add to them in JSON and PHP."""
    result: JsonObject = {
        "SourceFile": _json_value_for_tag_value(record.values["SourceFile"], request)
    }
    members: JsonObject = result
    last_group: str | None = None
    for line in without_repeated_keys(record.lines):
        if request.group_headings and line.group is not None and line.group != last_group:
            last_group = line.group
            members = {}
            result[last_group or "Copy0"] = members
        key = line.name if request.group_headings else line.key
        value = _json_value_for_tag_value(line.value, request)
        details: JsonObject = {"val": value}
        if request.xml_tag_id_format != "none" or request.xml_include_table_metadata:
            is_hex = request.xml_tag_id_format == "hex"
            tag_id = full_tag_id(line, request)
            details["id"] = _QuotedString(tag_id) if is_hex else tag_id
            if line.tag is not None and line.tag.provenance.language:
                details["lang"] = line.tag.provenance.language
        if request.xml_include_table_metadata:
            details["table"] = line.table_name.removeprefix("Image::ExifTool::")
            if line.tag is not None and line.tag.table_index is not None:
                details["index"] = line.tag.table_index
        if output_level(request) < 0:
            details["desc"] = describe_tag(line, record.values, request)
            number = None if line.tag is None else line.tag.numeric_value
            if number is None and request.join_list_values and isinstance(line.value, list):
                # only the text is joined before ExifTool compares them
                details["num"] = value
            if isinstance(number, BinaryTagValue):
                # ExifTool takes it that binary data has no text of its own
                number = None
            if number is not None and number != line.value and not request.numeric_output:
                details["num"] = _json_value_for_tag_value(number, request)
            if line.tag is not None:
                details |= _stored_form(line.tag, request)
        is_plain = len(details) == 1
        members[key] = value if is_plain else {name: details[name] for name in sorted(details)}
    return result


def _stored_form(tag: ReadTag, request: OutputRenderRequest) -> JsonObject:
    """Return the format of a tag in the file, its bytes and its fraction, as far as asked for."""
    details: JsonObject = {}
    if tag.provenance.family_6_group is not None:
        details["fmt"] = tag.provenance.family_6_group
    if tag.stored is not None:
        limit = to_integer(dict(request.exiftool_options).get("LimitLongValues", _LONG_VALUE))
        # each byte takes three characters
        most = int((limit - 5) / 3)
        is_cut = limit >= 5 and len(tag.stored) > most
        shown = tag.stored[:most] if is_cut else tag.stored
        # the limit may leave no byte
        parts = [shown.hex(" "), "[...]"] if is_cut else [shown.hex(" ")]
        details["hex"] = " ".join(filter(None, parts))
    if tag.rational is not None:
        details["rat"] = tag.rational
    return details


def _php_output_record_for_render(
    record: MetadataReadRecord,
    request: OutputRenderRequest,
) -> JsonObject:
    # Source: ../exiftool/exiftool lines 2945-2987 route JSON and PHP through
    # the same structured value formatter, with only delimiters differing.
    if _describes_tags(request) and record.lines:
        return _described_record(record, request)
    return {
        key: _json_value_for_tag_value(value, request)
        for key, value in json_record_for_render(
            record.values,
            request,
        ).items()
    }


def _json_value_for_tag_value(
    value: TagValue,
    request: OutputRenderRequest,
) -> JsonValue:
    if isinstance(value, StructureValue):
        return _json_structure(value.content, request)
    if isinstance(value, BinaryTagListValue):
        items = [_json_value_for_tag_value(item, request) for item in value.items]
        return request.list_separator.join(map(str, items)) if request.join_list_values else items
    if isinstance(value, BinaryTagValue):
        return _json_binary_value_for_tag_value(value, request)
    if isinstance(value, list):
        if request.join_list_values:
            return text_value(value, list_separator=request.list_separator)
        json_items: JsonArray = [_json_value_for_scalar_tag_value(item, request) for item in value]
        return json_items
    return _json_value_for_scalar_tag_value(value, request)


def _json_structure(value: StructuredData, request: OutputRenderRequest) -> JsonValue:
    if isinstance(value, dict):
        return {name: _json_structure(item, request) for name, item in value.items()}
    if isinstance(value, list):
        if request.join_list_values and not any(isinstance(item, (dict, list)) for item in value):
            return scalar_text(value, list_separator=request.list_separator)
        return [_json_structure(item, request) for item in value]
    return _json_value_for_tag_value(value, request)


def _json_binary_value_for_tag_value(
    value: BinaryTagValue,
    request: OutputRenderRequest,
) -> str:
    if not request.binary_output:
        return text_value(value, list_separator=request.list_separator)
    if request.format == "json":
        decoded = _json_binary_output_text(value.data)
        if decoded is not None:
            return decoded
        return "base64:" + b64encode(value.data).decode("ascii")
    if request.format == "php":
        return _PhpBinaryString(value.data.decode("utf-8", "surrogateescape"))
    return text_value(value, list_separator=request.list_separator)


def _json_binary_output_text(data: bytes) -> str | None:
    if any(byte < 0x20 and byte not in {0x09, 0x0A, 0x0D} for byte in data):
        return None
    if any(byte == 0x7F or byte > 0xF7 for byte in data):
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _json_value_for_scalar_tag_value(
    value: str | int | float | bool | None,
    request: OutputRenderRequest,
) -> JsonValue:
    if isinstance(value, str) and request.join_list_values:
        value = text_value(value, list_separator=request.list_separator)
    if isinstance(value, str) and request.binary_output and request.format == "json":
        value = _json_text_or_base64(value)
    if dict(request.exiftool_options).get("StructFormat") == "JSONQ" and value is not None:
        return _QuotedString(scalar_text(value))
    return value


def _json_text_or_base64(value: str) -> str:
    """Return a text, or its bytes in base64 if they are no UTF-8. Source: sub EscapeJSON."""
    if value.isascii() or not _NOT_UTF8.search(value):
        return value
    return "base64:" + b64encode(value.encode("utf-8", "surrogateescape")).decode("ascii")


def render_records_csv(
    records: list[MetadataReadRecord],
    request: MetadataReadRequest,
) -> str:
    render = request.render

    def shown(value: TagValue) -> str:
        if render.structured_output:
            value = as_structure(value)
        text = _csv_text_value(value, render)
        has_controls = re.search(r"[\0-\x08\x0b\x0c\x0e-\x1f\x7f]", text) is not None
        is_invalid = render.checked_charset == "UTF8" and _json_text_or_base64(text) != text
        if render.checked_charset and (has_controls or is_invalid):
            data = text.encode("utf-8", "surrogateescape")
            return f"base64:{b64encode(data).decode('ascii')}"
        return text

    table = render_table(
        [(str(record.values["SourceFile"]), _lines_of(record)) for record in records],
        render.csv_delimiter,
        render.missing_tag_value or "",
        shown,
    )
    return rendered_text_for_charset(table, render)


def _csv_text_value(value: TagValue, render: OutputRenderRequest) -> str:
    separator = render.list_separator
    if isinstance(value, StructureValue):
        return scalar_text(value, hint=", use -b option to extract")
    if isinstance(value, BinaryTagListValue):
        if not render.binary_output:
            return separator.join(_csv_text_value(item, render) for item in value.items)
        parts = (
            item.encode("utf-8", "surrogateescape") if isinstance(item, str) else item.data
            for item in value.items
        )
        data = separator.encode("utf-8", "surrogateescape").join(parts)
        return _csv_binary_text(data, prints_bytes=render.prints_bytes)
    if isinstance(value, BinaryTagValue):
        if render.binary_output:
            return _csv_binary_text(value.data, prints_bytes=render.prints_bytes)
        return text_value(value, list_separator=separator)
    if isinstance(value, list):
        return separator.join(_csv_text_value(item, render) for item in value)
    return "" if value is None else str(value)


def _csv_binary_text(data: bytes, *, prints_bytes: bool) -> str:
    """Return data as it is, or in base64 if it has control characters. Source: sub FormatCSV."""
    if re.search(rb"[^\x09\x0a\x0d\x20-\x7e\x80-\xff]", data):
        return "base64:" + b64encode(data).decode("ascii")
    return data.decode("utf-8", "surrogateescape") if prints_bytes else data.decode("latin-1")


def describe_tag(
    line: OutputTag,
    record: JsonRecord,
    request: OutputRenderRequest,
    state: _TextRenderState | None = None,
) -> str:
    """Return the description of a tag, in the language asked for."""
    return _default_text_label_for_tag_name(
        line.name, request, record, state, line.table_name, line.description
    )


def render_lines(lines: list[OutputTag], record: JsonRecord, request: OutputRenderRequest) -> str:
    """Render tags as text, also several with one name. ``record`` has the file's type."""
    if request.format not in {"text", "tab", "html"}:
        return ""
    state = _text_render_state(request)
    to_text = html_text_value if request.format == "html" else text_value

    def describe(line: OutputTag) -> str:
        return describe_tag(line, record, request, state)

    def shown(line: OutputTag) -> str:
        if request.structured_output:
            return to_text(as_structure(line.value), list_separator=request.list_separator)
        return to_text(line.value, list_separator=request.list_separator)

    return rendered_text_for_charset(render_tags(lines, request, describe, shown), request)


def _text_render_state(request: OutputRenderRequest) -> _TextRenderState:
    normalized_language = normalized_public_language_code(request.language_code)
    return _TextRenderState(
        use_short_label=(
            request.short_output_level >= 1 or request.short_tag_names or request.very_short_output
        ),
        is_padded=request.short_output_level < 2 and not request.very_short_output,
        translate_descriptions=normalized_language not in {"", "en"},
        list_separator=request.list_separator,
    )


def _default_text_label_for_tag_name(
    tag_name: str,
    request: OutputRenderRequest,
    record: JsonRecord | None = None,
    state: _TextRenderState | None = None,
    table_name: str = "",
    description: str | None = None,
) -> str:
    state = state or _text_render_state(request)
    if state.translate_descriptions:
        translated = _translated_text_label_for_tag_name(tag_name, request.language_code)
        if translated is not None:
            if request.escape == "HTML" or request.format == "html":
                translated = escape_html(translated)
            elif request.escape == "XML":
                translated = escape_xml(translated)
            if request.prints_bytes and request.format not in {"json", "php"}:
                return encoded_text(translated, request.output_charset)
            return translated
    if description is None and table_name:
        description = tag_description(table_name, tag_name)
    return description or _described_by_name(tag_name)


@lru_cache(maxsize=4096)
def _described_by_name(tag_name: str) -> str:
    """Describe a tag by its name. That of a translated one ends in its language."""
    if match := _LANGUAGE_SUFFIX_RE.fullmatch(tag_name):
        return f"{make_description(match[1])} ({match[2]})"
    return make_description(tag_name)


def _translated_text_label_for_tag_name(tag_name: str, language_code: str) -> str | None:
    """Return the description of a tag in a language. Source: sub GetDescription."""
    entries = translations(normalized_public_language_code(language_code))
    suffix = ""
    if tag_name not in entries and (match := _LANGUAGE_SUFFIX_RE.fullmatch(tag_name)):
        tag_name, suffix = match[1], f" ({match[2]})"
    entry = entries.get(tag_name)
    if entry is None or not entry.description:
        return None
    return entry.description.encode("latin-1").decode("utf-8") + suffix


def normalized_public_language_code(language_code: str) -> str:
    return language_code.strip().replace("-", "_").lower()


def rendered_text_for_charset(text: str, request: OutputRenderRequest) -> str:
    if request.prints_bytes:
        return text
    normalized_charset = request.output_charset.strip().lower()
    if normalized_charset in {"", "utf8", "utf-8"}:
        return text
    if normalized_charset in {"latin", "latin1", "cp1252"}:
        # ExifTool -L is cp1252 output. In the public string API we preserve
        # text semantics while safely replacing codepoints cp1252 cannot emit.
        return text.encode("cp1252", errors="replace").decode("cp1252")
    return text


def text_value(value: TagValue, *, list_separator: str = ", ") -> str:
    return scalar_text(value, list_separator=list_separator, hint=", use -b option to extract")


def html_text_value(value: TagValue, *, list_separator: str = ", ") -> str:
    """Return a value as text for HTML, where -b makes no difference."""
    return scalar_text(value, list_separator=list_separator)


def render_records_xml(records: list[MetadataReadRecord], request: OutputRenderRequest) -> str:
    def described(record: MetadataReadRecord) -> Callable[[OutputTag], str]:
        return lambda line: describe_tag(line, record.values, request)

    return render_files(
        [
            (
                str(record.values["SourceFile"]),
                _lines_of(record),
                record.found_lines,
                described(record),
            )
            for record in records
        ],
        request,
    )


def _render_exiftool_json_record(record: JsonObject) -> bytes:
    lines = ["[{"]
    lines.extend(_render_exiftool_json_record_body(record))
    lines.append("}]")
    return ("\n".join(lines) + "\n").encode("utf-8")


def _render_exiftool_json_record_body(record: JsonObject) -> list[str]:
    lines: list[str] = []
    items = list(record.items())
    for index, (key, value) in enumerate(items):
        suffix = "," if index < len(items) - 1 else ""
        lines.append(
            f"  {json.dumps(key, ensure_ascii=False)}: {_render_exiftool_json_value(value)}{suffix}"
        )
    return lines


def _render_exiftool_json_value(value: JsonValue | TagValue, indent: str = "  ") -> str:
    """Source: ../exiftool/exiftool, sub FormatJSON."""
    if isinstance(value, BinaryTagListValue | BinaryTagValue | StructureValue):
        return json.dumps(text_value(value), ensure_ascii=False)
    if _is_binary_tag_value_like(value):
        return json.dumps(
            f"(Binary data {value.byte_count} bytes, use -b option to extract)",
            ensure_ascii=False,
        )
    if isinstance(value, list):
        rendered_items = ",".join(_render_exiftool_json_value(item, indent) for item in value)
        return f"[{rendered_items}]"
    if isinstance(value, dict):
        members = ",\n".join(
            f"{indent}  {json.dumps(key, ensure_ascii=False)}: "
            f"{_render_exiftool_json_value(item, f'{indent}  ')}"
            for key, item in value.items()
        )
        return f"{{\n{members}\n{indent}}}"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return number_text(value)
    if value is None:
        return "null"
    if not isinstance(value, _QuotedString) and _is_exiftool_json_unquoted_string(value):
        return value.lower() if value.lower() in {"true", "false"} else value
    return _json_string(value)


def _json_string(value: str) -> str:
    """Quote a string as ExifTool does. It leaves out null characters."""
    text = re.sub(r'["\\]', lambda match: f"\\{match[0]}", value.replace("\0", ""))
    text = text.replace("\t", "\\t").replace("\n", "\\n").replace("\r", "\\r")
    text = re.sub(r"[\x01-\x1f\x7f]", lambda match: f"\\u{ord(match[0]):04X}", text)
    return f'"{text}"'


def _render_php_array(record: JsonObject, *, indent: str) -> str:
    """Render one file or structure. Source: ../exiftool/exiftool, sub FormatJSON."""
    lines = ",\n".join(
        f"{indent}  {_render_php_string(key, binary=False, force_quote=True)} => "
        f"{_render_php_value(value, indent=indent + '  ')}"
        for key, value in record.items()
    )
    return f"Array(\n{lines}\n{indent})"


def _render_php_value(value: JsonValue, *, indent: str) -> str:
    if isinstance(value, list):
        return f"Array({','.join(_render_php_value(item, indent=indent) for item in value)})"
    if isinstance(value, dict):
        return _render_php_array(value, indent=indent)
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return json.dumps(value, ensure_ascii=False)
    if value is None:
        return "NULL"
    return _render_php_string(
        value,
        binary=isinstance(value, _PhpBinaryString),
        force_quote=isinstance(value, _QuotedString),
    )


def _render_php_string(value: str, *, binary: bool, force_quote: bool) -> str:
    # Source: ../exiftool/exiftool lines 3796-3827 use EscapeJSON for PHP too:
    # numbers remain unquoted, "$" is escaped, controls use \xNN, and non-binary
    # strings lose trailing NULs.
    if not force_quote and _EXIFTOOL_JSON_NUMBER_RE.fullmatch(value) is not None:
        return value
    escaped = _escape_php_json_basics(value)
    if not binary:
        escaped = escaped.rstrip("\0")
    escaped = escaped.replace("$", "\\$")
    escaped = "".join(_php_control_escape(character) for character in escaped)
    return f'"{escaped}"'


def _escape_php_json_basics(value: str) -> str:
    output: list[str] = []
    for character in value:
        if character == '"':
            output.append('\\"')
        elif character == "\\":
            output.append("\\\\")
        elif character == "\t":
            output.append("\\t")
        elif character == "\n":
            output.append("\\n")
        elif character == "\r":
            output.append("\\r")
        else:
            output.append(character)
    return "".join(output)


def _php_control_escape(character: str) -> str:
    ordinal = ord(character)
    if ordinal < 0x20 or ordinal == 0x7F:
        return f"\\x{ordinal:02X}"
    return character


def _is_exiftool_json_unquoted_string(value: str) -> bool:
    return (
        value.lower() in {"true", "false"} or _EXIFTOOL_JSON_NUMBER_RE.fullmatch(value) is not None
    )


def _is_binary_tag_value_like(value: JsonValue | TagValue) -> TypeGuard[_BinaryTagValueLike]:
    return value.__class__.__name__ == "BinaryTagValue" and hasattr(value, "byte_count")
