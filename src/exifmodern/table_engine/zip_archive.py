"""Find and unpack the files in a ZIP archive.

This follows the Perl module Archive::Zip, which ExifTool uses, also where that is peculiar: what
it takes for damaged, what it reads nevertheless, and what it tells about a file after its content
was read. Python's zipfile is stricter in some places, and more generous in others.

Source: the Perl modules Archive::Zip::Archive, Member and ZipFileMember.
"""

from __future__ import annotations

lazy import re
lazy import struct
lazy import zlib
lazy from enum import IntEnum

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.table_engine.values import FileData, Stream

STORED, DEFLATED = 0, 8
_ENCRYPTED, _HAS_DESCRIPTOR, _UTF8_NAME = 0x01, 0x08, 0x800
_LOCAL_HEADER, _CENTRAL_HEADER, _END = b"PK\3\4", b"PK\1\2", b"PK\5\6"
_DESCRIPTOR, _LARGE_END, _LARGE_LOCATOR = b"PK\7\x08", b"PK\6\6", b"PK\6\7"
_SIGNATURES = frozenset(
    {_LOCAL_HEADER, _CENTRAL_HEADER, _END, _DESCRIPTOR, _LARGE_END, _LARGE_LOCATOR}
)
_SIGNATURE_SIZE = 4
# the end of the archive with its comment has to be in this part of the file
_SEARCHED = 0x8000
_LOCAL = struct.Struct("<3H4I2H")
_CENTRAL = struct.Struct("<2B3H4I5H2I")
_END_FIELDS = struct.Struct("<4H2IH")
_LOCATOR_FIELDS = struct.Struct("<IQI")
_LARGE_END_FIELDS = struct.Struct("<Q2H2I4Q")
# a value that does not fit is in the extra field
_LARGE, _LARGE_DISK = 0xFFFFFFFF, 0xFFFF
_LARGE_FIELD = 1
_LARGEST_CONTENT = 1 << 30


class Problem(IntEnum):
    """Why an archive or a file in it cannot be read, with the numbers of Archive::Zip."""

    OTHER = 2
    BAD_FORMAT = 3
    CANNOT_READ = 4


class ZipError(Exception):
    def __init__(self, problem: Problem) -> None:
        super().__init__(problem)
        self.problem = problem


@dataclass(slots=True)
class Member:
    """A file in an archive, with what the archive says about it."""

    version: int
    flags: int
    method: int
    date: int
    crc: int
    packed_size: int
    size: int
    # with a character for each byte, unless the archive says that it is UTF-8
    name: str
    comment: bytes
    position: int
    central_crc: int
    is_directory: bool = False

    def _forget_descriptor(self) -> None:
        self.flags &= ~_HAS_DESCRIPTOR

    def expect_no_data(self) -> None:
        """An empty file that is not compressed has no sizes after its content."""
        if not self.size:
            self._forget_descriptor()


class _Reader(Stream):
    __slots__ = ()

    def exactly(self, size: int) -> bytes:
        data = self.read(size)
        if len(data) < size:
            raise ZipError(Problem.CANNOT_READ)
        return data

    def go_to(self, position: int) -> None:
        if position < 0:
            raise ZipError(Problem.CANNOT_READ)
        self.position = position


class Archive:
    """The files in an archive, by the list at its end. Source: sub readFromFileHandle."""

    def __init__(self, file: FileData) -> None:
        """Read the list. Raises ``ZipError`` if it is damaged."""
        self._stream = _Reader(file)
        self.comment = b""
        self.members: list[Member] = []
        self._is_large = False
        end, size, start = self._read_end(self._find_end(file))
        self._stream.go_to(end - size)
        # how much there is in front of the archive
        self._shift = end - size - start
        last = _LARGE_END if self._is_large else _END
        while (signature := self._stream.exactly(_SIGNATURE_SIZE)) != last:
            if signature not in _SIGNATURES:
                raise ZipError(Problem.BAD_FORMAT)
            self.members.append(self._read_member())

    def named(self, name: str) -> Member | None:
        """Source: sub memberNamed."""
        return next((member for member in self.members if member.name == name), None)

    def matching(self, pattern: str) -> list[Member]:
        """Source: sub membersMatching."""
        return [member for member in self.members if re.search(pattern, member.name)]

    # --- the list of files --------------------------------------------------------------

    @staticmethod
    def _find_end(file: FileData) -> int:
        """Source: sub _findEndOfCentralDirectory."""
        size = len(file)
        if size < _SIGNATURE_SIZE + _END_FIELDS.size:
            raise ZipError(Problem.BAD_FORMAT)
        start = max(0, size - _SEARCHED)
        found = file[start:size].rfind(_END)
        if found < 0:
            raise ZipError(Problem.BAD_FORMAT)
        return start + found

    def _read_end(self, position: int) -> tuple[int, int, int]:
        """Return where the list ends, its size, and where it should start.

        Source: sub _readEndOfCentralDirectory.
        """
        large = self._read_large_end(position)
        self._stream.go_to(position + _SIGNATURE_SIZE)
        *fields, comment_size = _END_FIELDS.unpack(self._stream.exactly(_END_FIELDS.size))
        if large is None and (_LARGE_DISK in fields[:4] or _LARGE in fields[4:]):
            raise ZipError(Problem.BAD_FORMAT)
        self.comment = self._stream.exactly(comment_size)
        return (position, fields[4], fields[5]) if large is None else large

    def _read_large_end(self, position: int) -> tuple[int, int, int] | None:
        """Read the end of an archive in ZIP64 format, if it is one."""
        stream, locator = self._stream, position - _SIGNATURE_SIZE - _LOCATOR_FIELDS.size
        if locator < 0:
            return None
        stream.go_to(locator)
        if stream.exactly(_SIGNATURE_SIZE) != _LARGE_LOCATOR:
            return None
        _disk, end, _disks = _LOCATOR_FIELDS.unpack(stream.exactly(_LOCATOR_FIELDS.size))
        if end > locator - _LARGE_END_FIELDS.size - _SIGNATURE_SIZE:
            return None
        stream.go_to(end)
        if stream.exactly(_SIGNATURE_SIZE) != _LARGE_END:
            return None
        fields = _LARGE_END_FIELDS.unpack(stream.exactly(_LARGE_END_FIELDS.size))
        # the size does not count itself and the signature
        if end + 12 + fields[0] != locator:
            return None
        self._is_large = True
        return end, fields[7], fields[8]

    def _read_member(self) -> Member:
        """Source: sub _readCentralDirectoryFileHeader."""
        stream = self._stream
        fields = _CENTRAL.unpack(stream.exactly(_CENTRAL.size))
        version, flags, method, date, crc, packed_size, size = fields[2:9]
        name_size, extra_size, comment_size, disk, *_attributes, position = fields[9:]
        name = stream.read(name_size)
        extra = stream.exactly(extra_size)
        if self._is_large:
            values = _large_values(extra, [size, packed_size, position, disk])[0]
            size, packed_size, position = values[:3]
        comment = stream.exactly(comment_size)
        if method == STORED:
            size = packed_size
        member = Member(
            *(version, flags, method, date, crc, packed_size, size),
            *(name.decode("latin-1"), comment, position, crc),
        )
        if method == STORED:
            member.expect_no_data()
        if member.name.endswith("/") and not size:
            self._become_directory(member)
        if member.flags & _UTF8_NAME:
            member.name = member.name.encode("latin-1").decode("utf-8", "replace")
        return member

    def _become_directory(self, member: Member) -> None:
        """Take what is said about a folder from its place in the archive.

        An archive with a damaged one is not read at all. Source: sub _become.
        """
        here = self._stream.position
        try:
            self._read_local_header(member)
        except ZipError as error:
            raise ZipError(Problem.OTHER) from error
        member.is_directory = True
        self._stream.position = here

    def _read_local_header(self, member: Member) -> None:
        """Source: sub _readLocalFileHeader."""
        stream = self._stream
        self._go_to_local_header(member)
        fields = _LOCAL.unpack(stream.exactly(_LOCAL.size))
        member.version, member.flags, member.method, member.date = fields[:4]
        crc, packed_size, size, name_size, extra_size = fields[4:]
        if name_size:
            name = stream.exactly(name_size).decode("latin-1")
            member.name = re.sub(r"[\\/]+", "/", name)
        is_large, extra = False, stream.exactly(extra_size)
        if extra and self._is_large:
            values, is_large = _large_values(extra, [size, packed_size])
            size = values[0]
        if member.flags & _HAS_DESCRIPTOR:
            stream.position += member.packed_size
            self._read_descriptor(member, is_large=is_large)
        elif member.crc != crc or member.size != size:
            raise ZipError(Problem.BAD_FORMAT)

    # --- the content of a file ----------------------------------------------------------

    def contents(self, member: Member) -> bytes:
        """Return what is in a file. Raises ``ZipError`` if that cannot be read.

        A damaged file is read as far as possible, and its checksum does not matter. Source: subs
        contents, rewindData and readChunk.
        """
        if member.is_directory:
            return b""
        member.expect_no_data()
        is_stored = member.method == STORED
        if is_stored:
            member.crc = 0
        elif member.method != DEFLATED:
            raise ZipError(Problem.OTHER)
        size = member.size if is_stored else member.packed_size
        self._go_to_content(member)
        data = self._stream.read(size)
        is_complete = len(data) == size
        if member.flags & _ENCRYPTED:
            # without a password, ExifTool gets nothing
            data = b""
        if is_stored:
            member.crc = zlib.crc32(data)
        else:
            inflater = zlib.decompressobj(-zlib.MAX_WBITS)
            try:
                data = inflater.decompress(data, _LARGEST_CONTENT) if data else b""
            except zlib.error as error:
                raise ZipError(Problem.OTHER) from error
            if inflater.eof:
                return data
        if not is_complete:
            raise ZipError(Problem.CANNOT_READ)
        return data if member.size else b""

    def _go_to_content(self, member: Member) -> None:
        """Source: sub _skipLocalFileHeader."""
        stream = self._stream
        self._go_to_local_header(member)
        fields = _LOCAL.unpack(stream.exactly(_LOCAL.size))
        flags, name_size, extra_size = fields[1], *fields[7:]
        stream.position += name_size
        is_large, extra = False, stream.exactly(extra_size)
        if extra and self._is_large:
            is_large = _large_values(extra, [0, 0])[1]
        start = stream.position
        if flags & _HAS_DESCRIPTOR:
            stream.position += member.packed_size
            old_size = member.size
            self._read_descriptor(member, is_large=is_large)
            if member.flags & _ENCRYPTED and old_size > member.size:
                # that of the header for encrypted data
                old_size -= 12
            if member.central_crc != member.crc or old_size != member.size:
                raise ZipError(Problem.BAD_FORMAT)
            if member.method == STORED:
                member.crc = 0
        stream.position = start

    def _go_to_local_header(self, member: Member) -> None:
        """Go to what comes after the signature. Source: sub _seekToLocalHeader."""
        stream = self._stream
        stream.go_to(member.position)
        if stream.exactly(_SIGNATURE_SIZE) == _LOCAL_HEADER:
            return
        if not self._shift:
            raise ZipError(Problem.BAD_FORMAT)
        # positions may count from the start of the archive in the file
        stream.go_to(member.position + self._shift)
        if stream.exactly(_SIGNATURE_SIZE) != _LOCAL_HEADER:
            raise ZipError(Problem.BAD_FORMAT)

    def _read_descriptor(self, member: Member, *, is_large: bool) -> None:
        """Read the sizes that come after the content of a file. Source: sub _readDataDescriptor."""
        stream = self._stream
        first, size = stream.exactly(4), 8 if is_large else 4
        if first == _DESCRIPTOR and int.from_bytes(first, "little") != member.crc:
            first = stream.exactly(4)
        member.crc = int.from_bytes(first, "little")
        packed_size, whole_size = (
            int.from_bytes(stream.exactly(size), "little") for _number in range(2)
        )
        member.packed_size = packed_size
        member.size = whole_size or member.size


def _large_values(extra: bytes, values: list[int]) -> tuple[list[int], bool]:
    """Replace values that did not fit into their place by those from the extra field.

    They are the size, the compressed size, the position and the disk of a file. Return as well
    whether there are any. Source: sub _extractZip64ExtraField.
    """
    data: bytes | None = None
    while len(extra) >= 4:
        kind, size = struct.unpack_from("<2H", extra)
        if len(extra) < 4 + size:
            raise ZipError(Problem.BAD_FORMAT)
        if kind == _LARGE_FIELD:
            data = extra[4 : 4 + size]
        extra = extra[4 + size :]
    if extra:
        raise ZipError(Problem.BAD_FORMAT)
    if data is None:
        return values, False
    # some programs write all values, and do not say so in the header
    all_large = [_LARGE, _LARGE, _LARGE, _LARGE_DISK]
    found = {16: 2, 24: 3, 28: 4}.get(len(data), 0)
    shown = all_large[:found] if found and (found > 2 or len(values) == 2) else values
    wanted = [index for index, value in enumerate(shown) if value == all_large[index]]
    sizes = [4 if index == 3 else 8 for index in wanted]
    if sum(sizes) != len(data):
        raise ZipError(Problem.BAD_FORMAT)
    values, position = values + [0] * (len(shown) - len(values)), 0
    for index, size in zip(wanted, sizes, strict=True):
        values[index] = int.from_bytes(data[position : position + size], "little")
        position += size
    return values, True
