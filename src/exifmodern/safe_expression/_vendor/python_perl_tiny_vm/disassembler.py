"""Render compiled programs as readable text."""

from __future__ import annotations

from collections.abc import Iterator, Sequence

from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ContextPathSegment,
    DynamicContextPathSegment,
    ExternalCallArgument,
    ExternalScalarArgument,
    ExternalVariadicArgument,
    InterpolationLiteral,
    InterpolationSegment,
    InterpolationValue,
    SafeExpressionProgram,
    StaticContextPathSegment,
    VmInstruction,
    VmValue,
)
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.records import default_of, names_of

type _Operand = (
    VmValue
    | InterpolationSegment
    | ContextPathSegment
    | ExternalCallArgument
    | Sequence[_Operand]
)


def disassemble(program: SafeExpressionProgram) -> str:
    """Return one line per instruction, with nested blocks indented beneath their owner.

    The format is for people and may change between releases.
    """
    return "\n".join([*_block_lines(program.instructions, 0), f"=> {program.result}"])


def walk_instructions(program: SafeExpressionProgram) -> Iterator[VmInstruction]:
    """Yield every instruction, including those inside nested blocks."""
    yield from _walk(program.instructions)


def _walk(instructions: Sequence[VmInstruction]) -> Iterator[VmInstruction]:
    for instruction in instructions:
        yield instruction
        for _name, block in _blocks(instruction):
            yield from _walk(block)


def _blocks(
    instruction: VmInstruction,
) -> Iterator[tuple[str, Sequence[VmInstruction]]]:
    for name in names_of(instruction):
        if name == "instructions" or name.endswith("_instructions"):
            label = name.removesuffix("instructions").rstrip("_") or "body"
            yield label, getattr(instruction, name)


def _block_lines(instructions: Sequence[VmInstruction], depth: int) -> Iterator[str]:
    indent = "    " * depth
    for instruction in instructions:
        operands: list[str] = []
        target = ""
        for operand in names_of(instruction):
            value = getattr(instruction, operand)
            if operand == "target":
                target = f"{value} = "
            elif not operand.endswith("instructions") and value != default_of(
                type(instruction), operand
            ):
                operands.append(f"{operand}={_operand(value)}")
        name = type(instruction).__name__
        yield f"{indent}{target}{name}({', '.join(operands)})"
        for label, block in _blocks(instruction):
            if block:
                yield f"{indent}  {label}:"
                yield from _block_lines(block, depth + 1)


def _operand(value: _Operand) -> str:
    match value:
        case InterpolationLiteral(text):
            return repr(text)
        case StaticContextPathSegment(key):
            return repr(key)
        case InterpolationValue(register) | DynamicContextPathSegment(register):
            return register
        case ExternalScalarArgument(register):
            return register
        case ExternalVariadicArgument(register):
            return f"*{register}"
        case tuple() | list():
            return f"[{', '.join(_operand(item) for item in value)}]"
        case _:
            return repr(value)
