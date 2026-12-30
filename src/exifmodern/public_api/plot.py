"""Draw the values of tags as lines, points or bars in an SVG image, for ``-plot``.

Source: ../exiftool/lib/Image/ExifTool/Plot.pm. Settings and values stay text until they are used
as numbers, because the image has them as they were written.
"""

from __future__ import annotations

lazy import math
lazy import re
lazy from collections.abc import Iterable, Iterator, Sequence
lazy from dataclasses import field

lazy from exifmodern.compatibility import EXIFTOOL_COMPATIBILITY_VERSION
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import to_number
lazy from exifmodern.safe_expression.vm import perl_string, perl_truthy

type Number = int | float
type Text = str | int | float
# a value of a tag: text, or a list with None for what has no number
type PlotValue = str | list[str | None]
type Points = list[Text | None]
type _Range = tuple[Number, Number]

_MARK_SHAPES = {
    "circle": '<circle cx="4" cy="4" r="2.667"',
    "square": '<path d="M1.667 1.667 l4.667 0 0 4.667 -4.667 0 z"',
    "triangle": '<path d="M4 0.8 l2.667 5.333 -5.333 0 z"',
    "diamond": '<path d="M4 1 l3 3 -3 3 -3 -3 z"',
    "star": '<path d="M4 0.8 L5 2.625 7.043 3.011 5.617 4.525 5.881 6.589 4 5.7 2.119 6.589 '
    '2.383 4.525 0.957 3.011 3 2.625 z"',
    "plus": '<path d="M2.75 1 l2.5 0 0 1.75 1.75 0 0 2.5 -1.75 0 0 1.75 -2.5 0 0 -1.75 -1.75 0 '
    '0 -2.5 1.75 0 z"',
    "pentagon": '<path d="M4 1 L6.853 3.073 5.763 6.427 2.237 6.427 1.147 3.073 z"',
    "left": '<path d="M0.8 4 l5.333 2.667 0 -5.333 z"',
    "down": '<path d="M4 7.2 l2.667 -5.333 -5.333 0 z"',
    "right": '<path d="M7.2 4 l-5.333 2.667 0 -5.333 z"',
}
_MARKS = tuple(_MARK_SHAPES)
_COLORS = (
    *("red", "green", "blue", "black", "orange", "gray", "fuchsia", "brown", "turquoise", "gold"),
    *("lime", "violet", "maroon", "aqua", "navy", "pink", "olive", "indigo", "silver", "teal"),
)
_LISTS: dict[str, tuple[str, ...]] = {
    "size": ("800", "600"),
    # left, top, right and bottom
    "margin": ("60", "15", "15", "30"),
    "legend": ("0", "0"),
    # between text and the scales
    "txtpad": ("10", "10"),
    "cols": _COLORS,
    "marks": _MARKS,
}
_VALUES: dict[str, str | None] = {
    "linespacing": "20",
    "stroke": "1",
    "grid": "darkgray",
    "text": "black",
    "type": "line",
    "style": "",
    "xlabel": "",
    "ylabel": "",
    "title": "",
    "nbins": "20",
}
# how many grid lines are best for the usual size
_GRID_LINES = (20, 15)
_CHARACTER_WIDTH = 8
_MOST_VARIABLES = 20
_NUMBER = r"[+-]?(?=\.?\d)\d*\.?\d*(?:e[+-]?\d+)?"
_ONLY_NUMBER = re.compile(_NUMBER)
_FIRST_NUMBER = re.compile(rf"{_NUMBER}([ ,;\t\n\r]+|$)", re.IGNORECASE)
_BETWEEN_NUMBERS = re.compile(r"[ ,;\t\n\r][\n\r]? *")
_SETTING = re.compile(r"([a-z].*?)(?:=(.*))?", re.IGNORECASE)
_ENTITIES = {"&": "&amp;", "<": "&lt;", ">": "&gt;"}
_GRID_WIDTH = 80


class PlotError(ValueError):
    """Nothing, or not all, can be drawn. ``image`` is what there is of the image by then."""

    def __init__(self, message: str, image: str = "") -> None:
        super().__init__(message)
        self.image = image


@dataclass(frozen=True, slots=True)
class PlotTag:
    """A tag to plot. ``document`` counts the documents in a file from 1, and 0 is the file."""

    name: str
    value: PlotValue
    document: int = 0


class Plot:
    """Collects the values of files, and then draws them."""

    def __init__(self, settings: str = "", *, uses_documents: bool = False) -> None:
        self.warning = ""
        self.lists = {name: list(items) for name, items in _LISTS.items()}
        self.values = dict(_VALUES)
        self._uses_documents = uses_documents
        self.names: list[str] = []
        self.data: dict[str, Points] = {}
        self.first: int | None = None
        self.last = 0
        self.range: tuple[str, str] | None = None
        self._has_too_many = False
        self._change(settings)

    # --- settings ----------------------------------------------------------------------

    def _change(self, settings: str) -> None:
        """Source: sub Settings."""
        for part in re.split(r",\s*", settings):
            found = _SETTING.fullmatch(part)
            if found is None:
                continue
            name, value = found[1].lower(), found[2]
            if name in self.lists:
                if value is not None:
                    self._change_list(name, value)
                continue
            text = "1" if value is None else re.sub("[&><]", lambda item: _ENTITIES[item[0]], value)
            # the first number of a character stays
            text = re.sub(r"&amp;(#(?:\d+|x[0-9a-fA-F]+);)", r"&\1", text, count=1)
            self.values[name] = text or None

    def _change_list(self, name: str, value: str) -> None:
        items = self.lists[name]
        has_numbers = re.fullmatch(r"\d+", items[0]) is not None
        parts = re.split(r"\s*[x\s/+]\s*" if has_numbers else r"\s*[\s/+]\s*", value)
        while parts and not parts[-1]:
            del parts[-1]
        for index, part in enumerate(parts):
            text = part.lower()
            if text and name == "marks":
                text = self._mark(text, index)
            if text:
                items += [""] * (index + 1 - len(items))
                items[index] = text

    def _mark(self, text: str, index: int) -> str:
        """Return a mark such as ``circle-f-red-50`` with the whole name of its shape."""
        shape, dash, rest = text.partition("-")
        if not perl_truthy(shape):
            shape = _MARKS[index % len(_MARKS)]
        elif shape.startswith("n"):
            shape = "none"
        else:
            shape = next((mark for mark in _MARKS if mark.startswith(shape)), "")
            if not shape:
                self.warning = "Invalid marker name"
                return ""
        return f"{shape}{dash}{rest}"

    def number(self, name: str) -> Number:
        return to_number(self.values.get(name))

    def is_of_type(self, letter: str) -> bool:
        return (self.values["type"] or "line").startswith(letter)

    # --- values ------------------------------------------------------------------------

    def add(self, tags: Iterable[PlotTag]) -> None:
        """Add the values of a file. Each tag goes on where the file before it ended."""
        latest: dict[str, int] = {}
        for tag in tags:
            for name, value in self._split(tag):
                if not tag.document or self._uses_documents:
                    self._add_value(name, value, tag.document, latest)
        self.last = max([self.last, *latest.values()])

    def _split(self, tag: PlotTag) -> Iterator[tuple[str, str]]:
        """Yield the numbers of a tag with their names. Lists have a name for each item.

        With the setting Split, text with several numbers becomes a list, and is read once more.
        """
        value, index, part_size = tag.value, -1, 0
        size = int(self.number("split"))
        times = 1
        while times:
            times -= 1
            text: str | None
            if isinstance(value, list):
                index += 1
                text = value[index] if index < len(value) else None
                if text is None:
                    index, part_size = -1, 0
                    continue
                name = f"{tag.name}[{index % part_size if part_size else index}]"
                times += 1
            else:
                text, name = value, tag.name
            found = _FIRST_NUMBER.match(text)
            if found is None:
                continue
            if found[1] and size:
                value, part_size = [*_BETWEEN_NUMBERS.split(text)], size if size > 1 else part_size
                times += 1
            elif found[1]:
                yield from ((name, number) for number in _numbers_in(text))
            else:
                yield name, text

    def _add_value(self, name: str, value: str, document: int, latest: dict[str, int]) -> None:
        is_scatter = self.is_of_type("s")
        if name not in self.data:
            if not self._has_room(is_scatter=is_scatter):
                return
            self.names.append(name)
            if self.first is None:
                self.first = self.last = document
            latest[name] = self.last
        elif document and name in latest and latest[name] < document:
            # keep documents beside each other if some have no such tag
            latest[name] = document
        else:
            latest[name] = latest.get(name, self.last) + 1
        assert self.first is not None
        if not (is_scatter and name == self.names[0]):
            least, most = self.range or (value, value)
            self.range = min(least, value, key=to_number), max(most, value, key=to_number)
        points, place = self.data.setdefault(name, []), latest[name] - self.first
        if place >= 0:
            points += [None] * (place + 1 - len(points))
            points[place] = value

    def _has_room(self, *, is_scatter: bool) -> bool:
        is_one_histogram = self.is_of_type("h") and not perl_truthy(self.values.get("multi"))
        if len(self.names) < (1 if is_one_histogram else _MOST_VARIABLES) + is_scatter:
            return True
        if not self._has_too_many:
            self._has_too_many = True
            self.warning = (
                "Use the Multi setting to make a separate histogram for each dataset"
                if is_one_histogram
                else "Too many variables to plot all of them"
            )
        return False

    # --- the image ---------------------------------------------------------------------

    def draw(self) -> str:
        """Return the image. Raises ``PlotError`` if something is wrong."""
        if self.range is None or self.first is None:
            raise PlotError("Nothing to plot")
        return _Drawing(self, self.range, self.first).draw()


def _numbers_in(text: str) -> list[str]:
    first, *others = _BETWEEN_NUMBERS.split(text)
    return [first, *(item for item in others if _ONLY_NUMBER.fullmatch(item))]


# --- numbers --------------------------------------------------------------------------


def _shown(value: Text) -> str:
    return value if isinstance(value, str) else perl_string(value)


def _rounded(value: Number) -> Number:
    """Round to one decimal, as ExifTool does for places."""
    return int(value * 10 + 0.5) / 10


def _grid_spacing(size: Number, *, is_next: bool = False) -> float:
    """Return 1, 2 or 5 times a power of ten: the nearest one, or the next larger one."""
    digits, _, power = f"{size:.3e}".partition("e")
    digit, exponent = int(to_number(digits[0])), int(power or 0)
    if is_next:
        digit = 2 if digit < 2 else 5 if digit < 5 else 10
    elif digit > 2:
        digit = 5 if digit < 8 else 10
    return float(f"{digit}e{exponent}")


def _ordered(least: Number, most: Number) -> _Range:
    """Make a range that is not empty."""
    if least < most:
        return least, most
    least = (least + most) / 2
    if least:
        least -= 0.5
    return least, least + 1


def _on_grid(least: Number, most: Number, spacing: Number) -> _Range:
    """Extend a range to the lines of the grid."""
    low = int(least / spacing) if least > 0 else int(least / spacing - 0.9999)
    high = int(most / spacing + 0.9999) if most > 0 else int(most / spacing)
    return low * spacing, high * spacing


def _with_margin(least: Number, most: Number, lines: Number) -> _Range:
    """Leave some room on both sides, but not across zero."""
    margin = (most - least) / (lines * 2)
    low = 0 if 0 <= least < margin else least - margin
    high = 0 if most <= 0 and -most < margin else most + margin
    return low, high


def _range_of(points: Iterable[Text | None]) -> _Range | None:
    numbers = [to_number(point) for point in points if point is not None]
    return (min(numbers), max(numbers)) if numbers else None


class _PerlRandom:
    """The numbers that Perl's ``rand`` gives after ``srand``, on all computers the same."""

    def __init__(self, seed: int) -> None:
        self._state = (seed << 16) + 0x330E

    def below(self, limit: int) -> int:
        self._state = (self._state * 0x5DEECE66D + 0xB) % (1 << 48)
        return int(self._state / (1 << 48) * limit)


@dataclass(slots=True)
class _Titles:
    title: str | None
    x: str | None
    y: str | None


@dataclass(slots=True)
class _Marks:
    """The marks of the datasets by their index: what defines them, and their names."""

    definitions: list[str] = field(default_factory=list)
    styles: list[str] = field(default_factory=list)
    names: dict[int, str] = field(default_factory=dict)


class _Drawing:
    """Draws one plot, or with the setting Multi several beside and below each other.

    Source: sub Draw.
    """

    def __init__(self, plot: Plot, values: tuple[str, str], first: int) -> None:
        self._plot = plot
        self._out: list[str] = []
        self._y_range: _Range = to_number(values[0]), to_number(values[1])
        self._x_range: _Range = first, plot.last
        self._is_scatter = plot.is_of_type("s")
        self._is_histogram = plot.is_of_type("h")
        self._style = plot.values["style"] or ("line+fill" if self._is_histogram else "line")
        self._stroke_width = plot.number("stroke")
        self._random = _PerlRandom(141)
        counts = [int(number) for number in re.findall(r"\d+", plot.values.get("multi") or "")]
        self._columns = counts[0] if counts else 0
        self._counts = counts[1:]
        self._size: list[Text] = [*plot.lists["size"][:2]]

    def draw(self) -> str:
        plot = self._plot
        has_style = re.search(r"\b[mpl]", self._style) or (
            self._is_histogram and re.search(r"\bf", self._style)
        )
        if not has_style:
            raise PlotError("Invalid plot Style setting")
        names = plot.names[self._is_scatter :]
        groups = self._groups(names)
        width, height = plot.lists["size"][:2]
        shown_height: Text = height
        if self._columns:
            rows = int((len(groups) + self._columns - 1) / self._columns)
            shown_height = to_number(height) * (rows / self._columns)
            self._size = [to_number(size) / self._columns for size in (width, height)]
        title = plot.values["title"] or f"Plot by ExifTool {EXIFTOOL_COMPATIBILITY_VERSION}"
        size = f'width="{width}" height="{_shown(shown_height)}"'
        self._out.append(
            '<?xml version="1.0" standalone="no"?>\n'
            '<!DOCTYPE svg PUBLIC "-//W3C//DTD SVG 20010904//EN" '
            '"http://www.w3.org/TR/2001/REC-SVG-20010904/DTD/svg10.dtd">\n'
            f'<svg version="1.1" xmlns="http://www.w3.org/2000/svg" {size}\n'
            f' preserveAspectRatio="xMidYMid meet" viewBox="0 0 {width} {_shown(shown_height)}">\n'
            f"<title>{title}</title>"
        )
        has_groups_of_several = any(count > 1 for count in self._counts[: len(groups)])
        for number, group in enumerate(groups):
            if len(groups) > 1:
                column, row = number % self._columns, number // self._columns
                x, y = column * to_number(self._size[0]), row * to_number(self._size[1])
                self._add(f"<g transform='translate({_shown(x)},{_shown(y)})'>")
                points = [point for name in group for point in plot.data[name]]
                self._y_range = _range_of(points) or (0, 0)
            self._draw_plot(group, has_groups_of_several=has_groups_of_several)
            if len(groups) > 1:
                self._add("</g>")
        return "".join([*self._out, "</svg>\n"])

    def _groups(self, names: list[str]) -> list[list[str]]:
        """Return the names of the datasets in each plot."""
        if not self._columns:
            return [names]
        groups: list[list[str]] = []
        while names:
            count = self._counts[len(groups)] if len(groups) < len(self._counts) else 1
            groups.append(names[: count or 1])
            names = names[count or 1 :]
        return groups

    def _add(self, text: str) -> None:
        self._out.append(f"\n{text}")

    def _fail(self, message: str) -> PlotError:
        return PlotError(message, "".join(self._out))

    # --- one plot ----------------------------------------------------------------------

    def _draw_plot(self, names: list[str], *, has_groups_of_several: bool) -> None:
        plot = self._plot
        x_name = plot.names[0] if self._is_scatter else ""
        titles = _Titles(plot.values["title"], plot.values["xlabel"], plot.values["ylabel"])
        has_legend = not self._is_histogram
        if self._is_scatter and titles.title == "" and len(names) == 1 and not self._columns:
            titles.title = f"{names[0]} vs {x_name}"
        if (self._is_scatter or self._is_histogram) and titles.x == "":
            titles.x = x_name or names[0]
        if titles.y == "" and len(names) == 1 and not has_groups_of_several:
            titles.y = "Count" if self._is_histogram else names[0]
            has_legend = False
        spacing = plot.number("linespacing")
        left, top, right, bottom = (to_number(item) for item in plot.lists["margin"][:4])
        top += spacing * 1.5 if perl_truthy(titles.title) else 0
        bottom += spacing if perl_truthy(titles.x) else 0
        left += spacing if perl_truthy(titles.y) else 0
        width, height = (to_number(size) for size in self._size)
        lines_x = _GRID_LINES[0] * (width - left - right) / (800 - 60 - 15)
        lines_y = _GRID_LINES[1] * (height - top - bottom) / (600 - 15 - 30)
        if lines_x <= 0 or lines_y <= 0:
            raise self._fail("Invalid plot size")
        colors = plot.lists["cols"]
        while len(colors) < len(names) + self._is_scatter:
            parts = [self._random.below(220) for _ in range(3)]
            colors.append("#{:02x}{:02x}{:02x}".format(*parts))
        area = _Area(left, top, width - left - right, height - top - bottom)
        bars = self._set_ranges(area, names, x_name, lines_x, lines_y)
        marks = self._add_definitions(area, names)
        self._add_x_axis(area, titles)
        self._add_y_axis(area)
        self._add_box(area, names if has_legend else [], marks)
        self._add_data(area, names, x_name, marks, bars)

    def _set_ranges(
        self, area: _Area, names: list[str], x_name: str, lines_x: Number, lines_y: Number
    ) -> list[int]:
        """Find the ranges of both axes and their grids. For a histogram, also count its bars."""
        plot = self._plot
        x_low, x_high = self._x_range
        low, high = self._y_range
        if self._is_scatter:
            if plot.values.get("xmin") is None or plot.values.get("xmax") is None:
                x_low, x_high = _range_of(plot.data[x_name]) or (x_low, x_high)
                x_low, x_high = _with_margin(x_low, x_high, lines_x)
            x_low, x_high = self._chosen("x", x_low, x_high)
        else:
            x_low, x_high = 0, x_high - x_low
        if self._is_histogram:
            if plot.number("nbins") <= 0:
                raise self._fail("Invalid number of histogram bins")
            low, high = self._chosen("x", low, high)
        else:
            low, high = self._chosen("y", *_with_margin(low, high, lines_y))
        low, high = _ordered(low, high)
        x_low, x_high = _ordered(x_low, x_high)
        count = plot.number("nbins") if self._is_histogram else lines_y
        area.step_y = _grid_spacing((high - low) / count)
        low, high = _on_grid(low, high, area.step_y)
        bars: list[int] = []
        if self._is_histogram:
            bars = _histogram(plot.data[names[0]], low, high, area.step_y)
            x_low, x_high, area.step_x = low, high, area.step_y
            most = plot.values.get("ymax")
            low, high = 0, to_number(most) if perl_truthy(most) else max([0, *bars])
            low, high = _ordered(low, high)
            area.step_y = _grid_spacing((high - low) / lines_y)
            high = _on_grid(0, high, area.step_y)[1]
        else:
            area.step_x = _grid_spacing((x_high - x_low) / lines_x)
        if self._is_scatter:
            x_low, x_high = _on_grid(x_low, x_high, area.step_x)
        area.y_low, area.y_high = _ordered(low, high)
        area.x_low, area.x_high = _ordered(x_low, x_high)
        # the next plot begins with these
        self._x_range = area.x_low, area.x_high
        return bars

    def _chosen(self, axis: str, low: Number, high: Number) -> _Range:
        """Return the range that the settings have for an axis, if they do."""
        least, most = (self._plot.values.get(f"{axis}{end}") for end in ("min", "max"))
        return (
            low if least is None else to_number(least),
            high if most is None else to_number(most),
        )

    # --- parts of the image ------------------------------------------------------------

    def _add_definitions(self, area: _Area, names: list[str]) -> _Marks:
        plot, room = self._plot, self._stroke_width * 6
        places = (area.left - room, area.top - room, area.width + 2 * room, area.height + 2 * room)
        x, y, width, height = map(_shown, places)
        self._add("<!-- Definitions -->\n<defs>\n<clipPath id='plot-area'>")
        self._out.append(f"<rect x='{x}' y='{y}' width='{width}' height='{height}'/></clipPath>")
        marks = self._marks(names) if re.search(r"\b[mp]", self._style) else _Marks()
        self._out += marks.definitions
        self._add("</defs>\n<style>")
        self._out += marks.styles
        self._add(f"  text {{ fill: {plot.values.get('text') or ''} }}\n</style>")
        if perl_truthy(background := plot.values.get("bkg")):
            size = f"width='{_shown(self._size[0])}' height='{_shown(self._size[1])}'"
            self._add(f"<rect x='0' y='0' {size} fill='{background}'/>")
        return marks

    def _marks(self, names: list[str]) -> _Marks:
        marks, known = _Marks(), dict[str, str]()
        chosen, colors = self._plot.lists["marks"], self._plot.lists["cols"]
        for index in range(len(names)):
            mark = (chosen[index] if index < len(chosen) else "") or _MARKS[index % len(_MARKS)]
            shape, how, color, opacity, *_ = [*mark.split("-"), "", "", "", ""]
            if shape not in _MARK_SHAPES:
                continue
            is_filled = how.startswith("f") if perl_truthy(how) else re.search(r"\bf", self._style)
            fill = (color if perl_truthy(color) else colors[index]) if is_filled else "none"
            definition = _MARK_SHAPES[shape]
            if fill != "none":
                usual = "50" if colors[index] == "none" else "20"
                shown = opacity if perl_truthy(opacity) else usual
                definition += f' fill="{fill}" style="fill-opacity: {shown}%"'
            else:
                definition += ' fill="none"'
            definition += f" stroke='{colors[index]}'/>"
            if definition not in known:
                known[definition] = f"mark{index}"
                size = "markerWidth='8' markerHeight='8' refX='4' refY='4'"
                marks.definitions.append(
                    f"\n<marker id='mark{index}' {size}>\n{definition}\n</marker>"
                )
                marks.styles.append(f"\n  path.mark{index} {{ marker: url(#mark{index}) }}")
            marks.names[index] = known[definition]
        return marks

    def _add_x_axis(self, area: _Area, titles: _Titles) -> None:
        plot = self._plot
        self._add("<!-- X axis -->\n<g dominant-baseline='hanging' text-anchor='middle'>")
        pad = to_number(plot.lists["txtpad"][1])
        y = _shown(_rounded(area.top + area.height + pad))
        middle = _shown(_rounded(area.left + area.width / 2))
        if perl_truthy(titles.title):
            self._add(f"<text x='{middle}' y='14' font-size='150%'>{titles.title}</text>")
        if perl_truthy(titles.x):
            below = _shown(to_number(y) + plot.number("linespacing"))
            self._add(f"<text x='{middle}' y='{below}'>{titles.x}</text>")
        if perl_truthy(titles.y):
            height = _shown(area.top + area.height / 2)
            turn = f"transform='rotate(-90,10,{height})'"
            self._add(f"<text x='10' y='{height}' {turn}>{titles.y}</text>")
        step, label_step = area.step_x, self._label_step(area)
        lines: list[str] = []
        x: Number = int(area.x_low / step - 1) * step
        while True:
            place = _rounded(area.left + (x - area.x_low) * area.width / area.x_span)
            if place > area.left + area.width + 0.5:
                break
            if place >= area.left - 0.5:
                length: Number = area.height
                part = x / label_step
                if abs(part - int(part + (0.5 if x > 0 else -0.5))) < 0.01:
                    self._add(f"<text x='{_shown(place)}' y='{y}'>{x:g}</text>")
                    length += pad / 2
                lines.append(f"M{_shown(place)} {_shown(area.top)} v{_shown(length)} ")
            x += step
        self._add_grid(lines)

    def _label_step(self, area: _Area) -> Number:
        """Return the space between labels, so that they do not cover each other."""
        step = area.step_x
        while True:
            last = int(area.x_high / step + 0.5) * step
            longest = max(len(f"{value:g}") for value in (last, last - step, last - step - step))
            if step >= (longest + 1) * _CHARACTER_WIDTH * area.x_span / area.width:
                return step
            step = _grid_spacing(step, is_next=True)

    def _add_grid(self, lines: Sequence[str]) -> None:
        text, last_length = "", 0
        for line in lines:
            if len(text) - last_length > _GRID_WIDTH:
                text += "\n"
                last_length = len(text)
            text += line
        color = self._plot.values.get("grid") or ""
        self._add(f"<path stroke='{color}' stroke-width='0.5' d='\n{text}'/>")

    def _add_y_axis(self, area: _Area) -> None:
        self._add("</g>\n<!-- Y axis -->\n<g dominant-baseline='middle' text-anchor='end'>")
        pad = to_number(self._plot.lists["txtpad"][0])
        x = _shown(_rounded(area.left - pad))
        start, length = _shown(area.left - pad / 2), _shown(area.width + pad / 2)
        lines: list[str] = []
        y, step, has_zero = area.y_low, area.step_y, False
        while True:
            place = _rounded(area.top + area.height - (y - area.y_low) * area.y_scale)
            if place < area.top - 0.5:
                break
            if -step / 2 < y < step / 2:
                # without what is left from rounding
                y, has_zero = 0, True
            self._add(f"<text x='{x}' y='{_shown(place)}'>{y:g}</text>")
            lines.append(f"M{start} {_shown(place)} h{length} ")
            y += step
        if has_zero and area.y_low != 0:
            zero = _shown(area.top + area.height + area.y_low * area.y_scale)
            line = f"M{_shown(area.left)} {zero} h{_shown(area.width)}"
            self._add(f"<path stroke='{self._plot.values.get('text') or ''}' d='{line}'/>")
        self._add_grid(lines)

    def _add_box(self, area: _Area, names: list[str], marks: _Marks) -> None:
        plot = self._plot
        self._add("</g>\n<!-- Plot box and legend -->")
        self._add("<g dominant-baseline='middle' text-anchor='start'>")
        left, top, width, height = map(_shown, (area.left, area.top, area.width, area.height))
        box = f"M{left} {top} l0 {height} {width} 0 0 -{height} z"
        self._add(f"<path stroke='{plot.values.get('text') or ''}' fill='none' d='{box}'/>")
        shift_x, shift_y = (to_number(item) for item in plot.lists["legend"][:2])
        x = to_number(self._size[0]) - to_number(plot.lists["margin"][2]) - 175 + shift_x
        has_lines = re.search(r"\bl", self._style)
        for index, name in enumerate(names):
            y = area.top + shift_y + 15 + plot.number("linespacing") * (index + 0.5)
            mark = marks.names.get(index)
            end = f" marker-end='url(#{mark})' fill='none'" if mark else ""
            line = " l-20 0" if has_lines else f" m{-5 * self._stroke_width:.4g} 0"
            thickness = (1.5 if re.search(r"\bm", self._style) else 2) * self._stroke_width
            place, color = f"x='{_shown(x)}' y='{_shown(y)}'", plot.lists["cols"][index]
            self._add(
                f"<path{end} stroke-width='{_shown(thickness)}' stroke='{color}'"
                f" d='M{_shown(x)} {_shown(y)} m-7 -1{line}'/>\n<text {place}>{name}</text>"
            )

    def _add_data(
        self, area: _Area, names: list[str], x_name: str, marks: _Marks, bars: list[int]
    ) -> None:
        colors = self._plot.lists["cols"]
        has_lines = re.search(r"\bl", self._style) is not None
        self._add("</g>\n<!-- Datasets -->\n<g fill='none' clip-path='url(#plot-area)'")
        thickness = _shown(1.5 * self._stroke_width)
        self._out.append(
            f" stroke-linejoin='round' stroke-linecap='round' stroke-width='{thickness}'>"
        )
        for index, name in enumerate(names):
            mark = marks.names.get(index)
            css_class = f" class='{mark}'" if mark else ""
            color = "none" if self._is_histogram and not has_lines else colors[index]
            fill = self._fill() if self._is_histogram else ""
            self._add(f"<!-- {name} -->\n<path{css_class}{fill} stroke='{color}' d='")
            if self._is_histogram:
                self._out.append(self._bars(area, bars, has_lines=has_lines, has_fill=bool(fill)))
            else:
                self._out.append(self._line(area, name, x_name, has_lines=has_lines))
            self._out.append("'/>")
        self._add("</g>")

    def _fill(self) -> str:
        """Return how the bars of a histogram are filled, or nothing."""
        if not re.search(r"\bf", self._style):
            return ""
        color = self._plot.lists["cols"][0]
        opacity = [*self._plot.lists["marks"][0].split("-"), "", "", ""][3]
        usual = "20" if re.search(r"\bl", self._style) else "50"
        shown = opacity if perl_truthy(opacity) else usual
        style = "" if color == "none" else f" style='fill-opacity: {shown}%'"
        return f" fill='{color}'{style}"

    def _line(self, area: _Area, name: str, x_name: str, *, has_lines: bool) -> str:
        data = self._plot.data
        x_data = data[x_name] if self._is_scatter else []
        first = 0 if self._is_scatter else max(int(area.x_low) - 1, 0)
        last = len(x_data) - 1 if self._is_scatter else int(area.x_high) + 1
        text = "M" if has_lines else ""
        before = "" if has_lines else " M"
        for index, value in enumerate(data[name][: last + 1]):
            place: Text | None = index
            if self._is_scatter:
                place = x_data[index]
            if value is None or place is None or index < first:
                continue
            x = _rounded(area.x_zero + to_number(place) * area.x_scale)
            y = _rounded(area.y_zero - to_number(value) * area.y_scale)
            text += f"{before}{' ' if index % 10 else '\n'}{_shown(x)} {_shown(y)}"
        return text

    def _bars(self, area: _Area, bars: list[int], *, has_lines: bool, has_fill: bool) -> str:
        scale = area.width / len(bars)
        width = _shown(int(scale * 100 + 0.5) / 100)
        text = "M" if has_lines else ""
        before = "" if has_lines else " M"
        for index, count in enumerate(bars):
            x = _rounded(area.left + index * scale)
            y = _rounded(area.y_zero - count * area.y_scale)
            text += f"{before}{' ' if index % 5 else '\n'}{_shown(x)} {_shown(y)} h{width}"
            # lines go on from the first bar
            before = " L"
        if has_fill:
            text += f" V{_shown(area.top + area.height)} H{_shown(area.left)} z"
        return text


@dataclass(slots=True)
class _Area:
    """The part of the image within the axes, with the ranges that these have."""

    left: Number
    top: Number
    width: Number
    height: Number
    x_low: Number = 0
    x_high: Number = 1
    y_low: Number = 0
    y_high: Number = 1
    step_x: Number = 1
    step_y: Number = 1

    @property
    def x_span(self) -> Number:
        return self.x_high - self.x_low

    @property
    def x_scale(self) -> float:
        return self.width / self.x_span

    @property
    def y_scale(self) -> float:
        return self.height / (self.y_high - self.y_low)

    @property
    def x_zero(self) -> Number:
        return self.left - self.x_low * self.x_scale

    @property
    def y_zero(self) -> Number:
        return self.top + self.height + self.y_low * self.y_scale


def _histogram(points: Points, low: Number, high: Number, step: Number) -> list[int]:
    """Count the points in each part of a range."""
    counts = [0] * int((high - low) / step + 0.5)
    for point in points:
        if point is None:
            continue
        place = (to_number(point) - low) / step
        if 0 <= place <= len(counts) + 0.00001 and math.isfinite(place):
            counts[min(int(place), len(counts) - 1)] += 1
    return counts
