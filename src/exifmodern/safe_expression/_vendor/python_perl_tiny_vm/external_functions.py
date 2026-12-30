"""Pluggable functions: how callers add their own helpers to the VM.

The VM implements a core of Perl. Everything else — ``My::App::Helper(...)`` — is supplied
by the caller through a :class:`FunctionRegistry`. The compiler consults the registry to
validate names and argument counts; the VM uses it to run the handlers.

Each of the four handler kinds has a ``register_*`` method and an equivalent decorator::

    registry = FunctionRegistry()


    @registry.scalar("My::Slug")
    def slug(value): ...


    registry.register_multi(
        "My::Hypot", hypot, minimum_arguments=2, maximum_arguments=2
    )
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from typing import Literal

from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.builtins import BUILTIN_FUNCTIONS
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.records import dataclass

type ExternalScalar = str | int | float | bool | None
type ExternalArrayReference = tuple[ExternalValue, ...]


@dataclass(frozen=True, slots=True)
class ExternalScalarReference:
    """A Perl ``\\$scalar`` reference."""

    value: ExternalScalar


@dataclass(frozen=True, slots=True)
class ExternalHashEntry:
    key: str
    value: ExternalValue


@dataclass(frozen=True, slots=True)
class ExternalHashReference:
    """A Perl ``\\%hash`` reference."""

    entries: tuple[ExternalHashEntry, ...]

    def get(self, key: str, default: ExternalValue = None) -> ExternalValue:
        """Return the value stored under ``key``, or ``default``."""
        return next((e.value for e in self.entries if e.key == key), default)


@dataclass(frozen=True, slots=True)
class ExternalFoundTag:
    """A "found tag" emitted by an effect handler (Perl ``$self->FoundTag(...)``)."""

    name: str
    value: ExternalScalar


@dataclass(frozen=True, slots=True)
class ExternalContextUpdate:
    """A context write requested by an effect handler (``$$self{Field} = value``)."""

    namespace: str
    path: tuple[str, ...]
    value: ExternalValue


@dataclass(frozen=True, slots=True)
class ExternalEffectResult:
    """Return value plus side effects from an effect handler."""

    value: ExternalValue
    context_updates: tuple[ExternalContextUpdate, ...] = ()
    found_tags: tuple[ExternalFoundTag, ...] = ()


type ExternalValue = (
    ExternalScalar
    | ExternalArrayReference
    | ExternalScalarReference
    | ExternalHashReference
)
type ExternalFunction = str
type HandlerKind = Literal["scalar", "multi", "reference", "list", "effect"]


class ExternalFunctionError(ValueError):
    """Raise this from a handler to report bad arguments.

    The VM reports it as :class:`SafeExpressionVmError` with the message unchanged. Other
    exceptions are wrapped too, prefixed with the function name and exception type.
    """


type ScalarHandler = Callable[[ExternalScalar], ExternalScalar]
type MultiScalarHandler = Callable[[list[ExternalScalar]], ExternalScalar]
type ReferenceHandler = Callable[[list[ExternalValue]], ExternalValue]
type EffectHandler = Callable[[list[ExternalValue]], ExternalEffectResult]
type ExternalHandler = (
    ScalarHandler | MultiScalarHandler | ReferenceHandler | EffectHandler
)

_PERL_NAME_RE = re.compile(r"[A-Za-z_]\w*(?:::\w+)*", re.ASCII)


@dataclass(frozen=True, slots=True)
class ExternalFunctionSignature:
    """How the compiler and VM treat one registered function.

    ``perl_name`` is what expressions call (``"My::App::Helper"``); ``vm_function`` is the
    name stored in bytecode, normally the same. ``kind`` selects the calling convention:

    * ``"scalar"`` — one scalar in, one scalar out
    * ``"multi"`` — a list of scalars in, one scalar out
    * ``"reference"`` — a list of any :data:`ExternalValue` in, any value out
    * ``"list"`` — like ``"reference"``, but the handler returns a tuple of the values that a
      Perl function returns as a list. Where Perl wants one value, that is the last one
    * ``"effect"`` — like ``"reference"`` but returns :class:`ExternalEffectResult`

    ``implicit_inputs`` names inputs, such as ``"$byte_order"``, that the VM appends to
    the arguments. They let a handler depend on state its Perl callers do not pass.
    """

    perl_name: str
    vm_function: ExternalFunction
    minimum_arguments: int
    maximum_arguments: int
    kind: HandlerKind
    handler: ExternalHandler
    implicit_inputs: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if _PERL_NAME_RE.fullmatch(self.perl_name) is None:
            raise ValueError(f"Not a valid Perl function name: {self.perl_name!r}")
        if self.perl_name in BUILTIN_FUNCTIONS and self.perl_name != "warn":
            raise ValueError(f"{self.perl_name} is built in and cannot be replaced.")
        if self.kind not in {"scalar", "multi", "reference", "list", "effect"}:
            raise ValueError(f"Unknown handler kind: {self.kind!r}")
        if not 0 <= self.minimum_arguments <= self.maximum_arguments:
            raise ValueError(
                f"{self.perl_name}: argument counts must satisfy 0 <= minimum <= maximum."
            )


class FunctionRegistry:
    """The functions an expression may call. Populate it before sharing across threads."""

    def __init__(self) -> None:
        self._by_perl_name: dict[str, ExternalFunctionSignature] = {}
        self._by_vm_function: dict[ExternalFunction, ExternalFunctionSignature] = {}

    def __contains__(self, perl_name: str) -> bool:
        return perl_name in self._by_perl_name

    def __iter__(self) -> Iterator[ExternalFunctionSignature]:
        return iter(self._by_perl_name.values())

    def __len__(self) -> int:
        return len(self._by_perl_name)

    # --- registration ---------------------------------------------------------

    def register(
        self, signature: ExternalFunctionSignature, *, replace: bool = False
    ) -> None:
        """Add ``signature``. Reusing a name is an error unless ``replace`` is set."""
        previous = self._by_perl_name.get(signature.perl_name)
        if not replace:
            if previous is not None:
                raise ValueError(f"{signature.perl_name} is already registered.")
            if signature.vm_function in self._by_vm_function:
                raise ValueError(f"{signature.vm_function} is already in use.")
        if previous is not None:
            self._by_vm_function.pop(previous.vm_function, None)
        self._by_perl_name[signature.perl_name] = signature
        self._by_vm_function[signature.vm_function] = signature

    def _register(
        self,
        kind: HandlerKind,
        perl_name: str,
        handler: ExternalHandler,
        minimum_arguments: int,
        maximum_arguments: int,
        vm_function: ExternalFunction | None,
        replace: bool,
    ) -> None:
        self.register(
            ExternalFunctionSignature(
                perl_name=perl_name,
                vm_function=vm_function or perl_name,
                minimum_arguments=minimum_arguments,
                maximum_arguments=maximum_arguments,
                kind=kind,
                handler=handler,
            ),
            replace=replace,
        )

    def register_scalar(
        self,
        perl_name: str,
        handler: ScalarHandler,
        *,
        vm_function: ExternalFunction | None = None,
        replace: bool = False,
    ) -> None:
        """Register ``handler(scalar) -> scalar``."""
        self._register("scalar", perl_name, handler, 1, 1, vm_function, replace)

    def register_multi(
        self,
        perl_name: str,
        handler: MultiScalarHandler,
        *,
        minimum_arguments: int,
        maximum_arguments: int,
        vm_function: ExternalFunction | None = None,
        replace: bool = False,
    ) -> None:
        """Register ``handler(list_of_scalars) -> scalar``."""
        self._register(
            "multi",
            perl_name,
            handler,
            minimum_arguments,
            maximum_arguments,
            vm_function,
            replace,
        )

    def register_reference(
        self,
        perl_name: str,
        handler: ReferenceHandler,
        *,
        minimum_arguments: int,
        maximum_arguments: int,
        vm_function: ExternalFunction | None = None,
        replace: bool = False,
    ) -> None:
        """Register ``handler(list_of_values) -> value``; arguments may be references."""
        self._register(
            "reference",
            perl_name,
            handler,
            minimum_arguments,
            maximum_arguments,
            vm_function,
            replace,
        )

    def register_list(
        self,
        perl_name: str,
        handler: ReferenceHandler,
        *,
        minimum_arguments: int,
        maximum_arguments: int,
        vm_function: ExternalFunction | None = None,
        replace: bool = False,
    ) -> None:
        """Register ``handler(list_of_values) -> tuple_of_values`` for a Perl list."""
        self._register(
            "list",
            perl_name,
            handler,
            minimum_arguments,
            maximum_arguments,
            vm_function,
            replace,
        )

    def register_effect(
        self,
        perl_name: str,
        handler: EffectHandler,
        *,
        minimum_arguments: int,
        maximum_arguments: int,
        vm_function: ExternalFunction | None = None,
        replace: bool = False,
    ) -> None:
        """Register ``handler(list_of_values) -> ExternalEffectResult``."""
        self._register(
            "effect",
            perl_name,
            handler,
            minimum_arguments,
            maximum_arguments,
            vm_function,
            replace,
        )

    # --- decorators -----------------------------------------------------------

    def scalar[H: ScalarHandler](self, perl_name: str) -> Callable[[H], H]:
        """Decorator form of :meth:`register_scalar`."""

        def decorate(handler: H) -> H:
            self.register_scalar(perl_name, handler)
            return handler

        return decorate

    def multi[H: MultiScalarHandler](
        self, perl_name: str, *, minimum_arguments: int, maximum_arguments: int
    ) -> Callable[[H], H]:
        """Decorator form of :meth:`register_multi`."""

        def decorate(handler: H) -> H:
            self.register_multi(
                perl_name,
                handler,
                minimum_arguments=minimum_arguments,
                maximum_arguments=maximum_arguments,
            )
            return handler

        return decorate

    def reference[H: ReferenceHandler](
        self, perl_name: str, *, minimum_arguments: int, maximum_arguments: int
    ) -> Callable[[H], H]:
        """Decorator form of :meth:`register_reference`."""

        def decorate(handler: H) -> H:
            self.register_reference(
                perl_name,
                handler,
                minimum_arguments=minimum_arguments,
                maximum_arguments=maximum_arguments,
            )
            return handler

        return decorate

    def as_list[H: ReferenceHandler](
        self, perl_name: str, *, minimum_arguments: int, maximum_arguments: int
    ) -> Callable[[H], H]:
        """Decorator form of :meth:`register_list`."""

        def decorate(handler: H) -> H:
            self.register_list(
                perl_name,
                handler,
                minimum_arguments=minimum_arguments,
                maximum_arguments=maximum_arguments,
            )
            return handler

        return decorate

    def effect[H: EffectHandler](
        self, perl_name: str, *, minimum_arguments: int, maximum_arguments: int
    ) -> Callable[[H], H]:
        """Decorator form of :meth:`register_effect`."""

        def decorate(handler: H) -> H:
            self.register_effect(
                perl_name,
                handler,
                minimum_arguments=minimum_arguments,
                maximum_arguments=maximum_arguments,
            )
            return handler

        return decorate

    # --- lookup and dispatch --------------------------------------------------

    def signature_or_none(self, perl_name: str) -> ExternalFunctionSignature | None:
        return self._by_perl_name.get(perl_name)

    def signature_for_vm_function(
        self, vm_function: ExternalFunction
    ) -> ExternalFunctionSignature | None:
        return self._by_vm_function.get(vm_function)

    def returns_list(self, vm_function: ExternalFunction) -> bool:
        signature = self._by_vm_function.get(vm_function)
        return signature is not None and signature.kind == "list"

    def has_effects(self, vm_function: ExternalFunction) -> bool:
        signature = self._by_vm_function.get(vm_function)
        return signature is not None and signature.kind == "effect"

    def call(
        self, vm_function: ExternalFunction, values: list[ExternalValue]
    ) -> tuple[HandlerKind | None, ExternalValue, ExternalEffectResult | None]:
        """Call a handler of any kind. Return its kind, its value and its effects."""
        signature = self._by_vm_function.get(vm_function)
        kind = None if signature is None else signature.kind
        if kind == "effect":
            effect = self.evaluate_effect(vm_function, values)
            return kind, None if effect is None else effect.value, effect
        return kind, self.evaluate(vm_function, values), None

    def evaluate(
        self, vm_function: ExternalFunction, values: list[ExternalValue]
    ) -> ExternalValue:
        """Call a value-returning handler."""
        signature = self._checked_signature(vm_function, values)
        if signature.kind in {"reference", "list"}:
            return signature.handler(values)  # type: ignore[arg-type, return-value]
        if signature.kind == "effect":
            raise ExternalFunctionError(
                f"{vm_function} is an effect handler; use evaluate_effect."
            )
        scalars = _scalar_values(vm_function, values)
        if signature.kind == "multi":
            return signature.handler(scalars)  # type: ignore[arg-type, return-value]
        return signature.handler(scalars[0])  # type: ignore[arg-type, return-value]

    def evaluate_effect(
        self, vm_function: ExternalFunction, values: list[ExternalValue]
    ) -> ExternalEffectResult | None:
        """Call an effect handler, or return ``None`` if it is another kind."""
        if not self.has_effects(vm_function):
            return None
        signature = self._checked_signature(vm_function, values)
        result = signature.handler(values)  # type: ignore[arg-type]
        if not isinstance(result, ExternalEffectResult):
            raise ExternalFunctionError(
                f"{vm_function} must return ExternalEffectResult, "
                f"got {type(result).__name__}."
            )
        return result

    def _checked_signature(
        self, vm_function: ExternalFunction, values: list[ExternalValue]
    ) -> ExternalFunctionSignature:
        signature = self._by_vm_function.get(vm_function)
        if signature is None:
            raise ExternalFunctionError(
                f"No registered external function: {vm_function!r}"
            )
        low, high = signature.minimum_arguments, signature.maximum_arguments
        count = len(values) - len(signature.implicit_inputs)
        if not low <= count <= high:
            expected = str(low) if low == high else f"{low} to {high}"
            raise ExternalFunctionError(
                f"{vm_function} expects {expected} argument(s), got {count}."
            )
        return signature


def _scalar_values(
    vm_function: ExternalFunction, values: list[ExternalValue]
) -> list[ExternalScalar]:
    scalars: list[ExternalScalar] = []
    for value in values:
        if isinstance(value, (tuple, ExternalScalarReference, ExternalHashReference)):
            raise ExternalFunctionError(
                f"External function {vm_function} does not accept reference arguments."
            )
        scalars.append(value)
    return scalars


_EMPTY_REGISTRY = FunctionRegistry()


def empty_registry() -> FunctionRegistry:
    """Return the shared registry used when a caller passes none. Do not modify it."""
    return _EMPTY_REGISTRY
