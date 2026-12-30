"""``dataclass`` of the standard library, but with methods that are made when first used.

The standard decorator writes and compiles ``__init__``, ``__repr__``, ``__eq__`` and others
for every class while its module loads, which takes about half a millisecond for each class. A
program that starts, does one thing and ends pays for all of them, and calls few.

Here, a small function takes the place of each method. Its first call makes the real method,
which then replaces it. ``fields()``, ``replace()``, ``match`` and ``pickle`` work as usual, and
type checkers see the standard decorator. The arguments ``frozen``, ``slots`` and ``eq`` are
supported. A mistake in a class, such as a list as a default, shows when it is first used.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable
from typing import TYPE_CHECKING, NamedTuple, dataclass_transform

_FIELDS, _SETTINGS = "__dataclass_fields__", "__record_settings__"


class _Settings(NamedTuple):
    """How a class was defined."""

    names: tuple[str, ...]
    # with those of the base classes, which come first
    all_names: tuple[str, ...]
    content: dict[str, object]
    is_frozen: bool
    has_hash: bool


class _Description:
    """What functions such as ``dataclasses.fields()`` look at, made when one asks for it."""

    def __init__(self, name: str) -> None:
        self._name = name

    def __get__(self, instance: object, owner: type) -> object:
        cls = next(c for c in owner.__mro__ if vars(c).get(self._name) is self)
        value: object = getattr(_standard(cls), self._name)
        setattr(cls, self._name, value)
        return value


def _settings(cls: type) -> _Settings:
    settings = vars(cls)[_SETTINGS]
    assert isinstance(settings, _Settings)
    return settings


def _standard(cls: type, *, shows: bool = False, compares: bool = False) -> type:
    """Return a class with the same fields and the methods of the standard library."""
    settings = _settings(cls)
    twin = type(cls)(cls.__name__, cls.__bases__, dict(settings.content))
    is_frozen = settings.has_hash if compares else settings.is_frozen
    decorate = dataclasses.dataclass(
        init=False, repr=shows, eq=compares, frozen=is_frozen
    )
    return decorate(twin)


def _make(cls: type, name: str) -> Callable[..., object]:  # type: ignore[explicit-any]
    """Put the real method in its place."""
    if name == "__init__":
        method = _init_of(cls)
    elif name == "__repr__":
        method = vars(_standard(cls, shows=True))[name]
    else:
        method = vars(_standard(cls, compares=True))[name]
    method.__qualname__ = f"{cls.__qualname__}.{name}"
    setattr(cls, name, method)
    return method


def _first_call(cls: type, name: str) -> Callable[..., object]:  # type: ignore[explicit-any]
    def method(self: object, *args: object, **named: object) -> object:
        return _make(cls, name)(self, *args, **named)

    return method


def _init_of(cls: type) -> Callable[..., object]:  # type: ignore[explicit-any]
    """Write ``__init__``. All classes in use need it, and the standard way makes more."""
    space: dict[str, object] = {
        "MISSING": dataclasses.MISSING,
        "put": object.__setattr__,
    }
    parameters, body = ["self"], []
    is_frozen = _settings(cls).is_frozen
    for name in _settings(cls).all_names:
        default, is_given, value = default_of(cls, name), True, name
        if isinstance(default, dataclasses.Field):
            is_given = default.init
            if default.default_factory is not dataclasses.MISSING:
                space[f"make_{name}"] = default.default_factory
                made = f"make_{name}()"
                value = f"{made} if {name} is MISSING else {name}" if is_given else made
                parameters += [f"{name}=MISSING"] if is_given else []
                is_given = False
            elif not is_given:
                if default.default is dataclasses.MISSING:
                    continue
                value = f"default_{name}"
            default = default.default
        if default is not dataclasses.MISSING:
            space[f"default_{name}"] = default
        if is_given:
            is_optional = default is not dataclasses.MISSING
            parameters.append(f"{name}=default_{name}" if is_optional else name)
        body.append(
            f"put(self, {name!r}, {value})" if is_frozen else f"self.{name} = {value}"
        )
    if hasattr(cls, "__post_init__"):
        body.append("self.__post_init__()")
    lines = "\n    ".join(body or ["pass"])
    exec(f"def __init__({', '.join(parameters)}):\n    {lines}", space)
    init: Callable[..., object] = space["__init__"]  # type: ignore[explicit-any, assignment]
    return init


def _with(self: object, **changes: object) -> object:
    """Return a copy with other values, for ``copy.replace()`` and ``dataclasses.replace()``."""
    for field in dataclasses.fields(self):  # type: ignore[arg-type]
        if not field.init:
            if field.name in changes:
                raise TypeError(f"field {field.name} is declared with init=False")
        elif field.name not in changes:
            changes[field.name] = getattr(self, field.name)
    return type(self)(**changes)


def _refuse_change(self: object, name: str, value: object = None) -> None:
    raise dataclasses.FrozenInstanceError(f"cannot change field {name!r}")


def _state(self: object) -> list[object]:
    return [getattr(self, name) for name in names_of(self)]


def _restore(self: object, state: list[object]) -> None:
    for name, value in zip(names_of(self), state, strict=True):
        object.__setattr__(self, name, value)


def names_of(record: object) -> tuple[str, ...]:
    """Return the names of the values of a record, those of its base classes first."""
    return _settings(record if isinstance(record, type) else type(record)).all_names


def default_of(cls: type, name: str) -> object:
    """Return the default of a value or its ``field()``, or ``dataclasses.MISSING``."""
    for base in cls.__mro__:
        if _SETTINGS in vars(base) and name in _settings(base).names:
            return _settings(base).content.get(name, dataclasses.MISSING)
    return dataclasses.MISSING


def _light(cls: type, *, frozen: bool, slots: bool, eq: bool, has_hash: bool) -> type:
    content = {
        k: v for k, v in vars(cls).items() if k not in {"__dict__", "__weakref__"}
    }
    names = tuple(
        name
        for name, kind in cls.__annotations__.items()
        if "ClassVar" not in str(kind)
    )
    inherited: dict[str, None] = {}
    for base in reversed(cls.__mro__[1:]):
        if _SETTINGS in vars(base):
            inherited |= dict.fromkeys(names_of(base))
    new = _with_slots(cls, content, names, inherited) if slots else cls
    all_names = tuple(inherited | dict.fromkeys(names))
    setattr(new, _SETTINGS, _Settings(names, all_names, content, frozen, has_hash))
    methods: dict[str, object] = {
        _FIELDS: _Description(_FIELDS),
        "__dataclass_params__": _Description("__dataclass_params__"),
        "__init__": _first_call(new, "__init__"),
        "__repr__": _first_call(new, "__repr__"),
        "__replace__": _with,
    }
    if eq:
        methods["__eq__"] = _first_call(new, "__eq__")
        methods["__hash__"] = _first_call(new, "__hash__") if has_hash else None
    if frozen:
        methods |= {"__setattr__": _refuse_change, "__delattr__": _refuse_change}
        if slots:
            methods |= {"__getstate__": _state, "__setstate__": _restore}
    methods["__match_args__"] = tuple(
        name
        for name in all_names
        if not isinstance(field := default_of(new, name), dataclasses.Field)
        or field.init
    )
    own = {
        name
        for name, value in content.items()
        if value is not None or name != "__hash__"
    }
    for name, method in methods.items():
        if name not in own:
            setattr(new, name, method)
    if not slots:
        _show_defaults(new, content, names)
    return new


def _with_slots(
    cls: type,
    content: dict[str, object],
    names: tuple[str, ...],
    inherited: dict[str, None],
) -> type:
    """Return the class with slots. That needs a new class, which ``super()`` has to know."""
    kept = {name: value for name, value in content.items() if name not in names}
    slots = tuple(name for name in names if name not in inherited)
    new = type(cls)(cls.__name__, cls.__bases__, {**kept, "__slots__": slots})
    for value in kept.values():
        function = getattr(value, "fget", None) or getattr(value, "__func__", value)
        for cell in getattr(function, "__closure__", None) or ():
            if cell.cell_contents is cls:
                cell.cell_contents = new
    return new


def _show_defaults(
    cls: type, content: dict[str, object], names: tuple[str, ...]
) -> None:
    """Replace each ``field()`` in the class by its default, as the standard decorator does."""
    for name in names:
        field = content.get(name)
        if isinstance(field, dataclasses.Field):
            if field.default is dataclasses.MISSING:
                delattr(cls, name)
            else:
                setattr(cls, name, field.default)


if TYPE_CHECKING:
    from dataclasses import dataclass as dataclass
else:

    def dataclass(cls=None, /, *, frozen=False, slots=False, eq=True):
        """Make a class as ``dataclasses.dataclass`` does, with methods made on first use."""

        def decorate(cls):
            return _light(
                cls, frozen=frozen, slots=slots, eq=eq, has_hash=eq and frozen
            )

        return decorate if cls is None else decorate(cls)


@dataclass_transform(frozen_default=True)
def record[T](cls: type[T]) -> type[T]:
    """Make a class for an instruction of the bytecode, which type checkers see as frozen.

    Nothing prevents a change while a program runs, because that would slow down loading.
    """
    return _light(cls, frozen=False, slots=True, eq=True, has_hash=True)
