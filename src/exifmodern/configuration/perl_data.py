"""Read the data of a Perl file: its hashes, lists and texts, without running anything.

A configuration file of ExifTool is a Perl program, but nearly all of them only set variables, such
as ``%Image::ExifTool::UserDefined = (...)``. This reads such assignments. Subroutines are kept as
their source, for the Perl VM. A file with any other statement is refused with its line, as it could
do anything.
"""

from __future__ import annotations

lazy import re
lazy from dataclasses import field
lazy from functools import partial

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.engine import ExpressionEngine
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.errors import SafeExpressionError
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.external_functions import (
    ExternalValue,
    FunctionRegistry,
)
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ArrayReferenceValue,
    HashReferenceValue,
    ScalarReferenceValue,
    VmValue,
)
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.convert import external_from_vm
lazy from exifmodern.safe_expression.vm import perl_string

# a number is a text, unless a calculation gave one with more digits than Perl shows
type PerlItem = str | float | Code | list[PerlItem] | dict[str, PerlItem] | None


class PerlDataError(ValueError):
    """Something that is no data. The message has the line."""


@dataclass(frozen=True)
class Code:
    """A subroutine: its source without the braces, or the name of one."""

    source: str = ""
    name: str = ""


@dataclass
class PerlFile:
    """What a file defines. Names have no sign, and are complete, with their package."""

    hashes: dict[str, dict[str, PerlItem]] = field(default_factory=dict)
    lists: dict[str, list[PerlItem]] = field(default_factory=dict)
    scalars: dict[str, PerlItem] = field(default_factory=dict)
    functions: dict[str, Code] = field(default_factory=dict)
    # single entries of hashes that ExifTool has: the name of the hash, the keys, and the value
    changes: list[tuple[str, tuple[str, ...], PerlItem]] = field(default_factory=list)
    # calls of subroutines of ExifTool with references to hashes, such as RegisterNamespace
    calls: list[tuple[str, tuple[str, ...]]] = field(default_factory=list)
    modules: list[str] = field(default_factory=list)


_SPACE = re.compile(r"(?:\s+|#[^\n]*|(?:(?<=\n)|\A)=[a-zA-Z].*?(?:\n=cut\b[^\n]*|\Z))*", re.DOTALL)
_NAME = re.compile(r"[A-Za-z_]\w*(?:(?:::|')[A-Za-z_]\w*)*")
_VARIABLE = re.compile(r"(?:::)?[A-Za-z_]\w*(?:::\w+)*")
_NUMBER = re.compile(
    r"0[xX][\da-fA-F_]+|0[bB][01_]+|(?:\d[\d_]*(?:\.[\d_]*)?|\.\d[\d_]*)(?:[eE][-+]?\d+)?"
)
_CLOSING = {"(": ")", "[": "]", "{": "}", "<": ">"}
_ESCAPES = {
    "n": "\n",
    "t": "\t",
    "r": "\r",
    "0": "\0",
    "a": "\a",
    "e": "\x1b",
    "f": "\f",
    "b": "\b",
}
_ESCAPE = re.compile(r"\\(x\{[\da-fA-F]+\}|x[\da-fA-F]{1,2}|.)", re.DOTALL)
_INTERPOLATED = re.compile(r"(?<!\\)(?:\\\\)*[$@][\w{:]")
_MAX_DEPTH = 100
_MAX_ARGUMENTS = 1000
# how one element of a variable begins, after its name
_ELEMENT = {"@": r"\[", "%": r"\{"}
# what the VM works out
_CALCULATIONS = frozenset(
    [
        *("grep", "sort", "reverse", "sprintf", "join", "lc", "uc", "lcfirst", "ucfirst"),
        *("length", "substr", "int", "abs", "sin", "cos", "sqrt", "atan2", "exp", "log", "hex"),
    ]
)
_TOPIC = "main::_"
_OPERATOR = re.compile(r"\*|/|\+|-(?!>)|%|x\b|\?|&&|\|\||==|!=|[<>]=?")
# what may start a pattern after it, and not a division
_BEFORE_PATTERN = re.compile(
    r"(?:^|[=(,;{}!~&|?:]|\b(?:and|or|not|if|unless|return|split|grep|map))\s*$"
)


def read_perl_data(source: str, before: PerlFile | None = None) -> PerlFile:
    """Return what a Perl file defines, together with what others did ``before``.

    Raises ``PerlDataError`` for anything but data.
    """
    return _Parser(source, before or PerlFile()).read()


class _Parser:
    def __init__(self, source: str, found: PerlFile) -> None:
        # nothing after this belongs to the program
        self._text = re.split(r"^__(?:END|DATA)__\s*$", source, maxsplit=1, flags=re.MULTILINE)[0]
        self._position = 0
        self._package = "main"
        self._found = found
        # variables without a value, which a BEGIN block may fill
        self._declared: set[str] = set()

    def read(self) -> PerlFile:
        while self._skip() < len(self._text):
            self._statement()
        return self._found

    # --- characters -------------------------------------------------------------------------------

    def _skip(self) -> int:
        """Go to the next character that is no space and in no comment."""
        found = _SPACE.match(self._text, self._position)
        self._position = found.end() if found else self._position
        return self._position

    def _sees(self, text: str) -> bool:
        return self._text.startswith(text, self._skip())

    def _takes(self, text: str) -> bool:
        if not self._sees(text):
            return False
        self._position += len(text)
        return True

    def _expect(self, text: str) -> None:
        if not self._takes(text):
            raise self._error(f"expected {text}")

    def _match(self, pattern: re.Pattern[str]) -> str:
        found = pattern.match(self._text, self._skip())
        if found is None:
            return ""
        self._position = found.end()
        return found[0]

    def _word(self, *words: str) -> str:
        """Take one of these words, if it is next."""
        found = _NAME.match(self._text, self._skip())
        if found is None or found[0] not in words:
            return ""
        self._position = found.end()
        return found[0]

    def _word_ahead(self) -> str:
        found = _NAME.match(self._text, self._skip())
        return found[0] if found else ""

    def _error(self, problem: str) -> PerlDataError:
        line = self._text.count("\n", 0, self._position) + 1
        near = self._text[self._position :].partition("\n")[0].strip()[:40]
        return PerlDataError(f"line {line}: {problem} at {near!r}")

    # --- statements ----------------------------------------------------------------------------

    def _statement(self) -> None:
        if self._takes(";"):
            return
        if self._word("package"):
            self._package = self._match(_VARIABLE)
            self._expect(";")
        elif self._word("use", "no", "require"):
            name = self._match(_VARIABLE)
            if name.startswith("Image::ExifTool::"):
                self._found.modules.append(name.removeprefix("Image::ExifTool::"))
            self._position = self._text.index(";", self._position) + 1
        elif self._word("sub"):
            self._function()
        elif self._word("BEGIN"):
            self._fill(self._position, self._block())
        elif self._word("my", "our"):
            self._declaration()
        elif self._text[self._skip()] in "%@$":
            self._assignment()
        elif name := self._match(_NAME):
            self._call(name)
        elif self._match(_NUMBER):
            # the value of the file, which tells that it was read
            self._takes(";")
        else:
            raise self._error("this is no data")

    def _function(self) -> None:
        name = self._match(_VARIABLE)
        if self._takes("("):
            self._position = self._text.index(")", self._position) + 1
        if self._takes(";"):
            return
        self._found.functions[self._full(name)] = Code(self._block())

    def _declaration(self) -> None:
        if self._takes("("):
            while not self._takes(")"):
                sign = self._text[self._position]
                self._position += 1
                self._declared.add(sign + self._match(_VARIABLE))
                self._takes(",")
            self._expect(";")
            return
        self._assignment()

    def _fill(self, start: int, source: str) -> None:
        """Run a BEGIN block that fills variables of the file, and does nothing else.

        The Perl VM runs it. It cannot reach anything but these variables, and the subroutines
        before the block.
        """
        names = sorted(name for name in self._declared if _uses(source, name))
        engine = ExpressionEngine(self._own_functions())
        references = "".join(f"\\{name}, " for name in names)
        code = f"my ({', '.join(names)}); {source}\n; return ({references}1)"
        try:
            values = engine.evaluate(code, {})
        except SafeExpressionError as error:
            self._position = start
            raise self._error(f"{error}") from error
        assert isinstance(values, list)
        for name, value in zip(names, values, strict=False):
            full = self._full(name[1:])
            if isinstance(value, ScalarReferenceValue):
                self._found.scalars[full] = _item_of(value.value)
            elif isinstance(item := _item_of(value), dict):
                self._found.hashes[full] = item
            elif isinstance(item, list):
                self._found.lists[full] = item

    def _own_functions(self) -> FunctionRegistry:
        registry = FunctionRegistry()
        engine = ExpressionEngine(registry, variables=["_"])

        def call(source: str, arguments: list[ExternalValue]) -> ExternalValue:
            value = engine.evaluate(source, {"@_": arguments})
            values = value if isinstance(value, list) else [value]
            return tuple(external_from_vm(item) for item in values)

        for name, function in self._found.functions.items():
            registry.register_list(
                name.rpartition("::")[2],
                partial(call, function.source),
                minimum_arguments=0,
                maximum_arguments=_MAX_ARGUMENTS,
            )
        return registry

    def _assignment(self) -> None:
        sign = self._text[self._position]
        self._position += 1
        name = self._full(self._match(_VARIABLE))
        keys: list[str] = []
        while sign == "$" and (self._sees("{") or self._takes("->")):
            self._expect("{")
            keys.append(self._key("}"))
            self._expect("}")
        if self._takes(";"):
            return
        self._expect("=")
        if keys:
            value = self._value()
            known = self._found.hashes.get(name)
            if known is None:
                self._found.changes.append((name, tuple(keys), value))
            else:
                _set(known, keys, value)
        elif sign == "$":
            self._found.scalars[name] = self._value()
        else:
            items = self._list()
            if sign == "@":
                self._found.lists[name] = items
            else:
                self._found.hashes[name] = self._hash(items)
        if not self._takes(";") and self._skip() < len(self._text):
            raise self._error("expected ;")

    def _list(self) -> list[PerlItem]:
        """Read what a hash or a list is set to, which nearly always is in brackets."""
        return self._items(")") if self._takes("(") else self._computed(self._skip(), is_list=True)

    def _call(self, name: str) -> None:
        """Take a call that only tells ExifTool about a table."""
        if not name.startswith("Image::ExifTool::") or not self._takes("("):
            raise self._error(f"{name} is no data")
        arguments = []
        while not self._takes(")"):
            self._expect("\\")
            self._expect("%")
            arguments.append(self._full(self._match(_VARIABLE)))
            self._takes(",")
        self._expect(";")
        self._found.calls.append((name, tuple(arguments)))

    def _full(self, name: str) -> str:
        """Return a name with its package."""
        name = name.removeprefix("::")
        if name == "_":
            return _TOPIC
        return name if "::" in name else f"{self._package}::{name}"

    # --- values -----------------------------------------------------------------------------------

    def _items(self, end: str, depth: int = 0) -> list[PerlItem]:
        """Read a list up to its end. Lists and hashes in it are spread."""
        if depth > _MAX_DEPTH:
            raise self._error("too deep")
        items: list[PerlItem] = []
        while not self._takes(end):
            if self._takes(","):
                continue
            if self._skip() >= len(self._text):
                raise self._error(f"{end} is missing")
            items += self._spread(depth)
            if not self._takes("=>") and not self._takes(",") and not self._sees(end):
                raise self._error("expected ,")
        return items

    def _spread(self, depth: int) -> list[PerlItem]:
        """Return the next items: one value, or all of a list, or a variable that is one."""
        if self._takes("("):
            return self._items(")", depth + 1)
        if self._sees("%") or self._sees("@"):
            sign = self._text[self._position]
            self._position += 1
            name = self._full(self._match(_VARIABLE))
            if sign == "@" and name in self._found.lists:
                return [*self._found.lists[name]]
            if sign == "%":
                return self._pairs(name)
            raise self._error(f"{sign}{name} is not known")
        word = self._word_ahead()
        if word == "map":
            return self._mapped()
        if word in _CALCULATIONS:
            # a list without brackets goes on after a comma
            has_brackets = self._text[self._position + len(word) :].lstrip().startswith("(")
            return self._computed(self._position, is_list=True, ends_at_comma=has_brackets)
        if self._word("qw"):
            return [*self._quoted()[0].split()]
        start = self._skip()
        value = self._value(depth)
        if self._sees(".."):
            # a range is one item of the list around it
            return self._computed(start, is_list=True, ends_at_comma=True)
        return [value]

    def _pairs(self, name: str) -> list[PerlItem]:
        """Return a hash as a list. One of ExifTool is only named, as it is not known here."""
        if (known := self._found.hashes.get(name)) is None:
            return [f"%{name}", None]
        return [item for pair in known.items() for item in pair]

    def _hash(self, items: list[PerlItem]) -> dict[str, PerlItem]:
        if len(items) % 2:
            raise self._error("a hash has a key without a value")
        result: dict[str, PerlItem] = {}
        for key, value in zip(items[::2], items[1::2], strict=True):
            if not isinstance(key, str):
                raise self._error("a key is no text")
            result.pop(key, None)
            result[key] = value
        return result

    def _key(self, end: str) -> str:
        """Read the key of a hash in brackets, where words need no quotes."""
        found = re.compile(rf"\s*(-?\w+)\s*(?={re.escape(end)})").match(self._text, self._position)
        if found is not None and not _NUMBER.fullmatch(found[1]):
            self._position = found.end()
            return found[1]
        key = self._value()
        if not isinstance(key, str):
            raise self._error("a key is no text")
        return key

    def _value(self, depth: int = 0) -> PerlItem:
        """Read a value. Texts can be joined by dots."""
        start = self._skip()
        value = self._term(depth)
        while isinstance(value, str) and self._sees(".") and not self._sees(".."):
            self._position += 1
            other = self._term(depth)
            if not isinstance(other, str):
                raise self._error("only text can be joined")
            value += other
        if isinstance(value, str) and _OPERATOR.match(self._text, self._skip()):
            return self._computed(start, is_list=False)[0]
        return value

    def _term(self, depth: int) -> PerlItem:
        if self._skip() >= len(self._text):
            raise self._error("a value is missing")
        character = self._text[self._position]
        if character in "'\"":
            return self._string(character)
        if character == "{":
            self._position += 1
            return self._hash(self._items("}", depth + 1))
        if character == "[":
            self._position += 1
            return self._items("]", depth + 1)
        if character == "\\":
            return self._reference()
        if character == "-":
            self._position += 1
            text = self._match(_NUMBER)
            return f"-{_number(text)}" if text else f"-{self._match(_NAME)}"
        if character == "$":
            return self._scalar()
        if number := self._match(_NUMBER):
            return _number(number)
        return self._named()

    def _named(self) -> PerlItem:
        """Read what starts with a word: quotes, a subroutine, or a key without quotes."""
        start = self._position
        name = self._match(_NAME)
        if not name:
            raise self._error("this is no value")
        if self._sees("=>"):
            return name
        if name in {"q", "qq"}:
            text, quote = self._quoted()
            return _unescaped(text, quote) if name == "q" else self._double(text)
        if name == "sub":
            if self._takes("("):
                self._position = self._text.index(")", self._position) + 1
            return Code(self._block())
        if name == "undef":
            return None
        if name == "__PACKAGE__":
            return self._package
        self._position = start
        raise self._error(f"{name} is no data")

    def _scalar(self) -> PerlItem:
        """Read a variable that the file has set."""
        self._position += 1
        name = self._full(self._match(_VARIABLE))
        value = self._found.scalars.get(name)
        keys: list[str] = []
        while self._sees("{") or self._takes("->"):
            self._expect("{")
            keys.append(self._key("}"))
            self._expect("}")
        if keys:
            value = self._found.hashes.get(name)
            for key in keys:
                value = value.get(key) if isinstance(value, dict) else None
        if value is None:
            raise self._error(f"${name} is not known")
        return value

    def _reference(self) -> PerlItem:
        """Read a reference to a variable or to a subroutine."""
        self._position += 1
        sign = self._text[self._skip()]
        self._position += 1
        name = self._full(self._match(_VARIABLE))
        if sign == "&":
            return self._found.functions.get(name) or Code(name=name)
        if sign == "%" and name in self._found.hashes:
            return self._found.hashes[name]
        if sign == "@" and name in self._found.lists:
            return self._found.lists[name]
        if sign == "%":
            # a hash of ExifTool, or one that comes later
            return {f"%{name}": None}
        raise self._error(f"{sign}{name} is not known")

    # --- calculations -----------------------------------------------------------------------------

    def _mapped(self) -> list[PerlItem]:
        """Read ``map { ITEMS } LIST``: the items once for each value of the list, which is $_."""
        self._word("map")
        body = self._skip() + 1
        self._block()
        self._takes(",")
        values: list[PerlItem] = []
        while self._skip() < len(self._text) and self._text[self._position] not in ";)]}":
            values += self._spread(0)
            self._takes(",")
        end, before = self._position, self._found.scalars.get(_TOPIC)
        items: list[PerlItem] = []
        for value in values:
            self._found.scalars[_TOPIC], self._position = value, body
            items += self._items("}")
        self._position = end
        self._found.scalars.pop(_TOPIC, None)
        if before is not None:
            self._found.scalars[_TOPIC] = before
        return items

    def _computed(
        self, start: int, *, is_list: bool, ends_at_comma: bool = False
    ) -> list[PerlItem]:
        """Run an expression from ``start`` in the Perl VM, which knows the texts of this file."""
        self._position = start
        source = self._expression(ends_at_comma=ends_at_comma or not is_list)
        names = set(re.findall(r"\$(\w+)", source))
        known = {name: self._found.scalars.get(self._full(name)) for name in names}
        inputs = {f"${name}": text for name, text in known.items() if isinstance(text, str)}
        topic = inputs.pop("$_", None)
        if topic is not None:
            # only "map" and the like can set it
            source, inputs["$topic"] = f"map {{ {source} }} ($topic)", topic
        engine = ExpressionEngine(
            variables=[name[1:] for name in inputs], is_scalar=not is_list and topic is None
        )
        try:
            value = engine.evaluate(source, inputs)
        except SafeExpressionError as error:
            self._position = start
            raise self._error(f"{error}") from error
        return [_item_of(item) for item in (value if isinstance(value, list) else [value])]

    def _expression(self, *, ends_at_comma: bool) -> str:
        """Return the source up to the end of an expression, and go there."""
        start, depth = self._skip(), 0
        while self._position < len(self._text):
            character = self._text[self._position]
            if self._passes_quotes(start):
                continue
            is_separator = character == "," or self._text.startswith("=>", self._position)
            if not depth and (character in ";)]}" or (is_separator and ends_at_comma)):
                break
            depth += (character in "([{") - (character in ")]}")
            self._position += 1
        return self._text[start : self._position]

    # --- quotes and code --------------------------------------------------------------------------

    def _string(self, quote: str) -> str:
        text = self._delimited(quote, quote)
        return _unescaped(text, quote) if quote == "'" else self._double(text)

    def _double(self, text: str) -> str:
        if _INTERPOLATED.search(text):
            raise self._error("a text in double quotes has a variable")
        return _ESCAPE.sub(_escaped, text)

    def _quoted(self) -> tuple[str, str]:
        """Read what follows ``q``, ``qq`` or ``qw``, and return it with its first delimiter."""
        opening = self._text[self._skip()]
        return self._delimited(opening, _CLOSING.get(opening, opening)), opening

    def _delimited(self, opening: str, closing: str) -> str:
        """Return the text between delimiters. Brackets in it have to come in pairs."""
        self._skip()
        start = position = self._position + 1
        depth = 1
        while position < len(self._text):
            character = self._text[position]
            if character == "\\":
                position += 2
                continue
            if character == closing:
                depth -= 1
                if not depth:
                    self._position = position + 1
                    return self._text[start:position]
            elif character == opening:
                depth += 1
            position += 1
        raise self._error(f"{closing} is missing")

    def _block(self) -> str:
        """Return the source of a block, without its braces."""
        self._expect("{")
        start, depth = self._position, 1
        while self._position < len(self._text):
            if self._passes_quotes(start):
                continue
            character = self._text[self._position]
            depth += (character == "{") - (character == "}")
            self._position += 1
            if not depth:
                return self._text[start : self._position - 1]
        raise self._error("} is missing")

    def _passes_quotes(self, start: int) -> bool:
        """Go behind a text in quotes, a pattern or a comment, whose brackets do not count."""
        character = self._text[self._position]
        if character in "'\"":
            self._delimited(character, character)
        elif character == "#" and self._text[self._position - 1] != "$":
            self._position = self._end_of_line()
        elif character == "/" and _BEFORE_PATTERN.search(self._text, start, self._position):
            self._delimited("/", "/")
        elif found := _QUOTE_OPERATOR.match(self._text, self._position):
            self._quote_operator(found)
        else:
            return False
        return True

    def _quote_operator(self, found: re.Match[str]) -> None:
        """Go behind a pattern or another quoted text, which may have braces that do not count."""
        self._position = found.end() - 1
        opening = found[2]
        closing = _CLOSING.get(opening, opening)
        self._delimited(opening, closing)
        if found[1] in {"s", "tr", "y"}:
            if closing == opening:
                self._position -= 1
                self._delimited(opening, closing)
            else:
                self._quoted()

    def _end_of_line(self) -> int:
        end = self._text.find("\n", self._position)
        return len(self._text) if end < 0 else end


_QUOTE_OPERATOR = re.compile(r"(?<![\w$@%&>{-])(q|qq|qw|qr|m|s|tr|y)\s*([^\w\s,;=)])")


def _set(values: dict[str, PerlItem], keys: list[str], value: PerlItem) -> None:
    for key in keys[:-1]:
        inner = values.setdefault(key, {})
        if not isinstance(inner, dict):
            raise PerlDataError(f"{key} is no hash")
        values = inner
    values[keys[-1]] = value


def _number(text: str) -> str:
    """Return a number as Perl prints it."""
    text = text.replace("_", "")
    lower = text.lower()
    if lower.startswith("0x"):
        return str(int(lower, 16))
    if lower.startswith("0b"):
        return str(int(lower, 2))
    if len(text) > 1 and text.startswith("0") and text.isdigit():
        return str(int(text, 8))
    return str(int(text)) if text.isdigit() else f"{float(text):.15g}"


def _unescaped(text: str, quote: str) -> str:
    """Return a text in single quotes. A backslash is only special before another and the quote."""
    special = {"\\", quote, _CLOSING.get(quote, quote)}
    return re.sub(
        r"\\(.)", lambda found: found[1] if found[1] in special else found[0], text, flags=re.DOTALL
    )


def _escaped(found: re.Match[str]) -> str:
    text = found[1]
    if text.startswith("x") and len(text) > 1:
        return chr(int(text.strip("x{}"), 16))
    return _ESCAPES.get(text, text)


def _item_of(value: VmValue) -> PerlItem:
    match value:
        case ArrayReferenceValue():
            return [_item_of(item) for item in value.values]
        case HashReferenceValue():
            return {str(entry.key): _item_of(entry.value) for entry in value.entries}
        case None:
            return None
        case float() if float(perl_string(value)) != value:
            return value
        case _:
            return perl_string(value)


def _uses(source: str, name: str) -> bool:
    """Return whether code uses a variable, whose name begins with its sign."""
    sign, plain = name[0], re.escape(name[1:])
    if sign == "$":
        return re.search(rf"\${plain}\b(?!\s*[\[{{])", source) is not None
    return re.search(rf"{sign}{plain}\b|\${plain}\s*{_ELEMENT[sign]}", source) is not None
