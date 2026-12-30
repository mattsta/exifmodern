"""Names and argument counts of every function the VM implements itself."""

from __future__ import annotations

from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.records import dataclass


@dataclass(frozen=True, slots=True)
class Arity:
    minimum: int
    maximum: int | None

    def accepts(self, count: int) -> bool:
        return self.minimum <= count and (self.maximum is None or count <= self.maximum)

    def __str__(self) -> str:
        if self.maximum is None:
            return f"at least {self.minimum}"
        if self.minimum == self.maximum:
            return str(self.minimum)
        return f"{self.minimum} to {self.maximum}"


_ONE = Arity(1, 1)

PERL_BUILTINS: dict[str, Arity] = {
    "abs": _ONE,
    "atan2": Arity(2, 2),
    "chr": _ONE,
    "cos": _ONE,
    "defined": _ONE,
    "delete": _ONE,
    "die": Arity(0, None),
    "each": _ONE,
    "exists": _ONE,
    "exp": _ONE,
    "getgrgid": _ONE,
    "getpwuid": _ONE,
    "hex": _ONE,
    "index": Arity(2, 3),
    "int": _ONE,
    "join": Arity(1, None),
    "keys": _ONE,
    "local": Arity(1, 1),
    "lc": _ONE,
    "lcfirst": _ONE,
    "length": _ONE,
    "log": _ONE,
    "oct": _ONE,
    "ord": _ONE,
    "pack": Arity(1, None),
    "pop": _ONE,
    "pos": _ONE,
    "push": Arity(2, None),
    "unshift": Arity(2, None),
    "ref": _ONE,
    "reverse": Arity(1, None),
    "sort": Arity(1, None),
    "rindex": Arity(2, 3),
    "scalar": _ONE,
    "shift": _ONE,
    "sin": _ONE,
    "splice": Arity(2, 3),
    "split": Arity(1, 3),
    "sprintf": Arity(1, None),
    "sqrt": _ONE,
    "substr": Arity(2, 3),
    "uc": _ONE,
    "ucfirst": _ONE,
    "undef": Arity(0, 1),
    "unpack": Arity(2, 2),
    "values": _ONE,
    "warn": Arity(0, None),
}
"""Core Perl functions."""

EXTENSION_BUILTINS: dict[str, Arity] = {
    "Get16s": Arity(2, 2),
    "Get16u": Arity(2, 2),
    "Get32s": Arity(2, 2),
    "Get32u": Arity(2, 2),
    "Get8u": Arity(2, 2),
    "GetByteOrder": Arity(0, 0),
    "GetDouble": Arity(2, 2),
    "GetFloat": Arity(2, 2),
    "IsFloat": _ONE,
    "IsInt": _ONE,
    "Set16s": _ONE,
    "SetByteOrder": _ONE,
    "ToFloat": Arity(1, None),
    "ToggleByteOrder": Arity(0, 0),
}
"""Metadata-conversion helpers that are not part of core Perl."""

BUILTIN_FUNCTIONS: dict[str, Arity] = {**PERL_BUILTINS, **EXTENSION_BUILTINS}
