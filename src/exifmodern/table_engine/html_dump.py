"""The page that ``-htmlDump`` makes: the bytes of a file, and what each of them means.

Source: ../exiftool/lib/Image/ExifTool/HtmlDump.pm. Readers call ``HtmlDump.add`` for each block
they understand; ``HtmlDump.page`` lays the blocks out in four columns (address, hexadecimal,
characters, meaning). Pointing at a block shows its tip and highlights it in all columns.
"""

from __future__ import annotations

lazy import json
lazy import sys
lazy from bisect import bisect_right, insort
lazy from collections.abc import Callable, Sequence
lazy from dataclasses import field
lazy from enum import IntFlag

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.package_resources import html_dump_path
lazy from exifmodern.table_engine.escaping import escape_html

# returns at most so many bytes from a position in the file
type ReadFile = Callable[[int, int], bytes]

SAME_TIP = "SAME"

_ROW = 16
_HALF_ROW = 8
_ADDRESS, _HEX, _CHARACTERS, _MEANING = range(4)
_ALL_COLUMNS = (_ADDRESS, _HEX, _CHARACTERS, _MEANING)
_DATA_COLUMNS = (_HEX, _CHARACTERS)
_LIMITS = {0: 1024, 1: 1024, 2: 16384}
_LARGEST_LIMIT = 256 * 1024 * 1024
_NOT_FOUND = "No EXIF or TIFF information found in image"


class DumpFlag(IntFlag):
    """How a block is shown."""

    NONE = 0
    # at the start of a line, and all in one line
    NEW_LINE = 0x01
    RED_ADDRESS = 0x02
    # underlined. Such a block only marks others, and so does one with NESTED
    MAKER_NOTES = 0x04
    SHORT = 0x08
    NESTED = 0x10
    # the next block goes on in the same line
    CONTINUED = 0x100


@dataclass(frozen=True, slots=True)
class _Block:
    size: int
    meaning: str
    tip: str
    flags: DumpFlag
    # blocks with the same number share a tip, and are highlighted together
    number: int | None
    directory: str


@dataclass(frozen=True, slots=True)
class _Mark:
    """A part of the file that is underlined, or highlighted with a block that refers to it."""

    css_class: str
    start: int
    end: int


@dataclass(slots=True)
class _Column:
    """The text of a column, and the HTML elements that are open at its end."""

    text: list[str] = field(default_factory=list)
    is_open: dict[str, str] = field(default_factory=dict)
    # closed only because an element around them had to be closed
    interrupted: dict[str, str] = field(default_factory=dict)

    def open(self, name: str, element: str) -> None:
        """Open an element in place of the one with the same name."""
        if self.is_open.get(name) == element:
            return
        self._close_down_to(name)
        self._reopen()
        self.text.append(element)
        self.is_open[name] = element

    def close(self, name: str, *, reopens: bool = True) -> None:
        if name in self.is_open or (reopens and self.interrupted):
            self._close_down_to(name)
            if reopens:
                self._reopen()

    def close_all(self) -> None:
        self.text += [_end_tag(element) for element in reversed(self.is_open.values())]
        self.is_open.clear()
        self.interrupted.clear()

    def _close_down_to(self, name: str) -> None:
        if name not in self.is_open:
            self.interrupted.pop(name, None)
            return
        while self.is_open:
            inner, element = self.is_open.popitem()
            self.text.append(_end_tag(element))
            if inner == name:
                return
            self.interrupted[inner] = element

    def _reopen(self) -> None:
        while self.interrupted:
            name, element = self.interrupted.popitem()
            self.text.append(element)
            self.is_open[name] = element


def _end_tag(element: str) -> str:
    return f"</{element[1:].partition(' ')[0]}>"


class HtmlDump:
    """Collects blocks while a file is read, then makes the page."""

    def __init__(self) -> None:
        self._blocks: dict[int, list[_Block]] = {}
        self._last_number = 0

    @property
    def end(self) -> int:
        """Where the last block ends."""
        return max(
            (start + block.size for start, blocks in self._blocks.items() for block in blocks),
            default=0,
        )

    def add(
        self,
        start: int,
        size: int,
        meaning: str,
        tip: str | None = None,
        flags: DumpFlag = DumpFlag.NONE,
        directory: str = "",
    ) -> None:
        """Add a block. A meaning in ``[]`` is for unused data.

        ``SAME_TIP`` stands for the last tip.
        """
        shown = ""
        if tip != SAME_TIP:
            shown = meaning if meaning[:1] in {"[", "("} else f"<b>{meaning}</b>"
            if tip is not None:
                shown += "<br>" + escape_html(tip).replace("\n", "<br>")
            if "<br>Size:" not in shown:
                shown += f"<br>({size} bytes)"
            self._last_number += 1
        block = _Block(size, meaning, shown, flags, self._last_number, directory)
        self._blocks.setdefault(start, []).append(block)

    def page(
        self,
        read_file: ReadFile,
        file_size: int,
        *,
        base: int = 0,
        data: bytes = b"",
        level: int = 0,
        title: str = "HtmlDump",
        error: str = "",
    ) -> tuple[str, str]:
        """Return the page, and the meaning of the last block that could not be read.

        Addresses count from ``base``, where ``data`` begins if the file was changed in memory. A
        higher level shows more of long blocks. With an error, the page has only that.
        """
        source = _Source(read_file, file_size, base, data)
        layout = _Layout(source, _LIMITS.get(level, _LARGEST_LIMIT))
        if not error:
            layout.add_blocks(self._blocks)
        text = _page_text(layout, escape_html(title), error)
        return text, layout.unread.translate({40: None, 41: None})


@dataclass(frozen=True, slots=True)
class _Source:
    read_file: ReadFile
    file_size: int
    base: int
    data: bytes

    def reader_for(self, start: int, size: int) -> ReadFile:
        """Return what reads the parts of a block: from the data if they have all of it."""
        offset = start - self.base
        return self._read_data if 0 <= offset <= len(self.data) - size else self._read_file

    def _read_data(self, start: int, size: int) -> bytes:
        return self.data[start - self.base : start - self.base + size]

    def _read_file(self, start: int, size: int) -> bytes:
        return self.read_file(start, size) if start >= 0 else b""


@dataclass(frozen=True, slots=True)
class _Loaded:
    """The bytes of a block, or its first and last ones if it is long."""

    content: bytes
    # what the block has, and where it should end
    size: int
    end: int
    is_complete: bool


class _Layout:
    """Puts blocks into the four columns."""

    def __init__(self, source: _Source, limit: int) -> None:
        self.columns = tuple(_Column() for _ in _ALL_COLUMNS)
        self.tips: dict[int, str] = {}
        self.marked: list[str] = []
        self.unread = ""
        self._source = source
        self._limit = limit
        self._marks: list[_Mark] = []
        # where marks start and end, sorted
        self._borders: list[int] = []
        self._first_mark = self._last_mark = 0
        self._names: dict[int, int] = {}
        self._name_count = 0
        self._is_other_color = False
        self._goes_on = False
        self._has_meaning_in_line = False

    def add_blocks(self, blocks: dict[int, list[_Block]]) -> None:
        """Lay out all blocks in the order of the file, and the unused bytes between them."""
        starts = sorted(blocks)
        position, index = 0, 0
        # whether the last thing shown was unused, up to the next block or to the end of a mark
        was_unused: bool | None = None
        while index <= len(starts):
            if index < len(starts):
                start, current = starts[index], blocks[starts[index]]
            elif self._last_mark and position < self._last_mark and was_unused is None:
                start, current = self._last_mark, []
            else:
                break
            start = min(start, self._source.file_size)
            size = start - position
            if size > 0 and not was_unused:
                end = self._mark_end(position, size) if was_unused is None else None
                was_unused = end is None
                if end is not None:
                    size = end - position
                start = position
                meaning = f"[unused {size} bytes]" if size > 1 else "[pad byte]"
                flags = DumpFlag.CONTINUED | DumpFlag.SHORT
                current = [_Block(size, meaning, "", flags, None, "")]
            else:
                was_unused = None
                index += 1
            following = starts[index] if index < len(starts) else None
            next_flags = blocks[following][0].flags if following is not None else DumpFlag.NONE
            for block in current:
                if block.size > 0:
                    after = following if block is current[-1] else None
                    position = self._add_block(block, start, position, after, next_flags)
        for column in self.columns:
            column.close_all()

    def _mark_end(self, position: int, size: int) -> int | None:
        """Return the first end of a mark within some unused bytes."""
        if not self._last_mark:
            return None
        ends = [mark.end + self._source.base for mark in self._marks]
        return min((end for end in ends if position < end < position + size), default=None)

    def _add_block(
        self, block: _Block, start: int, position: int, following: int | None, next_flags: DumpFlag
    ) -> int:
        """Lay out a block, and return how far the file is shown."""
        number = self._name_number(block)
        name, flags = f"t{number}", block.flags
        offset = start - self._source.base
        if flags & (DumpFlag.MAKER_NOTES | DumpFlag.NESTED):
            self._add_mark(name, block, offset)
            return position
        loaded = self._load(start, block.size)
        tip = block.tip
        if not loaded.is_complete:
            self.unread = block.meaning
            tip += f"<br>Error: Only {loaded.size} bytes available!" if tip else ""
        if tip:
            self.tips[number] = tip
        if not loaded.content:
            return position
        is_next = following is not None and (
            loaded.end == following or position <= loaded.end < following
        )
        if is_next and not (flags | next_flags) & DumpFlag.NEW_LINE:
            flags |= DumpFlag.CONTINUED
        shown_to = position - self._source.base
        self._add_rows(block, name, flags, loaded, offset, shown_to)
        return max(position, loaded.end)

    def _name_number(self, block: _Block) -> int:
        if block.number is not None and block.number in self._names:
            return self._names[block.number]
        number = self._name_count
        self._name_count += 1
        if block.number is not None:
            self._names[block.number] = number
        return number

    def _add_mark(self, name: str, block: _Block, start: int) -> None:
        css_class = f"{name} M" if block.flags & DumpFlag.MAKER_NOTES else name
        if block.directory:
            css_class += f" {block.directory}"
        mark = _Mark(css_class, start, start + block.size)
        self._marks.append(mark)
        insort(self._borders, mark.start)
        insort(self._borders, mark.end)
        # zero is as good as not set, as in ExifTool
        if not (self._first_mark and self._first_mark < mark.start):
            self._first_mark = mark.start
        if not (self._last_mark and self._last_mark > mark.end):
            self._last_mark = mark.end
        self.marked.append(name)

    def _load(self, start: int, size: int) -> _Loaded:
        """Read a block. If the file is too short for it, what there is of it."""
        end, content, is_complete = start + size, b"", True
        for _ in range(2):
            end = start + size
            part = self._limit // 2 + _ROW if size > self._limit + 2 * _ROW else size
            read = self._source.reader_for(start, size)
            content = read(start, part)
            if len(content) != part:
                return _Loaded(content, len(content), end, is_complete=False)
            if part == size:
                break
            tail = read(end - part, part)
            if len(tail) == part:
                content += tail
                break
            size, is_complete = self._source.file_size - start, False
        return _Loaded(content, size, end, is_complete)

    def _add_rows(
        self, block: _Block, name: str, flags: DumpFlag, loaded: _Loaded, start: int, shown_to: int
    ) -> None:
        """Source: HtmlDump.pm, sub DumpTable."""
        address, digits, characters, meanings = self.columns
        is_repeated = bool(shown_to) and start < shown_to
        color = self._color(block.meaning, is_repeated)
        anchor = _anchor(name, color, block.directory)
        meaning = f"{anchor}{block.meaning}</a>" if block.meaning else ""
        end, position = start + loaded.size, start
        # how many bytes of a long block are not in its content
        missing = 0
        if self._goes_on:
            column = start % _ROW
            digits.text.append("  " if column == _HALF_ROW else " ")
        else:
            if is_repeated or flags & DumpFlag.RED_ADDRESS:
                address.open("fgd", "<span class=V>")
            else:
                address.close("fgd")
            meanings.close("fgd")
            address.text.append(_address(start))
            column = 0 if flags & DumpFlag.NEW_LINE else start % _ROW
            if column:
                for data_column in _DATA_COLUMNS:
                    self.columns[data_column].close("bkg")
                digits.text.append(" " * (3 * column + (column >= _HALF_ROW)))
                characters.text.append(" " * column)
        in_one_line = bool(flags & DumpFlag.NEW_LINE)
        while True:
            run_end = min(end, self._run_end(position))
            if is_repeated:
                # lines that were left out may have had this place. Then it is after the next byte
                run_end = min(run_end, max(shown_to, position + 1))
            # a block in one line that goes on in a line of others ends where it would if it did not
            row = _ROW if column < _ROW else loaded.size
            run_end = min(run_end, position + row - column)
            marks = self._marks_at(position)
            for data_column in _DATA_COLUMNS:
                _show_marks(self.columns[data_column], marks)
                self.columns[data_column].open("a", anchor)
            offset = position - start - missing
            content = loaded.content[offset : offset + run_end - position]
            # a long block in one line is not shortened. ExifTool prints zeros for the rest
            shown = content.ljust(run_end - position, b"\0")
            digits.text.append(_hex_text(shown, column))
            characters.text.append(_character_text(content))
            column += run_end - position
            position = run_end
            going_on = [mark for mark in marks if mark.end != position]
            if len(going_on) != len(marks):
                for data_column in _DATA_COLUMNS:
                    if position >= end:
                        self.columns[data_column].close("bkg", reopens=False)
                    else:
                        _show_marks(self.columns[data_column], going_on)
            if is_repeated and position >= shown_to:
                is_repeated = False
                color = chr(ord(color) + 1)
                if not block.directory:
                    anchor = _anchor(name, color, "")
                address.close("fgd")
            if position >= end:
                for data_column in _DATA_COLUMNS:
                    self.columns[data_column].close("a")
                break
            if column < _ROW:
                digits.text.append("  " if column == _HALF_ROW else " ")
                continue
            if in_one_line and column < loaded.size:
                digits.text.append(" ")
                continue
            if not self._has_meaning_in_line:
                meanings.text.append(meaning)
                meaning = ""
            self._end_line()
            self._has_meaning_in_line = False
            skipped = self._skipped(position - start, end - position, flags)
            if skipped:
                self._add_note(skipped // _ROW)
                position += skipped
                missing += loaded.size - len(loaded.content)
            address.text.append(_address(position))
            column = 0
        if meaning:
            meanings.text.append(f" {meaning}" if self._has_meaning_in_line else meaning)
        self._goes_on = bool(flags & DumpFlag.CONTINUED) and column < _ROW
        if self._goes_on:
            self._has_meaning_in_line |= bool(meaning)
        else:
            self._end_line()
            self._has_meaning_in_line = False

    def _color(self, meaning: str, is_repeated: bool) -> str:
        """Return a style of the page. Blocks have two colors in turn, and two if repeated."""
        if meaning.startswith("["):
            return "U"
        color = "X" if self._is_other_color else "V"
        self._is_other_color = not self._is_other_color
        return color if is_repeated else chr(ord(color) + 1)

    def _run_end(self, position: int) -> int:
        """Return where marks start or end next."""
        index = bisect_right(self._borders, position)
        return self._borders[index] if index < len(self._borders) else sys.maxsize

    def _marks_at(self, position: int) -> Sequence[_Mark]:
        if not self._first_mark <= position < self._last_mark:
            return ()
        return [mark for mark in self._marks if mark.start <= position < mark.end]

    def _end_line(self) -> None:
        for column in self.columns:
            column.text.append("\n")

    def _skipped(self, shown: int, left: int, flags: DumpFlag) -> int:
        """Return how many bytes to leave out here, in whole lines."""
        most = self._limit // (8 if flags & DumpFlag.SHORT else 2) - _ROW
        if shown <= most or left <= most:
            return 0
        size = (left - most) & ~(_ROW - 1)
        return size if size > _ROW else 0

    def _add_note(self, lines: int) -> None:
        address, digits, characters, meanings = self.columns
        for data_column in _DATA_COLUMNS:
            self.columns[data_column].close("bkg")
        note = f"[snip {lines} lines]"
        note = " " * int(24 - len(note) / 2) + note
        address.text.append("  ...\n")
        digits.text.append(f"{note:<48}\n")
        characters.text.append("     [snip]     \n")
        meanings.text.append("\n")


def _show_marks(column: _Column, marks: Sequence[_Mark]) -> None:
    if marks:
        column.open("bkg", f"<span class='{' '.join(mark.css_class for mark in marks)}'>")
    else:
        column.close("bkg")


def _anchor(name: str, color: str, directory: str) -> str:
    css_class = f"'{color} {directory}'" if directory else color
    return f"<a name={name} class={css_class}>"


def _address(position: int) -> str:
    return f"-{-position:04x}" if position < 0 else f"{position:04x}".rjust(5)


def _hex_text(content: bytes, column: int) -> str:
    """Return bytes in hexadecimal, with a wider gap in the middle of a line."""
    split = _HALF_ROW - column
    if 0 < split < len(content):
        return f"{content[:split].hex(' ')}  {content[split:].hex(' ')}"
    return content.hex(" ")


def _character_text(content: bytes) -> str:
    text = "".join(chr(byte) if 0x20 <= byte < 0x7F else "." for byte in content)
    return text.replace("&", "&amp;").replace(">", "&gt;").replace("<", "&lt;")


def _page_text(layout: _Layout, title: str, error: str) -> str:
    parts: dict[str, str] = json.loads(html_dump_path().read_bytes())
    texts = ["".join(column.text) for column in layout.columns]
    if not texts[_ADDRESS]:
        message = error or _NOT_FOUND
        return f"{parts['start']}{title}{title}</title></head><body>\n{message}\n</body></html>\n"
    column = parts["column"]
    return "".join(
        [
            parts["start"],
            title,
            parts["head"],
            *(f'mspan[{number}] = "{name}";\n' for number, name in enumerate(layout.marked)),
            parts["body"],
            texts[_ADDRESS],
            f'</pre></td><td valign="top">{column}{texts[_HEX]}',
            f'</pre></td><td class=c2 valign="top">{column}{texts[_CHARACTERS]}',
            f'</pre></td><td valign="top">{column}{texts[_MEANING]}',
            "</pre></td></tr></table>\n<div id=tb class=tb> </div>\n",
            *(
                f"<div id=p{number} class=tt>{layout.tips[number]}</div>\n"
                for number in sorted(layout.tips)
            ),
            "</body></html>\n",
        ]
    )
