"""Print the tags of files as RDF/XML, for -X.

Source: ../exiftool/exiftool, subs GetImageInfo, FormatXML and EncodeXML.
"""

from __future__ import annotations

lazy import re
lazy from base64 import b64encode
lazy from collections.abc import Callable, Iterable, Sequence

lazy from exifmodern.public_api.requests import OutputRenderRequest
lazy from exifmodern.public_api.tag_selection import OutputTag, tag_groups
lazy from exifmodern.public_api.text_output import full_tag_id, output_level
lazy from exifmodern.read_graph_runtime.models import (
    BinaryTagListValue,
    BinaryTagValue,
    StructuredData,
    StructureValue,
    TagValue,
)
lazy from exifmodern.read_graph_runtime.value_text import scalar_text
lazy from exifmodern.table_engine.escaping import escape_html, escape_xml

_UNKNOWN = "Unknown"
XML_ENCODINGS = {
    "UTF8": "UTF-8",
    "Latin": "windows-1252",
    "Latin2": "windows-1250",
    "Cyrillic": "windows-1251",
    "Greek": "windows-1253",
    "Turkish": "windows-1254",
    "Hebrew": "windows-1255",
    "Arabic": "windows-1256",
    "Baltic": "windows-1257",
    "Vietnam": "windows-1258",
    "MacRoman": "macintosh",
}
# the tags about a file itself have only one name in the address of their namespace
_OWN_GROUPS = frozenset({"ExifTool", "File", "Composite", _UNKNOWN})
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_INVALID = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_BASE64_TYPE = " rdf:datatype='http://www.w3.org/2001/XMLSchema#base64Binary'>\n"
_BASE64_LINE = 45

# gives the description of a tag
type Describe = Callable[[OutputTag], str]


def render_files(
    files: Iterable[tuple[str, Sequence[OutputTag], Sequence[OutputTag], Describe]],
    request: OutputRenderRequest,
) -> str:
    """Return a document with a description for each file.

    Each is given by its name, its tags, and the same with those that are hidden.
    """
    encoding = XML_ENCODINGS.get(request.output_charset, "UTF-8")
    parts = [
        f"<?xml version='1.0' encoding='{encoding}'?>\n",
        "<rdf:RDF xmlns:rdf='http://www.w3.org/1999/02/22-rdf-syntax-ns#'>\n",
    ]
    parts += [
        _Writer(request, describe).file(path, tags, found) for path, tags, found, describe in files
    ]
    return "".join([*parts, "</rdf:RDF>\n"])


def _groups(tag: OutputTag) -> tuple[str, str]:
    """Return the groups of a tag in families 0 and 1."""
    if tag.tag is None:
        return tag.group or _UNKNOWN, tag.group or _UNKNOWN
    general, specific, *_others = tag_groups(tag.tag)
    return general, specific


class _Writer:
    def __init__(self, request: OutputRenderRequest, describe: Describe) -> None:
        self._request = request
        self._describe = describe
        self._level = output_level(request)

    def file(self, path: str, tags: Sequence[OutputTag], found: Sequence[OutputTag]) -> str:
        head = [
            f"\n<rdf:Description rdf:about='{escape_xml(_INVALID.sub('.', path))}'",
            "\n  xmlns:et='http://ns.exiftool.org/1.0/' et:toolkit='Image::ExifTool ExifModern'",
        ]
        for name, general in _namespaces(found or tags).items():
            address = name if name == general and name in _OWN_GROUPS else f"{general}/{name}"
            head.append(f"\n  xmlns:{name}='http://ns.exiftool.org/{address}/1.0/'")
        if self._level > 0:
            return "".join([*head, *self._attributes(tags), "/>\n"])
        return "".join([*head, ">", *map(self._element, tags), "\n</rdf:Description>\n"])

    def _attributes(self, tags: Sequence[OutputTag]) -> list[str]:
        """With -s, tags are attributes, of which there can be only one with each name."""
        values: dict[str, str] = {}
        for tag in tags:
            name = f"{_groups(tag)[1]}:{tag.name}"
            if name not in values:
                text = scalar_text(
                    tag.value,
                    list_separator=self._request.list_separator,
                    hint=", use -b option to extract",
                )
                values[name] = self._escaped(_INVALID.sub(".", text))
        return [f"\n {name}='{value}'" for name, value in values.items()]

    def _element(self, tag: OutputTag) -> str:
        group = _groups(tag)[1]
        name = f"{group}:{tag.name}"
        extra = self._details(tag)
        value = tag.value
        if self._request.join_list_values and isinstance(value, list) and not _is_nested(value):
            value = scalar_text(value, list_separator=self._request.list_separator)
        if self._level >= 0:
            return f"\n <{name}{extra}{self._value(value, ' ', group)}</{name}>"
        start, end = f"\n <{name} rdf:parseType='Resource'>", f"\n </{name}>"
        if extra:
            start = f"\n <{name}>\n  <rdf:Description{extra}>"
            end = f"\n  </rdf:Description>{end}"
        parts = [start, f"\n   <et:desc>{self._escaped(self._describe(tag))}</et:desc>"]
        number = value
        if not self._request.numeric_output:
            parts.append(f"\n   <et:prt{self._value(value, '   ', group)}</et:prt>")
            number = None if tag.tag is None else tag.tag.numeric_value
            if number is None and value != tag.value:
                # only the text is joined
                number = tag.value
            if isinstance(number, BinaryTagValue):
                # ExifTool takes it that binary data has no text of its own
                number = None
            elif tag.tag is None:
                # a tag that is missing has a text because of -f, but no value
                number = ""
        if number is not None and (self._request.numeric_output or number != value):
            parts.append(f"\n   <et:val{self._value(number, '   ', group)}</et:val>")
        return "".join([*parts, end])

    def _details(self, tag: OutputTag) -> str:
        """Return the attributes for -D, -H and -t."""
        request = self._request
        if request.xml_tag_id_format == "none" and not request.xml_include_table_metadata:
            return ""
        result = f" et:id='{escape_xml(full_tag_id(tag, request))}'"
        if tag.tag is not None and tag.tag.provenance.language:
            result += f" xml:lang='{tag.tag.provenance.language}'"
        if request.xml_include_table_metadata:
            result += f" et:table='{tag.table_name.removeprefix('Image::ExifTool::')}'"
            if tag.tag is not None and tag.tag.table_index is not None:
                result += f" et:index='{tag.tag.table_index}'"
        return result

    def _value(self, value: TagValue | StructuredData, indent: str, group: str) -> str:
        """Return the rest of the start tag, and what follows it."""
        if isinstance(value, StructureValue):
            value = value.content
        if isinstance(value, (list, BinaryTagListValue)):
            members = value if isinstance(value, list) else value.items
            items = "".join(
                f"\n{indent}  <rdf:li{self._value(item, f'{indent}  ', group)}</rdf:li>"
                for item in members
            )
            return f">\n{indent} <rdf:Bag>{items}\n{indent} </rdf:Bag>\n{indent}"
        if isinstance(value, dict):
            fields = []
            for key, item in value.items():
                # a colon in the name of a JSON member does not end a namespace
                key = key.replace(":", "_") if group == "JSON" else key
                prefix, separator, field = key.partition(":")
                name = f"{_xml_name(prefix)}:{_xml_name(field)}"
                if not separator:
                    name = f"{_xml_name(group)}:{_xml_name(key)}"
                fields.append(
                    f"\n{indent} <{name}{self._value(item, f'{indent} ', group)}</{name}>"
                )
            return f" rdf:parseType='Resource'>{''.join(fields)}\n{indent}"
        if isinstance(value, BinaryTagValue) and self._request.binary_output:
            try:
                text = value.data.decode("utf-8")
            except UnicodeDecodeError:
                return _base64(value.data)
        else:
            text = scalar_text(value, hint=", use -b option to extract")
        # bytes of another character set are meant to be there
        is_other_set = self._request.output_charset != "UTF8"
        if (_CONTROL if is_other_set else _INVALID).search(text):
            return _base64(text.encode("utf-8", "surrogateescape"))
        return f">{self._escaped(text)}"

    def _escaped(self, text: str) -> str:
        if self._request.escape == "HTML":
            return escape_html(text, self._request.output_charset)
        return escape_xml(text)


def _is_nested(items: Sequence[StructuredData | TagValue]) -> bool:
    return any(isinstance(item, (list, dict)) for item in items)


def _base64(data: bytes) -> str:
    lines = (data[start : start + _BASE64_LINE] for start in range(0, len(data), _BASE64_LINE))
    return _BASE64_TYPE + "".join(f"{b64encode(line).decode('ascii')}\n" for line in lines)


def _xml_name(name: str) -> str:
    name = re.sub(r"[^-_A-Za-z0-9.]", "", name)
    return name if re.match(r"[_A-Za-z]", name) else f"_{name}"


def _namespaces(tags: Iterable[OutputTag]) -> dict[str, str]:
    """Return the groups in family 1 that have tags, with the more general group of each."""
    result: dict[str, str] = {}
    for tag in tags:
        general, specific = _groups(tag)
        if isinstance(tag.value, StructureValue):
            _add_groups_of_fields(tag.value.content, general, result)
        result.setdefault(specific, general)
    return result


def _add_groups_of_fields(content: StructuredData, general: str, result: dict[str, str]) -> None:
    if isinstance(content, list):
        for item in content:
            _add_groups_of_fields(item, general, result)
    elif isinstance(content, dict):
        for key, item in content.items():
            prefix, separator, _name = key.partition(":")
            if separator and general != "JSON":
                result.setdefault(prefix, general)
            _add_groups_of_fields(item, general, result)
