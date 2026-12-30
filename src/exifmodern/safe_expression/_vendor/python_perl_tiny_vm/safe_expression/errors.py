"""Compiler error types, re-exported from :mod:`python_perl_tiny_vm.errors`."""

from __future__ import annotations

from exifmodern.safe_expression._vendor.python_perl_tiny_vm.errors import (
    SafeExpressionCompileError,
    SafeExpressionSyntaxError,
)

__all__ = ["SafeExpressionCompileError", "SafeExpressionSyntaxError"]
