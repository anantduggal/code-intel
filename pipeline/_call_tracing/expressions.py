"""Call tracing: expressions."""

from __future__ import annotations

from collections.abc import Collection
from typing import TYPE_CHECKING, Any

from tree_sitter import Node as SyntaxNode

from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from pipeline._call_tracing.bindings import _OWN_TYPE, _collect_self_assignments, _hint_read_at, _line_around
from pipeline._call_tracing.callee_syntax import _bound_inside, _chain_value_hint, _lambda_hint, _loop_bindings, _written_out
from pipeline._call_tracing.scope_syntax import (
    _ASYNC_CONTEXT_METHODS,
    _SCOPE_NODES,
    _SYNC_CONTEXT_METHODS,
    _WRITTEN_OUT,
    _as_falsy,
    _body_bindings,
    _one_of,
    _param_names,
    _value_alternatives,
)
from pipeline._call_tracing.type_text import _holds_class
from pipeline.class_scope import names_in_full
from pipeline.py_declared_types import class_attributes, imported_in, name_text, read_at, scope_statements
from pipeline.py_fixtures import may_ask

if TYPE_CHECKING:
    from pipeline._call_tracing.walk import _Found


def _in_class_body(node: Any) -> bool:
    """Whether the nearest ``def``/``class`` around *node* is a class whose body holds it: a method or a nested class,
    also under a decorator, ``if`` or ``try`` in that body."""
    child, parent = node, node.parent
    while parent is not None and parent.type not in ("function_definition", "class_definition"):
        child, parent = parent, parent.parent
    if parent is None or parent.type != "class_definition":
        return False
    body = parent.child_by_field_name("body")
    return body is not None and child.id == body.id


_Put = list[list[tuple[str, str] | None]]  # the hints of an element, or of a key and of a value


def _returned_values(func: Any, *, yields: bool = False) -> list[tuple[Any, bool]] | None:
    """The values a def's own ``return`` statements give, as ``_value_alternatives`` (``return`` and ``None`` aside, as
    ``x = None`` is). None for a generator: calling it gives no returned value. ``yields``: what it yields counts as returned, as
    pytest takes it from a fixture."""
    values: list[tuple[Any, bool]] = []
    stack = [func.child_by_field_name("body")]
    while stack:
        node = stack.pop()
        if node is None or node.type in _SCOPE_NODES:
            continue
        if node.type == "yield" and not yields:
            return None
        if node.type in ("return_statement", "yield") and node.named_children:
            values.extend(_value_alternatives(node.named_children[0]))
        stack.extend(node.named_children)
    return values


def _given_by_pytest(func: Any, node: Node | None) -> dict[str, tuple[str, str]]:
    """The hints of the parameters without a type and a default that a test or a fixture has: what the fixture of that name gives. Whether it
    is one, and pytest looks for that name, is asked when a call needs it (``Fixtures.given``)."""
    if node is None or not may_ask(node):
        return {}
    params = func.child_by_field_name("parameters")
    names = (
        [p.text.decode("utf-8", errors="replace") for p in params.named_children if p.type == "identifier"] if params is not None else []
    )
    is_bound = _in_class_body(func) and "@staticmethod" not in (node.decorators or ())  # the first is its own object
    return {name: ("fixture", f"{name}|{node.id}") for name in names[is_bound:]}


def _yields(func: Any | None) -> bool:
    """Whether a function is a generator."""
    stack = [func.child_by_field_name("body")] if func is not None else []
    while stack:
        node = stack.pop()
        if node is not None and node.type == "yield":
            return True
        stack.extend(node.named_children if node is not None and node.type not in _SCOPE_NODES else ())
    return False


def _name_in_scope(definition: SyntaxNode) -> tuple[int, str]:
    """The name of a def or class, with the place of the block that it stands in."""
    around = definition.parent
    if around is not None and around.type == "decorated_definition":
        around = around.parent
    return around.start_byte if around is not None else 0, name_text(definition.child_by_field_name("name"))


def _scope_around(definition: SyntaxNode) -> int:
    """The class, function or module that a def belongs to, whatever branch it stands in."""
    around = definition.parent
    while around is not None and around.parent is not None and around.type not in ("function_definition", "class_definition"):
        around = around.parent
    return around.id if around is not None else 0


def _returned_hint(value: Any, scope: dict[str, tuple[str, str]], bound: Collection[str]) -> tuple[str, str] | None:
    """The hint of one returned value: a name's in the def's scope (``self``: the class it is called on), that of the module where none of
    the defs around has it (``bound``), else the value's own (``T(...)``, ``a.f(...)``, ``a.b``, a lambda)."""
    if value.type != "identifier":
        return _lambda_hint(value) if value.type == "lambda" else _chain_value_hint(value)
    name = name_text(value)
    return ("name", "self") if name == "self" else scope.get(name) or (("classref", name) if name not in bound else None)


def _defs_around(definition: SyntaxNode) -> list[SyntaxNode]:
    """The defs and classes that a def stands in, from the outermost on, and the def itself."""
    found: list[SyntaxNode] = []
    node: SyntaxNode | None = definition
    while node is not None:
        if node.type in ("function_definition", "class_definition"):
            found.insert(0, node)
        node = node.parent
    return found


def _around(func: SyntaxNode) -> SyntaxNode | None:
    """The next def whose names a def sees; those of a class body it does not."""
    return next((each for each in reversed(_defs_around(func)[:-1]) if each.type == "function_definition"), None)


def _holds_statements(node_type: str) -> bool:
    """A node a ``def`` statement may sit in: a block, a compound statement, a clause, a definition."""
    return node_type in ("module", "block") or (
        node_type != "expression_statement" and node_type.endswith(("_statement", "_clause", "_definition"))
    )


def _type_comprehension_calls(comps: list[tuple[Any, int, int]], out: _Found) -> None:
    """A comprehension binds its ``for`` variables in a scope of its own, around the calls ``out[start:end]`` made
    in it: each is an element of its iterable (``_loop_bindings``), hides an enclosing hint or module name of
    the same name, and is local, so a bare call through it is never a module function's. A lambda binds its
    parameters the same way, untyped. ``comps`` lists outer scopes before the ones inside them, whose scope extends
    theirs."""
    for comp, start, end in comps:
        if start == end:
            continue
        inner = _lambda_scope if comp.type == "lambda" else _comprehension_scope
        scope, names = inner(comp, out[start].scope_hints or {}, out[start].local_names)
        bound = _bound_inside(comp)
        for raw in out[start:end]:
            raw.scope_hints, raw.local_names = scope, names
            raw.on_own = raw.on_own and raw.receiver not in bound
            if raw.call_type == "attribute" and raw.receiver in names and not raw.guarded:
                raw.receiver_hint = scope.get(raw.receiver)


def _comprehension_scope(
    comp: Any, scope: dict[str, tuple[str, str]], names: frozenset[str]
) -> tuple[dict[str, tuple[str, str]], frozenset[str]]:
    """The hints and local names inside ``comp``: the enclosing ones, with each ``for`` clause's variables bound."""
    scope, local = dict(scope), set(names)
    for clause in (c for c in comp.named_children if c.type == "for_in_clause"):
        for node, hint in _loop_bindings(clause):
            name = node.text.decode("utf-8", errors="replace")
            scope.pop(name, None)
            if hint is not None:
                scope[name] = hint
            local.add(name)
    return scope, frozenset(local)


def _lambda_scope(lam: Any, scope: dict[str, tuple[str, str]], names: frozenset[str]) -> tuple[dict[str, tuple[str, str]], frozenset[str]]:
    """The hints and local names inside a lambda: the enclosing ones, with its parameters bound (untyped)."""
    bound = set(_param_names(lam.child_by_field_name("parameters")))
    return {k: v for k, v in scope.items() if k not in bound}, names | bound


def _named_defaults(func_node: Any, around: frozenset[str], found: list[Any]) -> dict[str, str]:
    """The parameters without a type whose default is a name of the file (``def run(kit=kit)``, ``kit=shop.kit``) and that the body does not
    set. ``around``: the names of the functions around, which are none of the file's."""
    params = func_node.child_by_field_name("parameters")
    named: dict[str, str] = {}
    for p in params.named_children if params is not None else ():
        name, value = p.child_by_field_name("name"), p.child_by_field_name("value")
        if p.type == "default_parameter" and name is not None and name.type == "identifier" and value is not None:
            text = name_text(value)
            if (
                value.type in ("identifier", "attribute")
                and all(map(str.isidentifier, text.split(".")))
                and text.split(".")[0] not in around
            ):
                named[name_text(name)] = text
    return {k: v for k, v in named.items() if k not in _body_bindings(func_node.child_by_field_name("body"), found)[0]} if named else {}


def _sent_in_words(func: SyntaxNode, graph: KnowledgeGraph, place: Node, hint: tuple[str, str]) -> tuple[str, str]:
    """A type that ``_sent_hint`` took from the signature of ``func``, as that reads it: ``Item`` is ``Cart.Item`` in a method of ``Cart``."""
    return (
        ("annotation", read_at(names_in_full(graph, hint[1], place), imported_in(func), _line_around(func))) if hint[0] == "sent" else hint
    )


_CONTEXT_MANAGER_HOOKS = frozenset((*_SYNC_CONTEXT_METHODS, *_ASYNC_CONTEXT_METHODS))


# Entering a context manager is no step of a chain: it does not count in its depth.
_ENTERS = frozenset({_SYNC_CONTEXT_METHODS[0], _ASYNC_CONTEXT_METHODS[0]})


def _assigned_hints(
    cls: SyntaxNode,
    module_hints: dict[str, tuple[str, str]],
    graph: KnowledgeGraph,
    cls_id: str,
    imported: Collection[str],
) -> dict[str, tuple[str, str]]:
    """Attribute -> hint of what class ``cls`` assigns to it, in its body (``x = ...``) and in its methods (``self.x = ...``), with
    the names of each method replaced by what they are there. Not one with a type of its own, whatever is assigned to it.
    ``imported``: the names that a function of the file imports itself; each is kept with the place that reads it (``read_at``)."""
    found: dict[str, set[tuple[str, str] | None]] = {}
    path, own, _ = cls_id.rsplit(":", 2)
    body = cls.child_by_field_name("body")
    in_body = class_attributes(cls, own, methods=False)[0]
    if imported:
        line = cls.start_point[0] + 1
        in_body = {name: list(_hint_read_at((hint[0], hint[1]), imported, line)) for name, hint in in_body.items()}
        module_hints = {name: _hint_read_at(hint, imported, 0) for name, hint in module_hints.items()}
    for child, _ in scope_statements(body) if body is not None else ():
        func = child.child_by_field_name("definition") if child.type == "decorated_definition" else child
        if any(d.type == "decorator" and name_text(d).startswith("@staticmethod") for d in child.children):
            continue  # its first parameter is any object
        if func is not None and func.type == "function_definition":
            name = name_text(func.child_by_field_name("name"))
            place = Node(id=f"{path}:{own}.{name}:{NodeKind.METHOD}", name="", kind=NodeKind.METHOD, file_path=path)
            _collect_self_assignments(func, module_hints, found, (graph, place), imported)
        elif child.type == "expression_statement" and child.named_children and child.named_children[0].type == "assignment":
            _collect_class_value(child.named_children[0], in_body, module_hints, found)
    out = {attr: _one_of(hints) for attr, hints in found.items() if _OWN_TYPE not in hints}
    return {attr: hint for attr, hint in out.items() if hint is not None}


def _collect_class_value(
    assignment: SyntaxNode,
    in_body: dict[str, list[str]],
    module_hints: dict[str, tuple[str, str]],
    found: dict[str, set[tuple[str, str] | None]],
) -> None:
    """``x = <value>`` or ``x: T`` in a class body; ``in_body``: what the parser read there (``class_attributes``)."""
    left = assignment.child_by_field_name("left")
    if left is None or left.type != "identifier":
        return
    values, hint = found.setdefault(name_text(left), set()), in_body.get(name_text(left))
    for value, falsy in _value_alternatives(assignment.child_by_field_name("right")):
        known = module_hints.get(name_text(value)) if value.type == "identifier" else None
        if falsy:
            values.add(_as_falsy(known, falsy))
            continue
        if known is None and hint is not None and _holds_class(hint):
            values.add(_OWN_TYPE)
        else:
            values.add(known or (_written_out(value) if value.type in _WRITTEN_OUT else None if hint is None else (hint[0], hint[1])))
    if assignment.child_by_field_name("type") is not None:
        values.add(_OWN_TYPE)
