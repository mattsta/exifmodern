"""Run compiled programs: :func:`evaluate_program` and friends."""

from __future__ import annotations

from exifmodern.safe_expression._vendor.python_perl_tiny_vm.errors import SafeExpressionLimitError, SafeExpressionVmError
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.external_functions import FunctionRegistry, empty_registry
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.policy import DEFAULT_POLICY, ExecutionPolicy
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    SafeExpressionProgram,
    SafeExpressionResult,
    VmValue,
)
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import perl_truthy, to_string
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.convert import (
    EvaluateInputs,
    EvaluateInputValue,
    normalize_inputs,
)
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.interpreter import Interpreter

__all__ = [
    "EvaluateInputValue",
    "EvaluateInputs",
    "SafeExpressionLimitError",
    "SafeExpressionResult",
    "SafeExpressionVmError",
    "evaluate_program",
    "evaluate_program_with_effects",
    "perl_string",
    "perl_truthy",
]


def evaluate_program(
    program: SafeExpressionProgram,
    inputs: EvaluateInputs,
    registry: FunctionRegistry | None = None,
    *,
    policy: ExecutionPolicy = DEFAULT_POLICY,
) -> VmValue:
    """Run ``program`` and return its value, discarding side effects.

    Every failure, including one raised by a registered handler, surfaces as
    :class:`SafeExpressionVmError`.
    """
    return evaluate_program_with_effects(program, inputs, registry, policy=policy).value


def evaluate_program_with_effects(
    program: SafeExpressionProgram,
    inputs: EvaluateInputs,
    registry: FunctionRegistry | None = None,
    *,
    policy: ExecutionPolicy = DEFAULT_POLICY,
) -> SafeExpressionResult:
    """Run ``program`` and return its value plus requested context updates and tags."""
    active_registry = registry if registry is not None else empty_registry()
    interpreter = Interpreter(normalize_inputs(inputs), active_registry, policy)
    return interpreter.run(program)


def perl_string(value: VmValue) -> str:
    """Render a result as Perl's ``print`` would, with lists joined by nothing.

    ``perl_string(True)`` is ``"1"``, ``perl_string(False)`` and ``perl_string(None)`` are
    ``""``, and floats use Perl's 15 significant digits.
    """
    if isinstance(value, list):
        return "".join(to_string(item) for item in value)
    return to_string(value)
