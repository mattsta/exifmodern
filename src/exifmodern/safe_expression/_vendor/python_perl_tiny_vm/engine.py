"""A bundle of registry, policy, and compile cache for applications.

:class:`ExpressionEngine` removes the two easiest mistakes with the function API: passing
a registry to compilation but not evaluation, and recompiling on every call.
"""

from __future__ import annotations

from collections.abc import Iterable
from functools import lru_cache

from exifmodern.safe_expression._vendor.python_perl_tiny_vm.errors import SafeExpressionCompileError
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.external_functions import FunctionRegistry
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.policy import DEFAULT_POLICY, ExecutionPolicy
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    SafeExpressionProgram,
    SafeExpressionResult,
    VmValue,
)
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.facade import (
    compile_safe_expression_or_raise,
)
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression_vm import evaluate_program_with_effects
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.convert import EvaluateInputs


class ExpressionEngine:
    """Compile and run expressions against one registry and policy.

    Register functions before the first compile: compiled programs are cached by source.
    With ``is_scalar``, expressions give what Perl's ``scalar(...)`` gives, never a list.
    Instances may be shared between threads.
    """

    def __init__(
        self,
        registry: FunctionRegistry | None = None,
        *,
        policy: ExecutionPolicy = DEFAULT_POLICY,
        variables: Iterable[str] = (),
        is_scalar: bool = False,
        cache_size: int = 1024,
    ) -> None:
        self.registry = registry if registry is not None else FunctionRegistry()
        self.policy = policy
        self._variables = tuple(variables)
        self._is_scalar = is_scalar
        self._compile = lru_cache(maxsize=cache_size)(self._compile_uncached)

    def _compile_uncached(self, source: str) -> SafeExpressionProgram:
        return compile_safe_expression_or_raise(
            source,
            self.registry,
            variables=self._variables,
            is_scalar=self._is_scalar,
        )

    def compile(self, source: str) -> SafeExpressionProgram:
        """Compile ``source`` or raise :class:`SafeExpressionCompileError`."""
        return self._compile(source)

    def supports(self, source: str) -> bool:
        """Whether ``source`` is inside the supported subset."""
        try:
            self._compile(source)
        except SafeExpressionCompileError:
            return False
        return True

    def evaluate(
        self, expression: str | SafeExpressionProgram, inputs: EvaluateInputs
    ) -> VmValue:
        """Run an expression and return its value."""
        return self.run(expression, inputs).value

    def run(
        self, expression: str | SafeExpressionProgram, inputs: EvaluateInputs
    ) -> SafeExpressionResult:
        """Run an expression and return its value and requested side effects."""
        program = (
            self._compile(expression) if isinstance(expression, str) else expression
        )
        return evaluate_program_with_effects(
            program, inputs, self.registry, policy=self.policy
        )
