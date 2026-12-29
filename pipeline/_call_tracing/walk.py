"""Call tracing: walk."""

from __future__ import annotations

import bisect
import functools
import re
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from tree_sitter import Node as SyntaxNode
from tree_sitter import Parser

from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from pipeline._call_tracing.bindings import _LAYER, _changed_at_heads, _collect_receiver_hints, _hints_at, _seen_inside
from pipeline._call_tracing.callee_syntax import (
    _add_value_ref,
    _Alias,
    _collect_local_aliases,
    _context_manager_calls,
    _extract_decorator_calls,
    _parse_call_node,
    _text_calls,
    _walk_for_calls,
)
from pipeline._call_tracing.expressions import (
    _around,
    _given_by_pytest,
    _in_class_body,
    _named_defaults,
    _sent_in_words,
    _type_comprehension_calls,
)
from pipeline._call_tracing.model import PY_LANGUAGE, RawCall
from pipeline._call_tracing.scope_syntax import (
    _IMPORTS,
    _INNER_SCOPES,
    _SCOPE_READS,
    _VALUE_NODES,
    _aliases_in_class,
    _binding_nodes,
    _collect_local_bindings,
    _is_builtin,
    _made_for,
    _module_of,
    _named_at,
    _names_bound_by,
    _one_of,
    _only_read,
    _pack,
    _param_names,
    _places,
    _scope_nodes,
    _Stands,
)
from pipeline.parse_cache import cached_parse
from pipeline.py_declared_types import name_text
from pipeline.py_text import TEXT_NODES
from pipeline.source import Places, read_source
from pipeline.syntax_search import captures

if TYPE_CHECKING:
    from pipeline._call_tracing.bindings import _Rebound
    from pipeline._call_tracing.model import _T, _Called, _Named


class _Found(list[RawCall]):
    """The calls and uses of a file, as they are found. ``named``: what anything of the repository is called; any other name that is read
    leads to none of it."""

    def __init__(self, named: _Named) -> None:
        super().__init__()
        self.named = named
        self.comps: list[
            tuple[Any, int, int]
        ] = []  # the comprehensions and lambdas outside of functions, as `_walk_scope_calls` lists them


# ---------------------------------------------------------------------------
# Call extraction
# ---------------------------------------------------------------------------


def _extract_calls_from_file(
    file_path: str,
    graph: KnowledgeGraph,
    repo_path: Path,
    parser: Parser,
    named: _Named,
) -> list[RawCall]:
    """Extract all call expressions from function/method bodies in a file, and the names it reads."""
    try:
        source = read_source(repo_path / file_path)
    except OSError:
        return []

    tree = cached_parse(parser, source)
    if tree.root_node.has_error:
        return []

    calls = _Found(named)
    file_node_id = f"{file_path}:{Path(file_path).name}:File"

    # Known types of module-level names (``_console = Console()``): module calls use them, and so do
    # functions for names they don't bind themselves
    file_reads = _FileReads.of(tree.root_node)
    module_hints = _collect_receiver_hints(tree.root_node, found=file_reads.nodes)

    # Build a map of function/class nodes in this file for caller ID construction
    _extract_from_children(
        tree.root_node.children,
        calls,
        file_path,
        file_node_id,
        graph,
        module_hints=module_hints,
        file_reads=file_reads,
    )

    file_defs = _unimported_file_defs(tree.root_node)
    if file_defs:
        for raw in calls:
            raw.file_defs = file_defs

    # Receiver types for calls made at module scope (e.g. ``__main__`` blocks)
    for raw in calls:
        if (raw.read_in or raw.caller_node_id) == file_node_id and raw.scope_hints is None:
            raw.scope_hints = module_hints
            if raw.call_type == "attribute" and raw.receiver_hint is None:
                raw.receiver_hint = module_hints.get(raw.receiver or "")
    _type_comprehension_calls(calls.comps, calls)
    _prove_recursion(tree.root_node, calls, file_reads, graph)

    places = Places(source)
    for raw in calls:
        if (place := raw.written or raw.at) is not None:
            line, column = places.at(place[0] - 1, place[1])
            raw.call_at = (line, column)
    return calls


def _prove_recursion(root: SyntaxNode, calls: list[RawCall], reads: _FileReads, graph: KnowledgeGraph) -> None:
    """Prove a bare recursive call independently of the ordinary call and use resolver."""
    by_caller: dict[str, tuple[SyntaxNode, _Alias, bool] | None] = {}
    scopes: dict[SyntaxNode, dict[str, list[SyntaxNode]]] = {}
    index = None
    for call in calls:
        if call.call_type != "simple" or call.as_value or call.one_of or call.postponed or call.at is None:
            continue
        _, qualified, kind = call.caller_node_id.rsplit(":", 2)
        if kind != NodeKind.FUNCTION or qualified.rsplit(".", 1)[-1] != call.call_name:
            continue
        if "." in qualified:
            if (call.local_defs or {}).get(call.call_name) != call.caller_node_id:
                continue
        elif call.call_name in call.local_names | call.local_imports:
            continue
        if call.caller_node_id not in by_caller:
            if index is None:
                index = _recursion_index(root, reads, scopes)
            fn = graph.get_node(call.caller_node_id)
            by_caller[call.caller_node_id] = _recursive_binding(root, reads, scopes, *index, fn) if fn is not None else None
        if (found := by_caller[call.caller_node_id]) is not None:
            definition, alias, rebound = found
            call.recursive = all(
                _reads_definition(root, definition, alias, rebound, (line - 1, column)) for line, column in (call.at, *call.also_at)
            )


def _binding_sites(
    body: SyntaxNode, reads: _FileReads, scopes: dict[SyntaxNode, dict[str, list[SyntaxNode]]]
) -> dict[str, list[SyntaxNode]]:
    """Index the binding statements once per scope, even if many names recurse there."""
    if body not in scopes:
        sites: dict[str, list[SyntaxNode]] = {}
        for node in _binding_nodes(body, reads.under(body)):
            for name in _names_bound_by(node):
                sites.setdefault(name, []).append(node)
        scopes[body] = sites
    return scopes[body]


def _recursion_index(
    root: SyntaxNode, reads: _FileReads, scopes: dict[SyntaxNode, dict[str, list[SyntaxNode]]]
) -> tuple[dict[tuple[int, str], SyntaxNode], dict[SyntaxNode, set[str]]]:
    """Index definitions by source line and writes through global or nonlocal declarations by owning scope."""
    definitions: dict[tuple[int, str], SyntaxNode] = {}
    shared: dict[SyntaxNode, set[str]] = {}
    for declared in reads.nodes:
        if declared.type == "function_definition":
            definitions.setdefault((declared.start_point.row + 1, name_text(declared.child_by_field_name("name"))), declared)
            continue
        if declared.type not in ("global_statement", "nonlocal_statement"):
            continue
        scope = declared.parent
        while scope is not None and scope.type not in ("function_definition", "class_definition"):
            scope = scope.parent
        if scope is None or (block := scope.child_by_field_name("body")) is None:
            continue
        sites = _binding_sites(block, reads, scopes)
        written = {
            name
            for name in _names_bound_by(declared)
            if any(
                _places(node, block, name) for node in sites.get(name, ()) if node.type not in ("global_statement", "nonlocal_statement")
            )
        }
        if not written:
            continue
        if declared.type == "global_statement":
            shared.setdefault(root, set()).update(written)
            continue
        while (scope := _around(scope)) is not None:
            if (body := scope.child_by_field_name("body")) is not None:
                shared.setdefault(body, set()).update(written)
    return definitions, shared


def _recursive_binding(
    root: SyntaxNode,
    reads: _FileReads,
    scopes: dict[SyntaxNode, dict[str, list[SyntaxNode]]],
    definitions: dict[tuple[int, str], SyntaxNode],
    shared: dict[SyntaxNode, set[str]],
    fn: Node,
) -> tuple[SyntaxNode, _Alias, bool] | None:
    """Find the definition and the places that can bind its name in the same namespace."""
    definition = definitions.get((fn.start_line, fn.name)) if fn.start_line is not None else None
    if definition is None:
        return None
    owner = _around(definition)
    own = definition.child_by_field_name("body")
    if own is not None and any(
        node.type in _IMPORTS or (owner is not None and node.type == "global_statement")
        for node in _binding_sites(own, reads, scopes).get(fn.name, ())
    ):
        return None
    body = owner.child_by_field_name("body") if owner is not None else root
    if body is None:
        return None
    places = []
    rebound = fn.name in shared.get(body, ())
    for node in _binding_sites(body, reads, scopes).get(fn.name, ()):
        if node.type in ("global_statement", "nonlocal_statement"):
            return None  # this definition writes a name whose namespace is outside the one being proved
        bound = _places(node, body, fn.name)
        if not bound:
            continue
        places.extend(bound)
        rebound |= node.id != definition.id and (node.start_byte >= definition.end_byte or node.type == "function_definition")
    return definition, _Alias(fn.name, tuple(sorted(places, key=lambda binding: binding.at)), False), rebound


def _reads_definition(root: SyntaxNode, definition: SyntaxNode, alias: _Alias, rebound: bool, point: tuple[int, int]) -> bool:
    read = root.descendant_for_point_range(point, point)
    if read is None or alias._is_another(read):
        return False
    body = definition.child_by_field_name("body")
    if body is not None and body.start_byte <= read.start_byte < body.end_byte:
        return not rebound  # the cell is read when the function or the closure inside it runs
    if (binding := alias._bound_above(read)) is not None:
        return binding.at == definition.start_byte
    parent = definition.parent
    if parent is not None and parent.type == "decorated_definition":
        parent = parent.parent
    return parent == root and definition.end_byte <= read.start_byte and not rebound


def _unimported_file_defs(root: Any) -> frozenset[str]:
    """Names of non-method ``def``/``class`` statements at any depth that the file never imports.

    The parser extracts only top-level and class-level definitions, so a def under a module-level
    ``if``/``try``, under ``__main__`` or nested in a function has no node. A bare call to such a
    name is that local def: it must not be name-matched to a same-named symbol elsewhere. A name
    the file also imports (e.g. ``try: from x import f`` / ``except ImportError: def f``) stays
    ambiguous, and methods never count, since a bare name cannot reach a method.

    A tree-sitter query finds the definitions and imports (in C: a Python walk of every node cost more than the rest
    of this function); only the definitions are walked up, to tell methods apart.
    """
    groups: dict[str, list[Any]] = captures(_file_defs_query(), root)
    defs: set[str] = set()
    for node in groups.get("def", []):
        name = node.child_by_field_name("name")
        if name is not None and not _in_class_body(node):
            defs.add(name.text.decode("utf-8", errors="replace"))
    imported: set[str] = set()
    for node in groups.get("imp", []):
        for child in node.named_children:
            if child.type == "aliased_import":
                alias = child.child_by_field_name("alias")
                if alias is not None:
                    imported.add(alias.text.decode("utf-8", errors="replace"))
            elif child.type == "dotted_name" and child != node.child_by_field_name("module_name"):
                imported.add(child.text.decode("utf-8", errors="replace").split(".")[0])
            elif child.type == "dotted_name" and node.type == "import_statement":
                imported.add(child.text.decode("utf-8", errors="replace").split(".")[0])
    return frozenset(defs - imported)


@functools.cache
def _file_defs_query() -> Any:
    from tree_sitter import Query

    return Query(PY_LANGUAGE, "[(function_definition) (class_definition)] @def [(import_statement) (import_from_statement)] @imp")


def _merged(cid: _T, bases: list[_T], orders: list[list[_T]]) -> tuple[list[_T], bool]:
    """The search order of a class from those of its ``bases``: next comes the first class at the front of a list that no
    list has further back; and whether each had one further back at some point, so that Python would reject the bases."""
    if len(bases) == 1:
        return [cid, *(c for c in orders[0] or bases if c != cid)], False
    waiting = [iter(order) for order in (*orders, bases)]
    fronts = [next(order, None) for order in waiting]
    behind = Counter(c for order in (*orders, bases) for c in order[1:])
    out, rejected = {cid: None}, False
    while True:
        for at, front in enumerate(fronts):
            while front is not None and front in out:
                front = fronts[at] = next(waiting[at], None)
                if front is not None:
                    behind[front] -= 1
        left = [front for front in fronts if front is not None]
        if not left:
            return list(out), rejected
        free = next((front for front in left if not behind[front]), None)
        rejected = rejected or free is None
        out[left[0] if free is None else free] = None


def _names(node: Any, name: str) -> bool:
    """Whether the text of *node* has *name* (``Box``, ``Outer.Box``) as a whole name, not as another one's attribute."""
    return re.search(rf"(?<![\w.]){re.escape(name)}(?!\w)", node.text.decode("utf-8", "replace")) is not None


@dataclass(frozen=True)
class _FileReads:
    """The nodes of a file the scope collectors read (``_SCOPE_READS``), in source order: one query of the file. Those
    under a def's body are a slice."""

    nodes: list[Any]
    starts: list[int]

    @classmethod
    def of(cls, root: Any) -> _FileReads:
        nodes = _scope_nodes(root, _SCOPE_READS)
        return cls(nodes, [n.start_byte for n in nodes])

    def under(self, node: Any) -> list[Any]:
        """The nodes below *node*: a node that starts inside *node* lies inside it."""
        lo = bisect.bisect_left(self.starts, node.start_byte)
        hi = bisect.bisect_left(self.starts, node.end_byte, lo)
        return [n for n in self.nodes[lo:hi] if n.id != node.id]


def _extract_from_children(
    children: list[Any],
    out: _Found,
    file_path: str,
    file_node_id: str,
    graph: KnowledgeGraph,
    class_name: str | None = None,
    class_node_id: str | None = None,
    module_hints: dict[str, tuple[str, str]] | None = None,
    file_reads: _FileReads | None = None,
) -> None:
    """Walk top-level children to find function/class definitions and extract calls."""
    held: set[str] = set()  # what the class body has bound so far: a header sees it before the module's names
    for child in children:
        if class_name:
            held |= _bound_by(child)
        actual = child
        decorator_nodes: list[Any] = []

        if child.type == "decorated_definition":
            # Collect decorator nodes for later call extraction
            for dec_child in child.children:
                if dec_child.type == "decorator":
                    decorator_nodes.append(dec_child)
            definition = child.child_by_field_name("definition")
            if definition is None:
                continue
            actual = definition

        if actual.type == "function_definition":
            name_node = actual.child_by_field_name("name")
            if name_node is None:
                continue
            func_name = name_node.text.decode("utf-8", errors="replace")

            if class_name:
                caller_id = f"{file_path}:{class_name}.{func_name}:{NodeKind.METHOD}"
                enclosing_class_id = _existing(graph, class_node_id)
            else:
                caller_id = f"{file_path}:{func_name}:{NodeKind.FUNCTION}"
                enclosing_class_id = None
            if graph.get_node(caller_id) is None:
                # e.g. a def nested in a module-level ``if``/``try`` that the parser
                # does not extract: attribute its calls to the enclosing scope.
                caller_id = _existing(graph, class_node_id) or file_node_id

            # Calls in the body; nested defs are their own scopes (their node, when the parser extracted it)
            if actual.child_by_field_name("body") is not None:
                own_qual = caller_id.rsplit(":", 2)[1] if caller_id.endswith((f":{NodeKind.FUNCTION}", f":{NodeKind.METHOD}")) else None
                _trace_def_scope(
                    actual,
                    out,
                    caller_id,
                    own_qual,
                    file_path,
                    enclosing_class_id,
                    graph,
                    _Closure(module_hints or {}, reads=file_reads),
                )

            # The header (``db=Depends(get_db)``, ``Annotated[int, Query()]``) and the decorators run when the ``def``
            # executes: the enclosing class body or module calls them
            dec_owner = (_existing(graph, class_node_id) if class_name else None) or file_node_id
            header = len(out)
            _walk_header(actual, out, dec_owner, file_path, None, {}, caller_id)
            _apply_closure(out[header:], _Closure(module_hints or {}, frozenset(held - {func_name}), reads=file_reads))
            for dec_node in decorator_nodes:
                _extract_decorator_calls(dec_node, out, dec_owner, file_path, None, caller_id)

        elif actual.type == "class_definition":
            name_node = actual.child_by_field_name("name")
            if name_node is None:
                continue
            cls_name = name_node.text.decode("utf-8", errors="replace")
            full_cls_name = f"{class_name}.{cls_name}" if class_name else cls_name
            cls_node_id = f"{file_path}:{full_cls_name}:{NodeKind.CLASS}"

            # Class decorators run when the ``class`` statement executes: the enclosing scope calls them
            dec_owner = (_existing(graph, class_node_id) if class_name else None) or file_node_id
            for dec_node in decorator_nodes:
                _extract_decorator_calls(dec_node, out, dec_owner, file_path, None, _existing(graph, cls_node_id))

            # Calls in the header (``class A(make_base(X)):``)
            header = len(out)
            _walk_header(actual, out, dec_owner, file_path, None, {}, _existing(graph, cls_node_id))
            _apply_closure(out[header:], _Closure(module_hints or {}, frozenset(held - {cls_name}), reads=file_reads))

            # Recurse into class body for methods
            body = actual.child_by_field_name("body")
            if body:
                _extract_from_children(
                    body.children,
                    out,
                    file_path,
                    file_node_id,
                    graph,
                    class_name=full_cls_name,
                    class_node_id=cls_node_id,
                    module_hints=module_hints,
                    file_reads=file_reads,
                )

        else:
            # Module-level or class-body statement (assignments, ``if __name__ ==
            # "__main__":`` blocks, registrations, ...): calls here run at import or
            # class-creation time, so the File or Class node is the caller.
            _walk_scope_statement(
                child,
                out,
                file_path,
                file_node_id,
                graph,
                class_name,
                class_node_id,
            )


@dataclass(frozen=True)
class _Closure:
    """What a scope sees of the defs around it, as a closure does: their local names (a bare call to one is never
    a module symbol) and import bindings, their receiver hints (a class defined there as ``local_class``) unless
    rebound, their local aliases, and their nested defs and classes, callable by bare name."""

    hints: dict[str, tuple[str, str]]
    names: frozenset[str] = frozenset()
    imports: frozenset[str] = frozenset()
    defaults: dict[str, str] = field(default_factory=dict)
    aliases: dict[str, _Alias] = field(default_factory=dict)
    defs: dict[str, str] = field(default_factory=dict)
    reads: _FileReads | None = None  # the file's, for the collectors of each def scope
    own: str = ""  # the name of the method's own object (``_own_object``)


def _trace_def_scope(
    func_ts: Any,
    out: _Found,
    caller_id: str,
    caller_qual: str | None,
    file_path: str,
    enclosing_class_id: str | None,
    graph: KnowledgeGraph,
    outer: _Closure,
) -> None:
    """Extract the calls of one def's body, crediting them to ``caller_id``; each nested def is its own scope, and
    each nested class (``_trace_class_scope``) too.

    A nested scope sees this one the way a closure does (``_Closure``). A nested def's or class's decorators, a
    def's default values and a class's bases run when the ``def`` executes, so they belong to this scope. A def
    the parser did not extract is still its own scope, its calls credited here; a class it did not extract keeps
    all its calls here.
    """
    body = func_ts.child_by_field_name("body")
    # what the three collectors below read: the def body's slice of the file's
    found = [] if body is None else outer.reads.under(body) if outer.reads is not None else _scope_nodes(body, _SCOPE_READS)
    local_names, local_imports = _collect_local_bindings(func_ts, found)
    aliases = {k: v for k, v in outer.aliases.items() if k not in local_names}
    aliases.update(_collect_local_aliases(func_ts, found) if body is not None else {})
    nested: list[tuple[Any, list[Any]]] = []
    comps: list[tuple[Any, int, int]] = []
    start = len(out)
    _walk_scope_calls(body, out, caller_id, file_path, enclosing_class_id, aliases, nested, comps)
    placed: list[tuple[Any, str | None]] = []
    for defn, decorators in nested:
        placed.append((defn, _nested_node(defn, caller_qual, file_path, graph)))
        _walk_nested_header(defn, decorators, out, caller_id, file_path, enclosing_class_id, aliases, placed[-1][1])
        if placed[-1][1] is None and defn.type == "class_definition":
            block = defn.child_by_field_name("body")
            _walk_for_calls(block, out, caller_id, file_path, enclosing_class_id, _aliases_in_class(block, aliases))
    inner_ids = {nid.rsplit(":", 2)[1].rsplit(".", 1)[1]: nid for _, nid in placed if nid is not None}
    around = _seen_inside(func_ts, outer.hints, local_imports)
    scope = {k: v for k, v in around.items() if k not in local_names}
    place = Node(id=f"{file_path}:{caller_qual}:{NodeKind.FUNCTION}", name="", kind=NodeKind.FUNCTION, file_path=file_path)
    rebound: dict[str, _Rebound] = {}
    scope.update(
        _collect_receiver_hints(func_ts, outer=around, found=found, scope=(graph, place) if caller_qual else None, rebound=rebound)
    )
    scope = _given_by_pytest(func_ts, graph.get_node(caller_id) if caller_qual else None) | scope
    scope = _with_defs(scope, inner_ids, body, found)
    closure = _Closure(
        scope,
        outer.names | local_names,
        (outer.imports - local_names) | local_imports,
        {**{k: v for k, v in outer.defaults.items() if k not in local_names}, **_named_defaults(func_ts, outer.names, found)},
        aliases,
        {**{k: v for k, v in outer.defs.items() if k not in local_names}, **inner_ids},
        outer.reads,
        _own_object(func_ts) if _in_class_body(func_ts) else outer.own if outer.own not in local_names | local_imports else "",
    )
    for raw in out[start:]:
        if raw.receiver_hint is not None and "sent" in _pack(raw.receiver_hint):  # ``(yield a).f()``
            raw.receiver_hint = _changed_at_heads(raw.receiver_hint, functools.partial(_sent_in_words, func_ts, graph, place))
    _apply_closure(out[start:], closure, functools.partial(_hints_there, func_ts, rebound) if rebound else None)
    _type_comprehension_calls(comps, out)

    for defn, nid in placed:
        _trace_nested(defn, nid, out, caller_id, file_path, enclosing_class_id, graph, closure)


def _with_defs(
    scope: dict[str, tuple[str, str]],
    inner_ids: Mapping[str, str],
    body: SyntaxNode | None,
    found: list[SyntaxNode] | None = None,
) -> dict[str, tuple[str, str]]:
    """The hints of a scope with the classes and the defs that stand in it (``local_class``, ``local_def``: their nodes). A def with
    decorators is what these make of it, else itself; a name that something else binds, too, holds what that says."""
    if not inner_ids or body is None:
        return scope
    others = {
        name
        for node in _binding_nodes(body, found)
        if node.type not in ("function_definition", *_IMPORTS)
        for name in _names_bound_by(node)
    }
    hints = dict(scope)
    for name, nid in inner_ids.items():
        if nid.endswith(f":{NodeKind.CLASS}"):
            hints[name] = ("local_class", nid)
        elif name not in others:
            itself, made = ("local_def", nid), scope.get(name)
            layers = (made[1] if made[0] == "decorated" else _pack(made)) if made is not None else ""
            hints[name] = ("decorated", f"{layers}{_LAYER}{_pack(itself)}") if layers else itself
    return hints


def _trace_class_scope(
    cls_ts: Any,
    out: _Found,
    cls_id: str,
    file_path: str,
    graph: KnowledgeGraph,
    closure: _Closure,
) -> None:
    """Extract the calls of a class defined in a def. Its body's statements, its members' decorators and default
    values are the class's calls, as a module-level class body's are; each method is its own scope with the class
    as ``self``. All of them see the def's names through ``closure``: Python gives a method no view of its class
    body's names.
    """
    start = len(out)
    members: list[tuple[Any, list[Any]]] = []
    body = cls_ts.child_by_field_name("body")
    aliases = _aliases_in_class(body, closure.aliases)
    for child in body.children if body is not None else ():
        if not _collect_nested_def(child, members):
            _walk_for_calls(child, out, cls_id, file_path, None, aliases)
    qual = cls_id.rsplit(":", 2)[1]
    for defn, decorators in members:
        own_id = _nested_node(defn, qual, file_path, graph, NodeKind.METHOD)
        _walk_nested_header(defn, decorators, out, cls_id, file_path, None, aliases, own_id)
    _apply_closure(out[start:], closure)
    for defn, _ in members:
        nid = _nested_node(defn, qual, file_path, graph, NodeKind.METHOD)
        _trace_nested(defn, nid, out, cls_id, file_path, cls_id, graph, closure)


def _trace_nested(
    defn: Any,
    nid: str | None,
    out: _Found,
    owner_id: str,
    file_path: str,
    enclosing_class_id: str | None,
    graph: KnowledgeGraph,
    closure: _Closure,
) -> None:
    """Trace a def or class nested in ``owner_id``'s scope: a def as its own scope, credited to its node ``nid`` or,
    when the parser did not extract it, to the owner; a class only when it has a node (else the owner walked it)."""
    if defn.type == "class_definition":
        if nid is not None:
            _trace_class_scope(defn, out, nid, file_path, graph, closure)
        return
    own_qual = nid.rsplit(":", 2)[1] if nid else None
    _trace_def_scope(defn, out, nid or owner_id, own_qual, file_path, enclosing_class_id, graph, closure)


def _nested_node(
    defn: Any,
    owner_qual: str | None,
    file_path: str,
    graph: KnowledgeGraph,
    def_kind: str = NodeKind.FUNCTION,
) -> str | None:
    """The node of the def (a ``def_kind``) or class defined in ``owner_qual``; None when the parser did not
    extract it."""
    name = defn.child_by_field_name("name")
    if owner_qual is None or name is None:
        return None
    kind = NodeKind.CLASS if defn.type == "class_definition" else def_kind
    nid = f"{file_path}:{owner_qual}.{name.text.decode('utf-8', errors='replace')}:{kind}"
    return nid if graph.get_node(nid) is not None else None


def _walk_nested_header(
    defn: Any,
    decorators: list[Any],
    out: _Found,
    caller_id: str,
    file_path: str,
    enclosing_class_id: str | None,
    aliases: dict[str, _Alias],
    own_id: str | None,
) -> None:
    """A nested def's or class's decorators and header run when the enclosing scope reaches the statement: they are its
    calls."""
    for dec in decorators:
        _extract_decorator_calls(dec, out, caller_id, file_path, None, own_id)
    _walk_header(defn, out, caller_id, file_path, enclosing_class_id, aliases, own_id)


def _walk_header(
    defn: SyntaxNode,
    out: _Found,
    caller_id: str,
    file_path: str,
    enclosing_class_id: str | None,
    aliases: dict[str, _Alias],
    own_id: str | None,
) -> None:
    """The calls in a def's default values and annotations (``Annotated[int, Query()]``), or among a class's bases: made by
    ``caller_id``, which runs the statement, for the def or class ``own_id``. A function that is only named there is
    ``own_id``'s to use."""
    for part, annotation in _header_parts(defn):
        start = len(out)
        _walk_for_calls(part, out, caller_id, file_path, enclosing_class_id, aliases)
        if len(out) > start:
            _made_for(own_id, out[start:], annotation and _postpones_annotations(_module_of(defn)))
        if annotation and own_id is not None:
            out.extend(
                RawCall(
                    caller_node_id=own_id,
                    caller_file=file_path,
                    call_name=name,
                    call_line=part.start_point[0] + 1,
                    call_type="annotation",
                    arg_count=0,
                    receiver=None,
                    attr_chain=None,
                    enclosing_class_id=None,
                    no_type_if=unless,
                )
                for name, unless in _names_in_type(part)
            )


def _names_in_type(annotation: SyntaxNode) -> list[tuple[str, tuple[tuple[str, str], ...]]]:
    """The names a type is written with (``Optional[deps.SessionDep]``, ``"SessionDep"``), without what a call in it holds. Each
    with what would make it no type: (``Literal``, X) in the brackets of an X that is typing's ``Literal``, whose arguments are
    values; (``Annotated``, X) behind the first argument, as the others are metadata (typing specification)."""
    found: dict[tuple[str, tuple[tuple[str, str], ...]], None] = {}
    stack: list[tuple[SyntaxNode, tuple[tuple[str, str], ...]]] = [(annotation, ())]
    while stack:
        node, unless = stack.pop()
        if node.type in ("identifier", "attribute", "string"):
            found[name_text(node).strip("'\""), unless] = None
        elif node.type in ("generic_type", "subscript"):
            head, *arguments = node.named_children
            if head.type in ("identifier", "attribute"):
                stack.append((head, unless))
            if len(arguments) == 1 and arguments[0].type == "type_parameter":
                arguments = arguments[0].named_children
            for number, argument in enumerate(arguments):
                special = ("Annotated", "Literal") if number else ("Literal",)
                stack.append((argument, (*unless, *((name, name_text(head)) for name in special))))
        elif node.type != "call":
            stack.extend((child, unless) for child in node.named_children)
    return [(name, unless) for name, unless in found if all(part.isidentifier() for part in name.split("."))]


def _header_parts(defn: SyntaxNode) -> Iterator[tuple[SyntaxNode, bool]]:
    """The expressions in a def's header, in order, each with whether it is an annotation; or a class's bases."""
    if defn.type == "class_definition":
        bases = defn.child_by_field_name("superclasses")
        if bases is not None:
            yield bases, False
        return
    parameters = defn.child_by_field_name("parameters")
    for parameter in parameters.named_children if parameters is not None else ():
        for name in ("type", "value"):
            part = parameter.child_by_field_name(name)
            if part is not None:
                yield part, name == "type"
    returned = defn.child_by_field_name("return_type")
    if returned is not None:
        yield returned, True


@functools.lru_cache(maxsize=16)
def _postpones_annotations(module: SyntaxNode) -> bool:
    """Whether a file has ``from __future__ import annotations``, which leaves its annotations unevaluated."""
    futures = (c for c in module.named_children if c.type == "future_import_statement")
    return any(name_text(n.child_by_field_name("name") or n) == "annotations" for f in futures for n in f.named_children)


def _bound_by(statement: SyntaxNode) -> set[str]:
    """The names that a ``def``, a ``class`` or an assignment in a class body binds."""
    inner = statement.child_by_field_name("definition") if statement.type == "decorated_definition" else statement
    if inner is not None and inner.type == "expression_statement" and inner.named_children:
        inner = inner.named_children[0]
    field = {"function_definition": "name", "class_definition": "name", "assignment": "left"}.get(inner.type) if inner is not None else None
    name = inner.child_by_field_name(field) if inner is not None and field is not None else None
    return {name_text(name)} if name is not None and name.type == "identifier" else set()


def _apply_closure(raws: list[RawCall], closure: _Closure, there: Callable[[RawCall], dict[str, tuple[str, str]]] | None = None) -> None:
    """Give each call of a scope what the scope sees: its names, import bindings, receiver hints and nested defs. ``there``: the hints
    that differ from place to place."""
    for raw in raws:
        raw.local_names, raw.local_imports, raw.defaults = closure.names, closure.imports, closure.defaults
        raw.scope_hints = hints = closure.hints | there(raw) if there is not None else closure.hints
        raw.local_defs = closure.defs or None
        if raw.call_type == "attribute" and raw.receiver_hint is None and raw.receiver not in (None, "self", "cls"):
            raw.receiver_hint = hints.get(raw.receiver)
        raw.on_own = raw.call_type in ("attribute", "self_method", "named", "own_class") and raw.receiver == closure.own != ""


#: Where an expression, or a statement without others in it, ends.
_WITH_A_BODY = frozenset(
    {
        "block",
        "module",
        "if_statement",
        "elif_clause",
        "while_statement",
        "for_statement",
        "with_statement",
        "match_statement",
        "case_clause",
        "function_definition",
        "class_definition",
        "lambda",
        "decorated_definition",
    }
)


def _hints_there(func_ts: Any, rebound: dict[str, _Rebound], raw: RawCall) -> dict[str, tuple[str, str]]:
    """The hints of the names in ``rebound`` that the expression around one call has, at its place: where the method was taken for ``run``
    after ``run = x.run``, and at each place that may have taken it."""
    if (place := raw.at or raw.value_at) is None:
        return {}
    found = [_hints_around(func_ts, rebound, at) for at in (place, *raw.also_at)]
    several = {name: _one_of(each.get(name) for each in found) for name in dict.fromkeys(name for each in found for name in each)}
    return {name: hint for name, hint in several.items() if hint is not None}


def _hints_around(func_ts: Any, rebound: dict[str, _Rebound], at: tuple[int, int]) -> dict[str, tuple[str, str]]:
    point = (at[0] - 1, at[1])
    place = around = func_ts.descendant_for_point_range(point, point)
    while around.parent is not None and around.parent.type not in _WITH_A_BODY:
        around = around.parent
    return _hints_at({name: each for name, each in rebound.items() if name.encode() in around.text}, place)


def _own_object(method: Any) -> str:
    """The name a method gives its own object, or its class: the first positional parameter, whatever it is called.
    Empty when that is not proven: the method does more with the name than read it, its class binds the method again, or it has a
    decorator other than the builtin ``property`` and ``classmethod``."""
    params, body = method.child_by_field_name("parameters"), method.child_by_field_name("body")
    first = next((p for p in params.named_children if p.type != "comment"), None) if params is not None else None
    if first is None or first.type not in ("identifier", "typed_parameter", "default_parameter", "typed_default_parameter"):
        return ""
    name = next(_param_names(params), None)
    if (
        name is None
        or any(c.type.endswith("splat_pattern") for c in first.named_children[:1])
        or not all(map(_only_read, _named_at(body, name)))
    ):
        return ""
    around = method.parent
    decorators = (
        [d for d in around.named_children if d.type == "decorator"] if around is not None and around.type == "decorated_definition" else []
    )
    for written in (d.named_children[0] for d in decorators):
        if written.type != "identifier" or name_text(written) not in ("property", "classmethod"):
            return ""
        if not _is_builtin(_module_of(around), name_text(written)):
            return ""
    return name if _bound_once_in_class(method, name_text(method.child_by_field_name("name"))) else ""


def _bound_once_in_class(method: Any, name: str) -> bool:
    body = method.parent
    while body is not None and body.type != "class_definition":
        body = body.parent
    return body is not None and name not in _held_in_class(body.child_by_field_name("body"))


@functools.lru_cache(maxsize=16)
def _held_in_class(body: Any) -> frozenset[str]:
    """The names a class body mentions other than to define a method, to give it a second name or to add to a property.
    After ``go = staticmethod(go)`` another object holds the function, and may call it with anything."""
    names: set[str] = set()
    todo = list(body.named_children)
    while todo:
        node = todo.pop()
        if node.type == "identifier":
            names.add(name_text(node))
        elif node.type in ("function_definition", "lambda"):  # what it does runs in a scope of its own
            params = node.child_by_field_name("parameters")
            todo += [v for p in (params.named_children if params is not None else ()) if (v := p.child_by_field_name("value")) is not None]
        elif node.type == "class_definition":
            todo += filter(None, (node.child_by_field_name("name"), node.child_by_field_name("superclasses")))
        elif node.type == "assignment":
            right = node.child_by_field_name("right")
            todo += [n for n in (node.child_by_field_name("left"), right) if n is not None and (n != right or n.type != "identifier")]
        elif node.type == "decorator" and node.named_children[0].type == "attribute":  # ``@go.setter``
            todo += [n for n in node.named_children[0].named_children if n.type != "identifier"]
        elif node.type in ("attribute", "keyword_argument"):
            todo.append(node.child_by_field_name("object") or node.child_by_field_name("value"))
        else:
            todo += node.named_children
    return frozenset(names)


def _walk_scope_calls(
    node: Any,
    out: _Found,
    source_node_id: str,
    file_path: str,
    enclosing_class_id: str | None,
    aliases: dict[str, _Alias] | None,
    nested: list[tuple[Any, list[Any]]],
    comps: list[tuple[Any, int, int]],
) -> None:
    """Like ``_walk_for_calls``, but a nested ``def`` or ``class`` is collected into ``nested`` instead of walked.
    Each comprehension or lambda is listed in ``comps`` with the span of ``out`` its calls take, outer ones first. It visits
    every node of every scope, so it reads ``node.type`` once. An explicit stack, not recursion (see
    ``_walk_scope_statement``): pre-order, and an inner scope's span closes after its last child, as in a recursive walk."""
    stack: list[tuple[Any, int]] = [(node, -1)]  # (node, -1) to enter it; (inner scope, its comps index) to close it
    stands = _Stands(node)
    while stack:
        node, here = stack.pop()
        if here >= 0:
            comps[here] = (node, comps[here][1], len(out))
            continue
        kind = node.type
        if kind in _DEFINITIONS and _collect_nested_def(node, nested):
            continue
        stands_in = stands.enter(node, kind)
        if kind in ("call", "with_item"):
            _walk_for_calls(node, out, source_node_id, file_path, enclosing_class_id, aliases, descend=False)
        elif kind in _VALUE_NODES:
            _add_value_ref(node, out, source_node_id, file_path, enclosing_class_id, stands_in)
        elif kind in TEXT_NODES:
            out.extend(_text_calls(node, source_node_id, file_path, enclosing_class_id))
        if kind in _INNER_SCOPES:
            stack.append((node, len(comps)))
            comps.append((node, len(out), -1))
        stack.extend([(child, -1) for child in reversed(node.children)])


_DEFINITIONS = frozenset({"function_definition", "class_definition", "decorated_definition"})


def _collect_nested_def(node: Any, nested: list[tuple[Any, list[Any]]]) -> bool:
    """A nested ``def`` or ``class`` (decorated or not) goes into ``nested`` with its decorators, to be traced as its
    own scope."""
    inner = node.child_by_field_name("definition") if node.type == "decorated_definition" else node
    if inner is None or inner.type not in ("function_definition", "class_definition"):
        return False
    nested.append((inner, [c for c in node.children if c.type == "decorator"] if inner is not node else []))
    return True


def _file_id(path: str) -> str:
    return f"{path}:{PurePosixPath(path).name}:{NodeKind.FILE}"


def _as_called(callee: tuple[str | None, Node | None, str | None]) -> _Called | None:
    """What ``_callee`` finds as ``called_value`` says it."""
    cls, fn, owner = callee
    return (cls, None, None) if cls is not None else (fn.id, owner, None) if fn is not None else None


def _existing(graph: KnowledgeGraph, *node_ids: str | None) -> str | None:
    """The first of *node_ids* that is a node in the graph (callers must never dangle)."""
    for nid in node_ids:
        if nid is not None and graph.get_node(nid) is not None:
            return nid
    return None


def _walk_scope_statement(
    node: Any,
    out: _Found,
    file_path: str,
    file_node_id: str,
    graph: KnowledgeGraph,
    class_name: str | None,
    class_node_id: str | None,
) -> None:
    """Find calls in a module/class-body statement; nested definitions are handled as definitions.

    An explicit stack, not recursion: one long expression (a generated table, a sum of thousands of terms) nests
    thousands of nodes deep. Pre-order, children left to right: the order a recursive walk visits them in.
    """
    stack, stands = [(node, -1)], _Stands(node)
    constants, until = list[str](), 0  # those whose value is read (``A = B = {...}``), and where that ends
    while stack:
        node, here = stack.pop()
        if here >= 0:
            out.comps[here] = (node, out.comps[here][1], len(out))
            continue
        kind = node.type
        stands_in = stands.enter(node, kind)
        if kind in _DEFINITIONS:
            _extract_from_children([node], out, file_path, file_node_id, graph, class_name, class_node_id)
            continue
        if (
            kind == "assignment"
            and class_name is None
            and (left := node.child_by_field_name("left")) is not None
            and left.type == "identifier"
        ):
            if (named := _existing(graph, f"{file_path}:{name_text(left)}:{NodeKind.CONSTANT}")) is not None:
                constants, until = [*(constants if node.start_byte < until else ()), named], max(until, node.end_byte)
        if kind == "call":
            owner_id = _existing(graph, class_node_id) if class_name else None
            raw = _parse_call_node(node, owner_id or file_node_id, file_path, None)
            if raw is not None:
                out.append(raw)
            out.extend(_text_calls(node, owner_id or file_node_id, file_path, None))
        elif kind == "with_item":
            owner_id = _existing(graph, class_node_id) if class_name else None
            out.extend(_context_manager_calls(node, owner_id or file_node_id, file_path, None))
        elif kind in TEXT_NODES:
            owner_id = _existing(graph, class_node_id) if class_name else None
            out.extend(_text_calls(node, owner_id or file_node_id, file_path, None))
        elif kind in _VALUE_NODES:
            owner_id = _existing(graph, class_node_id) if class_name else None
            start = len(out)
            _add_value_ref(node, out, owner_id or file_node_id, file_path, None, stands_in)
            for raw in out[start:] if node.start_byte < until else ():
                if not raw.sets_own and raw.call_type not in ("path", "named"):  # ``TABLE = {"a": table}``: who uses TABLE uses table
                    raw.caller_node_id, raw.read_in = constants[0], file_node_id
                    out.extend(replace(raw, caller_node_id=other) for other in constants[1:])
        if kind in _INNER_SCOPES:
            stack.append((node, len(out.comps)))
            out.comps.append((node, len(out), -1))
        stack.extend([(child, -1) for child in reversed(node.children)])
