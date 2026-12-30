"""Write the atoms of a movie again, one directory at a time.

The media data is not among them: see ``quicktime_media``.

Source: lib/Image/ExifTool/WriteQuickTime.pl, sub WriteQuickTime.
"""

from __future__ import annotations

lazy import re
lazy from dataclasses import field

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.table_engine.media_scan import Trailer
lazy from exifmodern.table_engine.quicktime import (
    MEDIA_NAMES,
    NOT_INHERITED,
    escaped_tag,
    printable_tag,
)
lazy from exifmodern.table_engine.quicktime_items import (
    Item,
    Items,
    location_sizes,
    parse_associations,
    parse_item_box,
)
lazy from exifmodern.table_engine.tables import PerlCode, TagTable, tag_table
lazy from exifmodern.table_engine.values import FileData
lazy from exifmodern.write_engine.conversions import run_conversion
lazy from exifmodern.write_engine.groups import DirectoryMap
lazy from exifmodern.write_engine.new_values import NewValue
lazy from exifmodern.write_engine.quicktime_items import add_item_places, edit_items
lazy from exifmodern.write_engine.quicktime_keys import KeyChanges
lazy from exifmodern.write_engine.quicktime_media import Chunk, MediaEdit, Place, PlaceKind
lazy from exifmodern.write_engine.quicktime_values import (
    AtomDeletedError,
    OldAtom,
    new_value_atom,
)
lazy from exifmodern.write_engine.rules import WriteRule
lazy from exifmodern.write_engine.writer import OldDirectory, Writer

_PREFIX = "Image::ExifTool::QuickTime::"
# atoms that are larger are not read
_MAX_READ, _LARGE_START = 100_000_000, 0x10000
_LARGEST_ATOM = 0x7FFFFFFF
_LARGE_SIZE = 0x7FFFFFFF
_LARGEST_SIZE = 0x7FFFFFFFFFFFFFFF
# in a Meta atom without anything else, these are of no use
_EMPTY_META = {
    "hdlr": "Handler",
    "keys": "Keys",
    "lang": "Language",
    "ctry": "Country",
    "free": "Free",
}
_HTML = re.compile(rb"<b[r>]")
_RIFF_TRAILER = re.compile(rb"(?:gpsa|gps0|gsen|gsea)...\0", re.DOTALL)
# the UUID of an atom is in the condition of its entry
_UUID_CONDITION = re.compile(r"=~\s*/\^(.*)/")
_HEXADECIMAL = re.compile(r"\\x([0-9a-fA-F]{2})")
# the handler of a new Meta atom, and an empty list of keys with their values
_HANDLER = b"\0\0\0\x20hdlr" + bytes(8) + b"%s" + bytes(12)
_EMPTY_KEYS = b"\0\0\0\x10keys" + bytes(8) + b"\0\0\0\x08ilst"
_IN_THIS_FILE, _ELSEWHERE = 1, 2
_SAMPLE_ENTRY_SIZE = 16


class _StoppedError(Exception):
    """A directory cannot be written. The writer has the message."""


class _DamagedError(Exception):
    """Something is no atom. After the media data, it may be a trailer that is not known."""


@dataclass(slots=True)
class MovieChanges:
    """What the atoms of one file share while it is written."""

    # the directory that each directory is in
    places: DirectoryMap
    # new values that are written, so that there is only one if a directory is there twice
    done: set[NewValue] = field(default_factory=set)
    # None before an atom tells of items
    items: Items | None = None
    # by the group of the keys
    keys: dict[str, KeyChanges] = field(default_factory=dict)
    # changes in the media data for items. None if no item was looked at
    edits: list[MediaEdit] | None = None
    # the kinds and the flags of data references, and where the samples of a track are
    references: list[tuple[str, int]] = field(default_factory=list)
    sample_places: int = 0
    # whether offsets came before it was known where the samples are
    assumes_own_data: bool = False
    # the places of offsets in the directory that was written last
    inner_places: list[Place] = field(default_factory=list)


@dataclass(slots=True)
class _Atom:
    tag: str
    # nothing is in these if there is not enough data
    header: bytes
    data: bytes
    # of the data, as the header tells
    size: int


def write_atoms(writer: Writer, directory: OldDirectory, table: TagTable) -> bytes | None:
    """Write a directory of atoms that is inside another atom."""
    atoms = AtomWriter(writer, directory, table, directory.data, [])
    if not atoms.write():
        return None
    if atoms.last_data:
        writer.error("Internal error: WriteLast not on top-level atom!\n")
    assert writer.movie is not None
    writer.movie.inner_places = atoms.places
    return bytes(atoms.output)


class AtomWriter:
    """Writes the atoms of a file or a directory to ``output``."""

    def __init__(
        self,
        writer: Writer,
        directory: OldDirectory,
        table: TagTable,
        content: FileData,
        trailers: list[Trailer],
    ) -> None:
        assert writer.movie is not None
        self.output = bytearray()
        # what comes after the media data, by the order that its tags ask for
        self._last: dict[str, bytes] = {}
        self.places: list[Place] = []
        # the media data, which is not read
        self.media: list[Chunk] = []
        self.trailers = trailers
        self._writer = writer
        self._session = writer.session
        self._movie = writer.movie
        self._directory = directory
        self._table = table
        self._content = content
        self._is_file = directory.file is not None
        self._name = directory.name
        self._path = "-".join(writer.session.path)
        self._position = directory.start
        # where the current atom starts
        self._start = 0
        self._tag = self._last_tag = ""
        self._tracks = 0
        self._deleted = 0
        # zeros that end a directory
        self._end = b""
        # the last box of each kind in the output, with its size
        self._boxes: dict[str, tuple[int, int]] = {}
        # the directories that are there
        self._found: set[str] = set()
        self._has_items = table.name == f"{_PREFIX}ItemList"
        # counts the properties of items
        self._property = 0 if self._name == "ItemPropertyContainer" else None
        limit = table.variables.get("ATOM_COUNT")
        self._atoms_left = None if limit is None else int(str(limit))
        self._new: dict[str, WriteRule] = {}
        self._languages: dict[str, dict[str, WriteRule]] = {}
        self._choose_new_tags()

    def write(self) -> bool:
        """Return whether the directory could be written."""
        if self._name == "ItemProperties":
            self._read_associations()
        try:
            try:
                while self._rewrite_next():
                    pass
            except _DamagedError as problem:
                self._add_unknown_trailer(str(problem))
            if self._deleted:
                tags = "tag" if self._deleted == 1 else "tags"
                self._writer.say(0, f"  [deleting {self._deleted} {self._name} {tags}]")
            self._add_new()
        except _StoppedError:
            return False
        if self._path == "MOV-Meta" and self._writer.edited.get("ItemInformation"):
            self._edit_items()
        if self._end and self.output:
            self.output += self._end
        if self._name == "Meta":
            self._finish_meta()
        return True

    def _stop(self, message: str, minor: int = 0) -> _StoppedError:
        self._writer.error(message, minor)
        return _StoppedError(message)

    # --- what is new -------------------------------------------------------------------

    def _choose_new_tags(self) -> None:
        """Find out which new values belong here.

        Keys are in a Meta atom of their own, not where the map of directories has it.
        """
        writer, path = self._writer, self._path
        media = MEDIA_NAMES.get(self._session.text("MediaType"), "")
        self._keys_group = f"{media}Keys"
        self._keys_path = "MOV-Movie-Track" if media else "MOV-Movie"
        added = writer.added
        in_track = path in {"MOV-Movie-Track", "MOV-Movie-Track-Meta"}
        # whether to add directories for keys, and tags in one that has their values
        self._adds_key_directories = bool(added.get("Keys")) and path in {
            "MOV-Movie",
            "MOV-Movie-Meta",
        }
        # it is not known yet whether a track has sound or video
        self._waits_for_media = in_track and bool(added.get("AudioKeys") or added.get("VideoKeys"))
        self._adds_keys = path == "MOV-Movie-Meta-ItemList" or (
            path == "MOV-Movie-Track-Meta-ItemList" and bool(media)
        )
        is_for_keys = self._adds_key_directories or self._waits_for_media or self._adds_keys
        if self._adds_keys:
            self._find_new_keys()
        elif not is_for_keys:
            self._new = {rule.info.tag_id: rule for rule in writer.rules_for(self._table)}
            for tag_id, rule in self._new.items():
                if rule.source is not None:
                    languages = self._languages.setdefault(rule.source.info.tag_id, {})
                    languages[tag_id] = rule
        self._is_usual_place = path == self._usual_path()
        self._can_create = self._is_usual_place or is_for_keys
        group = self._keys_group if is_for_keys else self._name
        self._deletes_all = self._can_create and group in writer.values.deleted_groups

    def _usual_path(self) -> str:
        """Return the path of this directory where tags are added to it."""
        path = name = self._name
        while isinstance(parent := self._movie.places.get(name), str):
            path, name = f"{parent}-{path}", parent
        return path

    def _find_new_keys(self) -> None:
        """Give the new values for keys that are there the numbers of these."""
        changes = self._movie.keys.get(self._keys_group)
        if changes is None:
            return
        numbers = {
            id(rule): number for number, rule in changes.known.items() if changes.numbers[number]
        }
        for rule in self._writer.rules_for(tag_table(_PREFIX + self._keys_group)):
            number = numbers.get(id(rule)) or numbers.get(id(rule.source))
            if number is None:
                continue
            tag = _number_tag(number)
            if rule.language:
                self._languages.setdefault(tag, {})[rule.info.tag_id] = rule
                tag += f"-{rule.language}"
            self._new[tag] = rule

    def _read_associations(self) -> None:
        """Read ahead to know which properties belong to which item."""
        content, position = self._content, self._position
        while len(header := content[position : position + 8]) == 8:
            size = int.from_bytes(header[:4])
            if size < 8:
                break
            if header[4:] == b"ipma":
                data = content[position + 8 : position + size]
                if len(data) == size - 8:
                    parse_associations(self._session, self._items(), data)
                break
            position += size

    def _items(self) -> Items:
        if self._movie.items is None:
            self._movie.items = Items()
        return self._movie.items

    # --- reading -----------------------------------------------------------------------

    def _read(self, size: int) -> bytes:
        data = self._content[self._position : self._position + size]
        self._position += len(data)
        return data

    def _rewrite_next(self) -> bool:
        """Write one atom again. Return ``False`` after the last one."""
        if self._property is not None:
            self._property += 1
        self._start = self._position
        if self.trailers and self._start >= self.trailers[0].start:
            if self._tag == "inst" and self.trailers[0].kind == "Insta360":
                # what looks like a trailer is in the atom that was written just now
                self.trailers.clear()
            elif self._start != self.trailers[0].start:
                raise _DamagedError(f"Corrupted {self.trailers[0].kind} trailer")
            else:
                return False
        if self._table.tags(self._tag):
            self._last_tag = self._tag
        if self._atoms_left is not None:
            self._atoms_left -= 1
            if self._atoms_left < 0 and not self._is_file:
                self.output += self._content[self._position : len(self._content)]
                return False
        header = self._read(8)
        if len(header) < 8:
            self._read_end(header)
            return False
        self._tag = tag = header[4:].decode("latin-1")
        size = int.from_bytes(header[:4]) - 8
        if size == -8:
            inner = self._after_version(header)
            if inner is None:
                self._read_open_atom(header)
                return False
            header, tag = inner, inner[4:].decode("latin-1")
            self._tag, size = tag, int.from_bytes(header[:4]) - 8
        elif size == -7:
            wide = self._read(8)
            header += wide
            size = self._wide_size(wide)
        elif size < 0:
            raise _DamagedError("Invalid atom size")
        elif not size and tag == "ilst":
            # an Insta360 X6 writes such ones
            self._writer.say(0, "  Ignoring empty ItemList")
            return True
        if tag == "mdat":
            if not self._is_file:
                self._writer.error("'mdat' not at top level")
                return False
            self.media.append(Chunk(self._position, self._position + size, header))
            self._position += size
            return True
        if tag == "cmov":
            raise self._stop("Can't yet write compressed movie metadata")
        if tag == "wide":
            # there is no need for it, because the media data moves anyway
            if size:
                self._writer.warn(f"Incorrect size for 'wide' atom ({size} bytes)")
                self._position += size
            return True
        data = self._read_data(tag, size, len(header))
        if data is None:
            header = data = b""
        self._rewrite(_Atom(tag, header, data, size))
        return True

    def _read_end(self, rest: bytes) -> None:
        if rest == bytes(4):
            # some programs end the user data with it
            self._end = rest
        elif len(rest) > 3 or any(rest):
            self._writer.error(f"Unknown {len(rest)} bytes at end of file", 1)

    def _after_version(self, header: bytes) -> bytes | None:
        """Return the header of the first atom if a version is in front of it by mistake.

        The Insta360 X6 writes the Meta atom of a movie like this.
        """
        size, rest = int.from_bytes(header[4:]), self._content[self._position : self._position + 4]
        is_first = not self._is_file and self._position == len(header)
        if not is_first or size < 8 or size + 4 > len(self._content):
            return None
        if len(rest) < 4 or not (rest.isalpha() and rest.isascii()):
            return None
        self._position += len(rest)
        place = f"{self._directory.parent}-{self._name}"
        if self._session.has_option("IgnoreMinorErrors"):
            self._writer.warn(f"Fixed {place} box format")
        else:
            self._writer.error(f"{place} appears to be a fullbox, not a simple box", 1)
        return header[4:] + rest

    def _read_open_atom(self, header: bytes) -> None:
        """An atom of size zero takes up the rest of the file, or ends a directory."""
        if self._is_file:
            self.media.append(Chunk(self._position, 0, header))
        elif self._name != "CanonCNTH":
            left = len(self._content) - self._position + 4
            message = f"Terminator found in {self._name} with {left} bytes remaining"
            self._writer.error(message, 1)

    def _wide_size(self, data: bytes) -> int:
        if len(data) < 8:
            raise _DamagedError("Truncated extended atom")
        size = int.from_bytes(data)
        if size > _LARGEST_SIZE:
            raise _DamagedError("Invalid atom size")
        if size > _LARGE_SIZE:
            if not self._session.has_option("LargeFileSupport"):
                message = "End of processing at large atom (LargeFileSupport not enabled)"
                raise self._stop(message)
            if str(self._session.option("LargeFileSupport")) == "2":
                self._writer.warn("Processing large atom (LargeFileSupport is 2)")
        if size < 16:
            raise _DamagedError("Invalid extended atom size")
        return size - 16

    def _read_data(self, tag: str, size: int, header_size: int) -> bytes | None:
        """Return the data of an atom, or ``None`` if it is garbage that is deleted."""
        data = self._read(_LARGE_START if size > _MAX_READ else size)
        length = len(data)
        if length == size:
            return data
        is_html = bool(_HTML.match(size.to_bytes(8)[4:]))
        if (length <= 256 and size >= 1024) or (length < 3000 and is_html):
            kind = "garbage" if length <= 256 and size >= 1024 else "extraneous HTML"
            count = length + header_size
            if not self._session.has_option("IgnoreMinorErrors"):
                raise self._stop(f"Possible {kind} at end of file ({count} bytes)", 1)
            self._writer.warn(f"Deleted {kind} at end of file ({count} bytes)")
            return None
        name = printable_tag(tag)
        self._tag = name = name if name.startswith("0x") else escaped_tag(tag)
        if size > _MAX_READ and length == _LARGE_START:
            megabytes = int(size / 0x100000 + 0.5)
            raise _DamagedError(f"'{name}' atom is too large for rewriting ({megabytes} MB)")
        raise _DamagedError(f"Truncated '{name}' atom")

    def _add_unknown_trailer(self, problem: str) -> None:
        """Keep what is after the last atom, or fail if it should be one."""
        entries = self._table.tags(self._tag)
        is_known = bool(entries) and not (len(entries) == 1 and entries[0].unknown)
        if not self._is_file or is_known or self._last_tag not in {"mdat", "moov"}:
            raise self._stop(problem)
        start = self._content[self._start : self._start + 8]
        kind = "RIFF" if _RIFF_TRAILER.match(start) else "Unknown"
        kind = "Kenwood" if start == b"C" * 8 else kind
        end = self.trailers[0].start if self.trailers else len(self._content)
        self.trailers.insert(0, Trailer(kind, self._start, end - self._start))

    # --- one atom ----------------------------------------------------------------------

    def _rewrite(self, atom: _Atom) -> None:
        self._note_handler(atom)
        self._note_offsets(atom)
        rule = self._writer.rule_for(self._table, atom.tag, atom.data)
        if rule is not None:
            self._run_hook(rule, atom.data)
        elif self._name == "ItemList" and (keys := self._movie.keys.get(self._keys_group)):
            number = int.from_bytes(atom.tag.encode("latin-1"))
            if number in keys.numbers:
                rule = keys.known.get(number)
                if not keys.numbers[number]:
                    self._delete_key(rule)
                    return
                atom.tag = _number_tag(keys.numbers[number])
                if atom.header:
                    atom.header = atom.header[:4] + atom.tag.encode("latin-1") + atom.header[8:]
                # the reader of the next atom sees the new number
                self._tag = atom.tag
        if self._deletes_all and self._is_plain_value(rule):
            self._deleted += 1
            self._writer.changes += 1
            return
        if self._property is not None and self._movie.items is not None:
            rule = rule if self._is_of_primary_item(atom.tag) else None
        if rule is not None and (rule.has("Writable") or not rule.defines("Writable")):
            try:
                if rule.info.sub_directory is not None:
                    data = self._write_directory(rule, atom)
                else:
                    data = self._write_value(rule, atom)
            except AtomDeletedError:
                return
            if data is not None:
                self._store(rule, atom, data)
                return
        self._note_references(atom)
        if rule is not None and rule.has("WriteLast"):
            self._add_last(rule, atom.header + atom.data)
        else:
            self._append(atom.tag, atom.header + atom.data)

    @property
    def last_data(self) -> bytes:
        return b"".join(data for _order, data in sorted(self._last.items()))

    def _add_last(self, rule: WriteRule, data: bytes) -> None:
        order = rule.text("WriteLast")
        self._last[order] = self._last.get(order, b"") + data

    def _append(self, tag: str, data: bytes) -> None:
        self._boxes[tag] = (len(self.output), len(data))
        self.output += data

    def _store(self, rule: WriteRule, atom: _Atom, data: bytes) -> None:
        """Write an atom with new data. One without any is left out."""
        saved = len(atom.data) - len(data)
        if saved > 0 and rule.has("PreservePadding") and self._session.has_option("QuickTimePad"):
            data += bytes(saved)
            self._writer.say(1, f"    ({rule.info.name} padded to original size)")
        elif saved:
            self._writer.say(1, f"    ({rule.info.name} changed size)")
        length = len(data) + 8
        if length > _LARGEST_ATOM:
            raise self._stop(f"{rule.info.name} to large to write")
        if atom.tag == "uuid":
            self.places[-1].length = length
        if length == 8:
            return
        if rule.info.sub_directory is not None:
            for place in self._movie.inner_places:
                place.position += 8 + len(self.output)
            self.places += self._movie.inner_places
        header = length.to_bytes(4) + atom.tag.encode("latin-1")
        if rule.has("WriteLast"):
            self._add_last(rule, header + data)
        else:
            self._append(atom.tag, header + data)

    def _delete_key(self, rule: WriteRule | None) -> None:
        if rule is None:
            self._deleted += 1
        else:
            self._writer.say(1, f"    - Keys:{rule.info.name}")
        self._writer.changes += 1

    def _is_plain_value(self, rule: WriteRule | None) -> bool:
        """Whether an atom goes when all tags of its group are deleted."""
        if self._name == "ItemList":
            return True
        return self._name == "UserData" and (rule is None or rule.info.sub_directory is None)

    def _run_hook(self, rule: WriteRule, data: bytes) -> None:
        hook = rule.code("WriteHook")
        if not isinstance(hook, PerlCode):
            return
        if "::Parse" in hook.name:
            tell = self._writer.error
            if "ItemLocation" in hook.name and len(data) >= 8:
                self._writer.say(1, f"{self._writer.indent}  {location_sizes(data)}")
            parse_item_box(self._session, self._items(), hook.name, data, tell)
        else:
            run_conversion(self._session, hook, data.decode("latin-1"), {})

    def _is_of_primary_item(self, tag: str) -> bool:
        """Whether a property belongs to the main image, and not only to others."""
        items = self._items()
        lowest = min(items.by_id, default=0)
        number = self._session.fields.get("PrimaryItem")
        primary = lowest if number is None else int(self._session.text("PrimaryItem"))
        main, limit = items.by_id.get(primary, Item()), NOT_INHERITED.get(tag, 0)
        return any(
            self._property in item.properties
            and (
                number == primary
                or (not limit and primary in item.refers_to)
                or (limit != 1 and number in main.refers_to)
            )
            for number, item in items.by_id.items()
        )

    def _write_value(self, rule: WriteRule, atom: _Atom) -> bytes | None:
        if not atom.header:
            return None
        old = OldAtom(
            self._writer,
            rule,
            atom.tag,
            atom.data,
            done=self._movie.done,
            languages=self._languages.get(atom.tag, {}),
            can_create=self._can_create,
            deletes_all=self._deletes_all,
            keeps_place=self._property is not None,
        )
        return old.changed(has_items=self._has_items)

    def _write_directory(self, rule: WriteRule, atom: _Atom) -> bytes | None:
        """Write what is inside an atom. Return ``None`` to keep it as it is."""
        writer, session, movie = self._writer, self._session, self._movie
        details = rule.info.sub_directory or {}
        name, start = details.get("DirName") or rule.info.name, _number(details.get("Start"))
        data, size = atom.data, atom.size
        if atom.tag == "trak":
            session.fields["MediaType"] = ""
            movie.assumes_own_data = False
        base = self._directory.base + self._position - size
        if self.trailers and rule.info.has("DontRead") and base == self.trailers[0].start:
            # the trailer is the data of this atom
            del self.trailers[0]
        data_position, header_size = 0, start
        if "Base" in details:
            local_base = session.number(details["Base"], {"$start": start}) or 0
            data_position = -local_base
            base += local_base
            header_size -= local_base if local_base <= header_size else 0
        directory = OldDirectory(
            data=data,
            start=start,
            length=size - start,
            data_position=data_position,
            base=base,
            name=name,
            name_in_table=rule.info.name,
            parent=self._name,
            tag_info=rule.info,
            permanent=rule.has("Permanent"),
            header=bytearray(data[:header_size]) if 0 < header_size < size else None,
            write_group=rule.text("WriteGroup"),
            in_place=2 if session.has_option("QuickTimePad") else 0,
        )
        if details.get("ByteOrder", "").startswith("Little"):
            session.byte_order = "II"
        group = writer.write_group
        if name == "Track":
            self._tracks += 1
            writer.write_group = f"Track{self._tracks}"
        changes = writer.changes
        if tag_table(details["TagTable"]).group(0) != "QuickTime":
            # they are only warnings, because the file can do without this part
            writer.demoted_errors = 1
        new = self._write_part(rule, directory)
        if writer.demoted_errors > 1:
            writer.changes, new = changes, None
        writer.demoted_errors = 0
        # an empty one stays if its table does not let it go
        if new == b"" and rule.is_permanent:
            writer.changes, new = changes, None
        if atom.tag == "trak":
            session.fields["MediaType"] = ""
            if movie.assumes_own_data:
                track = writer.write_group or self._name
                writer.error(f"Can't locate data reference to update offsets for {track}")
                movie.assumes_own_data = False
        writer.write_group = group
        session.byte_order = "MM"
        may_be_empty = rule.defines("Permanent") and not rule.has("Permanent")
        if start and new is not None and (new or may_be_empty):
            new = data[:start] + new
            for place in movie.inner_places:
                place.position += start
        if self._is_usual_place and writer.added.get(name) == self._name:
            del writer.added[name]
        self._found.add(atom.tag)
        return new

    def _write_part(self, rule: WriteRule, directory: OldDirectory) -> bytes | None:
        self._movie.inner_places = []
        table = tag_table((rule.info.sub_directory or {})["TagTable"])
        return self._writer.write_directory(directory, table, rule.text("WriteProc"))

    # --- offsets -----------------------------------------------------------------------

    def _note_handler(self, atom: _Atom) -> None:
        """Remember what kind of media a track has."""
        if atom.tag == "hdlr" and len(atom.data) >= 12 and self._session.path[-1] == "Media":
            self._session.fields["MediaType"] = atom.data[8:12].decode("latin-1")

    def _note_offsets(self, atom: _Atom) -> None:
        """Remember where offsets into the file are. They change with the size of the atoms."""
        start, movie = len(self.output), self._movie
        match atom.tag:
            case "mfra" | "moof":
                raise self._stop("Can't yet handle movie fragments when writing")
            case "sidx" | "saio":
                raise self._stop(f"Can't yet handle {atom.tag} box when writing")
            case "iloc":
                if not add_item_places(self._writer, movie, atom.data, start + 8, self.places):
                    self._writer.error("Error parsing iloc atom")
            case "gps ":
                info = self._directory.tag_info
                if info is not None and info.tag_id == "moov" and len(atom.data) > 8:
                    first = start + len(atom.header) + 8
                    count = int.from_bytes(atom.data[4:8])
                    count = min(count, (len(atom.data) - 8) // 8)
                    self.places += [
                        Place(PlaceKind.OFFSET, "gps ", first + index * 8, 4)
                        for index in range(count)
                    ]
            case "CTBO" | "uuid":
                self.places.append(
                    Place(PlaceKind(atom.tag), atom.tag, start, len(atom.header) + atom.size)
                )
            case "stco" | "co64":
                if movie.sample_places == _IN_THIS_FILE | _ELSEWHERE:
                    raise self._stop("Can't write files with mixed internal/external media data")
                if movie.sample_places == _ELSEWHERE:
                    return
                movie.assumes_own_data = movie.assumes_own_data or not movie.sample_places
                place = start + len(atom.header)
                self.places.append(Place(PlaceKind(atom.tag), atom.tag, place, atom.size))

    def _note_references(self, atom: _Atom) -> None:
        """Remember which files have the media data of a track."""
        movie, data = self._movie, atom.data
        if atom.tag == "dinf":
            movie.references = []
        elif self._directory.parent == "DataInfo" and len(data) >= 4:
            movie.references.append((atom.tag, int.from_bytes(data[:4])))
        elif atom.tag == "stsd" and len(data) >= 8:
            places, problem = self._sample_places(data)
            group = self._writer.write_group or self._directory.parent
            if problem:
                # other kinds of media may have no sample descriptions
                if self._session.text("MediaType") in MEDIA_NAMES:
                    raise self._stop(f"{problem} for {group}")
                places = _IN_THIS_FILE
            movie.sample_places = places
            if movie.assumes_own_data:
                if places != _IN_THIS_FILE:
                    message = f"Assumed incorrect data reference for {group} (was {places})"
                    self._writer.error(message)
                movie.assumes_own_data = False

    def _sample_places(self, data: bytes) -> tuple[int, str]:
        """Return whether samples are in this file, in others or both, and what is wrong."""
        references, position, places = self._movie.references, 8, 0
        for number in range(int.from_bytes(data[4:8])):
            size = int.from_bytes(data[position : position + 4])
            if position + _SAMPLE_ENTRY_SIZE > len(data) or position + size > len(data):
                return places, "Truncated sample table"
            index = int.from_bytes(data[position + 14 : position + 16])
            if not index:
                places |= _IN_THIS_FILE
            elif index <= len(references):
                kind, flags = references[index - 1]
                is_here = flags == 1 and kind != "rsrc"
                places |= _IN_THIS_FILE if is_here else _ELSEWHERE
            else:
                return places, f"No data reference for sample description {number}"
            position += size
        return places, ""

    # --- new atoms ---------------------------------------------------------------------

    def _add_new(self) -> None:
        """Add the tags and directories that are not there."""
        writer = self._writer
        if self._waits_for_media:
            if media := MEDIA_NAMES.get(self._session.text("MediaType"), ""):
                self._keys_group, self._keys_path = f"{media}Keys", "MOV-Movie-Track"
                self._adds_key_directories = True
            else:
                self._can_create = False
        if not writer.added.get(self._keys_group):
            # they are written already
            self._adds_key_directories = False
        is_for_keys = self._adds_key_directories or self._adds_keys
        if not self._can_create or not (self._name in writer.edited or is_for_keys):
            return
        directories = writer.directories_to_add(self._table, self._name)
        tags = sorted([*directories, *self._new])
        if is_for_keys:
            if self._path == self._keys_path:
                if "meta" not in self._found:
                    directories["meta"] = self._entry("Movie", "meta")
                    tags.append("meta")
            elif self._path == f"{self._keys_path}-Meta":
                tags = [tag for tag in ("keys", "ilst") if tag not in self._found]
                directories = {tag: self._entry("Meta", tag) for tag in tags}
            elif self._path == f"{self._keys_path}-Meta-ItemList" and (
                keys := self._movie.keys.get(self._keys_group)
            ):
                for number, rule in sorted(keys.added.items()):
                    self._new[_number_tag(number)] = rule
                    tags.append(_number_tag(number))
            else:
                tags += sorted(directories)
        for tag in tags:
            rule = directories.get(tag) or self._new[tag]
            if rule.defines("CanCreate") and not rule.has("CanCreate"):
                continue
            if rule.defines("MediaType") and (
                self._session.text("MediaType") != rule.text("MediaType")
            ):
                continue
            if rule.info.sub_directory is None:
                self._add_value(rule, tag)
            else:
                self._add_directory(rule, tag, is_for_keys=is_for_keys)

    def _entry(self, table_name: str, tag: str) -> WriteRule:
        table = tag_table(_PREFIX + table_name)
        rule = self._writer.rule_for(table, tag)
        assert rule is not None
        return rule

    def _add_value(self, rule: WriteRule, tag: str) -> None:
        writer = self._writer
        change = writer.values.find(rule)
        if change is None or change in self._movie.done:
            return
        if not change.creates or not writer.is_overwriting(change):
            return
        value = writer.values.value(change)
        if not isinstance(value, str):
            return
        # without the language
        tag = tag[:4] if rule.language else tag
        data = new_value_atom(writer, rule, tag, value, has_items=self._has_items)
        if data is None:
            return
        self._append_new(rule, tag, data)
        writer.say_value(f"+ {rule.info.group(1)}:{rule.info.name}", value)
        self._movie.done.add(change)
        writer.changes += 1

    def _append_new(self, rule: WriteRule, tag: str, data: bytes) -> None:
        atom = (len(data) + 8).to_bytes(4) + tag.encode("latin-1") + data
        if rule.has("WriteLast"):
            self._add_last(rule, atom)
            return
        if tag == "uuid":
            self.places.append(Place(PlaceKind.UUID, tag, len(self.output), len(atom)))
        self._append(tag, atom)

    def _add_directory(self, rule: WriteRule, tag: str, *, is_for_keys: bool) -> None:
        writer = self._writer
        details = rule.info.sub_directory or {}
        name = details.get("DirName") or rule.info.name
        if is_for_keys and self._path == self._keys_path and name == "Meta":
            writer.say(0, "  Creating Meta with mdta Handler and Keys")
            start = _HANDLER % b"mdta" + _EMPTY_KEYS
        elif is_for_keys and self._path == f"{self._keys_path}-Meta":
            start = bytes(8) if name == "Keys" else b""
        elif name == "Meta" and self._session.has_option("QuickTimeHandler"):
            writer.say(0, "  Creating Meta with mdir Handler")
            start = _HANDLER % b"mdir"
        elif self._is_usual_place and writer.added.get(name) == self._name:
            start = b""
        else:
            return
        directory = OldDirectory(
            data=start, name=name, parent=self._name, write_group=rule.text("WriteGroup")
        )
        data = self._write_part(rule, directory)
        if data and data != b"0":
            self._append_new(rule, tag, self._prefix(rule, _number(details.get("Start"))) + data)
        if not is_for_keys:
            # not before it is written
            writer.added.pop(name, None)

    def _prefix(self, rule: WriteRule, length: int) -> bytes:
        """Return what is in an atom before its directory: a version, or a UUID."""
        if length in {0, 4}:
            return bytes(length)
        found = _UUID_CONDITION.search(rule.info.text("Condition"))
        text = "" if found is None else found[1]
        prefix = _HEXADECIMAL.sub(lambda code: chr(int(code[1], 16)), text)
        if len(prefix) != length:
            self._writer.error("Internal UUID error")
        return prefix.encode("latin-1")

    # --- the end of a Meta directory ---------------------------------------------------

    def _edit_items(self) -> None:
        edits = edit_items(self._writer, self._movie, self._boxes, self.output, self.places)
        if edits:
            if self._movie.edits:
                self._writer.error("Multiple top-level Meta containers")
            self._movie.edits = edits

    def _finish_meta(self) -> None:
        if self._boxes.keys() <= _EMPTY_META.keys():
            if self._boxes:
                names = "+".join(sorted(_EMPTY_META[tag] for tag in self._boxes))
                self._writer.say(0, f"  Deleting {names}")
            self.output.clear()
        if self._path == f"{self._keys_path}-Meta":
            self._writer.added.pop(self._keys_group, None)
            self._movie.keys.pop(self._keys_group, None)


def _number_tag(number: int) -> str:
    """Return the tag of an atom that has the value for a key."""
    return number.to_bytes(4).decode("latin-1")


def _number(text: str | None) -> int:
    """Return a position in a table. Those of the atoms here are plain numbers."""
    return int(text) if text and text.isdigit() else 0
