"""Conversions between caller-facing values, handler-facing values, and VM values."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence

from exifmodern.safe_expression._vendor.python_perl_tiny_vm.errors import (
    SafeExpressionLimitError,
    SafeExpressionUnsupportedError,
    SafeExpressionVmError,
)
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.external_functions import (
    ExternalHashEntry,
    ExternalHashReference,
    ExternalScalarReference,
    ExternalValue,
)
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ArrayReferenceValue,
    HashReferenceEntry,
    HashReferenceValue,
    InputName,
    ScalarReferenceValue,
    VmInputs,
    VmScalar,
    VmValue,
)
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.containers import (
    PLAIN_TYPES,
    REFERENCES,
    Array,
    Cell,
    Hash,
)

type EvaluateInputValue = (
    ExternalValue
    | VmValue
    | Sequence[EvaluateInputValue]
    | Mapping[str, EvaluateInputValue]
)
type EvaluateInputs = Mapping[InputName, EvaluateInputValue]

_MAX_DEPTH = 200
_ITEMS_PER_STEP = 64


# what the VM holds as it is, apart from None and lists
_VM_TYPES = (
    str,
    int,
    float,
    HashReferenceValue,
    ArrayReferenceValue,
    ScalarReferenceValue,
)


def normalize_inputs(inputs: EvaluateInputs) -> VmInputs:
    """Copy caller inputs into VM values.

    A top-level Python list is a Perl list. Nested lists, tuples, and mappings become
    array and hash references, as they would be inside a Perl data structure.
    """
    return {
        name: value
        if value is None or isinstance(value, _VM_TYPES)
        else [_input_scalar(item) for item in value]
        if isinstance(value, list)
        else _input_scalar(value)
        for name, value in inputs.items()
    }


def _input_scalar(value: EvaluateInputValue) -> VmScalar:
    if value is None or isinstance(value, (str, int, float)):
        return value
    if isinstance(value, (list, tuple)):
        return ArrayReferenceValue([_input_scalar(item) for item in value])
    if isinstance(value, Mapping):
        return HashReferenceValue(
            tuple(
                HashReferenceEntry(str(key), _input_scalar(item))
                for key, item in value.items()
            )
        )
    if isinstance(value, ExternalScalarReference):
        return ScalarReferenceValue(value.value)
    if isinstance(value, ExternalHashReference):
        return HashReferenceValue(
            tuple(
                HashReferenceEntry(entry.key, _input_scalar(entry.value))
                for entry in value.entries
            )
        )
    if isinstance(
        value, (ScalarReferenceValue, ArrayReferenceValue, HashReferenceValue)
    ):
        return value
    hint = " Decode bytes as latin-1." if isinstance(value, bytes) else ""
    raise SafeExpressionVmError(
        f"Unsupported input type: {type(value).__name__}.{hint}"
    )


def vm_from_external(value: ExternalValue) -> VmScalar:
    """Convert a handler's return value, rejecting types the VM cannot hold."""
    if value is None or isinstance(value, (str, int, float)):
        return value
    return _input_scalar(value)


def external_from_vm(value: VmScalar) -> ExternalValue:
    if value is None or isinstance(value, (str, int, float)):
        return value
    if isinstance(value, ScalarReferenceValue):
        return ExternalScalarReference(value.value)
    if isinstance(value, ArrayReferenceValue):
        return tuple(external_from_vm(item) for item in value.values)
    return ExternalHashReference(
        tuple(
            ExternalHashEntry(entry.key, external_from_vm(entry.value))
            for entry in value.entries
        )
    )


class Exporter:
    """Make the values that a caller gets, which have no connection with the program any more.

    Data that refers to itself is refused, because the classes for callers cannot have that. As
    data may also refer to the same thing many times, the size of the whole result is limited.
    """

    def __init__(self, max_items: int, charge: Callable[[int], None]) -> None:
        self._items_left = max_items
        self._charge = charge
        # what the value being made is inside of
        self._around: set[int] = set()

    def scalar(self, value: VmScalar) -> VmScalar:
        if not isinstance(value, (Cell, Array, Hash)):
            return value  # this includes inputs, which never change
        if isinstance(value, Cell):
            if isinstance(value.value, REFERENCES):
                raise SafeExpressionUnsupportedError(
                    "References to references are not supported in a result."
                )
            return ScalarReferenceValue(value.value)
        # each reference to an array is another object with the same list
        key = id(value.values if isinstance(value, Array) else value)
        if key in self._around:
            raise SafeExpressionUnsupportedError(
                "The value refers to itself, which a result cannot do."
            )
        if len(self._around) >= _MAX_DEPTH:
            raise SafeExpressionLimitError(
                f"The value is nested more than {_MAX_DEPTH} levels deep."
            )
        self._around.add(key)
        result: VmScalar
        if isinstance(value, Array):
            result = ArrayReferenceValue(self.items(value.values))
        else:
            self._count(len(value.items))
            result = HashReferenceValue(
                tuple(
                    HashReferenceEntry(key, self.scalar(item))
                    for key, item in value.items.items()
                )
            )
        self._around.discard(key)
        return result

    def items(self, items: list[VmScalar]) -> list[VmScalar]:
        self._count(len(items))
        return [
            item if type(item) in PLAIN_TYPES else self.scalar(item) for item in items
        ]

    def _count(self, size: int) -> None:
        self._items_left -= size
        if self._items_left < 0:
            raise SafeExpressionLimitError("The value has too many items in all.")
        self._charge(1 + size // _ITEMS_PER_STEP)
