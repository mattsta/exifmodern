"""Write Photoshop's image resources, and the files of Photoshop.

Source: ExifTool's WritePhotoshop.pl, and sub ProcessPSD in Photoshop.pm.
"""

from __future__ import annotations

lazy import re
lazy from typing import BinaryIO

lazy from exifmodern.table_engine.directories import sub_table
lazy from exifmodern.table_engine.tables import TagInfo, TagTable, tag_table
lazy from exifmodern.table_engine.values import FileData
lazy from exifmodern.write_engine.files import copy_data
lazy from exifmodern.write_engine.groups import DirectoryMap
lazy from exifmodern.write_engine.rules import WriteRule, table_rule, write_rule
lazy from exifmodern.write_engine.trailers import rewrite_trailers, write_trailers
lazy from exifmodern.write_engine.writer import OldDirectory, Writer

_PHOTOSHOP_TABLE = "Image::ExifTool::Photoshop::Main"
_EXIF_TABLE = "Image::ExifTool::Exif::Main"
# the usual type of a resource, and all of them
_TYPE = b"8BIM"
_TYPES = frozenset({_TYPE, b"PHUT", b"DCSR", b"AgHg", b"MeSa"})
_DIGEST_TAG = "1061"
_IPTC_AND_XMP = ("1028", "1060")
_NAME_IN_VALUE = re.compile(rb".*/#(.{0,255})#/$", re.DOTALL)
_NO_NAME = b"\0\0"

_PSD_HEADER_SIZE = 30
_PSD_MAP: DirectoryMap = {
    **dict.fromkeys(("IPTC", "XMP", "EXIFInfo", "ICC_Profile"), "Photoshop"),
    "IFD0": "EXIFInfo",
    **dict.fromkeys(("IFD1", "ExifIFD", "GPS", "SubIFD", "GlobParamIFD", "PrintIM"), "IFD0"),
    "InteropIFD": "ExifIFD",
    "MakerNotes": "ExifIFD",
}


def write_photoshop(writer: Writer, directory: OldDirectory, table: TagTable) -> bytes | None:
    writer.session.byte_order = "MM"
    return _PhotoshopWriter(writer, directory, table).write()


class _PhotoshopWriter:
    def __init__(self, writer: Writer, directory: OldDirectory, table: TagTable) -> None:
        self._writer = writer
        self._directory = directory
        self._table = table
        self._new_tags = {rule.info.tag_id: rule for rule in writer.rules_for(table)}
        parent = table.group(0)
        self._added = writer.directories_to_add(table, parent)
        self._edited = writer.directories_to_edit(table, parent)
        self._output = bytearray()

    def write(self) -> bytes | None:
        is_good = self._write_old()
        if not is_good:
            self._output.clear()
        self._write_new()
        return bytes(self._output) if is_good or self._output else None

    def _write_old(self) -> bool:
        """Write the resources that are there. Return whether they are in order."""
        data, start = self._directory.data, self._directory.start
        end = start + (self._directory.length or len(data) - start)
        position = start
        info: TagInfo | None = None
        while position + 8 < end:
            # resources start at even distances from the first one
            position += (position ^ start) & 1
            kind = data[position : position + 4]
            if kind not in _TYPES:
                self._writer.error("Bad Photoshop IRB resource")
                return False
            tag = str(int.from_bytes(data[position + 4 : position + 6]))
            name_size = 1 + int.from_bytes(data[position + 6 : position + 7])
            name_size += name_size & 1
            if position + name_size + 10 > end:
                self._writer.error("Bad APP13 resource block")
                return False
            name = data[position + 6 : position + 6 + name_size]
            position += name_size + 10
            size = int.from_bytes(data[position - 4 : position])
            if position + size > end:
                self._writer.error(f"Bad APP13 resource data size {size}")
                return False
            value: bytes | None = data[position : position + size]
            if kind == _TYPE and tag in self._new_tags:
                info = self._new_tags[tag].info
                name, value = self._replaced(tag, name, data[position : position + size])
            else:
                if kind == _TYPE:
                    # another type is taken for the same tag as the resource before it
                    info = self._directory_in(tag)
                if info is not None and info.sub_directory is not None:
                    self._added.pop(tag, None)
                    inner = OldDirectory(data, position, size, parent=self._directory.name)
                    name, value = self._written(info, inner, name)
            if value is not None:
                self._append(kind, tag, name, value)
            position += size
        return True

    def _append(self, kind: bytes, tag: str, name: bytes, value: bytes) -> None:
        self._output += kind + int(tag).to_bytes(2) + name + len(value).to_bytes(4) + value
        if len(value) & 1:
            self._output += b"\0"

    # --- old resources -----------------------------------------------------------------

    def _replaced(self, tag: str, name: bytes, old: bytes) -> tuple[bytes, bytes | None]:
        """Return the name and the value of a tag, or no value if it is deleted."""
        writer, rule = self._writer, self._new_tags.pop(tag)
        entry = writer.values.find(rule)
        old_text = old.decode("latin-1")
        is_replaced = bool(writer.is_overwriting(entry, old_text))
        if not is_replaced and tag == _DIGEST_TAG and entry is not None:
            is_replaced = any(
                word in (entry.old_values or ()) and self._digest(word) == old_text
                for word in ("new", "old")
            )
        if not is_replaced:
            return name, old
        writer.say_value(f"- Photoshop:{rule.info.name}", old)
        writer.changes += 1
        if tag == _DIGEST_TAG:
            # it is added last, when the digest is known
            self._new_tags[tag] = rule
            return name, None
        new = writer.new_data(entry)
        if new is None:
            return name, None
        name, new = _with_name(rule.info, name, new)
        writer.say_value(f"+ Photoshop:{rule.info.name}", new)
        return name, new

    def _digest(self, word: str) -> str:
        """Return the digest of the ``old`` or the ``new`` IPTC, if there is one."""
        return self._writer.session.text(f"{word.title()}IPTCDigest")

    def _directory_in(self, tag: str) -> TagInfo | None:
        """Return the entry of a resource that is a directory to be written again."""
        if rule := self._edited.get(tag):
            return rule.info
        info = self._writer.session.choose(self._table, tag)
        if not isinstance(info, TagInfo) or info.sub_directory is None:
            return None
        inner = sub_table(info, self._table)
        # EXIF is left out because it may have this directory in it, except in files where it
        # is known to have IPTC or XMP
        if inner.name == _EXIF_TABLE and not (
            self._writer.file_type == "PSD" and any(tag in self._edited for tag in _IPTC_AND_XMP)
        ):
            return None
        return info if table_rule(inner).text("WRITE_PROC") else None

    def _written(
        self, info: TagInfo, inner: OldDirectory, name: bytes
    ) -> tuple[bytes, bytes | None]:
        """Return the name and the data of a directory, or no data if it is deleted."""
        table, procedure = sub_table(info, self._table), write_rule(info).text("WriteProc")
        new = self._writer.write_directory(inner, table, procedure)
        if new is None:
            return name, inner.old_data if inner.exists else None
        return _with_name(info, name, new) if new else (name, None)

    # --- new resources -----------------------------------------------------------------

    def _write_new(self) -> None:
        writer = self._writer
        for tag in sorted([*self._new_tags, *self._added], key=int):
            name, value = _NO_NAME, None
            if rule := self._new_tags.get(tag):
                value = self._new_value(rule)
                if value is None:
                    continue
                writer.say_value(f"+ Photoshop:{rule.info.name}", value)
                writer.changes += 1
                name, value = _with_name(rule.info, name, value)
            else:
                inner = OldDirectory(b"", parent=self._directory.name, exists=False)
                name, value = self._written(self._added[tag].info, inner, name)
                if value is None:
                    continue
            self._append(_TYPE, tag, name, value)
            writer.changes += 1

    def _new_value(self, rule: WriteRule) -> bytes | None:
        entry = self._writer.values.find(rule)
        value = self._writer.new_data(entry)
        if rule.info.tag_id == _DIGEST_TAG and value is not None:
            # if it is only to be changed, it was here
            if value in {b"new", b"old"}:
                return self._digest(value.decode()).encode("latin-1") or None
            return value
        return value if entry is not None and entry.creates else None


def _with_name(info: TagInfo, name: bytes, value: bytes) -> tuple[bytes, bytes]:
    """Take the name of a resource from the end of its value. Source: sub SetResourceName."""
    wanted = info.text("SetResourceName")
    if not wanted:
        return name, value
    if found := _NAME_IN_VALUE.match(value):
        new_name = found[1]
        value = value[: -4 - len(new_name)]
    elif wanted == "1":
        return name, value
    else:
        new_name = wanted.encode("latin-1")
    name = bytes((len(new_name),)) + new_name
    return name + bytes(len(name) & 1), value


def write_psd(writer: Writer, data: FileData, output: BinaryIO) -> bool:
    """Write the resources of a file, and copy its layers and its image."""
    header = data[0:_PSD_HEADER_SIZE]
    if len(header) < _PSD_HEADER_SIZE or not header.startswith((b"8BPS\0\x01", b"8BPS\0\x02")):
        return False
    writer.session.byte_order = "MM"
    writer.set_file_type(kind="PSD" if header[5] == 1 else "PSB")
    # the header ends with the size of the data about colours
    position = _PSD_HEADER_SIZE + int.from_bytes(header[-4:])
    start = data[0:position]
    output.write(start)
    is_complete = len(start) == position
    if is_complete:
        writer.choose_directories(_PSD_MAP)
        length = data[position : position + 4]
        size = int.from_bytes(length) if len(length) == 4 else 0
        position += 4
        old = data[position : position + size]
        directory = OldDirectory(old, length=size, name="Photoshop")
        resources = write_photoshop(writer, directory, tag_table(_PHOTOSHOP_TABLE))
        is_complete = bool(resources) and len(length) == 4 and len(old) == size
        if resources:
            output.write(len(resources).to_bytes(4) + resources)
            _copy_rest(writer, data, position + size, output)
    if not is_complete and not writer.errors:
        writer.error("Error writing output file")
    return True


def _copy_rest(writer: Writer, data: FileData, position: int, output: BinaryIO) -> None:
    trailers = rewrite_trailers(writer, data, 0)
    if trailers is not None and trailers.start < position:
        writer.warn("Overlapping trailer")
        trailers = None
    if trailers is None:
        copy_data(data, position, len(data) - position, output)
        return
    copy_data(data, position, trailers.start - position, output)
    write_trailers(writer, trailers, output)
