"""Run the Perl expressions in tag tables."""

from __future__ import annotations

lazy import re
lazy from collections.abc import Callable
lazy from contextvars import ContextVar
lazy from functools import cache
lazy from typing import Protocol

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm import safe_expression_vm
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.disassembler import (
    walk_instructions,
)
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.errors import (
    SafeExpressionCompileError,
    SafeExpressionVmError,
)
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.policy import ExecutionPolicy
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ArrayReferenceValue,
    ContextUpdate,
    ExternalFunctionCall,
    HashReferenceEntry,
    HashReferenceValue,
    LoadContextPath,
    LoadInput,
    SafeExpressionProgram,
    StaticContextPathSegment,
    VmScalar,
    VmValue,
)
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.facade import (
    compile_safe_expression_or_raise,
)
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.convert import (
    EvaluateInputs,
    normalize_inputs,
)
lazy from exifmodern.safe_expression.vm import _AMBIENT_INPUTS as AMBIENT_INPUTS
lazy from exifmodern.table_engine.functions import engine_functions
lazy from exifmodern.table_engine.perl_warnings import add_warnings
lazy from exifmodern.table_engine.programs import find_program
lazy from exifmodern.table_engine.tables import PerlData, package_variable, package_variables
lazy from exifmodern.table_engine.values import ByteOrder, FileData
lazy from exifmodern.write_engine.functions import WRITE_FUNCTIONS

# Variables that ExifTool has in scope where it evaluates parts of a tag table, besides
# those the compiler knows. "_" stands for a subroutine's arguments, @_, and for $_.
_VARIABLES = (
    *("_", "base", "count", "dataPos", "dataPt", "dirData", "dirStart", "entry", "pos"),
    *("size", "start", "subdirStart", "tagID", "valEnd", "valuePtr", "varSize", "wFlag"),
    # where values are written
    *("wantGroup", "earlierMatch"),
)
# Some code calls the ExifTool object $et instead of $self.
_OBJECT_ALIAS_RE = re.compile(r"\$et\b")
# Perl calls a method without arguments when there are no parentheses.
# this changes its first argument, which a function of ours cannot do
_SHIFT_IN_PLACE_RE = re.compile(r"(?<![\w:=])(?<!= )ShiftTime\((\$\w+), ")
_BARE_METHOD_RE = re.compile(r"(\$self->[A-Z]\w+)(?=\s*(?:if\b|unless\b|[;,)?:]))")
# ExifTool's text is bytes, so \w and uc do not know letters outside ASCII
_POLICY = ExecutionPolicy(max_steps=2_000_000, max_string_length=64_000_000, byte_strings=True)
_OBJECT = "$$self"
_REQUIRED_FILE_RE = re.compile(r"""\brequire\s+(["'])[^"']*\1\s*;""")
# what only the source of a subroutine has
_ARGUMENTS_RE = re.compile(r"@_|\$_\[")
# before an expression that also gives Perl's own warnings
USE_WARNINGS = "use warnings;\n"


class ExpressionError(Exception):
    """An expression failed or uses something that is not supported."""


class ExpressionContext(Protocol):
    """The parts of the reading session that expressions use as ``$self``."""

    @property
    def byte_order(self) -> ByteOrder: ...

    def field(self, path: tuple[str, ...]) -> VmScalar: ...

    def all_fields(self) -> HashReferenceValue: ...

    def update_field(self, path: list[str], value: VmValue) -> None: ...

    # what the methods of the ExifTool object need

    @property
    def file(self) -> FileData | None: ...

    def text(self, name: str) -> str: ...

    def option(self, name: str) -> str | int | None: ...

    def set_option(self, name: str, value: str | None) -> str | int | None: ...

    def group_of_tag(self, key: str, family: int) -> str: ...

    def lens_types(self) -> dict[str, str] | None: ...

    def warn(self, message: str, minor: int = 0) -> bool: ...

    # what Perl's own function warn said last
    heard: str | None
    # whether Perl also warns of text that is not a number, and of values that are not there
    uses_warnings: bool
    # those that Perl warned of in the expression that is running
    known_texts: set[str]
    # End and EndDir, if a condition of the user called them
    called_ends: set[str]
    new_value_of: Callable[[str], str | None] | None
    write_image: Callable[[str, list[str]], str] | None

    def warn_if_validating(self, message: str, minor: int = 0) -> None: ...

    def shown_date(self, text: str, pattern: str = "") -> str | None: ...

    def valid_image(self, data: str, key: str) -> str | None: ...

    def override_file_type(
        self, file_type: str, mime_type: str = "", usual: str | None = None
    ) -> None: ...

    def set_priority_directory(self) -> None: ...

    def add_extra_tag(self, name: str, value: VmValue) -> str | None: ...

    def value_of(self, key: str, *, is_printed: bool = False) -> VmValue: ...

    def key_of(self, request: str) -> str: ...

    def video_matrix(self) -> str: ...

    @property
    def document_count(self) -> int: ...

    def raw_value_in_document(self, name: str, number: int, group1: str = "") -> VmValue: ...

    @property
    def units(self) -> VmValue: ...


CURRENT_CONTEXT: ContextVar[ExpressionContext] = ContextVar("exifmodern_table_engine_session")


@dataclass(frozen=True, slots=True)
class Expression:
    """A compiled expression with the fields of ``$self`` and package data it reads."""

    program: SafeExpressionProgram
    fields: tuple[tuple[str, tuple[str, ...]], ...]
    object_fields: tuple[str, ...]
    package_data: tuple[str, ...]
    needs_object: bool
    is_for_writing: bool


@cache
def compiled(source: str) -> Expression | str:
    """Return the compiled expression, or the reason it is not supported."""
    return find_program(source) or compile_expression(source)


def with_result(source: str, variable: str) -> str:
    """Return an expression whose value is what ``source`` leaves in a variable."""
    return f"{source};\n{variable}"


def with_earlier_match(source: str) -> str:
    """Return an expression that has the $1 and $2 of a match before it, as in Perl.

    Some expressions use them although their own match may fail. ``$earlierMatch`` has both, with
    a null character between them.
    """
    uses_match = "$1" in source or "$2" in source
    return f"$earlierMatch =~ /(.*)\\0(.*)/s;\n{source}" if uses_match else source


def _in_our_words(code: str) -> str:
    """Change what the VM cannot do as ExifTool writes it."""
    # files of ExifTool are always there
    code = _REQUIRED_FILE_RE.sub("", code)
    code = _BARE_METHOD_RE.sub(r"\1()", _OBJECT_ALIAS_RE.sub("$self", code))
    return _SHIFT_IN_PLACE_RE.sub(r"\1 = ShiftTime(\1, ", code)


def compile_expression(source: str) -> Expression | str:
    """Compile an expression, or return the reason it is not supported."""
    code = source.removeprefix(USE_WARNINGS)
    try:
        program = compile_safe_expression_or_raise(
            _in_our_words(code),
            engine_functions(for_writing=True),
            variables=_VARIABLES,
            # ExifTool assigns the result of an expression to a scalar. A subroutine may be
            # called for a list.
            is_scalar=_ARGUMENTS_RE.search(code) is None,
        )
    except SafeExpressionCompileError as error:
        return str(error).partition("\n")[0]
    if code != source:
        program = add_warnings(program)
    fields: dict[str, tuple[str, ...]] = {}
    roots: dict[str, None] = {}
    packages: dict[str, None] = {}
    needs_object = is_for_writing = False
    for instruction in walk_instructions(program):
        if isinstance(instruction, LoadInput):
            needs_object |= instruction.name == "$self"
        if isinstance(instruction, ExternalFunctionCall):
            is_for_writing |= instruction.function in WRITE_FUNCTIONS
        if not isinstance(instruction, LoadContextPath):
            continue
        keys = [
            segment.value
            for segment in instruction.segments
            if isinstance(segment, StaticContextPathSegment)
        ]
        if instruction.namespace != _OBJECT:
            name = instruction.namespace.lstrip("$")
            if name not in package_variables():
                return f"Unknown package variable: {instruction.namespace}"
            packages[name] = None
        elif len(keys) == len(instruction.segments):
            fields[_OBJECT + "".join(f"{{{key}}}" for key in keys)] = tuple(keys)
        elif isinstance(instruction.segments[0], StaticContextPathSegment):
            roots[instruction.segments[0].value] = None
        else:
            needs_object = True
    return Expression(
        program,
        tuple(fields.items()),
        tuple(roots),
        tuple(packages),
        needs_object,
        is_for_writing,
    )


@cache
def _package_value(name: str) -> HashReferenceValue | VmScalar:
    return perl_value(package_variable(name))


def perl_value(data: PerlData) -> HashReferenceValue | VmScalar:
    """Convert exported Perl data to the VM's types."""
    if isinstance(data, dict):
        return HashReferenceValue(
            tuple(HashReferenceEntry(key, perl_value(value)) for key, value in data.items())
        )
    if isinstance(data, list):
        return ArrayReferenceValue([perl_value(item) for item in data])
    return data


@cache
def _ambient_inputs() -> EvaluateInputs:
    """Return the variables that are always there, as the VM has them."""
    return normalize_inputs(AMBIENT_INPUTS)


def evaluate(context: ExpressionContext, source: str, inputs: EvaluateInputs) -> VmValue:
    """Run an expression and apply its changes to ``$$self{...}``."""
    expression = compiled(USE_WARNINGS + source if context.uses_warnings else source)
    if isinstance(expression, str):
        raise ExpressionError(expression)
    values = {**_ambient_inputs(), "$byte_order": context.byte_order, **inputs}
    for name, path in expression.fields:
        values[name] = context.field(path)
    if expression.needs_object:
        values["$self"] = context.all_fields()
    elif expression.object_fields:
        values["$self"] = HashReferenceValue(
            tuple(HashReferenceEntry(k, context.field((k,))) for k in expression.object_fields)
        )
    for name in expression.package_data:
        values[f"${name}"] = _package_value(name)
    token = CURRENT_CONTEXT.set(context)
    try:
        result = safe_expression_vm.evaluate_program_with_effects(
            expression.program,
            values,
            engine_functions(for_writing=expression.is_for_writing),
            policy=_POLICY,
        )
    except SafeExpressionVmError as error:
        raise ExpressionError(str(error)) from error
    finally:
        CURRENT_CONTEXT.reset(token)
    for update in result.context_updates:
        _apply_update(context, update)
    return result.value


def _apply_update(context: ExpressionContext, update: ContextUpdate) -> None:
    if update.namespace == _OBJECT:
        context.update_field(list(update.path), update.value)
