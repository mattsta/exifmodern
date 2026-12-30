"""Put the values of tags into text and into conditions.

``${EXIF:Model;tr/ //d}`` stands for a value after an expression in Perl has changed it.

Source: lib/Image/ExifTool/Writer.pl, sub InsertTagValues, and exiftool, sub GetImageInfo.
"""

from __future__ import annotations

lazy import re
lazy from collections.abc import Callable, Iterator, Sequence
lazy from contextlib import suppress
lazy from io import BytesIO

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.read_graph_runtime.file_tags import (
    FileTags,
    FoundValue,
    ValueForm,
    is_alternate,
    name_pattern,
    structure_text,
)
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    VmScalar,
    VmValue,
)
lazy from exifmodern.safe_expression.vm import perl_string, perl_truthy
lazy from exifmodern.table_engine.expressions import ExpressionError, evaluate
lazy from exifmodern.table_engine.tag_shortcuts import expand_shortcuts
lazy from exifmodern.table_engine.values import FileContent
lazy from exifmodern.write_engine.copied_tags import CopySettings, copy_tags
lazy from exifmodern.write_engine.files import new_writer, write_data
lazy from exifmodern.write_engine.new_values import NewValues

_START = re.compile(r"\$(\{\s*)?([-\w]*\w|\$|/)", re.ASCII)
_MORE_NAME = re.compile(r":([-\w]*\w)", re.ASCII)
_EXPRESSION = re.compile(r"\s*;\s*(.*?)\s*\}", re.DOTALL)
_NEXT_PART = re.compile(r"(.*?)\s*\}", re.DOTALL)
_DOCUMENT = re.compile(r"\b(main|doc\d+):")
_ALL_GROUP = re.compile(r"(^|:)(?:all|\*)(:|$)", re.IGNORECASE)
# what is not allowed in the names of files on Windows
_FILE_NAME_FILTER = r'tr(/\\?*:|"<>\0)()d'
# functions that change $_, which ours cannot do by themselves
_CHANGES_TEXT = re.compile(r"\b(DateFmt|NoDups|SetTags|ShiftTime)\b(\s*\(\s*\)|\s*\()?")
# one that only names what divides ``$_``
_SPLITS_TEXT = re.compile(r"\bsplit\b(\s*\(?\s*)(/(?:\\.|[^/\\])*/)(?!\s*[,\w])")
# a value in a condition, as a warning calls it
_VALUE = re.compile(r"\$val\[(\d+)\]")


_UNKNOWN_FUNCTION = re.compile(r"Unsupported function: (\w+)")


class MissingTagError(Exception):
    """A tag has no value, and there is no other to use instead."""


@dataclass(frozen=True, slots=True)
class TagReference:
    """A tag in a text, with what to do with its value."""

    name: str
    form: ValueForm | None = None
    # apply the expression to each item of a list
    is_per_item: bool = False
    expression: str | None = None


def split_text(text: str) -> Iterator[str | TagReference]:
    """Yield the parts of a text: those that stay, and the tags in it."""
    position = 0
    has_dollar_before = False
    while match := _START.search(text, position):
        before, name = text[position : match.start()], match[2]
        has_brace, position = match[1] is not None, match.end()
        yield before
        if name in {"$", "/"}:
            if has_brace and (end := re.compile(r"\s*\}").match(text, position)):
                position = end.end()
            if name == "$" and re.compile(r"self\b").match(text, position):
                name = "$" if has_dollar_before and not before else "$$"
            yield "\n" if name == "/" else name
            has_dollar_before = name.endswith("$")
            continue
        has_dollar_before = False
        while more := _MORE_NAME.match(text, position):
            name, position = f"{name}:{more[1]}", more.end()
        form: ValueForm | None = None
        if text.startswith("#", position):
            form, position = "ValueConv", position + 1
        is_per_item = has_brace and text.startswith("@", position)
        if is_per_item:
            position += 1
            if text.startswith("#", position):
                form, position = "ValueConv", position + 1
        expression = None
        if has_brace:
            if end := re.compile(r"\s*\}").match(text, position):
                position = end.end()
            elif found := _EXPRESSION.match(text, position):
                expression, position = _whole_expression(text, found)
        yield TagReference(name, form, is_per_item, expression)
    yield text[position:]


def _whole_expression(text: str, found: re.Match[str]) -> tuple[str, int]:
    """Return an expression that may have braces of its own, and where the text goes on."""
    part, position = found[1], found.end()
    expression, level = "", 0
    while True:
        level += part.count("{")
        expression += part
        following = _NEXT_PART.match(text, position) if level else None
        if following is None:
            return expression or _FILE_NAME_FILTER, position
        part, position = following[1], following.end()
        expression += "}"
        level -= 1


@dataclass(slots=True)
class TagText:
    """Replaces tags in texts by their values.

    ``keys`` are those of the tags that may be used, and ``report`` gets what is wrong with an
    expression.
    """

    tags: FileTags
    keys: Sequence[str]
    report: Callable[[str], None]
    # use nothing for tags without a value
    ignores_missing: bool = False
    # only use tags of a document in the file, such as Doc1, unless a name has another
    document: str = ""

    def insert(self, text: str) -> str:
        """Return a text with values for the tags in it. Raises ``MissingTagError``."""
        parts: list[str] = []
        for part in split_text(text):
            if isinstance(part, str):
                parts.append(part)
                continue
            value = self.value(part)
            if value is None and self.ignores_missing:
                value = ""
            if value is None:
                raise MissingTagError(self.problem(part))
            parts.append(value)
        return "".join(parts)

    def problem(self, reference: TagReference) -> str:
        name = self._shown_name(reference)
        if reference.expression is not None and self._joined(reference) is not None:
            return f"Advanced formatting expression returned undef for '{name}'"
        return f"Tag '{name}' not defined"

    def _shown_name(self, reference: TagReference) -> str:
        """Return the name of a tag for a message, with the document that it should be in."""
        if not self.document or _DOCUMENT.search(reference.name.lower()):
            return reference.name
        return f"{self.document}:{reference.name}"

    def value(self, reference: TagReference) -> str | None:
        """Return the text for a tag, or that for missing tags if there is one."""
        value = self._value_in_file(reference)
        return self._missing_value() if value is None else value

    def _missing_value(self) -> str | None:
        missing = self.tags.session.option("MissingTagValue")
        return None if missing is None else str(missing)

    def _value_in_file(self, reference: TagReference) -> str | None:
        items = self._items(reference)
        separator = self._separator()
        value = separator.join(items) if items else None
        if reference.expression is not None and value is not None:
            if reference.is_per_item:
                changed = [self._changed(reference, item, items) for item in items]
                kept = [item for item in changed if item is not None]
                value = separator.join(kept) if kept else None
            else:
                value = self._changed(reference, value, items)
        return value

    def _joined(self, reference: TagReference) -> str | None:
        items = self._items(reference)
        return self._separator().join(items) if items else None

    def _separator(self) -> str:
        separator = self.tags.session.option("ListSep")
        return ", " if separator is None else str(separator)

    def _changed(self, reference: TagReference, value: str, items: list[str]) -> str | None:
        """Return a value after an expression, which has it as ``$_``."""
        session = self.tags.session
        expression = _CHANGES_TEXT.sub(_with_text, reference.expression or "")
        expression = _SPLITS_TEXT.sub(r"split\1\2, $_", expression)
        session.heard = None
        session.write_image = self._image_with_tags
        # ExifTool tells what Perl warns of in an expression
        used_warnings, session.uses_warnings = session.uses_warnings, True
        variables: list[VmScalar] = [*items]
        result: VmValue = value
        problem = ""
        try:
            source = f"$_ = $val; {expression}\n; $_"
            result = evaluate(session, source, {"$val": value, "@val": variables})
        except ExpressionError as error:
            problem = _as_perl_says(error)
            # what was changed before the error stays
            with suppress(ExpressionError):
                source = f"$_ = $val; eval {{ {expression}\n }}; $_"
                result = evaluate(session, source, {"$val": value, "@val": variables})
        finally:
            session.uses_warnings = used_warnings
        problem = problem or session.heard or ""
        if problem:
            problem = problem.partition(" at ")[0].rstrip().removesuffix(".")
            self.report(f"{problem} for '{self._shown_name(reference)}'")
        if isinstance(result, list):
            return self._separator().join(map(perl_string, result))
        return None if result is None else perl_string(result)

    def _image_with_tags(self, image: str, requests: list[str]) -> str:
        """Copy tags of the file to an image, such as a preview in it."""
        values = NewValues()
        has_all = self.tags.session.has_option("Duplicates")
        copy_tags(values, self.tags, requests, CopySettings(), with_duplicates=has_all)
        data = FileContent(BytesIO(image.encode("latin-1")))
        writer, output = new_writer(values, data), BytesIO()
        write_data(writer, data, output, "")
        return image if writer.errors else output.getvalue().decode("latin-1")

    # --- the values of tags ------------------------------------------------------------

    def _items(self, reference: TagReference) -> list[str]:
        """Return the value of a tag, or all of them for a list, a shortcut or a group ``all``."""
        found: list[str] = []
        for name in expand_shortcuts([reference.name]):
            form = reference.form
            name = name.removesuffix("#")
            values = self._values(name, form or self._usual_form())
            for value in values:
                items: list[str] = []
                self._push(value, items)
                found += items if reference.is_per_item else [self._separator().join(items)]
            missing = self._missing_value()
            if reference.is_per_item and not values and missing is not None:
                # the expression gets it like an item
                found.append(missing)
        return found

    def _usual_form(self) -> ValueForm:
        is_raw = str(self.tags.session.option("PrintConv")) == "0"
        return "ValueConv" if is_raw else "PrintConv"

    def _push(self, value: FoundValue, found: list[str]) -> None:
        """Source: sub PushValue."""
        if isinstance(value, list) and not (value and isinstance(value[0], dict)):
            for item in value:
                self._push(item, found)
        elif isinstance(value, bytes):
            is_shown = self.tags.session.has_option("Binary") or value.startswith(b"Binary data")
            text = value.decode("latin-1") if is_shown else f"Binary data {len(value)} bytes"
            found.append(text)
        elif isinstance(value, str):
            found.append(value)
        else:
            found.append(structure_text(value))

    def _values(self, name: str, form: ValueForm) -> list[FoundValue]:
        groups, _, tag = name.rpartition(":")
        source, keys = self.tags, self.keys
        parts = groups.split(":") if groups else []
        if other := next((part for part in parts if is_alternate(part)), None):
            alternate = self.tags.alternates.get(other.lstrip("8").capitalize())
            if alternate is None:
                return []
            source, keys = alternate, alternate.keys
            parts.remove(other)
        groups = ":".join(parts)
        lower = f"{groups}:{tag}".lstrip(":").lower()
        if lower == "all":
            return ["1"]
        if lower in source.user_values:
            return [source.user_values[lower]]
        # with a "#", the value is that of a tag, and a tag of the file comes first
        as_tag = source.user_values.get(f"{lower}#")
        if as_tag is not None and not _first_named(tag, keys) and source.value(tag, form) is None:
            return [as_tag]
        if self.document and not _DOCUMENT.search(lower):
            groups = f"{self.document}:{groups}".removesuffix(":")
        if not groups:
            value = source.value(tag, form)
            if value is None and (key := _first_named(tag, keys)):
                value = source.value(key, form)
            return [] if value is None else [value]
        if _ALL_GROUP.search(groups):
            return self._all_values(source, keys, groups, tag, form)
        if tag.lower() == "all":
            return ["1" if source.in_groups(groups, keys) else "0"]
        matching = source.in_groups(groups, _named(tag, keys))
        key = _latest(matching)
        value = source.value(key, form) if key else None
        return [] if value is None else [value]

    def _all_values(
        self, source: FileTags, keys: Sequence[str], groups: str, tag: str, form: ValueForm
    ) -> list[FoundValue]:
        """Return the values of all tags with a name, and not only of the best one."""
        groups = _ALL_GROUP.sub(lambda found: ":" if found[1] and found[2] else "", groups, 1)
        matching = keys if tag.lower() == "all" else _named(tag, keys)
        if groups:
            matching = source.in_groups(groups, matching)
        values = (source.value(key, form) for key in matching)
        return [value for value in values if value is not None]

    # --- conditions --------------------------------------------------------------------

    def is_true(self, condition: str) -> tuple[bool, str]:
        """Evaluate a condition. Return whether it holds, and what Perl warns of.

        A condition with a warning does not hold.
        """
        session = self.tags.session
        source = ""
        values: list[VmScalar] = []
        names: list[str] = []
        for part in split_text(condition):
            if isinstance(part, str):
                source += part
                continue
            value = self._value_in_file(part)
            if value is None and not session.has_option("UndefTags"):
                missing = self._missing_value()
                value = "" if missing is None and self.ignores_missing else missing
            source += f"$val[{len(values)}]"
            values.append(value)
            names.append(f"{part.name}#" if part.form else part.name)
        session.heard = None
        used_warnings, session.uses_warnings = session.uses_warnings, True
        try:
            values = values or [None]
            result = evaluate(session, source, {"@val": values, "$val": None})
        except ExpressionError as error:
            return False, _as_perl_says(error)
        finally:
            session.uses_warnings = used_warnings
        if session.heard is not None:
            return False, _VALUE.sub(
                lambda found: f'$info{{"{names[int(found[1])]}"}}', session.heard
            )
        if isinstance(result, list):
            result = result[-1] if result else None
        return perl_truthy(result), ""


def _as_perl_says(error: ExpressionError) -> str:
    """Return the message of Perl for an error of our VM."""
    text = str(error)
    if found := _UNKNOWN_FUNCTION.match(text):
        return f"Undefined subroutine Image::ExifTool::{found[1]} called"
    # Perl tells the place in the code after this, which ExifTool cuts off
    return "syntax error" if text.startswith("Syntax error") else text


def _with_text(found: re.Match[str]) -> str:
    """Let a function get ``$_`` and set it again."""
    arguments = found[2]
    if arguments is None or arguments.endswith(")"):
        return f"$_ = {found[1]}($_)"
    return f"$_ = {found[1]}($_, "


def _named(name: str, keys: Sequence[str]) -> list[str]:
    pattern = name_pattern(name)
    return [key for key in keys if pattern.fullmatch(key.partition(" ")[0])]


def _first_named(name: str, keys: Sequence[str]) -> str:
    lower = name.lower()
    return next((key for key in keys if key.lower() == lower), "")


def _latest(keys: Sequence[str]) -> str:
    """Return the key without a number, or else that of the tag that was found last."""

    def number(key: str) -> int:
        return int(key.partition(" (")[2].rstrip(")") or 0)

    plain = next((key for key in keys if " " not in key), "")
    return plain or max(keys, key=number, default="")
