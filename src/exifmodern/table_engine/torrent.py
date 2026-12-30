"""Read BitTorrent files. Source: ../exiftool/lib/Image/ExifTool/Torrent.pm."""

from __future__ import annotations

lazy import re
lazy from dataclasses import replace

lazy from exifmodern.perl_text import upper_first
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ScalarReferenceValue,
)
lazy from exifmodern.table_engine.charsets import decode_text
lazy from exifmodern.table_engine.directories import handle_tag, new_tag
lazy from exifmodern.table_engine.file_types import set_file_type
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagTable, tag_table
lazy from exifmodern.table_engine.values import FileData, StructureItem

_MAX_DEPTH, _MAX_TEXT, _MAX_VALUE = 60, 256, 10000000
_NUMBER = re.compile(rb"(-?\d+)e")
_LENGTH = re.compile(rb"(\d+):")


class _Decoder:
    """Source: sub ReadBencode. ``problem`` is the last error, in ExifTool's words."""

    def __init__(self, data: bytes) -> None:
        self._data = data
        self._position = 0
        self.problem = ""

    def read(self, depth: int = 0) -> StructureItem:
        """Return the next value, or ``None`` at the end of a list, and after an error."""
        kind = self._data[self._position : self._position + 1]
        if not kind:
            return None
        if kind.isdigit():
            return self._string()
        self._position += 1
        if kind == b"i":
            match = _NUMBER.match(self._data, self._position)
            if match is None:
                # after this ExifTool has lost its place, and finds nothing more
                self._position = len(self._data)
                return None
            self._position = match.end()
            return match[1].decode()
        if kind in {b"d", b"l"} and depth < _MAX_DEPTH:
            return self._dictionary(depth) if kind == b"d" else self._list(depth)
        if kind != b"e":
            self.problem = "Bad format"
        return None

    def _dictionary(self, depth: int) -> dict[str, StructureItem]:
        result: dict[str, StructureItem] = {}
        while (key := self.read(depth + 1)) is not None:
            if isinstance(key, ScalarReferenceValue):
                key = key.value
            if isinstance(key, (dict, list)):
                self.problem = "Bad dictionary key"
                break
            value = self.read(depth + 1)
            if value is None:
                break
            result[str(key)] = value
        return dict(sorted(result.items()))

    def _list(self, depth: int) -> list[StructureItem]:
        result: list[StructureItem] = []
        while (value := self.read(depth + 1)) is not None:
            result.append(value)
        return result

    def _string(self) -> StructureItem:
        match = _LENGTH.match(self._data, self._position)
        if match is None:
            self.problem = "Bad format"
            return None
        size = int(match[1])
        value = self._data[match.end() : match.end() + size]
        if len(value) < size:
            # reading goes on after the size, which may bring another problem
            self._position = match.end()
            self.problem = "Truncated byte string"
            return None
        self._position = match.end() + size
        if size > _MAX_VALUE:
            return ScalarReferenceValue(f"(Binary data {size} bytes)")
        text = value.decode("latin-1")
        if size > _MAX_TEXT:
            return ScalarReferenceValue(text)
        if not re.search(rb"[^\t\x20-\x7e]", value):
            return text
        try:
            value.decode("utf-8")
        except UnicodeDecodeError:
            return ScalarReferenceValue(text)
        return decode_text(text, "UTF8", "MM")


def read_torrent(session: Session, file: FileData, extension: str) -> bool:
    """Source: sub ProcessTorrent."""
    decoder = _Decoder(file[0 : len(file)])
    content = decoder.read()
    if decoder.problem:
        session.warn(f"Bencode error: {decoder.problem}")
    if not isinstance(content, dict):
        return False
    if not any(content.get(name) for name in ("announce", "created by", "info")):
        return False
    set_file_type(session, extension)
    table = tag_table("Image::ExifTool::Torrent::Main")
    return _store(session, table, content, "", "", []) > 0


def _store(
    session: Session,
    table: TagTable,
    content: dict[str, StructureItem],
    base_id: str,
    base_name: str,
    numbers: list[int],
) -> int:
    """Store the items of a dictionary, and return how many tags that makes.

    ``numbers`` are the places in the lists around them, which become part of the names.
    Source: sub ExtractTags.
    """
    count = 0
    for key, value in content.items():
        tag_id = f"{base_id}/{key}" if base_id else key
        if not table.tags(tag_id):
            name = base_name + _name_of(key)
            new_tag(table, tag_id, name)
            if session.verbose is not None:
                session.verbose.say(f"  [adding {tag_id} '{name}']")
        info = table.tags(tag_id)[0]
        if isinstance(value, list) and info.has("JoinPath"):
            parts = (part if isinstance(part, (str, int)) else "(Binary data)" for part in value)
            value = "/".join(map(str, parts))
        is_list = isinstance(value, list)
        for place, item in enumerate(_flat(value), 1):
            places = [*numbers, place] if is_list else numbers
            count += _store_item(session, table, tag_id, item, places)
    return count


def _flat(value: StructureItem) -> list[StructureItem]:
    """Return the items of a list. Those of lists inside it come after all others."""
    items: list[StructureItem] = []
    waiting = [value]
    while waiting:
        item = waiting.pop(0)
        if isinstance(item, list):
            waiting += item
        else:
            items.append(item)
    return items


def _store_item(
    session: Session, table: TagTable, tag_id: str, value: StructureItem, places: list[int]
) -> int:
    info = table.tags(tag_id)[0]
    if places:
        tag_id += "_".join(map(str, places))
        if not table.tags(tag_id):
            entry = new_tag(table, tag_id, info.name)
            entry.name = _numbered(info.name, places)
            entry.properties |= info.properties
            entry.sub_directory = info.sub_directory
            entry.value_conv, entry.print_conv = info.value_conv, info.print_conv
        info = table.tags(tag_id)[0]
    if isinstance(value, dict):
        if session.has_option("Struct") and info.name == "Info":
            session.found_structure(replace(info, sub_directory=None), value)
            return 1
        if info.sub_directory is not None:
            inner = tag_table(info.sub_directory["TagTable"])
            return _store(session, inner, value, "", "", places)
        return _store(session, table, value, tag_id, info.name, places)
    if isinstance(value, list) or value is None:
        return 0
    handle_tag(session, table, tag_id, value)
    return 1


def _name_of(key: str) -> str:
    name = re.sub(
        r"[^-_a-zA-Z0-9]+(.?)",
        lambda match: match[1].upper(),
        upper_first(key),
        flags=re.DOTALL,
    )
    return name if re.match(r"[A-Z].", name, re.DOTALL) else f"Tag{name}"


def _numbered(name: str, places: list[int]) -> str:
    """Put numbers in the places of the ones in a name, and the others at its end."""
    rest = [str(place) for place in places]
    name = re.sub("1", lambda _match: rest.pop(0) if rest else "", name)
    for number in rest:
        name += ("_" if name[-1:].isdigit() else "") + number
    return name
