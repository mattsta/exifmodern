"""Fold context updates from one evaluation into the inputs of the next.

The VM never applies ``$$self{Field} = …`` writes itself; it reports them on
:class:`SafeExpressionResult`. :func:`apply_context_updates` covers the common case of
feeding them into a follow-up program.
"""

from __future__ import annotations

from collections.abc import Iterable

from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ContextUpdate,
    context_path_input_name,
)
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.convert import EvaluateInputs, EvaluateInputValue


def apply_context_updates(
    inputs: EvaluateInputs, updates: Iterable[ContextUpdate]
) -> dict[str, EvaluateInputValue]:
    """Return a copy of ``inputs`` with ``updates`` applied in order."""
    merged = dict(inputs)
    for update in updates:
        merged[context_path_input_name(update.namespace, update.path)] = update.value
    return merged
