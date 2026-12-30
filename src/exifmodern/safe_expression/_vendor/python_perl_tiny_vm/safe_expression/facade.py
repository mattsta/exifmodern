"""Entry points that take source text to an AST or a compiled program."""

from __future__ import annotations

import re
from collections.abc import Iterable

from lark.exceptions import UnexpectedInput, UnexpectedToken, VisitError

from exifmodern.safe_expression._vendor.python_perl_tiny_vm.external_functions import FunctionRegistry, empty_registry
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.ast import (
    AstNode,
    UnitSuffixExpression,
    ValReference,
)
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import SafeExpressionProgram
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.errors import (
    SafeExpressionCompileError,
    SafeExpressionSyntaxError,
)
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.grammar import expression_parser

MAX_SOURCE_LENGTH = 65_536

_UNIT_SUFFIX_RE = re.compile(r"\s*\$val(?:\[(\d+)\])?\s+([A-Za-z]\w*)\s*;?\s*")


def compile_safe_expression(
    source: str,
    registry: FunctionRegistry | None = None,
    *,
    variables: Iterable[str] = (),
    is_scalar: bool = False,
) -> SafeExpressionProgram | None:
    """Compile ``source``, or return ``None`` when it is outside the supported subset.

    Use :func:`compile_safe_expression_or_raise` to learn *why* it was rejected.
    """
    try:
        return compile_safe_expression_or_raise(
            source, registry, variables=variables, is_scalar=is_scalar
        )
    except SafeExpressionCompileError:
        return None


def compile_safe_expression_or_raise(
    source: str,
    registry: FunctionRegistry | None = None,
    *,
    variables: Iterable[str] = (),
    is_scalar: bool = False,
) -> SafeExpressionProgram:
    """Compile ``source`` or raise :class:`SafeExpressionCompileError`.

    ``variables`` names extra scalar inputs the expression may read, without the sigil:
    ``variables=["width"]`` makes ``$width`` refer to the ``"$width"`` input.

    With ``is_scalar``, the program gives what Perl's ``scalar(...)`` gives, such as the
    number of items of an array. Otherwise its value may be a list.
    """
    try:
        return compile_ast(
            parse_safe_expression(source),
            registry,
            variables=variables,
            is_scalar=is_scalar,
        )
    except SafeExpressionCompileError as error:
        raise error.with_source(source) from error.__cause__


def compile_ast(
    ast: AstNode,
    registry: FunctionRegistry | None = None,
    *,
    variables: Iterable[str] = (),
    is_scalar: bool = False,
) -> SafeExpressionProgram:
    """Compile an AST produced by :func:`parse_safe_expression`."""
    from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.compiler import CodeGenerator

    active_registry = registry if registry is not None else empty_registry()
    try:
        generator = CodeGenerator(active_registry, variables, is_scalar=is_scalar)
        return generator.compile(ast)
    except RecursionError as error:
        raise SafeExpressionCompileError(
            "The expression is nested too deeply."
        ) from error


def parse_safe_expression(source: str) -> AstNode:
    """Parse ``source`` to an AST, or raise :class:`SafeExpressionCompileError`."""
    if len(source) > MAX_SOURCE_LENGTH:
        raise SafeExpressionCompileError(
            f"The expression is longer than {MAX_SOURCE_LENGTH} characters."
        )
    try:
        return expression_parser().parse(source)  # type: ignore[return-value]
    except UnexpectedInput as error:
        suffixed = _unit_suffix_expression(source)
        if suffixed is not None:
            return suffixed
        raise _syntax_error(source, error) from error
    except VisitError as error:
        if isinstance(error.orig_exc, SafeExpressionCompileError):
            raise error.orig_exc.with_source(source) from None
        raise
    except RecursionError as error:
        raise SafeExpressionCompileError(
            "The expression is nested too deeply."
        ) from error


def _unit_suffix_expression(source: str) -> AstNode | None:
    """Accept the non-Perl shorthand ``$val mm`` as a whole expression only."""
    match = _UNIT_SUFFIX_RE.fullmatch(source)
    if match is None:
        return None
    index = None if match[1] is None else int(match[1])
    return UnitSuffixExpression(ValReference(index), match[2])


def _syntax_error(source: str, error: UnexpectedInput) -> SafeExpressionSyntaxError:
    lines = source.splitlines() or [""]
    if isinstance(error, UnexpectedToken) and error.token.type == "$END":
        return SafeExpressionSyntaxError(
            "Syntax error: unexpected end of expression",
            source=source,
            line=len(lines),
            column=len(lines[-1]) + 1,
        )
    found = lines[error.line - 1][error.column - 1 :][:12]
    return SafeExpressionSyntaxError(
        f"Syntax error near {found!r}",
        source=source,
        line=error.line,
        column=error.column,
    )
