"""Typed AST for the supported Perl subset.

Nodes are frozen dataclasses derived from :class:`AstNode`. Statements and expressions are
not distinguished, because Perl does not distinguish them: ``return``, assignment, and ``next`` are all expressions.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Literal

from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.records import dataclass, names_of

type NumericSymbol = Literal["+", "-", "*", "/", "%", "**"]
type NumericUnarySymbol = Literal["-", "+", "~"]
type BitwiseSymbol = Literal["&", "|", "^", "<<", ">>"]
type ComparisonSymbol = Literal[
    "==",
    "!=",
    "<=>",
    "<",
    "<=",
    ">",
    ">=",
    "eq",
    "ne",
    "cmp",
    "lt",
    "le",
    "gt",
    "ge",
]


@dataclass(frozen=True, slots=True)
class AstNode:
    """Base class of every node."""


# --- literals ----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class NumberLiteral(AstNode):
    value: int | float


@dataclass(frozen=True, slots=True)
class StringLiteral(AstNode):
    value: str


@dataclass(frozen=True, slots=True)
class RegexLiteral(AstNode):
    """A pattern in Perl syntax. As an expression it matches against ``$_``.

    ``parts`` has the text and the variables of a pattern in which there are variables.
    """

    pattern: str
    flags: str = ""
    parts: tuple[AstNode, ...] = ()


@dataclass(frozen=True, slots=True)
class ListLiteral(AstNode):
    """``qw(...)``."""

    values: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class UndefLiteral(AstNode):
    pass


@dataclass(frozen=True, slots=True)
class ValInterpolatedString(AstNode):
    """A double-quoted string; array-valued parts are joined with a space."""

    parts: tuple[AstNode, ...]


@dataclass(frozen=True, slots=True)
class UnitSuffixExpression(AstNode):
    """The non-Perl shorthand ``$val mm``, meaning ``"$val mm"``."""

    value: AstNode
    suffix: str


# --- variables ---------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ValReference(AstNode):
    """``$val`` (``index is None``) or ``$val[N]``."""

    index: int | None


@dataclass(frozen=True, slots=True)
class PrtReference(AstNode):
    """``$prt`` (``index is None``) or ``$prt[N]``."""

    index: int | None


@dataclass(frozen=True, slots=True)
class ScalarVariable(AstNode):
    name: str


@dataclass(frozen=True, slots=True)
class ArrayVariable(AstNode):
    name: str


@dataclass(frozen=True, slots=True)
class ElementReference(AstNode):
    """``$name[index]`` where the index is not a literal, or the array is a local."""

    name: str
    index: AstNode


@dataclass(frozen=True, slots=True)
class ArraySlice(AstNode):
    name: str
    indexes: AstNode


@dataclass(frozen=True, slots=True)
class ReferencedArraySlice(AstNode):
    """``@$ref[1, 2]`` / ``@{$ref}[1, 2]``."""

    reference: AstNode
    indexes: AstNode


@dataclass(frozen=True, slots=True)
class ListSliceExpression(AstNode):
    """``(split " ", $val)[1]``."""

    source: AstNode
    indexes: AstNode


@dataclass(frozen=True, slots=True)
class ArrayLastIndex(AstNode):
    name: str


@dataclass(frozen=True, slots=True)
class ReferencedLastIndex(AstNode):
    """``$#$ref`` / ``$#{$ref}``."""

    reference: AstNode


@dataclass(frozen=True, slots=True)
class CurrentItemReference(AstNode):
    """``$_``."""


@dataclass(frozen=True, slots=True)
class CaptureReference(AstNode):
    """``$1``, ``$2``, … or ``$&`` (group 0)."""

    group: int


@dataclass(frozen=True, slots=True)
class SelfReference(AstNode):
    """``$self`` passed whole to a registered function."""


@dataclass(frozen=True, slots=True)
class TagReference(AstNode):
    """``$tag`` passed to a registered function."""


@dataclass(frozen=True, slots=True)
class TagInfoReference(AstNode):
    """``$tagInfo`` passed to a registered function."""


@dataclass(frozen=True, slots=True)
class SystemOsReference(AstNode):
    """``$^O``."""


@dataclass(frozen=True, slots=True)
class ContextReference(AstNode):
    """``$$self{A}{B}`` or ``$Pkg::name{A}``; the path may contain dynamic keys."""

    namespace: str
    path: tuple[AstNode, ...]


@dataclass(frozen=True, slots=True)
class IndexKey(AstNode):
    """A key of a path that is in square brackets, and so belongs to an array."""

    value: AstNode


@dataclass(frozen=True, slots=True)
class HashPathReference(AstNode):
    """``$$ref{A}{B}`` / ``$ref->{A}[1]`` / ``$name{A}`` / ``$name[1]{A}``."""

    source: AstNode
    path: tuple[AstNode, ...]


@dataclass(frozen=True, slots=True)
class ScalarReferenceExpression(AstNode):
    value: AstNode


@dataclass(frozen=True, slots=True)
class ScalarDereferenceExpression(AstNode):
    value: AstNode


@dataclass(frozen=True, slots=True)
class ArrayDereferenceExpression(AstNode):
    value: AstNode


@dataclass(frozen=True, slots=True)
class HashDereferenceExpression(AstNode):
    """``%$ref`` / ``%{$ref}``."""

    value: AstNode


@dataclass(frozen=True, slots=True)
class HashVariable(AstNode):
    """``%name``."""

    name: str


@dataclass(frozen=True, slots=True)
class HashSlice(AstNode):
    """``@name{'a', 'b'}``, or ``@$ref{...}`` with a dereferenced ``source``."""

    source: HashVariable | HashDereferenceExpression
    keys: AstNode


@dataclass(frozen=True, slots=True)
class HashLiteral(AstNode):
    """``{ key => value, ... }``, a reference to a new hash."""

    items: tuple[AstNode, ...]


@dataclass(frozen=True, slots=True)
class ArrayLiteral(AstNode):
    """``[ ... ]``, a reference to a new array."""

    items: tuple[AstNode, ...]


@dataclass(frozen=True, slots=True)
class MyDeclaration(AstNode):
    """``my $x`` / ``my @x`` / ``my %x`` / ``my ($x, @y)``."""

    targets: tuple[ScalarVariable | ArrayVariable | HashVariable | UndefLiteral, ...]
    is_list: bool


@dataclass(frozen=True, slots=True)
class Computed(AstNode):
    """A value that the compiler has in a register already. The parser never makes it."""

    register: str


# --- operators ---------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class NumericExpression(AstNode):
    left: AstNode
    operator: NumericSymbol
    right: AstNode


@dataclass(frozen=True, slots=True)
class NumericUnaryExpression(AstNode):
    operator: NumericUnarySymbol
    value: AstNode


@dataclass(frozen=True, slots=True)
class BitwiseExpression(AstNode):
    left: AstNode
    operator: BitwiseSymbol
    right: AstNode


@dataclass(frozen=True, slots=True)
class ComparisonExpression(AstNode):
    left: AstNode
    operator: ComparisonSymbol
    right: AstNode


@dataclass(frozen=True, slots=True)
class StringConcatExpression(AstNode):
    left: AstNode
    right: AstNode


@dataclass(frozen=True, slots=True)
class StringRepeatExpression(AstNode):
    """``value x count``. A parenthesized value repeats as a list in list context."""

    value: AstNode
    count: AstNode
    parenthesized: bool = False


@dataclass(frozen=True, slots=True)
class TruthyAndExpression(AstNode):
    left: AstNode
    right: AstNode


@dataclass(frozen=True, slots=True)
class TruthyOrExpression(AstNode):
    left: AstNode
    right: AstNode


@dataclass(frozen=True, slots=True)
class DefinedOrExpression(AstNode):
    left: AstNode
    right: AstNode


@dataclass(frozen=True, slots=True)
class LogicalXorExpression(AstNode):
    left: AstNode
    right: AstNode


@dataclass(frozen=True, slots=True)
class TruthyNotExpression(AstNode):
    value: AstNode


@dataclass(frozen=True, slots=True)
class TernaryExpression(AstNode):
    condition: AstNode
    true_expression: AstNode
    false_expression: AstNode


@dataclass(frozen=True, slots=True)
class RangeExpression(AstNode):
    start: AstNode
    stop: AstNode


@dataclass(frozen=True, slots=True)
class ListExpression(AstNode):
    """``a, b, c`` with at least one comma, or the empty list ``()``.

    Without parentheses, a statement ``a, b`` is Perl's comma operator: it evaluates each
    item and yields the last.
    """

    items: tuple[AstNode, ...]
    parenthesized: bool = False


@dataclass(frozen=True, slots=True)
class Assignment(AstNode):
    """``target OP= value``; ``operator`` is ``""`` for plain assignment."""

    target: AstNode
    operator: str
    value: AstNode


@dataclass(frozen=True, slots=True)
class IncrementExpression(AstNode):
    """``++$x``, ``$x--``, and so on."""

    target: AstNode
    operator: Literal["+", "-"]
    returns_old_value: bool


@dataclass(frozen=True, slots=True)
class RegexMatchExpression(AstNode):
    value: AstNode
    regex: RegexLiteral


@dataclass(frozen=True, slots=True)
class SubstitutionExpression(AstNode):
    target: AstNode
    regex: RegexLiteral
    replacement: AstNode
    replace_all: bool
    return_copy: bool


@dataclass(frozen=True, slots=True)
class TransliterationExpression(AstNode):
    target: AstNode
    search: str
    replacement: str
    flags: str


# --- calls and blocks --------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FunctionCall(AstNode):
    name: str
    arguments: tuple[AstNode, ...]


@dataclass(frozen=True, slots=True)
class MapExpression(AstNode):
    expression: AstNode
    source: AstNode


@dataclass(frozen=True, slots=True)
class GrepExpression(AstNode):
    expression: AstNode
    source: AstNode


@dataclass(frozen=True, slots=True)
class SortExpression(AstNode):
    """``sort { ... } list``, where ``order`` compares ``$a`` with ``$b``."""

    order: AstNode
    source: AstNode


@dataclass(frozen=True, slots=True)
class Block(AstNode):
    statements: tuple[AstNode, ...]


@dataclass(frozen=True, slots=True)
class EvalExpression(AstNode):
    """``eval { … }`` (``catches``) or ``do { … }``."""

    body: Block
    catches: bool


# --- statements --------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RequiredModule(AstNode):
    """``require Some::Module;`` — accepted and ignored."""

    name: str


@dataclass(frozen=True, slots=True)
class ReturnExpression(AstNode):
    value: AstNode | None


@dataclass(frozen=True, slots=True)
class LoopControlExpression(AstNode):
    kind: Literal["next", "last"]


@dataclass(frozen=True, slots=True)
class IfStatement(AstNode):
    condition: AstNode
    body: Block
    otherwise: AstNode | None = None


@dataclass(frozen=True, slots=True)
class WhileStatement(AstNode):
    """``while``, or a C-style ``for`` whose ``step`` runs after each iteration."""

    condition: AstNode
    body: Block
    step: AstNode | None = None
    # ``until`` has a condition with "not", which its value does not show
    is_until: bool = False


@dataclass(frozen=True, slots=True)
class ForeachStatement(AstNode):
    variable: str | None
    source: AstNode
    body: Block


@dataclass(frozen=True, slots=True)
class StatementProgram(AstNode):
    """Statements followed by the one that supplies the program's value."""

    statements: tuple[AstNode, ...]
    expression: AstNode


def child_nodes(node: AstNode) -> Iterator[AstNode]:
    """Yield the direct children of ``node`` in source order."""
    for name in names_of(node):
        value = getattr(node, name)
        if isinstance(value, tuple):
            yield from (item for item in value if isinstance(item, AstNode))
        elif isinstance(value, AstNode):
            yield value


def walk(node: AstNode) -> Iterator[AstNode]:
    """Yield ``node`` and every descendant, parents first."""
    pending = [node]
    while pending:
        current = pending.pop()
        yield current
        pending.extend(reversed(list(child_nodes(current))))
