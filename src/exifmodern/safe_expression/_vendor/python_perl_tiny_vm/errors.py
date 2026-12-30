"""Exception hierarchy shared by the compiler and the VM.

Everything this package raises on purpose derives from :class:`SafeExpressionError`:

* :class:`SafeExpressionCompileError` — the source is outside the supported subset.
* :class:`SafeExpressionSyntaxError` — the source does not parse; carries a position.
* :class:`SafeExpressionVmError` — a compiled program failed while running.
* :class:`SafeExpressionUnsupportedError` — it needed Perl behaviour the VM lacks.
* :class:`SafeExpressionLimitError` — a program exceeded its :class:`ExecutionPolicy`.
"""

from __future__ import annotations


class SafeExpressionError(ValueError):
    """Base class for every error deliberately raised by this package."""


class SafeExpressionCompileError(SafeExpressionError):
    """The source expression is outside the supported Perl subset."""

    def __init__(
        self,
        message: str,
        *,
        source: str | None = None,
        line: int | None = None,
        column: int | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.source = source
        self.line = line
        self.column = column

    def with_source(self, source: str) -> SafeExpressionCompileError:
        """Attach the original source text (kept if already present)."""
        if self.source is None:
            self.source = source
        return self

    def describe(self) -> str:
        """Render a multi-line report, with a caret when the position is known."""
        if self.source is None:
            return self.message
        if self.line is None or self.column is None:
            return f"{self.message}\n  in: {' '.join(self.source.split())}"
        lines = self.source.splitlines() or [""]
        text = lines[min(self.line, len(lines)) - 1]
        caret = " " * (self.column - 1) + "^"
        return (
            f"{self.message} (line {self.line}, column {self.column})\n"
            f"  {text}\n  {caret}"
        )


class SafeExpressionSyntaxError(SafeExpressionCompileError):
    """The source expression could not be parsed."""


class SafeExpressionVmError(SafeExpressionError):
    """A compiled program performed an invalid operation while running."""


class SafeExpressionUnsupportedError(SafeExpressionVmError):
    """A program hit valid Perl behaviour that this VM deliberately does not provide.

    Raised only when the problem depends on run-time values; anything detectable from the
    source is a :class:`SafeExpressionCompileError`.
    """


class SafeExpressionLimitError(SafeExpressionVmError):
    """A program exceeded a resource limit. Perl ``eval {}`` cannot catch this."""
