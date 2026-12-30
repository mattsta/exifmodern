"""Tell what is in a file while it is read, as ExifTool's option -v does.

A session has a ``VerboseOutput`` only if someone wants it, so all that readers do otherwise is
to look whether there is one. They tell it what they found: the data, and where they are in the
file. What of that is printed, and how, depends on the level and is decided here. So something
that needs the same, like the dump of option -htmlDump, can take the place of this class.

Source: ../exiftool/lib/Image/ExifTool.pm, subs VPrint, VerboseDir, VerboseDump and Printable,
and Writer.pl, subs VerboseInfo and HexDump.
"""

from __future__ import annotations

lazy import re
lazy from collections.abc import Iterator
lazy from contextlib import contextmanager

lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ArrayReferenceValue,
    ScalarReferenceValue,
    VmValue,
)
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.tables import TagInfo, TagTable, is_first_time
lazy from exifmodern.table_engine.values import ByteOrder, FileData

_WIDTH = 16
_LINE_LENGTH = 90
_MIN_VALUE_LENGTH = 20
_LONG_VALUE = 2048
_SNIP = "[snip]"
_MAX_ADDRESS = 0xFFFFFFFFFFFFFFFF
_FIRST_INDENT = "  "
_NESTED = "| "
_DOTS = str.maketrans({code: "." for code in (*range(1, 0x20), *range(0x7F, 0x100))} | {0: None})
_DOTS_IN_DUMP = bytes(code if 0x20 <= code < 0x7F else ord(".") for code in range(0x100))
_HIDDEN_CHARACTER_RE = re.compile(r"[\0-\x1f\x7f-\xff]")


class VerboseOutput:
    """What a reader does, as text. Text is a Perl byte string, like all values of a session."""

    __slots__ = ("_origin", "_parts", "indent", "level")

    def __init__(self, level: int) -> None:
        self.level = level
        self.indent = _FIRST_INDENT
        self._parts: list[str] = []
        # where the file starts that is read, if it is inside another one
        self._origin = 0

    @property
    def text(self) -> str:
        return "".join(map(_as_printed, self._parts))

    def append(self, other: VerboseOutput) -> None:
        """Add what was told to another one before."""
        self._parts += other._parts

    @property
    def length(self) -> int:
        return len(self._parts)

    def shorten(self, length: int) -> None:
        """Take back what was told since there were so many lines."""
        del self._parts[length:]

    @contextmanager
    def counting_from(self, origin: int) -> Iterator[None]:
        """Show positions in data that start at ``origin``."""
        outer, self._origin = self._origin, origin
        try:
            yield
        finally:
            self._origin = outer

    def enter(self) -> None:
        """Indent what follows, as it is inside a directory."""
        self.indent += _NESTED

    def leave(self) -> None:
        self.indent = self.indent[: -len(_NESTED)]

    @property
    def is_nested(self) -> bool:
        return self.indent != _FIRST_INDENT

    @property
    def outer_indent(self) -> str:
        """The indentation of a line about the directory that is being read."""
        return self.indent[: -len(_NESTED)]

    def say(self, text: str, above: int = 0) -> None:
        """Print a line, if the level is above another one. Source: sub VPrint."""
        if self.level > above:
            self._parts.append(f"{text}\n")

    def begin(self, text: str) -> None:
        """Print the start of a line that something else goes on with."""
        self._parts.append(text)

    def note(self, text: str, above: int = 0) -> None:
        """Print a line among the tags of a directory."""
        self.say(self.indent + text, above)

    def adding(self, table: TagTable, tag_id: str) -> None:
        """Tell that a table gets a new tag, which happens once."""
        if is_first_time(table, tag_id):
            self.note(f"[adding {tag_id}]")

    def directory(
        self,
        name: str,
        entries: int | None = None,
        size: float | str = 0,
        order: ByteOrder | None = None,
    ) -> None:
        """Print the start of a directory. Some sizes have a remark. Source: sub VerboseDir."""
        line = f"{self.outer_indent}+ [{name} directory"
        if entries or (entries is not None and not size):
            line += f" with {entries} entries"
        if size:
            line += f", {size} bytes"
        if order is not None and self.level > 2:
            line += ", Little-endian" if order == "II" else ", Big-endian"
        self.say(f"{line}]")

    def value(self, name: str, value: VmValue) -> None:
        """Print a tag that belongs to no table of a format, and so has no more to tell."""
        line = f"{self.indent}{name}"
        if value is not None:
            line += f" = {self.printable(value, _LINE_LENGTH - len(line))}"
        self.say(line)

    def tag(
        self,
        tag_id: str,
        info: TagInfo | None,
        value: VmValue = None,
        *,
        table: TagTable | None = None,
        data: bytes | None = None,
        start: int = 0,
        size: int | None = None,
        position: int = 0,
        index: int | str | None = None,
        format_name: str = "",
        count: int = 0,
        extra: str = "",
        name: str = "",
    ) -> None:
        """Print a tag, and from level 2 on where it came from. Source: sub VerboseInfo.

        ``data[start:start + size]`` is its value, and ``position`` is where ``data`` starts in
        the file. ``index`` is the number of its entry in the directory. ``name`` is for a tag
        without ``info``.
        """
        hex_id = f"0x{int(tag_id):04x}" if tag_id.isdecimal() else ""
        if info is not None:
            name = info.name
        elif name:
            hex_id = ""
        else:
            prefix = table.text("TAG_PREFIX") if table is not None else ""
            name = f"{prefix or 'Unknown'}_{hex_id or tag_id}" if prefix or hex_id else tag_id
        if size is None and data is not None:
            size = len(data)
        line = indent = self.indent
        if index is not None:
            line += f"{index}) ".ljust(4)
            indent += "    "
        line += name
        if info is not None and info.sub_directory is not None:
            line += " (SubDirectory) -->"
        elif value is not None:
            line += f" = {self.printable(value, _LINE_LENGTH - len(line))}"
        elif data is not None:
            text = data[start : start + (size or 0)].decode("latin-1")
            line += f" = {self.printable(text, _LINE_LENGTH - len(line))}"
        self._parts.append(f"{line}\n")
        if self.level < 2:
            return
        if extra or format_name or size is not None or "/" in tag_id:
            shown_id = hex_id or f"'{_HIDDEN_CHARACTER_RE.sub(_escaped, tag_id)}'"
            line = f"{indent}- Tag {shown_id}{extra}"
            if format_name or size is not None:
                parts = [f"{size} bytes"] if size is not None else []
                if format_name:
                    parts.append(f"{format_name}[{count}]" if count else format_name)
                line += f" ({', '.join(parts)})"
            self._parts.append(line + (":\n" if self.level > 2 and data is not None else "\n"))
        if self.level > 2 and data is not None and not (info and info.has("ReadFromRAF")):
            limit = {3: 96, 4: 2048}.get(self.level)
            self._hex_dump(data, start, size, start + position, limit, indent)

    def dump(
        self,
        data: bytes,
        start: int = 0,
        size: int | None = None,
        *,
        position: int = 0,
        limits: tuple[int | None, int | None] = (96, 2048),
        width: int = _WIDTH,
        prefix: str = "",
    ) -> None:
        """Print data from level 3 on. ``limits`` are the sizes to print at levels 3 and 4.

        ``position`` is where ``data`` starts in the file. Source: sub VerboseDump.
        """
        if self.level > 2:
            limit = limits[self.level - 3] if self.level < 5 else None
            indent = self.indent + prefix
            self._hex_dump(data, start, size, start + position, limit, indent, width)

    def trailer(self, name: str, file: FileData, start: int, size: int) -> None:
        """Print where data after the end of an image are. Source: sub DumpTrailer."""
        if start < 0:
            return
        indent = self.indent
        self.say(f"{indent}{name} trailer ({size} bytes at offset 0x{start:04x}):")
        if self.level < 3:
            return
        shown = min(size, {3: 96, 4: 512}.get(self.level, size))
        if len(file[start : start + shown]) < shown:
            return
        if size <= 2 * shown:
            self._hex_dump(file[start : start + size], 0, None, start, None, indent)
            return
        self._hex_dump(file[start : start + shown], 0, None, start, None, indent)
        self.say(f"{indent}    [snip {size - 2 * shown} bytes]")
        end = start + size
        self._hex_dump(file[end - shown : end], 0, None, end - shown, None, indent)

    def printable(self, value: VmValue, limit: int | None = None) -> str:
        """Return a value as one short line. Source: sub Printable."""
        if value is None:
            return "(undef)"
        if isinstance(value, ScalarReferenceValue):
            return f"(Binary data {len(perl_string(value.value))} bytes)"
        if isinstance(value, (list, ArrayReferenceValue)):
            # Perl shows the address of binary data and of lists here, which tells nobody anything
            texts = (
                self.printable(item)
                if isinstance(item, (ScalarReferenceValue, ArrayReferenceValue))
                else perl_string(item)
                for item in (value if isinstance(value, list) else value.values)
            )
            value = f"[{','.join(texts)}]"
        text = perl_string(value).translate(_DOTS)
        if self.level > 4 or (limit == 0 and self.level < 4):
            return text
        if self.level == 4:
            limit = _LONG_VALUE
        else:
            limit = 60 if limit is None else max(limit, _MIN_VALUE_LENGTH)
        return text if len(text) <= limit else text[: limit - len(_SNIP)] + _SNIP

    def _hex_dump(
        self,
        data: bytes,
        start: int,
        size: int | None,
        address: int,
        limit: int | None,
        indent: str,
        width: int = _WIDTH,
    ) -> None:
        """Source: sub HexDump."""
        address += self._origin
        available, left = len(data) - start, 0
        size = available if size is None else size
        if limit is not None and size > limit:
            # one line less, for the one that tells how much is missing
            shown = (limit - 1) // width * width
            size, left = shown, size - shown
        if size > available:
            self._parts.append(
                f"{indent}    Warning: Attempted dump outside data\n"
                f"{indent}    ({size} bytes specified, but only {available} available)\n"
            )
            size = available
        for offset in range(0, size, width):
            row = data[start + offset : start + min(offset + width, size)]
            text = row.translate(_DOTS_IN_DUMP).decode("ascii")
            shown_address = f"{(address + offset) & _MAX_ADDRESS:04x}"
            self._parts.append(f"{indent}{shown_address:>8}: {row.hex(' '):<{3 * width}}[{text}]\n")
        if left:
            self._parts.append(f"{indent}    [snip {left} bytes]\n")


def _as_printed(text: str) -> str:
    """Return text as Perl prints it: in UTF-8, if a character does not fit into a byte."""
    if text.isascii() or max(text) <= "\xff":
        return text
    return text.encode("utf-8", "surrogatepass").decode("latin-1")


def _escaped(match: re.Match[str]) -> str:
    return f"\\x{ord(match[0]):02x}"
