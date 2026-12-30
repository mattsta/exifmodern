"""Advanced compile-side API in one place.

Most callers only need the top-level :mod:`python_perl_tiny_vm` package. This module adds
:func:`compile_ast` and the grammar; AST nodes live in
:mod:`python_perl_tiny_vm.safe_expression.ast` and instructions in
:mod:`python_perl_tiny_vm.safe_expression.bytecode`.
"""

from __future__ import annotations

from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.errors import (
    SafeExpressionCompileError,
    SafeExpressionSyntaxError,
)
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.facade import (
    MAX_SOURCE_LENGTH,
    compile_ast,
    compile_safe_expression,
    compile_safe_expression_or_raise,
    parse_safe_expression,
)
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.grammar import SAFE_EXPRESSION_GRAMMAR

__all__ = [
    "MAX_SOURCE_LENGTH",
    "SAFE_EXPRESSION_GRAMMAR",
    "SafeExpressionCompileError",
    "SafeExpressionSyntaxError",
    "compile_ast",
    "compile_safe_expression",
    "compile_safe_expression_or_raise",
    "parse_safe_expression",
]
