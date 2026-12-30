"""The hashes, arrays and cells of a running program, which can change.

A register that holds ``@x`` has a Python list, and one that holds ``%x`` has a :class:`Hash`.
An :class:`Array` is a reference to such a list: it has the list itself, not a copy, so the
variable and all references see each change. A :class:`Hash` is also the value of the references
to it. A :class:`Cell` is a scalar that a variable and the references to it share.

They derive from the classes that callers know, so all that only reads a value treats both
alike. A caller never gets one of them: see :class:`.convert.Exporter`.
"""

from __future__ import annotations

from collections.abc import Iterator

from exifmodern.safe_expression._vendor.python_perl_tiny_vm.errors import SafeExpressionUnsupportedError
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ArrayReferenceValue,
    HashReferenceEntry,
    HashReferenceValue,
    ScalarReferenceValue,
    VmReference,
    VmScalar,
)

REFERENCES = (ScalarReferenceValue, ArrayReferenceValue, HashReferenceValue)
# all other scalars
PLAIN_TYPES = frozenset({str, int, float, bool, type(None)})


class Array(ArrayReferenceValue):
    """A reference to an array of the program."""

    __slots__ = ()
    __eq__ = object.__eq__
    __hash__ = object.__hash__

    def __init__(self, values: list[VmScalar]) -> None:
        object.__setattr__(self, "values", values)


class Cell(ScalarReferenceValue):
    """A scalar variable to which there are references, and the value of these.

    Unlike that of a caller, it may hold a reference too.
    """

    __slots__ = ()
    __eq__ = object.__eq__
    __hash__ = object.__hash__

    def __init__(self, value: VmScalar) -> None:

        self.set(value)

    def set(self, value: VmScalar) -> None:
        object.__setattr__(self, "value", value)


class Hash(HashReferenceValue):
    """A hash of the program. It keeps the order in which its keys were added."""

    __slots__ = ("_is_extended", "_pending", "items")
    __setattr__ = object.__setattr__
    __eq__ = object.__eq__
    __hash__ = object.__hash__

    def __init__(self, items: dict[str, VmScalar]) -> None:
        self.items = items
        # the keys that ``each`` has not given yet, and whether there are new ones since
        self._pending: Iterator[str] | None = None
        self._is_extended = False

    @property
    def entries(self) -> tuple[HashReferenceEntry, ...]:
        return tuple(HashReferenceEntry(*item) for item in self.items.items())

    def set(self, key: str, value: VmScalar) -> None:
        if self._pending is not None and key not in self.items:
            self._is_extended = True
        self.items[key] = value

    def restart(self) -> None:
        """Let ``each`` begin again, as all that lists the hash does."""
        self._pending = None

    def is_at_start(self) -> bool:
        """Whether ``each`` would begin, and so look at all keys."""
        return self._pending is None

    def next_key(self) -> str | None:
        """Return the next key for ``each``, or ``None`` once after the last."""
        if self._pending is None:
            self._pending, self._is_extended = iter(tuple(self.items)), False
        if self._is_extended:
            raise SafeExpressionUnsupportedError(
                "Perl does not define what each does after keys were added."
            )
        for key in self._pending:
            if key in self.items:
                return key
        self._pending = None
        return None


class InputItems(list[VmScalar]):
    """The items of an array of the caller, for a loop, which cannot change them."""


def reference_type(reference: VmReference) -> str:
    """Return what ``ref`` gives."""
    if isinstance(reference, ArrayReferenceValue):
        return "ARRAY"
    if isinstance(reference, HashReferenceValue):
        return "HASH"
    content: object = reference.value
    return "REF" if isinstance(content, REFERENCES) else "SCALAR"


def reference_text(reference: VmReference) -> str:
    """Return the text of a reference, with 0 as its address."""
    return f"{reference_type(reference)}(0x0)"
