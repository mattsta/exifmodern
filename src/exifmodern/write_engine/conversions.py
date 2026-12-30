"""Turn a value that people write into the one that a file has.

Source: lib/Image/ExifTool/Writer.pl, subs ConvInv, ReverseLookup and EncodeBits.
"""

from __future__ import annotations

lazy import re
lazy from typing import Literal

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.external_functions import (
    ExternalFunctionError,
)
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ArrayReferenceValue,
    HashReferenceValue,
    VmValue,
)
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.convert import EvaluateInputs
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.expressions import (
    ExpressionError,
    evaluate,
    with_earlier_match,
)
lazy from exifmodern.table_engine.numbers import is_integer, words
lazy from exifmodern.table_engine.perl_warnings import clean_warning
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import Conversion, Lookup, PerlCode, translations
lazy from exifmodern.write_engine.functions import WRITE_CONVERSIONS
lazy from exifmodern.write_engine.lookups import key_for
lazy from exifmodern.write_engine.rules import WriteRule, code_name

# text, or a structure with its fields, or a list of these
type NewItem = str | dict[str, NewItem] | list[NewItem]
# numbers keep all their digits from one conversion to the next
type _Item = NewItem | int | float | list[_Item]
# whether a value is as it is printed, or as it is without PrintConv, or as in the file
type ValueKind = Literal["PrintConv", "ValueConv", "Raw"]

_SEPARATORS = {"PrintConv": re.compile("; ?"), "ValueConv": re.compile(" ")}
# Perl shows a number that has no logarithm with 6 digits
_LONG_NUMBER = re.compile(r"(?<=^Can't take log of )-?\d+\.\d+")
_AUTO_SPLIT = r",?\s+"
_USUAL_WORD_SIZE = 32


class PerlWarning(Exception):
    """An expression said something with ``warn``, or it failed."""


class ConversionError(Exception):
    """A value cannot be written. The name of the tag goes between the two texts.

    Without any text, the tag is left out and nobody is told. ``value`` is then what the tags get
    that are written with it.
    """

    def __init__(self, before: str, after: str = "", value: NewItem | None = None) -> None:
        super().__init__(before, after)
        self.before = before
        self.after = after
        self.value = value

    def message(self, tag: str) -> str:
        return f"{self.before}{tag}{self.after}" if self.before else ""


def run(
    session: Session, source: str, inputs: EvaluateInputs, known_texts: set[str] | None = None
) -> VmValue:
    """Evaluate an expression, or raise ``PerlWarning``.

    ``known_texts`` are those that Perl warned of before, if the value is the same variable.
    """
    session.heard = None
    try:
        value = _evaluated(session, source, inputs, known_texts)
    except ExpressionError as error:
        session.note_failure(error, source)
        message = _LONG_NUMBER.sub(lambda number: f"{float(number[0]):g}", str(error))
        raise PerlWarning(clean_warning(message)) from error
    _raise_if_heard(session)
    return value


def _evaluated(
    session: Session, source: str, inputs: EvaluateInputs, known_texts: set[str] | None = None
) -> VmValue:
    """Evaluate an expression with Perl's warnings, which the program exiftool switches on."""
    session.known_texts = set() if known_texts is None else known_texts
    uses_warnings, session.uses_warnings = session.uses_warnings, True
    try:
        return evaluate(session, with_earlier_match(source), {"$earlierMatch": "", **inputs})
    finally:
        session.uses_warnings = uses_warnings


def _raise_if_heard(session: Session) -> None:
    # an expression ends quietly with a warning that is only a line end
    if session.heard is not None:
        raise PerlWarning(clean_warning(session.heard))


def run_conversion(
    session: Session,
    conversion: str | PerlCode,
    value: _Item | None,
    inputs: EvaluateInputs,
    known_texts: set[str] | None = None,
) -> _Item | None:
    """Evaluate a conversion for one value."""
    if isinstance(conversion, PerlCode):
        source, inputs = conversion.source, {**inputs, "@_": [_scalar(value), None]}
    else:
        source, inputs = conversion, {**inputs, "$val": _scalar(value)}
    result = run(session, source, inputs, known_texts)
    if isinstance(result, ArrayReferenceValue):
        items: list[_Item] = [perl_string(item) for item in result.values]
        return items
    if isinstance(result, list):
        result = result[-1] if result else None
    return result if result is None or isinstance(result, (int, float)) else perl_string(result)


def _scalar(value: _Item | None) -> str | int | float | None:
    return value if value is None or isinstance(value, (int, float)) else as_text(value)


def as_text(value: _Item) -> str:
    """Return a value as Perl prints it, with 15 digits of a number."""
    assert not isinstance(value, (dict, list))
    return perl_string(value)


def _finished(value: _Item) -> NewItem:
    if isinstance(value, list):
        return [_finished(item) for item in value]
    return perl_string(value) if isinstance(value, (int, float)) else value


def match_input(earlier_match: tuple[str, str] | None) -> EvaluateInputs:
    """Return the variable with an earlier match for ``with_earlier_match``."""
    return {"$earlierMatch": "\0".join(earlier_match or ())}


def convert_back(
    session: Session,
    rule: WriteRule,
    value: NewItem,
    kind: ValueKind,
    want_group: str | None,
    earlier_match: tuple[str, str] | None = None,
) -> NewItem:
    """Undo PrintConv and ValueConv, or raise ``ConversionError``.

    ``earlier_match`` is what Perl's $1 and $2 have before: some expressions use it by mistake.
    """
    inputs = {"$wantGroup": want_group, **match_input(earlier_match)}
    info = rule.info
    item: _Item = value
    if isinstance(item, str) and info.has("List") and not rule.has("Struct"):
        item = _split_list(session, rule, item, want_group)
    if kind == "PrintConv":
        # one that comes from the table is only for reading
        own = info.print_conv if "PrintConv" in info.properties else None
        undo = _Step(session, rule, "PrintConv", own, rule.print_inverse, inputs)
        item = undo(item)
    if kind != "Raw":
        undo = _Step(session, rule, "ValueConv", info.value_conv, rule.value_inverse, inputs)
        item = undo(item)
    if isinstance(item, str) and info.has("RawJoin") and info.has("List"):
        parts = words(item)
        return [*parts] if len(parts) > 1 else item
    return _finished(item)


def _split_list(session: Session, rule: WriteRule, value: str, want_group: str | None) -> _Item:
    separator = rule.text("AutoSplit")
    if separator == "1":
        separator = _AUTO_SPLIT
    separator = separator or str(session.option("ListSplit") or "")
    if not separator or want_group == "":
        return value
    parts = re.split(separator, value)
    return [*parts] if len(parts) > 1 else parts[0]


@dataclass(frozen=True, slots=True)
class _Step:
    """Undoes one of the conversions, for each part of a value if there are more."""

    session: Session
    rule: WriteRule
    kind: Literal["PrintConv", "ValueConv"]
    conversion: Conversion | None
    inverse: Conversion | None
    inputs: EvaluateInputs

    def __call__(self, value: _Item) -> _Item:
        conversion, inverse = self.conversion, self.inverse
        if (conversion is None and inverse is None) or isinstance(value, dict):
            return value
        if isinstance(value, list):
            return [self._undo(item, index) for index, item in enumerate(value)]
        if not isinstance(conversion, list) and not isinstance(inverse, list):
            return self._undo(value, 0)
        parts: list[str | None] = [*_SEPARATORS[self.kind].split(as_text(value))]
        while parts and not parts[-1]:
            # Perl drops what is empty at the end
            parts.pop()
        # without any part, it still converts one that is not there
        parts = parts or [None]
        converted = [self._undo(part, index) for index, part in enumerate(parts)]
        if self.rule.info.has("List"):
            return converted
        return " ".join(map(as_text, converted))

    def _undo(self, value: _Item | None, index: int) -> _Item:
        if isinstance(value, (dict, list)):
            return value
        session = self.session
        conversion, inverse = _part(self.conversion, index), _part(self.inverse, index)
        kind = self.kind
        if isinstance(inverse, (str, PerlCode)) and inverse:
            try:
                result = run_inverse(session, self.rule, f"{kind}Inv", inverse, value, self.inputs)
            except PerlWarning as warning:
                before = f"{warning} in " if str(warning) else ""
                raise ConversionError(before, f" ({kind}Inv)") from warning
            if result is None:
                raise ConversionError("Error converting value for ", f" ({kind}Inv)")
            return result
        # an inverse that is there but undefined keeps the lookup from being used
        is_open = not self.rule.says(f"{kind}Inv") or isinstance(self.inverse, list)
        if isinstance(conversion, Lookup) and is_open:
            if value is None:
                raise ConversionError("Can't convert ", f" (not in {kind})")
            return self._undo_lookup(conversion, as_text(value))
        if conversion is not None and not self.rule.write_also:
            raise ConversionError("Can't convert value for ", f" (no {kind}Inv)")
        return "" if value is None else value

    def _undo_lookup(self, lookup: Lookup, value: str) -> str:
        session, rule = self.session, self.rule
        lookup = _translated(session, rule, lookup) if self.kind == "PrintConv" else lookup
        session.heard = None
        if lookup.bits is not None:
            bits, problem = encode_bits(
                value,
                lookup.bits,
                rule.number("BitsPerWord") or rule.info.number("BitsPerWord"),
                rule.number("BitsTotal") or rule.info.number("BitsTotal"),
            )
            if bits is not None:
                return bits
            found, _ = reverse_lookup(session, value, lookup, self.inputs)
            if found is None and problem:
                raise ConversionError("Can't encode ", f" ({problem})")
            if found is not None:
                return found
        found, is_ambiguous = reverse_lookup(session, value, lookup, self.inputs)
        if found is None:
            problem = "matches more than one " if is_ambiguous else "not in "
            if session.heard is not None:
                said = clean_warning(session.heard)
                raise ConversionError("Can't convert ", f" ({said[:1].lower()}{said[1:]})")
            raise ConversionError("Can't convert ", f" ({problem}{self.kind})")
        return found


def run_inverse(
    session: Session,
    rule: WriteRule,
    key: str,
    inverse: str | PerlCode,
    value: _Item | None,
    inputs: EvaluateInputs,
) -> _Item | None:
    """Undo a conversion of a tag by its property ``key``, or raise ``PerlWarning``."""
    port = WRITE_CONVERSIONS.get(code_name(rule, key, inverse))
    if port is None:
        return run_conversion(session, inverse, value, inputs)
    session.heard = None
    try:
        result = port(session, "" if value is None else as_text(value), None)
    except ExternalFunctionError as error:
        raise PerlWarning(str(error)) from error
    _raise_if_heard(session)
    if isinstance(result, list):
        items: list[_Item] = [*result]
        return items
    return result


def _part(conversion: Conversion | None, index: int) -> Conversion | None:
    if not isinstance(conversion, list):
        return conversion
    return conversion[index] if index < len(conversion) else None


def _translated(session: Session, rule: WriteRule, lookup: Lookup) -> Lookup:
    """Return a lookup with the words of the language that is set."""
    language = str(session.option("Lang") or "")
    entry = translations(language).get(rule.info.name) if language else None
    if entry is None:
        return lookup
    words = entry.values
    return Lookup(
        entries={key: words.get(text, text) for key, text in lookup.entries.items()},
        bits=None
        if lookup.bits is None
        else {key: words.get(text, text) for key, text in lookup.bits.items()},
        other=lookup.other,
    )


def reverse_lookup(
    session: Session, value: str, lookup: Lookup, inputs: EvaluateInputs
) -> tuple[str | None, bool]:
    """Return the key of a text, and whether more than one could be meant.

    The lookup may have a subroutine for texts that it does not have.
    """
    key, is_ambiguous = key_for(value, lookup.entries)
    if key is not None or lookup.other is None:
        return key, is_ambiguous
    if port := WRITE_CONVERSIONS.get(lookup.other.name):
        found_key = port(session, value, lookup)
        assert not isinstance(found_key, list)
        return None if found_key is None else as_text(found_key), is_ambiguous
    inputs = {**inputs, "@_": [value, 1, lookup.reference]}
    try:
        found = _evaluated(session, lookup.other.source, inputs)
    except ExpressionError as error:
        session.note_failure(error, lookup.other.source)
        raise ConversionError(f"{clean_warning(str(error))} for ") from error
    assert not isinstance(found, HashReferenceValue)
    result = found[-1] if isinstance(found, list) and found else found
    if result is None or isinstance(result, list):
        return None, is_ambiguous
    return perl_string(result), is_ambiguous


def encode_bits(
    value: str, names: dict[str, str] | None, word_size: int = 0, count: int = 0
) -> tuple[str | None, str]:
    """Return the numbers for the names of bits, or ``None`` and what is wrong."""
    word_size = word_size or _USUAL_WORD_SIZE
    count = count or word_size
    words = [0] * ((count + word_size - 1) // word_size)
    if value == "(none)":
        return " ".join(map(str, words)), ""
    parts = [part for part in re.split(r"\s*,\s*", value)]
    while parts and not parts[-1]:
        parts.pop()
    for part in parts:
        bit: str | None = part
        if names is not None:
            bit, _ = key_for(part, names)
            if bit is None and (numbered := re.search(r"\[(\d+)\]", part, re.ASCII)):
                bit = numbered[1]
            if bit is None:
                return None, f"no match for '{part}'" if len(parts) > 1 else ""
        if bit is None or not is_integer(bit) or int(bit) >= count:
            is_number = bit is not None and is_integer(bit)
            return None, "bit number too high" if is_number else "not an integer"
        words[int(bit) // word_size] |= 1 << int(bit) % word_size
    return " ".join(map(str, words)), ""
