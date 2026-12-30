"""The warnings that Perl gives for text that is not a number, and for values that are not there.

The program ``exiftool`` switches them on, and where it writes values, a warning means that a value
is refused: "Argument "x" isn't numeric in multiplication (*)". The VM does not have them, so a
program gets instructions that check the operands before they are used.
"""

from __future__ import annotations

lazy import re
lazy from collections.abc import Iterator, Sequence
lazy from copy import replace
lazy from dataclasses import field
lazy from typing import Literal

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.external_functions import (
    ExternalValue,
)
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression import (
    bytecode as bc,
)
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression import (
    pack_template,
)
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import to_integer

# what a check looks for: numbers, or only values that are there
type _Check = Literal["number", "bits", "negation", "text", "digits", "sprintf", "pack"]

# the function that a program calls
WARNING_CHECK = "warnings::check"
_NUMBER = re.compile(
    r"\s*[+-]?(?:(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?|inf(?:inity)?|nan)\s*", re.ASCII | re.IGNORECASE
)
_NAME = re.compile(r"([$@]\w+)(?:\.\d+)?", re.ASCII)
_DIRECTIVE = re.compile(
    r"%[ +\-0#]*(?:(\*)|\d+)?(?:\.(?:(\*)|\d*))?(?:hh|ll|[hlqLV])?([%csduioxXbBeEfFgGaA])"
)
_HEXADECIMAL = re.compile(r"(?:0?x)?[\da-f_]*", re.ASCII | re.IGNORECASE)
_LONGEST_SHOWN = 56
_ESCAPES = {"\n": "\\n", "\r": "\\r", "\f": "\\f", "\\": "\\\\", "\0": "\\0"}
_BYTE_RANGES = {"C": range(256), "c": range(-128, 128)}
_TEXT_CODES = "aAZbBhH"

_ARITHMETIC = {
    "add": "addition (+)",
    "sub": "subtraction (-)",
    "mul": "multiplication (*)",
    "div": "division (/)",
    "mod": "modulus (%)",
    "pow": "exponentiation (**)",
}
_BITWISE = {
    "bit_and": "bitwise and (&)",
    "bit_or": "bitwise or (|)",
    "bit_xor": "bitwise xor (^)",
    "shift_left": "left bitshift (<<)",
    "shift_right": "right bitshift (>>)",
}
_COMPARISONS = {
    "num_eq": "numeric eq (==)",
    "num_ne": "numeric ne (!=)",
    "num_cmp": "numeric comparison (<=>)",
    "lt": "numeric lt (<)",
    "le": "numeric le (<=)",
    "gt": "numeric gt (>)",
    "ge": "numeric ge (>=)",
    "str_cmp": "string comparison (cmp)",
}
_SAME_AS = "="
# Perl does not say which item of an array it is if there is none in its place
_WITHIN = "within "
_CONCATENATION = "concatenation (.) or string"


def clean_warning(text: str) -> str:
    """Return a message without the place in the Perl code. Source: sub CleanWarning."""
    return text.partition(" at ")[0].rstrip().removesuffix(".")


# --- instructions ----------------------------------------------------------------------------


def add_warnings(program: bc.SafeExpressionProgram) -> bc.SafeExpressionProgram:
    """Return a program that also tells what Perl would warn of."""
    return replace(program, instructions=_Writer().block(program.instructions))


@dataclass(slots=True)
class _Writer:
    """Puts checks before the instructions of a program."""

    # what made the value of a register
    _sources: dict[str, bc.VmInstruction] = field(default_factory=dict)
    # the parts of texts that are put together, by the registers that have the parts so far
    _chains: dict[str, list[str]] = field(default_factory=dict)
    _inner_parts: set[str] = field(default_factory=set)
    # the registers with patterns that have variables
    _patterns: set[str] = field(default_factory=set)
    # arrays whose length is set, so that there may be nothing where an item belongs
    _resized: set[str] = field(default_factory=set)

    def block(self, instructions: Sequence[bc.VmInstruction]) -> list[bc.VmInstruction]:
        result: list[bc.VmInstruction] = []
        self._inner_parts |= {
            later.left for later in instructions if isinstance(later, bc.StringConcat)
        }
        for later in instructions:
            match later:
                case (
                    bc.RegexMatch(pattern_register=str(register))
                    | bc.RegexMatchList(pattern_register=str(register))
                    | bc.RegexSubstitute(pattern_register=str(register))
                ):
                    self._patterns.add(register)
                case bc.ListResize(array=array):
                    self._resized.add(array)
        for instruction in instructions:
            result += self._checks(instruction)
            result.append(self._with_checks_inside(instruction))
            match instruction:
                case (
                    bc.LoadConst(target=target)
                    | bc.LoadInput(target=target)
                    | bc.LoadIndex(target=target)
                    | bc.LoadCapture(target=target)
                    | bc.FlattenList(target=target)
                    | bc.NumericBinary(target=target)
                    | bc.UnaryNumericCall(target=target)
                    | bc.Compare(target=target)
                    | bc.ListLength(target=target)
                    | bc.HashLength(target=target)
                    | bc.ElementExists(target=target)
                    | bc.LoadContainer(target=target, use="count")
                    | bc.StringConcat(target=target)
                    | bc.InterpolateString(target=target)
                    | bc.JoinString(target=target)
                    | bc.LazyTruthyOr(target=target)
                ):
                    self._sources[target] = instruction
        return result

    def _with_checks_inside(self, instruction: bc.VmInstruction) -> bc.VmInstruction:
        match instruction:
            # not together, because the type of replace() is that of a single class
            case bc.LazyTernary():
                return replace(
                    instruction,
                    true_instructions=self.block(instruction.true_instructions),
                    false_instructions=self.block(instruction.false_instructions),
                )
            case bc.Branch():
                return replace(
                    instruction,
                    true_instructions=self.block(instruction.true_instructions),
                    false_instructions=self.block(instruction.false_instructions),
                )
            case bc.LazyTruthyAnd():
                return replace(
                    instruction, right_instructions=self.block(instruction.right_instructions)
                )
            case bc.LazyTruthyOr():
                return replace(
                    instruction, right_instructions=self.block(instruction.right_instructions)
                )
            case bc.LazyDefinedOr():
                return replace(
                    instruction, right_instructions=self.block(instruction.right_instructions)
                )
            case bc.WhileLoop():
                return replace(
                    instruction,
                    condition_instructions=self.block(instruction.condition_instructions),
                    body_instructions=self.block(instruction.body_instructions),
                    step_instructions=self.block(instruction.step_instructions),
                )
            case bc.ForEach():
                return replace(
                    instruction, body_instructions=self.block(instruction.body_instructions)
                )
            case bc.MapList():
                return replace(
                    instruction, item_instructions=self.block(instruction.item_instructions)
                )
            case bc.GrepList():
                return replace(
                    instruction, item_instructions=self.block(instruction.item_instructions)
                )
            case bc.SortByBlock():
                return replace(
                    instruction, order_instructions=self.block(instruction.order_instructions)
                )
            case bc.EvalBlock():
                return replace(instruction, instructions=self.block(instruction.instructions))
            case bc.RegexSubstitute():
                return replace(
                    instruction,
                    replacement_instructions=self.block(instruction.replacement_instructions),
                )
        return instruction

    def _checks(self, instruction: bc.VmInstruction) -> list[bc.VmInstruction]:
        """Return the instructions for the operands of one."""
        match instruction:
            case bc.NumericBinary(left=left, operator=operator, right=right):
                # Perl converts the operand on the right first
                return self._check("number", _ARITHMETIC[operator], right, left)
            case bc.BitwiseBinary(left=left, operator=operator, right=right):
                has_number = self._is_number(left) or self._is_number(right)
                is_numeric = has_number or operator.startswith("shift")
                kind: _Check = "number" if is_numeric else "bits"
                return self._check(kind, _BITWISE[operator], right, left)
            case bc.Compare(left=left, operator=operator, right=right):
                name = _COMPARISONS.get(operator) or operator.replace("str_", "string ")
                is_text = operator.startswith("str_")
                return self._check("text" if is_text else "number", name, right, left)
            case bc.NumericUnary(operator="neg", value=value):
                return self._check("negation", "negation (-)", value)
            case bc.StringConcat(target=target, left=left, right=right):
                # Perl puts all parts together at once, after it has calculated them
                parts = self._chains[target] = [*self._chains.get(left, [left]), right]
                is_inner = target in self._inner_parts
                return [] if is_inner else self._check("text", _CONCATENATION, *parts)
            case bc.InterpolateString(target=target, segments=segments):
                values = [
                    part.value for part in segments if isinstance(part, bc.InterpolationValue)
                ]
                name = _CONCATENATION if len(segments) > 1 else "string"
                if target in self._patterns:
                    name = "regexp compilation"
                return self._check("text", name, *values)
            case bc.JoinString(value=value):
                return self._check_list("text", "join or string", None, value)
            case bc.StringRepeat(value=value, count=count):
                return [
                    *self._check("number", "repeat (x)", count),
                    *self._check("text", "repeat (x)", value),
                ]
            case bc.RegexMatch(value=value) | bc.RegexMatchList(value=value):
                return self._check("text", "pattern match (m//)", value)
            case bc.RegexSubstitute(value=value):
                return self._check("text", "substitution (s///)", value)
            case bc.Transliterate(value=value):
                return self._check("text", "transliteration (tr///)", value)
            case bc.SplitString(value=value):
                return self._check("text", "split", value)
            case bc.UnaryNumericCall(function=function, value=value):
                return self._check("number", function, value)
            case bc.UnaryScalarCall(function="hex", value=value):
                return self._check("digits", "hex", value)
            case bc.UnaryScalarCall(function="chr", value=value):
                return self._check("number", "chr", value)
            case bc.UnaryScalarCall(
                function=("lc" | "uc" | "ord" | "lcfirst" | "ucfirst") as function, value=value
            ):
                return self._check("text", function, value)
            case bc.Sprintf(values=values, template=template, template_register=None):
                return self._check_list("sprintf", "sprintf", template, *values)
            case bc.PackBinary(values=values, template=template, template_register=None):
                return self._check_list("pack", "pack", template, *values)
        return []

    def _check(self, kind: _Check, operation: str, *operands: str) -> list[bc.VmInstruction]:
        others = [name for name in operands if not self._is_sure(name, kind)]
        is_only = sum(not self._is_constant(name) for name in operands) == 1
        names = [self._shown(name, is_only=is_only) for name in others]
        return _call([kind, operation, *names], [bc.ExternalScalarArgument(n) for n in others])

    def _check_list(
        self, kind: _Check, operation: str, template: str | None, *operands: str
    ) -> list[bc.VmInstruction]:
        source = self._sources.get(operands[0]) if len(operands) == 1 else None
        array = operands[0] if operands else ""
        if isinstance(source, bc.FlattenList) and len(source.values) == 1:
            array = source.values[0]
        name = _NAME.fullmatch(array)
        shown = f"${name[1][1:]}" if name is not None and name[1].startswith("@") else ""
        if name is not None and array in self._resized:
            shown = f"{_WITHIN}{name[1]}"
        arguments = [bc.ExternalVariadicArgument(operand) for operand in operands]
        return _call([kind, operation, template or "", shown], arguments)

    def _is_constant(self, register: str) -> bool:
        source = self._sources.get(register)
        return isinstance(source, bc.LoadConst) and source.value is not None

    def _is_sure(self, register: str, kind: _Check) -> bool:
        """Whether a value cannot be a reason for a warning, so that nothing has to be checked."""
        match self._sources.get(register):
            case bc.LoadConst():
                return self._is_constant(register) and self._is_right(register, kind)
            case bc.NumericBinary() | bc.UnaryNumericCall() | bc.Compare():
                return True
            # the number of items, or whether there is one
            case bc.ListLength() | bc.HashLength() | bc.LoadContainer() | bc.ElementExists():
                return True
            case bc.StringConcat() | bc.InterpolateString() | bc.JoinString():
                return kind == "text"
        return False

    def _is_right(self, register: str, kind: _Check) -> bool:
        """Whether a constant is what an instruction expects, unlike "12 mm" for a number."""
        source = self._sources.get(register)
        assert isinstance(source, bc.LoadConst)
        is_text = isinstance(source.value, str) and kind in {"number", "negation"}
        return not is_text or _NUMBER.fullmatch(str(source.value)) is not None

    def _is_number(self, register: str) -> bool:
        source = self._sources.get(register)
        return isinstance(source, bc.LoadConst) and isinstance(source.value, (int, float))

    def _shown(self, register: str, *, is_only: bool) -> str:
        """Return the name that Perl gives a value that is not there, or an empty string.

        It has a name for an item of a list only where nothing else could be meant.
        """
        if name := _NAME.fullmatch(register):
            return name[1]
        match self._sources.get(register):
            case bc.LoadInput(name=text) if text.startswith("$"):
                return text
            case bc.LoadCapture(group=group):
                return f"${group}"
            case bc.LazyTruthyOr(left=left) if name := _NAME.fullmatch(left):
                # Perl does not name it, but it is the same variable
                return f"{_SAME_AS}{name[1]}"
            case bc.LoadIndex(source=source, index=index) if is_only:
                array = self._sources.get(source)
                name = _NAME.fullmatch(array.name if isinstance(array, bc.LoadInput) else source)
                return f"${name[1][1:]}[{index}]" if name is not None else ""
        return ""


def _call(about: list[str], values: Sequence[bc.ExternalCallArgument]) -> list[bc.VmInstruction]:
    if not values:
        return []
    return [
        bc.LoadConst("%about", [*about]),
        bc.ExternalFunctionCall(
            "%warned", WARNING_CHECK, [bc.ExternalVariadicArgument("%about"), *values]
        ),
    ]


# --- checks while a program runs ---------------------------------------------------------------


def warning_for(values: list[ExternalValue], known_texts: set[str]) -> str | None:
    """Return the last warning for some operands. Their check, operation and names come first.

    Perl remembers the number that it took a text for, and does not warn of it again.
    """
    kind, operation = map(str, values[:2])
    rest = values[2:]
    match kind:
        case "sprintf":
            return _format_warning(str(rest[0]), rest[2:])
        case "pack":
            return _pack_warning(str(rest[0]), rest[2:])
    if operation == "join or string":
        missing = [index for index, value in enumerate(rest[2:]) if value is None]
        item = f"{rest[1]}[{missing[-1]}]" if missing and rest[1] else ""
        if item.startswith(_WITHIN):
            item = str(rest[1])
        return _missing(item, operation) if missing else None
    count = len(rest) // 2
    operands = rest[count:]
    if kind == "bits" and all(value is None or isinstance(value, str) for value in operands):
        # neither is a number, so Perl works on the characters
        kind = "text"
    warning = None
    for shown, value in zip(map(str, rest[:count]), operands, strict=True):
        # the same text in another variable is news, but only some operands tell which that is
        is_hidden, name = shown.startswith(_SAME_AS), shown.removeprefix(_SAME_AS)
        known = f"{name} {value}" if is_hidden else value
        if kind != "digits" and isinstance(value, str) and known in known_texts:
            continue
        found = _warning(kind, operation, "" if is_hidden else name, value)
        if found and isinstance(value, str):
            known_texts |= {value, f"{name} {value}"}
        warning = found or warning
    return warning


def _warning(kind: str, operation: str, name: str, value: ExternalValue) -> str | None:
    if value is None:
        return _missing(name, operation)
    if not isinstance(value, str) or kind == "text":
        return None
    if kind == "digits":
        return _digit_warning(value)
    if kind == "negation" and re.match(r"[A-Za-z_+-]", value):
        # Perl changes the sign in the text
        return None
    return None if _NUMBER.fullmatch(value) else _not_numeric(value, operation)


def _missing(name: str, operation: str) -> str:
    return f"Use of uninitialized value {name + ' ' if name else ''}in {operation}"


def _not_numeric(value: str, operation: str) -> str:
    """Return the warning for a text, which Perl shows with 56 characters at most."""
    shown = ""
    for index, character in enumerate(value):
        if len(shown) >= _LONGEST_SHOWN:
            shown += "..." if index < len(value) else ""
            break
        code = ord(character)
        if code >= 0xA0:
            shown += character
            continue
        if code >= 0x80:
            shown += "M-"
            character = chr(code & 0x7F)
        if character in _ESCAPES:
            shown += _ESCAPES[character]
        elif " " <= character <= "~":
            shown += character
        else:
            shown += f"^{chr(ord(character) ^ 0x40)}"
    return f'Argument "{shown}" isn\'t numeric in {operation}'


def _digit_warning(value: str) -> str | None:
    found = _HEXADECIMAL.match(value)
    end = found.end() if found is not None else 0
    if end < len(value):
        return f"Illegal hexadecimal digit '{value[end]}' ignored"
    digits = value[:end].lower().removeprefix("0x").removeprefix("x").lstrip("0")
    if len(digits) > 16:
        return "Hexadecimal number > 0xffffffff non-portable"
    return "Hexadecimal number > 0xffffffff non-portable" if len(digits) > 8 else None


def _format_warning(template: str, values: list[ExternalValue]) -> str | None:
    warning, index = None, 0
    for directive in _DIRECTIVE.finditer(template):
        if directive[3] == "%":
            continue
        kind = "text" if directive[3] in "cs" else "number"
        # a star stands for a number that is an argument, too
        for wanted in [*("number" for star in directive.group(1, 2) if star), kind]:
            if index >= len(values):
                warning = "Missing argument in sprintf"
            else:
                warning = _warning(wanted, "sprintf", "", values[index]) or warning
            index += 1
    return "Redundant argument in sprintf" if index < len(values) else warning


def _pack_warning(template: str, values: list[ExternalValue]) -> str | None:
    warning, rest = None, values[::-1]
    for item in _pack_items(pack_template.parse_pack_template(template), rest):
        is_text = item.code in _TEXT_CODES
        count = 1 if is_text or item.count is None else item.count
        takes_all = item.repeat_all and not is_text
        for value in [rest.pop() for _ in range(len(rest) if takes_all else count) if rest]:
            kind = "text" if is_text else "number"
            warning = _warning(kind, "pack", "", value) or warning
            allowed = _BYTE_RANGES.get(item.code)
            if allowed and isinstance(value, (str, int, float)):
                if to_integer(value) not in allowed:
                    warning = f"Character in '{item.code}' format wrapped in pack"
    return warning


def _pack_items(
    parts: Sequence[pack_template.TemplatePart], rest: list[ExternalValue]
) -> Iterator[pack_template.TemplateItem]:
    """Yield the parts of a template that take values, for a group as often as it repeats."""
    for part in parts:
        if isinstance(part, pack_template.TemplateGroup):
            for _ in range(len(rest) if part.repeat_all else part.count or 1):
                if rest:
                    yield from _pack_items(part.items, rest)
        elif part.code not in pack_template.SKIP_CODES:
            yield part
