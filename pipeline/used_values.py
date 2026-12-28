"""What a value can be when nothing says its type: ``def pay(cart): return cart.total()``.

Only a class that has everything that the code uses on the value can stand there. So a call on a parameter without a type, or on a field that
is set from one, leads to the methods of each class of the repository that

- has every attribute that the function reads or calls on it, or the class on its field, itself or from a class above;
- where what is called is a method, and takes the arguments of each call.

A class of the tests counts for the calls of the tests alone. It is always a possible link, never a certain one: a caller may pass
something of their own. And there is none when a type of Python fits as
well: ``match.group(1)`` is ``re.Match``'s, although a class of the repository has a ``group``, too. For that the types are asked themselves,
those of the builtins and of the library modules that the repository imports.

Each file keeps its open calls (``OPEN_VALUES`` on its node), and the classes are looked at anew in every build: one that comes later, in a file
that nobody here names, can stand there, too.
"""

from __future__ import annotations

import ast
import functools
import hashlib
import inspect
import json
import sys
import types
from collections.abc import Container, Iterator, Mapping
from typing import TYPE_CHECKING, Any

import tree_sitter_python
from tree_sitter import Language, Query, QueryCursor
from tree_sitter import Node as SyntaxNode

from code_intel.constants import MAY_RUN, TYPING_ONLY, USED_ON_VALUE, EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from code_intel.review.signatures import CallSite, Param, Signature, bind
from pipeline.languages.of_file import is_python
from pipeline.overrides import types_of_module
from pipeline.py_imports import records
from pipeline.source import parse_python

if TYPE_CHECKING:  # the call tracer asks this module
    from pipeline.call_tracer import RawCall, _ClassResolver

PY_LANGUAGE = Language(tree_sitter_python.language())

#: File node metadata: [the names that are used on a value, [[caller, method, line, arguments by place, names of the others, whether there is a
#: ``*``, whether there is a ``**``], ...], optionally the classes ruled out] for each open value.
OPEN_VALUES = "open_values"
TIER = USED_ON_VALUE


# -- what a file says


#: ``x.colour``, whatever is done with it.
_ON_A_VALUE = Query(PY_LANGUAGE, "(attribute object: [(identifier) (attribute)] @value attribute: (identifier) @name)")


def open_values(linked: list[RawCall], unlinked: list[RawCall], classes: _ClassResolver) -> list[list[Any]]:
    """The values of one file on which a call has no link, and that a parameter without a type brings, for :data:`OPEN_VALUES`. Where
    another call on the same value has a type without a guard, it can answer for the whole value. A guard speaks only for its own sites."""
    asked = [call for call in unlinked if _can_guess(call) and not call.text_methods and _value(call) is not None and not call.as_value]
    if not asked:
        return []
    held: dict[tuple[str, str, tuple[str, ...]], list[RawCall]] = {}
    origins = _Origins(classes)
    for call in asked:
        if (owner := origins.of(call)) is not None:
            held.setdefault((*owner, _excluded(call, classes)), []).append(call)
    owners: dict[str, list[str]] = {}
    for owner, name, _ in held:
        owners.setdefault(name, []).append(owner)

    def can_be_held(where: str, name: str) -> bool:
        return any(_is_in(where, owner) for owner in owners.get(name, ()))

    known = {origins.of(call) for call in linked if not call.guarded and (value := _value(call)) is not None and can_be_held(*value)}
    checked_sites = {call.at for calls in (linked, unlinked) for call in calls if call.guarded and call.at is not None}
    used_in = functools.cache(lambda owner: _used_in(owner, classes, checked_sites))
    found = []
    for (owner, name, excluded), open_calls in held.items():
        if (owner, name) in known:
            continue
        names = used_in(owner).get(name, set()) | {call.call_name for call in open_calls}
        shapes = [_shape(call, classes) for call in open_calls]
        if all(shape is not None for shape in shapes):
            rows = [
                [c.caller_node_id, c.call_name, c.call_line, list(c.call_at or ()), *shape]
                for c, shape in zip(open_calls, shapes, strict=True)
                if shape is not None
            ]
            found.append([sorted(names), rows, list(excluded)] if excluded else [sorted(names), rows])
    return found


def _can_guess(call: RawCall) -> bool:
    return not call.guarded or (call.receiver_hint is not None and call.receiver_hint[0] == "not_instance")


def _excluded(call: RawCall, classes: _ClassResolver) -> tuple[str, ...]:
    """Resolve the exclusions in the same scope that evaluated this call."""
    hint = call.receiver_hint
    if not call.guarded or hint is None or hint[0] != "not_instance":
        return ()
    names = hint[1].partition("|")[0].split(",")
    with classes._read_with(classes.own_imports.seen_from(call.read_in or call.caller_node_id)):
        excluded, _ = classes.ruled_out_classes(names, call.caller_file, call.scope_hints)
    return tuple(sorted(set(excluded)))


def _used_in(owner: str, classes: _ClassResolver, checked_sites: Container[tuple[int, int]]) -> dict[str, set[str]]:
    """What the source of a function or a class reads, sets or calls on each name, and on each ``self.x``. The call tracer does not say it: it
    leaves out what nothing of the repository is called."""
    node = classes.graph.get_node(owner)
    statement = classes.statement(node) if node is not None else None
    found: dict[str, set[str]] = {}
    for _, parts in QueryCursor(_ON_A_VALUE).matches(statement) if statement is not None else ():
        attr = parts["name"][0]
        if (attr.start_point.row + 1, attr.start_point.column) not in checked_sites:
            found.setdefault(_text(parts["value"][0]), set()).add(_text(attr))
    return found


def _is_in(where: str, owner: str) -> bool:
    """Whether a function is ``owner``, or stands in it; or whether it is that class."""
    return where == owner or where.startswith(f"{owner.rsplit(':', 1)[0]}.")


def _value(call: RawCall) -> tuple[str, str] | None:
    """The value that a call or a read is on: a name in a function, or ``self.x`` in a class; None for anything else."""
    if call.call_type == "attribute" and call.receiver is not None and call.receiver.isidentifier():
        return call.caller_node_id, call.receiver
    if call.call_type == "self_attr_method" and call.enclosing_class_id is not None and call.attr_chain:
        return call.enclosing_class_id, f"self.{call.attr_chain[0]}"
    return None


def _shape(call: RawCall, classes: _ClassResolver) -> tuple[int, list[str], bool, bool] | None:
    """(arguments by place, names of the others, whether there is a ``*``, whether there is a ``**``); None when the object itself is
    handed over: then the value is a class, and its method is called on that object (``base.get_tokens(self, text)``)."""
    node = _call_at(call, classes)
    given = node.child_by_field_name("arguments") if node is not None else None
    if given is None:
        return 0, [], True, True
    if given.type == "generator_expression":  # cart.add(item for item in items)
        return 1, [], False, False
    by_place, names, star, dstar = 0, [], False, False
    for part in given.named_children:
        if part.type == "keyword_argument":
            names.append(_text(part.child_by_field_name("name")))
        elif part.type == "list_splat":
            star = True
        elif part.type == "dictionary_splat":
            dstar = True
        elif part.type != "comment":
            if by_place == 0 and part.type == "identifier" and part.text == b"self":
                return None
            by_place += 1
    return by_place, names, star, dstar


def _call_at(call: RawCall, classes: _ClassResolver) -> SyntaxNode | None:
    root = classes.tree(call.caller_file)
    if root is None or call.at is None:
        return None
    place = (call.at[0] - 1, call.at[1])
    node = root.descendant_for_point_range(place, place)
    while node is not None and node.type != "call":
        node = node.parent
    return node


class _Origins:
    """Which values a parameter without a type brings."""

    def __init__(self, classes: _ClassResolver) -> None:
        self._classes = classes
        self._known: dict[tuple[str, str], tuple[str, str] | None] = {}

    def of(self, call: RawCall) -> tuple[str, str] | None:
        """The function whose parameter it is and its name, or the class whose field it is; None when anything else can be there."""
        value = _value(call)
        assert value is not None
        if value not in self._known:
            where, name = value
            self._known[value] = (
                self._parameter(where, name) if not name.startswith("self.") else value if self._field(where, name[5:]) else None
            )
        return self._known[value]

    def _parameter(self, where: str, name: str) -> tuple[str, str] | None:
        """``where`` or a function around it, when that has a parameter of the name without a type and no other thing under the name."""
        node = self._classes.graph.get_node(where)
        while node is not None and node.kind in (NodeKind.FUNCTION, NodeKind.METHOD) and not self._is_called_by_pytest(node):
            written = self._classes.statement(node)
            if written is None or _is_bound_again(written, name):
                return None
            if name in (
                has := _parameters(_text(written.child_by_field_name("parameters")), node.kind == NodeKind.METHOD and not _is_static(node))
            ):
                return (node.id, name) if has[name] else None
            path, qualified, _ = node.id.rsplit(":", 2)
            around = qualified.rpartition(".")[0]
            kinds = (NodeKind.FUNCTION, NodeKind.METHOD) if around else ()
            node = next((n for kind in kinds if (n := self._classes.graph.get_node(f"{path}:{around}:{kind}")) is not None), None)
        return None

    def _field(self, class_id: str, name: str) -> bool:
        """Whether a class, or one above it, sets the field from such a parameter, and nothing says its type."""
        from_parameter = False
        for above in self._classes.lineage(class_id):
            cls = self._classes.graph.get_node(above)
            if cls is None or name in ((cls.metadata or {}).get("attr_types") or {}):
                return False
            from_parameter = from_parameter or name in self._set_from_parameters(cls)
        return from_parameter

    def _set_from_parameters(self, cls: Node) -> set[str]:
        path, qualified, _ = cls.id.rsplit(":", 2)
        found = _set_from_parameters(self._classes.statement(cls))
        methods = {method: self._classes.graph.get_node(f"{path}:{qualified}.{method}:{NodeKind.METHOD}") for _, method in found}
        return {field for field, method in found if (node := methods[method]) is None or not self._is_called_by_pytest(node)}

    def _is_called_by_pytest(self, node: Node) -> bool:
        """A test or a fixture: what it is given is what the fixture of that name returns, and no caller's own."""
        return self._classes.fixtures.is_one(node) or (bool(node.is_test) and node.name.startswith("test"))


@functools.lru_cache(maxsize=256)
def _set_from_parameters(cls: SyntaxNode | None) -> frozenset[tuple[str, str]]:
    """The fields that a class sets from a parameter without a type, each with the name of the method that does: ``self.clock = clock``,
    ``self.store = store or Store()``."""
    found: set[tuple[str, str]] = set()
    for captures in _matches(_FIELDS, cls):
        attribute, value = captures["name"], captures["value"]
        method = attribute.parent
        while method is not None and method.type != "function_definition":
            method = method.parent
        if method is not None:
            has = _parameters(_text(method.child_by_field_name("parameters")), True)
            if any(has.get(name) for name in _names_of(value)):
                found.add((_text(attribute), _text(method.child_by_field_name("name"))))
    return frozenset(found)


def _names_of(value: SyntaxNode) -> Iterator[str]:
    """The names that a value is one of: ``store`` of ``store or Store()``."""
    if value.type == "identifier":
        yield _text(value)
    elif value.type in ("boolean_operator", "conditional_expression", "parenthesized_expression"):
        for part in value.named_children:
            yield from _names_of(part)


def _is_bound_again(function: SyntaxNode, name: str) -> bool:
    """Whether a function puts something under a name that may be another thing. ``if clock is None: clock = None`` does not."""
    for captures in _matches(_BINDINGS, function.child_by_field_name("body")):
        value = captures.get("value")
        if (value is None or value.type != "none") and name in _targets(captures["target"]):
            return True
    return False


def _targets(target: SyntaxNode) -> set[str]:
    found, todo = set(), [target]
    while todo:
        part = todo.pop()
        if part.type == "identifier":
            found.add(_text(part))
        elif part.type in ("pattern_list", "tuple_pattern", "list_pattern", "list_splat_pattern", "as_pattern_target", "tuple", "list"):
            todo.extend(part.named_children)
    return found


_FIELDS = '(assignment left: (attribute object: (identifier) @self attribute: (identifier) @name) right: (_) @value (#eq? @self "self"))'
_BINDINGS = (
    "(assignment left: (_) @target right: (_) @value) (for_statement left: (_) @target) (named_expression name: (_) @target)"
    " (as_pattern alias: (_) @target)"
    # in a comprehension, a lambda or a ``case``, and by an import: another thing has the name there
    " (for_in_clause left: (_) @target) (lambda_parameters [(identifier) @target (default_parameter name: (_) @target)])"
    " (case_pattern (dotted_name . (identifier) @target .)) (splat_pattern (identifier) @target)"
    " (import_statement name: (dotted_name . (identifier) @target)) (import_from_statement name: (dotted_name . (identifier) @target))"
    " (aliased_import alias: (_) @target)"
)


@functools.cache
def _query(text: str) -> Query:
    return Query(PY_LANGUAGE, text)


def _matches(query: str, node: SyntaxNode | None) -> Iterator[dict[str, SyntaxNode]]:
    if node is not None:
        for _, captures in QueryCursor(_query(query)).matches(node):
            yield {name: nodes[0] for name, nodes in captures.items()}


@functools.lru_cache(maxsize=4096)
def _parameters(written: str, bound: bool) -> Mapping[str, bool]:
    """The parameters of a function -> whether nothing says what one is. ``bound``: the first is the object itself."""
    arguments = _arguments(written)
    if arguments is None:
        return {}
    by_place = [*arguments.posonlyargs, *arguments.args]
    found = {part.arg: part.annotation is None for part in [*by_place, *arguments.kwonlyargs]}
    found |= {part.arg: False for part in (arguments.vararg, arguments.kwarg) if part is not None}  # a tuple, a dictionary
    if bound and by_place:
        found[by_place[0].arg] = False
    return found


def _arguments(written: str) -> ast.arguments | None:
    try:
        function = parse_python(f"def f{written}: ...").body[0]
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None
    return function.args if isinstance(function, ast.FunctionDef) else None


def _is_static(node: Node) -> bool:
    return "@staticmethod" in (node.decorators or ())


def _text(node: SyntaxNode | None) -> str:
    return (node.text or b"").decode("utf-8", errors="replace") if node is not None else ""


# -- what the repository has


def link_used_values(graph: KnowledgeGraph, classes: _ClassResolver) -> int:
    """The links of every open value, from the records of all files and the classes there are now. The old ones are gone from the graph."""
    open_ = [row for node in graph.iter_nodes() if node.kind == NodeKind.FILE for row in (node.metadata or {}).get(OPEN_VALUES, ())]
    if not open_:
        return 0
    has = _who_has(graph, classes)
    python = _PythonTypes(graph)
    of_tests = {node.id for node in graph.iter_nodes() if node.kind == NodeKind.CLASS and node.is_test}
    added: list[Edge] = []
    for names, calls, *exclusions in open_:
        able = set.intersection(*(has.get(name, set()) for name in names))
        in_test = any((caller := graph.get_node(call[0])) is not None and caller.is_test for call in calls)
        able = {cls for cls in able if in_test or cls not in of_tests}
        if exclusions:
            removed = set(exclusions[0])
            able = {cls for cls in able if classes._certain_bases(cls).isdisjoint(removed)}
        able = {cls for cls in able if all(_takes(classes, cls, method, *shape) for _, method, _, _, *shape in calls)}
        if not able or python.fits(names, calls):
            continue
        used = ", ".join(names[:_SHOWN]) + (f" and {len(names) - _SHOWN} more" if len(names) > _SHOWN else "")
        why = f"nothing says what the value is; this class has all that is used on it: {used}"
        for caller, method, line, at, *_ in calls:
            for target in sorted({found for cls in able if (found := classes.lookup(cls, method)) is not None} - {caller}):
                meta = {"call_line": line, "resolution_tier": TIER, "derived": True, "call_type": "attribute", "why": why} | (
                    {"call_at": at} if at else {}
                )
                added.append(Edge(caller, target, EdgeType.CALLS, MAY_RUN, meta))
    python.keep()
    pairs = {(e.source_id, e.target_id) for e in added}
    linked = {pair for e in graph.iter_edges() if e.type == EdgeType.CALLS and (pair := (e.source_id, e.target_id)) in pairs}
    links = [e for e in added if (e.source_id, e.target_id) not in linked]  # else another call there leads to it, more surely
    for edge in links:
        graph.add_edge(edge)
    return len(links)


_SHOWN = 3


def drop_known(graph: KnowledgeGraph, known: Container[tuple[str, int, int | str]]) -> None:
    """Of each value that an index knows, by one of its uses (file, line, and the column or, without one, the name), nothing is left to guess:
    its links go, and no later build asks about it, until its file is read again."""
    gone: set[tuple[str, int, tuple[int, ...]]] = set()
    for node in graph.iter_nodes():
        values = (node.metadata or {}).get(OPEN_VALUES) if node.kind == NodeKind.FILE else None
        if not values:
            continue
        left = []
        for row in values:
            calls = row[1]
            if any((node.file_path, at[0], use) in known for _, method, _, at, *_ in calls if at for use in (at[1], method)):
                gone |= {(caller, line, tuple(at)) for caller, _, line, at, *_ in calls}
            else:
                left.append(row)
        others = {k: v for k, v in (node.metadata or {}).items() if k != OPEN_VALUES}
        node.metadata = others | ({OPEN_VALUES: left} if left else {})
    guessed = (e for e in graph.get_edges(edge_type=EdgeType.CALLS) if (e.metadata or {}).get("resolution_tier") == TIER)
    graph.remove_edges([e for e in guessed if (e.source_id, e.metadata["call_line"], tuple(e.metadata.get("call_at") or ())) in gone])


def _who_has(graph: KnowledgeGraph, classes: _ClassResolver) -> dict[str, set[str]]:
    """An attribute -> the classes of the repository that have it, themselves or from one above."""
    own: dict[str, set[str]] = {}
    for class_id, name in classes.methods:
        own.setdefault(class_id, set()).add(name)
    found: dict[str, set[str]] = {}
    nodes = [node for node in graph.iter_nodes() if node.kind == NodeKind.CLASS and is_python(node)]
    for node in nodes:
        meta = node.metadata or {}
        own.setdefault(node.id, set()).update(meta.get("attr_types") or (), meta.get("attr_names") or ())
    for node in nodes:
        for above in classes.lineage(node.id):
            for name in own.get(above, ()):
                found.setdefault(name, set()).add(node.id)
    return found


def _takes(classes: _ClassResolver, class_id: str, method: str, by_place: int, names: list[str], star: bool, dstar: bool) -> bool:
    """Whether the call with these arguments (:func:`_shape`) can be one of the class's method."""
    found = classes.graph.get_node(classes.lookup(class_id, method) or "")
    if found is None or TYPING_ONLY in (found.metadata or {}):
        return False  # a field that holds a function is asked by nobody here; and no object is of a class that only a type checker sees
    if any("property" in decorator for decorator in found.decorators or ()):
        return True
    return _fits(Signature.parse(found.parameters), by_place + (not _is_static(found)), tuple(names), star, dstar)


@functools.lru_cache(maxsize=65536)
def _fits(signature: Signature | None, by_place: int, names: tuple[str, ...], star: bool, dstar: bool) -> bool:
    """Whether Python can give a function these arguments, the object itself among them. No signature says nothing against it."""
    return signature is None or not bind(signature, CallSite(by_place, names, star, dstar, line=0))


class _PythonTypes:
    """The types of Python that a value of the repository can be: the builtins, what ``open()`` gives, and those of each library module that a
    file imports."""

    def __init__(self, graph: KnowledgeGraph) -> None:
        modules = {"builtins", "io"}
        for node in graph.iter_nodes():
            if node.kind == NodeKind.FILE and is_python(node):
                modules |= {path for record in records(node) if (path := record.get("module_path")) and not record.get("dot_count")}
        self._modules = sorted(modules)
        self._graph, self._key = graph, hashlib.sha256("\n".join([sys.version, *self._modules]).encode()).hexdigest()[:16]
        self._before, self._now = graph.python_fits(self._key), dict[str, bool]()

    @functools.cached_property
    def _types(self) -> dict[type, frozenset[str]]:
        return {type_: names for module in self._modules for type_, names in types_of_module(module).items()}

    def keep(self) -> None:
        """For the next update: importing the modules is most of the work."""
        self._graph.keep_python_fits(self._key, self._now)

    def fits(self, names: list[str], calls: list[list[Any]]) -> bool:
        asked = json.dumps([names, sorted([method, *shape] for _, method, _, _, *shape in calls)])
        if asked not in self._now:
            self._now[asked] = self._before[asked] if asked in self._before else self._any_fits(names, calls)
        return self._now[asked]

    def _any_fits(self, names: list[str], calls: list[list[Any]]) -> bool:
        used = frozenset(names)
        return any(
            used <= has and all(_python_takes(type_, method, *shape) for _, method, _, _, *shape in calls)
            for type_, has in self._types.items()
        )


def _python_takes(type_: type, method: str, by_place: int, names: list[str], star: bool, dstar: bool) -> bool:
    signature, on_object = _python_signature(type_, method)
    return _fits(signature, by_place + on_object, tuple(names), star, dstar)


_KINDS = {
    inspect.Parameter.POSITIONAL_ONLY: "posonly",
    inspect.Parameter.POSITIONAL_OR_KEYWORD: "pos",
    inspect.Parameter.VAR_POSITIONAL: "varargs",
    inspect.Parameter.KEYWORD_ONLY: "kwonly",
    inspect.Parameter.VAR_KEYWORD: "varkw",
}


@functools.cache
def _python_signature(type_: type, method: str) -> tuple[Signature | None, bool]:
    """What a method of a type of Python takes, None where one written in C does not say; and whether the object is its first argument."""
    try:
        written = inspect.getattr_static(type_, method)
        parts = inspect.signature(getattr(type_, method)).parameters.values()
    except (ValueError, TypeError, AttributeError):
        return None, True
    signature = Signature(tuple(Param(part.name, _KINDS[part.kind], part.default is not part.empty) for part in parts))
    return signature, not isinstance(written, (staticmethod, classmethod, types.ClassMethodDescriptorType))
