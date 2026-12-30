"""Read Matroska files: MKV, MKA, MKS and WEBM.

Source: ../exiftool/lib/Image/ExifTool/Matroska.pm.
"""

from __future__ import annotations

lazy import math
lazy import re
lazy import struct
lazy from dataclasses import field, replace

lazy from exifmodern.exiftool_compat.core import convert_unix_time
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    VmScalar,
)
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.charsets import decode_text
lazy from exifmodern.table_engine.directories import handle_tag, new_tag
lazy from exifmodern.table_engine.file_types import override_file_type, set_file_type
lazy from exifmodern.table_engine.session import Fields, Session
lazy from exifmodern.table_engine.tables import Lookup, TagInfo, TagTable, tag_table
lazy from exifmodern.table_engine.values import FileData

_START = b"\x1a\x45\xdf\xa3"
_FIRST_BLOCK = 65536
_SEEK_HEAD, _TRACK = 0x14D9B74, 0x2E
# the size of an element that does not tell it, and so goes on to the end of the file
_ENDLESS = 1e20
_MAX_SIZE = 10000000
# from here on, blocks are only skipped if the option LargeFileSupport is on
_LARGE = 0x80000000
_MAX_INTEGER = 0xFFFFFFFFFFFFFFFF
# from 1970 to 2001, in seconds
_EPOCH = ((2001 - 1970) * 365 + 8) * 24 * 3600
_VIDEO, _AUDIO, _COMPLEX, _SUBTITLE = "1", "2", "3", "17"


@dataclass(slots=True)
class _Structure:
    """A SimpleTag element: a name, a value, and others inside."""

    values: dict[str, VmScalar] = field(default_factory=dict)
    members: list[_Structure] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class _Master:
    """An element made of others. ``structure`` is the one around it."""

    end: float
    name: str
    structure: _Structure | None


def read_matroska(session: Session, file: FileData, extension: str) -> bool:
    """Source: sub ProcessMKV."""
    if file[0:4] != _START:
        return False
    length, size = _variable_integer(file[4:_FIRST_BLOCK][:32], 0)
    if size is None or size <= 0:
        return False
    if length + size > min(len(file), _FIRST_BLOCK) - 4:
        session.warn("Truncated Matroska header")
        return True
    set_file_type(session, extension)
    session.byte_order = "MM"
    track_types: Fields = {}
    session.fields["TrackTypes"] = track_types
    depth = len(session.path)
    _Reader(session, file, 4 + length).read()
    del session.path[depth:]
    session.set_group1("")
    if not {_VIDEO, _COMPLEX} & track_types.keys():
        if _AUDIO in track_types:
            override_file_type(session, "MKA")
        elif _SUBTITLE in track_types:
            override_file_type(session, "MKS")
    return True


def _variable_integer(data: bytes, position: int) -> tuple[int, int | None]:
    """Return the position after an integer, and its value.

    The value is -1 for one that is reserved, and ``None`` without enough data.
    Source: sub GetVInt.
    """
    if position >= len(data):
        return position, None
    first, count = data[position], 0
    position += 1
    if not first:
        if position >= len(data) or not data[position]:
            return position, None
        first, count = data[position], 7
        position += 1
    zeros = 8 - first.bit_length()
    count += zeros
    mask = 0x7F >> zeros
    rest = data[position : position + count]
    if len(rest) < count:
        return position, None
    value = first & mask
    is_reserved = value == mask and rest == b"\xff" * count
    return position + count, -1 if is_reserved else value << 8 * count | int.from_bytes(rest)


class _Reader:
    """Goes through the elements of a file, one after the other."""

    def __init__(self, session: Session, file: FileData, position: int) -> None:
        self._session = session
        self._file = file
        self._position = position
        self._table = tag_table("Image::ExifTool::Matroska::Main")
        self._masters: list[_Master] = []
        self._structure: _Structure | None = None
        # at which depth the group of a track ends
        self._group_depth: int | None = None
        self._groups: dict[str, str] = {}
        self._chapters = 0
        self._is_shown = True
        self._seek_offset = 0
        self._seek: dict[str, int] = {}
        self._places: dict[str, int] = {}
        reads_all = 2 if session.unknown_level > 1 or session.verbose is not None else 0
        self._reads_all = reads_all + bool(session.option("ExtractEmbedded"))
        session.fields["SeekHeadOffset"] = 0

    def read(self) -> None:
        verbose = self._session.verbose
        indent = "" if verbose is None else verbose.indent
        while self._read_element():
            pass
        if verbose is not None:
            verbose.indent = indent

    def _read_element(self) -> bool:
        """Read one element, and return whether there may be more."""
        while self._masters and self._position >= self._masters[-1].end:
            self._end_master()
        head = self._file[self._position : self._position + 32]
        length, tag = _variable_integer(head, 0)
        if tag is None or tag < 0:
            return False
        if tag == _SEEK_HEAD:
            self._seek_offset = self._position + length - 4
            self._session.fields["SeekHeadOffset"] = self._seek_offset
        length, given_size = _variable_integer(head, length)
        if given_size is None:
            return False
        self._position += length
        size: float = _ENDLESS if given_size < 0 else given_size
        if self._masters and self._position + size > self._masters[-1].end:
            master = self._masters[-1]
            self._session.warn(f"Invalid or corrupted {master.name} master element")
            self._position = int(master.end)
            return True
        info = self._entry(tag)
        if info is not None and info.sub_directory is not None and not info.text("NotEBML"):
            if info.name != "Cluster" or self._reads_all >= 2:
                self._begin_master(info.name, size)
                return True
            if not self._reads_all:
                return self._go_to_tags()
            info = None
        verbose = self._session.verbose
        if info is None and verbose is not None:
            shown = 0x7FFFFFFFFFFFFFFF if given_size < 0 else given_size
            verbose.note(f"- Tag 0x{min(tag, _MAX_INTEGER):x} (Unknown, {shown} bytes)")
        if given_size < 0:
            return False
        if given_size >= _LARGE:
            if not self._session.has_option("LargeFileSupport"):
                return False
            if str(self._session.option("LargeFileSupport")) == "2":
                self._session.warn("Processing large block (LargeFileSupport is 2)")
        if info is None or given_size > _MAX_SIZE:
            self._position += given_size
            return True
        data = self._file[self._position : self._position + given_size]
        if len(data) < given_size:
            return False
        self._store(info, data)
        self._position += given_size
        return True

    def _entry(self, tag: int) -> TagInfo | None:
        if tag == _TRACK:
            # its condition only forgets the type of the last track
            self._session.fields.pop("TrackType", None)
            return self._table.tags(str(tag))[0]
        if tag > _MAX_INTEGER:
            return None  # for Perl this is no whole number
        choice = self._session.choose(self._table, str(tag))
        if isinstance(choice, TagInfo):
            self._is_shown = True
            return choice
        entries = self._table.tags(str(tag))
        # the places of other elements are needed, even if they are not shown
        self._is_shown = False
        return entries[0] if entries and entries[0].text("SeekInfo") else None

    def _go_to_tags(self) -> bool:
        """Skip what a video is made of, if there are tags after it."""
        place = self._places.get("Tags", 0)
        if place <= self._position:
            return False
        self._position = place
        return True

    # --- elements made of others --------------------------------------------------------------

    def _begin_master(self, name: str, size: float) -> None:
        session = self._session
        session.path.append(name)
        if session.verbose is not None:
            session.verbose.enter()
            session.verbose.directory(name, size=size)
        self._masters.append(_Master(self._position + size, name, self._structure))
        if name == "SimpleTag":
            self._structure = _Structure()
        if name == "ChapterAtom":
            self._chapters += 1
            session.set_group1(f"Chapter{self._chapters}")
            self._group_depth = len(self._masters)
        elif name == "Info" and not session.text("SET_GROUP1"):
            session.set_group1("Info")
            self._group_depth = len(self._masters)

    def _end_master(self) -> None:
        depth, master = len(self._masters), self._masters.pop()
        if master.name == "Seek":
            self._remember_place()
        if self._structure is not None:
            outer = self._masters[-1].structure if self._masters else None
            if outer is not None:
                outer.members.append(self._structure)
            else:
                self._store_structure(self._structure, None, "", "")
            self._structure = outer
        if self._group_depth == depth:
            self._session.set_group1("")
        self._session.path.pop()
        if self._session.verbose is not None:
            self._session.verbose.leave()

    def _remember_place(self) -> None:
        if {"ID", "Position"} <= self._seek.keys():
            entries = self._table.tags(str(self._seek["ID"]))
            if len(entries) == 1:
                self._places[entries[0].name] = self._seek["Position"] + self._seek_offset
        self._seek.clear()

    # --- values -------------------------------------------------------------------------------

    def _store(self, info: TagInfo, data: bytes) -> None:
        session, name = self._session, info.name
        value = self._value(info.text("Format"), data) if info.has("Format") else None
        text = perl_string(value)
        if name == "TrackNumber":
            session.set_group1(f"Track{text}")
            self._group_depth = len(self._masters)
        elif name == "TrackUID" and session.text("SET_GROUP1"):
            self._groups[text] = session.text("SET_GROUP1")
        elif name == "TagTrackUID" and text in self._groups:
            session.set_group1(self._groups[text])
            # it is for all of the element around the one that has this
            self._group_depth = len(self._masters) - 1
        if self._structure is not None or info.text("NoSave"):
            if session.verbose is not None:
                position = self._position
                session.verbose.tag(info.tag_id, info, value, data=data, position=position)
            if self._structure is not None and value is not None:
                self._structure.values[name] = value
            return
        if kind := info.text("SeekInfo"):
            if value is None:
                value = _variable_integer(data, 0)[1]
            if isinstance(value, int):
                self._seek[kind] = value
            if not self._is_shown:
                return
            if kind == "ID":
                # what is no number counts as zero
                value = data.decode("latin-1") if value is None else value
                shown = self._shown_id(value) if isinstance(value, int) else "0x0"
                names = Lookup({str(value): shown}, None, None)
                info = replace(info, print_conv=names)
        handle_tag(
            *(session, self._table, info.tag_id, value),
            data=data,
            data_position=self._position,
            info=info,
        )

    def _shown_id(self, tag: int) -> str:
        entries = self._table.tags(str(tag))
        return f"0x{tag:x} ({entries[0].name})" if len(entries) == 1 else f"0x{tag:x}"

    def _value(self, kind: str, data: bytes) -> VmScalar:
        match kind:
            case "string" | "utf8":
                text = data.partition(b"\0")[0].decode("latin-1")
                return decode_text(text, "UTF8", "MM") if kind == "utf8" else text
            case "float":
                if len(data) not in {4, 8}:
                    self._session.warn(f"Illegal float size ({len(data)})")
                    return None
                number: float = struct.unpack(">f" if len(data) == 4 else ">d", data)[0]
                return number
            case "signed":
                return _signed(data)
            case "date":
                seconds = _signed(data) / 1e9 + _EPOCH
                return f"{convert_unix_time([seconds, None, -9])}Z"
            case _:
                return _perl_number(int.from_bytes(data))

    def _store_structure(
        self, structure: _Structure, parent: TagInfo | None, language: str, country: str
    ) -> None:
        """Source: sub HandleStruct."""
        session, table = self._session, tag_table("Image::ExifTool::Matroska::StdTag")
        values = structure.values
        tag = str(values.get("TagName") or "")
        info = entry = _standard_tag(session, table, tag)
        if parent is not None:
            tag_id, name = f"{parent.tag_id}/{tag}", f"{parent.name}/{info.name}"
            entry = replace(info, tag_id=tag_id, name=name)
            if not table.tags(tag_id):
                _tell_added(session, tag_id, name)
                info = replace(entry, name=re.sub(r"[^-\w]", "", name, flags=re.ASCII))
                table.add(info)
        value = values.get("TagString", values.get("TagBinary"))
        if value is not None:
            spoken = values.get("TagLanguageBCP47") or values.get("TagLanguage")
            language = str(spoken or language)
            code = f"{language or 'eng'}-{country}" if country else language
            if code:
                tag_id = f"{info.tag_id}-{code}"
                if not table.tags(tag_id):
                    made = info.in_language(code)
                    name = re.sub(r"[^-\w]", "", made.name, flags=re.ASCII)
                    table.add(replace(made, name=name))
                handle_tag(session, table, tag_id, value)
            else:
                handle_tag(session, table, entry.tag_id, value)
            if tag == "COUNTRY":
                # this tells about the tags inside, and is not one around them
                country = str(value)
                for member in structure.members:
                    self._store_structure(member, parent, language, country)
                return
        for member in structure.members:
            self._store_structure(member, entry, language, country)


def _tell_added(session: Session, tag: str, name: str) -> None:
    if session.verbose is not None:
        session.verbose.say(f"  [adding {tag} = {name}]")


def _standard_tag(session: Session, table: TagTable, tag: str) -> TagInfo:
    if entries := table.tags(tag):
        return entries[0]
    name = re.sub(r"[^0-9a-zA-Z_]", "", tag.lower().capitalize())
    name = re.sub(r"_([a-z])", lambda match: match[1].upper(), name)
    name = f"Tag_{name}" if len(name) < 2 else name
    _tell_added(session, tag, name)
    return new_tag(table, tag, name)


def _signed(data: bytes) -> int | float:
    value = int.from_bytes(data, signed=True)
    # beyond this Perl counts with less precision
    return value if value >= 0 or len(data) < 8 else _perl_number(value, limit=0)


def _perl_number(value: int, limit: int = _MAX_INTEGER) -> int | float:
    if value <= limit and value >= 0:
        return value
    try:
        return float(value)
    except OverflowError:
        return math.inf
