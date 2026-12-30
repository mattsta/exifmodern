"""Static questions the code generator asks about the AST."""

from __future__ import annotations

from bisect import bisect_right
from collections import Counter
from collections.abc import Container, Iterable, Iterator, Sequence
from functools import cached_property

from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.ast import (
    ArrayDereferenceExpression,
    ArrayLastIndex,
    ArraySlice,
    ArrayVariable,
    Assignment,
    AstNode,
    ContextReference,
    CurrentItemReference,
    DefinedOrExpression,
    ElementReference,
    ForeachStatement,
    FunctionCall,
    GrepExpression,
    HashDereferenceExpression,
    HashPathReference,
    HashSlice,
    HashVariable,
    IncrementExpression,
    IndexKey,
    ListExpression,
    ListLiteral,
    ListSliceExpression,
    MapExpression,
    MyDeclaration,
    NumberLiteral,
    PrtReference,
    RangeExpression,
    ReferencedArraySlice,
    ReferencedLastIndex,
    RegexLiteral,
    RegexMatchExpression,
    ScalarDereferenceExpression,
    ScalarReferenceExpression,
    ScalarVariable,
    SortExpression,
    StringConcatExpression,
    StringLiteral,
    StringRepeatExpression,
    SubstitutionExpression,
    TernaryExpression,
    TransliterationExpression,
    TruthyAndExpression,
    TruthyOrExpression,
    UndefLiteral,
    ValReference,
    WhileStatement,
    child_nodes,
    walk,
)
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.errors import SafeExpressionCompileError
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.pack_template import (
    parse_pack_template,
    produces_single_value,
)
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.regex_translation import (
    TranslatedRegex,
    translate_regex,
)

_MAX_FOLDED_LENGTH = 65_536
_SHARED_HISTORY = 1_000_000
_FIRST_ARGUMENT_CHANGES = frozenset(
    {"push", "pop", "shift", "splice", "unshift", "delete", "undef"}
)
_REMOVE_ELEMENTS = frozenset({"delete", "shift", "pop", "splice", "unshift", "undef"})
_ARGUMENT_NORMALIZERS = frozenset({"IsFloat", "ToFloat"})
_BYTE_ORDER_SETTERS = frozenset({"SetByteOrder", "ToggleByteOrder"})

LIST_NODES = (
    ArrayVariable,
    ArraySlice,
    ArrayDereferenceExpression,
    ReferencedArraySlice,
    HashVariable,
    HashDereferenceExpression,
    HashSlice,
    ListSliceExpression,
    ListLiteral,
    ListExpression,
    RangeExpression,
    MapExpression,
    GrepExpression,
    SortExpression,
)


def reject_empty_pattern(regex: RegexLiteral) -> None:
    if regex.pattern == "":
        raise SafeExpressionCompileError(
            "An empty pattern repeats Perl's last successful match, which is not "
            "supported."
        )


def split_regex(node: AstNode) -> TranslatedRegex | None:
    """Translate a ``split`` separator; ``None`` means whitespace mode (``' '``)."""
    if isinstance(node, StringLiteral):
        if node.value == " ":
            return None
        node = RegexLiteral(node.value)
    if not isinstance(node, RegexLiteral):
        raise SafeExpressionCompileError(
            "The split separator must be a constant string or regex."
        )
    if node.parts:
        raise SafeExpressionCompileError(
            "The split separator must be a constant string or regex."
        )
    # perldoc -f split: a pattern of /^/ is treated as /^/m.
    flags = node.flags + "m" if node.pattern == "^" else node.flags
    return translate_regex(node.pattern, flags)


def static_string(node: AstNode) -> str | None:
    """Evaluate a constant string expression such as ``"%.2X" . " %.2X" x 2``."""
    match node:
        case StringLiteral(value):
            return value
        case StringConcatExpression(left, right):
            left_value, right_value = static_string(left), static_string(right)
            if left_value is None or right_value is None:
                return None
            return left_value + right_value
        case StringRepeatExpression(value_node, NumberLiteral(int(count)), False):
            repeated = static_string(value_node)
            if repeated is None or len(repeated) * count > _MAX_FOLDED_LENGTH:
                return None
            return repeated * count
        case _:
            return None


def is_list_valued(node: AstNode) -> bool:
    match node:
        case FunctionCall(
            "split" | "reverse" | "sort" | "splice" | "keys" | "values" | "each"
        ):
            return True
        case FunctionCall("delete", (HashSlice(),)):
            return True
        case FunctionCall("unpack", (StringLiteral(template), _)):
            try:
                return not produces_single_value(parse_pack_template(template))
            except ValueError:
                return False
        case FunctionCall("unpack"):
            return True
        case StringRepeatExpression(value, _, parenthesized=True):
            return is_list_valued(value)
        case TernaryExpression(_, yes, no):
            return is_list_valued(yes) or is_list_valued(no)
        case _:
            return isinstance(node, LIST_NODES)


def assignable_variable(node: AstNode) -> str | None:
    """Return the variable (``$x``, ``@x`` or ``%x``) that assigning to ``node`` modifies.

    What is reached through a reference belongs to no variable.
    """
    match node:
        case ValReference(index):
            return "$val" if index is None else "@val"
        case PrtReference(index):
            return "$prt" if index is None else "@prt"
        case ScalarVariable(name):
            return f"${name}"
        case ElementReference(name, _) | ArrayVariable(name) | ArraySlice(name, _):
            return f"@{name}"
        case HashVariable(name) | HashSlice(HashVariable(name), _):
            return f"%{name}"
        case HashPathReference(HashVariable() | ElementReference() as source, _):
            return assignable_variable(source)
        case HashPathReference((ValReference() | PrtReference()) as source, _):
            name = assignable_variable(source) or ""
            return name if name.startswith("@") else None
        case CurrentItemReference():
            return "$_"
        case _:
            return None


def transliteration_modifies(node: TransliterationExpression) -> bool:
    if "r" in node.flags:
        return False
    return bool(node.replacement) or "d" in node.flags or "s" in node.flags


def _targets(node: AstNode, changed_items: Container[int]) -> tuple[AstNode, ...]:
    """Return what one node changes, apart from the nodes inside it."""
    match node:
        case Assignment(ListExpression(items), _, _):
            return items
        case Assignment(target, _, _) | IncrementExpression(target, _, _):
            return (target,)
        case SubstitutionExpression() if not node.return_copy:
            return (node.target,)
        case TransliterationExpression() if transliteration_modifies(node):
            return (node.target,)
        case FunctionCall(name, arguments):
            if name in _FIRST_ARGUMENT_CHANGES:
                return arguments[:1]
            if name in _ARGUMENT_NORMALIZERS or name == "local":
                return arguments
        case ForeachStatement(_, source, _) if id(node) in changed_items:
            return _items_of(source)
        case _:
            pass
    return ()


def _items_of(source: AstNode) -> tuple[AstNode, ...]:
    """Return what the variable of a loop stands for."""
    match source:
        case ListExpression(items):
            return tuple(leaf for item in items for leaf in _items_of(item))
        case Assignment(MyDeclaration((declared,), False), _, _):
            return (declared,)
        case Assignment(target, _, _):
            return (target,)
        case ArrayVariable(name):
            return (ElementReference(name, UndefLiteral()),)
        case ArrayDereferenceExpression(reference):
            return (ReferencedArraySlice(reference, UndefLiteral()),)
        case _:
            return (source,)


def loop_variable(node: ForeachStatement) -> str:
    return "$_" if node.variable is None else f"${node.variable}"


def assigned_variables(root: AstNode) -> frozenset[str]:
    """Collect every variable that ``root`` may assign, other than by ``my``."""
    return _assigned(tuple(walk(root)), _loops_that_change_items(root))


def _assigned(
    nodes: Iterable[AstNode], changed_items: Container[int]
) -> frozenset[str]:
    names: set[str] = set()
    for node in nodes:
        for target in _targets(node, changed_items):
            name = assignable_variable(target)
            if isinstance(target, ArrayLastIndex):
                name = f"@{target.name}"
            if name is not None:
                names.add(name)
        if isinstance(node, FunctionCall) and node.name in _BYTE_ORDER_SETTERS:
            names.add("$byte_order")
    return frozenset(names)


def _loops_that_change_items(root: AstNode) -> frozenset[int]:
    """Collect the ``foreach`` loops (by ``id``) that assign their variable, inner ones first."""
    found: frozenset[int] = frozenset()
    loops = [node for node in walk(root) if isinstance(node, ForeachStatement)]
    for loop in reversed(loops):
        if loop_variable(loop) in _assigned(walk(loop.body), found):
            found |= {id(loop)}
    return found


def dereferenced(node: AstNode) -> AstNode | None:
    """Return the variable or element whose reference ``node`` follows, if it follows one."""
    match node:
        case HashPathReference(HashVariable(), _):
            return None
        case HashPathReference(source, _):
            return source
        case (
            ScalarDereferenceExpression(value)
            | ArrayDereferenceExpression(value)
            | HashDereferenceExpression(value)
            | ReferencedLastIndex(value)
            | ReferencedArraySlice(value, _)
            | HashSlice(HashDereferenceExpression(value), _)
        ):
            return value
        case _:
            return None


_CHANGES = (
    Assignment,
    IncrementExpression,
    IndexKey,
    SubstitutionExpression,
    TransliterationExpression,
    FunctionCall,
    ForeachStatement,
)
_POSITIONED = (RegexMatchExpression, RegexLiteral, FunctionCall)
_FOLLOWED = (
    HashPathReference,
    HashSlice,
    ScalarDereferenceExpression,
    ArrayDereferenceExpression,
    HashDereferenceExpression,
    ReferencedLastIndex,
    ReferencedArraySlice,
)


class VariableUses:
    """What one program does with its variables, found in one pass over its nodes."""

    def __init__(self, root: AstNode) -> None:
        self._nodes = nodes = tuple(walk(root))
        self._references = references = [
            node for node in nodes if isinstance(node, ScalarReferenceExpression)
        ]
        changes = [node for node in nodes if isinstance(node, _CHANGES)]
        loops: frozenset[int] = frozenset()
        if any(isinstance(node, ForeachStatement) for node in changes):
            loops = _loops_that_change_items(root)
        self.assigned = _assigned(changes, loops)
        self.with_position = variables_with_position(
            node for node in nodes if isinstance(node, _POSITIONED)
        )
        # variables that need a register, because references to them or in them may change them
        self.referenced: frozenset[str] = frozenset()
        if references or any(isinstance(node, _FOLLOWED) for node in nodes):
            self.referenced = _variables_that_may_vivify(nodes, loops, references)
        # Which references to scalars could show that they are not the scalar itself. Where
        # nothing can change a scalar afterwards, a reference is a copy. Other variables live in
        # cells, which their references share. Elements of arrays and hashes have no cells, so
        # a reference to one that may change is refused.
        self.in_cells: frozenset[str] = frozenset()
        self.refused: frozenset[int] = frozenset()
        self.changes_by_scalar_reference = False
        if references:
            self._judge(root, nodes, loops, references)

    @cached_property
    def reads(self) -> Counter[str]:
        """How often the program reads each variable. Few programs need to know."""
        return variable_reads(self._nodes, shares=bool(self._references))

    def _judge(
        self,
        root: AstNode,
        nodes: Sequence[AstNode],
        changed_items: Container[int],
        references: Sequence[ScalarReferenceExpression],
    ) -> None:
        places, repeated = _places_in_time(root)
        # the last change of each variable, of elements of each, and of elements of any
        last: dict[str | None, int] = {}
        last_of_elements: dict[str | None, int] = {}
        for node in nodes:
            for target in _targets(node, changed_items):
                place, name = places[id(node)], assignable_variable(target)
                if isinstance(target, ScalarDereferenceExpression):
                    self.changes_by_scalar_reference = True
                elif name is not None and name[0] == "$":
                    last[name] = max(place, last.get(name, 0))
                elif not isinstance(target, _WITH_NEW_ELEMENTS):
                    last_of_elements[name] = max(place, last_of_elements.get(name, 0))
        always = self.changes_by_scalar_reference
        items = {loop_variable(n) for n in nodes if isinstance(n, ForeachStatement)}
        items.add("$_")
        is_shared = any(
            (assignable_variable(node.value) or "$")[0] in "@%" for node in references
        )
        last_of_any = max(last_of_elements.values(), default=-1)
        in_cells, refused = set(), set()
        for node in references:
            # in a loop, all that is in it may come later
            first = min(places[id(node)], _start_of_loop(repeated, places[id(node)]))
            value = node.value
            for part in value.items if isinstance(value, ListExpression) else (value,):
                name = _scalar_name(part)
                if name is not None and (always or last.get(name, -1) >= first):
                    in_cells.add(name)
                if isinstance(part, (ValReference, PrtReference)):
                    is_element = part.index is not None
                else:
                    is_element = isinstance(part, _ELEMENTS) or name in items
                if not is_element:
                    continue
                own = assignable_variable(part)
                if is_shared or own is None or name is not None:
                    change = last_of_any
                else:
                    # elements of different variables are different
                    change = max(last_of_elements.get(k, -1) for k in (own, None))
                if always or change >= first:
                    refused.add(id(node))
        self.in_cells, self.refused = frozenset(in_cells), frozenset(refused)


_ELEMENTS = (HashPathReference, ElementReference, ContextReference)
# These get new elements in the place of those that references have.
_WITH_NEW_ELEMENTS = (ArrayVariable, HashVariable, ArrayLastIndex, MyDeclaration)
_REPEATED = (
    WhileStatement,
    ForeachStatement,
    MapExpression,
    GrepExpression,
    SortExpression,
    SubstitutionExpression,
)


def _places_in_time(root: AstNode) -> tuple[dict[int, int], list[tuple[int, int]]]:
    """Number the nodes in the order in which they finish, and those of the outer loops."""
    places: dict[int, int] = {}
    repeated: list[tuple[int, int]] = []
    pending: list[tuple[AstNode, int | None]] = [(root, None)]
    place = 0
    while pending:
        node, first = pending.pop()
        if first is None:
            pending.append((node, place))
            pending.extend(
                (child, None) for child in reversed(tuple(child_nodes(node)))
            )
            continue
        places[id(node)] = place
        if isinstance(node, _REPEATED):
            while repeated and repeated[-1][0] >= first:
                repeated.pop()
            repeated.append((first, place))
        place += 1
    return places, repeated


def _start_of_loop(repeated: Sequence[tuple[int, int]], place: int) -> int:
    index = bisect_right(repeated, (place + 1, 0)) - 1
    if index >= 0 and repeated[index][0] <= place <= repeated[index][1]:
        return repeated[index][0]
    return place


def _scalar_name(node: AstNode) -> str | None:
    if isinstance(node, MyDeclaration) and not node.is_list:
        node = node.targets[0]
    name = assignable_variable(node)
    return name if name is not None and name[0] == "$" else None


def _changed_through(
    nodes: Iterable[AstNode], changed_items: Container[int]
) -> frozenset[str]:
    names: set[str | None] = set()
    for node in nodes:
        for target in _targets(node, changed_items):
            source = dereferenced(target)
            if source is not None:
                names.add(assignable_variable(source))
    return frozenset(name for name in names if name is not None)


def _variables_that_may_vivify(
    nodes: Iterable[AstNode],
    changed_items: Container[int],
    references: Iterable[ScalarReferenceExpression],
) -> frozenset[str]:
    """Collect the variables for which it matters that Perl fills them in.

    ``$x->{a}`` makes ``$x`` a reference, also when it only reads. That shows only if the
    program changes something through ``$x``, or uses ``$x`` in another way too.
    """
    uses: Counter[str] = Counter()
    follows: Counter[str] = Counter()
    names = {assignable_variable(node.value) or "$" for node in references}
    found = {name for name in names if name[0] in "@%"}
    found |= _changed_through(nodes, changed_items)
    for node in nodes:
        source = dereferenced(node)
        if source is not None:
            follows[assignable_variable(source) or ""] += 1
        if not isinstance(node, HashPathReference):
            uses[assignable_variable(node) or ""] += 1
    found |= {name for name, count in follows.items() if uses[name] > count}
    return frozenset(found - {""})


def variables_with_position(nodes: Iterable[AstNode]) -> frozenset[str]:
    """Collect the scalar variables whose ``pos`` may matter."""
    names: set[str] = set()
    for node in nodes:
        match node:
            case RegexMatchExpression(value, regex) if "g" in regex.flags:
                name = assignable_variable(value)
            case RegexLiteral(_, flags) if "g" in flags:
                name = "$_"
            case FunctionCall("pos", (value,)):
                name = assignable_variable(value)
            case _:
                name = None
        if name is not None and name.startswith("$"):
            names.add(name)
    return frozenset(names)


def variable_reads(nodes: Iterable[AstNode], *, shares: bool) -> Counter[str]:
    """Count how often a program reads each variable, and each element behind a reference.

    What receives the value of a variable, or an alias such as ``$_``, counts as read many
    times over, because it shares the other's history. If the program ``shares`` data by taking
    references, that is true for all that is behind a reference.
    """
    reads: Counter[str] = Counter()
    for node in nodes:
        name = history_name(node)
        if name is not None:
            reads[name] += 1
        written: tuple[AstNode, ...] = ()
        if isinstance(node, MyDeclaration):
            written = node.targets
        elif isinstance(node, Assignment) and not node.operator:
            target = node.target
            written = target.items if isinstance(target, ListExpression) else (target,)
            if any(map(history_name, value_sources(node.value))):
                targets = (
                    target.targets if isinstance(target, MyDeclaration) else written
                )
                reads.update(dict.fromkeys(_names(targets), _SHARED_HISTORY))
        elif isinstance(node, ForeachStatement) and node.variable is not None:
            reads[f"${node.variable}"] += _SHARED_HISTORY
        elif isinstance(node, (HashPathReference, HashSlice)):
            # the variable is only on the way
            written = (node.source,)
        elif isinstance(node, ScalarReferenceExpression):
            reads.update(dict.fromkeys(_names((node.value,)), _SHARED_HISTORY))
        reads.subtract(_names(written))
    reads["$_"] += _SHARED_HISTORY
    if shares:
        reads.update({name: _SHARED_HISTORY for name in reads if "->" in name})
    return reads


def history_name(node: AstNode) -> str | None:
    """Name a value whose earlier uses matter: its variable, or its path from a reference."""
    if not isinstance(node, (HashPathReference, HashSlice)):
        return assignable_variable(node)
    if isinstance(node.source, HashVariable):
        return f"%{node.source.name}"
    keys = node.path if isinstance(node, HashPathReference) else (node.keys,)
    texts = [key.value if isinstance(key, StringLiteral) else "?" for key in keys]
    return f"{assignable_variable(node.source)}->{texts}"


def _names(nodes: Iterable[AstNode]) -> Iterator[str]:
    return filter(None, map(history_name, nodes))


def value_sources(node: AstNode) -> tuple[AstNode, ...]:
    """Return the expressions whose value ``node`` may pass through unchanged."""
    parts: tuple[AstNode, ...]
    match node:
        case TernaryExpression(_, yes, no):
            parts = (yes, no)
        case (
            TruthyAndExpression(left, right)
            | TruthyOrExpression(left, right)
            | DefinedOrExpression(left, right)
        ):
            parts = (left, right)
        case Assignment(target, _, value):
            parts = (target, value)
        case ListExpression(items):
            parts = items
        case ListSliceExpression(source, _):
            parts = (source,)
        case FunctionCall("shift" | "pop" | "splice" | "reverse" | "scalar", arguments):
            parts = arguments
        case _:
            return (node,)
    return tuple(leaf for part in parts for leaf in value_sources(part))


def holder(node: AstNode) -> AstNode | None:
    """Return the array or hash that an element is directly in, or ``None``."""
    match node:
        case ElementReference(name, _):
            return ArrayVariable(name)
        case ValReference(int()) | PrtReference(int()):
            return ArrayVariable((assignable_variable(node) or "@")[1:])
        case HashPathReference(HashVariable() as source, (_,)):
            return source
        case HashPathReference(source, path):
            inner = HashPathReference(source, path[:-1]) if path[:-1] else source
            if isinstance(path[-1], IndexKey):
                return ArrayDereferenceExpression(inner)
            return HashDereferenceExpression(inner)
        case _:
            return None


def removes_from(root: AstNode, container: AstNode | None) -> bool:
    """Whether ``root`` may take an element out of the container, written the same way."""
    removed = (
        argument
        for node in walk(root)
        if isinstance(node, FunctionCall) and node.name in _REMOVE_ELEMENTS
        for argument in node.arguments[:1]
    )
    return container is not None and any(
        container in {argument, holder(argument)}
        or (isinstance(argument, HashSlice) and argument.source == container)
        for argument in removed
    )


def fills_own_source(target: AstNode, value: AstNode) -> bool:
    """Whether a list is assigned through an element that may be in the list itself.

    In ``@{$a[0]} = @a``, Perl makes ``$a[0]`` a reference before it copies the items of ``@a``.
    """
    sources = value_sources(value)
    inside = holder(target) or target
    while (element := dereferenced(inside)) is not None:
        container = holder(element)
        if container is None:
            return False
        for source in sources:
            if source == container or (
                holder(source) == container and _may_be_same(source, element)
            ):
                return True
        inside = container
    return False


def _may_be_same(first: AstNode, second: AstNode) -> bool:
    """Whether two elements of one array or hash may have the same key."""
    keys = _last_key(first), _last_key(second)
    are_constant = all(isinstance(k, (NumberLiteral, StringLiteral)) for k in keys)
    return keys[0] == keys[1] or not are_constant


def _last_key(element: AstNode) -> AstNode | None:
    match element:
        case ElementReference(_, index):
            return index
        case ValReference(int(number)) | PrtReference(int(number)):
            return NumberLiteral(number)
        case HashPathReference(_, (*_, IndexKey(index))):
            return index
        case HashPathReference(_, (*_, key)):
            return key
        case _:
            return None


def refers_to_variables(node: AstNode) -> bool:
    """Whether list items could alias variables (function results never do)."""
    match node:
        case ListExpression(items):
            return any(map(refers_to_variables, items))
        case TernaryExpression(_, yes, no):
            return refers_to_variables(yes) or refers_to_variables(no)
        case FunctionCall("values"):
            return True
        case _ if dereferenced(node) is not None:
            return True
        case _:
            return assignable_variable(node) is not None
