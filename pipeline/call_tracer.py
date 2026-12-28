"""Extract call expressions and resolve them to CALLS edges via 4-tier resolution.

Pipeline stage: takes a KnowledgeGraph enriched with IMPORTS edges (Phase 4),
extracts call expressions from function/method bodies via tree-sitter, resolves
each through a tiered strategy, and creates CALLS edges with confidence scoring.

Resolution tiers (first match wins):
  1. Same-file   (1.0) -- call name matches a symbol defined in the same file
  2. Import-resolved (1.0) -- call name was imported into this file
  3. Receiver method (0.8) -- self.method(), self.client.method(), obj.method()
  4. Global fuzzy (0.5) -- unique name match across the codebase (blocklist applied)
"""

from __future__ import annotations

import abc
import ast
import bisect
import builtins
import collections.abc
import enum
import functools
import itertools
import json
import logging
import re
import sys
import sysconfig
import typing
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Any, ClassVar, NamedTuple, TypeVar

import tree_sitter_python
from tree_sitter import Language, Parser, Query, QueryCursor
from tree_sitter import Node as SyntaxNode

from code_intel.constants import (
    BUILTIN_BLOCKLIST,
    CONSTRUCTOR_INIT,
    MAY_RUN,
    PYTHON_EXTENSIONS,
    TYPING_ONLY,
    EdgeType,
    NodeKind,
)
from code_intel.graph import KnowledgeGraph, is_derived, outranks
from code_intel.models import Edge, Node, is_nested_def, is_property
from pipeline.checker import TIER as CHECKER
from pipeline.checker import Answers, Declaration, Span, symbol_at
from pipeline.class_scope import class_in_scope, names_in_full
from pipeline.import_resolver import ModuleFiles, loaders, waits_for
from pipeline.languages.of_file import is_python
from pipeline.loads_by_path import link_loads
from pipeline.module_scope import Binders, ModuleScope, read_module_scope
from pipeline.parse_cache import cached_parse
from pipeline.py_declared_types import call_hint as _declared_call_hint
from pipeline.py_declared_types import (
    can_be,
    class_attributes,
    imported_in,
    is_out_of_a_table,
    module_type_aliases,
    name_text,
    of_python,
    out_of_a_table,
    param_annotations,
    place_of,
    read_at,
    scope_statements,
    type_statements,
    types_of_variables,
)
from pipeline.py_declared_types import holds_class as _is_type_of
from pipeline.py_declared_types import split_top_level as _split_top_level
from pipeline.py_declared_types import unparenthesized as _unparenthesized
from pipeline.py_field_links import FieldLinks, Fields, Place, declared_in, given_to_fields, one_line, set_on_a_type, use_of, user_of, where
from pipeline.py_fixtures import FIXTURE, Fixtures, may_ask
from pipeline.py_imports import (
    OWN_IMPORTS,
    ImportChoice,
    PyImport,
    bound_by_record,
    import_bindings,
    imported_as,
    imported_name,
    records,
    typing_name,
)
from pipeline.py_reaching import Reach, reaching
from pipeline.py_reaching import binds as reaching_binds
from pipeline.py_subclass_hooks import link_subclass_hooks
from pipeline.py_text import TEXT_NODES, text_uses
from pipeline.py_variables import variable_id
from pipeline.py_wrappers import hands_on
from pipeline.source import Places, parse_python, python_literal, python_tree, read_source
from pipeline.symbol_table import SymbolTable
from pipeline.used_values import OPEN_VALUES, link_used_values, open_values

logger = logging.getLogger(__name__)

_T = TypeVar("_T")
#: What an answer may be, whether that is unsure, the files read, the types of no project class beside it (``_ClassResolver.beside``).
_Kept = tuple[list[Any], bool, frozenset[str], frozenset[str]]
_Slot = tuple[str, int]  # the place of a base in the list of a class
#: Whether a value is of just the class it has: None, it is declared to be of it; else yes, unless a class below one of these has a
#: member of its own by the name (``_ClassResolver.exact``).
_Exact = frozenset[tuple[str, str]] | None
_SURELY: _Exact = frozenset()
#: What calling a value runs, the class that this depends on, and ``exact`` of its object; no class where nothing does.
_Called = tuple[str, str | None, _Exact]
_NO_NODE = ""  # what a call of a lambda runs
#: A hint with the file, the class and the scope to read it in.
_Read = tuple[tuple[str, str], str, str | None, dict[str, tuple[str, str]] | None]
_NO_NAME = "<call>"  # ``call_name`` of a call of what another expression gives (``make()()``)

PY_LANGUAGE = Language(tree_sitter_python.language())

# Regex to extract type annotation from __init__ parameter: `name: SomeType`
_PARAM_TYPE_RE = re.compile(r"(\w+)\s*:\s*([A-Za-z_]\w*)")


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------


@dataclass
class RawCall:
    """A single call expression extracted from a function/method body."""

    caller_node_id: str  # Node ID of enclosing function/method
    caller_file: str  # file_path of source file
    call_name: str  # Resolved callable name
    call_line: int  # 1-indexed source line
    call_type: str  # "simple", "self_method", "self_attr_method", "attribute", "path" (``"shop.cart.total"``, as text; whole in receiver), "named" (``"total"``, as text), "own_class" (``type(self)()``)
    arg_count: int  # Number of arguments at the call site
    receiver: str | None  # For attribute calls: object name
    attr_chain: list[str] | None  # For self.client.method: ["client", "method"]
    enclosing_class_id: str | None  # If inside a method, the class node ID
    via_alias: str | None = None  # Local alias the call went through (``f = obj.m; f()``)
    one_of: bool = False  # ... which can hold something else there, too
    as_value: bool = False  # The name is read, not called: a REFERENCES edge, or a property's read
    local_names: frozenset[str] = frozenset()  # Names bound in the caller's own scope (not by import)
    local_imports: frozenset[str] = frozenset()  # Names bound by imports inside the caller
    defaults: Mapping[str, str] = field(default_factory=dict)  # Parameter -> the name that it stands for by default (``_named_defaults``)
    receiver_hint: tuple[str, str] | None = None  # (how, type text) known for ``receiver``
    file_defs: frozenset[str] = frozenset()  # Non-method def/class names anywhere in the file, never imported there
    scope_hints: dict[str, tuple[str, str]] | None = None  # Known types of names in the caller's scope
    local_defs: dict[str, str] | None = None  # Nested defs and classes visible from the caller: name -> node
    on_own: bool = False  # The receiver is proven to be the method's own object, or its class (``_own_object``)
    at: tuple[int, int] | None = None  # The place of the called name: line from 1, column from 0 in bytes
    value_at: tuple[int, int] | None = None  # The place of the value, for a method that Python itself calls on it: no name is written there
    span: Span | None = None  # The whole call expression; of an attribute that is taken without a call, its own (``x.run``)
    unread: bool = False  # Our rules cannot tell what it is called on (``(a or b).run()``): only a checker can
    for_def: str | None = None  # The def or class whose decorators or header the call is in: it runs with that statement
    no_type_if: tuple[tuple[str, str], ...] = ()  # For a name in an annotation: see ``_names_in_type``
    postponed: bool = False  # Nothing calls it here: in an annotation the file does not evaluate, or in a type alias's value
    written: tuple[int, int] | None = None  # The place of the variable, for a call through one: ``at`` is that of its value
    also_at: tuple[tuple[int, int], ...] = ()  # ... and the other places that give it the same words: ``run = x.run`` in two branches
    call_at: tuple[int, int] | None = None  # Where the call's name is written, the column in characters; None where none is
    sets: str | None = None  # What the place sets the attribute to, as it is written (``cart.size = 4``, ``+= 1``)
    only_sets: bool = False  # ... and it takes no value there: a field's link, the setter or deleter of a property, or a use of what a module holds (``lib.LIMIT = 9``)
    as_base: bool = False  # The name is read as what a class is based on
    read_in: str | None = None  # For a name in the decorators or the header of the caller, or in the value of a constant: whose names it is read with
    guarded: bool = False  # ``receiver_hint`` is what a guard around the call says (``isinstance``)
    ordinary_hint: tuple[str, str] | None = None  # what the receiver expression says without the check
    ordinary_guard_at: tuple[SyntaxNode, bytes] | None = None
    ordinary_guard_steps: tuple[tuple[str, str], ...] = ()
    text_methods: tuple[str, ...] = ()  # the hooks an implicit text conversion can fall back through
    sets_own: bool = False  # A bare name is set (``global LIMIT; LIMIT = 4``): that of the file itself, whatever an import gave it before


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def trace_calls(
    graph: KnowledgeGraph,
    symbol_table: SymbolTable,
    repo_path: Path,
    changed_files: set[str] | None = None,
    answers: Answers | None = None,
) -> KnowledgeGraph:
    """Extract call expressions and create CALLS edges.

    Args:
        graph: KnowledgeGraph with nodes + IMPORTS edges from Phases 2-4.
        symbol_table: SymbolTable mapping qualified_name -> Node.
        repo_path: Absolute path to the repository root.
        answers: What a type checker says of the names, where one was asked: it decides, our rules where it is silent.

    Returns:
        The same KnowledgeGraph enriched with CALLS edges.
    """
    # Pass 1: Build lookup indexes
    classes = class_resolver(graph, repo_path)
    same_file_index, import_name_index, class_method_index = classes.same_file, classes.imports, classes.methods
    name_to_nodes = _build_name_to_nodes_index(graph)
    module_import_names = names_imported_by_file(graph)

    # Resolution reads the indexes above and only appends edges. Resolve each
    # file in the original order so its calls and scope hints can die before
    # we parse the next file. Override dispatch still needs all resolved edges.
    parser = Parser(PY_LANGUAGE)
    stats = _ResolutionStats()
    value_stats = _ResolutionStats()  # names used as values, kept apart from the calls' counts
    fields = _FieldUses(graph, classes, changed_files) if answers is None else None  # a checker says it better: ``pipeline.py_fields``
    variables = _VariableUses(graph, classes)
    setters = FieldLinks()  # who sets a constant
    too_deep = 0
    asking: dict[str, list[Node]] = {}  # file -> what can be a test or a fixture
    for node in graph.iter_nodes():
        if node.kind in (NodeKind.FUNCTION, NodeKind.METHOD) and node.file_path.endswith(".py") and may_ask(node):
            asking.setdefault(node.file_path, []).append(node)
    symbol = symbol_at(graph, classes._source) if answers is not None else None
    for file_node in graph.iter_nodes():
        path = file_node.file_path
        if file_node.kind != NodeKind.FILE or not is_python(file_node):
            continue
        if changed_files is not None and path not in changed_files:
            continue
        reads: set[str] = set()
        classes.reads = reads
        try:
            calls = _extract_calls_from_file(path, graph, repo_path, parser, classes.named)
        except RecursionError:  # an expression nested deeper than a helper's recursion: skip the file, keep the build
            too_deep += 1
            calls = []
        open_calls: dict[tuple[str, str | None], list[list[Any]]] = {}  # by caller and its class
        classes.open_text_calls.clear()
        linked: list[RawCall] = []  # and those that a checker says lead outside
        unlinked: list[RawCall] = []
        made_unless: list[list[Any]] = []
        of_several: set[tuple[Any, ...]] = set()  # the links of calls that are read in more than one way: two can say the same
        classes.forget_steps()
        for call in _through_aliases(calls, classes):
            classes.imports.own = classes.own_imports.seen_from(call.read_in or call.caller_node_id)
            if fields is not None:
                fields.note(call)
            if variables.note(call) and call.as_value:
                continue  # it is that one: no symbol of another kind has the name there
            once = iter((value_stats if call.as_value else stats,))  # a call counts once, however often it is worked out

            if call.sets_own:
                _set_own(call, graph, setters)
                if call.only_sets:
                    continue
                call = replace(call, sets=None, sets_own=False)  # ``LIMIT += 1`` takes the value that the name has, one from an import, too

            def link(call: RawCall = call, once: Iterator[_ResolutionStats] = once, behind: bool = False) -> Edge | None:
                edge = _resolve_call(
                    call, same_file_index, import_name_index, class_method_index,
                    name_to_nodes, graph, next(once, _ResolutionStats()), module_import_names, classes,
                )
                if edge is not None and behind:
                    target = classes.behind(edge.target_id)
                    sure = edge.confidence if target is None or not target.endswith(f":{NodeKind.METHOD}") else min(edge.confidence, 0.8)
                    edge = replace(edge, target_id=target, confidence=sure) if target not in (None, edge.target_id, edge.source_id) else None
                if not call.as_value and not call.text_methods and (edge is None or is_fuzzy(edge)):
                    edge = _call_of_a_value(call, classes) or edge
                if edge is not None and call.one_of:
                    edge = replace(edge, confidence=min(edge.confidence, MAY_RUN))
                if edge is not None and call.as_value:
                    return _as_reference(edge, graph, only_sets=call.only_sets, on_class=functools.partial(_on_class_object, call, classes), as_base=call.as_base)
                return edge

            found, unsure, ordinary, ordinary_found = _resolve_guarded(call, classes, link)
            names = {edge.target_id for edge in found if edge is not None and edge.target_id.endswith(f":{NodeKind.CONSTANT}")}
            behind, may_be = classes.ways.each(functools.partial(link, behind=True)) if names else ([], False)
            undecided = _NOBODY_KNOWS in classes.beside
            others = classes.beside - {_NOBODY_KNOWS}
            unsure = unsure or (call.receiver is not None and any(_has_method(t, call.call_name) for t in others))
            links = _links(found, unsure)
            constants = [edge for edge in links if edge.target_id in names]
            if constants:  # another name: what it stands for runs, too
                beside = [edge for edge in found if edge is not None and edge.target_id not in names]
                links = [edge for edge in _links([*beside, *behind], unsure or may_be or len(links) > 1) if edge.target_id not in names]
            if not call.as_value and any(_is_given(edge) for edge in links):  # ``def make() -> Runs: ..; return inner``: who calls that calls both
                typed, may_be_typed = classes.ways.each(functools.partial(_call_of_a_value, call, classes, by_type=True))
                for edge in _links(typed, may_be_typed):  # as sure as the type is, whatever else is given back
                    links = [other for other in links if other.target_id != edge.target_id or other.confidence > edge.confidence]
                    links += [edge] if all(other.target_id != edge.target_id for other in links) else []
            is_open = not links and not constants and _is_open_self_call(call)
            said = _said(call, answers, symbol, classes) if answers is not None and symbol is not None else None
            if said is not None and not is_open:
                again = any(classes.is_bound_again(edge.target_id) for edge in constants)
                links = _checked(call, links, said, graph, classes, sure=not (undecided or call.one_of or again))
            if fields is not None and call.span is not None:
                fields.note_built(call, links)
            links = constants + links
            if call.sets is not None:  # ``conf.MODE = "off"``: as who sets a field, with the value
                held = [edge for edge in links if edge.target_id.endswith(f":{NodeKind.CONSTANT}")]
                for edge in held:
                    setters.add(edge.source_id, edge.target_id, EdgeType.WRITES, _place_of_use(call), call.sets, edge.confidence > MAY_RUN)
                links = [edge for edge in links if edge not in held or not call.only_sets]
            for edge in links:
                if call.one_of:
                    link_at = (edge.type, edge.source_id, edge.target_id, call.call_line, call.call_at)
                    said_too = edge.metadata or {}  # and what it says of the overrides that it reaches
                    overrides = str(said_too.get("dispatch_from") or said_too.get(_DISPATCH_IF) or "")
                    if (link_at, overrides) in of_several:
                        continue
                    of_several |= {(link_at, ""), (link_at, overrides)}
                unless = (edge.metadata or {}).pop(_DISPATCH_IF, None)
                if not call.postponed or call.as_value:
                    graph.add_edge(edge)
                    if unless is not None:
                        made_unless.append([edge.source_id, edge.target_id, *unless, dict(edge.metadata or {})])
                if call.for_def is not None and call.for_def != edge.target_id:
                    built = {"call_line": call.call_line, **_place(call), "built_by": True}
                    graph.add_edge(replace(edge, source_id=call.for_def, type=EdgeType.REFERENCES, metadata=built))
            if ordinary is not None and said is None:
                (linked if ordinary_found else unlinked).append(ordinary)
            else:
                (unlinked if not links and said is None else linked).append(call)
            if is_open:  # a subclass that comes later can answer, too, whatever a checker says now
                made = open_calls.setdefault((call.caller_node_id, call.enclosing_class_id), [])
                made.append([call.call_name, call.call_line, call.arg_count, call.call_at and [*call.call_at], *sorted((said or {}).keys() - {call.caller_node_id})])
        if fields is not None:
            fields.done(path)
        classes.imports.own = _NONE_OF_ITS_OWN
        for edge in classes.fixtures_of(path, asking.get(path, ())):
            graph.add_edge(edge)
        # Even a file that lost its last call must forget its old dependencies.
        kept = {k: v for k, v in (file_node.metadata or {}).items() if k not in (_OPEN_SELF_CALLS, _OPEN_TEXT_CALLS, _MADE_UNLESS, OPEN_VALUES)}
        if open_calls:  # these two last, as in a full build: the entries are stored in their order
            kept[_OPEN_SELF_CALLS] = [[*who, made] for who, made in open_calls.items()]
        if classes.open_text_calls:
            kept[_OPEN_TEXT_CALLS] = [list(site) for site in classes.open_text_calls.values()]
        if made_unless:
            kept[_MADE_UNLESS] = made_unless
        if values := open_values(linked, unlinked, classes):
            kept[OPEN_VALUES] = values
        graph.set_type_sources(path, reads)
        if file_node.metadata or kept:
            file_node.metadata = kept
    classes.reads = None
    setters.into(graph)
    variables.links.into(graph)
    if too_deep:
        logger.warning("Call tracing: %d file(s) nested too deeply to walk were left without calls", too_deep)

    # Both before either is derived again: what one of them finds linked already is no link of the last build that the other drops.
    # A property that is used on a class is no call, and its overrides are derived, too.
    graph.remove_edges([edge for kind in (EdgeType.CALLS, EdgeType.REFERENCES) for edge in graph.get_edges(edge_type=kind) if is_derived(edge)])
    link_loads(graph, repo_path, changed_files, classes.fixture)
    link_used_values(graph, classes)
    dispatched = _add_override_dispatch(graph, classes, class_method_index)
    inits = _add_constructor_inits(graph, classes)
    link_subclass_hooks(graph, classes)

    logger.info(
        "Override dispatch: %d edges; constructor __init__: %d edges; names read and resolved: %d", dispatched, inits, value_stats.resolved)
    logger.info(
        "Call tracing complete: %d calls extracted, %d resolved (same_file=%d, import_resolved=%d, receiver_method=%d, global_fuzzy=%d), %d recursive self-calls, %d bare names bound locally or to an external import, %d skipped",
        stats.total,
        stats.resolved,
        stats.same_file,
        stats.import_resolved,
        stats.receiver_method,
        stats.global_fuzzy,
        stats.self_calls,
        stats.scope_bound,
        stats.skipped,
    )

    return graph


class _VariableUses:
    """Who reads and who sets a variable of a module (:mod:`pipeline.py_variables`): beside the answers for every other name, which stay
    as they are."""

    def __init__(self, graph: KnowledgeGraph, classes: _ClassResolver) -> None:
        self._classes, self.links = classes, FieldLinks()
        self._found: dict[tuple[object, ...], tuple[list[str], bool]] = {}
        sources = [n for n in graph.iter_nodes() if n.kind == NodeKind.FILE and is_python(n)]
        self._lines = {n.id: n.start_line for n in graph.iter_nodes() if n.kind == NodeKind.VARIABLE}
        names = {variable.rsplit(":", 2)[1] for variable in self._lines}
        imported = (pair for n in sources for imp in records(n) for pair in imp.get("names") or () if pair[0] in names)
        classes.names_of_variables = frozenset(names | {pair[1] for pair in imported if len(pair) > 1 and pair[1]})

    def note(self, call: RawCall) -> bool:
        """Whether the use is surely one of a variable; its links are kept."""
        dotted = f"{call.receiver}.{call.call_name}" if call.call_type == "attribute" else call.call_name
        if call.call_name not in self._classes.names_of_variables or call.call_type not in ("simple", "attribute"):
            return False
        if call.unread or call.postponed or dotted.partition(".")[0] in call.local_names:
            return False
        surely = False
        for does in ([EdgeType.WRITES] if call.only_sets or call.sets is not None else []) + ([] if call.only_sets else [EdgeType.READS]):
            key = (call.caller_node_id, call.read_in, dotted, does)
            if key not in self._found:
                self._found[key] = self._classes.ways.answers(lambda does=does: self._variable(call.caller_file, dotted, reads=does == EdgeType.READS))
            found, unsure = self._found[key]
            targets = [each for each in found if each]
            surely = bool(targets) and not unsure
            for target in targets:
                sure = surely and not call.one_of
                if does == EdgeType.READS:
                    self.links.add(call.caller_node_id, target, does, _place_of_use(call), sure=sure)
                elif call.sets is not None and not (call.caller_node_id.endswith(f":{NodeKind.FILE}") and call.call_line == self._lines[target]):
                    self.links.add(call.caller_node_id, target, does, _place_of_use(call), call.sets, sure)
        return surely

    def _variable(self, path: str, dotted: str, *, reads: bool) -> str:
        """The variable that a name of the file, or ``lib.router``, is: of the file itself, or of the one that it is imported from. Who sets it
        sets that one; who *reads* it gets what bound the name last there, which can be an import (``ways_to``)."""
        own = () if "." in dotted else ((path, dotted),)
        at = self._first(itertools.chain(own, self._classes._origins(self._classes._value_origin(path, dotted))))
        seen = set[tuple[str, str]]()
        while reads and at is not None and at not in seen:
            seen.add(at)
            if (way := self._classes.ways.take(self._classes.ways_to(*at), False)) is None:
                break
            at = self._first(self._classes._origins(way)) if way[0] else None
        return variable_id(*at) if at is not None else ""

    def _first(self, origins: Iterable[tuple[str, str]]) -> tuple[str, str] | None:
        """The first of these files and names that has a variable."""
        for each in origins:
            self._classes._note(each[0])
            if variable_id(*each) in self._lines:
                return each
        return None


#: Before a name that is asked for as a field of a class, not as a method: no name in Python begins so.
_FIELD = "="

_CLASS_PATTERNS = Query(PY_LANGUAGE, "(class_pattern) @pattern")


class _FieldUses:
    """Who reads and who sets a field, where no type checker is asked: whose field ``cart.size`` is, is the question whose method
    ``cart.size()`` would be."""

    def __init__(self, graph: KnowledgeGraph, classes: _ClassResolver, files: set[str] | None) -> None:
        self._graph, self._classes = graph, classes
        held = defaultdict[str, dict[int, str]](dict)
        for node in graph.iter_nodes():
            if node.kind == NodeKind.CLASS and is_python(node) and node.start_line and (files is None or node.file_path in files):
                held[node.file_path][node.start_line] = node.id
        asked = files if files is not None else held.keys()
        named = (each for path in sorted(held) for each in declared_in(path, held[path], classes._defs(path)))
        declared = [each for each in named if classes.lookup(each.owner, each.name) is None]  # ``self.size = 4`` of a property runs its setter
        self._links = FieldLinks()
        self._places = functools.cache(lambda path: Places(classes._source(path)))
        Fields(graph, classes._lineage, asked).declare(declared, self._links, self._places)
        self._links.into(graph)
        for node in graph.iter_nodes():
            if node.kind == NodeKind.FIELD and is_python(node):
                classes.fields[(node.metadata or {})["owner"], node.name] = node.id
        self._names = {name for _, name in classes.fields}
        self._links, self._seen = FieldLinks(), dict[tuple[object, ...], list[tuple[str, bool]]]()
        self._made: dict[str, dict[str, tuple[bool, tuple[str, ...]]]] = {}

    def note(self, call: RawCall) -> None:
        if call.call_name not in self._names or call.call_type in ("simple", "path", "named") or call.unread or call.postponed:
            return
        key = (call.caller_node_id, call.read_in, call.call_type, call.receiver, *(call.attr_chain or ()),
               call.receiver_hint, call.ordinary_hint, call.ordinary_guard_at, call.ordinary_guard_steps,
               call.guarded, call.one_of, call.call_name)
        if key not in self._seen:
            self._seen[key] = self._fields_of(call)
        at = _place_of_use(call)
        for target, sure in self._seen[key]:
            if not call.only_sets:
                self._links.add(call.caller_node_id, target, EdgeType.READS, at, sure=sure)
            if call.sets is not None:
                self._links.add(call.caller_node_id, target, EdgeType.WRITES, at, call.sets, sure)

    def _fields_of(self, call: RawCall) -> list[tuple[str, bool]]:
        """The fields that the attribute can be, each with whether it is that one for certain."""
        name = f"{_FIELD}{call.call_name}"
        classes, asked = self._classes, replace(call, call_name=name, attr_chain=[*call.attr_chain[:-1], name] if call.attr_chain else None)
        classes.imports.own = classes.own_imports.seen_from(call.read_in or call.caller_node_id)
        found, unsure, _, _ = _resolve_guarded(asked, classes, lambda raw: _resolve_tier3(
            raw, classes.methods, classes.imports, classes.same_file, self._graph, classes))
        others = classes.beside - {_NOBODY_KNOWS}
        unsure = unsure or call.one_of or any(_has_method(each, call.call_name) for each in others)
        return [(edge.target_id, edge.confidence > MAY_RUN) for edge in _links(found, unsure)]

    def note_built(self, call: RawCall, links: Sequence[Edge]) -> None:
        """``Order(4)`` and ``Order(total=4)`` set the fields that the constructor keeps them in."""
        built = [edge for edge in links if edge.target_id.endswith(f":{NodeKind.CLASS}")]
        made = {edge.target_id: parameters for edge in built if (parameters := self._parameters(edge.target_id))}
        if not made or call.span is None:
            return
        line, column, end_line, end_column = call.span
        tree = cached_parse(Parser(PY_LANGUAGE), self._classes._source(call.caller_file))
        node = tree.root_node.descendant_for_point_range((line - 1, column), (end_line - 1, end_column))
        arguments = node.child_by_field_name("arguments") if node is not None and node.type == "call" else None
        if node is None or arguments is None:
            return
        named = [(name_text(a.child_by_field_name("name")), a, True) for a in arguments.named_children if a.type == "keyword_argument"]
        for edge in built:
            self._note_lineage(edge.target_id)
            parameters = made.get(edge.target_id, {})
            places = [(name, by_place) for name, (by_place, _) in parameters.items()]
            for name, part, sure in [*given_to_fields(node, places), *named] if parameters else ():
                for kept in parameters.get(name, (False, ()))[1]:
                    if (target := self._classes.lookup(edge.target_id, f"{_FIELD}{kept}")) is not None:
                        sure = sure and len(links) == 1 and edge.confidence > MAY_RUN
                        value = part.child_by_field_name("value") if part.type == "keyword_argument" else part
                        self._links.add(call.caller_node_id, target, EdgeType.WRITES, self._place(call.caller_file, part, kept), one_line(value), sure)

    def _place(self, path: str, part: SyntaxNode, field: str) -> Place:
        """Where ``Order(total=4)`` or ``case Order(total=t)`` uses the field: at its name, if it stands there."""
        name = part.named_children[0] if part.type in ("keyword_argument", "keyword_pattern") else None
        return where(self._places(path), name if name is not None and name_text(name) == field else None, part)

    def _note_lineage(self, class_id: str) -> None:
        """What a class above declares decides, too: a change of it is a change for who builds this one."""
        for cid in self._classes._lineage(class_id):
            self._classes._note(cid.rsplit(":", 2)[0])

    def _parameters(self, class_id: str) -> dict[str, tuple[bool, tuple[str, ...]]]:
        """The parameters of a class's constructor, each with whether it can be given by its place, and the fields that it is kept in."""
        if class_id not in self._made:
            classes, lineage = self._classes, self._classes._lineage(class_id)
            own = classes.runs_to_make(class_id, "__init__")
            if own is not None:
                self._made[class_id] = self._kept_by(own)
            elif classes.lookup(class_id, "__new__") is not None:
                self._made[class_id] = {}
            else:  # Python makes it, or a library does: by their places only the fields of a dataclass and a named tuple
                by_place = [cid for cid in lineage if self._is_by_place(cid)]
                asked = reversed(by_place or lineage)
                self._made[class_id] = {name: (place, (name,)) for cid in asked for name, place in self._fields_in(cid, bool(by_place)).items()}
        return self._made[class_id]

    def _matched(self, class_id: str) -> list[tuple[str, bool]]:
        """What ``case Row(a, b)`` reads by its place: the names in ``__match_args__``, or those that a dataclass and a named tuple have there."""
        for cid in self._classes._lineage(class_id):
            if (field := self._classes.fields.get((cid, "__match_args__"))) is not None:
                node = self._graph.get_node(field)
                try:
                    names = python_literal(((node.metadata if node is not None else None) or {}).get("default") or "()")
                except (ValueError, SyntaxError):  # worked out as the class is made
                    return []
                return [(name, True) for name in names if isinstance(name, str)] if isinstance(names, tuple) else []
            if self._is_by_place(cid):
                return [(name, True) for name, (place, _) in self._parameters(cid).items() if place]
        return []

    def _note_patterns(self, path: str) -> None:
        source = self._classes._source(path)
        root = cached_parse(Parser(PY_LANGUAGE), source).root_node if b"case" in source else None
        for pattern in QueryCursor(_CLASS_PATTERNS).captures(root).get("pattern", ()) if root is not None else ():
            user = user_of(self._graph, path, pattern)
            self._classes.imports.own = self._classes.own_imports.seen_from(user)
            found, unsure = self._classes.ways.answers(functools.partial(self._classes.class_ref, name_text(pattern.named_children[0]), path))
            for cls in filter(None, found):
                self._note_lineage(cls)
                for name, part, sure in given_to_fields(pattern, self._matched(cls)):
                    if (target := self._classes.lookup(cls, f"{_FIELD}{name}")) is not None:
                        self._links.add(user, target, EdgeType.READS, self._place(path, part, name), sure=sure and not unsure and len(found) == 1)

    def _kept_by(self, method_id: str) -> dict[str, tuple[bool, tuple[str, ...]]]:
        """``def __init__(self, total): self.total = total``: outside any branch, where no statement before it sets ``total`` to something else,
        and none behind it the field."""
        written, _ = self._written(method_id)
        body = written.child_by_field_name("body") if written is not None else None
        if written is None or body is None:
            return {}
        own, *names = [*_param_names(written.child_by_field_name("parameters"))] or [""]
        as_given, kept = set(names), dict[str, str]()  # field -> the parameter
        for statement in body.named_children:
            for again in _own_fields_set(statement, own):
                kept.pop(again, None)
            stored = statement.named_children[0] if statement.type == "expression_statement" and statement.named_children else statement
            target, value = (stored.child_by_field_name(part) for part in ("left", "right")) if stored.type == "assignment" else (None, None)
            if target is not None and value is not None and target.type == "attribute" and value.type == "identifier":
                if name_text(target.child_by_field_name("object")) == own and name_text(value) in as_given:
                    kept[name_text(target.child_by_field_name("attribute"))] = name_text(value)
            as_given -= _bound_anywhere_in(statement)
        return {name: (by_place, tuple(at for at, held in kept.items() if held == name)) for name, by_place in _given_by(written)}

    def _written(self, class_id: str) -> tuple[SyntaxNode | None, str]:
        node = self._graph.get_node(class_id)
        return (self._classes._defs(node.file_path).get(node.start_line or 0), node.file_path) if node is not None else (None, "")

    def _is_by_place(self, class_id: str) -> bool:
        """Whether it is a dataclass or a named tuple, by the imports of its file."""
        if (options := self._classes.dataclass_options(class_id)) is not None:
            return options.get("kw_only") is not True
        written, path = self._written(class_id)
        bases = written.child_by_field_name("superclasses") if written is not None else None
        return any(self._classes.typing_name(path, name_text(base)) == "NamedTuple" for base in (bases.named_children if bases is not None else ()))

    def _fields_in(self, class_id: str, by_place: bool) -> dict[str, bool]:
        """The fields with a type in the body of a class that its constructor takes, in their order."""
        written, path = self._written(class_id)
        body = written.child_by_field_name("body") if written is not None else None
        found: dict[str, bool] = {}
        for statement, _ in scope_statements(body) if body is not None else ():
            stored = statement.named_children[0] if statement.type == "expression_statement" and statement.named_children else None
            name, written_type = (stored.child_by_field_name(part) for part in ("left", "type")) if stored is not None and stored.type == "assignment" else (None, None)
            if stored is None or name is None or written_type is None or name.type != "identifier":
                continue
            kind = self._classes.typing_name(path, name_text(written_type).partition("[")[0])
            if kind is None and ("dataclasses", "KW_ONLY") in self._classes.imported_as(path, name_text(written_type)):
                by_place = False  # those behind it are given by their names alone
                continue
            value = stored.child_by_field_name("right")
            options = value.child_by_field_name("arguments") if value is not None and value.type == "call" else None
            if kind != "ClassVar" and not _has_option(options, "init", "false"):
                found[name_text(name)] = by_place and not _has_option(options, "kw_only", "true")
        return found

    def done(self, path: str) -> None:
        """At the end of a file."""
        self._note_patterns(path)
        self._links.into(self._graph)
        self._links = FieldLinks()
        self._seen.clear()


def _in_statement(statement: SyntaxNode, kinds: Collection[str]) -> Iterator[SyntaxNode]:
    """The nodes of these kinds in a statement, itself among them; not those in a function or class inside."""
    todo = [statement]
    while todo:
        node = todo.pop()
        if node.type in kinds:
            yield node
        todo += [child for child in node.named_children if child.type not in _SCOPE_NODES]


def _bound_anywhere_in(statement: SyntaxNode) -> set[str]:
    return {name for node in _in_statement(statement, _LOCAL_BINDING_TYPES) for name in _names_bound_by(node)}


def _own_fields_set(statement: SyntaxNode, own: str) -> set[str]:
    """The ``x`` of each ``own.x`` that a statement sets or deletes."""
    parts = ((node.child_by_field_name("object"), node.child_by_field_name("attribute")) for node in _in_statement(statement, ("attribute",)))
    return {name_text(name) for held, name in parts if held is not None and name is not None and name_text(held) == own and use_of(name).writes}


def _given_by(function: SyntaxNode) -> list[tuple[str, bool]]:
    """The parameters behind a method's own object, each with whether a call can give it by its place."""
    found: list[tuple[str, bool]] = []
    parameters, by_place = function.child_by_field_name("parameters"), True
    for each in [p for p in parameters.named_children if p.type != "comment"][1:] if parameters is not None else ():
        name = each.child_by_field_name("name") or (each.named_children[0] if each.type == "typed_parameter" else each)
        by_place = by_place and name.type not in ("list_splat_pattern", "keyword_separator")
        if name.type == "identifier":
            found.append((name_text(name), by_place))
    return found


def _has_option(arguments: SyntaxNode | None, name: str, value: str) -> bool:
    """Whether a call gives ``name=<value>``, a constant by its kind in the syntax tree (``true``)."""
    options = [a for a in (arguments.named_children if arguments is not None else ()) if a.type == "keyword_argument"]
    given = [a.child_by_field_name("value") for a in options if name_text(a.child_by_field_name("name")) == name]
    return any(each is not None and each.type == value for each in given)


_DISPATCH_TIER = "override_dispatch"
_INIT_TIER = CONSTRUCTOR_INIT
#: What Python may run to make an object, in its order (``_ClassResolver.runs_to_make``).
_MAKERS = ("__new__", "__init__", "__post_init__")
_FUZZY_TIER = "global_fuzzy"
#: On a link until it goes into the graph: [class, [[class, member], ...]], see ``_MADE_UNLESS``.
_DISPATCH_IF = "dispatch_if"
#: File node metadata: its calls on a value of just one class, unless a class below one of those named has a member of its own by the
#: name: [caller, target, class of the value, [[class, member], ...], the link's metadata]. Override dispatch decides on every build.
_MADE_UNLESS = "made_unless"
#: File node metadata: its ``self.x(...)`` calls that no method of the class or its bases answers, for each caller
#: [caller, class, [[x, line, argument count, place], ...]]. Override dispatch reads them on every build, for a subclass that
#: comes later answers one.
_OPEN_SELF_CALLS = "open_self_calls"
#: Text calls with a runtime receiver whose declared class has no indexed hook: [caller, class, link metadata].
_OPEN_TEXT_CALLS = "open_text_calls"


def _through_aliases(calls: list[RawCall], classes: _ClassResolver) -> Iterator[RawCall]:
    """*calls*, and for each name of an annotation that is a type alias (``SessionDep = Annotated[Session,
    Depends(get_db)]``) what the alias's value calls and is handed, for the def that names it."""
    for call in calls:
        if call.call_type != "annotation":
            yield call
            continue
        for used in classes.alias_uses(call.caller_file, call.call_name) if classes.is_type(call.caller_file, call.no_type_if) else ():
            if used.as_value:
                yield replace(used, caller_node_id=call.caller_node_id, call_line=call.call_line)
            else:
                yield replace(used, for_def=call.caller_node_id, call_line=call.call_line, postponed=True)


_BY_NAME = frozenset({"same_file", "import_resolved"})


def _said(
    call: RawCall, answers: Answers, symbol: Callable[[Declaration], str | None], classes: _ClassResolver
) -> dict[str, bool] | None:
    """What the checker says that a name leads to, each with whether it is that in every case; {}: nothing of the repository. None
    where it says nothing, or names something the graph has no symbol for (a variable that holds the function)."""
    if call.at is None:
        return None
    declared = answers.at(call.caller_file, *call.at)
    if declared is None:
        return None
    if call.span is not None and (called := answers.called(call.caller_file, call.span, later=call.via_alias is not None)) is not None:
        declared = called
    targets = {node_id: all(d.everywhere for d in declared if symbol(d) == node_id) for d in declared if (node_id := symbol(d)) is not None}
    if len(targets) < len({(d.file, d.line) for d in declared}) or any(classes.is_replaced(t, call.caller_file) for t in targets):
        return None
    return targets


def _checked(
    call: RawCall, ours: list[Edge], targets: dict[str, bool], graph: KnowledgeGraph, classes: _ClassResolver, sure: bool
) -> list[Edge]:
    """The links of a name after the checker was asked: to the ``targets`` it says, with what our own rules know of the same link.

    What our rules follow by its name alone, with certainty, stands: a definition of the file, or what an import binds. Of a name that
    is bound twice pyrefly takes the first import, Python the last; and a link to a library's module is ours, too.

    ``sure`` is False where no type can decide: one of several imports binds a name on the way (``try``, ``if``, a folder that
    nothing names). Then what the checker says is one more that may be meant, beside ours."""
    if sure and len(ours) == 1 and ours[0].confidence == 1.0 and (ours[0].metadata or {}).get("resolution_tier") in _BY_NAME:
        return ours
    known = {edge.target_id: edge for edge in ours}
    out = [] if sure else [edge for edge in ours if edge.target_id not in targets]
    for target, everywhere in targets.items():
        confidence = 1.0 if sure and len(targets) == 1 and everywhere else MAY_RUN
        edge = known.get(target)
        if target == call.caller_node_id and edge is None:
            continue  # a function that calls itself
        if edge is None:
            meta = _build_edge_metadata(call, CHECKER)
            if target.endswith(f":{NodeKind.METHOD}") and call.call_type not in ("simple", "super_method"):
                path, qualified, _ = target.rsplit(":", 2)
                meta["dispatch_from"] = f"{path}:{qualified.rpartition('.')[0]}:{NodeKind.CLASS}"
            edge = Edge(source_id=call.caller_node_id, target_id=target, type=EdgeType.CALLS, confidence=confidence, metadata=meta)
            if call.as_value:
                edge = _as_reference(edge, graph, only_sets=call.only_sets, on_class=functools.partial(_on_class_object, call, classes), as_base=call.as_base)
        elif edge.metadata is not None:
            edge = replace(edge, confidence=confidence, metadata={**edge.metadata, "resolution_tier": CHECKER})
        if edge is not None:
            out.append(edge)
    return out


def _is_open_self_call(call: RawCall) -> bool:
    """Whether an unresolved call may run a subclass's method or build a class an attribute holds."""
    return call.on_own and call.enclosing_class_id is not None and not call.as_value


def _is_typing_only(graph: KnowledgeGraph, method: str) -> bool:
    node = graph.get_node(method)
    return node is not None and TYPING_ONLY in (node.metadata or {})


def is_fuzzy(edge: Edge) -> bool:
    return (edge.metadata or {}).get("resolution_tier") == _FUZZY_TIER


def _set_own(call: RawCall, graph: KnowledgeGraph, setters: FieldLinks) -> None:
    """``LIMIT = 4`` where that is the name of the file: in a function that says ``global LIMIT``, and at the top of the file, but for the
    line that the constant has there."""
    constant = graph.get_node(f"{call.caller_file}:{call.call_name}:{NodeKind.CONSTANT}")
    if constant is None or call.call_name in call.local_names or call.sets is None:
        return
    if call.caller_node_id.endswith(f":{NodeKind.FILE}") and call.call_line == constant.start_line:
        return
    setters.add(call.caller_node_id, constant.id, EdgeType.WRITES, _place_of_use(call), call.sets)


def _place_of_use(call: RawCall) -> Place:
    """Where the field or the constant is named; ``f()`` after ``f = self.price`` has another name, so it is the line alone."""
    return call.call_at if call.call_at is not None and call.via_alias is None else (call.call_line,)


def _as_reference(
    edge: Edge, graph: KnowledgeGraph, only_sets: bool = False, on_class: Callable[[], bool] = lambda: False, as_base: bool = False,
) -> Edge | None:
    """A name that is read without being called, resolved as a call to it would be, with the call's metadata (``call_line``
    is where it stands): a ``REFERENCES`` edge to the function, method, class or constant. A property read through an instance runs
    its getter: a ``CALLS`` edge of call type ``property`` that keeps ``dispatch_from``, so it reaches the getter's overrides as a
    method call reaches a method's; *on_class* (``Box.size``, ``cls.size``) gives the property object, which runs nothing: a value used, as any
    other. *only_sets*: what a module holds (``lib.LIMIT = 9``), or the property that such a write runs, its setter or deleter, or the error that it has none. *as_base*, no class: ``EXTENDS`` says that. Never by a fuzzy match on the name alone (``global_fuzzy``), and never to the scope
    itself."""
    meta = edge.metadata or {}
    if is_fuzzy(edge) or edge.source_id == edge.target_id:
        return None
    if meta.get("call_type") in ("path", "named"):
        return edge
    kind, named = edge.target_id.rpartition(":")[2], graph.get_node(edge.target_id)
    is_property = _is_property(named)
    if kind not in _USED or (only_sets and kind == NodeKind.METHOD and not is_property) or (as_base and kind == NodeKind.CLASS):
        return None
    kept = {k: v for k, v in meta.items() if k != "arg_count"}
    if is_property:
        if only_sets and _keeps_what_is_set(named):
            return None
        if not on_class():  # ``dispatch_from`` stays: a read through a base type reaches every override, as a method call does.
            return Edge(source_id=edge.source_id, target_id=edge.target_id, type=EdgeType.CALLS,
                        confidence=edge.confidence, metadata=kept | {"call_type": "property"})
        kept.pop(_DISPATCH_IF, None)  # and ``k.size`` of a ``k: type[Box]`` every override as well: k may be a class below
    else:
        for mark in ("dispatch_from", _DISPATCH_IF):
            kept.pop(mark, None)
    return Edge(source_id=edge.source_id, target_id=edge.target_id, type=EdgeType.REFERENCES,
                confidence=edge.confidence, metadata=kept)


_USED = frozenset({NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.CLASS, NodeKind.CONSTANT})


class _Named(NamedTuple):
    """The names of the repository: those that a bare name can mean, and all, those of a member after a dot too."""

    alone: frozenset[bytes]
    all: frozenset[bytes]


class _Found(list[RawCall]):
    """The calls and uses of a file, as they are found. ``named``: what anything of the repository is called; any other name that is read
    leads to none of it."""

    def __init__(self, named: _Named) -> None:
        super().__init__()
        self.named = named
        self.comps: list[tuple[Any, int, int]] = []  # the comprehensions and lambdas outside of functions, as `_walk_scope_calls` lists them


def _on_class_object(call: RawCall, classes: _ClassResolver) -> bool:
    """Whether *call* names an attribute of a class object itself (``Box.size``, ``cls.size``), not of an instance."""
    if call.call_type != "attribute":
        return False
    if (hint := call.receiver_hint) is not None:
        return classes.is_class_object(hint, call.caller_file, call.enclosing_class_id, call.scope_hints)
    receiver = call.receiver or ""
    if receiver == "cls" and call.enclosing_class_id:
        return True
    return receiver.partition(".")[0] not in call.local_names and classes.class_object(receiver, call.caller_file) is not None


def _is_property(node: Node | None) -> bool:
    """Whether *node* is read as an attribute."""
    return node is not None and is_property(node.decorators)


def _keeps_what_is_set(prop: Node | None) -> bool:
    """A ``cached_property``: a write puts the value beside it and runs nothing (the documentation of ``functools``)."""
    decorators = (prop.decorators or ()) if prop is not None else ()
    return any(d.lstrip("@").split("(")[0].rsplit(".", 1)[-1] == "cached_property" for d in decorators)


def _add_constructor_inits(graph: KnowledgeGraph, classes: _ClassResolver) -> int:
    """A class that is called (a CALLS edge into it: something constructs it) runs its ``__new__`` and ``__init__``, the
    class's own or the nearest base's, and a dataclass its ``__post_init__``: one ``constructor_init`` CALLS edge from the
    class to each. A caller keeps its one edge to the class, so what it calls is counted as before, and a walk along CALLS
    goes on from the class into what runs, an inherited one too.

    Whole-graph and idempotent, like override dispatch: old edges are dropped and derived again, so a base's
    ``__init__`` added in a file the constructing file never references is found by an incremental build too.
    """
    graph.remove_edges(
        [e for e in graph.get_edges(edge_type=EdgeType.CALLS)
         if (e.metadata or {}).get("resolution_tier") == _INIT_TIER and (e.metadata or {}).get("language") is None]
    )
    constructed = sorted({e.target_id for e in graph.get_edges(edge_type=EdgeType.CALLS)
                          if e.target_id.endswith(f":{NodeKind.CLASS}")})
    added = 0
    written = {name for _, name in classes.methods}
    for class_id, name in itertools.product(constructed, [name for name in _MAKERS if name in written]):
        def link(class_id: str = class_id, name: str = name) -> Edge | None:
            method = classes.runs_to_make(class_id, name)
            return None if method is None else Edge(
                source_id=class_id, target_id=method, type=EdgeType.CALLS,
                metadata={"resolution_tier": _INIT_TIER, "call_type": "constructor"})

        for edge in _links(*classes.ways.answers(link)):
            graph.add_edge(edge)
            added += 1
    return added


def _add_override_dispatch(
    graph: KnowledgeGraph,
    classes: _ClassResolver,
    class_method_index: dict[tuple[str, str], str],
) -> int:
    """A call bound to ``B.m`` on a receiver whose type is declared as C (``self`` in C, ``x: C``) also reaches
    every in-repo override of ``m`` in C's descendants: one ``override_dispatch`` CALLS edge each (confidence 0.6).
    A property that is used on a class (``k: type[C]``) reaches them the same way, as the ``REFERENCES`` edge that it is.
    So does a ``self.m()`` that nothing in C or its bases answers (``open_self_calls``): it runs a descendant's ``m``, or
    builds the class an attribute ``m`` holds.

    For the whole graph, from which the old ones are gone: derived from the marked edges (``dispatch_from``) and the current
    class hierarchy, so an override added in a file the caller's file never references is picked up by an incremental build too.
    A resolved call of a dunder dispatches only for protocols with a runtime receiver. Context manager hooks use the same
    receiver information as other method calls.
    """
    children: dict[str, set[str]] = {}
    held: set[str] = set()  # the attribute names that hold a class somewhere
    for node in graph.iter_nodes():
        if node.kind == NodeKind.CLASS:
            held.update(a for a, hint in ((node.metadata or {}).get("attr_types") or {}).items() if _holds_class(hint))
            for base in classes.possible_bases(node.id):
                children.setdefault(base, set()).add(node.id)
    descendants: dict[str, list[str]] = {}

    def below(class_id: str) -> list[str]:
        if class_id not in descendants:
            out, seen, stack = [], {class_id}, [class_id]
            while stack:
                for child in sorted(children.get(stack.pop(), ())):
                    if child not in seen:
                        seen.add(child)
                        out.append(child)
                        stack.append(child)
            descendants[class_id] = out
        return descendants[class_id]

    added: list[Edge] = []
    direct = [e for kind in (EdgeType.CALLS, EdgeType.REFERENCES) for e in graph.get_edges(edge_type=kind)]
    # with the place: two calls on one line are two, and a call that leads to an override by itself needs no second link to it
    seen_edges: set[tuple[str, str, int, tuple[int, ...]]] = {
        (e.source_id, e.target_id, e.metadata["call_line"], tuple(e.metadata.get("call_at") or ()))
        for e in direct
        if e.metadata and e.metadata.get("call_line")
    }

    def reach(caller: str, target: str | None, origin: str, meta: dict[str, Any], kind: EdgeType = EdgeType.CALLS) -> None:
        name = target.rsplit(":", 2)[1].rsplit(".", 1)[-1] if target is not None else ""
        text_hooks = meta.get("text_hooks")
        if not text_hooks and name.startswith("__") and name.endswith("__") and name != "__call__" and name not in _CONTEXT_MANAGER_HOOKS:
            return
        for sub in below(origin):
            if text_hooks:
                override = _text_target(sub, text_hooks, classes)
            else:
                override = class_method_index.get((sub, name))
            key = (caller, override or "", meta.get("call_line") or 0, tuple(meta.get("call_at") or ()))
            if override is None or override == target or key in seen_edges or _is_typing_only(graph, override):
                continue
            seen_edges.add(key)
            extra = {k: v for k, v in meta.items() if k not in ("dispatch_from", "places")}
            extra.update(resolution_tier=_DISPATCH_TIER, derived=True)
            if target is not None:
                extra["dispatch_of"] = target
            if text_hooks:
                extra["arg_count"] = int(override.rsplit(":", 2)[1].endswith(".__format__"))
            if len(places := meta.get("places") or ()) > 1:
                extra["places"] = [at[:2] for at in places]
            added.append(Edge(source_id=caller, target_id=override, type=kind, confidence=MAY_RUN, metadata=extra))

    def has_its_own(class_id: str, member: str) -> bool:
        node = graph.get_node(class_id)
        kept = (node.metadata or {}) if node is not None else {}
        return (class_id, member) in class_method_index or any(member in (kept.get(key) or ()) for key in ("attr_types", "fields"))

    # Where one call may mean several methods, the first says what an override stands for: by its name, for an update finds them in another order.
    marked = [edge for edge in direct if edge.metadata.get("dispatch_from") is not None]
    for edge in sorted(marked, key=lambda edge: (edge.source_id, edge.target_id)):
        reach(edge.source_id, edge.target_id, edge.metadata["dispatch_from"], edge.metadata, edge.type)
    for file_node in graph.iter_nodes():
        for caller, target, origin, members, meta in (file_node.metadata or {}).get(_MADE_UNLESS, ()):
            if any(has_its_own(sub, member) for class_id, member in members for sub in below(class_id)):
                reach(caller, target, origin, meta)
    for file_node in graph.iter_nodes():
        for caller, owner, meta in (file_node.metadata or {}).get(_OPEN_TEXT_CALLS, ()):
            reach(caller, None, owner, meta)
        open_calls = (file_node.metadata or {}).get(_OPEN_SELF_CALLS, ())
        for caller, owner, name, line, args, at, *said in ((*who, *call) for *who, made in open_calls for call in made):
            for target in (*_open_targets(owner, below(owner), name, classes, name in held), *said):  # said: by the type checker
                key = (caller, target, line, tuple(at or ()))
                if key in seen_edges or graph.get_node(target) is None:
                    continue
                seen_edges.add(key)
                added.append(Edge(source_id=caller, target_id=target, type=EdgeType.CALLS, confidence=MAY_RUN, metadata={
                    "call_line": line, "resolution_tier": _DISPATCH_TIER, "derived": True, "call_type": "self_method", "arg_count": args,
                    "is_method": True, "source_line": line, **({"call_at": list(at)} if at else {})}))
    for edge in added:
        graph.add_edge(edge)
    return len(added)


def _open_targets(owner: str, below: list[str], name: str, classes: _ClassResolver, held: bool) -> Iterator[str]:
    """What an unresolved ``self.<name>(...)`` in ``owner`` may run: its own or a base's method, that of each class below
    it, and the class the attribute holds on ``owner``, a base or a class below. A private name
    (``__m``) is ``owner``'s alone: Python stores it under the class's own name. *held*: some class's attribute ``name``
    holds a class."""
    private = name.startswith("__") and not name.endswith("__")
    yield from classes.own_or_inherited(owner, name, inherited=not private)
    if held:
        yield from classes.held_classes(owner, name, inherited=not private)
    for sub in () if private else below:
        if (method := classes.methods.get((sub, name))) is not None:
            yield method
        if held:
            yield from classes.held_classes(sub, name, inherited=False)


# ---------------------------------------------------------------------------
# Stats tracking
# ---------------------------------------------------------------------------


@dataclass
class _ResolutionStats:
    total: int = 0
    resolved: int = 0
    same_file: int = 0
    import_resolved: int = 0
    receiver_method: int = 0
    global_fuzzy: int = 0
    self_calls: int = 0
    scope_bound: int = 0
    skipped: int = 0


# ---------------------------------------------------------------------------
# Index builders
# ---------------------------------------------------------------------------


class _Ways:
    """Works out everything an answer may be when it depends on names with several choices, by running the work again for
    each option of each question it asks on its way. A sub-answer that is kept (``_ClassResolver._memo``) is worked out on
    its own and then is one question, whose options are its different values: so work grows with the number of values, not
    with the combinations of choices behind them. Some values may belong to choices that never meet."""

    def __init__(self) -> None:
        self.unsure = False  # whether the run in progress met a name with several choices
        self._path: list[int] = []  # the option taken at each question of this run
        self._sizes: list[int] = []
        self._names: dict[tuple[str, ...], int] = {}  # a name keeps its choice for a whole run
        self._first: tuple[object, Any] | None = None  # what ``once`` was asked for in this run, and the answer
        self._found: dict[tuple[int, ...], Any] = {}  # what ``again`` gave in the runs so far
        self._asked = 0  # how often in this one
        self._chosen: dict[object, Any] = {}  # what ``same`` gave in this run
        self._running = False

    def answers(self, work: Callable[[], _T]) -> tuple[list[_T], bool]:
        """The different values of ``work()``, and whether there are several or it may be something else, too (``each``)."""
        found, unsure = self.each(work)
        return found, unsure or len(found) > 1

    def each(self, work: Callable[[], _T]) -> tuple[list[_T], bool]:
        """The different values of ``work()``, and whether it may be something else, too: a name with several choices had a part in them, or
        nobody knows one of them. Without that it surely is one of these: ``x: Cart | Box``."""
        outer = self.unsure, self._path, self._sizes, self._names, self._first, self._found, self._asked, self._chosen, self._running
        self._found = {}
        found: list[_T] = []
        unsure, path = False, []
        try:
            while True:
                self.unsure, self._path, self._sizes, self._names, self._first, self._asked, self._chosen, self._running = False, path, [], {}, None, 0, {}, True
                value = work()
                if value not in found:
                    found.append(value)
                unsure = unsure or self.unsure
                while path and path[-1] == self._sizes[len(path) - 1] - 1:
                    path.pop()
                if not path:
                    return found, unsure
                path[-1] += 1
        finally:
            self.unsure, self._path, self._sizes, self._names, self._first, self._found, self._asked, self._chosen, self._running = outer

    def take(self, options: Sequence[_T], unsure: bool) -> _T:
        """One of the options, in the end each of them; the first outside ``answers``."""
        self.unsure = self.unsure or unsure
        if len(options) == 1 or not self._running:
            return options[0]
        at = len(self._sizes)
        self._sizes.append(len(options))
        if at == len(self._path):
            self._path.append(0)
        return options[self._path[at]]

    def same(self, asked: object, options: Sequence[_T], unsure: bool) -> _T:
        """``take`` for a question that a run may come to twice, for the class of a value and for how sure that is: the option of the first time."""
        if not self._running or len(options) == 1:
            return self.take(options, unsure)
        if asked not in self._chosen or self._chosen[asked] not in options:
            self._chosen[asked] = self.take(options, unsure)
        self.unsure = self.unsure or unsure
        return self._chosen[asked]

    def again(self, work: Callable[[], _T]) -> _T:
        """What ``work()`` gives, which asks no question itself. A run for each of the options comes by here again, and up to the next question all
        runs with the same choices are the same: it is worked out in the first of them."""
        if not self._running:
            return work()
        self._asked += 1
        at = (self._asked, *self._path[: len(self._sizes)])
        if at not in self._found:
            self._found[at] = work()
        return self._found[at]

    def once(self, asked: object, work: Callable[[], _T]) -> _T:
        """What ``work()`` gives for *asked*, handed on to who asks the same right after it in this run: worked out again it would be a
        question of its own, and all that the first answer may be would meet all that the second may."""
        if not self._running:
            return work()
        if self._first is None or self._first[0] is not asked:
            self._first = asked, work()
        return self._first[1]

    def choice(self, key: tuple[str, ...], options: Sequence[ImportChoice]) -> ImportChoice:
        """The choice for a name, the same one all through a run."""
        if key not in self._names:
            self._names[key] = self.take(range(len(options)), unsure=True)
        self.unsure = True
        return options[self._names[key]]


@dataclass(frozen=True)
class _Own:
    """The names that a function or class body, or a function around it, imports itself, each with all that its statements bind."""

    file_path: str = ""
    scope: str = ""
    names: Mapping[str, list[ImportChoice]] = field(default_factory=dict)
    unsure: frozenset[str] = frozenset()  # those among them that are only possibly what their one statement says


_NONE_OF_ITS_OWN = _Own()


class _OwnImports:
    """The imports that stand in functions and class bodies: each counts there, and in the functions inside, before the file's."""

    def __init__(self, graph: KnowledgeGraph) -> None:
        self._graph = graph
        self._kept: dict[str, _Own] = {}
        #: file -> [(the line of a statement, a name, all that it may bind, whether it is that for certain)]
        self._late: dict[str, list[tuple[int, str, list[ImportChoice], bool]]] = {
            n.file_path: [(line, name, found, sure) for line, name, found, sure in own]
            for n in graph.iter_nodes()
            if n.kind == NodeKind.FILE and (own := (n.metadata or {}).get(OWN_IMPORTS))
        }
        #: file -> the names among them that are not of Python's library
        self._names: dict[str, set[str]] = {}
        for path, found in self._late.items():
            for _, name, choices, _ in found:
                if any(choice["target"] is not None or not of_python(choice["module"]) for choice in choices):
                    self._names.setdefault(path, set()).add(name)
        self._scopes: dict[str, list[Node]] = {}
        for node in graph.iter_nodes() if self._late else ():
            if node.file_path in self._late and node.kind in (NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.CLASS):
                self._scopes.setdefault(node.file_path, []).append(node)

    def seen_from(self, scope_id: str, *, inside: bool = True) -> _Own:
        """What a scope sees of them. ``inside`` False: around it, as a class's bases and a function's annotations do."""
        path = scope_id.rsplit(":", 2)[0]
        if path not in self._late:
            return _NONE_OF_ITS_OWN
        key = scope_id if inside else f"{scope_id}\0around"
        if key not in self._kept:
            self._kept[key] = self._read(scope_id, path, inside)
        return self._kept[key]

    def every_name(self) -> set[str]:
        return {name for found in self._late.values() for _, name, *_ in found}

    def has(self, path: str, name: str) -> bool:
        """Whether a function or a class body of the file imports the name, one of Python's library too."""
        return any(name == bound for _, bound, *_ in self._late.get(path, ()))

    def names(self, path: str) -> Collection[str]:
        """What the functions and class bodies of a file import themselves, but for names of Python's library."""
        return self._names.get(path, ())

    def at(self, path: str, line: int) -> _Own:
        """What the scope sees whose ``def`` or ``class`` stands at a line; 0 is the module."""
        around = [node for node in self._scopes.get(path, ()) if _holds(node, line)] if line else []
        return self.seen_from(min(around, key=_lines).id) if around else _NONE_OF_ITS_OWN

    def placed(self, text: str, node: Node, *, inside: bool) -> str:
        """Type text of ``node`` with its place, where the file imports one of its names in a function: read in the body of ``node``, or
        around it."""
        names = self._names.get(node.file_path)
        if names is None:
            return text
        start = node.start_line or 0
        around = [n for n in self._scopes[node.file_path] if n.id != node.id and _holds(n, start)] if not inside else [node]
        return read_at(text, names, (min(around, key=_lines).start_line or 0) if around else 0)

    def _read(self, scope_id: str, path: str, inside: bool) -> _Own:
        here = self._graph.get_node(scope_id)
        if here is None or here.kind == NodeKind.FILE:
            return _NONE_OF_ITS_OWN
        around = [n for n in self._scopes.get(path, ()) if n.kind != NodeKind.CLASS and n.id != here.id and _holds(n, here.start_line or 0)]
        if inside:
            around.append(here)
        seen = sorted(around, key=_lines)
        names: dict[str, list[ImportChoice]] = {}
        unsure: set[str] = set()
        for scope in seen:  # the nearest first
            own: dict[str, list[ImportChoice]] = {}
            for line, name, choices, sure in self._late[path]:
                is_here = _holds(scope, line) and min((n for n in self._scopes[path] if _holds(n, line)), key=_lines).id == scope.id
                if name in names or not is_here:
                    continue
                if not sure:
                    unsure.add(name)
                own[name] = [*own.get(name, ()), *(c for c in choices if all(c["target"] != other["target"] for other in own.get(name, ())))]
            names |= own
        return _Own(path, scope_id, names, frozenset(unsure)) if names else _NONE_OF_ITS_OWN


def _holds(node: Node, line: int) -> bool:
    return (node.start_line or 0) <= line <= (node.end_line or 0)


def _lines(node: Node) -> int:
    return (node.end_line or 0) - (node.start_line or 0)


class _Imports(Mapping[tuple[str, str], str]):
    """(file, local name) -> the node its import binds it to; for a name that may be several, one of them (``_Ways``)."""

    def __init__(
        self,
        bound: Mapping[tuple[str, str], str],
        several: Mapping[tuple[str, str], list[ImportChoice]],
        ways: _Ways,
        met: Callable[[], None],
        again: Mapping[tuple[str, str], str],
    ) -> None:
        self._bound = bound
        self._several = several
        self._ways = ways
        self._again = again  # the names that their module binds to something else, too, and their constants (``pipeline.parser``)
        self._met = met  # called for each question that such a name has a part in
        self.own = _NONE_OF_ITS_OWN  # what the function whose names are being resolved imports itself: it comes first

    def _mine(self, key: tuple[str, str]) -> list[ImportChoice] | None:
        return self.own.names.get(key[1]) if key[0] == self.own.file_path else None

    def _options(self, key: tuple[str, str]) -> list[ImportChoice] | None:
        mine = self._mine(key)
        return mine if mine is not None else self._several.get(key)

    def is_choice(self, key: tuple[str, str]) -> bool:
        return self._options(key) is not None

    def choice(self, key: tuple[str, str]) -> ImportChoice | None:
        """What a name bound by several imports, or by one of the function itself, is, else None."""
        found = self._options(key)
        if found is None:
            return None
        is_own = self.own.names.get(key[1]) is found
        if is_own and len(found) == 1 and key[1] not in self.own.unsure:
            return found[0]
        self._met()
        return self._ways.choice((*key, self.own.scope) if is_own else key, found)

    def get(self, key: tuple[str, str], default: Any = None) -> Any:
        target, constant = self.imported(key), self._again.get(key) if self._mine(key) is None else None
        if constant is not None:  # a module is asked for its members, which no constant has
            is_module = (target or "").endswith((f":{NodeKind.FILE}", f":{NodeKind.EXTERNAL_MODULE}"))
            target = self._ways.take([target, constant], unsure=True) if is_module else constant
        return default if target is None else target

    def imported(self, key: tuple[str, str]) -> str | None:
        """What the import alone binds the name to."""
        choice = self.choice(key)
        return self._bound.get(key) if choice is None else choice["target"]

    def is_bound_again(self, key: tuple[str, str]) -> bool:
        return key in self._again

    def __getitem__(self, key: tuple[str, str]) -> str:
        target = self.get(key)
        if target is None:
            raise KeyError(key)
        return target

    def __contains__(self, key: object) -> bool:
        return isinstance(key, tuple) and self.get(key) is not None

    def __iter__(self) -> Iterator[tuple[str, str]]:
        return iter(self._bound)

    def __len__(self) -> int:
        return len(self._bound)


_TRUTH = re.compile(rb"__(?:bool|len)__")  # what Python asks an object for when it wants to know whether it is truthy
_TRUTH_GIVEN = re.compile(rb"(?<!def )__(?:bool|len)__")


def _library_type(type_name: str) -> type | None:
    """The class itself of a builtin and of a type of ``abc``, ``collections.abc``, ``enum`` or ``typing``."""
    module, _, name = type_name.rpartition(".")
    known = {"": builtins, "abc": abc, "collections.abc": collections.abc, "enum": enum, "typing": typing}.get(module)
    found = getattr(known, name, None)
    kind = typing.get_origin(found) or found
    return kind if isinstance(kind, type) else None


def _has_method(type_name: str, method: str) -> bool:
    """Whether an object of a type that is no project class can have the method: asked of the class itself (``_library_type``); of any
    other type nobody here knows it."""
    kind = _library_type(type_name)
    if kind is None or kind in (object, typing.Any):
        return True
    return any(method in vars(cls) for cls in kind.__mro__)  # of its objects: an ``Enum`` class has a length, a member has none


def _links(answers: Sequence[Edge | None], unsure: bool) -> list[Edge]:
    """The links a call's answers make (``_Ways.each``): the one that all of them are, or each as a link that only may be."""
    found: dict[str, Edge] = {}
    for edge in answers:
        if edge is not None and (edge.target_id not in found or outranks(edge, found[edge.target_id])):
            found[edge.target_id] = edge
    unsure = unsure or len(found) > 1 or None in answers
    return [replace(edge, confidence=min(edge.confidence, MAY_RUN)) if unsure else edge for edge in found.values()]


def _resolve_guarded(
    call: RawCall, classes: _ClassResolver, resolve: Callable[[RawCall], Edge | None],
) -> tuple[list[Edge | None], bool, RawCall | None, bool]:
    """When reaching values are incomplete, keep the ordinary analysis at the same call site."""
    classes.beside = set()
    if call.unread:
        return [], False, None, False
    found, uncertain = classes.ways.each(lambda: resolve(call))
    protocol = _PROTOCOL_CHECK in classes.beside
    classes.beside.discard(_PROTOCOL_CHECK)
    unknown = _NOBODY_KNOWS in classes.beside
    if not call.guarded or not (unknown or protocol):
        return found, uncertain, None, False
    negative = call.receiver_hint is not None and call.receiver_hint[0] == "not_instance"
    base = call.ordinary_hint
    guard, binds_receiver = _ordinary_guard_binding(*call.ordinary_guard_at) if call.ordinary_guard_at is not None else (None, False)
    if guard is not None and guard[0] == "not_instance":
        guard = _all_but_these(guard, base)
    if guard is not None:
        for kind, step in call.ordinary_guard_steps:
            guard = kind, _pack(guard) if kind in ("elem", "item_of") else f"{step}|{_pack(guard)}"
    ordinary_hint = guard or base
    if negative and call.receiver_hint is not None:
        exclusions = call.receiver_hint[1].partition("|")[0]
        if ordinary_hint is not None and ordinary_hint[0] == "not_instance":
            existing, _, value = ordinary_hint[1].partition("|")
            exclusions = ",".join(dict.fromkeys((*exclusions.split(","), *existing.split(","))))
            ordinary_hint = "not_instance", f"{exclusions}|{value}"
        else:
            ordinary_hint = _all_but_these(("not_instance", exclusions), ordinary_hint) or call.receiver_hint
    ordinary = replace(call, receiver_hint=ordinary_hint, guarded=guard is not None or negative)
    flow_types = classes.beside
    classes.beside = set()
    old, old_unsure = classes.ways.each(lambda: resolve(ordinary))
    classes.beside.discard(_PROTOCOL_CHECK)
    baseline = {edge.target_id for edge in old if edge is not None}
    baseline_types = classes.beside
    if not binds_receiver and not negative and guard is not None and guard[0] == "annotation":
        # A type of the value itself can still name implementations of a dynamic class check.
        # A check of a nominal builtin already determines the relevant class.
        members = _union_members(guard[1])
        if (protocol or not baseline or len(members) > 1) and any(
            type(_library_type(classes._outside_type(member, call.caller_file))) is not type for member in members
        ):
            plain = replace(call, receiver_hint=base, guarded=False)
            for edge in classes.ways.each(lambda: resolve(plain))[0]:
                if edge is not None and edge.target_id not in baseline:
                    found.append(edge)
    if baseline and all(edge is None or edge.target_id in baseline for edge in found):
        classes.beside = baseline_types
        return old, old_unsure, ordinary, True
    classes.beside |= flow_types
    # An ordinary check that did not give the call a target still participated in
    # the whole-value guesses. Only a proven exclusion narrows those guesses.
    guessed = ordinary if negative else replace(ordinary, guarded=False)
    return [*found, *old], True, guessed, bool(baseline)


def _library_may_give(module: str, name: str) -> bool:
    """Whether ``from module import *`` can bring the name, of a module that the project does not have. One of Python's own library is asked by
    its text: what a process has loaded differs from a build to a server. Of any other nobody knows it."""
    if module.partition(".")[0] not in sys.stdlib_module_names:
        return True
    at = Path(sysconfig.get_path("stdlib"), *module.split("."))
    text = next((path for path in (at.with_suffix(".py"), at / "__init__.py") if path.is_file()), None)
    scope = read_module_scope(text) if text is not None else None  # none: it is written in C
    return scope is None or scope.dynamic or bool(scope.stars) or (scope.gives(name) and (name in scope.names or name in scope.imports))


def _fixture_call(at: Node) -> dict[str, Any]:
    return {"call_line": at.start_line, "resolution_tier": FIXTURE, "call_type": "fixture"}


def class_resolver(graph: KnowledgeGraph, repo_path: Path | None) -> _ClassResolver:
    """The class resolver over ``graph``'s indexes, as call tracing builds it: heritage and type analysis name base
    classes and annotations with it too (pipeline.type_names), so all three resolve a name alike."""
    return _ClassResolver(
        graph, _build_import_name_index(graph), _build_same_file_index(graph), _build_class_method_index(graph), repo_path)


def _build_same_file_index(
    graph: KnowledgeGraph,
) -> dict[tuple[str, str], str]:
    """Build (file_path, symbol_name) -> node_id for same-file resolution.

    Only module-scope names are indexed: a bare call ``foo()`` can bind to a
    module-level function or class, never to a method (``Cls.foo`` is only
    reachable through an attribute, e.g. ``self.foo()``).

    A class in a class body (``Cart.Item``) is named bare only from that body, for an annotation say. It stands for its
    name when the file has no other: never over a module-level definition, and not at all when two classes of the
    file each hold one (``Meta``), where any choice would be a guess that depends on the graph's order.
    """
    index: dict[tuple[str, str], str] = {}
    inner: dict[tuple[str, str], str | None] = {}
    for node in graph.iter_nodes():
        if node.kind not in (NodeKind.FUNCTION, NodeKind.CLASS) or "." in node.name or (node.metadata or {}).get("nested_in"):
            continue
        key = (node.file_path, node.name)
        if is_nested_def(node.id, node.kind):
            inner[key] = None if key in inner else node.id
        else:
            index[key] = node.id
    for key, node_id in inner.items():
        if node_id is not None:
            index.setdefault(key, node_id)
    return index


def _build_import_name_index(
    graph: KnowledgeGraph,
) -> dict[tuple[str, str], str]:
    """Build (file_path, local_name) -> target_node_id from IMPORTS edges.

    For 'from X import Y': local_name is Y (or alias if aliased).
    For 'import X.Y.Z as W': local_name is W.
    For 'import X.Y.Z': X, X.Y and X.Y.Z, bound to their packages and the module (see ``_module_bindings``).

    A function's own (``deferred``) imports count in that function alone (``_OwnImports``).
    """
    index: dict[tuple[str, str], str] = {}
    bound_at: dict[tuple[str, str], tuple[int, str]] = {}
    file_nodes = [n for n in graph.iter_nodes() if n.kind == NodeKind.FILE]
    files = {n.file_path: n.id for n in file_nodes}
    lines = {(n.file_path, rec.get("dot_count") or 0, rec.get("module_path") or "", name): rec.get("line", 0)
             for n in file_nodes for rec in (n.metadata or {}).get("py_imports") or () if not rec.get("deferred")
             for name in bound_by_record(rec)}
    for edge in import_edges(graph):
        # source_id format: "{file_path}:{filename}:File"
        source_parts = edge.source_id.rsplit(":", 2)
        for local_name, target in import_bindings(edge, files) if len(source_parts) == 3 else ():
            key = (source_parts[0], local_name)
            if not edge.metadata.get("deferred"):  # the later statement binds the name; between branches none is picked (see _Ways)
                at = (_import_line(lines, key, edge), target)
                if at >= bound_at.get(key, at):
                    index[key], bound_at[key] = target, at
    return index


def import_edges(graph: KnowledgeGraph) -> Iterator[Edge]:
    """The IMPORTS edges, with every way a file imports one target (``import Box`` and ``import Box as Default``): a stored
    graph holds one edge for each target, and the File node the others (``imported_twice``)."""
    yield from graph.get_edges(edge_type=EdgeType.IMPORTS)
    for node in graph.iter_nodes():
        for target, way in (node.metadata or {}).get("imported_twice") or () if node.kind == NodeKind.FILE else ():
            yield Edge(source_id=node.id, target_id=target, type=EdgeType.IMPORTS, metadata=way)


def _import_line(lines: dict[tuple[str, int, str, str], int], key: tuple[str, str], edge: Edge) -> int:
    """The line of the statement whose IMPORTS edge binds ``key`` (file, name); ``from . import x`` is recorded without
    a module path."""
    path, name = key
    dots = edge.metadata.get("dots", 1) if edge.metadata.get("import_style") == "relative" else 0
    return lines.get((path, dots, edge.metadata.get("import_path") or "", name), lines.get((path, dots, "", name), 0))


def import_bound_names(file_node: Node) -> frozenset[str]:
    """Names the file binds at module scope by an import statement (internal or external). A bare call of one is never
    matched by name elsewhere (tier 4), so a definition of that name added or removed in another file changes nothing
    here (pipeline/name_cascade.py)."""
    recs = (file_node.metadata or {}).get("py_imports") or ()
    names = {n for rec in recs if not (rec.get("deferred") or rec.get("is_star")) for n in bound_by_record(rec)}
    names.discard("")
    return frozenset(names)


def names_imported_by_file(graph: KnowledgeGraph) -> dict[str, frozenset[str]]:
    """file_path -> names bound at module scope by an import statement (internal or external)."""
    out: dict[str, frozenset[str]] = {}
    for node in graph.iter_nodes():
        if node.kind != NodeKind.FILE or not node.metadata:
            continue
        names = import_bound_names(node)
        if names:
            out[node.file_path] = names
    return out


def _build_class_method_index(
    graph: KnowledgeGraph,
) -> dict[tuple[str, str], str]:
    """Build (class_id, method_name) -> method_node_id from DEFINES edges."""
    index: dict[tuple[str, str], str] = {}
    for edge in graph.get_edges(edge_type=EdgeType.DEFINES):
        target = graph.get_node(edge.target_id)
        if target and target.kind == NodeKind.METHOD:
            index[(edge.source_id, target.name)] = target.id
    return index


def _build_name_to_nodes_index(
    graph: KnowledgeGraph,
) -> dict[str, list[Node]]:
    """Build symbol_name -> [Node] for tier 4 global fuzzy matching.

    Tier 4 only resolves simple (bare-name) calls, which can never reach a
    method, so methods are not candidates. Nor can they reach a def nested in
    another def from outside it: click's termui ``_getchar(echo)`` (a module
    global) was name-matched to ``CliRunner.isolation._getchar``, the repo's only
    *def* of that name, once nested defs became nodes (Jedi: DISAGREE). Nor can a Python call reach another
    language's definition: a builtin ``TimeoutError(...)`` is not the TS ``class TimeoutError``. Nor one in a program without an
    ending, which no import can name.
    """
    index: dict[str, list[Node]] = {}
    for node in graph.iter_nodes():
        if node.kind in (NodeKind.FUNCTION, NodeKind.CLASS) and "." not in node.name and not (
                node.metadata or {}).get("nested_in") and node.file_path.endswith(PYTHON_EXTENSIONS):
            index.setdefault(node.name, []).append(node)
    return index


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
        tree.root_node.children, calls, file_path, file_node_id, graph, module_hints=module_hints, file_reads=file_reads,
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

    places = Places(source)
    for raw in calls:
        if (place := raw.written or raw.at) is not None:
            line, column = places.at(place[0] - 1, place[1])
            raw.call_at = (line, column)
    return calls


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
    from tree_sitter import QueryCursor

    captures: dict[str, list[Any]] = QueryCursor(_file_defs_query()).captures(root)
    defs: set[str] = set()
    for node in captures.get("def", []):
        name = node.child_by_field_name("name")
        if name is not None and not _in_class_body(node):
            defs.add(name.text.decode("utf-8", errors="replace"))
    imported: set[str] = set()
    for node in captures.get("imp", []):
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


@functools.cache
def _types_query(types: tuple[str, ...]) -> Any:
    from tree_sitter import Query

    puts = _PUT_STATEMENT if "expression_statement" in types else ""  # of all statements that are an expression only these
    return Query(PY_LANGUAGE, "[" + " ".join(f"({t})" for t in types if t != "expression_statement") + "] @n" + puts)


def _scope_nodes(root: Any, types: tuple[str, ...]) -> list[Any]:
    """The nodes of *types* below *root*, in source order (a node before the nodes it holds). A tree-sitter query
    finds them in C: a walk in Python of every node cost more, and each scope of a file was walked again."""
    from tree_sitter import QueryCursor

    keyed = [((n.start_byte, -n.end_byte), n) for n in QueryCursor(_types_query(types)).captures(root).get("n", [])]
    # The query's order is not the source's. Of two nodes that start together the longer is first; of two with one
    # span (``with_item`` and its ``as_pattern``), the outer one.
    keyed.sort(key=lambda item: item[0])
    found: list[Any] = []
    i = 0
    while i < len(keyed):
        j = i + 1
        while j < len(keyed) and keyed[j][0] == keyed[i][0]:
            j += 1
        run = [n for _, n in keyed[i:j] if n.id != root.id]
        found.extend(sorted(run, key=_depth) if len(run) > 1 else run)
        i = j
    return found


def _depth(node: Any) -> int:
    depth = 0
    while (node := node.parent) is not None:
        depth += 1
    return depth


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


def _own_nodes(root: Any, types: tuple[str, ...], fences: frozenset[str], found: list[Any] | None = None) -> list[Any]:
    """The nodes of *types* below *root* that no node of *fences* holds below *root*, in source order: what a walk of
    *root*'s children that never enters a fence meets, a fence itself included. *found*: ``_scope_nodes(root, ...)``
    for types that include these and the fences, when the caller has it. A fence comes before the nodes it holds, so
    its end tells which those are: climbing from each node costs a search from the file's root per step."""
    wanted = frozenset(types)
    own: list[Any] = []
    fenced = 0  # where the last fence ends
    for node in _scope_nodes(root, tuple(sorted(wanted | fences))) if found is None else found:
        kind = node.type
        if (kind in wanted or kind in fences) and node.start_byte >= fenced:
            if kind in wanted:
                own.append(node)
            if kind in fences:
                fenced = node.end_byte
    return own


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
                    actual, out, caller_id, own_qual, file_path, enclosing_class_id, graph, _Closure(module_hints or {}, reads=file_reads),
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
                child, out, file_path, file_node_id, graph, class_name, class_node_id,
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
    scope.update(_collect_receiver_hints(func_ts, outer=around, found=found, scope=(graph, place) if caller_qual else None, rebound=rebound))
    scope = _given_by_pytest(func_ts, graph.get_node(caller_id) if caller_qual else None) | scope
    scope = _with_defs(scope, inner_ids, body, found)
    closure = _Closure(
        scope, outer.names | local_names, (outer.imports - local_names) | local_imports,
        {**{k: v for k, v in outer.defaults.items() if k not in local_names}, **_named_defaults(func_ts, outer.names, found)}, aliases,
        {**{k: v for k, v in outer.defs.items() if k not in local_names}, **inner_ids}, outer.reads,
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
    scope: dict[str, tuple[str, str]], inner_ids: Mapping[str, str], body: SyntaxNode | None, found: list[SyntaxNode] | None = None,
) -> dict[str, tuple[str, str]]:
    """The hints of a scope with the classes and the defs that stand in it (``local_class``, ``local_def``: their nodes). A def with
    decorators is what these make of it, else itself; a name that something else binds, too, holds what that says."""
    if not inner_ids or body is None:
        return scope
    others = {name for node in _binding_nodes(body, found) if node.type not in ("function_definition", *_IMPORTS) for name in _names_bound_by(node)}
    hints = dict(scope)
    for name, nid in inner_ids.items():
        if nid.endswith(f":{NodeKind.CLASS}"):
            hints[name] = ("local_class", nid)
        elif name not in others:
            itself, made = ("local_def", nid), scope.get(name)
            layers = (made[1] if made[0] == "decorated" else _pack(made)) if made is not None else ""
            hints[name] = ("decorated", f"{layers}{_LAYER}{_pack(itself)}") if layers else itself
    return hints


def _seen_inside(func_ts: Any, hints: dict[str, tuple[str, str]], imports: frozenset[str]) -> dict[str, tuple[str, str]]:
    """The hints of the scope around a function as the function sees them: none for a name that it imports itself, and a type with such a
    name in it is still read outside."""
    if not imports:
        return hints
    imported = imported_in(func_ts)
    line = _line_around(func_ts, ("function_definition",))
    return {name: _hint_read_at(hint, imported, line) if imported else hint for name, hint in hints.items() if name not in imports}


def _line_around(node: Any, kinds: tuple[str, ...] = ("function_definition", "class_definition")) -> int:
    """The line of the next statement around ``node`` that opens a scope; 0 for the module."""
    node = node.parent
    while node is not None and node.type not in kinds:
        node = node.parent
    return node.start_point[0] + 1 if node is not None else 0


def _hint_read_at(hint: tuple[str, str], names: Collection[str], line: int) -> tuple[str, str]:
    """``read_at`` for a hint and all hints in it."""
    how, text = hint

    def again(packed: str) -> str:
        return _pack(_hint_read_at(_unpack(packed), names, line))

    if how == "one_of":
        return _joined(_hint_read_at(part, names, line) for part in _options(hint))
    if how == "holding":
        return _with_inner(hint, lambda part: _hint_read_at(part, names, line)) or hint
    if how == "given":
        return how, _joined(_hint_read_at(part, names, line) for part in _options(hint))[1]
    if how == "handed":
        return _handed(hint, lambda part: _hint_read_at(part, names, line))
    if how == "decorated":
        return how, _LAYER.join(again(layer) for layer in text.split(_LAYER))
    if how == "applied":
        packed, *given = text.split(_GIVEN)
        handed = ((name, is_name, read_at(value, names, line)) for name, is_name, value in (each.partition("=") for each in given))
        return how, _GIVEN.join([again(packed), *map("".join, handed)])
    if how in ("elem", "falsy", "lambda") or how in _STEPLESS:
        return how, again(text)
    if how in ("item", "item_of", "attr_of", "returns_of"):
        step, _, base = text.partition("|")
        return how, f"{step}|{again(base)}"
    if how == "not_instance":
        classes, _, base = text.partition("|")
        return how, f"{read_at(classes, names, line)}|{again(base)}"
    if how == "call_item":
        index, called, callee = text.split("|", 2)
        return how, f"{index}|{called}|{read_at(callee, names, line)}"
    return hint if how in ("name", "local_class", "local_def", "builtin", "filled") else (how, read_at(text, names, line))


def _trace_class_scope(
    cls_ts: Any, out: _Found, cls_id: str, file_path: str, graph: KnowledgeGraph, closure: _Closure,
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
    defn: Any, nid: str | None, out: _Found, owner_id: str, file_path: str, enclosing_class_id: str | None,
    graph: KnowledgeGraph, closure: _Closure,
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
    defn: Any, owner_qual: str | None, file_path: str, graph: KnowledgeGraph, def_kind: str = NodeKind.FUNCTION,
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
    defn: Any, decorators: list[Any], out: _Found, caller_id: str, file_path: str,
    enclosing_class_id: str | None, aliases: dict[str, _Alias], own_id: str | None,
) -> None:
    """A nested def's or class's decorators and header run when the enclosing scope reaches the statement: they are its
    calls."""
    for dec in decorators:
        _extract_decorator_calls(dec, out, caller_id, file_path, None, own_id)
    _walk_header(defn, out, caller_id, file_path, enclosing_class_id, aliases, own_id)


def _walk_header(
    defn: SyntaxNode, out: _Found, caller_id: str, file_path: str, enclosing_class_id: str | None,
    aliases: dict[str, _Alias], own_id: str | None,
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
            out.extend(RawCall(
                caller_node_id=own_id, caller_file=file_path, call_name=name, call_line=part.start_point[0] + 1, call_type="annotation",
                arg_count=0, receiver=None, attr_chain=None, enclosing_class_id=None, no_type_if=unless)
                for name, unless in _names_in_type(part))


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


def _made_for(own_id: str | None, raws: list[RawCall], postponed: bool = False) -> None:
    """*raws* stand in the decorators or the header of the def or class *own_id* (None: it has no node)."""
    for raw in raws:
        if own_id is None or own_id == raw.caller_node_id:
            continue
        if raw.as_value:
            raw.caller_node_id, raw.read_in = own_id, raw.caller_node_id
        else:
            raw.for_def, raw.postponed = own_id, postponed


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


@dataclass(frozen=True)
class _Rebound:
    """A parameter with a written type that its function assigns again: what it was called with, the hints of each assignment by the
    node that makes it, and how the function reads a hint."""

    name: str
    written: tuple[str, str]
    given: dict[tuple[int, str], list[tuple[str, str] | None]]
    read: Callable[[tuple[str, str], int], tuple[str, str] | None]
    found: dict[tuple[int, str], list[Reach]] = field(default_factory=dict)  # for each assignment, what reaches it
    held: dict[tuple[int, str, int, int], tuple[str, str]] = field(default_factory=dict)  # ``_before``
    after: dict[tuple[Any, ...], tuple[str, str] | None] = field(default_factory=dict)  # ``at``, for the same ways that lead there
    tested: dict[int, list[str]] = field(default_factory=dict)  # the classes that a condition asks the name for
    others: dict[tuple[int, str, int], list[tuple[str, str]]] = field(default_factory=dict)  # ``_others``

    def _tested(self, condition: Any) -> list[str]:
        if condition.start_byte not in self.tested:
            self.tested[condition.start_byte] = _isinstance_classes(condition, self.name.encode())
        return self.tested[condition.start_byte]

    def _ways_to(self, binding: Any) -> list[Reach]:
        key = (binding.start_byte, binding.type)
        if key not in self.found:
            self.found[key] = reaching(binding, self.name.encode(), self._tested) or []
        return self.found[key]

    def at(self, place: Any, depth: int = 0, steps: int = 0) -> tuple[str, str] | None:
        """What it may be at ``place``: one hint for each assignment that reaches it. None where that is not known."""
        ways = reaching(place, self.name.encode(), self._tested)
        if ways is None:
            return None
        key = (depth, steps, self._which(ways))
        if key not in self.after:
            self.after[key] = _one_of(self._left(
                (value, way.ruled_out) for way in ways
                for value in ([self.written] if way.binding is None else self._values(way.binding, depth, steps))
            ))
        return self.after[key]

    @staticmethod
    def _which(ways: list[Reach]) -> frozenset[tuple[int, str, tuple[str, ...]]]:
        """The ways by their place and what they rule out: the same for every place in a loop, in whatever order they lead there."""
        return frozenset(way.key for way in ways)

    @staticmethod
    def _left(values: Iterable[tuple[tuple[str, str], tuple[str, ...]]]) -> list[tuple[str, str]]:
        """Each value once, without the classes that it is no object of on any of the ways by which it comes: what one way rules out and
        another does not, it can still be."""
        out: dict[tuple[str, str], tuple[str, ...]] = {}
        for value, ruled_out in values:
            before = out.get(value)
            out[value] = ruled_out if before is None else tuple(cls for cls in before if cls in ruled_out)
        return [("not_instance", f"{','.join(classes)}|{_pack(value)}") if classes else value for value, classes in out.items()]

    def _hints(self, binding: Any) -> tuple[list[tuple[str, str] | None], list[tuple[str, str]]]:
        """The hints of an assignment, None for a value that nobody can type; and those that start from the name itself (``x = x.f()``)."""
        hints = self.given.get((binding.start_byte, binding.type), [None])
        own = [h for h in hints if h is not None and (h in _itself(self.name) or _rebinding(self.name, h) is not None)]
        return [h for h in hints if h not in own], own

    def _others(self, binding: Any, depth: int) -> list[tuple[str, str]]:
        """A value that nobody can type fits the written type, or a type checker would not let it pass."""
        key = (binding.start_byte, binding.type, depth)
        if key not in self.others:
            self.others[key] = [self.written if h is None else _or_written(self.read(h, depth), self.written) for h in self._hints(binding)[0]]
        return self.others[key]

    def _values(self, binding: Any, depth: int, steps: int) -> list[tuple[str, str]]:
        """What an assignment gives."""
        out = [*self._others(binding, depth)]
        for hint in self._hints(binding)[1]:
            before = self._before(binding, depth, steps)
            chain = _rebinding(self.name, hint)
            out.append(_or_written(_bind_chain_names(chain, lambda _, before=before: before), self.written) if chain is not None else before)
        return out

    def _before(self, binding: Any, depth: int, steps: int) -> tuple[str, str]:
        """What it was just before ``x = x.f()``. ``from_hint`` follows no more steps than 4."""
        key = (binding.start_byte, binding.type, depth, steps)
        if key not in self.held:
            ways = self._ways_to(binding)
            if len(ways) == 1 and steps < 4:
                self.held[key] = self.at(binding, depth, steps + 1) or self.written
            else:
                same = (depth, self._which(ways))
                if same not in self.after:
                    self.after[same] = self._stepped(ways, depth)
                self.held[key] = self.after[same] or self.written
        return self.held[key]

    def _stepped(self, ways: list[Reach], depth: int) -> tuple[str, str] | None:
        """The same after several ways, each of which may be such a step itself: what all of them started from, and the steps in between
        (``stepped``). To write out each way would double with every ``if c: x = x.f()``."""
        starts, made, seen, ways = [], set(), set(), list(ways)
        met = {way.key for way in ways}  # each way once: every step leads back to all the steps before it
        while ways:
            way = ways.pop()
            if way.binding is None:
                starts.append((self.written, way.ruled_out))
                continue
            starts += [(value, way.ruled_out) for value in self._others(way.binding, depth)]  # each way rules out classes of its own
            if (key := (way.binding.start_byte, way.binding.type)) not in seen:
                seen.add(key)
                own = self._hints(way.binding)[1]
                ways += [met.add(new.key) or new for new in self._ways_to(way.binding) if new.key not in met] if own else []
                made |= {_bind_chain_names(chain, lambda _: ("name", _HELD)) for hint in own if (chain := _rebinding(self.name, hint)) is not None}
        start = _one_of(self._left(starts)) or self.written
        return ("stepped", _joined((start, self.written, *sorted(made)))[1]) if made else start


#: Stands between a name and the place where an assignment reads it. No name can hold it.
_THERE = "\x1a"
#: Where an expression, or a statement without others in it, ends.
_WITH_A_BODY = frozenset({
    "block", "module", "if_statement", "elif_clause", "while_statement", "for_statement", "with_statement", "match_statement", "case_clause",
    "function_definition", "class_definition", "lambda", "decorated_definition",
})
_HELD = "\x1a"  # the name, in a step from a value to the next one (``stepped``)


def _with_names_there(hint: tuple[str, str], names: dict[str, str]) -> tuple[str, str]:
    """The hint of a value with each of ``names`` that it is made from written as its place has it."""
    def there(first: tuple[str, str]) -> tuple[str, str]:
        how, text = first
        head, dot, rest = text.partition(".") if how in ("alias", "name", "constructor", "call_attr") else ("", "", text)
        return how, f"{names.get(head, head)}{dot}{rest}"

    return _changed_at_heads(hint, there)


def _changed_at_heads(
    hint: tuple[str, str], change: Callable[[tuple[str, str]], tuple[str, str]], of_function: Collection[str] = (),
) -> tuple[str, str]:
    """A hint with each one that it starts from changed: that of ``x`` in ``x.a.b()``, those of all the values of ``x or y``. A ``handed``
    one whose function is a method of one of ``of_function``, the names of the function itself, is a call as any other: a parameter
    ``asyncio`` is no module."""
    how, text = hint
    if how == "call_item":
        index, *call = text.split("|", 2)
        return how, "|".join([index, *change((call[0], call[1]))])
    if how in ("one_of", "given"):
        return how, _joined(_changed_at_heads(part, change, of_function) for part in _options(hint))[1]
    if how == "holding":
        return _with_inner(hint, lambda part: _changed_at_heads(part, change, of_function)) or hint
    if how == "handed" and _named_first(plain := _options(hint)[0]) in of_function:
        return _changed_at_heads(plain, change, of_function)
    if how == "handed":
        return _handed(hint, lambda part: _changed_at_heads(part, change, of_function))
    if how not in ("elem", "falsy", "item") and (how == "name" or how not in _CHAIN_HOWS):
        return change(hint)
    step, bar, packed = ("", "", text) if how in _STEPLESS or how in ("elem", "falsy") else text.partition("|")
    return how, f"{step}{bar}{_pack(_changed_at_heads(_unpack(packed), change, of_function))}"


def _itself(name: str) -> tuple[tuple[str, str], tuple[str, str]]:
    return ("alias", name), ("falsy", _pack(("alias", name)))


def _or_written(value: tuple[str, str] | None, written: tuple[str, str]) -> tuple[str, str]:
    """A value given to a name that has a written type, which holds where the value has none (``given``). Of a list, a set, a dict or a
    tuple made there, what is in it has the written type's piece: ``xs = [load()]`` of ``xs: list[Cart]``."""
    if value is None or value == _UNTYPED:
        return written
    if value[0] not in _BUILT_IN or value == ("filled", "tuple"):  # how many are in it is not known
        return "given", _joined((value, written))[1]
    kind = _built_in(value)
    if kind not in _FILLED_LATER and value[0] != "holding":
        return value
    type_text, held = _held(value[1]) if value[0] == "holding" else (_type_holding(kind, len(_TAKEN_BY[kind])), [_UNTYPED] * len(_TAKEN_BY[kind]))
    if kind in _TAKEN_BY:
        pieces = [(how, step + _pack(written)) for how, step in _TAKEN_BY[kind]]
    else:  # a tuple, for a ``tuple[A, B]`` or for a ``Sequence[A]``
        pieces = [_or_written(("item", f"{i}|{_pack(written)}"), ("elem", _pack(written))) for i in range(len(held))]
    return _holding(type_text, (_one_of(_or_written(part, piece) for part in _parts(hint)) for hint, piece in zip(held, pieces, strict=True)))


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


def _hints_at(rebound: dict[str, _Rebound], place: Any) -> dict[str, tuple[str, str]]:
    return {name: hint for name, each in rebound.items() if (hint := each.at(place)) is not None}


def _own_object(method: Any) -> str:
    """The name a method gives its own object, or its class: the first positional parameter, whatever it is called.
    Empty when that is not proven: the method does more with the name than read it, its class binds the method again, or it has a
    decorator other than the builtin ``property`` and ``classmethod``."""
    params, body = method.child_by_field_name("parameters"), method.child_by_field_name("body")
    first = next((p for p in params.named_children if p.type != "comment"), None) if params is not None else None
    if first is None or first.type not in ("identifier", "typed_parameter", "default_parameter", "typed_default_parameter"):
        return ""
    name = next(_param_names(params), None)
    if name is None or any(c.type.endswith("splat_pattern") for c in first.named_children[:1]) or not all(map(_only_read, _named_at(body, name))):
        return ""
    around = method.parent
    decorators = [d for d in around.named_children if d.type == "decorator"] if around is not None and around.type == "decorated_definition" else []
    for written in (d.named_children[0] for d in decorators):
        if written.type != "identifier" or name_text(written) not in ("property", "classmethod"):
            return ""
        if not _is_builtin(_module_of(around), name_text(written)):
            return ""
    return name if _bound_once_in_class(method, name_text(method.child_by_field_name("name"))) else ""


def _module_of(node: Any) -> Any:
    while node.parent is not None:
        node = node.parent
    return node


#: Where a name stands as a value that is only read: the parent node, and the field the name fills (None: any).
_READS = {
    "attribute": "object", "call": "function", "subscript": "value", "assignment": "right", "keyword_argument": "value",
    "argument_list": None, "return_statement": None, "yield": None, "await": None, "comparison_operator": None,
    "boolean_operator": None, "not_operator": None, "binary_operator": None, "conditional_expression": None,
    "interpolation": None, "if_statement": "condition", "while_statement": "condition", "assert_statement": None,
}


def _only_read(node: Any) -> bool:
    parent = node.parent
    part = _READS.get(parent.type, "")
    return part is None or (part != "" and parent.child_by_field_name(part) == node)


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


@functools.lru_cache(maxsize=64)
def _is_builtin(module: Any, name: str, *, reads: bool = False) -> bool:
    """Whether ``name`` can only be the builtin in this file: no star import, and it stands nowhere but as a decorator or
    where it is called."""
    if any(c.type == "wildcard_import" for stmt in _scope_nodes(module, ("import_from_statement",)) for c in stmt.children):
        return False
    return all(
        node.parent.type == "decorator"
        or (node.parent.type == "call" and node.parent.child_by_field_name("function") == node)
        or (reads and _builtin_read(node))
        for node in _named_at(module, name)
    )



#: Where a class is handed on as a value and no name is bound to another: ``Rex[str]``, ``{"port": str}``, ``def f(kind=str)``.
_GIVEN_TO = {"subscript": "subscript", "pair": "value", "default_parameter": "value", "typed_default_parameter": "value"}


def _builtin_read(node: SyntaxNode) -> bool:
    while node.parent is not None and node.parent.type in ("tuple", "list", "parenthesized_expression"):
        node = node.parent
    parent = node.parent
    if parent is None:
        return False
    given = _GIVEN_TO.get(parent.type)
    return _only_read(node) or parent.type == "type" or (given is not None and node in parent.children_by_field_name(given))


def _named_at(tree: Any, name: str) -> Iterator[Any]:
    """Every place in ``tree`` that names ``name`` itself: not a comment, a string, or an attribute of another object."""
    for found in re.finditer(rb"\b%s\b" % re.escape(name.encode()), tree.text):
        start = tree.start_byte + found.start()
        node = tree.descendant_for_byte_range(start, tree.start_byte + found.end())
        if node.type == "identifier" and not (node.parent.type == "attribute" and node.parent.child_by_field_name("attribute") == node):
            yield node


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
        if kind == "assignment" and class_name is None and (left := node.child_by_field_name("left")) is not None and left.type == "identifier":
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


def _walk_for_calls(
    node: Any,
    out: _Found,
    source_node_id: str,
    file_path: str,
    enclosing_class_id: str | None,
    aliases: dict[str, _Alias] | None = None,
    descend: bool = True,
) -> None:
    """Walk the AST to find call nodes in a function/method body (``descend=False``: this node only).

    *aliases* maps a local name to its bindings
    (``get_style = console.get_style``); a bare call to that name is parsed as
    the call of each. An explicit stack, not recursion (see ``_walk_scope_statement``), in the same pre-order.
    """
    stack, stands = [(node, -1)], _Stands(node) if descend else None
    while stack:
        node, here = stack.pop()
        if here >= 0:
            out.comps[here] = (node, out.comps[here][1], len(out))
            continue
        kind = node.type
        stands_in = stands.enter(node, kind) if stands is not None else ""
        if kind == "call":
            raws = _alias_calls(node, aliases, source_node_id, file_path, enclosing_class_id)
            if not raws:
                raw = _parse_call_node(node, source_node_id, file_path, enclosing_class_id)
                raws = [raw] if raw is not None else []
            out.extend(raws)
            out.extend(_text_calls(node, source_node_id, file_path, enclosing_class_id))
        elif kind == "with_item":
            out.extend(_context_manager_calls(node, source_node_id, file_path, enclosing_class_id))
        elif kind in TEXT_NODES:
            out.extend(_text_calls(node, source_node_id, file_path, enclosing_class_id))
        elif descend and kind in _VALUE_NODES:
            _add_value_ref(node, out, source_node_id, file_path, enclosing_class_id, stands_in)
        if not descend:
            return  # only the first node is ever walked without its children
        if kind in _INNER_SCOPES:
            stack.append((node, len(out.comps)))
            out.comps.append((node, len(out), -1))
        stack.extend([(child, -1) for child in reversed(node.children)])



def _text_calls(node: SyntaxNode, caller: str, path: str, cls: str | None) -> Iterator[RawCall]:
    def builtin(name: str) -> bool:
        return _is_builtin(_module_of(node), name, reads=True)

    for use in text_uses(node, builtin):
        value = use.value
        steps = use.steps
        if value.type == "list_splat":
            value, steps = value.named_children[0], (("elem", ""), *steps)
        name, line = use.methods[0], node.start_point.row + 1
        args = int(name == "__format__")
        ordinary = _receiver_expr_hint(value)
        guarded = _narrowed_call(value, value, name, line, args, caller, path, cls)
        hint = guarded.receiver_hint if guarded is not None else ordinary
        if hint is None and name != "__format__":
            hint = _one_of(_alternative_hints(value, _receiver_expr_hint))
        if hint is None:
            continue
        for kind, step in steps:
            hint = kind, _pack(hint) if kind in ("elem", "item_of") else f"{step}|{_pack(hint)}"
            if ordinary is not None:
                ordinary = kind, _pack(ordinary) if kind in ("elem", "item_of") else f"{step}|{_pack(ordinary)}"
        yield RawCall(
            caller_node_id=caller, caller_file=path, call_name=name, call_line=line, call_type="attribute",
            arg_count=args, receiver="<expr>" if steps else _chain_receiver(value), attr_chain=None, enclosing_class_id=cls,
            receiver_hint=hint, guarded=guarded is not None and guarded.guarded, ordinary_hint=ordinary, text_methods=use.methods,
            ordinary_guard_at=guarded.ordinary_guard_at if guarded is not None else None, ordinary_guard_steps=tuple(steps),
            value_at=(value.start_point.row + 1, value.start_point.column),
        )


#: What can name something: a name, ``a.b`` (``self.work``, ``jobs.nightly``), the same in a ``case``, or a path written as text
#: (``"shop.cart.total"``, ``"shop.cart:total"``).
_VALUE_NODES = frozenset({"identifier", "attribute", "string", "dotted_name"})


def _add_value_ref(
    node: Any, out: _Found, source_node_id: str, file_path: str, enclosing_class_id: str | None, stands_in: str = "",
) -> None:
    """A name or ``a.b`` that is read, wherever it stands (``_is_read``), is resolved as a call to it would be, and marked
    ``as_value``: a ``REFERENCES`` edge, or a property's read."""
    if node.type == "string":
        path = _path_in(node) if _is_read(node, stands_in) else None
        name = path.replace(":", ".").rpartition(".")[2] if path is not None else ""
        told = _told(node) if name == path and enclosing_class_id is not None else None  # its own object? ``on_own`` says so
        if path is not None and (name != path or told is not None):
            out.append(RawCall(
                caller_node_id=source_node_id, caller_file=file_path, call_name=name, call_line=node.start_point[0] + 1,
                call_type="named" if name == path else "path", arg_count=0, receiver=told or path, attr_chain=None,
                enclosing_class_id=enclosing_class_id, as_value=True,
            ))
        return
    if node.type == "dotted_name":
        out.extend(_asked_for(node, source_node_id, file_path, enclosing_class_id))
        return
    name_node = node if node.type == "identifier" else node.child_by_field_name("attribute")
    in_a_function = not source_node_id.endswith(f":{NodeKind.CLASS}")  # in the body of a class its methods and fields are bare names, too
    known = out.named.alone if node is name_node and in_a_function else out.named.all
    if name_node.text not in known:
        return
    read = _is_read(node, stands_in)
    sets_own = read is None and in_a_function and _is_set_alone(node)
    if read is None and not sets_own:
        return
    raw = _parse_callee(node, node.start_point[0] + 1, 0, source_node_id, file_path, enclosing_class_id, is_called=False)
    if raw is not None and sets_own:
        use = use_of(node)
        raw.as_value, raw.sets_own, raw.only_sets, raw.sets = True, True, not use.reads, use.value
        out.append(raw)
    elif raw is not None:
        use = use_of(name_node) if node.type == "attribute" and (node.parent.type in _MAY_SET or not read) else None
        sets = use is not None and use.writes
        raw.as_value, raw.only_sets = True, not use.reads if use is not None and sets else not read
        raw.sets = use.value if use is not None and sets else None
        raw.as_base = stands_in == "base"
        if read or sets:  # ``conf.LIMIT: int`` alone does neither
            out.append(raw)


_PATTERNS = frozenset({"case_pattern", "union_pattern", "dict_pattern", "keyword_pattern"})


def _asked_for(path: Any, source_node_id: str, file_path: str, enclosing_class_id: str | None) -> Iterator[RawCall]:
    """What ``case lib.LIMIT`` and ``case Order(...)`` name, ``lib`` and ``lib.LIMIT``. A ``case`` with one name alone binds it, and an import's
    names have links of their own."""
    parts = path.named_children
    if path.parent.type != "class_pattern" and (path.parent.type not in _PATTERNS or len(parts) == 1):
        return
    for n, part in enumerate(parts):
        yield RawCall(
            caller_node_id=source_node_id, caller_file=file_path, call_name=name_text(part), call_line=part.start_point[0] + 1,
            call_type="attribute" if n else "simple", arg_count=0, receiver=".".join(map(name_text, parts[:n])) or None, attr_chain=None,
            enclosing_class_id=enclosing_class_id, as_value=True, at=(part.start_point[0] + 1, part.start_point[1]),
        )


#: What of a node binds a name, or says what a name belongs to: no use of anything else that has this name. None: every child.
_BINDS = {
    "function_definition": "name", "class_definition": "name", "default_parameter": "name", "typed_default_parameter": "name",
    "keyword_argument": "name", "named_expression": "name", "assignment": "left", "augmented_assignment": "left", "for_statement": "left", "for_in_clause": "left",
    "as_pattern": "alias", "attribute": "attribute", "parameters": None, "lambda_parameters": None, "typed_parameter": None,
    "as_pattern_target": None, "pattern_list": None, "tuple_pattern": None, "list_pattern": None, "list_splat_pattern": None,
    "dictionary_splat_pattern": None, "delete_statement": None, "global_statement": None, "nonlocal_statement": None, "aliased_import": None, "dotted_name": None,
    "keyword_pattern": None, "splat_pattern": None,
    "concatenated_string": None,  # a part of a longer text is no path
}
#: What a written type is made of, and what a class is based on.
_IN_TYPES = frozenset({
    "attribute", "subscript", "generic_type", "type_parameter", "union_type", "member_type", "constrained_type", "binary_operator",
    "list", "tuple", "parenthesized_expression",
})


class _Stands:
    """What a walk stands in, as it goes from the top down: ``type`` in a written type, ``base`` where a class names what it is based on, and
    not in the parts of these that are read (``Query(1)`` in ``Annotated[int, Query(1)]``). Handed down, for to climb from each name through all
    that holds it takes a sum of 10,000 texts 10,000 steps for each of them, and each step searches from the top of the file."""

    def __init__(self, start: Any) -> None:
        self._spans: list[tuple[int, str]] = []  # where each part ends that the walk stands in, and what it is
        around = start.parent.type if start.parent is not None else ""
        if around == "type" or (around == "class_definition" and start.type == "argument_list"):
            self._spans.append((start.end_byte, "type" if around == "type" else "base"))

    def enter(self, node: Any, kind: str) -> str:
        spans = self._spans
        if not spans and kind != "type":
            return ""
        while spans and node.start_byte >= spans[-1][0]:
            spans.pop()
        if kind == "type":
            spans.append((node.end_byte, "type"))
        elif spans and spans[-1][1]:
            if kind == "subscript" and spans[-1][1] == "base":  # ``Base`` and not ``T`` of ``class Cart(Base[T])``
                spans += [(node.end_byte, ""), (node.child_by_field_name("value").end_byte, "base")]
            elif kind not in _IN_TYPES and kind not in _VALUE_NODES and kind != "argument_list":  # that of the bases: any other is a call's
                spans.append((node.end_byte, ""))
        return spans[-1][1] if spans else ""


def _is_read(node: Any, stands_in: str) -> bool | None:
    """Whether the name, ``a.b`` or text that *node* is gets read where it stands; False where it is set (``lib.LIMIT = 9``). None where
    another link says it already, what a call calls, a written type, an import, and where the name is bound. *stands_in*: ``_Stands``."""
    parent = node.parent
    binds = _BINDS.get(parent.type, "")
    if binds is None or (binds and parent.child_by_field_name(binds) == node):
        return False if node.type == "attribute" else None
    if parent.type in ("call", "list_splat"):  # after a star at the front of a list the parser takes ``*go`` for what is called
        call, called = (parent, node) if parent.type == "call" else (parent.parent, parent)
        if call.type == "call" and call.child_by_field_name("function") == called:
            return None
    if parent.type == "type" and set_on_a_type(node) is not None:
        return False
    return None if stands_in == "type" else True


def _is_set_alone(node: Any) -> bool:
    """Whether the bare name is set by a statement or by ``:=``: not a parameter, not a name of its own scope in a comprehension."""
    if node.type != "identifier":
        return False
    child, parent = node, node.parent
    while parent.type in _TARGET_GROUPS:
        child, parent = parent, parent.parent
    by = _STORE_FIELDS.get(parent.type) or ("name" if parent.type == "named_expression" else None)
    around = parent if parent.type == "named_expression" else None
    while around is not None and around.type not in ("block", "module"):
        if around.type == "lambda":  # ``:=`` in a lambda is the lambda's own
            return False
        around = around.parent
    return parent.type == "delete_statement" or (by is not None and parent.child_by_field_name(by) == child and bool(use_of(node).value))


def _path_in(string: Any) -> str | None:
    """The name that a string is, whole, or the path, in one of the two forms that ``pkgutil.resolve_name`` reads: ``"shop.cart.total"``,
    or ``"shop.cart:total"`` with a colon after the module. With the colon, a call may stand behind it: ``"shop.web:create_app('prod')"``, as
    WSGI servers write a factory (Gunicorn's settings, ``wsgi_app``)."""
    parts = string.named_children
    if len(parts) != 3 or parts[1].type != "string_content":
        return None
    text = name_text(parts[1])
    path, _, call = text.partition("(")
    if ":" in path and call.endswith(")"):
        text = path
    parts = text.replace(":", ".", 1).split(".")
    return text if all(part.isidentifier() for part in parts) else None


def _told(string: Any) -> str | None:
    """``shop`` for a string that is an argument of a call of a method of it: ``shop.call_method("_render", context)``."""
    holder = string.parent if string.parent.type != "keyword_argument" else string.parent.parent
    call = holder.parent if holder is not None and holder.type == "argument_list" else None
    function = call.child_by_field_name("function") if call is not None and call.type == "call" else None
    owner = function.child_by_field_name("object") if function is not None and function.type == "attribute" else None
    return name_text(owner) if owner is not None and owner.type == "identifier" else None


_SCOPE_NODES = frozenset({"function_definition", "class_definition", "lambda"})


def _decorated_def(node: Any) -> tuple[Any | None, tuple[str, str] | None]:
    """(name node, hint) of a decorated ``def``: the name holds what the outermost decorator returns (decorators apply
    from the bottom up). (None, None) for a decorated class, which stays the class."""
    fn = node.child_by_field_name("definition")
    if fn is None or fn.type != "function_definition":
        return None, None
    layers = (_decorator_result_hint(_unparenthesized(c.named_children[0])) for c in node.children if c.type == "decorator" and c.named_children)
    known = list(_until_unknown(layers))
    return fn.child_by_field_name("name"), ("decorated", _LAYER.join(map(_pack, known))) if known else None


def _until_unknown(hints: Iterable[tuple[str, str] | None]) -> Iterator[tuple[str, str]]:
    for hint in hints:
        if hint is None:
            return
        yield hint


def _decorator_result_hint(expr: Any | None) -> tuple[str, str] | None:
    """The hint of what decorator ``expr`` makes of a def: ``d(...)`` -> ``applied`` (``d(...)(f)``), with the names it is given
    (``cls=Group``, ``1=Group``); a name ``d`` or ``m.d`` -> the hint of ``d(f)``; anything else -> None."""
    if expr is None:
        return None
    if expr.type == "call":
        inner = _chain_value_hint(expr)
        return ("applied", _GIVEN.join([_pack(inner), *_names_given(expr)])) if inner is not None else None
    name = name_text(expr)
    if expr.type == "identifier":
        return ("constructor", name)
    obj = expr.child_by_field_name("object") if expr.type == "attribute" else None
    return ("call_attr", name) if obj is not None and obj.type == "identifier" else None


def _names_given(call: Any) -> Iterator[str]:
    """The arguments of a call: a name that is given as ``cls=Group``, by its place as ``1=Group``; ``cls=`` for anything else, and
    ``*`` for some that nobody can count."""
    for place, argument in enumerate(call.child_by_field_name("arguments").named_children):
        if argument.type in ("list_splat", "dictionary_splat"):
            yield "*"
            continue
        by_name = argument.type == "keyword_argument"
        value = _unparenthesized(argument.child_by_field_name("value") if by_name else argument)
        name = name_text(value) if value is not None and value.type in ("identifier", "attribute") else ""
        yield f"{name_text(argument.child_by_field_name('name')) if by_name else place}={name}"


def _value_alternatives(value: Any | None, kept: bool | None = None) -> list[tuple[Any, bool]]:
    """The values an expression may be, ``None`` aside: each branch of ``a if c else b``, ``b`` of ``(x := b)``, ``a`` of ``a or b``
    where it is truthy, else ``b``, ``a`` of ``a and b`` where it is falsy, else ``b``; the expression itself otherwise. Each
    with whether it is that only when it is falsy. ``kept``: of these the truthy ones, or the falsy ones, alone."""
    value = _unparenthesized(value)
    if value is None or value.type == "none":
        return []
    if value.type == "conditional_expression":
        return [v for branch in (value.named_children[0], value.named_children[-1]) for v in _value_alternatives(branch, kept)]
    if value.type == "boolean_operator":
        settles = value.child_by_field_name("operator").type == "or"  # the left side is the value when it is truthy, for ``and`` falsy
        left = [] if kept is (not settles) else _value_alternatives(value.child_by_field_name("left"), settles)
        return [*left, *_value_alternatives(value.child_by_field_name("right"), kept)]
    if value.type == "named_expression":
        return _value_alternatives(value.child_by_field_name("value"), kept)
    return [(value, kept is False)]


def _alternative_hints(value: Any | None, hint_of: Callable[[Any], tuple[str, str] | None]) -> list[tuple[str, str] | None]:
    """The hint of each value that an expression may be (``_value_alternatives``), ``falsy`` for one that it is only when falsy."""
    return [_as_falsy(hint_of(each), falsy) for each, falsy in _value_alternatives(value)]


def _as_falsy(hint: tuple[str, str] | None, falsy: bool) -> tuple[str, str] | None:
    return ("falsy", _pack(hint)) if falsy and hint is not None else hint


#: The builtin type of a value that is written out.
_WRITTEN_OUT = {
    "true": "bool", "false": "bool", "not_operator": "bool", "integer": "int", "float": "float", "string": "str", "concatenated_string": "str",
    "list": "list", "dictionary": "dict", "tuple": "tuple", "expression_list": "tuple", "set": "set",
    "list_comprehension": "list", "dictionary_comprehension": "dict", "set_comprehension": "set", "generator_expression": "Generator",
}
_BUILT_IN = frozenset({"builtin", "filled", "holding"})  # the hints of these values
_NOTHING = ("builtin", "None")  # what a place of a tuple holds where ``None`` is written
_FILLED_LATER = frozenset({"list", "set", "dict"})  # made empty, they say nothing of what is put into them
#: The steps that take out of a container what its numbers stand for (``_type_holding``); of a tuple it is ``item`` by its place.
_TAKEN_BY = {"list": [("elem", "")], "set": [("elem", "")], "Generator": [("elem", "")], "dict": [("elem", ""), ("item_of", "|")]}


def _written_out(value: SyntaxNode) -> tuple[str, str]:
    """The hint of a value of a builtin type: ``builtin``; for a container that has elements ``holding``, with what they are
    (``_holding``), or ``filled`` where nothing is known of them."""
    kind, elements = _WRITTEN_OUT[value.type], [c for c in value.named_children if c.type != "comment"]
    if value.type in _COMPREHENSIONS:
        body = elements[0]
        held = [_in_comprehension(value, part) for part in (body.named_children if body.type == "pair" else [body])]
        return _holding(_type_holding(kind, len(held)), held)
    if value.type not in ("list", "dictionary", "tuple", "expression_list", "set") or not elements:
        return "builtin", kind
    if value.type == "dictionary":
        pairs = [c.named_children for c in elements if c.type == "pair"]
        unknown = [None] * (len(pairs) < len(elements))  # ``**more``
        held = [_one_of([*unknown, *(hint for pair in pairs for hint in _alternative_hints(pair[i], _value_hint))]) for i in (0, -1)]
    else:
        each = [_elements_hints(c) for c in elements]
        fixed = kind == "tuple" and all(c.type != "list_splat" for c in elements)
        held = [_one_of(hints) if hints else _NOTHING for hints in each] if fixed else [_one_of(itertools.chain(*each))]
    if all(hint is None or all(part[0] in ("builtin", "filled", "unknown") for part in _parts(hint)) for hint in held):
        return "filled", kind  # a table of texts and numbers
    return _holding(_type_holding(kind, len(held)), held)


def _elements_hints(element: SyntaxNode) -> list[tuple[str, str] | None]:
    """What one element of a written list puts into it: of ``*more`` any element of that."""
    return [_element_hint(element.named_children[0])] if element.type == "list_splat" else _alternative_hints(element, _value_hint)


def _type_holding(kind: str, number: int) -> str:
    """The type of a container, a number for each type of what is in it: ``list[0]``, ``dict[0, 1]``, ``tuple[0, 1, 2]``."""
    return f"{kind}[{', '.join(map(str, range(number)))}]"


def _holding(type_text: str, held: Iterable[tuple[str, str] | None]) -> tuple[str, str]:
    """``holding`` ``<type>|<hints>``: a container that the code writes out or fills; a number in the type stands for the hint at that
    place."""
    return "holding", f"{type_text}|{_joined(hint or _UNTYPED for hint in held)[1]}"


def _held(holding: str) -> tuple[str, list[tuple[str, str]]]:
    """The type of a ``holding`` and the hints that its numbers stand for."""
    type_text, _, packed = holding.partition("|")
    return type_text, _options(("one_of", packed))


def _parts(hint: tuple[str, str]) -> list[tuple[str, str]]:
    return _options(hint) if hint[0] == "one_of" else [hint]


def _built_in(hint: tuple[str, str]) -> str:
    """The builtin type of a ``_BUILT_IN`` hint."""
    return hint[1].partition("[")[0]


def _in_comprehension(comp: SyntaxNode, value: SyntaxNode) -> tuple[str, str] | None:
    """What ``value`` of a comprehension is, for outside: its ``for`` variables replaced by what they are, and of the class that an
    ``if`` of it says."""
    loops: dict[str, tuple[str, str] | None] = {}
    for clause in comp.named_children:
        if clause.type == "for_in_clause":
            loops |= {name_text(node): _free_of(hint, loops) for node, hint in _loop_bindings(clause)}

    return _one_of(_free_of(hint, loops) for hint in _put_in(value))


def _put_in(value: SyntaxNode) -> list[tuple[str, str] | None]:
    """The hint of each value that may be put into a container there; under a guard (``if isinstance(x, C)``) what that says."""

    def hint_of(node: SyntaxNode) -> tuple[str, str] | None:
        guard, _ = _receiver_check(node, node)
        if guard is None or guard[0] != "not_instance":
            return guard or _value_hint(node)
        return _all_but_these(guard, _receiver_expr_hint(node))

    return _alternative_hints(value, hint_of)


#: What a method of a list, a set or a dict puts into it: which of its arguments, and whether that is one element or holds them.
_PUTS = {
    "append": ((-1, False),), "add": ((-1, False),), "insert": ((-1, False),), "extend": ((-1, True),), "setdefault": ((0, False), (1, False)),
    "update": ((-1, True),),
}
#: ``xs.append(value)``: one statement in thirty, and the search leaves out the others.
_PUT_STATEMENT = (
    " ((expression_statement (call function: (attribute object: (identifier) attribute: (identifier) @method))) @n (#any-of? @method "
    + " ".join(f'"{name}"' for name in _PUTS)
    + "))"
)
_Put = list[list[tuple[str, str] | None]]  # the hints of an element, or of a key and of a value


def _call_puts(statement: SyntaxNode) -> tuple[SyntaxNode, _Put] | None:
    """``xs.append(value)`` as a statement: the name, and what it puts in."""
    call = statement.named_children[0] if statement.named_children else None
    if call is None or call.type != "call":
        return None
    method, arguments = call.child_by_field_name("function"), call.child_by_field_name("arguments")
    if method is None or method.type != "attribute" or arguments is None:
        return None
    name, puts = method.child_by_field_name("object"), _PUTS.get(name_text(method.child_by_field_name("attribute")))
    if name is None or name.type != "identifier" or puts is None:
        return None
    given = [a for a in arguments.named_children if a.type != "comment"]
    if len(given) < len(puts) or any(a.type in _NOT_POSITIONAL for a in given):
        return name, [[None]]
    return name, [[_element_hint(given[i])] if holds else _put_in(given[i]) for i, holds in puts]


def _with_put_in(hint: tuple[str, str] | None, puts: list[_Put], *, made_empty: bool) -> tuple[str, str] | None:
    """A list, a set or a dict that the code makes, with what is put into it later; any other value as it is. ``made_empty``: where it
    is ``list()``, nothing is handed to that."""
    if hint is not None and hint[0] == "constructor" and hint[1] in ("list", "set", "dict"):
        hint = ("builtin" if made_empty else "filled", hint[1])
    kind = _built_in(hint) if hint is not None and hint[0] in _BUILT_IN else None
    if hint is None or kind not in _FILLED_LATER:
        return hint
    number = 2 if kind == "dict" else 1
    known: list[list[tuple[str, str] | None]] = [[] if hint[0] == "builtin" else [None] for _ in range(number)]
    if hint[0] == "holding":
        known = [[part] for part in _held(hint[1])[1]]
    for put in puts:  # ``xs[0] = value`` of a list says no more of the key, and of a dict only that says anything
        for i in range(number):
            known[i] += put[i - number] if len(put) >= number else [None]
    return _holding(_type_holding(kind, number), map(_one_of, known))


def _free_of(hint: tuple[str, str] | None, loops: Mapping[str, tuple[str, str] | None]) -> tuple[str, str] | None:
    """The hint without the names in ``loops``: each replaced by what it is. None where that is unknown."""
    if hint is None:
        return None
    how, text = hint
    if how in ("alias", "name"):
        return loops.get(text, hint)
    if how in ("constructor", "call_attr", "classref"):
        head, _, attr = text.partition(".")
        if head not in loops:
            return hint
        base = loops[head]
        return ("returns_of", f"{attr}|{_pack(base)}") if how == "call_attr" and base is not None and "." not in attr else None
    return _with_inner(hint, lambda inner: _free_of(inner, loops))


def _with_inner(hint: tuple[str, str], change: Callable[[tuple[str, str]], tuple[str, str] | None]) -> tuple[str, str] | None:
    """The hint with each one that it is made of changed; None where a step is left without what it is taken on."""
    how, text = hint
    if how == "one_of":
        return _one_of(map(change, _options(hint)))
    if how == "holding":
        type_text, held = _held(text)
        return _holding(type_text, map(change, held))
    if how not in ("elem", "item", "falsy", "lambda", "not_instance", "attr_of", "item_of", "returns_of") and how not in _STEPLESS:
        return hint
    step, bar, packed = ("", "", text) if how in _STEPLESS or how in ("elem", "falsy", "lambda") else text.partition("|")
    inner = change(_unpack(packed))
    return (how, f"{step}{bar}{_pack(inner)}") if inner is not None else None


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
    names = [p.text.decode("utf-8", errors="replace") for p in params.named_children if p.type == "identifier"] if params is not None else []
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
        node_type != "expression_statement" and node_type.endswith(("_statement", "_clause", "_definition")))


def _place_of_each(items: Sequence[SyntaxNode]) -> list[int | None]:
    """The place of each target in what is unpacked: None behind a star, which takes any number (``*_, x = t``)."""
    stars = [n for n, item in enumerate(items) if item.type == "list_splat_pattern"]
    return [n if not stars or n < stars[0] else None for n in range(len(items))]


def _unpacked_bindings(target: Any, value: Any | None) -> list[tuple[Any, tuple[str, str] | None]]:
    """Each name ``a, b = value`` binds, with its hint: item i of the ``tuple[...]`` a call returns (``call_item``)
    or a name, ``self.<attr>`` or chain is declared (``item``). A name nested deeper in the target is unknown."""
    value = _unparenthesized(value)
    out: list[tuple[Any, tuple[str, str] | None]] = []
    if value is not None and value.type in ("expression_list", "tuple"):  # ``a, b = f(), 1``: each its own
        values = [c for c in value.named_children if c.type != "comment"]
        if len(values) == len(target.named_children) and all(c.type not in ("list_splat", "list_splat_pattern") for c in (*values, *target.named_children)):
            for item, each in zip(target.named_children, values, strict=True):
                out.extend([(item, hint) for hint in _alternative_hints(each, _value_hint)] if item.type == "identifier" else _unknown_names(item))
            return out
    called = _declared_call_hint(value) if value is not None else None
    source = None if called is not None or value is None else _iterable_hint(value)
    for i, item in zip(_place_of_each(target.named_children), target.named_children, strict=True):
        if item.type != "identifier" or i is None:
            out.extend(_unknown_names(item))
        elif called is not None:
            out.append((item, ("call_item", f"{i}|{called[0]}|{called[1]}")))
        else:
            out.append((item, _simplest(("item", f"{i}|{_pack(source)}")) if source is not None else None))
    return out


def _loop_bindings(loop: Any) -> list[tuple[Any, tuple[str, str] | None]]:
    """Each name a ``for`` target binds (a statement's or a comprehension clause's) with its hint, None if unknown:
    ``for x in it`` -> an element of ``it``; ``for a, b in it`` -> ``_unpacked_hints``. A name nested deeper in the
    target is unknown."""
    left, right = loop.child_by_field_name("left"), loop.child_by_field_name("right")
    if left is not None and left.type == "identifier":
        return [(left, _element_hint(right))]
    items = left.named_children if left is not None and left.type in ("pattern_list", "tuple_pattern") else []
    out: list[tuple[Any, tuple[str, str] | None]] = []
    for place, item, hint in zip(_place_of_each(items), items, _unpacked_hints(right, len(items))):
        out.extend([(item, hint if place is not None else None)] if item.type == "identifier" else _unknown_names(item))
    return out if items else _unknown_names(left)


def _unpacked_hints(it: Any | None, n: int) -> list[tuple[str, str] | None]:
    """The hint of each of a ``for`` target's n names: ``enumerate(xs)`` -> (the index: unknown, an element of xs);
    ``zip(a, b)`` -> (an element of a, of b); any other iterable -> item i of an element of it, as ``a, b = t``
    unpacks t (``for k, v in d.items()``, ``for a, b in pairs``)."""
    name, args = _bare_call(it)
    if name == b"enumerate":
        return [None, _element_hint(args[0])] if n == 2 and args else [None] * n
    if name == b"zip":
        return [_element_hint(a) for a in args] if len(args) == n else [None] * n
    elem = _element_hint(it)
    return [("item", f"{i}|{_pack(elem)}") if elem is not None else None for i in range(n)]


def _bare_call(node: Any | None) -> tuple[bytes | None, list[Any]]:
    """(name, positional arguments) of a call to a bare name with an argument list (``zip(a, b)``); else (None, [])."""
    if node is None or node.type != "call":
        return None, []
    fn, arguments = node.child_by_field_name("function"), node.child_by_field_name("arguments")
    if fn is None or fn.type != "identifier" or arguments is None or arguments.type != "argument_list":
        return None, []
    return fn.text, [a for a in arguments.named_children if a.type not in _NOT_POSITIONAL]


_NOT_POSITIONAL = frozenset({"keyword_argument", "list_splat", "dictionary_splat", "comment"})


def _element_hint(it: Any | None) -> tuple[str, str] | None:
    """An element of ``it``: a name, ``self.<attr>`` or a chain (``f(...)``, ``a.f(...)``, ``a.items``)."""
    inner = _iterable_hint(it) if it is not None else None
    return _simplest(("elem", _pack(inner))) if inner is not None else None


def _unknown_names(target: Any | None) -> list[tuple[Any, tuple[str, str] | None]]:
    """Every name ``target`` binds (``x``, ``k, v``, ``(a, (b, c))``), each with no known type."""
    if target is None:
        return []
    if target.type == "identifier":
        return [(target, None)]
    return [n for c in target.named_children for n in _unknown_names(c)] if target.type in _TARGET_GROUPS else []


def _iterable_hint(it: Any) -> tuple[str, str] | None:
    """What a ``for`` iterates, as a hint: a name, ``self.<attr>``, or a chain; of ``a or b`` either."""
    if it.type in ("parenthesized_expression", "conditional_expression", "boolean_operator", "named_expression"):
        return _one_of(_iterable_hint(value) for value, falsy in _value_alternatives(it) if not falsy)  # a falsy one has no elements
    if it.type == "identifier":
        return ("name", it.text.decode("utf-8", errors="replace"))
    obj = it.child_by_field_name("object") if it.type == "attribute" else None
    if obj is not None and obj.type == "identifier" and obj.text in (b"self", b"cls"):
        return ("self_attr", (it.child_by_field_name("attribute") or it).text.decode("utf-8", errors="replace"))
    return _chain_value_hint(it)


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


def _bound_inside(comp: Any) -> frozenset[str]:
    """The names a comprehension's ``for`` clauses or a lambda's parameters bind."""
    if comp.type == "lambda":
        return frozenset(_param_names(comp.child_by_field_name("parameters")))
    return frozenset(name_text(n) for c in comp.named_children if c.type == "for_in_clause" for n, _ in _loop_bindings(c))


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


def _lambda_scope(
    lam: Any, scope: dict[str, tuple[str, str]], names: frozenset[str]
) -> tuple[dict[str, tuple[str, str]], frozenset[str]]:
    """The hints and local names inside a lambda: the enclosing ones, with its parameters bound (untyped)."""
    bound = set(_param_names(lam.child_by_field_name("parameters")))
    return {k: v for k, v in scope.items() if k not in bound}, names | bound


#: ``*args: T`` is a tuple of T, ``**kwargs: T`` a dict of it (the typing specification, "Annotating *args and **kwargs").
_STARRED = {"list_splat_pattern": "tuple[{}, ...]", "dictionary_splat_pattern": "dict[str, {}]"}


def _param_names(params: Any | None) -> Iterator[str]:
    """The names a parameter list binds: plain, defaulted, typed, ``*args`` and ``**kwargs``."""
    for p in params.named_children if params is not None else ():
        ident = p if p.type == "identifier" else p.child_by_field_name("name")
        if ident is None:
            star = next((c for c in p.named_children if c.type.endswith("splat_pattern")), p)  # ``*args: int``: a level down
            ident = next((c for c in star.named_children if c.type == "identifier"), None)
        if ident is not None and ident.type == "identifier":
            yield ident.text.decode("utf-8", errors="replace")


def _named_defaults(func_node: Any, around: frozenset[str], found: list[Any]) -> dict[str, str]:
    """The parameters without a type whose default is a name of the file (``def run(kit=kit)``, ``kit=shop.kit``) and that the body does not
    set. ``around``: the names of the functions around, which are none of the file's."""
    params = func_node.child_by_field_name("parameters")
    named: dict[str, str] = {}
    for p in params.named_children if params is not None else ():
        name, value = p.child_by_field_name("name"), p.child_by_field_name("value")
        if p.type == "default_parameter" and name is not None and name.type == "identifier" and value is not None:
            text = name_text(value)
            if value.type in ("identifier", "attribute") and all(map(str.isidentifier, text.split("."))) and text.split(".")[0] not in around:
                named[name_text(name)] = text
    return {k: v for k, v in named.items() if k not in _body_bindings(func_node.child_by_field_name("body"), found)[0]} if named else {}


_COMPREHENSIONS = frozenset({"list_comprehension", "set_comprehension", "dictionary_comprehension", "generator_expression"})
_INNER_SCOPES = _COMPREHENSIONS | {"lambda"}  # scopes inside a function whose names hide the function's
_TARGET_GROUPS = frozenset({
    "pattern_list", "tuple_pattern", "list_pattern", "list_splat_pattern",
    "parenthesized_expression", "as_pattern_target", "expression_list",
})


_SEP, _SUB = "\x1f", "\x1e"  # pack several hints / a nested hint into one hint text
_LAYER, _GIVEN = "\x1d", "\x1c"  # between the decorators of a def, and before each name that one is given
_ESC = "\x1b"  # stands before a ``_SEP`` that belongs to one of several packed hints


def _pack(hint: tuple[str, str]) -> str:
    return f"{hint[0]}{_SUB}{hint[1]}"


def _unpack(text: str) -> tuple[str, str]:
    how, _, rest = text.partition(_SUB)
    return how, rest


# Hints for a receiver expression (``_receiver_expr_hint``), resolved by ``_ClassResolver._chain_class``
_CHAIN_HOWS = frozenset({"name", "attr_of", "item_of", "slice_of", "returns_of", "await_of", "called"})
_STEPLESS = frozenset({"slice_of", "await_of", "called"})  # chain steps with no attribute or method name


def _receiver_expr_hint(node: Any | None, depth: int = 0) -> tuple[str, str] | None:
    """A hint for a receiver expression made of steps on a name or a call: ``a.b``, ``a[k]``, ``a.f(...)``, up to
    4 deep.

    ``("name", a)`` is typed later from the caller's scope (``self``/``cls``: the enclosing class); ``T(...)`` and
    ``a.f(...)`` keep their call hints (``constructor`` / ``call_attr``). Each further step wraps the hint before it:
    ``attr_of`` ``b|<base>``, ``item_of`` ``key|<base>``, ``slice_of`` ``<base>``, ``returns_of`` ``f|<base>``,
    ``await_of`` ``<base>`` (``await a.f()``), ``called`` ``<base>`` (``make()()``). ``(a or b).f()``: ``one_of`` them.
    ``(yield a).f()``: ``_sent_hint``. Anything else -> None.
    """
    if node is None or depth > 4:
        return None
    if node.type == "identifier":
        return ("name", node.text.decode("utf-8", errors="replace"))
    if node.type == "parenthesized_expression":
        return _one_of(_alternative_hints(
            node, lambda value: _written_out(value) if value.type in _WRITTEN_OUT else _receiver_expr_hint(value, depth)))
    if node.type == "subscript":
        return _subscript_hint(node, depth)
    if node.type == "await":
        base = _receiver_expr_hint(node.named_children[0], depth + 1) if node.named_children else None
        return ("await_of", _pack(base)) if base is not None else None
    if node.type == "yield":
        return _sent_hint(node)
    return _attribute_step_hint(node, depth)


#: Functions that give a task or future of the awaitable that is their first argument, and the one that awaits all its arguments and
#: gives the list of their results in order (the documentation of ``asyncio``, "Coroutines and Tasks").
_HAND_ON = frozenset({"asyncio.create_task", "asyncio.ensure_future", "asyncio.shield", "asyncio.wait_for"})
_GATHER = "asyncio.gather"
_MAY_HAND_ON = frozenset(name.rpartition(".")[2] for name in (*_HAND_ON, _GATHER))


def _handed_hint(call: SyntaxNode, plain: tuple[str, str], depth: int) -> tuple[str, str] | None:
    """``handed``: a call that may be one of ``_HAND_ON`` or ``_GATHER``, which the imports of the file say later: the hint of any other
    call (``plain``), then the hints of its arguments, ``each`` of the element for ``*[f(x) for x in xs]``. None for every other call."""
    around = call.parent
    while around is not None and around.type == "parenthesized_expression":
        around = around.parent
    is_awaited = around is not None and around.type == "await"
    arguments = call.child_by_field_name("arguments")
    if arguments is None or not (is_awaited or plain[1].rpartition(".")[2] in _MAY_HAND_ON):
        return None
    given: list[tuple[str, str] | None] = []
    for argument in arguments.named_children:
        if argument.type == "list_splat":
            spread = _unparenthesized(argument.named_children[0]) if argument.named_children else None
            made = spread.child_by_field_name("body") if spread is not None and spread.type in ("list_comprehension", "generator_expression") else None
            hint = _with_loop_names(spread, _receiver_expr_hint(made, depth + 1)) if spread is not None and made is not None else None
            given.append(("each", _pack(hint or _UNTYPED)))
        elif argument.type not in ("keyword_argument", "dictionary_splat", "comment"):
            given.append(_receiver_expr_hint(argument, depth + 1))
    if not any(given):
        return None
    return "handed", _joined([plain, *(hint or _UNTYPED for hint in given)])[1]


def _with_loop_names(comprehension: SyntaxNode, hint: tuple[str, str] | None) -> tuple[str, str] | None:
    """What a comprehension makes with the names that its ``for`` clauses bind typed: ``c.one()`` in ``[c.one() for c in clients]`` starts
    from an element of ``clients``. None where it is made by such a name itself, or nobody can type the name."""
    for clause in reversed([c for c in comprehension.named_children if c.type == "for_in_clause"]):
        for node, element in _loop_bindings(clause):
            name = name_text(node)
            if hint is not None and _named_first(hint) == name:
                chain = _rebinding(name, hint) if element is not None else None
                hint = _bind_chain_names(chain, lambda _, element=element: element) if chain is not None else None
    return hint


def _handed(hint: tuple[str, str], change: Callable[[tuple[str, str]], tuple[str, str] | None]) -> tuple[str, str]:
    """A ``handed`` hint with each hint in it changed, an unknown one where that gives none."""
    def changed(part: tuple[str, str]) -> tuple[str, str]:
        if part == _UNTYPED:
            return part
        return ("each", _pack(changed(_unpack(part[1])))) if part[0] == "each" else change(part) or _UNTYPED

    return "handed", _joined(map(changed, _options(hint)))[1]


def _sent_hint(node: SyntaxNode) -> tuple[str, str] | None:
    """``yield a``: what is sent in, S of the ``Generator[Y, S, R]`` or ``AsyncGenerator[Y, S]`` that the def around it is declared
    to return (the documentation of ``typing``). None for ``yield from``."""
    around = node.parent
    while around is not None and around.type not in _SCOPE_NODES:
        around = around.parent
    ret = around.child_by_field_name("return_type") if around is not None and around.type == "function_definition" else None
    m = re.match(r"^(?:[\w.]*\.)?(?:Async)?Generator\[(.*)\]$", name_text(ret).strip().strip("'\""), re.DOTALL) if ret is not None else None
    args = _split_top_level(m[1]) if m is not None and not any(c.type == "from" for c in node.children) else []
    return ("sent", args[1]) if len(args) > 1 else None


def _sent_in_words(func: SyntaxNode, graph: KnowledgeGraph, place: Node, hint: tuple[str, str]) -> tuple[str, str]:
    """A type that ``_sent_hint`` took from the signature of ``func``, as that reads it: ``Item`` is ``Cart.Item`` in a method of ``Cart``."""
    return ("annotation", read_at(names_in_full(graph, hint[1], place), imported_in(func), _line_around(func))) if hint[0] == "sent" else hint


_SYNC_CONTEXT_METHODS = ("__enter__", "__exit__")
_ASYNC_CONTEXT_METHODS = ("__aenter__", "__aexit__")
_CONTEXT_MANAGER_HOOKS = frozenset((*_SYNC_CONTEXT_METHODS, *_ASYNC_CONTEXT_METHODS))
# Entering a context manager is no step of a chain: it does not count in its depth.
_ENTERS = frozenset({_SYNC_CONTEXT_METHODS[0], _ASYNC_CONTEXT_METHODS[0]})


def _entered_hint(item: SyntaxNode, value: SyntaxNode | None) -> tuple[str, str] | None:
    """``with value as x``: what ``value.__enter__()`` gives, in ``async with`` what ``value.__aenter__()`` does (Python
    reference, 8.5 "The with statement")."""
    base = _receiver_expr_hint(value)
    enter, _ = _context_manager_methods(item)
    return ("returns_of", f"{enter}|{_pack(base)}") if base is not None else None


def _context_manager_methods(item: SyntaxNode) -> tuple[str, str]:
    statement = item.parent
    while statement is not None and statement.type != "with_statement":
        statement = statement.parent
    if statement is not None and any(child.type == "async" for child in statement.children):
        return _ASYNC_CONTEXT_METHODS
    return _SYNC_CONTEXT_METHODS


def _context_manager_calls(
    item: SyntaxNode, source_node_id: str, file_path: str, enclosing_class_id: str | None,
) -> Iterator[RawCall]:
    """A with item invokes the type's context manager methods, even without an as binding."""
    value = item.child_by_field_name("value")
    if value is not None and value.type == "as_pattern":
        value = value.named_children[0]
    if value is None:
        return
    enter, exit_ = _context_manager_methods(item)
    line = value.start_point.row + 1
    for name, arguments in ((enter, 0), (exit_, 3)):
        raw = _narrowed_call(item, value, name, line, arguments, source_node_id, file_path, enclosing_class_id)
        if raw is None:
            raw = _typed_receiver_call(
                value, _chain_receiver(value), name, line, arguments, source_node_id, file_path, enclosing_class_id,
            )
        if raw is None and value.type in ("conditional_expression", "boolean_operator"):
            hint = _one_of(_alternative_hints(value, _receiver_expr_hint))
            if hint is not None:
                raw = _typed_receiver_call(
                    value, "<expr>", name, line, arguments, source_node_id, file_path, enclosing_class_id, hint,
                )
        if raw is not None:
            raw.value_at = (line, value.start_point.column)
            yield raw


def _subscript_hint(node: Any, depth: int) -> tuple[str, str] | None:
    """``a[k]`` -> ``item_of`` a; ``a[i:j]`` -> ``slice_of`` a (a container, typed only as a's own declared list)."""
    how = "slice_of" if any(c.type == "slice" for c in node.named_children) else "item_of"
    value = node.child_by_field_name("value")
    base = _written_out(value) if value is not None and value.type in _WRITTEN_OUT else _receiver_expr_hint(value, depth + 1)
    if base is None:
        return None
    if how == "slice_of":
        return how, _pack(base)
    keys = node.children_by_field_name("subscript")
    key = keys[0] if len(keys) == 1 else None
    # Hex keeps source text containing a pipe or an internal separator out of the hint syntax.
    literal = key.text.hex() if key is not None and key.text and key.type in _REGISTRY_KEYS else ""
    return how, f"{literal}|{_pack(base)}"


_REGISTRY_KEYS = frozenset({"string", "concatenated_string", "integer", "float", "unary_operator", "true", "false", "none", "tuple"})


def _attribute_step_hint(node: Any, depth: int) -> tuple[str, str] | None:
    """``a.b`` -> ``attr_of`` b on a; ``a.f(...)`` -> its call hint, else ``returns_of`` f on a; else None."""
    if node.type == "call" and (above := _above_hint(node)) is not None:
        return above
    if node.type == "call" and (call := _declared_call_hint(node)) is not None:  # ``T(...)``, ``a.f(...)``
        return _handed_hint(node, (call[0], call[1]), depth) or (call[0], call[1])
    step = node.child_by_field_name("function") if node.type == "call" else node
    if node.type == "call" and step is not None and step.type in ("call", "subscript", "parenthesized_expression"):
        value = _receiver_expr_hint(step, depth + 1)
        return ("called", _pack(value)) if value is not None else None
    if step is None or step.type != "attribute" or (attr := step.child_by_field_name("attribute")) is None:
        return None
    base = _receiver_expr_hint(step.child_by_field_name("object"), depth + 1)
    if base is None:
        return None
    how = "returns_of" if node.type == "call" else "attr_of"
    return (how, f"{attr.text.decode('utf-8', errors='replace')}|{_pack(base)}")


def _above_hint(call: SyntaxNode) -> tuple[str, str] | None:
    """``super().f(...)`` and ``Base.f(self, ...)`` with a base of the class around it: ``f`` of a class above, called on the method's own
    object (``above``: the name of the class around, and of the base where one is named). ``__new__`` is ``call_hint``'s."""
    called = call.child_by_field_name("function")
    obj = called.child_by_field_name("object") if called is not None and called.type == "attribute" else None
    name = name_text(called.child_by_field_name("attribute")) if called is not None and obj is not None else "__new__"
    if obj is None or name == "__new__":
        return None
    inner = obj.child_by_field_name("function") if obj.type == "call" else None
    by_super = inner is not None and inner.type == "identifier" and inner.text == b"super"
    given = call.child_by_field_name("arguments")
    on_self = given is not None and bool(given.named_children) and given.named_children[0].text == b"self"
    if not by_super and not (on_self and obj.type in ("identifier", "attribute")):
        return None
    names: list[str] = []
    bases: list[str] = []
    around = call.parent
    while around is not None:
        if around.type == "class_definition" and not names:
            written = around.child_by_field_name("superclasses")
            bases = [name_text(c.child_by_field_name("value") if c.type == "subscript" else c) for c in (written.named_children if written else ())]
        if around.type == "class_definition" or (around.type == "function_definition" and names):
            names.insert(0, name_text(around.child_by_field_name("name")))
        around = around.parent
    if not names or not (by_super or name_text(obj) in bases):
        return None
    return "returns_of", f"{name}|{_pack(('above', '.'.join(names) + ('' if by_super else f'|{name_text(obj)}')))}"


def _chain_parts(how: str, text: str) -> tuple[str, tuple[str, str]]:
    """(step name, base hint) of a chain hint (``_STEPLESS`` ones have no name)."""
    if how in _STEPLESS:
        return "", _unpack(text)
    step, _, packed = text.partition("|")
    return step, _unpack(packed)


def _chain_value_hint(value: Any | None) -> tuple[str, str] | None:
    """The hint of an assigned value: ``T(...)``, ``a.f(...)``, ``a.b``, ``a[k]``, ``a.b.f(...)``, ``await a.f()``
    (never a bare name: ``x = y`` is an alias), a value written out."""
    if value is not None and value.type in _WRITTEN_OUT:
        return _written_out(value)
    hint = _receiver_expr_hint(value) if value is not None and value.type in ("attribute", "subscript", "call", "await", "yield") else None
    return hint if hint is not None and hint[0] != "name" else None


def _bind_chain_names(hint: tuple[str, str], bind: Any) -> tuple[str, str] | None:
    """Replace the name at the head of a chain hint by ``bind(name)`` (None if unknown); ``self``/``cls`` stay."""
    how, text = hint
    if how == "name":
        return hint if text in ("self", "cls") else bind(text)
    if how == "one_of":
        parts = [_bind_chain_names(part, bind) for part in _options(hint)]
        return _one_of(None if part is not None and part[0] == "classref" else part for part in parts)
    if how == "falsy":
        return _as_falsy(_bind_chain_names(_unpack(text), bind), falsy=True)
    if how == "lambda":
        made = _bind_chain_names(_unpack(text), bind)
        return (how, _pack(made)) if made is not None else None
    if how == "handed":
        return _handed(hint, lambda part: _bind_chain_names(part, bind))
    if how not in _CHAIN_HOWS:
        return hint
    step, base = _chain_parts(how, text)
    bound = _bind_chain_names(base, bind)
    if bound is None:
        return None
    if bound[0] == "classref":  # a name of the module, so this is a longer one: ``shop.views``, and ``shop.views.View()`` calls it
        called = "call_attr" if "." in bound[1] else "constructor", bound[1]
        return {
            "attr_of": ("classref", f"{bound[1]}.{step}"),
            "returns_of": ("call_attr", f"{bound[1]}.{step}"),
            "called": called,
            "item_of": ("item_of", f"{step}|{_pack(bound)}"),
        }.get(how)
    return (how, _pack(bound) if how in _STEPLESS else f"{step}|{_pack(bound)}")


def _lambda_hint(value: SyntaxNode) -> tuple[str, str] | None:
    """``lambda`` ``<hint>``: a function without a name, and what its call gives; None where that hangs on what it is called with."""
    parameters, body = value.child_by_field_name("parameters"), value.child_by_field_name("body")
    made = _one_of(_free_of(hint, dict.fromkeys(_param_names(parameters))) for hint in _alternative_hints(body, _value_hint))
    return ("lambda", _pack(made)) if made is not None and made[0] not in _BUILT_IN else None


def _value_hint(value: SyntaxNode | None) -> tuple[str, str] | None:
    """The hint of a value as an assignment gives it: ``x = y`` (``alias``), ``x = self.cart`` (``self_attr``), else
    ``_chain_value_hint``."""
    value = _unparenthesized(value)
    if value is None:
        return None
    if value.type == "identifier":
        return ("alias", name_text(value))
    if value.type == "lambda":
        return _lambda_hint(value)
    obj = value.child_by_field_name("object") if value.type == "attribute" else None
    if obj is not None and obj.type == "identifier" and obj.text == b"self":
        return ("self_attr", name_text(value.child_by_field_name("attribute")))
    return _chain_value_hint(value)


_OWN_TYPE = ("own", "")  # among the values of an attribute: it has a type of its own, or its class body gives it a class


def _assigned_hints(
    cls: SyntaxNode, module_hints: dict[str, tuple[str, str]], graph: KnowledgeGraph, cls_id: str, imported: Collection[str],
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
    assignment: SyntaxNode, in_body: dict[str, list[str]], module_hints: dict[str, tuple[str, str]],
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


#: Statements that may store into ``self.x``, and the field that holds the target.
_STORE_FIELDS = {"assignment": "left", "augmented_assignment": "left", "for_statement": "left", "as_pattern": "alias"}
#: Where an attribute stands that is set or deleted; of a group of targets (``a.x, b.y = pair``) each does.
_MAY_SET = frozenset(_STORE_FIELDS) | _TARGET_GROUPS | {
    "for_in_clause", "delete_statement", "expression_list", "as_pattern_target", "tuple", "list", "parenthesized_expression",
}


def _collect_self_assignments(
    func: SyntaxNode, module_hints: dict[str, tuple[str, str]], found: dict[str, set[tuple[str, str] | None]],
    place: tuple[KnowledgeGraph, Node], imported: Collection[str],
) -> None:
    params = func.child_by_field_name("parameters")
    own = next(_param_names(params), None) if params is not None else None
    body = func.child_by_field_name("body")
    if own is None or body is None:
        return
    stores = _stores(body)
    names = _names_for(own, stores)
    nested = [store for inner in _own_nodes(body, ("function_definition",), _HINT_FENCES) for store in _stores_within(inner, names)]
    names_at: Callable[[Any], Callable[[str], tuple[str, str] | None]] | None = None
    line = func.start_point[0] + 1
    for node, target, here in [*((*store, True) for store in stores), *((*store, False) for store in nested)]:
        if "." not in name_text(target):
            continue
        plain = here and node.type == "assignment" and target.type == "attribute"
        for attr in [target] if plain else _attributes_in(target):
            obj, name = attr.child_by_field_name("object"), attr.child_by_field_name("attribute")
            if obj is None or name_text(obj) not in names or name is None:
                continue
            values = found.setdefault(name_text(name), set())
            if not plain or name_text(obj) != own:  # another name may stand for another object where the store is
                values.add(None)
                continue
            if node.child_by_field_name("type") is not None:
                values.add(_OWN_TYPE)
                continue
            names_at = names_at or _names_of_method(func, module_hints, place)
            bind = names_at(node)
            given = [_bound_hint(hint, bind) for hint in _alternative_hints(node.child_by_field_name("right"), _value_hint)]
            values.update(_hint_read_at(hint, imported, line) if hint is not None else None for hint in given)


def _stores(body: SyntaxNode) -> list[tuple[SyntaxNode, SyntaxNode]]:
    """(statement, target) of each store in a function's own scope."""
    found = _own_nodes(body, tuple(_STORE_FIELDS), _HINT_FENCES)
    return [(node, target) for node in found if (target := node.child_by_field_name(_STORE_FIELDS[node.type])) is not None]


def _names_for(own: str, stores: list[tuple[SyntaxNode, SyntaxNode]]) -> set[str]:
    """The names a method has for its own object: ``own``, and ``page`` after ``page = self``."""
    given = [(name_text(target), name_text(value)) for node, target in stores
             if node.type == "assignment" and target.type == "identifier" and (value := node.child_by_field_name("right")) is not None]
    names = {own}
    while more := {name for name, value in given if value in names} - names:
        names |= more
    return names


def _stores_within(func: SyntaxNode, names: set[str]) -> list[tuple[SyntaxNode, SyntaxNode]]:
    """The stores of a function nested in a method, in which ``names`` still are the method's own object."""
    params = func.child_by_field_name("parameters")
    seen = names - set(_param_names(params))
    body = func.child_by_field_name("body")
    if not seen or body is None:
        return []
    inner = [store for each in _own_nodes(body, ("function_definition",), _HINT_FENCES) for store in _stores_within(each, seen)]
    return [*(store for store in _stores(body) if any(f"{name}." in name_text(store[1]) for name in seen)), *inner]


def _attributes_in(target: SyntaxNode) -> list[SyntaxNode]:
    """The attributes that a target sets: not ``self.x`` in ``self.x[k] = v``, which stays the object that it is."""
    if target.type == "attribute":
        return [target]
    return [a for c in target.named_children for a in _attributes_in(c)] if target.type in _TARGET_GROUPS else []


def _names_of_method(
    func: SyntaxNode, module_hints: dict[str, tuple[str, str]], place: tuple[KnowledgeGraph, Node],
) -> Callable[[SyntaxNode], Callable[[str], tuple[str, str] | None]]:
    """What a name is at a node of a method: its hint, None for a local name without one, ``classref`` for one bound elsewhere."""
    local, imports = _collect_local_bindings(func)
    module_hints = _seen_inside(func, module_hints, imports)
    rebound: dict[str, _Rebound] = {}
    everywhere = _collect_receiver_hints(func, outer=module_hints, scope=place, rebound=rebound)

    def names_at(node: SyntaxNode) -> Callable[[str], tuple[str, str] | None]:
        scope = everywhere | _hints_at(rebound, node)
        busy: set[str] = set()

        def bind(name: str) -> tuple[str, str] | None:
            if name not in scope and name not in local:
                return (module_hints.get(name) if name not in imports else None) or ("classref", name)
            if name in busy:  # ``x = x.next()``
                return None
            busy.add(name)
            found = _bound_hint(scope.get(name), bind)
            busy.discard(name)
            return found

        return bind

    return names_at


def _bound_hint(hint: tuple[str, str] | None, bind: Callable[[str], tuple[str, str] | None]) -> tuple[str, str] | None:
    """A hint of a method's scope that needs no name of the method any more; None where one of them is unknown."""
    if hint is None or hint == _UNTYPED:
        return None
    if hint[0] in ("self_attr", "annotation", "classref", "local_class", "local_def", "builtin", "filled", "above"):
        return hint
    how, text = hint
    if how == "holding":
        return _with_inner(hint, lambda part: _bound_hint(part, bind))
    if how in ("alias", "name"):
        found = ("name", text) if text in ("self", "cls") else bind(text)
        return found if found is not None and found[0] != "classref" else None  # ``self.x = Cart`` holds the class, no object
    if how == "constructor":
        found = bind(text) if text != "cls" else None
        return hint if text == "cls" or (found is not None and found[0] == "classref") else None
    if how == "call_attr":
        head, _, attr = text.rpartition(".")
        found = ("classref", head) if head in ("self", "cls") else bind(head.partition(".")[0])
        if found is None or found[0] == "classref":
            return hint if found is not None else None
        return ("returns_of", f"{attr}|{_pack(found)}") if "." not in head else None
    if how == "one_of":
        parts = [_bound_hint(part, bind) for part in _options(hint)]
        return _one_of(parts)
    if how == "given":
        value, written = _options(hint)
        return _or_written(_bound_hint(value, bind), written)
    if how == "handed":
        return _handed(hint, lambda part: _bound_hint(part, bind))
    if how == "call_item":  # ``a, b = f()``: item i of what the call gives
        index, inner_how, inner_text = text.split("|", 2)
        call = _bound_hint((inner_how, inner_text), bind)
        return hint if call == (inner_how, inner_text) else ("item", f"{index}|{_pack(call)}") if call is not None else None
    if how == "decorated":
        layers = list(_until_unknown(_bound_hint(_unpack(layer), bind) for layer in text.split(_LAYER)))
        return (how, _LAYER.join(map(_pack, layers))) if layers else None
    if how == "applied":
        packed, *given = text.split(_GIVEN)
        inner = _bound_hint(_unpack(packed), bind)
        return (how, _GIVEN.join([_pack(inner), *(_bound_name(each, bind) for each in given)])) if inner is not None else None
    if how not in ("elem", "item", "falsy", "lambda", "not_instance") and how not in _CHAIN_HOWS:
        return None
    step, bar, packed = ("", "", text) if how in _STEPLESS or how in ("elem", "falsy", "lambda") else text.partition("|")
    inner = _bound_hint(_unpack(packed), bind)
    return (how, f"{step}{bar}{_pack(inner)}") if inner is not None else None


def _bound_name(given: str, bind: Callable[[str], tuple[str, str] | None]) -> str:
    """An argument of ``_names_given`` out of the method: a name that is the method's own becomes one that no name says."""
    name, is_name, value = given.partition("=")
    found = bind(value.partition(".")[0]) if value else None
    return f"{name}{is_name}{value if found is not None and found[0] == 'classref' else ''}"


def _as_chain(hint: tuple[str, str], scope: dict[str, tuple[str, str]] | None) -> tuple[str, str]:
    """A hint in its chain form when it has one: ``self_attr`` x is ``attr_of x|self``; ``call_attr a.f`` with a
    name ``a`` this scope types (no class object) is ``returns_of f|a``, so a method of a declared stdlib container
    types it too. Any other hint as it is."""
    how, text = hint
    if how == "self_attr":
        return ("attr_of", f"{text}|{_pack(('name', 'self'))}")
    head, _, attr = text.rpartition(".")
    if how == "call_attr" and scope and head in scope and scope[head][0] != "classref":
        return ("returns_of", f"{attr}|{_pack(('name', head))}")
    return hint


_TAKES = frozenset({"elem", "item", "item_of", "slice_of", "returns_of"})  # steps that can take something out of a container


def _taken(hint: tuple[str, str]) -> tuple[str, str] | None:
    """What a step takes out of a container that the code writes out or fills (``holding``), as a declared type has it: ``for x in
    xs``, ``xs[0]``, ``d.values()``. None for any other hint."""
    how, text = hint
    if how not in _TAKES:
        return None
    step, bar, packed = ("", "", text) if how in _STEPLESS or how == "elem" else text.partition("|")
    first = _unpack(packed)
    base = _taken(first) or first
    if base[0] == "one_of" and any(part[0] == "holding" for part in _options(base)):
        return _one_of(_simplest((how, f"{step}{bar}{_pack(part)}")) for part in _options(base))
    if base[0] != "holding":
        return None
    type_text, held = _held(base[1])
    if how in ("elem", "item_of") and type_text.startswith("tuple["):  # which of them is not said
        found = _one_of(part for part in held if part != _NOTHING)
        return _out_of_a_table(found) if found is not None else _UNTYPED
    found = {
        "elem": lambda: _element_type(type_text),
        "item": lambda: _tuple_item(type_text, int(step)),
        "item_of": lambda: _subscript_type(type_text),
        "slice_of": lambda: type_text if _slices_to_itself(type_text) else None,
        "returns_of": lambda: _container_method_type(type_text, step),
    }[how]()
    if found is None:
        return None
    if not found.isdigit():
        return "holding", f"{found}|{base[1].partition('|')[2]}"
    return held[int(found)] if how == "item" and base == first else _out_of_a_table(held[int(found)])  # ``a, b = Cart, Box`` is no table


def _out_of_a_table(hint: tuple[str, str]) -> tuple[str, str]:
    """A value that a step takes out of a list or a dict: a class or a def is marked as such, one in a pair that stands there, too."""
    if hint[0] in ("one_of", "holding"):
        return _with_inner(hint, _out_of_a_table) or hint
    return (hint[0], out_of_a_table(hint[1])) if hint[0] == "classref" else hint


def _simplest(hint: tuple[str, str]) -> tuple[str, str]:
    return _taken(hint) or hint


def _named_first(hint: tuple[str, str]) -> str | None:
    """The first name that a call or a chain is written with: ``shop`` of ``shop.views.View()``."""
    return hint[1].partition(".")[0] if hint[0] in ("constructor", "call_attr") else _chain_head(hint)


def _with_first(hint: tuple[str, str], name: str) -> tuple[str, str]:
    """A call or a chain with another first name: ``lib.kit.Cart()`` for ``kit.Cart()``."""
    how, text = hint
    if how in ("constructor", "call_attr"):
        whole = f"{name}{text[len(text.partition('.')[0]):]}"
        return "call_attr" if "." in whole else "constructor", whole
    if how == "name":
        first, *steps = name.split(".")
        chain = "name", first
        for step in steps:
            chain = "attr_of", f"{step}|{_pack(chain)}"
        return chain
    step, base = _chain_parts(how, text)
    return how, _pack(_with_first(base, name)) if how in _STEPLESS else f"{step}|{_pack(_with_first(base, name))}"


def _written(hint: tuple[str, str]) -> str | None:
    """The dotted name that a chain of names is, ``shop.views``; None with a call or a subscript in it."""
    how, text = hint
    if how == "name":
        return text
    if how != "attr_of":
        return None
    step, base = _chain_parts(how, text)
    before = _written(base)
    return f"{before}.{step}" if before is not None else None


def _chain_head(hint: tuple[str, str]) -> str | None:
    """The name a chain hint starts from (``cart`` in ``cart.first.total()``), or None."""
    while hint[0] in _CHAIN_HOWS and hint[0] != "name":
        hint = _chain_parts(*hint)[1]
    return hint[1] if hint[0] == "name" else None


_UNTYPED = ("unknown", "")  # among several values, one that nobody can type
#: Among ``_ClassResolver.beside``: a value that nobody can type, or one of several imports of a name, had a part in the answer. A type
#: checker cannot decide that either; between several types that are known it can.
_NOBODY_KNOWS = "?"
_PROTOCOL_CHECK = "protocol check"


def _one_of(hints: Iterable[tuple[str, str] | None]) -> tuple[str, str] | None:
    """What may be any of several values, unknown ones (None) among them; None when nothing is known of any."""
    parts = {part for hint in hints for part in (_options(hint) if hint is not None and hint[0] == "one_of" else [hint or _UNTYPED])}
    if parts <= {_UNTYPED}:
        return None
    return next(iter(parts)) if len(parts) == 1 else _joined(sorted(parts))


def _joined(parts: Iterable[tuple[str, str]]) -> tuple[str, str]:
    return "one_of", _SEP.join(_pack(part).replace(_ESC, _ESC + "0").replace(_SEP, _ESC + "1") for part in parts)


def _options(one_of: tuple[str, str]) -> list[tuple[str, str]]:
    return [_unpack(part.replace(_ESC + "1", _SEP).replace(_ESC + "0", _ESC)) for part in one_of[1].split(_SEP)]


def _assignments_hint(name: str, found: set[tuple[str, str] | None]) -> tuple[str, str] | None:
    """The hint of a name from every assignment to it: one hint, or several packed as ``one_of``, an unknown one among
    them. A rebinding ``x = x.f()`` that cannot be seeded is unknown."""
    known = {h for h in found if h is not None}
    return _one_of([*_seeded_rebindings(name, known), *(None for h in found if h is None)])


def _seeded_rebindings(name: str, hints: set[tuple[str, str]]) -> set[tuple[str, str] | None]:
    """``x = seed`` and ``x = x.f(...)``: each rebinding typed from the other assignments (its ``x`` := any of them),
    so the ``one_of`` check sees what every assignment holds; when they all agree on one class, x is that class after
    any of them. ``x = x`` (``x.f() if c else x``) adds no type and is left out. With no rebinding, or no other
    assignment, the hints stay as they are."""
    hints = hints - set(_itself(name))
    own = {_rebinding(name, h) for h in hints} - {None}
    rest = {h for h in hints if _rebinding(name, h) is None}
    if not own or not rest:
        return set(hints)
    head = _seed_head(rest)
    return set(rest) | {_bind_chain_names(h, lambda _: head) for h in own if h is not None}


def _seed_head(seeds: set[tuple[str, str]]) -> tuple[str, str]:
    """What ``x`` holds before ``x = x.f()``, as that chain's head: any of x's other assignments (``x = y``: y,
    typed where x is bound)."""
    heads = [("name", h[1]) if h[0] == "alias" else h for h in sorted(seeds)]
    return heads[0] if len(heads) == 1 else _joined(heads)


def _rebinding(name: str, hint: tuple[str, str]) -> tuple[str, str] | None:
    """``hint`` as a chain on ``name`` when it is a value computed from ``name`` itself (``x.f(...)``, which the
    collector records as ``call_attr`` ``x.f``; ``x.b``; ``x[k]``; ``await x.f()``, ``with x.f() as x``), else None."""
    how, text = hint
    if how == "call_attr" and text.count(".") == 1 and text.split(".", 1)[0] == name:
        return ("returns_of", f"{text.split('.', 1)[1]}|{_pack(('name', name))}")
    if how not in _CHAIN_HOWS or how == "name" or _chain_head(hint) == name:
        return hint if how in _CHAIN_HOWS and _chain_head(hint) == name else None
    step, base = _chain_parts(how, text)
    inner = _rebinding(name, base)
    return (how, _pack(inner) if how in _STEPLESS else f"{step}|{_pack(inner)}") if inner is not None else None


#: What _collect_receiver_hints reads, and where it stops: nested scopes and comprehensions.
_HINT_TYPES = (
    "expression_statement", "assignment", "for_statement", "decorated_definition", "augmented_assignment", "named_expression", "as_pattern",
)
_HINT_FENCES = _SCOPE_NODES | _COMPREHENSIONS


def _collect_receiver_hints(
    scope_node: Any, outer: dict[str, tuple[str, str]] | None = None, found: list[Any] | None = None,
    scope: tuple[KnowledgeGraph, Node] | None = None, rebound: dict[str, _Rebound] | None = None,
) -> dict[str, tuple[str, str]]:
    """Known types of local names in a function (or module) scope, as unresolved text.

    Returns name -> (how, text), how being ``annotation`` (``x: T`` parameter or
    assignment), ``constructor`` (``x = T(...)``) or
    ``call_attr`` (``x = A.b(...)``: a module-qualified constructor or a
    classmethod factory, decided at resolution). ``with v as x`` gives x what ``v.__enter__()`` returns. An unannotated name keeps a
    type only if every assignment to it agrees (``None`` assignments ignored):
    one hint, or several packed as ``one_of`` that must resolve to the same class.
    ``x = y`` takes y's hint (``outer``'s for a name this scope doesn't bind); a y
    bound nowhere is a class alias (``_Cart = Cart``). ``for x in it`` takes the
    element type of ``it`` (``elem``). A parameter with a written type that is assigned again may be of each; ``rebound`` takes what it is
    from place to place. ``scope`` is the graph and the function's node: an annotation's classes are
    then named as that place sees them (pipeline.class_scope).
    """
    declared: dict[str, tuple[str, str]] = {}
    seen: dict[str, set[tuple[str, str] | None]] = {}
    changed: set[str] = set()  # by ``+=``
    made_of: set[str] = set()  # not only by a call without arguments

    text = name_text

    def annotated(n: Any, *, inside: bool = True) -> tuple[str, str]:
        return in_words(text(n), inside=inside)

    def in_words(written: str, *, inside: bool) -> tuple[str, str]:
        found = written if scope is None else names_in_full(scope[0], written, scope[1], inside=inside)
        return "annotation", found if inside else read_at(found, imported, line)

    noted: list[tuple[str, tuple[str, str] | None, Any]] = []
    binding: Any = None  # the node that is read

    def note(name_node: Any | None, hint: tuple[str, str] | None) -> None:
        if name_node is not None and name_node.type == "identifier":
            noted.append((text(name_node), hint, binding))

    def unknown_targets(n: Any | None) -> None:
        if n is None:
            return
        if n.type == "identifier":
            note(n, None)
        elif n.type == "subscript":
            put_into(n.child_by_field_name("value"), [[None], [None]])
        elif n.type in _TARGET_GROUPS:
            for c in n.named_children:
                unknown_targets(c)

    def note_each(bindings: list[tuple[Any, tuple[str, str] | None]]) -> None:
        for name_node, hint in bindings:
            note(name_node, hint)

    filled: dict[str, list[_Put]] = {}

    def put_into(name_node: Any | None, put: _Put) -> None:
        if name_node is not None and name_node.type == "identifier":
            filled.setdefault(text(name_node), []).append(put)

    params = scope_node.child_by_field_name("parameters") if scope_node.type == "function_definition" else None
    param_names: set[str] = set()
    imported, line = (imported_in(scope_node), _line_around(scope_node)) if params is not None else (frozenset[str](), 0)
    if params is not None:
        for p in params.named_children:
            pname = p if p.type == "identifier" else p.child_by_field_name("name") or next(
                (c for c in p.named_children if c.type == "identifier"), None)
            if pname is not None and pname.type == "identifier":
                param_names.add(text(pname))
            if p.type in ("typed_parameter", "typed_default_parameter"):
                name = p.child_by_field_name("name")
                if name is None:
                    name = next((c for c in p.named_children if c.type == "identifier"), None)
                ann = p.child_by_field_name("type")
                if name is not None and name.type == "identifier" and ann is not None:
                    declared[text(name)] = annotated(ann, inside=False)
                star = next((c for c in p.named_children if c.type in _STARRED), None)
                if star is not None and ann is not None and star.named_children:
                    name = star.named_children[0]
                    param_names.add(text(name))
                    declared[text(name)] = "annotation", _STARRED[star.type].format(annotated(ann, inside=False)[1])

    body = scope_node.child_by_field_name("body") if scope_node.type == "function_definition" else scope_node
    written = {name for name in declared if name in param_names}
    for child in _own_nodes(body, _HINT_TYPES, _HINT_FENCES, found) if body is not None else ():
        binding = child
        t = child.type
        if t == "assignment":
            left = child.child_by_field_name("left")
            ann = child.child_by_field_name("type")
            right = _unparenthesized(child.child_by_field_name("right"))  # ``x = (a if c else b)``
            if left is not None and left.type == "identifier":
                if ann is not None and text(left) in written:  # ``x: Cart = Cart(x)`` for a parameter: from there on
                    note(left if right is not None else None, annotated(ann))
                elif ann is not None:
                    declared[text(left)] = annotated(ann)
                else:  # every value it may take (``a if c else b``, ``a or b``) must agree on a class
                    for hint in _alternative_hints(right, _value_hint):
                        note(left, hint)
                    if right is not None and (right.type != "call" or _count_call_args(right)):
                        made_of.add(text(left))
            elif left is not None and left.type in ("pattern_list", "tuple_pattern"):
                note_each(_unpacked_bindings(left, right))
            elif left is not None and left.type == "subscript" and right is not None and left.child_by_field_name("subscript").type != "slice":
                put_into(left.child_by_field_name("value"), [_put_in(left.child_by_field_name("subscript")), _put_in(right)])
            else:
                unknown_targets(left)
        elif t == "for_statement":
            note_each(_loop_bindings(child))
        elif t == "decorated_definition":
            note(*_decorated_def(child))
        elif t == "expression_statement":
            if (put := _call_puts(child)) is not None:
                put_into(*put)
        elif t == "augmented_assignment":
            left, more = child.child_by_field_name("left"), child.child_by_field_name("right")
            put_into(left, [[_element_hint(more)]])
            if left.type == "identifier":
                changed.add(text(left))
            else:
                unknown_targets(left)
        elif t == "named_expression":
            for hint in _alternative_hints(child.child_by_field_name("value"), _value_hint):
                note(child.child_by_field_name("name"), hint)
        elif t == "as_pattern":
            alias = child.child_by_field_name("alias")
            target = alias.named_children[0] if alias is not None and alias.named_children else None
            value = child.named_children[0] if child.named_children else None
            if child.parent is not None and child.parent.type == "with_item":
                note(target, _entered_hint(child.parent, value))
            elif (child.parent is not None and child.parent.type == "except_clause" and value is not None
                    and value.type in ("identifier", "attribute")):
                note(target, annotated(value))  # ``except E as e``
            else:
                unknown_targets(alias)
    hints = dict(declared)
    again = {name: declared[name] for name, hint, _ in noted if name in written and hint is not None}
    given: dict[str, dict[tuple[int, str], list[tuple[str, str] | None]]] = {}
    places: dict[str, tuple[str, Any]] = {}  # a name of ``again`` as another assignment reads it: ``y = x`` -> that x, and where
    of_function = param_names.union(name for name, *_ in noted)
    for name, hint, node in noted:
        if hint is not None and "handed" in _pack(hint):
            hint = _changed_at_heads(hint, lambda h: h, of_function)
        if hint is not None and "sent" in _pack(hint):
            hint = _changed_at_heads(hint, lambda h: in_words(h[1], inside=False) if h[0] == "sent" else h)
        if again and hint is not None:
            itself = hint in _itself(name) or _rebinding(name, hint) is not None  # ``x = x.f()``: ``_Rebound`` reads it
            there = {other: f"{other}{_THERE}{node.start_byte}" for other in again if other != name or not itself}
            hint = _with_names_there(hint, there)
            places.update({called: (other, node) for other, called in there.items() if called in hint[1]})
        if name in filled:
            hint = _with_put_in(hint, filled[name], made_empty=name not in made_of)
        seen.setdefault(name, set()).add(hint)
        given.setdefault(name, {}).setdefault((node.start_byte, node.type), []).append(hint)
    for name in filled.keys() | changed:
        values = seen.setdefault(name, set())
        if name in changed and any(value is None or value[0] != "holding" for value in values):  # no ``xs += more`` on a list
            values.add(None)
    for name, first in again.items():
        values = _seeded_rebindings(name, {first, *(h for h in seen[name] if h is not None)}) - {first}
        hints[name] = _one_of([first, *(_or_written(value, first) for value in values)]) or first
    for name, values in seen.items():
        if name not in hints and (hint := _assignments_hint(name, values)) is not None:
            hints[name] = hint
    bound = set(declared) | set(seen) | param_names | set(places)
    read_there: dict[tuple[str, int], tuple[str, str] | None] = {}
    busy: set[str] = set()

    def bind_there(called: str, depth: int) -> tuple[str, str] | None:
        name, node = places[called]
        if called in busy:  # ``y = x.f(); x = y.g()`` in a loop: what they are in the whole function
            return deref(hints[name], depth + 1)
        if (called, depth) not in read_there:
            busy.add(called)
            read_there[called, depth] = rebounds[name].at(node, depth + 1)
            busy.discard(called)
        return read_there[called, depth]

    def bind(name: str, depth: int) -> tuple[str, str] | None:
        """``name``'s hint as this scope sees it (its own binding, else the enclosing scope's), dereferenced."""
        if name in places:
            return bind_there(name, depth) if depth < 4 else None
        found = hints.get(name) if name in bound else (outer or {}).get(name)
        return deref(found, depth + 1) if found is not None and depth < 4 else None

    def bind_chain(hint: tuple[str, str], depth: int) -> tuple[str, str] | None:
        """A chain hint with its head name typed here (``cart`` in ``cart.first``), as ``x = cart`` would be."""
        return _bind_chain_names(hint, lambda name: deref(("alias", name), depth + 1) if depth < 4 else None)

    def deref_iterable(inner: tuple[str, str], depth: int) -> tuple[str, str] | None:
        """``for x in it``: a name's or a chain's hint bound here; any other hint dereferenced (an element's own
        iterable, in ``for k, v in it``)."""
        if inner[0] == "name":
            return bind(inner[1], depth)
        return bind_chain(inner, depth) if inner[0] in _CHAIN_HOWS else deref(inner, depth + 1)

    def deref(hint: tuple[str, str], depth: int = 0) -> tuple[str, str] | None:
        """Resolve ``x = y`` (one_of members too); unknown y -> None."""
        how, text = hint
        if how == "alias":  # y bound nowhere here is a class alias (``_Cart = Cart``)
            if text in ("self", "cls") and text not in hints:
                return ("name", text)  # ``x = self``: typed as ``self`` is, from the enclosing class
            return bind(text, depth) if text in bound or text in (outer or {}) else ("classref", text)
        if how == "falsy":
            return _as_falsy(deref(_unpack(text), depth + 1), falsy=True)
        if how == "lambda":
            made = deref(_unpack(text), depth + 1)
            return (how, _pack(made)) if made is not None else None
        if how == "one_of":
            return _one_of([deref(part, depth + 1) for part in _options(hint)])
        if how == "holding":
            return _with_inner(hint, lambda part: deref(part, depth + 1))
        if how == "given":
            value, first = _options(hint)
            return _or_written(deref(value, depth + 1), first)
        if how == "handed":
            return bind_chain(hint, depth)
        if how == "decorated":
            layers = list(_until_unknown(deref(_unpack(x), depth + 1) for x in text.split(_LAYER)))
            return (how, _LAYER.join(map(_pack, layers))) if layers else None
        if how == "elem":
            inner = deref_iterable(_unpack(text), depth)
            return _simplest((how, _pack(inner))) if inner is not None else None
        if how == "applied":
            packed, *given = text.split(_GIVEN)
            inner = deref_iterable(_unpack(packed), depth)
            return (how, _GIVEN.join([_pack(inner), *given])) if inner is not None else None
        if how == "item":  # ``a, b = t``: ``t`` typed here
            index, packed = text.split("|", 1)
            inner = deref_iterable(_unpack(packed), depth)
            return _simplest((how, f"{index}|{_pack(inner)}")) if inner is not None else None
        if how in _CHAIN_HOWS:  # ``x = cart.first``: type ``cart`` here, where x is bound
            chain = bind_chain(hint, depth)
            return _simplest(chain) if chain is not None else None
        return hint

    rebounds = {name: _Rebound(name, first, given[name], deref) for name, first in again.items()}
    if rebound is not None:
        rebound.update(rebounds)
    out: dict[str, tuple[str, str]] = {}
    for name, hint in hints.items():
        resolved = deref(hint)
        if resolved is not None:
            out[name] = resolved
    out.update({name: there for name in places if (there := bind(name, 0)) is not None})
    return out


_TYPE_WRAPPERS = frozenset({"Optional", "Union", "ClassVar", "Final", "Type", "type", "Annotated"})
_SELF_TYPES = frozenset({"Self", "typing.Self", "typing_extensions.Self", "t.Self"})


def _normalized_union(ann: str) -> str:
    """The type text without ``Optional``, ``ClassVar``, ``Final`` and ``None`` around it: ``ClassVar[type[T]]`` is
    ``type[T]``."""
    ann = _unwrap_optional(ann)
    m = re.match(r"^(?:[\w.]*\.)?(?:ClassVar|Final)\[(.*)\]$", ann, re.DOTALL)
    return _unwrap_optional(m[1]) if m is not None else ann


def _local_class_name(ann: str, local: Mapping[str, str] | None) -> bool:
    name = _normalize_annotation(ann) if local else None
    return name is not None and name.partition(".")[0] in (local or ())


def _normalize_annotation(ann: str) -> str | None:
    """The one class an annotation names, or None.

    ``Optional[T]``, ``t.Optional["T"]``, ``T | None``, ``Union[T, None]``, ``ClassVar[T]``, ``Final[T]``,
    ``Type[T]``, ``Annotated[T, ...]`` -> ``T``; ``T[X]`` -> ``T``. Two or more classes -> None.
    """
    ann = ann.strip().strip("'\"").strip()
    for _ in range(4):
        m = re.match(r"^([\w.]+)\[(.*)\]$", ann, re.DOTALL)
        if m is None or m.group(1).rsplit(".", 1)[-1] not in _TYPE_WRAPPERS:
            break
        args = [a.strip().strip("'\"").strip() for a in _split_top_level(m.group(2))]
        if m.group(1).rsplit(".", 1)[-1] == "Annotated":
            args = args[:1]
        args = [a for a in args if a != "None"]
        if len(args) != 1:
            return None
        ann = args[0]
    if "|" in ann:
        parts = [x.strip().strip("'\"") for x in ann.split("|") if x.strip() != "None"]
        if len(parts) != 1:
            return None
        ann = parts[0]
    ann = ann.strip("'\"").split("[", 1)[0].strip()
    if not ann or not all(part.isidentifier() for part in ann.split(".")):
        return None
    return ann


_UNION_HEADS = frozenset({"Union", "Optional"})


def _union_members(ann: str, depth: int = 0) -> list[str]:
    """The member type texts of a union, ``None`` left out: ``Union[A, B]``, ``Optional[A]``, ``A | B``, nested or
    quoted. Any other type text is its own one member."""
    ann = ann.strip().strip("'\"").strip()
    m = re.match(r"^([\w.]+)\[(.*)\]$", ann, re.DOTALL)
    if m is not None and m.group(1).rsplit(".", 1)[-1] in _UNION_HEADS:
        parts = _split_top_level(m.group(2))
    else:
        parts = _split_top_level(ann, "|")
    if (len(parts) == 1 and parts[0] == ann) or depth > 4:
        return [] if ann == "None" else [ann]
    return [x for p in parts for x in _union_members(p, depth + 1)]


_ELEMENT_CONTAINERS = frozenset({
    "list", "List", "set", "Set", "frozenset", "FrozenSet", "Sequence", "MutableSequence", "Iterable", "Iterator",
    "Generator", "AsyncIterable", "AsyncIterator", "AsyncGenerator", "Collection", "AbstractSet", "MutableSet", "deque", "Deque", "Reversible", "KeysView",
})


def _unwrap_optional(ann: str) -> str:
    """``Optional[C]`` / ``C | None`` -> ``C`` (up to 3 layers), quotes stripped."""
    ann = ann.strip().strip("'\"").strip()
    for _ in range(3):
        m = re.match(r"^(?:[\w.]*\.)?Optional\[(.*)\]$", ann, re.DOTALL)
        if m is not None:
            ann = m.group(1).strip().strip("'\"")
            continue
        parts = [p for p in _split_top_level(ann, "|") if p != "None"] if "|" in ann else None
        if parts is not None and len(parts) == 1:
            ann = parts[0]
            continue
        break
    return ann


def _element_type(ann: str) -> str | None:
    """What iterating an ``ann`` yields: ``list[T]``, ``Iterator[T]``, ``Generator[T, ...]``, ``tuple[T, ...]``."""
    m = re.match(r"^([\w.]+)\[(.*)\]$", _unwrap_optional(ann), re.DOTALL)
    if m is None:
        return None
    base, args = m.group(1).rsplit(".", 1)[-1], _split_top_level(m.group(2))
    if base in _ELEMENT_CONTAINERS and args:
        return args[0]
    if base in _INDEXED_BY_KEY and len(args) == 2:  # its keys
        return args[0]
    if base in ("tuple", "Tuple") and len(args) == 2 and args[1] == "...":
        return args[0]
    return None


#: What awaiting gives: the number of arguments of the type, and which of them it is, by its full name.
_AWAITED = {
    **dict.fromkeys(("typing.Awaitable", "typing_extensions.Awaitable", "collections.abc.Awaitable"), (1, 0)),
    **dict.fromkeys(("asyncio.Future", "asyncio.Task"), (1, 0)),
    **dict.fromkeys(("typing.Coroutine", "typing_extensions.Coroutine", "collections.abc.Coroutine"), (3, 2)),
}


def _awaited_type(ann: str, full_name: Callable[[str], str | None]) -> str | None:
    """What awaiting a declared ``ann`` gives: T of ``Awaitable[T]``, ``Future[T]``, ``Task[T]``, ``Coroutine[Y, S, T]``;
    ``full_name`` says what a name is where ``ann`` is written."""
    m = re.match(r"^([\w.]+)\[(.*)\]$", _unwrap_optional(ann), re.DOTALL)
    args = _split_top_level(m[2]) if m is not None else []
    number, given = _AWAITED.get(full_name(m[1]) or "", (0, 0)) if m is not None else (0, 0)
    return args[given] if args and len(args) == number else None


#: What makes a generator function one whose calls a ``with`` statement can enter (the documentation of ``contextlib``).
_MAKE_MANAGERS = frozenset({"contextlib.contextmanager", "contextlib.asynccontextmanager"})
#: https://docs.python.org/3/library/contextlib.html#contextlib.ContextDecorator
_OVER_A_DEF = frozenset({"contextlib.ContextDecorator", "contextlib.AsyncContextDecorator"})
#: Types of a value that gives its first argument when it is entered (the documentation of ``contextlib`` and ``typing``).
_MANAGERS = frozenset({
    "contextlib.AbstractContextManager", "contextlib.AbstractAsyncContextManager", "typing.ContextManager", "typing.AsyncContextManager",
    "typing_extensions.ContextManager", "typing_extensions.AsyncContextManager",
})


def _entered_type(ann: str, full_name: Callable[[str], str | None]) -> str | None:
    """What entering a declared ``ann`` gives: T of ``ContextManager[T]``; ``full_name`` as in ``_awaited_type``."""
    m = re.match(r"^([\w.]+)\[(.*)\]$", _unwrap_optional(ann), re.DOTALL)
    return _split_top_level(m[2])[0] if m is not None and full_name(m[1]) in _MANAGERS else None


_INDEXED_BY_POSITION = frozenset({"list", "List", "Sequence", "MutableSequence", "deque", "Deque"})
_INDEXED_BY_KEY = frozenset({"dict", "Dict", "Mapping", "MutableMapping", "defaultdict", "DefaultDict", "OrderedDict"})


def _subscript_type(ann: str) -> str | None:
    """What ``x[k]`` gives for a declared ``ann``: ``list[T]``/``Sequence[T]``/``tuple[T, ...]`` -> T,
    ``dict[K, V]``/``Mapping[K, V]`` -> V (an ``Optional`` around the container unwrapped)."""
    m = re.match(r"^([\w.]+)\[(.*)\]$", _unwrap_optional(ann), re.DOTALL)
    if m is None:
        return None
    base, args = m.group(1).rsplit(".", 1)[-1], _split_top_level(m.group(2))
    if base in _INDEXED_BY_POSITION and len(args) == 1:
        return args[0]
    if base in _INDEXED_BY_KEY and len(args) == 2:
        return args[1]
    if base in ("tuple", "Tuple") and len(args) == 2 and args[1] == "...":
        return args[0]
    return None


_MAPPING_RETURNS = {
    "get": "{v}", "pop": "{v}", "setdefault": "{v}", "values": "list[{v}]", "items": "list[tuple[{k}, {v}]]", "copy": "{ann}",
}
_COLLECTION_RETURNS = {"pop": "{t}", "copy": "{ann}"}
_POPPED_COLLECTIONS = _INDEXED_BY_POSITION | {"set", "Set", "MutableSet"}


def _container_method_type(ann: str, method: str) -> str | None:
    """What ``x.method(...)`` gives for an x declared ``ann``, for the stdlib container methods that hand back an
    item: a mapping's ``get``/``pop``/``setdefault`` -> V, ``values()`` -> a list of V, ``items()`` -> a list of
    ``tuple[K, V]``; a list's or set's ``pop()`` -> T; ``copy()`` -> ``ann``. Any other type or method -> None."""
    ann = _unwrap_optional(ann)
    m = re.match(r"^([\w.]+)\[(.*)\]$", ann, re.DOTALL)
    if m is None:
        return None
    base, args = m.group(1).rsplit(".", 1)[-1], _split_top_level(m.group(2))
    if base in _INDEXED_BY_KEY and len(args) == 2:
        found = _MAPPING_RETURNS.get(method)
        return found.format(k=args[0], v=args[1], ann=ann) if found else None
    found = _COLLECTION_RETURNS.get(method) if base in _POPPED_COLLECTIONS and len(args) == 1 else None
    return found.format(t=args[0], ann=ann) if found else None


def _slices_to_itself(ann: str) -> bool:
    """Whether ``x[i:j]`` has ``ann``'s own type: a list or sequence of T, or a ``tuple[T, ...]``."""
    m = re.match(r"^([\w.]+)\[(.*)\]$", _unwrap_optional(ann), re.DOTALL)
    if m is None:
        return False
    base, args = m.group(1).rsplit(".", 1)[-1], _split_top_level(m.group(2))
    return (base in _INDEXED_BY_POSITION - {"deque", "Deque"} and len(args) == 1) or (
        base in ("tuple", "Tuple") and len(args) == 2 and args[1] == "...")


def _holds_class(hint: list[str]) -> bool:
    """Whether an ``attr_types`` hint says that the attribute holds a class itself."""
    return hint[0] == "annotation" and _is_type_of(hint[1])


def _callable_return(ann: str) -> str | None:
    """What calling a value declared ``Callable[[A, B], R]`` / ``Callable[..., R]`` gives: ``R`` (an ``Optional``
    around the ``Callable`` unwrapped); any other annotation -> None."""
    m = re.match(r"^([\w.]+)\[(.*)\]$", _unwrap_optional(ann), re.DOTALL)
    if m is None or m.group(1).rsplit(".", 1)[-1] != "Callable":
        return None
    args = _split_top_level(m.group(2))
    return args[1] if len(args) == 2 else None


def _written_with(ann: str) -> tuple[str, list[str]]:
    """``("Callable", ["[A]", "R"])`` of ``Callable[[A], R]``; ("", []) for a type without arguments."""
    m = re.match(r"^([\w.]+)\[(.*)\]$", ann, re.DOTALL)
    return (m.group(1), _split_top_level(m.group(2))) if m is not None else ("", [])


def _with_any(ann: str, name: str, beside: bool = False) -> str:
    """``ann`` with ``typing.Any`` wherever ``name`` stands alone, as in ``dict[str, T]``. ``beside`` another in a union, ``Iterator[T | Order]``, it stays."""
    ann = ann.strip().strip("'\"").strip()
    beside = beside or len(_union_members(ann)) > 1
    parts = []
    for part in _split_top_level(ann, "|"):
        head, args = _written_with(part)
        if args:
            in_union = beside and head.rsplit(".", 1)[-1] in _UNION_HEADS
            part = f"{head}[{', '.join(_with_any(arg, name, in_union) for arg in args)}]"
        parts.append("typing.Any" if part.strip("'\"") == name and not beside else part)
    return " | ".join(parts)


def _tuple_item(ann: str, index: int) -> str | None:
    """Element ``index`` of a ``tuple[A, B]`` / ``Tuple[A, B]`` annotation (not ``tuple[A, ...]``)."""
    m = re.match(r"^(?:[\w.]*\.)?(?:tuple|Tuple)\[(.*)\]$", ann.strip().strip("'\""), re.DOTALL)
    if m is None:
        return None
    items = _split_top_level(m.group(1))
    if "..." in items or index >= len(items):
        return None
    return items[index]


def _taken_from(imp: Mapping[str, Any]) -> str:
    """What an import record takes its names from, as written: ``a.b``, ``..m``."""
    return "." * (imp.get("dot_count") or 0) + (imp.get("module_path") or "")


_CALL_METHOD = f".__call__:{NodeKind.METHOD}"
#: So many answers are worked out one inside another, each of them in a dozen frames of Python's stack or two (``_ClassResolver._from_the_ground``).
_DEEP = 16


@dataclass(frozen=True, eq=False)
class _Asked:
    """An answer that is being worked out (``_ClassResolver._memo``), and all that it takes to begin it again."""

    this: tuple[int, object]
    cache: dict[Any, _Kept]
    key: Any
    own: _Own  # the imports that count there
    work: Callable[[], Any]


class _First(BaseException):
    """``asked`` has to be worked out before what needs it. No ``Exception``: it is nobody's on the way, and no error."""

    def __init__(self, asked: _Asked) -> None:
        super().__init__(asked.key)
        self.asked = asked


class _ClassResolver:
    """Resolve type text to class node ids and look methods up through base classes."""

    def __init__(
        self,
        graph: KnowledgeGraph,
        import_name_index: Mapping[tuple[str, str], str],
        same_file_index: dict[tuple[str, str], str],
        class_method_index: dict[tuple[str, str], str],
        repo_path: Path | None = None,
    ) -> None:
        self.graph = graph
        self.ways = _Ways()
        self.imports = _Imports(import_name_index, {
            (n.file_path, name): found for n in graph.iter_nodes() if n.kind == NodeKind.FILE
            for name, found in ((n.metadata or {}).get("import_choices") or {}).items()}, self.ways, self._undecided, {
            (n.file_path, n.name): n.id for n in graph.iter_nodes() if n.kind == NodeKind.CONSTANT and (n.metadata or {}).get("imported")})
        self.own_imports = _OwnImports(graph)
        self.same_file = same_file_index
        self.methods = class_method_index
        self.fields: dict[tuple[str, str], str] = {}  # (class, name) -> its field, see ``_FieldUses``
        self.repo_path = repo_path  # module type aliases are read from source: None, none are expanded
        # The type sources of the file whose call is being resolved (trace_calls sets it): every file whose
        # declarations the resolution reads, so an incremental build re-traces the caller when one changes.
        self.reads: set[str] | None = None
        self.open_text_calls: dict[tuple[object, ...], tuple[str, str, dict[str, object]]] = {}
        self.names_of_variables: frozenset[str] = frozenset()  # what files call the variables of modules (``_VariableUses``)
        self.beside: set[str] = set()  # types that are no project class and that a value on the way to the answer may be of, too
        # Each answer is cached as all it may be, with the files read to work it out (see _memo).
        self._method_cache: dict[tuple[str, str], _Kept] = {}
        self._bound_cache: dict[str, tuple[frozenset[str], list[Any]]] = {}
        self._attr_cache: dict[tuple[str, str], _Kept] = {}
        self._way: list[_Asked] = []  # the answers that are worked out one inside another, from the one that nobody else waits for
        self._working: set[tuple[int, object]] = set()  # the answers being worked out (_memo)
        self._looped: set[tuple[int, object]] = set()  # those of them that the work in progress came back to
        self._open: dict[tuple[int, object], tuple[_Kept, set[tuple[int, object]]]] = {}  # answers that wait for one of them
        self._bases_cache: dict[str, _Kept] = {}
        self._order_cache: dict[str, _Kept] = {}
        self._type_cache: dict[tuple[str, str], _Kept] = {}
        self._steps: dict[tuple[Any, ...], _Kept] = {}  # of the chains in the file that is read now, see ``_step``
        self._scopes: dict[int, dict[str, tuple[str, str]] | None] = {}
        self._alias_cache: dict[str, dict[str, str]] = {}
        self._variable_types: dict[str, dict[str, tuple[list[SyntaxNode], bool]]] = {}
        self._module_names: dict[str, dict[str, _Alias]] = {}
        self._behind_cache: dict[str, _Kept] = {}
        self._alias_values: dict[str, dict[str, tuple[list[RawCall], list[str]]]] = {}
        self._alias_uses: dict[tuple[str, str], tuple[list[RawCall], frozenset[str]]] = {}
        self._module_scopes: dict[str, ModuleScope | None] = {}
        self._hints_cache: dict[str, dict[str, tuple[str, str]]] = {}
        self._defs_cache: dict[str, dict[int, Any]] = {}
        self._overloads: dict[str, set[tuple[int, str]]] = {}
        self._type_variables_of: dict[str, dict[str, tuple[str, ...]]] = {}
        self._assigned_cache: dict[str, dict[str, tuple[str, str]]] = {}
        self._returned_cache: dict[tuple[str, str | None], _Kept] = {}
        self._given_defs: dict[tuple[str, str | None], _Kept] = {}
        self._around_defs: dict[tuple[str, int], tuple[dict[str, tuple[str, str]], frozenset[str]]] = {}
        self._yielded_cache: dict[tuple[str, str | None], _Kept] = {}
        self._handed_on_cache: dict[str, _Kept] = {}
        self._exact_cache: dict[tuple[str, str | None, _Exact], _Kept] = {}
        self._imports_by_file: dict[str, list[Edge]] | None = None
        self._import_names: dict[str, frozenset[str]] = {}
        self._naming: dict[str, dict[str, list[tuple[PyImport, str]]]] = {}  # file -> what its imports call something, see ``_naming_it``
        self._typing_names: dict[tuple[str, str], str | None] = {}
        self._class_heads: dict[str, str] = {}
        self._return_types: dict[str, str | None] = {}
        self._star_cache: dict[tuple[str, str], _Kept] = {}
        self._ways_cache: dict[tuple[str, str], _Kept] = {}
        self._binders: dict[str, Binders | None] = {}  # by file, None for one that cannot be read

    @functools.cached_property
    def _module_files(self) -> ModuleFiles:
        return ModuleFiles(self.graph, self.repo_path or Path())

    def _note(self, path: str) -> None:
        """The declarations in ``path`` are being read: a type source of the call being resolved."""
        if self.reads is not None:
            self.reads.add(path)

    def _memo(self, cache: dict[Any, _Kept], key: Any, pending: Any, work: Callable[..., Any], *args: Any) -> Any:
        """``work(*args)``, worked out once per ``key``: all it may be, of which this run takes one (``_Ways``). The files it
        read are kept with the answer and noted again on every use, so each caller records them although the answer comes
        from the cache. ``pending`` answers a cycle back to ``key`` while it is worked out. What was worked out with such an
        answer to another key is kept only until that key has its own (``_open``)."""
        own = self.imports.own
        if cache is self._type_cache and own.file_path == key[1]:
            key = (*key, own.scope)
        elif cache is not self._type_cache:  # a fact about a class or a function, whoever asks for it
            self.imports.own = _NONE_OF_ITS_OWN
        try:
            return self._worked_out(cache, key, pending, work, *args)
        finally:
            self.imports.own = own

    def _worked_out(self, cache: dict[Any, _Kept], key: Any, pending: Any, work: Callable[..., Any], *args: Any, asked: object = None) -> Any:
        """``asked``: what makes it the same question to a run (``_Ways.same``), where that is less than ``key``."""
        this = (id(cache), key)
        hit = cache.get(key)
        if hit is None and this in self._working:
            self._looped.add(this)
            return pending
        if hit is None and this in self._open:
            hit, looped = self._open[this]
            self._looped |= looped
        elif hit is None:
            one = _Asked(this, cache, key, self.imports.own, functools.partial(work, *args))
            hit = self._work_out(one, len(self._open)) if self._way else self._from_the_ground(one)
        if self.reads is not None:
            self.reads |= hit[2]
        self.beside |= hit[3]
        return self.ways.same(asked or this, hit[0], hit[1])

    def _from_the_ground(self, asked: _Asked) -> _Kept:
        """An answer that no other one waits for. What it needs is worked out inside it, and so on, ``_DEEP`` answers deep. Behind that one of
        them is worked out by itself first, from here as well, and kept, and then who needs it is begun again. So a row of functions that each give
        back what the next one gives takes no more of Python's stack however long it is."""
        own, waiting = self.imports.own, [(asked, len(self._open))]
        try:
            while True:
                asked, opened = waiting[-1]
                before, looped = len(self._open), set(self._looped)
                self.imports.own = asked.own
                try:
                    hit = self._work_out(asked, opened)
                except _First as first:
                    for each in list(self._open)[before:]:  # waits for what nobody works out any more
                        del self._open[each]
                    waiting.append((first.asked, before))
                    self._working.update(each.this for each, _ in waiting[:-1])  # who comes back to one of them has come round
                else:
                    waiting.pop()
                    if not waiting:
                        return hit
                self._looped = looped
        finally:
            self._working.difference_update(each.this for each, _ in waiting)
            self.imports.own = own

    def _work_out(self, asked: _Asked, opened: int) -> _Kept:
        """``opened``: how many answers were waiting for another one when this was asked for."""
        if len(self._way) >= _DEEP:
            # a step of a chain is one of a scope that is made anew when its function is begun again
            first = next((each for each in self._way[_DEEP // 2 :] if each.cache is not self._steps), None)
            if first is not None:
                raise _First(first)
        this = asked.this
        self._way.append(asked)
        self._working.add(this)
        outer, self.reads = self.reads, set()
        outer_beside, self.beside = self.beside, set()
        try:
            (found, unsure), looped = self._looping(asked.work)
        finally:
            read, self.reads = self.reads, outer
            beside, self.beside = self.beside, outer_beside
            self._working.discard(this)
            self._way.pop()
        self._looped.discard(this)
        looped.discard(this)
        hit = (found, unsure, frozenset(read), frozenset(beside))
        since = list(self._open)[opened:]  # worked out on the way here
        if not looped:
            asked.cache[asked.key] = hit
            for other in since:
                del self._open[other]
        else:
            self._open[this] = (hit, looped)
            for other in since:
                (values, _, files, types), waiting = self._open[other]
                if this in waiting:  # ``this`` may give it more than it had: what it has is not certain to be all
                    self._open[other] = ((values, True, files, types), waiting - {this} | looped)
        return hit

    def _looping(self, work: Callable[[], _T]) -> tuple[tuple[list[_T], bool], set[tuple[int, object]]]:
        """All that ``work()`` may give (``_Ways.answers``), and the unfinished answers it came back to."""
        outer, self._looped = self._looped, set()
        try:
            return self.ways.each(work), self._looped
        finally:
            self._looped = outer | self._looped

    def _the_one(self, parts: Iterable[Callable[[], str | None]]) -> str | None:
        """The one class that all ``parts`` give, or that all they give are, too (``base or Default()``). When they differ, or a
        name with several choices has a part in it, each class that one of them gives is possible. A part that only leads back
        to the value asked for (``self.x = other.x``) gives nothing new."""
        found, unsure, read, beside = self.ways.again(lambda: self._all_of(parts))
        if self.reads is not None:
            self.reads |= read
        self.beside |= beside
        return self.ways.take(found, unsure)

    def _all_of(self, parts: Iterable[Callable[[], str | None]]) -> _Kept:
        """All that ``_the_one`` may be."""
        outer, self.reads = self.reads, set()
        outer_beside, self.beside = self.beside, set()
        found: list[tuple[list[str | None], bool]] = []
        try:
            for part in parts:
                (values, unsure), looped = self._looping(part)
                found.append(([v for v in values if v is not None] if looped else values, unsure))
            given = list(dict.fromkeys(value for values, _ in found for value in values))
            classes = [cls for cls in given if cls is not None]
            may_be_else = None in given or any(unsure for _, unsure in found)
            if None in given:
                self._undecided()
            if not classes:
                known, may_be_else = [None], False
            elif may_be_else:
                known = [*classes, None]
            else:
                above = self._above_all(classes)
                known = [above] if above is not None else classes
            return known, may_be_else, frozenset(self.reads), frozenset(self.beside)
        finally:
            self.reads, self.beside = outer, outer_beside

    def _undecided(self) -> None:
        self.beside.add(_NOBODY_KNOWS)

    def _above_all(self, classes: Collection[str]) -> str | None:
        """The one of ``classes`` that all others are below."""
        return next((cls for cls in classes if all(other == cls or cls in self._certain_bases(other) for other in classes)), None)

    def class_ref(self, ann: str, file_path: str, scope: Mapping[str, tuple[str, str]] | None = None) -> str | None:
        """The project class type text ``ann`` names in ``file_path``'s scope: a class, or a union's project class
        (``Union[str, Text]``, ``Optional[TextType]``), of several each as possible; None for none."""
        found = sorted(self.type_classes(ann, file_path, scope))
        return self.ways.take(found, unsure=False) if found else None

    def type_classes(self, ann: str, file_path: str, scope: Mapping[str, tuple[str, str]] | None = None) -> frozenset[str]:
        """Every project class a value of type ``ann`` may be: the class it names, or each union member's, a module
        type alias expanded (``str`` and other classes outside the repository add none). Cached as a whole: a
        member's answer cut short at the depth limit is never cached as its own."""
        text, line = place_of(ann)
        if line is not None:
            with self._read_from(file_path, line):
                return self.type_classes(text, file_path, scope)
        local = tuple(sorted({
            (name, hint[1]) for name in re.findall(r"\b\w+\b", text)
            if (hint := scope.get(name)) is not None and hint[0] == "local_class"
        })) if scope else ()
        return self._memo(self._type_cache, (text, file_path, local), frozenset(), self._type_classes, text, file_path, 0, dict(local))

    def _read_from(self, file_path: str, line: int) -> AbstractContextManager[None]:
        """Names are read as the function or class body that begins at ``line`` reads them, 0 for the module, whoever asks."""
        return self._read_with(self.own_imports.at(file_path, line))

    @contextmanager
    def _read_with(self, own: _Own) -> Iterator[None]:
        outer, self.imports.own = self.imports.own, own
        try:
            yield
        finally:
            self.imports.own = outer

    def _type_classes(self, ann: str, file_path: str, depth: int, local: Mapping[str, str] | None = None) -> frozenset[str]:
        self._note(file_path)  # the names in ``ann`` are bound by its imports and definitions
        members = _union_members(ann)
        if depth > 4:
            return frozenset()
        if len(members) != 1:
            parts = [
                part for member in members
                for part in ([(member, file_path, False)] if _local_class_name(member, local) else self._bounds(member, file_path))
            ]
            found = [
                self.ways.answers(lambda m=m, at=at, bound=bound: self._type_classes(m, at, depth + 1, None if bound else local))
                for m, at, bound in parts
            ]
            named = {c for (*_, by_bound), (values, _) in zip(parts, found, strict=True) if not by_bound for value in values for c in value}
            classes = dict.fromkeys(
                c for values, _ in found for value in values for c in sorted(value) if c in named or named.isdisjoint(self._certain_bases(c)))
            self.beside |= {self._outside_type(m, at) for (m, at, _), (values, _) in zip(parts, found, strict=True) if not any(values)}
            if any(unsure for _, unsure in found):  # any of them may be the only one
                return self.ways.take([*(frozenset({c}) for c in classes), frozenset()], unsure=True)
            return frozenset(classes)
        cls = self._named_class(members[0], file_path, local)
        if cls is not None:
            return frozenset({cls})
        if (bounds := [(text, at) for text, at, by_bound in self._bounds(members[0], file_path) if by_bound]):  # ``T``: what it is bound to
            return frozenset().union(*(self._type_classes(text, at, depth + 1) for text, at in bounds))
        alias = self._type_alias(members[0], file_path)
        if alias is None:
            return frozenset()
        with self._read_from(alias[1], 0):
            return self._type_classes(alias[0], alias[1], depth + 1)

    def _bounds(self, member: str, file_path: str, depth: int = 0) -> list[tuple[str, str, bool]]:
        """What a member of a union is, with the file to read it in: itself, or for a type variable what it is bound to (True), as it stands
        for that or a class below it (``Command | C`` with ``C = TypeVar("C", bound=Command)`` is a ``Command``)."""
        origins = self._origins((file_path, member)) if member.isidentifier() and depth < 4 else ()
        bound = next(((texts, at) for at, name in origins if (texts := self._type_variables(at).get(name))), None)
        if bound is None:
            return [(member, file_path, depth > 0)]
        return [part for text in bound[0] for m in _union_members(text) for part in self._bounds(m, bound[1], depth + 1)]

    def _outside_type(self, ann: str, file_path: str) -> str:
        """The full name of a type that is no project class (``str``, ``typing.Sequence``, ``requests.Session``)."""
        name, _, arguments = ann.partition("[")
        full = self.outside_name(file_path, name) or name
        if full in ("typing.Literal", "typing_extensions.Literal") and all(a[:1] in "'\"" for a in _split_top_level(arguments[:-1])):
            return "str"
        return full

    def _type_alias(self, name: str, file_path: str, depth: int = 0) -> tuple[str, str] | None:
        """(type text, defining file) of the module type alias ``name`` in ``file_path``'s scope: defined there, or
        imported from the module that defines it or re-exports it."""
        if not name.isidentifier() or self.repo_path is None or depth > 3:
            return None
        self._note(file_path)
        text = self._file_aliases(file_path).get(name)
        if text is not None:
            return text, file_path
        origin = self._name_origin(file_path, name)
        return self._type_alias(origin[1], origin[0], depth + 1) if origin is not None else None

    def alias_uses(self, file_path: str, name: str) -> list[RawCall]:
        """What the value of the type alias that ``name`` (``SessionDep``, ``deps.SessionDep``) means in ``file_path`` calls
        and is handed, an alias in its value included. Nothing for any other name."""
        key = (file_path, name)
        if key not in self._alias_uses:
            self._alias_uses[key] = ([], frozenset())  # an alias of itself
            outer, self.reads = self.reads, set()
            try:
                uses = self._uses_of_alias(file_path, name)
            except _First:
                del self._alias_uses[key]
                raise
            finally:
                read, self.reads = self.reads, outer
            self._alias_uses[key] = (uses, frozenset(read))
        uses, files = self._alias_uses[key]
        if self.reads is not None:
            self.reads |= files
        return uses

    def is_type(self, file_path: str, no_type_if: tuple[tuple[str, str], ...]) -> bool:
        """Whether a name in an annotation of ``file_path`` is one of a type (``_names_in_type``)."""
        return not any(self.typing_name(file_path, written) == special for special, written in no_type_if)

    def typing_name(self, file_path: str, written: str) -> str | None:
        """``typing_name`` by the file's imports."""
        key = (file_path, written)
        if key not in self._typing_names:
            self._typing_names[key] = typing_name(records(self.graph.get_node(_file_id(file_path))), written)
        return self._typing_names[key]

    def imported_as(self, file_path: str, written: str) -> Iterator[tuple[str, str]]:
        """``imported_as`` by the file's imports."""
        return imported_as(records(self.graph.get_node(_file_id(file_path))), written)

    def type_behind(self, file_path: str, name: str) -> tuple[str, str, list[SyntaxNode], bool] | None:
        """The module and the name there of a variable that ``name`` (``Reply``, ``kinds.Reply``) means in ``file_path``, and the types that it
        is set to, and whether it is set once; None when it is no variable of a module of the repository."""
        origin = (file_path, name) if name in self._types_of_variables(file_path) else self._value_origin(file_path, name)
        for module, there in self._origins(origin):
            self._note(module)
            if (types := self._types_of_variables(module).get(there)) is not None:
                bound = self.same_file.get((module, there), "")  # by a class or a def in another branch
                once = types[1] and not self.import_binds(module, there) and (not bound or bound.endswith(f":{NodeKind.CONSTANT}"))
                return module, there, types[0], once
        return None

    def _types_of_variables(self, file_path: str) -> dict[str, tuple[list[SyntaxNode], bool]]:
        if file_path not in self._variable_types:
            tree = cached_parse(Parser(PY_LANGUAGE), self._source(file_path))
            typing_name = functools.partial(self.typing_name, file_path)
            self._variable_types[file_path] = {} if tree.root_node.has_error else types_of_variables(tree.root_node, typing_name)
        return self._variable_types[file_path]

    def _uses_of_alias(self, file_path: str, name: str) -> list[RawCall]:
        if self.repo_path is None or (self.imports.get((file_path, name)) or "").endswith(f":{NodeKind.CLASS}"):
            return []
        origin = (file_path, name) if name in self._values_of_aliases(file_path) else self._value_origin(file_path, name)
        for module, there in self._origins(origin):
            self._note(module)
            found = self._values_of_aliases(module).get(there)
            if found is not None:
                raws, names = found
                return [*raws, *(use for inner in names for use in self.alias_uses(module, inner))]
        return []

    def _values_of_aliases(self, file_path: str) -> dict[str, tuple[list[RawCall], list[str]]]:
        """Each type alias of a module -> the calls and values in it, and the names it is written with."""
        if file_path not in self._alias_values:
            tree = cached_parse(Parser(PY_LANGUAGE), self._source(file_path))
            found: dict[str, tuple[list[RawCall], list[str]]] = {}
            node_id = f"{file_path}:{PurePosixPath(file_path).name}:{NodeKind.FILE}"
            for name, value in type_statements(tree.root_node) if not tree.root_node.has_error else ():
                raws = _Found(self.named)
                _walk_for_calls(value, raws, node_id, file_path, None)
                names = [inner for inner, unless in _names_in_type(value) if self.is_type(file_path, unless)]
                calls = [raw.span for raw in raws if raw.span is not None]
                # what is read outside of them is a type that the value is written with
                in_calls = [raw for raw in raws if not raw.as_value or raw.at is None or any(s[:2] <= raw.at <= s[2:] for s in calls)]
                found[name] = (in_calls, names)
            defs = _unimported_file_defs(tree.root_node) if any(raws for raws, _ in found.values()) else frozenset()
            for raws, _ in found.values():
                for raw in raws:
                    raw.file_defs = defs
            self._alias_values[file_path] = found
        return self._alias_values[file_path]

    def _source(self, file_path: str) -> bytes:
        """``file_path``'s source, read where the build reads it: what a module declares is taken from the module
        itself, so an incremental build sees what a full build does. Unreadable -> empty."""
        try:
            return read_source(self.repo_path / file_path) if self.repo_path is not None else b""
        except OSError:  # the module's facts stay unknown, as an unresolved import's do
            logger.debug("declared facts: cannot read %s", file_path, exc_info=True)
            return b""

    def _file_aliases(self, file_path: str) -> dict[str, str]:
        if file_path not in self._alias_cache:
            source = self._source(file_path)
            tree = cached_parse(Parser(PY_LANGUAGE), source) if b"Union" in source or b"|" in source else None
            self._alias_cache[file_path] = module_type_aliases(tree.root_node) if tree is not None else {}
        return self._alias_cache[file_path]

    def module_hints(self, file_path: str) -> dict[str, tuple[str, str]]:
        """The receiver hints of ``file_path``'s module scope (``x: T = ...``, ``x = T()``), as its own calls use
        them."""
        self._note(file_path)
        if file_path not in self._hints_cache:
            tree = cached_parse(Parser(PY_LANGUAGE), self._source(file_path))
            self._hints_cache[file_path] = {} if tree.root_node.has_error else _collect_receiver_hints(tree.root_node)
        return self._hints_cache[file_path]

    def imported_value(self, file_path: str, receiver: str) -> tuple[str, _Exact] | None:
        """The class of the module-level value ``receiver`` names in ``file_path`` (``x`` of ``from m import x``,
        followed through re-exports, or ``m.x``), as m's own scope types it, and whether it is of just that
        class (``x: T = ...``: a subclass may run instead). Unknown -> None."""
        for module, name in self._origins(self._value_origin(file_path, receiver)):
            hint = self.module_hints(module).get(name)
            if hint is not None:
                cls = self.from_hint(hint, module, scope=self.module_hints(module))
                return (cls, self.exact(hint, module, scope=self.module_hints(module))) if cls is not None else None
        return None

    def _origins(self, origin: tuple[str, str] | None) -> Iterator[tuple[str, str]]:
        """``origin`` (a module file and a name in it), then where that module imports the name from, up to its definition."""
        seen: set[tuple[str, str]] = set()
        while origin is not None and origin not in seen:
            seen.add(origin)
            yield origin
            origin = self._name_origin(*origin) or self._origin_when_asked(*origin)

    def called_module_value(self, file_path: str, receiver: str, depth: int = 0, *, by_type: bool = False) -> _Called | None:
        """``called_value`` of the module-level value ``receiver`` names in ``file_path``, found as ``imported_value`` does."""
        for module, name in self._origins(self._value_origin(file_path, receiver)) if depth <= 4 else ():
            hint = self.module_hints(module).get(name)
            if hint is not None:
                return self.called_value(hint, module, None, self.module_hints(module), depth, by_type=by_type)
        return None

    def called_value(
        self, hint: tuple[str, str], file_path: str, ctx_class: str | None = None, scope: dict[str, tuple[str, str]] | None = None,
        depth: int = 0, *, by_type: bool = False,
    ) -> _Called | None:
        """What calling a value of this hint runs: the method for ``add = cart.add``, the def or the class that ``make()`` gives back, T for
        a value declared ``type[T]``, else ``__call__`` of the object's class. Of a lambda, ``_NO_NODE`` and the class of what it gives.
        ``by_type``: what its class or the type that is written for it says, whichever def it is."""
        if hint[0] == "classref" or depth > 4:
            return None  # ``_Cart = Cart``: a name for the class, resolved as such
        return self._step(self._called_by_type if by_type else self._called_there, None, hint, file_path, ctx_class, scope, depth)

    def _called_there(
        self, how: str, text: str, file_path: str, ctx_class: str | None, scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> _Called | None:
        hint = how, text
        if (bound := self._bound_method(hint, file_path, ctx_class, scope, depth)) is not None:
            return bound
        given = self._def_itself(hint, file_path, ctx_class, scope, depth)
        return given if given is not None else self.called_value(hint, file_path, ctx_class, scope, depth, by_type=True)

    def _called_by_type(
        self, how: str, text: str, file_path: str, ctx_class: str | None, scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> _Called | None:
        hint = how, text
        if any(self._is_a_class(part, file_path) for part in _parts(hint)):
            return None  # ``kind = Cart if x else Box``: its ``__call__`` is what an object of it has
        ann, where = self._declared_text(hint, file_path, ctx_class, scope, depth)
        parts = _union_members(_normalized_union(ann)) if ann is not None else []
        if any(_is_type_of(part) for part in parts):
            return self._called_part(parts, where)
        cls = self.from_hint(hint, file_path, ctx_class, scope, depth)
        method = self.lookup(cls, "__call__") if cls is not None else None
        return (method, cls, self.exact(hint, file_path, ctx_class, scope, depth)) if method is not None else None

    def _is_a_class(self, hint: tuple[str, str], file_path: str) -> bool:
        """Whether a value is a class itself. Any other name that is only handed on, ``answer = default``, has the same hint."""
        return hint[0] == "local_class" or (hint[0] == "classref" and self.class_ref(hint[1], file_path) is not None)

    def _def_itself(
        self, hint: tuple[str, str], file_path: str, ctx_class: str | None, scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> _Called | None:
        """The def, the class or the lambda that a value is, and no object: ``inner`` in the def that makes it, ``outer()`` where that gives
        ``inner`` back, a parameter that a fixture gives one to. None for any other value."""
        found = self._step(self._defs_there, (None,), hint, file_path, ctx_class, scope, depth) if depth <= 4 else (None,)
        return self._one_called(found, (*hint, file_path, ctx_class, id(scope)))

    def _one_called(self, found: tuple[_Called | None, ...], asked: object) -> _Called | None:
        """One of all that a value may be. Asked behind what is kept: there, all would be worked out again for each of them."""
        return self.ways.same(asked, found, None in found and len(found) > 1)

    def _defs_there(
        self, how: str, text: str, file_path: str, ctx_class: str | None, scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> tuple[_Called | None, ...]:
        """All that ``_def_itself`` may give."""
        if how != "one_of":
            return (self._def_there(how, text, file_path, ctx_class, scope, depth),)
        again = functools.partial(self._def_itself, depth=depth + 1)
        parts = self._values((how, text), file_path, ctx_class, scope, depth)
        if not any(self.ways.answers(lambda part=part: again(part, file_path, ctx_class, scope))[0] != [None] for part in parts):
            return (None,)
        return self._any_called(lambda part=part: again(part, file_path, ctx_class, scope) or self.called_value(
            part, file_path, ctx_class, scope, depth + 1) for part in parts)

    def _def_there(
        self, how: str, text: str, file_path: str, ctx_class: str | None, scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> _Called | None:
        again = functools.partial(self._def_itself, depth=depth + 1)
        if how in ("local_def", "local_class"):
            return text, None, None
        if how == "item_of":
            key, base = _chain_parts(how, text)
            name = base[1] if base[0] == "classref" else _written(base)
            if name is None or (base[0] != "classref" and name.partition(".")[0] in (scope or {})):
                return None
            return self._imported_registry_call(file_path, name, key)
        if how == "classref":
            if is_out_of_a_table(text):
                return None
            return _as_called(self._callee("call_attr" if "." in text else "constructor", text, file_path, ctx_class, None, depth))
        if how == "lambda":
            made = self.from_hint(_unpack(text), file_path, ctx_class, scope, depth + 1)
            return (_NO_NODE, made, self.exact(_unpack(text), file_path, ctx_class, scope, depth + 1)) if made is not None else None
        if how == "name":
            found = (scope or {}).get(text) if text not in ("self", "cls") else None
            return again(found, file_path, ctx_class, scope) if found is not None else None
        if how == "given":
            return again(_options((how, text))[0], file_path, ctx_class, scope)
        if how == "decorated":  # the def itself, where no decorator says that it makes an object of it
            itself = _unpack(text.split(_LAYER)[-1])
            is_one = itself[0] == "local_def" and self.from_hint((how, text), file_path, ctx_class, scope, depth) is None
            return again(itself, file_path, ctx_class, scope) if is_one else None
        if how == "attr_of":
            step, base = _chain_parts(how, text)
            owner = self._chain_owner(base, file_path, ctx_class, scope, depth)
            if owner is None:
                return None
            if (asked := self._method(owner, step, base, file_path)) is not None:
                return self._given_def(asked, owner) if _is_property(asked) else None
            raw, where = self.attr_hint(owner, step)
            return again((raw[0], raw[1]), where, owner, None) if raw is not None else None
        if how == "fixture":
            fixture = self._fixture((how, text))
            return self._given_def(fixture, self._class_around(fixture)) if fixture is not None else None
        if how == "await_of":
            fn, owner = self._awaited_def(_unpack(text), file_path, ctx_class, scope, depth)
        else:
            fn, owner = self._called_def((how, text), file_path, ctx_class, scope, depth)
            fn = None if fn is not None and fn.is_async else fn  # that gives a coroutine
        return self._given_def(fn, owner) if fn is not None else None

    def _imported_registry_call(self, file_path: str, name: str, key: str) -> _Called | None:
        """A literal key selects its entry; a runtime key can choose any value in the imported dict."""
        for module, member in self._origins(self._value_origin(file_path, name)):
            held = self.module_hints(module).get(member)
            if held is None:
                continue
            if held[0] != "holding" or not held[1].startswith("dict["):
                return None
            if key:
                return self._registry_literal(module, member, key)
            items = _taken(("item_of", f"|{_pack(held)}"))
            if items is None:
                return None
            found: list[_Called | None] = [None]  # the key and the effective runtime mapping are unknown
            for how, label in _parts(items):
                if how != "classref" or not is_out_of_a_table(label):
                    continue
                text, _ = place_of(label)
                target = _as_called(self._callee("call_attr" if "." in text else "constructor", text, module, None, None, 0))
                if target is not None:
                    found.append(target)
            return self._one_called(tuple(dict.fromkeys(found)), (file_path, name))
        return None

    def _registry_literal(self, module: str, member: str, key: str) -> _Called | None:
        from pipeline.frameworks.pyast import module_assignments  # pyast uses this module's syntax walker.

        root = self.tree(module)
        if root is None:
            return None
        try:
            chosen = python_literal(bytes.fromhex(key).decode())
        except (SyntaxError, ValueError, TypeError):
            return None
        tables = [value for name, value, _ in module_assignments(root) if name == member]
        if not tables or tables[-1].type != "dictionary":
            return None
        table = tables[-1]
        for mention in reversed(list(_named_at(root, member))):
            if mention.start_byte <= table.end_byte:
                break
            access = mention.parent
            if access is None:
                continue
            if access.type == "augmented_assignment" and use_of(mention).writes:
                return None
            if access.type == "attribute" and access.child_by_field_name("object") == mention:
                if name_text(access.child_by_field_name("attribute")) in {"clear", "pop", "popitem", "update", "setdefault"}:
                    return None
            if access.type != "subscript" or access.child_by_field_name("value") != mention or not use_of(access).writes:
                continue
            index = access.child_by_field_name("subscript")
            try:
                changed = python_literal(name_text(index))
            except (SyntaxError, ValueError, TypeError):
                return None
            if changed != chosen:
                continue
            assignment = access.parent
            if assignment is None or assignment.type != "assignment" or assignment.parent is None or assignment.parent.parent != root:
                return None
            return self._registry_entry_call(module, member, key, assignment.child_by_field_name("right"))
        for pair in reversed(table.named_children):
            if pair.type == "comment":
                continue
            written = pair.child_by_field_name("key")
            if written is None or written.type not in _REGISTRY_KEYS:
                return None  # an unpacked or computed key could replace the entry
            try:
                entry = python_literal(name_text(written))
            except (SyntaxError, ValueError, TypeError):
                return None
            if entry != chosen:
                continue
            return self._registry_entry_call(module, member, key, pair.child_by_field_name("value"))
        return None

    def _registry_entry_call(self, module: str, member: str, key: str, value: SyntaxNode | None) -> _Called | None:
        label = _written(_receiver_expr_hint(value) or _UNTYPED)
        if label is None:
            return None
        how = "call_attr" if "." in label else "constructor"
        target = _as_called(self._callee(how, label, module, None, None, 0))
        return self._one_called((None, target), (module, member, key)) if target is not None else None

    def _given_def(self, fn: Node, owner: str | None) -> _Called | None:
        """The def, the class or the lambda that ``fn(...)`` gives back, whatever type is written for it."""
        return self._one_called(self._memo(self._given_defs, (fn.id, owner), (None,), self._gives_a_def, fn, owner), (fn.id, owner))

    def _gives_a_def(self, fn: Node, owner: str | None) -> tuple[_Called | None, ...]:
        self._note(fn.file_path)
        hints, scope = self._returned_hints(fn)
        around = owner or self._class_over(fn)
        with self._read_from(fn.file_path, fn.start_line or 0):
            return self._any_called(
                lambda hint=hint: self._def_itself(hint, fn.file_path, around, scope, 1) if hint is not None else None for hint in hints)

    def _any_called(self, parts: Iterable[Callable[[], _Called | None]]) -> tuple[_Called | None, ...]:
        """All that the call of a value may run that is one of several: each may be it (``_links``), and what they all give is certain."""
        answers = [self.ways.answers(part) for part in parts]
        found = tuple(dict.fromkeys(each for values, _ in answers for each in values))
        if not any(found):
            return (None,)
        self.ways.unsure = self.ways.unsure or any(unsure for _, unsure in answers)
        return found

    def _held_by_name(self, name: str, file_path: str, scope: dict[str, tuple[str, str]] | None) -> tuple[str, str] | None:
        """What a name of the scope holds. None for another name of a class, and for a def or a class of the module that something else binds,
        too (its decorators, ``if not ssl: Connection = Dummy``): these are looked up as names of the module."""
        held = (scope or {}).get(name)
        if held is None or held == ("classref", name):
            return None
        of_module = self.module_hints(file_path).get(name) == held
        return None if of_module and (held[0] == "classref" or (file_path, name) in self.same_file) else held

    def _held_by_attribute(self, owner: str, name: str, depth: int) -> tuple[str | None, Node | None, str | None]:
        """What the call of an attribute runs that is no method: ``self.make = outer()``, then ``self.make()``."""
        raw, where = self.attr_hint(owner, name)
        return self._callee_of((raw[0], raw[1]), where, owner, None, depth) if raw is not None else (None, None, owner)

    def _callee_on(
        self, owner: str, step: str, base: tuple[str, str], file_path: str, depth: int,
    ) -> tuple[str | None, Node | None, str | None]:
        """What ``x.step()`` runs, ``x`` being an object of ``owner`` with the hint ``base``."""
        method = self._method(owner, step, base, file_path)
        return (None, method, owner) if method is not None else self._held_by_attribute(owner, step, depth)

    def _callee_of(
        self, value: tuple[str, str], file_path: str, ctx_class: str | None, scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> tuple[str | None, Node | None, str | None]:
        """``_callee`` for the call of a value: ``make()()``, ``f()`` of a parameter or a variable. What comes out of it says the ``__call__`` of
        the type that is written for the value, before the def that it is."""
        steps = depth + 1 if value[0] != "fixture" else 0  # that is worked out by itself, however long the chain is that asks
        typed = self.called_value(value, file_path, ctx_class, scope, steps, by_type=True)
        is_method = typed is not None and typed[0].endswith(_CALL_METHOD)
        return self._as_callee(typed if is_method else self.called_value(value, file_path, ctx_class, scope, steps))

    def _as_callee(self, found: _Called | None) -> tuple[str | None, Node | None, str | None]:
        """What ``called_value`` finds as ``_callee`` says it."""
        if found is None:
            return None, None, None
        target, owner, _ = found
        if target == _NO_NODE or target.endswith(f":{NodeKind.CLASS}"):
            return target or owner, None, None
        return None, self.graph.get_node(target), owner

    def _called_part(self, parts: list[str], file_path: str) -> _Called | None:
        """``called_value`` of ``type[T] | C``: T, or ``__call__`` of C where it has one; each as possible when there are several."""
        found: list[_Called | None] = []
        for part in parts:
            cls = self.class_ref(part, file_path)
            if _is_type_of(part):
                found.append((cls, None, None) if cls is not None else None)  # None: a class from outside
            elif cls is not None and (method := self.lookup(cls, "__call__")) is not None:
                found.append((method, cls, None))
        return self.ways.take(found, unsure=len(found) > 1) if any(found) else None

    def _bound_method(
        self, hint: tuple[str, str], file_path: str, ctx_class: str | None, scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> _Called | None:
        """The method that ``a.b`` is, no property."""
        how, text = _as_chain(hint, scope)
        if how != "attr_of":
            return None
        step, base = _chain_parts(how, text)
        owner = self._chain_owner(base, file_path, ctx_class, scope, depth)
        method = self.lookup(owner, step) if owner is not None else None
        if method is None or _is_property(self.graph.get_node(method)):
            return None
        return method, owner, self.exact(base, file_path, ctx_class, scope, depth)

    def called_attribute(self, class_id: str, name: str, on: _Exact, own: bool, *, by_type: bool = False) -> _Called | None:
        """``called_value`` of the attribute ``name`` of a ``class_id`` object, of which ``on`` says ``exact``, or the class ``name``
        nested in it. ``own``: of the method's own object, where override dispatch links each class that the attribute may hold."""
        for cid in self._lineage(class_id):
            path, qualified, _ = cid.rsplit(":", 2)
            self._note(path)
            nested = _existing(self.graph, f"{path}:{qualified}.{name}:{NodeKind.CLASS}")
            if nested is not None:
                return nested, None, None
        raw, where = self.attr_hint(class_id, name)
        if raw is None or (own and raw[0] == "annotation" and _is_type_of(_normalized_union(raw[1]))):
            return None
        if (found := self.called_value((raw[0], raw[1]), where, class_id, by_type=by_type)) is None:
            return None
        target, cls, exact = found
        return target, cls, _unless_its_own(exact, on, class_id, name)

    def _name_origin(self, file_path: str, name: str) -> tuple[str, str] | None:
        """(module file, name there) of ``name`` bound in ``file_path`` by ``from m import name``. An import of a name
        with a node of its own (a constant) points at that node rather than at m's file, and one that m has from a library at that."""
        target = self.imports.get((file_path, name))
        if target is None or target.endswith((f":{NodeKind.FILE}", f":{NodeKind.EXTERNAL_MODULE}")):
            return self._imported_from(file_path, name)
        module, qualified, _ = target.rsplit(":", 2)
        return (module, qualified) if "." not in qualified else None

    def _value_origin(self, file_path: str, receiver: str) -> tuple[str, str] | None:
        """(module file, name there) of ``x`` imported by ``from m import x``, or of ``m.x`` for an imported module
        m (``shop.deps`` of an ``import shop.deps`` too)."""
        head, _, attr = receiver.rpartition(".")
        if not head:
            return self._name_origin(file_path, attr) if attr.isidentifier() else None
        module_id = self.imports.get((file_path, head)) or self.module_of(head, file_path)
        if module_id is None or not module_id.endswith(f":{NodeKind.FILE}"):
            return None
        return module_id.rsplit(":", 2)[0], attr

    def _imported_from(self, file_path: str, name: str) -> tuple[str, str] | None:
        """(module file, name there) of ``from m import x`` binding ``name`` in ``file_path``, else None."""
        chosen = self.imports.choice((file_path, name))
        for imp, original in self._naming_it(file_path, name):
            if chosen is None and imp.get("deferred"):
                continue  # another function's own
            if (chosen is None or chosen["module"] == _taken_from(imp)) and (module := self._import_target(file_path, imp)) is not None:
                return module, original
        source = self._star_source(file_path, name)
        return (source, name) if source is not None else None

    def _naming_it(self, file_path: str, name: str) -> Sequence[tuple[PyImport, str]]:
        """The imports of a file that call something ``name``, in source order, each with its name in the module, as
        ``imported_name`` says it. Sorted by name once a file: a file has a hundred imports, and thousands of names are asked for."""
        if file_path not in self._naming:
            naming = self._naming[file_path] = {}
            for imp in records(self.graph.get_node(_file_id(file_path))):
                own: dict[str, str] = {}
                for there, alias in imp.get("names") or ():
                    if there is not None:
                        own.setdefault(alias or there, there)
                for here, there in own.items():
                    naming.setdefault(here, []).append((imp, there))
        return self._naming[file_path].get(name, ())

    def _origin_when_asked(self, module_file: str, name: str) -> tuple[str, str] | None:
        """(module file, name there) of a value that the module gives for a name that it lacks (``_given_when_asked``)."""
        modules = {choice["module"] for choice in self._asked_for(module_file, name)}
        given = [
            (module, original) for imp, original in self._naming_it(module_file, name) if imp.get("deferred") and _taken_from(imp) in modules
            and (module := self._import_target(module_file, imp)) is not None
        ]
        return self.ways.take([*dict.fromkeys(given), None], unsure=True) if given else None

    def _import_target(self, file_path: str, imp: Mapping[str, Any]) -> str | None:
        """The repository file that an import of ``file_path`` takes its names from (its module File edge)."""
        module_path, dots = imp.get("module_path"), imp.get("dot_count") or 0
        if not module_path and dots:  # ``from . import app``: the package itself, whose link has its name
            folders = PurePosixPath(file_path).parents
            package = f"{folders[dots - 1] / '__init__.py'}" if dots <= len(folders) else ""
            return package if self.graph.get_node(f"{package}:__init__.py:{NodeKind.FILE}") is not None else None
        if self._imports_by_file is None:
            self._imports_by_file = {}
            for edge in import_edges(self.graph):
                self._imports_by_file.setdefault(edge.source_id.rsplit(":", 2)[0], []).append(edge)
        for edge in self._imports_by_file.get(file_path, ()):
            if (edge.metadata or {}).get("import_path") == module_path and edge.target_id.endswith(f":{NodeKind.FILE}"):
                return edge.target_id.rsplit(":", 2)[0]
        return None

    def class_object(self, receiver: str, file_path: str) -> str | None:
        """The class ``receiver`` names when it is the class object itself (``Cart.empty()``, ``cart.Cart.empty()``):
        one defined in ``file_path`` or imported there. A subscript or call receiver is no class object."""
        return self._named_class(receiver, file_path) if all(p.isidentifier() for p in receiver.split(".")) else None

    def is_class_object(self, hint: tuple[str, str], file_path: str, ctx_class: str | None, scope: dict[str, tuple[str, str]] | None) -> bool:
        """Whether a value is a class, no object of it: ``k = Cart``, or one whose type is ``type[Cart]``."""
        found = (scope or {}).get(hint[1], hint) if hint[0] == "name" else hint
        if found[0] in ("classref", "local_class"):
            return True
        texts, _ = self.ways.answers(lambda: self._declared_text(found, file_path, ctx_class, scope, 0)[0])
        members = [m for text in texts for m in (_union_members(_unwrap_optional(text)) if text else [""]) if m != "None"]
        return bool(members) and all(map(_is_type_of, members))

    def _named_class(self, ann: str, file_path: str, local: Mapping[str, str] | None = None) -> str | None:
        """The class one (non-union) type text names: ``C``, ``mod.C``, ``Optional[C]``, ``C[X]``."""
        name = _normalize_annotation(ann)
        if name is None:
            return None
        if local is not None:
            head, dot, tail = name.partition(".")
            if (owner := local.get(head)) is not None:
                return _existing(self.graph, f"{owner.rsplit(':', 1)[0]}.{tail}:{NodeKind.CLASS}") if dot else owner
        if "." in name:
            own = f"{file_path}:{name}:{NodeKind.CLASS}"  # ``Cart.Item``, a class nested in one of the file's
            if (file_path, name.split(".", 1)[0]) not in self.imports and self.graph.get_node(own) is not None:
                return own
            member = self.behind(self._dotted(name, file_path))
            return member if member is not None and member.endswith(f":{NodeKind.CLASS}") else None
        target = self.behind(self._bound_in(file_path, name) or self.star_member(file_path, name))
        return target if target is not None and target.endswith(f":{NodeKind.CLASS}") else None

    def _bound_in(self, file_path: str, name: str) -> str | None:
        """What an import, a def, a class or an assignment of the module binds as ``name``."""
        return self.imports.get((file_path, name)) or self.same_file.get((file_path, name)) or self.constant(file_path, name)

    @staticmethod
    def _called_by_name(base: tuple[str, str], step: str, scope: dict[str, tuple[str, str]] | None) -> str | None:
        """``shop.views.View`` of ``shop.views.View()``; None when it starts at a value of the scope, or not at a name."""
        written = _written(base)
        return f"{written}.{step}" if written is not None and written.partition(".")[0] not in (scope or {}) else None

    def _dotted(self, name: str, file_path: str) -> str | None:
        """What ``shop.views.View`` names: from the longest part that an import of the file binds (``import shop.views``, ``from shop
        import views``) on, step by step, a module's member, a module it imports or that lies in its folder, or a class nested in a class. The
        last of them can be another name for something (``behind``)."""
        parts = name.split(".")
        at = next((n for n in range(len(parts) - 1, 0, -1) if (file_path, ".".join(parts[:n])) in self.imports), 0)
        found = self.imports.get((file_path, ".".join(parts[:at]))) if at else self.constant(file_path, parts[0])
        for part in parts[at or 1:]:
            found = self.behind(found)  # ``impl = slow``, ``impl.View``
            if found is None:
                return None
            path, qualified, kind = found.rsplit(":", 2)
            if kind == NodeKind.FILE:
                imported = self.imports.get((path, part)) or ""
                found = self.module_member(found, part) or (imported if imported.endswith(f":{NodeKind.FILE}") else self._submodule(path, part))
            else:
                found = _existing(self.graph, f"{path}:{qualified}.{part}:{NodeKind.CLASS}") if kind == NodeKind.CLASS else None
        return found

    def module_of(self, name: str, file_path: str) -> str | None:
        """The module that ``shop.auth`` is where the file imports ``shop`` alone; None when it is something else."""
        found = self.behind(self._dotted(name, file_path)) if "." in name else None
        return found if found is not None and found.endswith(f":{NodeKind.FILE}") else None

    def _submodule(self, package: str, name: str) -> str | None:
        """The module ``name`` in the folder of ``package``, an ``__init__.py`` that does not bind the name itself: Python puts it there when
        any file loads it (``from .auth import Token`` in the package, too). Where none does, ``shop.auth`` is an error."""
        folder, _, file = package.rpartition("/")
        scope = read_module_scope(self.repo_path / package) if file == "__init__.py" and self.repo_path is not None else None
        if scope is None or name in scope.names or name in scope.imports or self._star_source(package, name) is not None:
            return None
        found = None
        for path in (f"{folder}/{name}.py", f"{folder}/{name}/__init__.py"):  # with both, Python takes the folder
            self._note(path)  # it can come later
            found = _existing(self.graph, f"{path}:{path.rpartition('/')[2]}:{NodeKind.FILE}") or found
        if found is None:
            return None
        module = found.rsplit(":", 2)[0]
        loader = self._loaders.get(module)
        self._note(loader or waits_for(module))
        return found if loader is not None else None

    @functools.cached_property
    def _loaders(self) -> dict[str, str]:
        return loaders(self.graph)

    def from_hint(
        self,
        hint: tuple[str, str],
        file_path: str,
        ctx_class: str | None = None,
        scope: dict[str, tuple[str, str]] | None = None,
        depth: int = 0,
    ) -> str | None:
        """The class a hint names, in ``file_path``'s scope. ``ctx_class`` is the enclosing class (for
        ``self``/``cls``/``Self``); ``scope`` types the head of ``x.m()`` hints. Unknown -> None.

        Each hint kind is one rule in ``_HINT_RULES``, after ``_as_chain``."""
        if depth > 4:
            return None
        hint = _as_chain(hint, scope)
        rule = self._HINT_RULES.get(hint[0])
        return rule(self, hint, file_path, ctx_class, scope, depth) if rule is not None else None

    def exact(
        self,
        hint: tuple[str, str],
        file_path: str,
        ctx_class: str | None = None,
        scope: dict[str, tuple[str, str]] | None = None,
        depth: int = 0,
        own: _Exact = None,
    ) -> _Exact:
        """Whether the code shows that a value is of the class ``from_hint`` gives and of none below it: a constructor made it,
        here or in the unannotated function or attribute that it comes from. None: no, its type is declared somewhere (a
        parameter, a field, a result, an element), and there an object of a subclass fits as well. Else yes, if no subclass has
        its own of the members named: ``shop.make()`` of a declared ``shop`` can run another ``make``. ``own``: the same of
        ``self``, for what a method of ``ctx_class`` returns."""
        if depth > 4:
            return None
        how, text = _as_chain(hint, scope)
        again = functools.partial(self.exact, file_path=file_path, ctx_class=ctx_class, scope=scope, depth=depth + 1, own=own)
        if how in ("classref", "local_class"):
            return _SURELY
        if how == "given":
            value, written = _options(hint)
            cls = self.from_hint(value, file_path, ctx_class, scope, depth)
            return again(value) if cls is not None and not self._below(cls, value, written, file_path) else None
        if how == "stepped":
            start, _, *steps = _options((how, text))
            made = [_bind_chain_names(step, lambda _: start) for step in steps]
            return self._all_exact([start, *made], file_path, ctx_class, scope, depth + 1, own)
        if how == "fixture":
            fixture = self._fixture(hint)
            return self._returns_exactly(fixture, self._class_around(fixture), None) if fixture is not None else None
        if how == "result":
            return self._returns_exactly(self.graph.get_node(text), ctx_class, own)
        if how == "above" or (how in ("name", "constructor") and text in ("self", "cls")):
            return own
        if how == "one_of":
            return self._all_exact(self._values((how, text), file_path, ctx_class, scope, depth), file_path, ctx_class, scope, depth + 1, own)
        if how == "await_of":
            return again(_unpack(text))
        if how == "handed":
            name, given = self._handed_on((how, text), file_path)
            return again(given[0]) if name != _GATHER else None
        if how == "name":
            found = self._name_hint(text, scope)
            return again(found) if found is not None else None
        if how == "called" or (how == "constructor" and scope and text in scope):
            value = _unpack(text) if how == "called" else self._held_by_name(text, file_path, scope)
            if value is None or value[0] == "classref":
                return None
            made, fn, of = self._callee_of(value, file_path, ctx_class, scope, depth)
            if made is not None:
                return _SURELY
            return self._returns_exactly(fn, of, _SURELY if of is None else None)
        if how in ("constructor", "call_attr"):
            if self.class_ref(text, file_path) is not None:
                return _SURELY
            _, fn, owner = self._callee(how, text, file_path, ctx_class, scope, depth)
            head = text.rpartition(".")[0]
            on = own if head in ("self", "cls") else _SURELY if owner is None or self.class_ref(head, file_path) is not None else None
            return self._returns_exactly(fn, owner, on)
        if how in _TAKES and (held := self._out_of((how, text), file_path, ctx_class, scope, depth)) is not None:
            return self.exact(*held, depth=depth + 1, own=own) if held[3] is not None else None  # another class may set the field anew
        if how in ("attr_of", "returns_of"):
            step, base = _chain_parts(how, text)
            owner = self._chain_owner(base, file_path, ctx_class, scope, depth)
            if owner is not None:
                on = own if base == ("name", "self") else again(base)
                if how == "attr_of":
                    return self.exact_attr(owner, step, on, depth)
                method = self._method(owner, step, base, file_path)
                if step in _ENTERS and (method is None or self._gives_itself(method, owner)):
                    return on
                return self._returns_exactly(method, owner, on)
            if how == "returns_of" and (name := self._called_by_name(base, step, scope)) is not None:
                return again(("call_attr", name))
        return None

    def exact_attr(self, owner: str, attr: str, on: _Exact, depth: int = 0) -> _Exact:
        """``exact`` of what the attribute holds. ``on``: the same of the object, whose class is ``owner`` or below."""
        raw, where = self.attr_hint(owner, attr)
        found = self.exact((raw[0], raw[1]), where, owner, depth=depth + 1, own=on) if raw is not None else None
        return _unless_its_own(found, on, owner, attr)

    def _returns_exactly(self, fn: Node | None, owner: str | None, on: _Exact) -> _Exact:
        """``exact`` of what ``fn(...)`` gives, called on an object or a class of which ``on`` says the same."""
        if fn is None:
            return None
        ret = self._return_type(fn)
        if ret:
            return on if _normalize_annotation(ret) in _SELF_TYPES or self._gives_its_own_type(fn, ret) else None
        found = self._memo(self._exact_cache, (fn.id, owner, on), None, self._returned_exactly, fn, owner, on)
        return _unless_its_own(found, on, owner, fn.name) if owner is not None else found

    def _returned_exactly(self, fn: Node, owner: str | None, own: _Exact) -> _Exact:
        hints, scope = self._returned_hints(fn)
        with self._read_from(fn.file_path, fn.start_line or 0):
            return self._all_exact(hints, fn.file_path, owner, scope, 1, own)

    def _all_exact(
        self, hints: Sequence[tuple[str, str] | None], file_path: str, ctx_class: str | None,
        scope: dict[str, tuple[str, str]] | None, depth: int, own: _Exact,
    ) -> _Exact:
        """``exact`` of a value that is one of several. Not where ``_the_one`` gives the class above the others: ``Base() if plain
        else Special()``."""
        # each value by itself, as in ``_the_one``: what they all may be together grows with the combinations
        known = {h: classes for h in hints if h is not None and (classes := [
            cls for cls in self.ways.answers(lambda h=h: self.from_hint(h, file_path, ctx_class, scope, depth))[0] if cls is not None])}
        classes = {cls for each in known.values() for cls in each}  # beside one that nobody can type the link is only possible, whatever is exact
        if not classes or (len(classes) > 1 and self._above_all(classes) is not None):
            return None
        found = [each for h in known for each in self.ways.answers(lambda h=h: self.exact(h, file_path, ctx_class, scope, depth, own))[0]]
        return _SURELY.union(*found) if None not in found else None  # type: ignore[union-attr, arg-type]

    def _fixture_rule(self, hint: tuple[str, str], *_: Any) -> str | None:
        """``fixture`` ``<name>|<function>``: the class of what the fixture that pytest finds for the function gives."""
        fixture = self._fixture(hint)
        if fixture is None:
            return None
        ret, owner = self._return_type(fixture), self._class_around(fixture)
        given = _element_type(ret) if ret and _yields(self._defs(fixture.file_path).get(fixture.start_line or 0)) else None
        return self.class_ref(given, fixture.file_path) if given else self._returns(fixture, owner)

    def fixtures_of(self, path: str, asking: Iterable[Node]) -> Iterator[Edge]:
        """A link from each test and fixture of the file to the fixtures that pytest runs for it, and to each that runs for all tests of a
        class, a file or a folder (``autouse=True``) one from the class, or the test file or ``conftest.py``, that holds it."""
        for holder, fixture in self.fixtures.always.get(path, ()):
            yield Edge(holder, fixture.id, EdgeType.CALLS, 1.0, _fixture_call(fixture))
        for node in asking:
            for name, always in self.fixtures.used_by(node, self._lineage, self._note):
                found, unsure = self.ways.answers(lambda node=node, name=name: self.fixtures.found(node, name, *self._how_to_look))
                for fixture in found:
                    if fixture is not None:
                        yield Edge(node.id, fixture.id, EdgeType.CALLS, 1.0 if always and not unsure else MAY_RUN, _fixture_call(node))

    def fixture(self, function: str, name: str) -> Node | None:
        """The fixture that pytest gives a function, by its id, as the parameter of that name."""
        return self._fixture(("fixture", f"{name}|{function}"))

    def _fixture(self, hint: tuple[str, str]) -> Node | None:
        name, _, asking = hint[1].partition("|")
        node = self.graph.get_node(asking)
        return self.fixtures.given(node, name, *self._how_to_look) if node is not None else None

    @property
    def _how_to_look(self) -> tuple[Callable[[str], list[str]], Callable[[str, str], str | None], Callable[[str], None]]:
        """For ``Fixtures``: the classes above one, what a name is by a file's imports, and who is told of the files that were read."""
        return self._lineage, lambda path, there: self.imports.get((path, there)) or self.star_member(path, there), self._note

    def _class_around(self, method: Node) -> str | None:
        around = f"{method.id.rsplit(':', 1)[0].rpartition('.')[0]}:{NodeKind.CLASS}"
        return around if method.kind == NodeKind.METHOD and self.graph.get_node(around) is not None else None

    @functools.cached_property
    def fixtures(self) -> Fixtures:
        return Fixtures(self.graph, self._source)

    def _result_rule(self, hint: tuple[str, str], file_path: str, ctx_class: str | None, *_: Any) -> str | None:
        """``result`` <node id>: what a property without a written type returns, asked on ``ctx_class``."""
        return self._returns(self.graph.get_node(hint[1]), ctx_class)

    def _annotation_rule(
        self, hint: tuple[str, str], file_path: str, ctx_class: str | None,
        scope: dict[str, tuple[str, str]] | None, _depth: int,
    ) -> str | None:
        """``x: T``: T, the enclosing class for ``Self``."""
        if ctx_class is not None and hint[1].strip("'\"") in _SELF_TYPES:
            return ctx_class
        return self.class_ref(hint[1], file_path, scope)

    def _checked_class_rule(
        self, hint: tuple[str, str], file_path: str, _ctx_class: str | None,
        scope: dict[str, tuple[str, str]] | None, _depth: int,
    ) -> str | None:
        members = hint[1].split(" | ")
        values = []
        unknown = False
        for member in members:
            cls = self._checked_class(member, file_path, scope)
            values.append(cls)
            if cls is None:
                outside = self._outside_type(member, file_path)
                if type(_library_type(outside)) is type:
                    self.beside.add(outside)
                else:
                    unknown = True
        if unknown:
            self._undecided()
        return self.ways.take(list(dict.fromkeys(values)), unsure=unknown)

    def _checked_class(
        self, name: str, file_path: str, scope: Mapping[str, tuple[str, str]] | None, *, nominal_only: bool = False,
    ) -> str | None:
        """A protocol declaration may explain the call without deciding whose implementation runs."""
        cls = self.class_ref(name, file_path, scope) if name else None
        node = self.graph.get_node(cls) if cls is not None else None
        if node is None:
            return None
        bases = (node.metadata or {}).get("base_classes", ())
        if any(self.typing_name(node.file_path, base.partition("[")[0]) == "Protocol" for base in bases):
            if nominal_only:
                return None
            self.beside.add(_PROTOCOL_CHECK)
        return cls

    def _classref_rule(self, hint: tuple[str, str], file_path: str, *_: Any) -> str | None:
        """The class object itself (``_Cart = Cart``)."""
        return self.class_ref(hint[1], file_path)

    def _local_class_rule(self, hint: tuple[str, str], *_: Any) -> str | None:
        """A class defined in an enclosing def (``local_class`` <node id>): its name is no module symbol."""
        return hint[1]

    def _call_rule(
        self, hint: tuple[str, str], file_path: str, ctx_class: str | None,
        scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> str | None:
        """``T(...)`` / ``a.f(...)``: the class constructed, else the callee's return type; ``f(...)`` of a name this
        scope declares: ``_declared_call``."""
        declared = scope.get(hint[1]) if scope and hint[0] == "constructor" else None
        if (made := self._declared_call(declared, file_path)) is not None:
            return made
        cls_id, fn, owner = self._callee(hint[0], hint[1], file_path, ctx_class, scope, depth)
        by_value = hint[0] == "constructor" and self._held_by_name(hint[1], file_path, scope) is not None
        return cls_id if cls_id is not None else self._gives_at_once(fn, owner) if by_value else self._returns(fn, owner)

    def _gives_at_once(self, fn: Node | None, owner: str | None) -> str | None:
        """What the call of a value gives before anybody awaits it: a coroutine has nothing of what the ``async def`` returns."""
        return None if fn is not None and fn.is_async else self._returns(fn, owner)

    def _declared_call(self, declared: tuple[str, str] | None, file_path: str) -> str | None:
        """What calling a name with this scope hint makes: the class C defined in an enclosing def (``local_class``:
        its name is no module symbol); the T of a name declared ``f: Callable[..., T]``."""
        if declared is None:
            return None
        if declared[0] == "local_class":
            return declared[1]
        ret = _callable_return(declared[1]) if declared[0] == "annotation" else None
        return self.class_ref(ret, file_path) if ret else None

    def _chain_rule(
        self, hint: tuple[str, str], file_path: str, ctx_class: str | None,
        scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> str | None:
        if hint[0] == "called":  # what it runs is kept, and ``exact`` asks for that, too: the class of the one is not how sure the other is
            return self._chain_class(*hint, file_path, ctx_class, scope, depth)
        return self._step(self._chain_class, None, hint, file_path, ctx_class, scope, depth)

    def _step(
        self, work: Callable[..., _T], pending: _T, hint: tuple[str, str], file_path: str, ctx_class: str | None,
        scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> _T:
        """One step of a chain, or a value given to a name with a written type, worked out once in a scope: the step after it asks for its class and for its text, and each of these asks
        for both of the step before. Kept, all that it may be is one question of the step after it (``_Ways``); else the choices of all
        steps multiply."""
        own = self.imports.own
        self._scopes[id(scope)] = scope  # as long as its steps are kept, no other scope has its id
        key = (work.__name__, *hint, file_path, ctx_class, id(scope), min(depth, 5), own.file_path, own.scope)  # from 5 on nothing follows a name
        asked = work.__name__, *hint, file_path, ctx_class, id(scope)  # a run may come to it in another depth
        return self._worked_out(self._steps, key, pending, work, *hint, file_path, ctx_class, scope, depth, asked=asked)

    def forget_steps(self) -> None:
        """What is kept of the scopes of one file helps no other."""
        self._steps.clear()
        self._scopes.clear()

    def _one_of_rule(
        self, hint: tuple[str, str], file_path: str, ctx_class: str | None,
        scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> str | None:
        """Several hints (``x = A() if c else b``): their class when they all name the same one."""
        parts = self._values(hint, file_path, ctx_class, scope, depth)
        self.beside.update(_built_in(part) for part in parts if part[0] in _BUILT_IN)
        return self._the_one(
            lambda part=part: self.from_hint(part, file_path, ctx_class, scope, depth)
            for part in parts if part[0] not in _BUILT_IN)

    def _handed_on(self, hint: tuple[str, str], file_path: str) -> tuple[str, list[tuple[str, str]]]:
        """Of a ``handed`` hint the full name of the function, if it is one of ``asyncio``'s, and the hints of its arguments; else "" and
        the call as any other."""
        plain, *given = _options(hint)
        name = self.outside_name(file_path, plain[1]) or ""
        return (name, given) if name in _HAND_ON or name == _GATHER else ("", [plain])

    def _handed_rule(
        self, hint: tuple[str, str], file_path: str, ctx_class: str | None,
        scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> str | None:
        """The call as any other: a task, a future and a list are no class of the project."""
        name, given = self._handed_on(hint, file_path)
        return self.from_hint(given[0], file_path, ctx_class, scope, depth) if not name else None

    def _gathered(
        self, hint: tuple[str, str], file_path: str, scope: dict[str, tuple[str, str]] | None, depth: int = 0,
    ) -> list[tuple[str, str]] | None:
        """The hints of the results that ``await asyncio.gather(...)`` gives in order, through names; None for any other value."""
        how, text = hint
        inner = self._name_hint(text, scope) if how == "name" else None
        if inner is not None and depth < 4:
            return self._gathered(inner, file_path, scope, depth + 1)
        base = _unpack(text) if how == "await_of" else None
        if base is not None and base[0] == "name":
            base = self._name_hint(base[1], scope)
        if base is None or base[0] != "handed":
            return None
        name, given = self._handed_on(base, file_path)
        if name != _GATHER:
            return None
        return [("each", _pack(("await_of", part[1]))) if part[0] == "each" else ("await_of", _pack(part)) for part in given]

    def _given_rule(
        self, hint: tuple[str, str], file_path: str, ctx_class: str | None,
        scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> str | None:
        """A value assigned to a parameter that has a written type: its own class, or where nobody can tell that the written one; and
        where that is a class below alone, as with ``x: Button`` after ``x = x.parent`` of a declared ``Widget``: x holds no other."""
        return self._step(self._given_class, None, hint, file_path, ctx_class, scope, depth)

    def _given_class(
        self, how: str, text: str, file_path: str, ctx_class: str | None,
        scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> str | None:
        value, written = _options((how, text))
        beside = set(self.beside)
        found = self.from_hint(value, file_path, ctx_class, scope, depth)
        if found is None:
            self.beside = beside
            if (builtin := self._builtin_type(value, file_path, ctx_class, scope, depth)) is not None:
                self.beside.add(builtin)
                return None
            return self.from_hint(written, file_path, ctx_class, scope, depth)
        below = self._below(found, value, written, file_path)
        return self.ways.take(below, unsure=len(below) > 1) if below else found

    def _given_text(
        self, how: str, text: str, file_path: str, ctx_class: str | None,
        scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> tuple[str | None, str]:
        """The declared type text of such a value: its own, or where it has none, or is a class above it, the written one."""
        value, written = _options((how, text))
        ann, where = self._declared_text(value, file_path, ctx_class, scope, depth)
        cls = self.from_hint(value, file_path, ctx_class, scope, depth)
        if (ann or cls is not None) and not (cls is not None and self._below(cls, value, written, file_path)):
            return ann, where
        return self._declared_text(written, file_path, ctx_class, scope, depth)

    def _stepped_rule(
        self, hint: tuple[str, str], file_path: str, ctx_class: str | None,
        scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> str | None:
        """A name with a written type that is set from itself on some of the ways: ``x = x.next()`` in a loop or under an ``if``. It holds
        what it started from, or what any of the steps makes of that, or of what a step made."""
        return self._step(self._stepped_class, None, hint, file_path, ctx_class, scope, depth)

    def _stepped_class(
        self, how: str, text: str, file_path: str, ctx_class: str | None,
        scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> str | None:
        start, written, *steps = _options((how, text))
        found, unsure = self.ways.answers(lambda: self.from_hint(start, file_path, ctx_class, scope, depth))
        classes = [cls for cls in found if cls is not None]
        for cls in classes:  # it grows, but no class comes twice
            for step in steps:
                value = _or_written(_bind_chain_names(step, lambda _, cls=cls: ("of_class", cls)), written)
                made, doubt = self.ways.answers(lambda value=value: self.from_hint(value, file_path, ctx_class, scope, depth))
                classes += [each for each in made if each is not None and each not in classes]
                unsure = unsure or doubt or None in made
        return self.ways.take(classes, unsure=unsure or len(classes) > 1) if classes else None

    def _checked_flow_rule(
        self, hint: tuple[str, str], file_path: str, ctx_class: str | None,
        scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> str | None:
        return self._step(self._checked_flow_class, None, hint, file_path, ctx_class, scope, depth)

    def _checked_flow_class(
        self, how: str, text: str, file_path: str, ctx_class: str | None,
        scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> str | None:
        """Propagate each possible class once through each assignment that reads it."""
        flow: list[_CheckedSlot] = json.loads(text)
        following: dict[int, list[tuple[int, tuple[str, str] | None]]] = defaultdict(list)
        known: list[set[str | None]] = [set() for _ in flow]
        work: list[tuple[int, str | None]] = []
        evaluated: dict[tuple[str, str], tuple[list[str | None], bool]] = {}

        def hold(slot: int, cls: str | None) -> None:
            if cls not in known[slot]:
                known[slot].add(cls)
                work.append((slot, cls))

        def read(slot: int, value: tuple[str, str] | None) -> None:
            if value is None:
                hold(slot, None)
                return
            if value not in evaluated:
                evaluated[value] = self.ways.each(lambda: self.from_hint(value, file_path, ctx_class, scope, depth))
            values, unsure = evaluated[value]
            for cls in values:
                hold(slot, cls)
            if unsure:
                hold(slot, None)

        for slot, (values, parents) in enumerate(flow):
            for value in values:
                read(slot, (value[0], value[1]) if value is not None else None)
            for parent, step in parents:
                following[parent].append((slot, (step[0], step[1]) if step is not None else None))
        while work:
            parent, cls = work.pop()
            for slot, step in following[parent]:
                if step is not None and cls is not None:
                    read(slot, _bind_chain_names(step, lambda _, cls=cls: ("of_class", cls)))
                else:
                    hold(slot, cls)
        classes = sorted(cls for cls in known[0] if cls is not None)
        if None in known[0]:
            self._undecided()
            return self.ways.take([*classes, None], unsure=bool(classes))
        return self.ways.take(classes, unsure=len(classes) > 1) if classes else None

    def _of_class_rule(self, hint: tuple[str, str], *_: Any) -> str | None:
        """An object of a class that is known already."""
        return hint[1]

    def _below(self, cls: str, value: tuple[str, str], written: tuple[str, str], file_path: str) -> list[str]:
        """The classes of a written type that stand below ``cls``, the class of ``value``. None where the type names ``cls`` itself, too
        (``Response | Json``), or where the value is made right here, ``Response()``. The type is only compared: what else it names, ``str``
        of ``str | Cart``, says nothing of the value."""
        outer = set(self.beside)
        found = self.type_classes(written[1], file_path) if written[0] == "annotation" else frozenset()
        self.beside = outer
        if cls in found or (value[0] == "constructor" and self.class_ref(value[1], file_path) == cls):
            return []
        return sorted(c for c in found if cls in self._certain_bases(c))

    def _builtin_type(
        self, value: tuple[str, str], file_path: str, ctx_class: str | None,
        scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> str | None:
        """The class of Python's own that a value is made of or declared to be: ``dict(x)``, ``text(x)`` of ``def text(x) -> str``, or of a
        ``def`` that returns a dict written out. None for any other, and for ``object``, which says nothing."""
        def own(name: str) -> str | None:
            return name if name != "object" and isinstance(getattr(builtins, name, None), type) else None

        if value[0] in _BUILT_IN:
            return _built_in(value)
        if value[0] == "constructor" and own(value[1]) is not None and not self.import_binds(file_path, value[1]):
            return value[1] if (file_path, value[1]) not in self.same_file and value[1] not in (scope or {}) else None
        fn, _ = self._called_def(value, file_path, ctx_class, scope, depth)
        if fn is None:
            return None
        ann = self._return_type(fn)
        if ann:
            members = [self._outside_type(m, fn.file_path) for m in _union_members(_unwrap_optional(ann)) if m != "None"]
            return next(iter(members), None) if all(own(m) is not None for m in members) else None
        hints, _ = self._returned_hints(fn)
        return _built_in(hints[0]) if hints and all(h is not None and h[0] in _BUILT_IN for h in hints) and hints[0] is not None else None

    def _values(
        self, one_of: tuple[str, str], file_path: str, ctx_class: str | None,
        scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> list[tuple[str, str]]:
        """The several values of ``one_of``; one that it is only when falsy (``a`` of ``a and b``) as ``_when_falsy`` says."""
        found: list[tuple[str, str]] = []
        for part in _options(one_of):
            found += [part] if part[0] != "falsy" else self._when_falsy(_unpack(part[1]), file_path, ctx_class, scope, depth)
        return found

    def _when_falsy(
        self, value: tuple[str, str], file_path: str, ctx_class: str | None,
        scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> list[tuple[str, str]]:
        """What a value is when it is falsy: nothing for an object that is made there of a class that never says that it is (``__bool__``,
        ``__len__``); itself for every other one of the project, as an object of a subclass fits a declared type and may say so; the type
        itself where it is no class of the project (an empty ``list``)."""
        if value[0] in _BUILT_IN:
            return [("builtin", _built_in(value))] if value[0] != "filled" else []  # a comprehension that holds something may be empty
        classes = [cls for cls in self.ways.answers(lambda: self.from_hint(value, file_path, ctx_class, scope, depth))[0] if cls is not None]
        if classes:
            exact = self.exact(value, file_path, ctx_class, scope, depth) == _SURELY
            return [value] if not exact or any(self._can_be_falsy(cls) for cls in classes) else []
        ann, where = self.ways.answers(lambda: self._declared_text(value, file_path, ctx_class, scope, depth))[0][0]
        members = [m for m in _union_members(_unwrap_optional(ann)) if m != "None"] if ann else []
        return [("builtin", self._outside_type(m, where)) for m in members] or [_UNTYPED]

    def _can_be_falsy(self, class_id: str) -> bool:
        """Whether an object of the class may have a truth of its own; so may one whose class has a base from outside."""
        lineage = [node for cid in self._lineage(class_id) if (node := self.graph.get_node(cid)) is not None]
        if any(self._names_its_truth(node) for node in lineage):
            return True
        outside = [self._outside_type(base, node.file_path) for node in lineage
                   for base in (node.metadata or {}).get("base_classes") or () if "=" not in base and self._base(node, base) is None]
        return any(_has_method(name, method) for name in outside if name != "object" for method in ("__bool__", "__len__"))

    def _names_its_truth(self, cls: Node) -> bool:
        """Whether the class's own text names ``__bool__`` or ``__len__``, or its file does so anywhere but in the ``def`` of another class:
        there it may be given to this one, in whatever way."""
        self._note(cls.file_path)
        written = self._defs(cls.file_path).get(cls.start_line or 0)
        return written is None or _TRUTH.search(written.text) is not None or _TRUTH_GIVEN.search(self._source(cls.file_path)) is not None

    def _applied_rule(
        self, hint: tuple[str, str], file_path: str, ctx_class: str | None,
        scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> str | None:
        """``d(...)(f)``, what a decorator factory's result makes of a def: the ``R`` of the ``Callable[..., R]``
        ``d(...)`` is declared to return, a union's one callable member (click's ``Union[Group, Callable[[F],
        Group]]``). Where that is written with a type that ``d`` takes (``cls: type[C]``), it is the class handed over."""
        packed, *given = hint[1].split(_GIVEN)
        made, where = self._made_text(_unpack(packed), file_path, ctx_class, scope, depth)
        if made is None:
            return None
        handed_over, cls = self._handed_over(_unpack(packed), given, made[1], file_path, ctx_class, scope, depth)
        return cls if handed_over else self.class_ref(made[1], where)

    def _made_text(
        self, factory: tuple[str, str], file_path: str, ctx_class: str | None,
        scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> tuple[tuple[str, str] | None, str]:
        """What ``d(...)`` takes and gives back when it is called, and the file it is written in: ``("[F]", "Group")``."""
        ann, where = self._declared_text(factory, file_path, ctx_class, scope, depth)
        made = [m for member in (_union_members(ann) if ann else ()) if (m := self._callable_parts(member, where))]
        return (made[0] if len(made) == 1 else None), where

    def _callable_parts(self, ann: str, file_path: str) -> tuple[str, str] | None:
        """``("[A, B]", "R")`` of ``Callable[[A, B], R]``, whatever ``R`` is: ``Command | Group``."""
        head, args = _written_with(ann)
        return (args[0], args[1]) if len(args) == 2 and self.typing_name(file_path, head) == "Callable" else None

    def _type_argument(self, ann: str, file_path: str) -> str | None:
        """``C`` of ``type[C]`` or ``Type[C] | None``: Python's own ``type``, or the one of ``typing``."""
        members = _union_members(ann)
        head, args = _written_with(members[0]) if len(members) == 1 else ("", [])
        if head == "type" and not self.import_binds(file_path, head) and (file_path, head) not in self.same_file:
            return args[0] if len(args) == 1 else None
        return args[0] if len(args) == 1 and self.typing_name(file_path, head) == "Type" else None

    def _handed_over(
        self, factory: tuple[str, str], given: list[str], made: str, file_path: str, ctx_class: str | None,
        scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> tuple[bool, str | None]:
        """Whether a parameter ``type[C]``, where ``C`` is what is made, has a value, handed over or by default, and which class that
        is; None for one that no name says."""
        fn = self._callee(*factory, file_path, ctx_class, scope, depth)[1] if factory[0] in ("constructor", "call_attr") else None
        names = {name: value for name, _, value in (each.partition("=") for each in given)}
        for place, (name, written, default) in self._parameters(fn) if fn is not None else ():
            taken = self._type_argument(written, fn.file_path) if fn is not None else None
            if fn is None or taken is None or taken not in _union_members(made) or self._named_class(taken, fn.file_path) is not None:
                continue
            value = names.get(name, names.get(str(place)))
            if value is not None or "*" in names:
                local = (scope or {}).get(value or "")
                known = local[1] if local is not None and local[0] == "local_class" else self.class_ref(value, file_path) if value else None
                return True, known
            return default not in ("", "None"), self.class_ref(default, fn.file_path) if default else None
        if fn is None or not made.isidentifier():
            return False, None
        by_an_argument = any(re.search(rf"\b{made}\b", written) for _, (_, written, _) in self._parameters(fn))
        return by_an_argument and self._is_type_variable(made, fn), None

    def _parameters(self, fn: Node) -> list[tuple[int | None, tuple[str, str, str]]]:
        """The place, None for one that is given by its name alone, and (name, written type, default) of each parameter that a call of
        ``fn`` fills; "" for what is not written."""
        func = self._defs(fn.file_path).get(fn.start_line or 0)
        found: list[tuple[int | None, tuple[str, str, str]]] = []
        place = -1 if fn.kind == NodeKind.METHOD and "@staticmethod" not in (fn.decorators or []) else 0  # its own object is not given
        by_place = True
        for each in func.child_by_field_name("parameters").named_children if func is not None else ():
            name = each.child_by_field_name("name") or (each.named_children[0] if each.type == "typed_parameter" else each)
            by_place = by_place and name.type not in ("list_splat_pattern", "keyword_separator")
            if name.type != "identifier":
                continue
            if place >= 0:
                written, default = (each.child_by_field_name(part) for part in ("type", "value"))
                parts = (name_text(part) if part is not None else "" for part in (name, written, default))
                found.append((place if by_place else None, (next(parts), next(parts), next(parts))))
            place += 1
        return found

    def _decorated_rule(
        self, hint: tuple[str, str], file_path: str, ctx_class: str | None,
        scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> str | None:
        """Several decorators: the outermost says what the name holds, or the next one, where it gives back what it gets
        (``def option(...) -> Callable[[F], F]``, ``def marked(f: F) -> F``)."""
        for layer in map(_unpack, hint[1].split(_LAYER)):
            if not self._gives_back(layer, file_path, ctx_class, scope, depth):
                return self.from_hint(layer, file_path, ctx_class, scope, depth + 1)
        return None

    def _gives_back(
        self, layer: tuple[str, str], file_path: str, ctx_class: str | None,
        scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> bool:
        """Whether a decorator takes and gives one type variable, and so the very thing that it gets."""
        how, text = _unpack(layer[1].split(_GIVEN)[0]) if layer[0] == "applied" else layer
        fn = self._callee(how, text, file_path, ctx_class, scope, depth)[1] if how in ("constructor", "call_attr") else None
        if fn is None:
            return False
        if layer[0] == "applied":
            made, _ = self._made_text((how, text), file_path, ctx_class, scope, depth)
            takes, gives = made if made is not None else ("", "")
        else:
            takes, gives = f"[{next((written for _, (_, written, _) in self._parameters(fn)), '')}]", (fn.metadata or {}).get("return_type") or ""
        return takes == f"[{gives}]" and self._is_type_variable(gives, fn)

    def _is_type_variable(self, name: str, fn: Node) -> bool:
        """Whether ``name`` is one where ``fn`` stands: ``F = TypeVar("F")`` in its module or imported there, or ``def fn[F](...)``."""
        func = self._defs(fn.file_path).get(fn.start_line or 0)
        own = func.child_by_field_name("type_parameters") if func is not None else None
        if own is not None and any(name_text(each).partition(":")[0].strip() == name for each in own.named_children):
            return True
        return any(there in self._type_variables(module) for module, there in self._origins((fn.file_path, name)))

    def _type_variables(self, file_path: str) -> dict[str, tuple[str, ...]]:
        """The type variables of a file, each with the type it is bound to, or with those that it is one of; none for any type. One that a
        def or a class declares (``def f[C: Command]()``) is there, too, where no other declares it otherwise."""
        if file_path not in self._type_variables_of:
            self._note(file_path)
            tree = cached_parse(Parser(PY_LANGUAGE), self._source(file_path))
            found: dict[str, tuple[str, ...]] = {}
            for definition in self._defs(file_path).values():
                declared = definition.child_by_field_name("type_parameters")
                for name, _, bound in (name_text(each).partition(":") for each in (declared.named_children if declared is not None else ())):
                    written = (bound.partition("=")[0].strip(),) if bound else ()
                    found[name.strip()] = written if found.get(name.strip(), written) == written else ()
            for statement in tree.root_node.named_children:
                assignment = statement.named_children[0] if statement.type == "expression_statement" else statement
                name, value = (assignment.child_by_field_name(side) for side in ("left", "right")) if assignment.type == "assignment" else (None, None)
                arguments = value.child_by_field_name("arguments") if value is not None and value.type == "call" else None
                if name is None or value is None or arguments is None:
                    continue
                if self.typing_name(file_path, name_text(value.child_by_field_name("function"))) == "TypeVar":
                    given = arguments.named_children
                    bounds = [a.child_by_field_name("value") for a in given if a.type == "keyword_argument" and name_text(a.child_by_field_name("name")) == "bound"]
                    found[name_text(name)] = tuple(map(name_text, bounds or [a for a in given[1:] if a.type not in ("keyword_argument", "comment")]))
            self._type_variables_of[file_path] = found
        return self._type_variables_of[file_path]

    def _elem_rule(
        self, hint: tuple[str, str], file_path: str, ctx_class: str | None,
        scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> str | None:
        """``for x in it``: the class of an element of ``it``'s declared type, through ``_element_text``; for a union,
        the one class every member's elements have (``Union[list[Text], Lines]`` with ``Lines`` iterating ``Text``)."""
        if (held := self._out_of(hint, file_path, ctx_class, scope, depth)) is not None:
            return self.from_hint(*held, depth=depth + 1)
        if (results := self._gathered(_unpack(hint[1]), file_path, scope)) is not None:
            each = [_unpack(result[1]) if result[0] == "each" else result for result in results]
            return self._the_one(lambda one=one: self.from_hint(one, file_path, ctx_class, scope, depth) for one in each)
        ann, where = self._declared_text(_unpack(hint[1]), file_path, ctx_class, scope, depth)
        members = _union_members(ann) if ann else ()
        return self._the_one(lambda m=m: self._text_class(*self._element_text(m, where)) for m in members)

    def _out_of(
        self, hint: tuple[str, str], file_path: str, ctx_class: str | None, scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> _Read | None:
        """What a step takes out of a list, a set or a dict that a name or a field holds (``xs[0]``, ``for x in box.by_name.values()``),
        with the file, the class and the scope to read it in; None where the code does not write out what is in it."""
        return self._step(self._held_there, None, hint, file_path, ctx_class, scope, depth) if hint[0] in _TAKES and depth <= 4 else None

    def _held_there(
        self, how: str, text: str, file_path: str, ctx_class: str | None, scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> _Read | None:
        step, bar, packed = ("", "", text) if how in _STEPLESS or how == "elem" else text.partition("|")
        base = _as_chain(_unpack(packed), scope)
        if base[0] == "name" and scope and base[1] in scope:
            base = _as_chain(scope[base[1]], scope)
        held: _Read | None = (base, file_path, ctx_class, scope)
        if base[0] == "attr_of":
            attr, of = _chain_parts(*base)
            owner = self._chain_owner(of, file_path, ctx_class, scope, depth)
            raw, where = self.attr_hint(owner, attr) if owner is not None else (None, file_path)
            held = ((raw[0], raw[1]), where, owner, None) if raw is not None else None
        elif base[0] in _TAKES:
            held = self._out_of(base, file_path, ctx_class, scope, depth + 1)
        if held is None:
            return None
        hint = held[0]
        taken = _taken((how, f"{step}{bar}{_pack(hint)}"))
        return (taken, held[1], held[2], held[3]) if taken is not None else None

    def _element_text(self, ann: str, file_path: str) -> tuple[str | None, str]:
        """The type text of an element of one (non-union) type, and its file: T of ``list[T]`` / ``Iterator[T]`` /
        ``tuple[T, ...]``, or of the ``Iterator[T]`` a project class's ``__iter__`` is declared to return."""
        item, where = _element_type(ann), file_path
        if item is None and (cls := self.class_ref(ann, file_path)) is not None:
            ret, where = self._return_text(self._method(cls, "__iter__"), file_path)
            item = _element_type(ret) if ret else None
        return (item, where) if item else (None, file_path)

    def _item_rule(
        self, hint: tuple[str, str], file_path: str, ctx_class: str | None,
        scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> str | None:
        """``a, b = t``: item ``index`` of ``t``'s declared ``tuple[...]`` (an annotation, an attribute's, a return's)."""
        if (held := self._out_of(hint, file_path, ctx_class, scope, depth)) is not None:
            return self.from_hint(*held, depth=depth + 1)
        index, packed = hint[1].split("|", 1)
        if (results := self._gathered(_unpack(packed), file_path, scope)) is not None:
            known = results[: int(index) + 1]  # a list that is spread before it gives any number of them
            is_there = len(known) > int(index) and all(result[0] != "each" for result in known)
            return self.from_hint(known[-1], file_path, ctx_class, scope, depth) if is_there else None
        ann, where = self._declared_text(_unpack(packed), file_path, ctx_class, scope, depth)
        item = _tuple_item(ann, int(index)) if ann else None
        return self.class_ref(item, where) if item else None

    def _call_item_rule(
        self, hint: tuple[str, str], file_path: str, ctx_class: str | None,
        scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> str | None:
        """``a, b = f()``: item ``index`` of f's ``tuple[...]`` return type (``Self``: its class)."""
        index, inner_how, inner_text = hint[1].split("|", 2)
        _, fn, owner = self._callee(inner_how, inner_text, file_path, ctx_class, scope, depth)
        item = _tuple_item(self._return_type(fn) or "", int(index)) if fn is not None else None
        if item is None or fn is None:
            return None
        if owner is not None and item.strip("'\"") in _SELF_TYPES:
            return owner
        return self.class_ref(item, fn.file_path)

    def ruled_out_classes(
        self, names: Iterable[str], file_path: str, scope: Mapping[str, tuple[str, str]] | None = None,
    ) -> tuple[list[str], list[str]]:
        """Each checked name that certainly refers to a project class, and the remaining names."""
        gone, unresolved = [], []
        for name in names:
            values, unsure = self.ways.answers(lambda name=name: self._checked_class(name, file_path, scope, nominal_only=True))
            if not unsure and values[0] is not None:
                gone.append(values[0])
            else:
                unresolved.append(name)
        return gone, unresolved

    def _not_instance_rule(
        self, hint: tuple[str, str], file_path: str, ctx_class: str | None,
        scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> str | None:
        """``not_instance`` ``C1,C2|<receiver>``: each class the receiver may be that is none of the Ci (nor a
        subclass of one): of its declared type's classes (``type_classes``), else of the class its hint names."""
        excluded, packed = hint[1].split("|", 1)
        gone, unresolved = self.ruled_out_classes(excluded.split(","), file_path, scope)
        left = []
        outer, self.beside = self.beside, set()
        classes = self._hint_classes(_unpack(packed), file_path, ctx_class, scope, depth)
        outside = {self._outside_type(name, file_path) for name in unresolved}
        self.beside = outer | (self.beside - outside)
        if not classes:
            self._undecided()
        unsure = False
        for cls in sorted(classes):
            excludes, doubt = self.ways.answers(lambda cls=cls: any(self._is_subclass(cls, g) for g in gone))
            unsure = unsure or doubt
            left += [cls] if False in excludes else []
        if unsure:
            return self.ways.take([*left, None], unsure=True)
        return self.ways.take(left, unsure=False) if left else None

    def _hint_classes(
        self, hint: tuple[str, str], file_path: str, ctx_class: str | None,
        scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> frozenset[str]:
        """Every class a hinted value may be: its declared type's (``type_classes``), else the one its hint names."""
        if hint[0] == "checked_class":
            found, _ = self.ways.each(lambda: self.from_hint(hint, file_path, ctx_class, scope, depth + 1))
            return frozenset(cls for cls in found if cls is not None)
        ann, where = self._declared_text(hint, file_path, ctx_class, scope, depth + 1)
        declared = self.type_classes(ann, where, scope if where == file_path else None) if ann else frozenset()
        found = self.from_hint(hint, file_path, ctx_class, scope, depth + 1) if not declared else None
        return declared or (frozenset({found}) if found is not None else frozenset())

    def _is_subclass(self, class_id: str, base_id: str) -> bool:
        order, _ = self._search_order(class_id)
        return base_id in self._certain_bases(class_id) or self.ways.take([True, False] if base_id in order else [False], unsure=base_id in order)

    def _chain_class(
        self, how: str, text: str, file_path: str, ctx_class: str | None,
        scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> str | None:
        """The class of a receiver chain (``_receiver_expr_hint``): the head name's type in ``scope``, then per
        step the attribute's or typed property's type, the method's return type, or ``_item_class``."""
        if how == "name":
            if text in ("self", "cls"):
                return ctx_class
            found = self._name_hint(text, scope)
            return self.from_hint(found, file_path, ctx_class, scope, depth + 1) if found else None
        step, base = _chain_parts(how, text)
        if how == "called":
            made, fn, of = self._callee_of(base, file_path, ctx_class, scope, depth)
            return made or self._gives_at_once(fn, of)
        if how == "await_of":
            if base[0] == "returns_of" and _chain_parts(*base)[0] == "__aenter__":  # as ``async with`` does, which awaits it, too
                return self._chain_class(*base, file_path, ctx_class, scope, depth)
            fn, made_on = self._awaited_def(base, file_path, ctx_class, scope, depth)
            if fn is not None:
                return self._returns(fn, made_on)
            return self._text_class(*self._awaitable_text(base, file_path, ctx_class, scope, depth))
        if how == "slice_of":  # ``x[i:j]`` is the sliced list or sequence itself: a builtin, never a project class
            return None
        owner = self._chain_owner(base, file_path, ctx_class, scope, depth - (step in _ENTERS))
        if owner is None and (held := self._out_of((how, text), file_path, ctx_class, scope, depth)) is not None:
            return self.from_hint(*held, depth=depth + 1)
        if how == "item_of":
            return self._item_class(owner, base, file_path, ctx_class, scope, depth)
        if step in _ENTERS and how == "returns_of":
            return self._entered_class(owner, step, base, file_path, ctx_class, scope, depth)
        if owner is None and how == "returns_of" and (name := self._called_by_name(base, step, scope)) is not None:
            made, fn, of = self._callee("call_attr", name, file_path, ctx_class, scope, depth)
            if made is not None or fn is not None:
                return made or self._returns(fn, of)
        if owner is None and how == "returns_of" and step == "result":  # of a task or a future: what awaiting it gives
            return self._chain_class("await_of", _pack(base), file_path, ctx_class, scope, depth)
        if owner is None:  # no project class: ``d.get(k)`` of a declared ``dict[K, V]`` still has a type
            return self._text_class(*self._container_call_text(how, step, base, file_path, ctx_class, scope, depth))
        if how == "attr_of":
            return self.attr_type(owner, step)
        made, fn, of = self._callee_on(owner, step, base, file_path, depth)
        return made or self._returns(fn, of)

    def _item_class(
        self, owner: str | None, base: tuple[str, str], file_path: str, ctx_class: str | None,
        scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> str | None:
        """``x[k]``: the return type of ``__getitem__`` on x's class, else the item type of x's declared
        ``list[T]`` / ``dict[K, V]``."""
        getitem = self._method(owner, "__getitem__") if owner is not None else None
        if getitem is not None:
            return self._returns(getitem, owner)
        item, where = self._declared_item(base, file_path, ctx_class, scope, depth)
        return self.class_ref(item, where) if item else None

    def _item_text(
        self, owner: str | None, base: tuple[str, str], file_path: str, ctx_class: str | None,
        scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> tuple[str | None, str]:
        """The type text of ``x[k]``, read as ``_item_class`` reads its class: the return annotation of
        ``__getitem__`` on x's class, else the item type of x's declared container."""
        getitem = self._method(owner, "__getitem__") if owner is not None else None
        return self._return_text(getitem, file_path) if getitem else self._declared_item(base, file_path, ctx_class, scope, depth)

    def _declared_item(
        self, base: tuple[str, str], file_path: str, ctx_class: str | None,
        scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> tuple[str | None, str]:
        """The type text of ``x[k]`` read from x's declared ``list[T]`` / ``dict[K, V]`` / ``tuple[T, ...]``."""
        ann, where = self._declared_text(base, file_path, ctx_class, scope, depth + 1)
        item = _subscript_type(ann) if ann else None
        return (item, where) if item else (None, file_path)

    def module_member(self, module_id: str | None, name: str) -> str | None:
        """``m.<name>`` for the module ``module_id`` (``_module_member``), its file noted: a re-export there decides."""
        if module_id is None:
            return None
        module_file = module_id.rsplit(":", 2)[0]
        self._note(module_file)
        found = _module_member(module_id, name, self.same_file, self.imports) or self.star_member(module_file, name)
        if found is None and module_id.endswith(f":{NodeKind.FILE}"):
            found = self.constant(module_file, name) or self._given_when_asked(module_file, name)
        return found

    def _given_when_asked(self, module_file: str, name: str) -> str | None:
        """What the module gives for a name that it lacks. Possible, never certain: the name that it is asked for decides there."""
        given = list(dict.fromkeys(choice["target"] for choice in self._asked_for(module_file, name) if choice["target"] is not None))
        return self.ways.take([*given, None], unsure=True) if given else None

    def _asked_for(self, module_file: str, name: str) -> list[ImportChoice]:
        """What the module's own ``__getattr__`` (PEP 562), or a function of the file that this one calls, imports under the name."""
        asked = self.graph.get_node(f"{module_file}:__getattr__:{NodeKind.FUNCTION}")
        body = self._defs(module_file).get(asked.start_line or 0) if asked is not None else None
        called = [n.child_by_field_name("function") for n in _scope_nodes(body, ("call",))] if body is not None else []
        names = ["__getattr__", *sorted({name_text(f) for f in called if f is not None and f.type == "identifier"})] if body is not None else []
        seen = [self.own_imports.seen_from(f"{module_file}:{each}:{NodeKind.FUNCTION}").names.get(name, ()) for each in names]
        return [choice for choices in seen for choice in choices]

    def at_path(self, path: str) -> str | None:
        """The definition at a path, found as ``pkgutil.resolve_name`` finds it: the modules as far as there are any, or exactly
        the one before a colon, then attributes. Every place where a module of the path may stand is a file read: one that
        appears there decides."""
        before, colon, _ = path.partition(":")
        parts = path.replace(":", ".").split(".")
        module = None
        for n in [before.count(".") + 1] if colon else range(1, len(parts)):
            places = self._module_files.places(".".join(parts[:n]))
            for place in places:
                self._note(place)
            found = next((place for place in places if self.graph.get_node(_file_id(place)) is not None), None)
            if found is not None:
                module = (found, n)
        if module is None:
            return None
        file_path, n = module
        target = self.module_member(_file_id(file_path), parts[n])
        for name in parts[n + 1:]:
            if target is None or not target.endswith(f":{NodeKind.CLASS}"):
                return None
            target = self.lookup(target, name)
        return target

    def star_member(self, file_path: str, name: str) -> str | None:
        """The def, class or constant a star import binds as ``name`` in ``file_path``."""
        source = self._star_source(file_path, name)
        if source is None:
            return None
        return self.same_file.get((source, name)) or self.imports.get((source, name)) or self.constant(source, name)

    def constant(self, file_path: str, name: str) -> str | None:
        """The constant ``name`` of a module, unless a star import after it takes the name over."""
        found = _existing(self.graph, f"{file_path}:{name}:{NodeKind.CONSTANT}")
        return found if found is not None and self._star_source(file_path, name) in (None, file_path) else None

    @functools.cached_property
    def named(self) -> _Named:
        """What anything of the repository is called, where it stands and where it is imported."""
        alone = {n.name.rpartition(".")[2] for n in self.graph.iter_nodes() if n.kind in _USED and n.kind != NodeKind.METHOD}
        alone |= {name for _, name in self.imports} | self.own_imports.every_name() | self.names_of_variables
        members = {n.name for n in self.graph.iter_nodes() if n.kind in (NodeKind.METHOD, NodeKind.FIELD)}
        return _Named(frozenset(name.encode() for name in alone), frozenset(name.encode() for name in alone | members))

    def is_bound_again(self, constant: str) -> bool:
        """An import binds the name, too: which of the two runs no type can say."""
        path, name, _ = constant.rsplit(":", 2)
        return self.imports.is_bound_again((path, name))

    def behind(self, target: str | None) -> str | None:
        """What a constant is another name for (``Old = Order``, ``insert = models.add``), through further ones: a class, a function, a
        method or a module; ``target`` itself when it is no constant. None: it holds something else."""
        if target is None or not target.endswith(f":{NodeKind.CONSTANT}"):
            return target
        return self._memo(self._behind_cache, target, None, self._behind, target)

    def _behind(self, constant: str) -> str | None:
        path, name, _ = constant.rsplit(":", 2)
        self._note(path)
        alias = self._aliases_of(path).get(name)
        values, sure = alias.held_later() if alias is not None else ([], True)
        found = []
        for value, *_ in _by_their_words(values):
            how = "constructor" if value.type == "identifier" else "call_attr"
            cls, fn, _ = self._callee(how, name_text(value), path, None, self.module_hints(path), 0)  # ``save = store.save``, too
            found.append(cls if cls is not None else fn.id if fn is not None else self.module_bound(path, name_text(value)))
        if self.is_bound_again(constant):
            sure = False
            found.insert(0, self.behind(self.imports.imported((path, name))))
        return self.ways.take(found, unsure=not sure) if found else None

    def module_bound(self, file_path: str, name: str) -> str | None:
        """The module that a name of the file is: one that it imports, or one behind another name (``impl = slow``)."""
        found = self.behind(self.imports.get((file_path, name)) or self.constant(file_path, name))
        return found if found is not None and found.endswith(f":{NodeKind.FILE}") else self.module_of(name, file_path)

    def _aliases_of(self, file_path: str) -> dict[str, _Alias]:
        if file_path not in self._module_names:
            tree = cached_parse(Parser(PY_LANGUAGE), self._source(file_path))
            self._module_names[file_path] = {} if tree.root_node.has_error else _module_aliases(tree.root_node)
        return self._module_names[file_path]

    def _star_source(self, file_path: str, name: str) -> str | None:
        """The module whose own statement binds the ``name`` that a star import brings into ``file_path``. The last
        star import that has it wins; for a name the file binds itself, only those after that."""
        if file_path not in self._module_files.with_stars:
            return None
        return self._memo(self._star_cache, (file_path, name), None, self._find_star_source, file_path, name)

    def ways_to(self, file_path: str, name: str) -> list[tuple[str, str] | None]:
        """What may have bound the name of a variable last: None for the file's own statement, else the file and the name there that an import
        takes; both empty for one that leads to no file of the graph (``from ._version import version``, which a build writes)."""
        own: list[tuple[str, str] | None] = [None]
        if file_path not in self._module_files.with_stars and not self.import_binds(file_path, name):
            return own
        return self._memo(self._ways_cache, (file_path, name), own, self._find_ways_to, file_path, name)

    def _find_ways_to(self, file_path: str, name: str) -> list[tuple[str, str] | None]:
        if file_path not in self._binders:
            try:
                self._binders[file_path] = Binders(python_tree(self._source(file_path)))
            except (SyntaxError, ValueError):
                self._binders[file_path] = None
        binders = self._binders[file_path]
        if binders is None:
            return [None]
        found: list[tuple[str, str] | None] = []
        for source, runs in binders.ways_to(name):
            way = None
            if source is not None:
                dots, module, there = source
                at = self._module_files.find(file_path, dots, module)
                if there == "*" and at is not None:
                    if (at := self._from_stars(file_path, [(dots, module)], name)) is None:
                        continue  # it lacks the name
                    there = name
                elif at is None:
                    if there == "*" and not dots and not _library_may_give(module, name):
                        continue
                    runs = runs and there != "*"
                way = (at, there) if at is not None else ("", "")
            found += [way] if way not in found else []
            if runs:
                break
        return found or [None]

    def _find_star_source(self, file_path: str, name: str) -> str | None:
        scope = self._scope(file_path)
        if scope is None:
            return None
        stars = scope.after.get(name, ()) if self._own_name(file_path, scope, name) else scope.stars
        return self._from_stars(file_path, stars, name)

    def _own_name(self, file_path: str, scope: ModuleScope, name: str) -> bool:
        return name in scope.names or name in scope.imports or self.imports.is_choice((file_path, name))

    def _from_stars(self, file_path: str, stars: Sequence[tuple[int, str]], name: str) -> str | None:
        """The module whose own statement binds the ``name`` that these star imports of the file bring."""
        todo, seen = self._giving(file_path, stars, name), {file_path}
        while todo:
            here = todo.pop()
            scope = self._scope(here)
            if here in seen or scope is None:
                continue
            seen.add(here)
            if self._own_name(here, scope, name):
                return self._star_source(here, name) or here
            todo += self._giving(here, scope.stars, name)
        return None

    def _giving(self, file_path: str, stars: Sequence[tuple[int, str]], name: str) -> list[str]:
        """The modules of these star imports that hand ``name`` on; the last one is the one that counts."""
        found = []
        for dots, module in stars:
            source = self._module_files.find(file_path, dots, module)
            if source is None:
                continue
            self._note(source)
            inner = self._scope(source)
            if inner is not None and inner.gives(name):
                found.append(source)
        return found

    def is_replaced(self, target: str, asking: str) -> bool:
        """Whether another module than ``asking`` has the definition from a star import and then binds its name to something else.
        There pyrefly's reports name the star's still (``exports()`` puts the stars last, wherever they stand); Python takes the
        last statement, and what that binds is found by our own rules."""
        _, name, _ = target.rsplit(":", 2)
        for module in self._replacing.get(name, ()):
            scope = self._scope(module)
            source = self._from_stars(module, scope.stars[: scope.replaced[name]], name) if scope is not None and module != asking else None
            if source is not None and target in (self.same_file.get((source, name)), self.imports.get((source, name))):
                self._note(module)
                return True
        return False

    @functools.cached_property
    def _replacing(self) -> dict[str, list[str]]:
        """Name -> the modules that bind it after a star import."""
        out: dict[str, list[str]] = {}
        for file_path in sorted(self._module_files.with_stars):
            for name in scope.replaced if (scope := self._scope(file_path)) is not None else ():
                out.setdefault(name, []).append(file_path)
        return out

    def _scope(self, file_path: str) -> ModuleScope | None:
        if file_path not in self._module_scopes:
            self._module_scopes[file_path] = read_module_scope(self.repo_path / file_path) if self.repo_path is not None else None
        return self._module_scopes[file_path]

    def _method(self, owner: str, name: str, on: tuple[str, str] | None = None, file_path: str = "") -> Node | None:
        """``name`` as an object of ``owner`` has it. ``on``: the hint of what it is taken from, in ``file_path``; from ``super()`` it is
        that of the classes after the one that says ``super()``, from ``Base.name(self)`` that of ``Base``."""
        if on is not None and on[0] == "above":
            around, _, base = on[1].partition("|")
            named = self.class_ref(base, file_path) if base else None
            found = self.lookup(named, name) if named is not None else None if base else self.lookup_bases(f"{file_path}:{around}:{NodeKind.CLASS}", name)
            return self.graph.get_node(found or "")
        return self.graph.get_node(self.lookup(owner, name) or "")

    @staticmethod
    def _name_hint(name: str, scope: dict[str, tuple[str, str]] | None) -> tuple[str, str] | None:
        """The scope hint of a chain's head name. None for ``self``/``cls`` (the enclosing class), an unknown
        name, and a class object (``Cart.first`` is the property object, not a ``Line``)."""
        found = (scope or {}).get(name) if name not in ("self", "cls") else None
        return found if found is not None and found[0] != "classref" else None

    def _declared_text(
        self, hint: tuple[str, str], file_path: str, ctx_class: str | None,
        scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> tuple[str | None, str]:
        """The declared type text behind a hint, and the file it is to be read in: an annotation,
        a callee's return annotation, or an attribute's annotation (``self.<attr>``, a chain's last step)."""
        how, text = _as_chain(hint, scope)
        if how == "annotation":
            return text, file_path
        if how in _TAKES and (held := self._out_of((how, text), file_path, ctx_class, scope, depth)) is not None:
            return self._declared_text(*held, depth=depth + 1)
        if how == "elem":  # an element of one declared type (a union's members may have different elements)
            ann, where = self._declared_text(_unpack(text), file_path, ctx_class, scope, depth + 1)
            members = _union_members(ann) if ann else []
            return self._element_text(members[0], where) if len(members) == 1 else (None, file_path)
        if how in _CHAIN_HOWS:
            return self._step(self._chain_declared_text, (None, file_path), (how, text), file_path, ctx_class, scope, depth)
        if how in ("constructor", "call_attr"):
            _, fn, _ = self._callee(how, text, file_path, ctx_class, scope, depth)
            return self._return_text(fn, file_path)
        if how == "handed":
            name, given = self._handed_on(hint, file_path)
            return self._declared_text(given[0], file_path, ctx_class, scope, depth) if name != _GATHER else (None, file_path)
        if how == "given":
            return self._step(self._given_text, (None, file_path), (how, text), file_path, ctx_class, scope, depth)
        if how == "stepped":
            return self._declared_text(_options(hint)[0], file_path, ctx_class, scope, depth)
        if how == "one_of":  # each text that one of them is declared with
            found = [
                self.ways.answers(lambda part=part: self._declared_text(part, file_path, ctx_class, scope, depth))
                for part in _options(hint) if part[0] not in ("builtin", "holding", "falsy")
            ]
            texts = list(dict.fromkeys(text for texts, _ in found for text in texts))
            if texts:
                return self.ways.take(texts, unsure=any(unsure for _, unsure in found))  # several may name the same class
        return None, file_path

    def _chain_declared_text(
        self, how: str, text: str, file_path: str, ctx_class: str | None,
        scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> tuple[str | None, str]:
        """``_declared_text`` of a chain: the head name's own hint, or the last step's declared attribute,
        return or item type text (``cart.lines`` -> ``list[Line]``, ``rows[-1]`` -> ``tuple[A, B]``)."""
        if how == "name":
            found = self._name_hint(text, scope)
            return self._declared_text(found, file_path, ctx_class, scope, depth + 1) if found and depth < 4 else (None, file_path)
        step, base = _chain_parts(how, text)
        if how == "called":
            return self._return_text(self._callee_of(base, file_path, ctx_class, scope, depth)[1], file_path)
        if how == "await_of":
            fn, _ = self._awaited_def(base, file_path, ctx_class, scope, depth)
            if fn is not None:
                return self._return_text(fn, file_path)
            return self._awaitable_text(base, file_path, ctx_class, scope, depth)
        if how == "item_of" or how in _STEPLESS:
            return self._subscripted_text(how, base, file_path, ctx_class, scope, depth)
        owner = self._chain_owner(base, file_path, ctx_class, scope, depth - (step in _ENTERS))
        if owner is None:
            return self._container_call_text(how, step, base, file_path, ctx_class, scope, depth)
        if how == "attr_of":
            raw, where = self.attr_hint(owner, step)
            if raw is None or depth >= 4:
                return None, file_path
            return self._declared_text((raw[0], raw[1]), where, owner, None, depth + 1)
        return self._return_text(self._callee_on(owner, step, base, file_path, depth)[1], file_path)

    def _awaited_def(
        self, hint: tuple[str, str], file_path: str, ctx_class: str | None,
        scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> tuple[Node | None, str | None]:
        """The ``async def`` whose coroutine ``hint`` is, and the class it is called on: awaiting it gives what the def
        returns. (None, None) for any other value."""
        fn, owner = self._called_def(hint, file_path, ctx_class, scope, depth)
        return (fn, owner) if fn is not None and fn.is_async else (None, None)

    def _called_def(
        self, hint: tuple[str, str], file_path: str, ctx_class: str | None,
        scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> tuple[Node | None, str | None]:
        """The def whose call made ``hint``'s value, and the class it is called on: ``f(...)``, ``a.b.f(...)``, or a
        name that holds one (``task = a.f()``)."""
        how, text = _as_chain(hint, scope)
        if how == "name":
            found = self._name_hint(text, scope)
            return self._called_def(found, file_path, ctx_class, scope, depth + 1) if found and depth < 4 else (None, None)
        if how == "given":
            return self._called_def(_options(hint)[0], file_path, ctx_class, scope, depth)
        if how == "handed":
            name, given = self._handed_on(hint, file_path)
            return self._called_def(given[0], file_path, ctx_class, scope, depth) if name != _GATHER else (None, None)
        if how in ("constructor", "call_attr"):
            return self._callee(how, text, file_path, ctx_class, scope, depth)[1:]
        if how == "called":
            return self._callee_of(_unpack(text), file_path, ctx_class, scope, depth)[1:]
        if how != "returns_of":
            return None, None
        step, base = _chain_parts(how, text)
        owner = self._chain_owner(base, file_path, ctx_class, scope, depth - (step in _ENTERS))
        return self._callee_on(owner, step, base, file_path, depth)[1:] if owner is not None else (None, None)

    def _awaitable_text(
        self, hint: tuple[str, str], file_path: str, ctx_class: str | None,
        scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> tuple[str | None, str]:
        """``await x`` of an x declared ``Awaitable[T]`` (``_awaited_type``): T, and the file to read it in."""
        ann, where = self._declared_text(hint, file_path, ctx_class, scope, depth + 1)
        return (_awaited_type(ann, functools.partial(self.outside_name, where)) if ann else None, where)

    def _entered_class(
        self, owner: str | None, step: str, base: tuple[str, str], file_path: str, ctx_class: str | None,
        scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> str | None:
        """What entering a value gives. The class ``owner`` itself where the body of its ``step`` (``__enter__``, ``__aenter__``) returns
        ``self``, whatever is written (``-> Any``, ``-> "Base"``), and where the project does not hold it (a base's outside); otherwise what
        is written, else what the body gives. No class: ``_entered_text``, or what a ``@contextmanager`` without a
        written type yields."""
        if owner is not None:
            method = self._method(owner, step, base, file_path)
            if method is None or self._gives_itself(method, owner):
                return owner
            return self._returns(method, owner) or self._body_gives(method, owner)
        fn, on = self._called_def(base, file_path, ctx_class, scope, depth)
        if fn is None or not self._makes_a_manager(fn):
            return self._text_class(*self._entered_text(base, file_path, ctx_class, scope, depth))
        ret = self._return_type(fn)
        if ret is None:
            return self._memo(self._yielded_cache, (fn.id, on), None, self._yielded, fn, on)
        given = _element_type(ret)
        return on if given is not None and given.strip("'\"") in _SELF_TYPES else self._text_class(given, fn.file_path)

    def _entered_text(
        self, base: tuple[str, str], file_path: str, ctx_class: str | None,
        scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> tuple[str | None, str]:
        """The type text of what entering a value of no project class gives, and its file: T of the ``Iterator[T]`` that a
        ``@contextmanager`` is declared to return, and of a value declared ``ContextManager[T]``."""
        fn, _ = self._called_def(base, file_path, ctx_class, scope, depth)
        if fn is not None and self._makes_a_manager(fn):
            return _element_type(self._return_type(fn) or ""), fn.file_path
        ann, where = self._declared_text(base, file_path, ctx_class, scope, depth + 1)
        return (_entered_type(ann, functools.partial(self.outside_name, where)) if ann else None), where

    def _makes_a_manager(self, fn: Node) -> bool:
        return any(self.outside_name(fn.file_path, d.lstrip("@").split("(")[0].strip()) in _MAKE_MANAGERS for d in fn.decorators or ())

    def _yielded(self, fn: Node, owner: str | None) -> str | None:
        hints, scope = self._returned_hints(fn, yields=True)
        yielded = _one_of(hints)
        return self.from_hint(yielded, fn.file_path, ctx_class=owner, scope=scope, depth=1) if yielded is not None else None

    def outside_name(self, file_path: str, written: str) -> str | None:
        """The full name of what ``written`` (``Later``, ``abc.Awaitable``) is by the absolute imports of ``file_path``
        (``collections.abc.Awaitable``); None for a name that none of them binds."""
        node = self.graph.get_node(_file_id(file_path))
        head, dot, rest = written.partition(".")
        stars = []
        for imp in ((node.metadata or {}).get("py_imports") if node is not None else None) or ():
            module = imp.get("module_path") or ""
            if imp.get("dot_count") or not module:
                continue
            if imp.get("is_star"):
                stars.append(module)
            elif imp.get("style") != "import":
                if (original := imported_name(imp, head)) is not None:
                    return f"{module}.{original}{dot}{rest}"
            elif head in bound_by_record(imp):  # ``import a.b as x`` binds a.b, ``import a.b`` a
                return f"{module if imp.get('names') else head}{dot}{rest}"
        source = next((module for module in stars if hasattr(sys.modules.get(module), head)), None)
        return f"{source}.{written}" if source is not None else None

    def _subscripted_text(
        self, how: str, base: tuple[str, str], file_path: str, ctx_class: str | None,
        scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> tuple[str | None, str]:
        """``x[k]``: its item type text. ``x[i:j]``: x's declared type text when slicing keeps it (``list[T]``,
        ``Sequence[T]``, ``tuple[T, ...]``); a class's own ``__getitem__`` may return anything for a slice -> None."""
        if how == "item_of":
            owner = self._chain_owner(base, file_path, ctx_class, scope, depth)
            return self._item_text(owner, base, file_path, ctx_class, scope, depth)
        ann, where = self._declared_text(base, file_path, ctx_class, scope, depth + 1)
        return (ann, where) if ann and _slices_to_itself(ann) else (None, file_path)

    def _container_call_text(
        self, how: str, step: str, base: tuple[str, str], file_path: str, ctx_class: str | None,
        scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> tuple[str | None, str]:
        """``x.f(...)`` on an x declared as a stdlib container (no project class): ``_container_method_type``."""
        if how != "returns_of":
            return None, file_path
        if step in _ENTERS:
            return self._entered_text(base, file_path, ctx_class, scope, depth)
        ann, where = self._declared_text(base, file_path, ctx_class, scope, depth + 1)
        found = _container_method_type(ann, step) if ann else None
        return (found, where) if found else (None, file_path)

    def _text_class(self, ann: str | None, file_path: str) -> str | None:
        return self.class_ref(ann, file_path) if ann else None

    def _chain_owner(
        self, base: tuple[str, str], file_path: str, ctx_class: str | None,
        scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> str | None:
        """The class a chain step is taken on: the enclosing class for ``self``/``cls``, else its base's class."""
        if base[0] == "above" or (base[0] == "name" and base[1] in ("self", "cls")):
            return ctx_class
        return self.from_hint(base, file_path, ctx_class, scope, depth + 1)

    def _callee(
        self, how: str, text: str, file_path: str, ctx_class: str | None,
        scope: dict[str, tuple[str, str]] | None, depth: int,
    ) -> tuple[str | None, Node | None, str | None]:
        """What ``text(...)`` calls: (class it constructs, or function/method node + owning class)."""
        text, line = place_of(text)
        if line is not None:
            with self._read_from(file_path, line):
                return self._callee(how, text, file_path, ctx_class, None, depth)
        if how == "constructor" and (held := self._held_by_name(text, file_path, scope)) is not None:
            if held[0] == "classref" and is_out_of_a_table(held[1]):
                return None, None, None
            if held[0] == "classref":  # ``Made = Box`` in the def around
                return self._callee("call_attr" if "." in held[1] else how, held[1], file_path, ctx_class, None, depth)
            made, fn, owner = self._callee_of(held, file_path, ctx_class, scope, depth)
            known = made is not None or (fn is not None and (self.class_ref(text, file_path) is None or self._returns(fn, owner) is not None))
            if known or held == _UNTYPED or (held[0] == "fixture" and self._fixture(held) is not None):  # the name is no def of the module
                return made, fn, owner  # else ``Session = sessionmaker()``: what it gives, nobody knows, and the ``Session`` of the import is one
        if how == "constructor":
            cls_id = self.class_ref(text, file_path)
            if cls_id is not None:
                return cls_id, None, None
            if text == "cls" and ctx_class is not None:
                return ctx_class, None, None
            target = self.behind(self._bound_in(file_path, text))
            node = self.graph.get_node(target) if target else None
            if node is not None and node.kind == NodeKind.FUNCTION:
                return None, node, None
            return self._as_callee(self.called_module_value(file_path, text, depth + 1))
        cls_id = self.class_ref(text, file_path)  # module-qualified constructor ``mod.Cls(...)``
        if cls_id is not None:
            return cls_id, None, None
        head, _, attr = text.rpartition(".")
        if head == "super()":  # ``super().__new__(cls)``: that of the next class that has one, else ``object``'s, which makes one
            above = self.graph.get_node(self.lookup_bases(ctx_class, attr) or "") if ctx_class is not None else None
            return (ctx_class, None, None) if above is None else (None, above, ctx_class)
        owner = None
        if head in ("self", "cls"):
            owner = ctx_class
        else:
            owner = self.class_ref(head, file_path)
            if owner is None and scope and head in scope:
                owner = self.from_hint(scope[head], file_path, ctx_class, scope, depth + 1)
        if owner is not None:
            method = self.graph.get_node(self.lookup(owner, attr) or "")
            if method is None and attr == "__new__":  # ``cls.__new__(cls)``: ``object``'s, which makes one
                return owner, None, None
            if method is None and head in ("self", "cls"):
                # ``self.cart_class()``: an attribute holding a class (``x: type[T] = T`` / ``x = T``)
                raw, where = self.attr_hint(owner, attr)
                if raw is not None and raw[0] == "annotation" and _is_type_of(raw[1]):
                    return self.class_ref(raw[1], where), None, None
            return (None, method, owner) if method is not None else self._held_by_attribute(owner, attr, depth)
        member = self.behind(self._dotted(text, file_path))
        node = self.graph.get_node(member) if member is not None and member.endswith(f":{NodeKind.FUNCTION}") else None
        return (None, node, None) if node is not None else self._as_callee(self.called_module_value(file_path, text, depth + 1))

    def _return_type(self, fn: Node) -> str | None:
        """``fn``'s return annotation, its classes named as the scope of the ``def`` sees them."""
        self._doubt_what_wraps(fn)
        if fn.id not in self._return_types:
            ret: str = (fn.metadata or {}).get("return_type") or ""
            around = self._class_around(fn)
            written = [*(text for _, (_, text, _) in self._parameters(fn) if text), *([self._class_head(around)] if around is not None else ())] if ret else []
            ret = self._without_what_others_say(ret, written, fn)
            self._return_types[fn.id] = self.own_imports.placed(names_in_full(self.graph, ret, fn), fn, inside=False) if ret else None
        return self._return_types[fn.id]

    def _without_what_others_say(self, text: str, written: list[str], at: Node) -> str:
        """A type without the type variables that stand in ``written``, too: the types of the arguments, ``def find(self, kind: type[T]) -> T``, or
        the head of the class, ``class Bag(dict[str, T])``. Who calls it, or has the bag, knows more than what ``T`` is bound to. Not those of a
        ``Callable[[F], F]``, which is asked with what it is given (``_handed_over``), nor one beside another class, ``Iterator[T | Order]``: there
        it is possible all the same. It is kept, so it asks nothing of the run that comes by first: a name that two imports bind may be either."""
        members = _union_members(text) if written else []
        names = {name for name in re.findall(r"[^\W\d]\w*", text) if any(re.search(rf"\b{name}\b", each) for each in written)} if written else set()
        for name in sorted(names):
            answers, _ = self.ways.answers(
                lambda name=name: self._is_type_variable(name, at) and all(self._callable_parts(member, at.file_path) is None for member in members)
            )
            if any(answers):
                text = _with_any(text, name)
        return text

    def _as_field(self, how: str, text: str, cls: Node) -> list[str]:
        """The hint of an attribute of ``cls``: ``item: T`` of ``class Box(Generic[T])`` is what the box says."""
        head = self._class_head(cls.id) if how == "annotation" else ""
        return [how, self._without_what_others_say(text, [head], cls) if head else text]

    def _class_head(self, class_id: str) -> str:
        """What a class takes and what it stands on, as written: ``[T](dict[str, T])``; "" where no type variable can be in it."""
        if class_id not in self._class_heads:
            node = self.graph.get_node(class_id)
            definition = self._defs(node.file_path).get(node.start_line or 0) if node is not None else None
            parts = [definition.child_by_field_name(part) for part in ("type_parameters", "superclasses")] if definition is not None else []
            head = " ".join(name_text(part) for part in parts if part is not None)
            self._class_heads[class_id] = head if "[" in head else ""
        return self._class_heads[class_id]

    def _doubt_what_wraps(self, fn: Node) -> None:
        """What ``fn`` says of its result is no more than possible under a decorator of the project that may give something else."""
        if fn.decorators and not self._memo(self._handed_on_cache, fn.id, True, self._is_handed_on, fn):
            self.ways.unsure = True

    def _is_handed_on(self, fn: Node) -> bool:
        """Whether each decorator of the project hands on what ``fn`` gives (``py_wrappers``). One from outside is taken to."""
        self._note(fn.file_path)
        written = self._defs(fn.file_path).get(fn.start_line or 0)
        around = written.parent if written is not None else None
        for each in around.children if around is not None and around.type == "decorated_definition" else ():
            expr = _unparenthesized(each.named_children[0]) if each.type == "decorator" and each.named_children else None
            called = expr is not None and expr.type == "call"
            name = name_text(expr.child_by_field_name("function") if called else expr) if expr is not None else ""
            if expr is None or is_property([name]) or not all(part.isidentifier() for part in name.split(".")):
                continue
            if self.fixtures.makes_fixtures(fn.file_path, name):  # a test gets what the def gives, and calls nothing
                continue
            layer = _decorator_result_hint(expr)
            if layer is not None and self._gives_back(layer, fn.file_path, None, None, 0):
                continue
            if not self._decorator_hands_on(name, int(called), fn.file_path):
                return False
        return True

    def _decorator_hands_on(self, name: str, calls: int, path: str, depth: int = 0) -> bool:
        """Whether what ``name`` is in a file, called so many times (``@d``, ``@d(1)``), hands on what the def that it is given gives. A value
        is read by what it was set to: ``d = Swap()``, ``d = factory(1)``. One from outside is taken to hand it on."""
        cls, made, _ = self._callee("call_attr" if "." in name else "constructor", name, path, None, None, 0)
        if cls is None and made is None:
            starred = self.graph.get_node(self.star_member(path, name) or "") if "." not in name else None
            if starred is not None and starred.kind in (NodeKind.CLASS, NodeKind.FUNCTION):
                cls, made = (starred.id, None) if starred.kind == NodeKind.CLASS else (None, starred)
        if cls is None and made is None and (held := self._held_in_a_module(path, name)) is not None:
            hint, module = held
            if hint[0] in ("constructor", "call_attr"):
                return depth < 4 and self._decorator_hands_on(hint[1], calls + 1, module, depth + 1)
            if hint[0] == "classref":
                return depth < 4 and self._decorator_hands_on(hint[1], calls, module, depth + 1)
        if cls is None and made is None and "." in name:  # ``registry.add``: a method of an object of the project
            made = self._method_of_what_is_held(path, *name.rsplit(".", 1))
        if cls is None and made is None:
            return True
        if cls is not None:  # ``Timer()``: the object that it makes is called with the def
            if calls == 0:
                return False
            made, calls = self._method(cls, "__call__"), calls - 1
        if self._runs_it_as_it_is(made, cls, calls):
            return True
        if made is None or calls > 1 or (made.decorators and not self._memo(self._handed_on_cache, made.id, True, self._is_handed_on, made)):
            return False
        self._note(made.file_path)
        said = functools.partial(self.outside_name, made.file_path)
        bound = made.kind == NodeKind.METHOD and "@staticmethod" not in (made.decorators or ())
        written = self._each_def_of(made)
        return bool(written) and all(hands_on(func, said, called=calls == 1, bound=bound) for func in written)

    def _held_in_a_module(self, path: str, name: str) -> tuple[tuple[str, str], str] | None:
        """The hint of the value that a name of a file, or ``module.name``, has, and the module that sets it, through any number of imports."""
        origin: tuple[str, str] | None = (path, name) if "." not in name else self._value_origin(path, name)
        seen = set[tuple[str, str]]()
        while origin is not None and origin not in seen:
            last = origin
            seen.add(origin)
            for module, there in self._origins(origin):
                if (hint := self.module_hints(module).get(there)) is not None:
                    return hint, module
                last = module, there
            starred = self._star_source(*last)
            origin = (starred, last[1]) if starred is not None else None
        return None

    def _method_of_what_is_held(self, path: str, holder: str, name: str) -> Node | None:
        held = self._held_in_a_module(path, holder)
        cls = self.from_hint(held[0], held[1], scope=self.module_hints(held[1])) if held is not None else None
        return self._method(cls, name) if cls is not None else None

    def _each_def_of(self, made: Node) -> list[SyntaxNode]:
        """The ``def`` statements that can be this one, in the branches of an ``if`` or a ``try``; no overload, which nobody calls."""
        defs = self._defs(made.file_path)
        own = defs.get(made.start_line or 0)
        if own is None or own.type != "function_definition":
            return []
        name, around = name_text(own.child_by_field_name("name")), _scope_around(own)
        return [
            each for each in defs.values()
            if each.type == "function_definition" and name_text(each.child_by_field_name("name")) == name and _scope_around(each) == around
            and not self._is_an_overload(each, made.file_path)
        ]

    def _runs_it_as_it_is(self, made: Node | None, cls: str | None, calls: int) -> bool:
        """Whether a decorator is a context manager that ``contextlib`` lets stand over a def: what ``@contextmanager`` makes, when it is
        called, and an object of a class below ``ContextDecorator`` that has no ``__call__`` of its own. It enters, runs the def and leaves."""
        if made is not None or calls:
            return made is not None and calls == 1 and self._makes_a_manager(made)
        above = [self.graph.get_node(each) for each in self._lineage(cls)] if cls is not None else []
        return any(self.outside_name(n.file_path, b) in _OVER_A_DEF for n in above if n is not None for b in (n.metadata or {}).get("base_classes") or ())

    def _return_text(self, fn: Node | None, file_path: str) -> tuple[str | None, str]:
        """(``fn``'s return annotation text, the file to read it in), or (None, ``file_path``)."""
        ret = self._return_type(fn) if fn is not None else None
        return (ret, fn.file_path) if fn is not None and ret else (None, file_path)

    def _returns(self, fn: Node | None, owner: str | None) -> str | None:
        """The class ``fn(...)`` returns: its return annotation; ``Self``/the owner; what its body returns; else, for a
        classmethod, its class."""
        if fn is None:
            return None
        self._note(fn.file_path)
        ret = self._return_type(fn)
        if ret:
            name = _normalize_annotation(place_of(ret)[0])
            if owner is not None and name is not None:
                owner_name = owner.rsplit(":", 2)[1].rsplit(".", 1)[-1]
                if name in _SELF_TYPES or name == owner_name or self._gives_its_own_type(fn, ret):
                    return owner
            outer = set(self.beside)
            found = self.class_ref(ret, fn.file_path)
            if self._is_overloaded(fn):
                self.beside = outer
            return found
        return self._body_gives(fn, owner)

    def _is_overloaded(self, fn: Node) -> bool:
        """Whether ``@overload`` defs stand before it: who calls it sees these, and not the wider type of the body (``Cart | Any``)."""
        path = fn.file_path
        if path not in self._overloads:
            self._overloads[path] = {_name_in_scope(definition) for definition in self._defs(path).values() if self._is_an_overload(definition, path)}
        definition = self._defs(path).get(fn.start_line or 0)
        return definition is not None and _name_in_scope(definition) in self._overloads[path]

    def _is_an_overload(self, definition: SyntaxNode, path: str) -> bool:
        around = definition.parent
        decorators = [c for c in around.children if c.type == "decorator"] if around is not None and around.type == "decorated_definition" else []
        return any(self.typing_name(path, name_text(c.named_children[0])) == "overload" for c in decorators if c.named_children)

    def _gives_itself(self, fn: Node, owner: str) -> bool:
        """Whether the body surely gives the object that ``fn`` is called on."""
        outer, self.beside = self.beside, set()
        found, unsure = self.ways.answers(lambda: self._body_gives(fn, owner))
        self.beside = outer
        return found == [owner] and not unsure

    def _body_gives(self, fn: Node, owner: str | None) -> str | None:
        return self._memo(self._returned_cache, (fn.id, owner), None, self._returned, fn, owner)

    def _gives_its_own_type(self, fn: Node, ret: str) -> bool:
        """``def f(self: T) -> T`` and ``def f(cls: type[T]) -> T`` with a type variable: the class it is called on (PEP 484,
        "Annotating instance and class methods")."""
        if fn.kind != NodeKind.METHOD or "@staticmethod" in (fn.decorators or ()):
            return False
        if not ret.strip("'\"").isidentifier() or self._named_class(ret.strip("'\""), fn.file_path) is not None:
            return False
        func = self._defs(fn.file_path).get(fn.start_line) if fn.start_line is not None else None
        params = func.child_by_field_name("parameters") if func is not None else None
        first = params.named_children[0] if params is not None and params.named_children else None
        ann = first.child_by_field_name("type") if first is not None and first.type == "typed_parameter" else None
        written = name_text(ann).strip("'\"") if ann is not None else ""
        m = re.match(r"^(?:[\w.]*\.)?(?:type|Type)\[(\w+)\]$", written)
        return (m[1] if m is not None else written) == ret.strip("'\"")

    def _returned(self, fn: Node, owner: str | None) -> str | None:
        """The class an unannotated def returns, read from its body: every value its ``return`` statements give,
        typed in its own scope and those around it, is one class. Disagreeing or unknown values, a generator -> None. ``cls(...)`` in a
        classmethod needs none of them, and what nobody can type there (``cls._all[name]``) may be one of its class."""
        hints, scope = self._returned_hints(fn)
        with self._read_from(fn.file_path, fn.start_line or 0):
            return self._one_returned(fn, owner or self._class_over(fn), hints, scope)

    def _one_returned(
        self, fn: Node, owner: str | None, hints: list[tuple[str, str] | None], scope: dict[str, tuple[str, str]],
    ) -> str | None:
        own = owner if self._may_give_its_own(fn) else None
        if own is None:
            returned = _one_of(hints)
            return self.from_hint(returned, fn.file_path, ctx_class=owner, scope=scope, depth=1) if returned is not None else None

        def given(hint: tuple[str, str] | None) -> str | None:
            found = self.from_hint(hint, fn.file_path, ctx_class=owner, scope=scope, depth=1) if hint else None
            return self.ways.take([own], unsure=True) if found is None else found

        written = {hint for hint in hints if hint is not None and hint[0] in _BUILT_IN}
        self.beside.update(map(_built_in, written))
        values = [hint for hint in hints if hint not in written]
        return self._the_one(lambda h=h: given(h) for h in (values if hints else [None]))

    def _may_give_its_own(self, fn: Node) -> bool:
        """Whether ``fn`` is a classmethod that gives something back: a factory, for all that can be read of it. Not one that
        ends without a value, or a generator that no other decorator turns into something else."""
        if "@classmethod" not in (fn.decorators or []):
            return False
        func = self._defs(fn.file_path).get(fn.start_line) if fn.start_line is not None else None
        values = _returned_values(func) if func is not None else None
        return bool(values) or (values is None and (func is None or len(fn.decorators or []) > 1))

    def _returned_hints(self, fn: Node, *, yields: bool = False) -> tuple[list[tuple[str, str] | None], dict[str, tuple[str, str]]]:
        """What each ``return`` of an unannotated def gives, *yields*: each ``yield``, too, and the scope to read it in; none where
        that can't be read."""
        self._doubt_what_wraps(fn)
        func = self._defs(fn.file_path).get(fn.start_line) if fn.start_line is not None else None
        # without a decorator it is no fixture, and that is known without the list of all of them in the project
        yields = yields or (bool(fn.decorators) and self.fixtures.is_one(fn))
        values = _returned_values(func, yields=yields) if func is not None else None
        if func is None or not values:
            return [], {}
        if "@classmethod" in (fn.decorators or []) and all(_declared_call_hint(value) == ["constructor", "cls"] for value, _ in values):
            return [("constructor", "cls")], {}
        scope, rebound, bound = self._inside(fn, func)
        return [_as_falsy(_returned_hint(value, scope | _hints_at(rebound, value), bound), falsy) for value, falsy in values], scope

    def _inside(self, fn: Node, func: SyntaxNode) -> tuple[dict[str, tuple[str, str]], dict[str, _Rebound], frozenset[str]]:
        """The hints of a def's own scope and of the defs around it, as ``_trace_def_scope`` has them, those of its parameters that are
        assigned again, and the names that all these defs bind."""
        around = _around(func)
        outer, bound = self._seen_from(fn, around) if around is not None else (self.module_hints(fn.file_path), frozenset())
        local, imports = _collect_local_bindings(func)
        outer = _seen_inside(func, outer, imports)
        rebound: dict[str, _Rebound] = {}
        scope = _collect_receiver_hints(func, outer=outer, scope=(self.graph, fn), rebound=rebound)
        scope = _given_by_pytest(func, fn) | scope
        if around is not None:
            scope = {name: hint for name, hint in outer.items() if name not in local} | scope
        there = fn.id.rpartition(":")[0]
        ids = {name: _existing(self.graph, *(f"{there}.{name}:{kind}" for kind in (NodeKind.FUNCTION, NodeKind.CLASS))) for name in local}
        inner = {name: nid for name, nid in ids.items() if nid is not None}
        return _with_defs(scope, inner, func.child_by_field_name("body")), rebound, bound - imports | local

    def _seen_from(self, fn: Node, around: SyntaxNode) -> tuple[dict[str, tuple[str, str]], frozenset[str]]:
        """What a def that stands in the def ``around`` sees of that one: its hints, ``_UNTYPED`` for a name of which nothing is known, so
        that none of the module is taken for it, and the names."""
        key = (fn.file_path, around.start_byte)
        if key not in self._around_defs:
            names = [name_text(each.child_by_field_name("name")) for each in _defs_around(around)]
            in_class = _in_class_body(around)
            holder = Node(
                id=f"{fn.file_path}:{'.'.join(names)}:{NodeKind.METHOD if in_class else NodeKind.FUNCTION}", name=names[-1],
                kind=NodeKind.METHOD if in_class else NodeKind.FUNCTION, file_path=fn.file_path)
            scope, _, bound = self._inside(self.graph.get_node(holder.id) or holder, around)
            self._around_defs[key] = dict.fromkeys(bound, _UNTYPED) | scope, bound
        return self._around_defs[key]

    def _class_over(self, fn: Node) -> str | None:
        """The class whose object ``self`` is in a def: that of its method, or of the method that it stands in."""
        path, qualified, _ = fn.id.rsplit(":", 2)
        while qualified:
            if (method := self.graph.get_node(f"{path}:{qualified}:{NodeKind.METHOD}")) is not None:
                return self._class_around(method)
            qualified = qualified.rpartition(".")[0]
        return None

    def lineage(self, class_id: str) -> list[str]:
        return self._lineage(class_id)

    def statement(self, node: Node) -> SyntaxNode | None:
        """The ``def`` or ``class`` statement of a symbol."""
        return self._defs(node.file_path).get(node.start_line) if node.start_line is not None else None

    def tree(self, file_path: str) -> SyntaxNode | None:
        tree = cached_parse(Parser(PY_LANGUAGE), self._source(file_path))
        return None if tree.root_node.has_error else tree.root_node

    def _defs(self, file_path: str) -> dict[int, Any]:
        """``file_path``'s ``def`` and ``class`` statements by line, read from the module itself (the build's view)."""
        if file_path not in self._defs_cache:
            tree = cached_parse(Parser(PY_LANGUAGE), self._source(file_path))
            found: dict[int, Any] = {}
            stack = [] if tree.root_node.has_error else [tree.root_node]
            while stack:
                node = stack.pop()
                if node.type in ("function_definition", "class_definition"):
                    found[node.start_point[0] + 1] = node
                stack.extend(c for c in node.named_children if _holds_statements(c.type))
            self._defs_cache[file_path] = found
        return self._defs_cache[file_path]

    def _bases(self, class_id: str) -> tuple[tuple[tuple[str | None, ...], bool], ...]:
        """For each base ``class_id`` declares, in order: the project classes it may be, None for one outside, and whether
        that is unsure."""
        return self._memo(self._bases_cache, class_id, (), self._declared_bases, class_id)

    def _declared_bases(self, class_id: str) -> tuple[tuple[tuple[str | None, ...], bool], ...]:
        self._note(class_id.rsplit(":", 2)[0])
        node = self.graph.get_node(class_id)
        out = []
        for base in ((node.metadata or {}).get("base_classes") if node is not None else None) or ():
            if "=" in base:  # metaclass=..., keyword arguments
                continue
            found, unsure = self.ways.answers(lambda base=base: self._base(node, base) if node is not None else None)
            out.append((tuple(found), unsure and any(cls is not None for cls in found)))  # whichever it is, it is outside
        return tuple(out)

    def possible_bases(self, class_id: str) -> list[str]:
        """The project classes that ``class_id``'s declared bases are or may be, in order."""
        return list(dict.fromkeys(base for options, _ in self._bases(class_id) for base in options if base is not None))

    def _nearest(self, class_id: str, have: Callable[[str], _T | None]) -> _T | None:
        """What ``have`` gives for ``class_id``, else for the first of its bases that has something, in the order Python searches
        them. Where a base may be one of several classes: each thing found before the first class that is certainly a base and
        has something, which is certain itself when no such place comes before it."""
        order, sure = self._search_order(class_id)
        unsure, found = False, []
        for cid in order:
            if isinstance(cid, tuple):
                unsure = True
                continue
            self._note(cid.rsplit(":", 2)[0])
            if (value := have(cid)) is not None:
                found += [value] if value not in found else []
                if cid in sure:
                    break
        else:
            found.append(None)
        return self.ways.take(found, unsure)

    def _search_order(self, class_id: str) -> tuple[list[str | _Slot], frozenset[str]]:
        """``class_id`` and all that its bases are or may be, in the order Python searches them, the place of each base that is
        unsure before the classes it may be; and which of them certainly stand after all that is before them."""
        return self._memo(self._order_cache, class_id, ([class_id], frozenset({class_id})), self._ordered, class_id)

    def _ordered(self, class_id: str) -> tuple[list[str | _Slot], frozenset[str]]:
        orders: dict[str | _Slot, list[str | _Slot]] = {}
        certain = self._certain_bases(class_id)
        no_order: set[str | _Slot] = set()  # what stands behind a class whose bases Python would reject with some choice
        begun: set[str | _Slot] = set()
        todo: list[str | _Slot] = [class_id]
        while todo:
            cid = todo[-1]
            bases: list[str | _Slot] = []
            if isinstance(cid, str):
                for at, (options, unsure) in enumerate(self._bases(cid)):
                    bases += [(cid, at)] if unsure else []
                    others = [b for b in options if b not in certain] if unsure else options  # a certain base has its own place
                    bases += [base for base in others if base is not None and base not in bases]
            if cid not in begun:
                begun.add(cid)
                todo += [b for b in reversed(bases) if b not in begun]
                continue
            todo.pop()
            if cid not in orders:
                order, rejected = _merged(cid, bases, [orders.get(b, []) for b in bases])  # no order yet: an inheritance cycle
                if rejected and isinstance(cid, str) and any(isinstance(base, tuple) for base in order):
                    no_order.update(order[1:])
                    order.insert(1, (cid, -1))
                orders[cid] = order
        return orders[class_id], certain - no_order

    def _certain_bases(self, class_id: str) -> frozenset[str]:
        """``class_id`` and the classes that are its bases whatever is chosen."""
        sure = {class_id: None}
        todo_sure = [class_id]
        for cid in todo_sure:  # grows on the way
            new = [base for options, unsure in self._bases(cid) if not unsure for base in options if base is not None and base not in sure]
            sure.update(dict.fromkeys(new))
            todo_sure += dict.fromkeys(new)
        return frozenset(sure)

    def _base(self, cls: Node, base: str) -> str | None:
        """The class a base written on ``cls`` names: the one its scope sees (pipeline.class_scope), as heritage reads
        it, else what its text names in the file (``mod.C``, a type alias)."""
        name = base.split("[", 1)[0].strip()
        with self._read_with(self.own_imports.seen_from(cls.id, inside=False)):
            if name.isidentifier():
                seen = self.in_scope(cls, name, runs_in_order=True)
                if seen is not None and seen.endswith(f":{NodeKind.CLASS}"):
                    return seen if seen != cls.id else None
            return self.class_ref(base, cls.file_path)

    def in_scope(self, user: Node, name: str, *, runs_in_order: bool) -> str | None:
        """The node a bare name means where ``user`` is defined (pipeline.class_scope)."""
        imported, binds = self.imports.get((user.file_path, name)), self.import_binds(user.file_path, name)
        found = class_in_scope(self.graph, user, name, imported, import_binds=binds, runs_in_order=runs_in_order)
        return found if found is not None or binds else self.constant(user.file_path, name)

    def import_binds(self, file_path: str, name: str) -> bool:
        """Whether one of the file's imports binds ``name``, in the repository or outside it."""
        if file_path not in self._import_names:
            file_node = self.graph.get_node(f"{file_path}:{PurePosixPath(file_path).name}:File")
            self._import_names[file_path] = import_bound_names(file_node) if file_node is not None else frozenset()
        return name in self._import_names[file_path] or (file_path, name) in self.imports

    def lookup_bases(self, class_id: str, method_name: str) -> str | None:
        """``super().m()``: ``m`` on the first class after ``class_id``, in the order Python searches them, that has it."""
        return self._nearest(class_id, lambda cid: self.methods.get((cid, method_name)) if cid != class_id else None)

    def attr_hint(self, class_id: str, attr: str) -> tuple[list[str] | None, str]:
        """The raw ``self.<attr>`` hint on ``class_id`` or its nearest base, with the declaring file."""
        prop = self.graph.get_node(self.lookup(class_id, attr) or "")
        by_getter = _is_property(prop)  # ``self.x = value`` runs its setter, and ``self.x`` is what the getter gives

        def declared(cid: str) -> tuple[list[str], str] | None:
            node = self.graph.get_node(cid)
            hint = ((node.metadata or {}).get("attr_types") or {}).get(attr) if node is not None else None
            assigned = self._assigned(node).get(attr) if node is not None and not by_getter else None
            if node is not None and assigned is not None:  # the parser's hint does not tell of a value that it cannot read
                if hint is None or assigned[0] == "one_of" or not self._reads_module(hint, node.file_path):
                    return self._as_field(assigned[0], assigned[1], node), node.file_path
            if not hint or node is None:
                return None
            in_def = "." in cid.rsplit(":", 2)[1]  # the functions around the class may define the one it names
            how, text = self._as_field(hint[0], hint[1], node)
            text = names_in_full(self.graph, text, node, inside=True) if in_def else text
            return [how, self.own_imports.placed(text, node, inside=True)], node.file_path

        found = self._nearest(class_id, declared)
        if found is not None:
            return found
        # ``self.options`` where ``options`` is a ``@property`` (or cached_property): its return type, else what its body returns
        if prop is not None and any(
                d.lstrip("@").split("(")[0].rsplit(".", 1)[-1] in ("property", "cached_property") for d in prop.decorators or ()):
            ret = self._return_type(prop)
            return ["annotation", ret] if ret else ["result", prop.id], prop.file_path
        return None, class_id.rsplit(":", 2)[0]

    def _reads_module(self, hint: list[str], file_path: str) -> bool:
        """Whether the parser's hint for an attribute can be read in the module: not ``self.x = a.f()`` where ``a`` is a
        name of the method."""
        root = hint[1].split(".")[0]
        known = root == "self" or (file_path, root) in self.imports or (file_path, root) in self.same_file
        return known or hint[0] not in ("call_attr", "constructor")

    def _assigned(self, cls: Node) -> dict[str, tuple[str, str]]:
        """``_assigned_hints`` of a class, read from its module."""
        if cls.id not in self._assigned_cache:
            self._assigned_cache[cls.id] = {}  # while it is worked out
            written = self._defs(cls.file_path).get(cls.start_line or 0)
            if written is not None and written.type == "class_definition":
                self._assigned_cache[cls.id] = _assigned_hints(
                    written, self.module_hints(cls.file_path), self.graph, cls.id, self.own_imports.names(cls.file_path))
        return self._assigned_cache[cls.id]

    def own_or_inherited(self, class_id: str, name: str, inherited: bool) -> list[str]:
        """The method that Python finds as ``name`` on ``class_id``: none where a class before it always binds the name to
        something else, and each one it may be where a base is not certain."""
        found: list[str] = []
        lineage = self._lineage(class_id) if inherited else [class_id]
        sure = not any(unsure for cid in lineage for _, unsure in self._bases(cid))
        for cid in lineage:
            if (method := self.methods.get((cid, name))) is not None:
                found.append(method)
            node = self.graph.get_node(cid)
            if sure and (found or (node is not None and self._binds(node, name))):
                break
        return found

    def held_classes(self, class_id: str, attr: str, inherited: bool) -> list[str]:
        """The classes that the class attribute ``attr`` may hold (``box_class = Box``, ``box_class: type[Box] | None``):
        ``class_id``'s own, and with ``inherited`` each base's down to the first class that always binds ``attr``."""
        held: list[str] = []
        passed: list[Node] = []
        lineage = self._lineage(class_id) if inherited else [class_id]
        sure = not any(unsure for cid in lineage for _, unsure in self._bases(cid))
        for cid in lineage:
            node = self.graph.get_node(cid)
            if node is None:
                continue
            hint = ((node.metadata or {}).get("attr_types") or {}).get(attr)
            if hint and _holds_class(hint):
                if sure and any(self._binds(p, attr) for p in passed):
                    break
                names = filter(None, map(_normalize_annotation, _union_members(hint[1])))
                seen = [self.ways.answers(lambda name=name, node=node: self._class_seen(node, name, attr)) for name in names]
                found = list(dict.fromkeys(cls for values, _ in seen for cls in values if cls is not None))
                held += found if len(found) == 1 or any(unsure for _, unsure in seen) else ()
                passed = []
            passed.append(node)
        return held

    def _lineage(self, class_id: str) -> list[str]:
        """``class_id`` and its bases in the order Python searches them (C3): a class before its bases, bases as written.
        Where Python would reject the bases, the first one still waiting comes next."""
        return [cid for cid in self._search_order(class_id)[0] if isinstance(cid, str)]

    def _binds(self, cls: Node, attr: str) -> bool:
        """Whether ``cls``'s own body always binds ``attr``. A binding in a branch or a loop, a declaration without a value,
        or any ``del`` of the name in the body means that it may not."""
        if cls.id not in self._bound_cache:
            self._bound_cache[cls.id] = self._always_bound(cls)
        bound, deleted = self._bound_cache[cls.id]
        return attr in bound and not any(_names(d, attr) for d in deleted)

    def _always_bound(self, cls: Node) -> tuple[frozenset[str], list[Any]]:
        """The names ``cls``'s own body binds outside any branch or loop, and its ``del`` statements."""
        written = self._defs(cls.file_path).get(cls.start_line or 0)
        body = written.child_by_field_name("body") if written is not None else None
        if body is None:
            return frozenset(), []
        always = []
        for node in _scope_nodes(body, _LOCAL_BINDING_TYPES):
            holder = node.parent
            while holder is not None and holder.type in ("expression_statement", "decorated_definition", "assignment"):
                holder = holder.parent
            declared_only = node.type == "assignment" and node.child_by_field_name("right") is None
            if holder == body and node.type != "for_statement" and not declared_only:
                always.append(node)
        names, imports = _collect_local_bindings(written, always)
        return names | imports, list(_own_nodes(body, ("delete_statement",), _LOCAL_BINDING_FENCES))

    def _class_seen(self, cls: Node, name: str, attr: str) -> str | None:
        """The class ``name`` means where ``cls``'s body sets ``attr``: one nested in ``cls`` further up, else what it
        means around ``cls``. ``cls`` itself is not bound there yet, so its own name is an import's, or a declaration's
        (``tree_class: type["Tree"]``). A name with its place (``read_at``) means what it does there."""
        if place_of(name)[1] is not None:
            return self.class_ref(name, cls.file_path)
        path, qualified, _ = cls.id.rsplit(":", 2)
        nested = self.graph.get_node(f"{path}:{qualified}.{name}:{NodeKind.CLASS}")
        if nested is not None and (nested.start_line or 0) < self._line_set(cls, attr, name):
            return nested.id
        seen = self._base(cls, name)
        if seen is None or seen == cls.id:
            return cls.id if name == cls.name and not self.import_binds(path, name) else None
        imported = self.imports.get((path, name))
        if imported is not None and imported.endswith(f":{NodeKind.CLASS}") and seen.rsplit(":", 2)[:2] == [path, name]:
            here = self.graph.get_node(seen)
            written = self._defs(path).get(here.start_line or 0) if here is not None else None
            if written is not None and written.start_point[1] > 0:
                return imported  # ``else: class Box`` / ``except ImportError: class Box``: only where the import is not
        return seen

    def _line_set(self, cls: Node, attr: str, name: str) -> int:
        """The last line of ``cls``'s own body that sets ``attr`` to ``name``, or with no such line declares it as one;
        0 for none (a method declares ``self.attr``)."""
        body = self._defs(cls.file_path).get(cls.start_line or 0)
        found = _own_nodes(body.child_by_field_name("body"), ("assignment",), _LOCAL_BINDING_FENCES) if body is not None else ()
        lines = [(n.child_by_field_name("right") is not None, n.start_point[0] + 1) for n in found
                 if (left := n.child_by_field_name("left")) is not None and left.text == attr.encode()
                 and any(_names(part, name) for f in ("type", "right") if (part := n.child_by_field_name(f)) is not None)]
        return max(lines, default=(False, 0))[1]

    def attr_type(self, class_id: str, attr: str) -> str | None:
        """The class of ``self.<attr>`` on ``class_id``: its attribute table, a base's, or a typed property.

        A fact about the class, so it is cached, and worked out with a fresh depth budget: never cut short by how deep
        the chain that first asks for it is (``a.b.c.d`` must not hide ``a.b`` from a later ``a.b.m()``)."""
        return self._memo(self._attr_cache, (class_id, attr), None, self._attr_class, class_id, attr)

    def _attr_class(self, class_id: str, attr: str) -> str | None:
        hint, where = self.attr_hint(class_id, attr)
        owner = next((c for c in [class_id] if c.rsplit(":", 2)[0] == where), class_id)
        if hint and hint[0] == "one_of":
            hint = self._beside_a_type(hint, where, owner)
        return self.from_hint((hint[0], hint[1]), where, ctx_class=owner, depth=1) if hint else None

    def _beside_a_type(self, one_of: list[str], where: str, owner: str) -> list[str]:
        """The values assigned to an attribute, but beside a parameter with a type not what the project's own code gives and
        nobody can type (``self.cart = self.find()``): that is no other class. What a library or a builtin gives is one."""
        parts = _options((one_of[0], one_of[1]))
        if all(how != "annotation" for how, _ in parts):
            return one_of

        def is_other(part: tuple[str, str]) -> bool:
            how, text = part
            if self.ways.answers(lambda: self.from_hint(part, where, ctx_class=owner, depth=1))[0] != [None]:
                return True
            root = text.split(".")[0]
            is_called = how in ("constructor", "call_attr") and (hasattr(builtins, root) or self.outside_name(where, root) is not None)
            return is_called or how in _BUILT_IN or how == "falsy"

        return list(_one_of(part for part in parts if is_other(part)) or one_of)

    def lookup(self, class_id: str, method_name: str) -> str | None:
        """Method ``method_name`` on ``class_id`` or its bases, in the order Python searches them."""
        return self._memo(self._method_cache, (class_id, method_name), None, self._lookup, class_id, method_name)

    def runs_to_make(self, class_id: str, name: str) -> str | None:
        """The ``__new__``, ``__init__`` or ``__post_init__`` that Python runs when the class is called. The ``__init__`` that ``dataclass`` makes
        hides those of the bases, and it alone calls ``__post_init__`` (docs.python.org/3/library/dataclasses.html, "Post-init processing")."""
        method = self.lookup(class_id, name)
        if method is None or self._takes_calls_itself(class_id):
            return None
        if name != "__new__" and bool(self._nearest(class_id, self._has_init_of_dataclass)) is not (name == "__post_init__"):
            return None
        return method

    def _has_init_of_dataclass(self, class_id: str) -> bool | None:
        """Whether ``dataclass`` makes the ``__init__`` of the class itself, or its body has one; None for a class with neither."""
        if self._there(self.methods.get((class_id, "__init__"))) is not None:
            return False
        options = self.dataclass_options(class_id)
        return True if options is not None and options.get("init") is not False else None

    def dataclass_options(self, class_id: str) -> dict[str | None, object] | None:
        """What ``@dataclass(init=False)`` over a class sets, ``dataclass`` by the imports of its file; None for a class without it."""
        node = self.graph.get_node(class_id)
        if node is None:
            return None
        for written in node.decorators or ():
            try:
                decorator = parse_python(written.removeprefix("@").strip(), mode="eval").body
            except SyntaxError:  # of another language, or a file that Python does not read either
                continue
            called = decorator if isinstance(decorator, ast.Call) else None
            if ("dataclasses", "dataclass") in self.imported_as(node.file_path, ast.unparse(called.func if called is not None else decorator)):
                given = called.keywords if called is not None else ()
                return {option.arg: option.value.value for option in given if isinstance(option.value, ast.Constant)}
        return None

    def _takes_calls_itself(self, class_id: str) -> bool:
        """Whether the type of a library's class above has a ``__call__`` of its own: ``Color(1)`` of an ``Enum`` finds a member and makes none."""
        for node in filter(None, map(self.graph.get_node, self._lineage(class_id))):
            for base in (node.metadata or {}).get("base_classes") or ():
                library = _library_type(self.outside_name(node.file_path, base.split("[", 1)[0].strip()) or "")
                if library is not None and type(library).__call__ is not type.__call__:
                    return True
        return False

    def _lookup(self, class_id: str, method_name: str) -> str | None:
        if method_name.startswith(_FIELD):
            return self._nearest(class_id, lambda cid: self.fields.get((cid, method_name[len(_FIELD):])))
        found = self._nearest(class_id, lambda cid: self.methods.get((cid, method_name)))
        if found is not None and _is_typing_only(self.graph, found):
            # ``if TYPE_CHECKING: class _Skip(Mark)``: no object is ever a _Skip, what runs is the method of Mark
            found = self._nearest(class_id, lambda cid: self._there(self.methods.get((cid, method_name)))) or found
        if found is None or not _is_property(self.graph.get_node(found)):
            return found
        for cid in self._lineage(class_id):  # ``message = None`` in a class before it: the attribute is a plain value there
            if self.methods.get((cid, method_name)) == found:
                break
            if (node := self.graph.get_node(cid)) is not None and self._binds(node, method_name):
                return None
        return found

    def _there(self, method: str | None) -> str | None:
        """``method``, unless only a type checker sees it."""
        return None if method is None or _is_typing_only(self.graph, method) else method

    _HINT_RULES: ClassVar[dict[str, Callable[..., str | None]]] = {
        "annotation": _annotation_rule,
        "checked_class": _checked_class_rule,
        "fixture": _fixture_rule,
        "result": _result_rule,
        "classref": _classref_rule,
        "local_class": _local_class_rule,
        "constructor": _call_rule,
        "call_attr": _call_rule,
        **dict.fromkeys(_CHAIN_HOWS, _chain_rule),
        "not_instance": _not_instance_rule,
        "one_of": _one_of_rule,
        "given": _given_rule,
        "stepped": _stepped_rule,
        "checked_flow": _checked_flow_rule,
        "of_class": _of_class_rule,
        "handed": _handed_rule,
        "elem": _elem_rule,
        "item": _item_rule,
        "applied": _applied_rule,
        "decorated": _decorated_rule,
        "call_item": _call_item_rule,
    }


#: What binds a name in the scope it stands in (Python reference, 4.2.1), but for parameters, and where the search stops: nested
#: scopes, and imports (read whole).
_LOCAL_BINDING_TYPES = (
    "function_definition", "class_definition", "assignment", "augmented_assignment", "for_statement", "as_pattern",
    "named_expression", "global_statement", "nonlocal_statement", "import_statement", "import_from_statement",
    "delete_statement", "type_alias_statement", "case_clause",
)
_LOCAL_BINDING_FENCES = _COMPREHENSIONS | {
    "function_definition", "class_definition", "lambda", "import_statement", "import_from_statement",
}
_TARGETS = _TARGET_GROUPS | {"tuple", "list", "list_splat"}  # after ``as`` and ``del`` the parser takes targets for values
_IMPORTS = ("import_statement", "import_from_statement")
_DECLARATIONS = ("global_statement", "nonlocal_statement")


def _collect_local_bindings(func_node: Any, found: list[Any] | None = None) -> tuple[frozenset[str], frozenset[str]]:
    """Names a function binds in its own scope: (non-import bindings, import bindings).

    Python makes a name bound anywhere in a function body local to the whole body
    (unless declared ``global``/``nonlocal``), so a bare call to it can never mean a
    module-level symbol. Bindings: parameters and what ``_LOCAL_BINDING_TYPES`` names. Nested scopes are not entered.
    """
    names, imports, declared = _body_bindings(func_node.child_by_field_name("body"), found)
    names.update(_param_names(func_node.child_by_field_name("parameters")))
    return frozenset(names - declared), frozenset(imports - declared)


def _body_bindings(body: Any | None, found: list[Any] | None) -> tuple[set[str], set[str], set[str]]:
    """What the statements of a scope's body bind: (names, imports, the names they declare ``global`` or ``nonlocal``)."""
    names: set[str] = set()
    imports: set[str] = set()
    declared: set[str] = set()
    for node in _binding_nodes(body, found) if body is not None else ():
        (imports if node.type in _IMPORTS else declared if node.type in _DECLARATIONS else names).update(_names_bound_by(node))
    return names, imports, declared


def _binding_nodes(body: Any, found: list[Any] | None) -> list[Any]:
    """The nodes that bind a name in the scope of *body*. ``:=`` in a comprehension binds outside it, and so does one in the head of a
    function or a class inside: default values and bases are read where it stands."""
    own = _own_nodes(body, _LOCAL_BINDING_TYPES, _LOCAL_BINDING_FENCES, found)
    walrus = found if found is not None else _scope_nodes(body, ("named_expression",))
    return [n for n in own if n.type != "named_expression"] + [n for n in walrus if n.type == "named_expression" and _runs_in(n, body)]


def _runs_in(node: Any, body: Any) -> bool:
    """Whether *node* runs in the scope of *body*, and not in the body of a function or a class inside."""
    while (parent := node.parent) is not None and node.id != body.id:
        if parent.type in _SCOPE_NODES and parent.id != body.id:
            inner = parent.child_by_field_name("body")
            if inner is not None and inner.id == node.id:
                return False
        node = parent
    return True


def _names_bound_by(node: Any) -> set[str]:
    """The names that a node of ``_LOCAL_BINDING_TYPES`` binds; those that a declaration names."""
    kind = node.type
    if kind in _IMPORTS:
        named = [n.child_by_field_name("alias") or n for n in node.children_by_field_name("name")]
        return {name_text(n).split(".", 1)[0] for n in named}
    if kind == "case_clause":
        return {name_text(n) for pattern in node.children if pattern.type == "case_pattern" for n in _captures(pattern)}
    if kind in _DECLARATIONS or kind == "delete_statement":
        targets = node.named_children
    elif kind == "type_alias_statement":
        targets = _scope_nodes(node.child_by_field_name("left"), ("identifier",))[:1]
    else:
        targets = [node.child_by_field_name(at) for at in ("left", "name", "alias")]
    names: set[str] = set()
    while targets:
        target = targets.pop()
        if target is not None and target.type == "identifier":
            names.add(name_text(target))
        elif target is not None and target.type in _TARGETS:
            targets.extend(target.named_children)
    return names


def _captures(pattern: Any) -> Iterator[Any]:
    """The names a pattern of ``case`` binds: ``x``, ``*x``, ``**x``, ``K(a=x)`` and ``... as x``, not the class ``K`` or a value ``a.b``."""
    for node in _scope_nodes(pattern, ("dotted_name", "splat_pattern", "as_pattern")):
        last = node.named_children[-1] if node.named_children else None  # ``*_`` has none
        if last is not None and last.type == "identifier" and (
            node.type != "dotted_name" or (len(node.named_children) == 1 and node.parent.type in ("case_pattern", "keyword_pattern"))
        ):
            yield last


def _alias_calls(
    node: Any,
    aliases: dict[str, _Alias] | None,
    source_node_id: str,
    file_path: str,
    enclosing_class_id: str | None,
) -> list[RawCall]:
    """The calls ``name(...)`` makes through a local alias of ``name``: one per expression it may be bound to. None where it holds
    something else for certain, or is another variable: then it is a call by its name, as any other."""
    func = node.child_by_field_name("function")
    if not aliases or func is None or func.type != "identifier":
        return []
    name = func.text.decode("utf-8", errors="replace")
    raws = []
    values, certain = aliases[name].held_at(node) if name in aliases else ([], True)
    for *others, target in _by_their_words(values):
        raw = _parse_callee(
            target, node.start_point[0] + 1, _count_call_args(node), source_node_id, file_path, enclosing_class_id
        )
        if raw is not None:
            raw.via_alias, raw.one_of = name, not certain
            raw.written = (func.start_point[0] + 1, func.start_point[1])
            raw.also_at = tuple((other.start_point[0] + 1, other.start_point[1]) for other in others)
            raws.append(raw)
    if values and not certain and (own := _parse_call_node(node, source_node_id, file_path, enclosing_class_id)) is not None:
        own.one_of = True  # a ``def`` or an import of that name, if it has one; last, for the values say more of the same link
        raws.append(own)
    return raws


def _given_to(node: Any, name: str) -> Any:
    """The expression that an assignment or ``:=`` gives to *name*; None where no single one stands there (``a, b = pair``)."""
    if node.type == "named_expression":
        around = node.parent
        # the parser reads ``run := a if c else b`` as ``(run := a) if c else b``, which has the brackets around it where it is meant
        if around is not None and around.type == "conditional_expression" and around.start_byte == node.start_byte:
            return around
        return node.child_by_field_name("value")
    if node.type != "assignment":
        return None
    left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
    if left is None or right is None or left.type == "identifier":
        return right
    if right.type not in ("expression_list", "tuple", "list"):
        return None
    targets, values = ([c for c in side.named_children if c.type != "comment"] for side in (left, right))
    if len(targets) != len(values) or any(c.type in ("list_splat_pattern", "list_splat") for c in (*targets, *values)):
        return None
    return next((value for target, value in zip(targets, values, strict=True) if target.type == "identifier" and name_text(target) == name), None)


#: Every node type _collect_local_bindings, _collect_receiver_hints and _collect_local_aliases read, and the scopes they
#: stay out of: one query of a def's body serves the three.
_SCOPE_READS = tuple(dict.fromkeys(_LOCAL_BINDING_TYPES + _HINT_TYPES + tuple(sorted(_HINT_FENCES))))


class _Binding(NamedTuple):
    """One place that binds a name. ``values``: the plain names and attributes that it can hold from there on (``_can_be``)."""

    at: int
    block: tuple[int, int]  # the span of the block it stands in
    values: tuple[Any, ...] = ()
    sure: bool = False  # it holds the one value, and nothing else
    always: bool = True  # whoever passes the statement has it


@dataclass(frozen=True)
class _Alias:
    """A local name that is given a plain name or attribute, and all that binds it, in source order. ``shared``: it is declared
    ``global`` or ``nonlocal``, here or in a function inside: others bind it, too."""

    name: str
    bindings: tuple[_Binding, ...]
    shared: bool

    def held_at(self, node: Any) -> tuple[list[Any], bool]:
        """The plain values the name can hold where *node* stands, and whether that is certain. It is, where a binding is
        the nearest statement above with one: who comes there has passed it. Whatever this does not prove is every value, as possible."""
        if self._is_another(node):
            return [], True
        one = None if self.shared else self._bound_above(node)
        if one is not None:
            if all(name_text(value) != self.name for value in one.values):
                return list(one.values), one.sure or not one.values
        return self.held_later()

    def held_later(self) -> tuple[list[Any], bool]:
        """The same for code that runs at a time of its own: every value."""
        # its own name hands on what it held before
        values = [value for b in self.bindings for value in b.values if name_text(value) != self.name]
        return values, not self.shared and len(_by_their_words(values)) == 1 and all(b.sure for b in self.bindings)

    def _is_another(self, node: Any) -> bool:
        """A comprehension or a lambda around *node* binds the name itself. A comprehension reads its first iterable before that, and a
        lambda its default values."""
        while (parent := node.parent) is not None and parent.type != "function_definition":
            if parent.type in _INNER_SCOPES and self.name in _bound_inside(parent):
                first = next((c for c in parent.named_children if c.type == "for_in_clause"), None)
                if node.type != "lambda_parameters" and (first is None or node.id != first.id):
                    return True
            node = parent
        return False

    def _bound_above(self, node: Any) -> _Binding | None:
        nested = False  # the call is in a block of the statement, not in its first line
        while (parent := node.parent) is not None:
            if parent.type in _RUN_LATER and node.type != "lambda_parameters" and (parent.type != "function_definition" or node.type == "block"):
                return None
            if parent.type != "block":
                node, nested = parent, nested or node.type == "block" or parent.type in _BLOCK_FIRST
                continue
            span = parent.start_byte, parent.end_byte
            inside = [b for b in self.bindings if node.start_byte < b.at < node.end_byte]
            if any(nested or b.block == span for b in inside):
                return None
            above = [b for b in self.bindings if span[0] <= b.block[0] and b.block[1] <= span[1] and b.at < node.start_byte]
            if above:  # the last one, unless it is only somewhere inside a statement
                return above[-1] if above[-1].always and above[-1].block == span else None
            node, nested = parent, True
        return None


def _by_their_words(values: Iterable[Any]) -> list[list[Any]]:
    """Expressions that are written alike, together: each says one thing, unless a name in it has another type from place to place."""
    found: dict[str, list[Any]] = {}
    for value in values:
        found.setdefault(name_text(value), []).append(value)
    return list(found.values())


#: What runs later than what stands around it: the block of a function, a lambda but its parameters, a generator.
_RUN_LATER = frozenset({"function_definition", "lambda", "generator_expression"})
#: What reads something after one of its blocks: ``while`` its condition, ``try`` what stands behind ``except``.
_BLOCK_FIRST = frozenset({"while_statement", "try_statement"})


def _collect_local_aliases(func_node: Any, found: list[Any]) -> dict[str, _Alias]:
    """The names a function binds to a plain name or attribute (see ``_alias_value``): a call ``name(...)`` is then the call the
    bound expression names (``_Alias.held_at``). *found*: ``_scope_nodes(body, _SCOPE_READS)``.

    Nested functions and classes are their own scopes. An alias of a parameter or another local value becomes a bare call of that
    local, which resolution never matches by name.
    """
    if not any(node.type in ("assignment", "named_expression") for node in found):
        return {}
    shared = {name for node in found if node.type == "nonlocal_statement" for name in _names_bound_by(node)}
    return _aliases_in(func_node.child_by_field_name("body"), found, _param_names(func_node.child_by_field_name("parameters")), shared)


def _module_aliases(root: Any) -> dict[str, _Alias]:
    """The same for the variables of a module (``Old = Order``). A function that declares one ``global`` can bind it, too: what it gives
    the name is one more value, if it is not one of its own variables."""
    declared = _scope_nodes(root, ("global_statement",))
    aliases = _aliases_in(root, None, (), {name for node in declared for name in _names_bound_by(node)})
    for node in declared:
        around = node.parent
        while around is not None and around.type != "function_definition":
            around = around.parent
        body = around.child_by_field_name("body") if around is not None else None
        if around is None or body is None:
            continue
        own = frozenset().union(*_collect_local_bindings(around))
        for binds in _binding_nodes(body, None):
            for name in _names_bound_by(binds) & _names_bound_by(node) if binds.type in ("assignment", "named_expression") else ():
                places = [p._replace(values=tuple(v for v in p.values if name_text(v).split(".", 1)[0] not in own)) for p in _places(binds, body, name)]
                alias = aliases.get(name, _Alias(name, (), shared=True))
                aliases[name] = replace(alias, bindings=(*alias.bindings, *places))
    return aliases


def _aliases_in(body: Any, found: list[Any] | None, params: Iterable[str], shared: set[str]) -> dict[str, _Alias]:
    bound: defaultdict[str, list[_Binding]] = defaultdict(list)
    for name in params:
        bound[name].append(_on_top_of(body))
    for node in _binding_nodes(body, found):
        if node.type == "global_statement":
            shared |= _names_bound_by(node)
        elif node.type != "nonlocal_statement" and (names := _names_bound_by(node)):
            for name in names:
                bound[name] += _places(node, body, name)
    return {
        name: _Alias(name, tuple(sorted(places, key=lambda b: b.at)), name in shared)
        for name, places in bound.items()
        if any(b.values for b in places)
    }


def _aliases_in_class(body: Any, aliases: dict[str, _Alias]) -> dict[str, _Alias]:
    """Those that the *body* of a class in the function reads: not a name that it binds itself."""
    if not aliases or body is None:
        return aliases
    names, imports, _ = _body_bindings(body, None)
    return {name: alias for name, alias in aliases.items() if name not in names | imports}


def _on_top_of(block: Any) -> _Binding:
    """What a parameter, the target of a ``for`` or the name behind ``as`` is: bound where the block begins."""
    return _Binding(block.start_byte - 1, (block.start_byte, block.end_byte))


def _places(node: Any, body: Any, name: str) -> list[_Binding]:
    """Where a node of ``_LOCAL_BINDING_TYPES`` binds *name*, and to what. A declaration without a value (``x: int``) does not."""
    kind = node.type
    if kind == "assignment" and node.child_by_field_name("right") is None:
        return []
    values, sure = can_be(_given_to(node, name))
    here = _Binding(node.start_byte, _enclosing_block(node, body), tuple(values), sure, always=kind != "named_expression")
    head = node
    while kind == "as_pattern" and head.type not in ("with_statement", "except_clause"):
        head = head.parent
    if head.type not in ("with_statement", "except_clause", "for_statement", "case_clause"):
        return [here]
    on_top = [_on_top_of(c) for c in head.children if c.type == "block"][:1]  # the first: a ``for`` has none behind ``else``
    return [here, *on_top] if head.type == "with_statement" else on_top


def _enclosing_block(node: Any, body: Any) -> tuple[int, int]:
    """The span of the innermost ``block`` around *node* below *body*, else *body*'s span."""
    parent = node.parent
    while parent is not None and parent.id != body.id:
        if parent.type == "block":
            return (parent.start_byte, parent.end_byte)
        parent = parent.parent
    return (body.start_byte, body.end_byte)


def _extract_decorator_calls(
    decorator_node: Any,
    out: _Found,
    source_node_id: str,
    file_path: str,
    enclosing_class_id: str | None,
    own_id: str | None = None,
) -> None:
    """Extract the calls a decorator makes, attributed to *source_node_id* (the owner scope), for the def or class *own_id*.

    - ``@decorator`` / ``@module.decorator``: the decorator itself is called with the function.
    - ``@decorator(...)`` / ``@obj.attr(...)``: the factory call, plus any calls in its arguments
      (the returned decorator is then called, but it has no name of its own).
    """
    start = len(out)
    for child in decorator_node.children:
        if child.type == "call":
            _walk_for_calls(child, out, source_node_id, file_path, enclosing_class_id)
        elif child.type in ("identifier", "attribute"):
            raw = _parse_callee(child, child.start_point[0] + 1, 1, source_node_id, file_path, enclosing_class_id)
            if raw is not None:
                out.append(raw)
            if child.type == "attribute":
                _walk_for_calls(child.child_by_field_name("object"), out, source_node_id, file_path, enclosing_class_id)
    _made_for(own_id, out[start:])


def _count_call_args(call_node: Any) -> int:
    """Count arguments in a call expression from tree-sitter AST."""
    args_node = call_node.child_by_field_name("arguments")
    if args_node is None:
        return 0
    return len(args_node.named_children)


def _place(call: RawCall) -> dict[str, Any]:
    """``call_at``: [line, column] where the name of the call begins, as it is written there (an alias has its own). ``call_line`` is
    where the whole call begins, which two calls on one line, or in one chain, have in common."""
    return {"call_at": list(call.call_at)} if call.call_at is not None else {}


def _build_edge_metadata(call: RawCall, resolution_tier: str) -> dict[str, Any]:
    """Build standard metadata dict for a CALLS edge.

    Centralizes metadata construction so all resolution tiers produce
    consistent fields: call_line, resolution_tier, call_type, arg_count,
    is_method, source_line.
    """
    meta: dict[str, Any] = {
        "call_line": call.call_line,
        "resolution_tier": resolution_tier,
        "call_type": call.call_type,
        "arg_count": call.arg_count,
        "is_method": call.call_type != "simple",
        "source_line": call.call_line,
    }
    meta |= _place(call)
    if call.via_alias:
        meta["via_alias"] = call.via_alias
    if call.caller_node_id.endswith(f":{NodeKind.FILE}"):
        meta["caller_scope"] = "module"
    elif call.caller_node_id.endswith(f":{NodeKind.CLASS}"):
        meta["caller_scope"] = "class_body"
    return meta


def _parse_call_node(
    call_node: Any,
    source_node_id: str,
    file_path: str,
    enclosing_class_id: str | None,
) -> RawCall | None:
    """Parse a tree-sitter call node into a RawCall."""
    func_node = call_node.child_by_field_name("function")
    if func_node is None:
        return None
    raw = _parse_callee(
        func_node, call_node.start_point[0] + 1, _count_call_args(call_node),
        source_node_id, file_path, enclosing_class_id,
    )
    if raw is not None:
        raw.span = _span(call_node)
    return raw


_NO_TYPE = ("", "")  # a guard that decides the receiver has no known type here



# The ordinary guard lookup supplies the baseline for a checked receiver when its reaching values are incomplete.


def _ordinary_guard_binding(node: Any, expr: bytes) -> tuple[tuple[str, str] | None, bool]:
    """The class ``expr`` (a name or ``a.b`` text) has at ``node``, from the innermost guard around it in the same
    function: ``except E as name``, or an ``isinstance(expr, C)`` that must hold for ``node`` to run (an if/elif
    body, the true side of ``a if g else b``, the right side of ``g and b``, after an ``assert`` of it in the block or an
    ``if`` that left it otherwise).
    None when nothing guards it, or when expr is set again between the guard and ``node``.
    The second answer says whether the guard binds a fresh value instead of testing an existing one."""
    child, cur = node, node.parent
    passed = []
    while cur is not None and cur.type not in _SCOPE_NODES:
        rule = _ORDINARY_GUARDS.get(cur.type)
        found = rule(cur, child, expr) if rule is not None else None
        if found is not None:
            if found == _NO_TYPE or any(_ordinary_set_before(around, inner, expr) for around, inner in passed):
                return None, False
            return found, cur.type == "except_clause"
        passed.append((cur, child))
        child, cur = cur, cur.parent
    return None, False


def _ordinary_set_before(around: Any, child: Any, expr: bytes) -> bool:
    """Whether ``around`` may set expr, or the name it starts from, before it runs its part ``child``: in a statement above, in a ``with``
    or a condition, and anywhere in a loop, as a round before may have done it. The other branches of an ``if`` or ``match`` do not run."""
    names = {expr, expr.split(b".", 1)[0]}
    if around.type in ("for_statement", "while_statement"):
        parts = [around]
    elif around.type in ("if_statement", "conditional_expression"):
        parts = [c for c in around.children_by_field_name("condition") if not _same_node(c, child)]
    else:
        parts = [c for c in around.children if c.start_byte < child.start_byte and c.type != "case_clause" and not _leaves(c)]
    return any(_ordinary_sets(part, name) for part in parts for name in names)


def _ordinary_branch_guard(stmt: Any, child: Any, expr: bytes) -> tuple[str, str] | None:
    """``if``/``elif isinstance(expr, C):``: expr is a C in the body, unless the body rebinds it. In a later
    ``elif`` or the ``else``, expr is none of the classes the conditions before it tested (``_without``)."""
    body = stmt.child_by_field_name("consequence")
    if body is not None and _same_node(child, body):
        tested = _ordinary_isinstance_classes(stmt.child_by_field_name("condition"), expr)
        return None if not tested else _NO_TYPE if _ordinary_rebinds(body, expr) else _one_of_them(tested, "annotation")
    if stmt.type == "if_statement" and child.type in ("elif_clause", "else_clause"):
        return _ordinary_alternative_guard(stmt, child, expr)
    return None


def _ordinary_alternative_guard(stmt: Any, clause: Any, expr: bytes) -> tuple[str, str] | None:
    """In an ``elif``/``else`` clause, expr is none of the classes the conditions before it tested."""
    excluded = [cls for cond in _conditions_before(stmt, clause) for cls in _ordinary_isinstance_classes(cond, expr)]
    return None if not excluded else _NO_TYPE if _ordinary_rebinds(clause, expr) else _without(excluded)


def _ordinary_earlier_guard(block: SyntaxNode, child: SyntaxNode, expr: bytes) -> tuple[str, str] | None:
    """What a statement before ``child`` in ``block`` says of expr, for as long as nothing rebinds expr or the name it starts
    from (``result`` in ``result.exception``): it is a C after ``assert isinstance(expr, C)`` and after an ``if not
    isinstance(expr, C):`` whose body leaves the block, and none after an ``if isinstance(expr, C):`` with such a body."""
    before = []
    for stmt in block.named_children:
        if _same_node(stmt, child):
            break
        before.append(stmt)
    excluded: list[str] = []
    between: list[SyntaxNode] = []  # not looked at yet: a long statement is walked only where a test of expr stands before it
    rebound = False

    def is_rebound() -> bool:
        nonlocal rebound
        while between and not rebound:
            stmt = between.pop()
            rebound = not _leaves(stmt) and any(_ordinary_rebinds(stmt, name) for name in (expr, expr.split(b".", 1)[0]))
        return rebound

    for stmt in reversed(before):
        between.append(stmt)
        if stmt.type == "assert_statement" and (tested := _ordinary_isinstance_classes(stmt.named_children[0], expr)):
            return _NO_TYPE if is_rebound() else _all_but(tested, excluded, "annotation")
        if stmt.type == "if_statement" and _leaves(stmt):
            condition = _unparenthesized(stmt.child_by_field_name("condition"))
            if condition is not None and condition.type == "not_operator":
                if (tested := _ordinary_isinstance_classes(condition.child_by_field_name("argument"), expr)) and not is_rebound():
                    return _all_but(tested, excluded, "annotation")
            elif (tested := _ordinary_isinstance_classes(condition, expr)) and not is_rebound():
                excluded += tested
    return _without(excluded) if excluded else None


def _ordinary_isinstance_classes(cond: SyntaxNode | None, expr: bytes) -> list[str]:
    """The classes (names or ``mod.C``) of ``cond`` when it is ``isinstance(<expr>, C)``, ``(C, D)`` or ``C | D``; else none."""
    cond = _unparenthesized(cond)
    if cond is None or cond.type != "call":
        return []
    func, args = cond.child_by_field_name("function"), cond.child_by_field_name("arguments")
    if func is None or args is None or func.text != b"isinstance" or len(args.named_children) != 2 or args.named_children[0].text != expr:
        return []
    classes, todo = [], [args.named_children[1]]
    while todo:
        cls = todo.pop()
        if cls.type in ("tuple", "binary_operator"):
            todo.extend(reversed(cls.named_children))
        elif cls.type in ("identifier", "attribute"):
            classes.append(name_text(cls))
        else:
            return []
    return classes


def _ordinary_rebinds(block: Any, expr: bytes) -> bool:
    """Whether ``block`` (not its nested scopes) assigns ``expr``: ``=``, ``+=``, ``for expr in``, ``:=``, ``as``."""
    return any(_ordinary_sets(part, expr) for part in block.children)


def _ordinary_sets(part: Any, expr: bytes) -> bool:
    """The same of a statement or an expression, itself included."""
    stack = [part]
    while stack:
        node = stack.pop()
        if node.type in _SCOPE_NODES:
            continue
        target = (node.child_by_field_name("left") if node.type in ("assignment", "augmented_assignment", "for_statement")
                  else node.child_by_field_name("name") if node.type == "named_expression"
                  else node.child_by_field_name("alias") if node.type == "as_pattern" else None)
        if target is not None and any(each.text == expr for each in _targets(target)):
            return True
        stack.extend(node.children)
    return False


def _receiver_check(
    place: SyntaxNode, receiver: SyntaxNode,
) -> tuple[tuple[str, str] | None, tuple[SyntaxNode, bytes] | None]:
    """Use reaching bindings only for a plain name. Attribute receivers keep the ordinary guard analysis."""
    expr = receiver.text
    if expr is None:
        return None, None
    if receiver.type == "identifier":
        hint = _guard_binding(place, expr)
        return hint, (place, expr) if hint is not None else None
    if receiver.type == "attribute":
        return _ordinary_guard_binding(place, expr)[0], None
    return None, None


def _guard_binding(node: SyntaxNode, expr: bytes) -> tuple[str, str] | None:
    """A receiver's type at the use, from a successful check and assignments that can reach it."""
    child, cur = node, node.parent
    while cur is not None and cur.type not in _SCOPE_NODES:
        rule = _GUARDS.get(cur.type)
        if cur.type == "block":
            origin = _earlier_guard(cur, child, expr)
        else:
            found = rule(cur, child, expr) if rule is not None else None
            origin = (found, cur) if found is not None else None
        if origin is not None:
            guard, at = origin
            if guard == _NO_TYPE:
                return None
            if guard[0] == "not_instance":
                # A reaching path may put the guard inside a join before the hint is resolved.
                receiver = node if node.text == expr else node.child_by_field_name("object")
                guard = _all_but_these(guard, _receiver_expr_hint(receiver))
            return _checked_at(node, expr, at, guard) if guard is not None else None
        child, cur = cur, cur.parent
    return None


_CheckedSlot = tuple[list[tuple[str, str] | None], list[tuple[int, tuple[str, str] | None]]]


def _checked_at(
    node: SyntaxNode, expr: bytes, origin: SyntaxNode, guard: tuple[str, str],
) -> tuple[str, str] | None:
    """Read each reaching assignment once, keeping its dependencies where paths meet again."""
    name = expr.decode("utf-8", errors="replace")
    places, index = [node], {node: 0}
    flow: list[_CheckedSlot] = []
    shared = False
    classes, _, held = guard[1].partition("|")
    written = _checked_annotation(origin, name)
    prior = None
    for place in places:
        ways = reaching(place, expr, narrow_at=origin) or ()
        values: list[tuple[str, str] | None] = []
        parents: list[tuple[int, tuple[str, str] | None]] = []
        for way in ways:
            binding = way.binding
            if binding == origin:
                if len(ways) > 1 and guard[0] == "not_instance" and _unpack(held) == ("name", name):
                    # What reached the check is independent of the later writes on the other paths.
                    if prior is None:
                        prior = [_all_but_these(("not_instance", classes), value) for value in _checked_before(origin, expr, name, written)]
                    values.extend(prior)
                else:
                    values.append(guard)
            elif binding is None:
                values.append(None)
            else:
                for hint in _checked_hints(binding, expr, name):
                    chain = _rebinding(name, hint) if hint is not None else None
                    if hint not in _itself(name) and chain is None:
                        values.append(_checked_value(hint))
                    else:
                        if binding in index:
                            shared = True
                        else:
                            index[binding] = len(places)
                            places.append(binding)
                        step = _bind_chain_names(chain, lambda _: ("name", _HELD)) if chain is not None else None
                        parents.append((index[binding], step))
        flow.append((values, parents))
    if shared:
        return "checked_flow", json.dumps(flow, separators=(",", ":"))
    # A tree can be written as ordinary hints without repeating any shared subexpression.
    hints: list[tuple[str, str] | None] = [None] * len(flow)
    for slot in range(len(flow) - 1, -1, -1):
        values, parents = flow[slot]
        for parent, step in parents:
            before = hints[parent]
            if before is not None and step is not None:
                before = _bind_chain_names(step, lambda _, before=before: before)
            values.append(before)
        hints[slot] = _one_of(values)
    return hints[0]


def _checked_annotation(node: SyntaxNode, name: str) -> tuple[str, str] | None:
    scope = node.parent
    while scope is not None and scope.type not in _SCOPE_NODES:
        scope = scope.parent
    annotation = param_annotations(scope)[1].get(name) if scope is not None and scope.type == "function_definition" else None
    return ("annotation", annotation) if annotation is not None else None


def _checked_value(hint: tuple[str, str] | None) -> tuple[str, str] | None:
    if hint is not None and hint[0] == "alias":
        hint = "name", hint[1]
    return hint


def _checked_before(
    origin: SyntaxNode, expr: bytes, name: str, written: tuple[str, str] | None,
) -> Iterator[tuple[str, str] | None]:
    """Values already present when a negative check ran, before subsequent assignments."""
    for way in reaching(origin, expr) or [Reach(None)]:
        if way.binding is None:
            yield written
        else:
            for hint in _checked_hints(way.binding, expr, name):
                yield _checked_value(hint)


def _checked_hints(binding: SyntaxNode, expr: bytes, name: str) -> list[tuple[str, str] | None]:
    """An unpack, loop target, or another binding without one RHS still contributes an unknown value."""
    given = _given_to(binding, name) if reaching_binds(binding, expr) else None
    return _alternative_hints(given, _checked_assignment_value) if given is not None else [None]


def _checked_assignment_value(value: SyntaxNode | None) -> tuple[str, str] | None:
    """An exception alias gets its type in the handler where the assignment reads it."""
    if value is not None and value.type == "identifier" and (alias := value.text) is not None:
        child, clause = value, value.parent
        while clause is not None and clause.type not in _SCOPE_NODES:
            if clause.type == "except_clause" and (hint := _except_guard(clause, child, alias)):
                ways = reaching(value, alias, narrow_at=clause)
                if ways and all(way.binding == clause for way in ways):
                    return None if hint == _NO_TYPE else hint
                break
            child, clause = clause, clause.parent
    return _value_hint(value)


def _except_guard(clause: Any, child: Any, expr: bytes) -> tuple[str, str] | None:
    """``except E as name:``: name is an E inside the block (a non-class E: no type)."""
    pattern = next((c for c in clause.named_children if c.type == "as_pattern"), None)
    alias = pattern.child_by_field_name("alias") if pattern is not None else None
    if pattern is None or alias is None or not alias.named_children or alias.named_children[0].text != expr:
        return None
    value = pattern.named_children[0]
    return ("annotation", name_text(value)) if value.type in ("identifier", "attribute") else _NO_TYPE


def _condition_guard(cond: SyntaxNode | None, expr: bytes, truth: bool) -> tuple[str, str] | None:
    """What an isinstance check establishes on the side that ran."""
    cond = _unparenthesized(cond)
    while cond is not None and cond.type == "not_operator":
        cond = _unparenthesized(cond.child_by_field_name("argument"))
        truth = not truth
    tested = _isinstance_classes(cond, expr)
    return (_one_of_them(tested) if truth else _without(tested)) if tested else None


def _branch_guard(stmt: SyntaxNode, child: SyntaxNode, expr: bytes) -> tuple[str, str] | None:
    """The branch reached after an if, elif or while condition."""
    body = stmt.child_by_field_name("body" if stmt.type == "while_statement" else "consequence")
    if body == child:
        tested = _isinstance_classes(stmt.child_by_field_name("condition"), expr)
        if not tested:
            return None
        if stmt.type == "elif_clause" and stmt.parent is not None:
            preceding = _conditions_before(stmt.parent, stmt)
            if all(
                not _ordinary_sets(condition, name) for condition in (*preceding, stmt.child_by_field_name("condition"))
                if condition is not None for name in (expr, expr.split(b".", 1)[0])
            ):
                excluded = [name for condition in preceding for name in _ordinary_isinstance_classes(condition, expr)]
                return _all_but(tested, excluded)
        return _one_of_them(tested)
    if stmt.type == "if_statement" and child.type in ("elif_clause", "else_clause"):
        return _alternative_guard(stmt, child, expr)
    return None


def _alternative_guard(stmt: SyntaxNode, clause: SyntaxNode, expr: bytes) -> tuple[str, str] | None:
    """An elif or else runs after the preceding checks failed."""
    excluded = []
    for condition in reversed(_conditions_before(stmt, clause)):
        hint = _condition_guard(condition, expr, False)
        if hint is None:
            continue
        if hint[0] == "checked_class":
            return _all_but(hint[1].split(" | "), excluded)
        excluded.extend(hint[1].split(","))
    return _without(excluded) if excluded else None


def _match_guard(case: SyntaxNode, child: SyntaxNode, expr: bytes) -> tuple[str, str] | None:
    """A simple class pattern checks the subject and any name it binds with as."""
    if child != case.child_by_field_name("consequence"):
        return None
    match = case.parent.parent if case.parent is not None else None
    subject = match.child_by_field_name("subject") if match is not None and match.type == "match_statement" else None
    pattern = next((n for n in case.named_children if n.type == "case_pattern"), None)
    if subject is None or pattern is None or not pattern.named_children:
        return None
    pattern = pattern.named_children[0]
    matches = subject.text == expr
    if pattern.type == "as_pattern":
        parts = [part for part in pattern.named_children if part.type != "comment"]
        if len(parts) != 2 or not parts[0].named_children:
            return None
        candidate, alias = parts
        matches |= alias.text == expr
        pattern = candidate.named_children[0]
    if pattern.type == "class_pattern" and matches and pattern.named_children:
        return _one_of_them([name_text(pattern.named_children[0])])
    return None


def _conditions_before(stmt: Any, clause: Any) -> list[Any]:
    """The conditions an ``if`` statement tests, and found false, before it runs its ``elif``/``else`` ``clause``."""
    tested = [stmt.child_by_field_name("condition")]
    for alternative in stmt.children_by_field_name("alternative"):
        if _same_node(alternative, clause):
            break
        tested.append(alternative.child_by_field_name("condition"))
    return tested


def _one_of_them(classes: list[str], kind: str = "checked_class") -> tuple[str, str]:
    """A guard that says that it is one of ``classes``."""
    return (kind, " | ".join(classes))


def _all_but(classes: list[str], excluded: list[str], kind: str = "checked_class") -> tuple[str, str]:
    """A guard that says that it is one of ``classes``, and that a later one rules ``excluded`` out."""
    known = _one_of_them(classes, kind)
    return ("not_instance", f"{','.join(excluded)}|{_pack(known)}") if excluded else known


def _without(classes: list[str]) -> tuple[str, str]:
    """A guard that rules ``classes`` out: ``_narrowed_call`` adds the receiver (``not_instance``)."""
    return ("not_instance", ",".join(classes))


def _all_but_these(guard: tuple[str, str], receiver: tuple[str, str] | None) -> tuple[str, str] | None:
    """A ``not_instance`` guard with what it is said of."""
    return guard if "|" in guard[1] else ("not_instance", f"{guard[1]}|{_pack(receiver)}") if receiver is not None else None


def _ternary_guard(
    cond: Any, child: Any, expr: bytes, *,
    read_classes: Callable[[SyntaxNode | None, bytes], list[str]], kind: str,
) -> tuple[str, str] | None:
    """``a if isinstance(expr, C) else b``: expr is a C in ``a``, and not a C in ``b``."""
    parts = cond.named_children
    side = 0 if len(parts) == 3 and _same_node(child, parts[0]) else 2 if len(parts) == 3 and _same_node(child, parts[2]) else None
    tested = read_classes(parts[1], expr) if side is not None else []
    return None if not tested else _one_of_them(tested, kind) if side == 0 else _without(tested)


def _and_guard(
    op: Any, child: Any, expr: bytes, *,
    read_classes: Callable[[SyntaxNode | None, bytes], list[str]], kind: str,
) -> tuple[str, str] | None:
    """``isinstance(expr, C) and b``: expr is a C in ``b``."""
    right, operator = op.child_by_field_name("right"), op.child_by_field_name("operator")
    if right is None or operator is None or operator.text != b"and" or not _same_node(child, right):
        return None
    tested = read_classes(op.child_by_field_name("left"), expr)
    return _one_of_them(tested, kind) if tested else None


def _comprehension_guard(
    comp: SyntaxNode, child: SyntaxNode, expr: bytes, *,
    read_classes: Callable[[SyntaxNode | None, bytes], list[str]], kind: str,
) -> tuple[str, str] | None:
    """``[... for x in it if isinstance(x, C)]``: x is a C in the element and in what comes after the ``if``. What is said of a name
    outside is not said of the ``for`` variable of that name."""
    clauses = [c for c in comp.named_children[1:] if c.type in ("for_in_clause", "if_clause")]
    before = clauses if _same_node(child, comp.named_children[0]) else list(itertools.takewhile(lambda c: not _same_node(c, child), clauses))
    excluded: list[str] = []
    for clause in reversed(before):
        if clause.type == "for_in_clause":
            if any(name.text == expr.split(b".", 1)[0] for name, _ in _loop_bindings(clause)):
                return _without(excluded) if excluded else _NO_TYPE
            continue
        for condition in _all_of(clause.named_children[0]):
            if tested := read_classes(condition, expr):
                return _all_but(tested, excluded, kind)
            if condition.type == "not_operator":
                excluded += read_classes(condition.child_by_field_name("argument"), expr)
    return _without(excluded) if excluded else None


def _all_of(condition: SyntaxNode | None) -> list[SyntaxNode]:
    """The conditions that all hold where this one does: both sides of ``a and b``."""
    condition = _unparenthesized(condition)
    if condition is None:
        return []
    operator = condition.child_by_field_name("operator") if condition.type == "boolean_operator" else None
    if operator is None or operator.type != "and":
        return [condition]
    return [part for side in ("left", "right") for part in _all_of(condition.child_by_field_name(side))]


def _earlier_guard(block: SyntaxNode, child: SyntaxNode, expr: bytes) -> tuple[tuple[str, str], SyntaxNode] | None:
    """Find the assert or exiting condition that checked a value earlier in this block."""
    excluded: list[str] = []
    negative: SyntaxNode | None = None
    for stmt in reversed([s for s in block.named_children if s.end_byte <= child.start_byte]):
        if stmt.type == "assert_statement" and stmt.named_children:
            guard = _condition_guard(stmt.named_children[0], expr, True)
        elif _leaves(stmt):
            guard = _condition_guard(stmt.child_by_field_name("condition"), expr, False)
        else:
            continue
        if guard is None:
            continue
        if negative is not None and any(way.binding != stmt for way in reaching(negative, expr, narrow_at=stmt) or ()):
            break  # The older check may describe a different value.
        if guard[0] == "checked_class":
            return _all_but(guard[1].split(" | "), excluded), stmt
        excluded.extend(guard[1].split(","))
        negative = negative or stmt
    return (_without(excluded), negative) if negative is not None else None


def _leaves(stmt: SyntaxNode) -> bool:
    """Whether it is an ``if`` without ``else`` that leaves its block whenever its condition holds."""
    if stmt.type != "if_statement":
        return False
    body = stmt.child_by_field_name("consequence")
    statements = [c for c in body.named_children if c.type != "comment"] if body is not None else []
    last = statements[-1].type if statements else ""
    return stmt.child_by_field_name("alternative") is None and last in (
        "return_statement", "raise_statement", "continue_statement", "break_statement")


def _same_node(a: Any, b: Any) -> bool:
    return (a.start_byte, a.end_byte, a.type) == (b.start_byte, b.end_byte, b.type)


def _isinstance_classes(cond: SyntaxNode | None, expr: bytes) -> list[str]:
    """The classes (names or ``mod.C``) of ``cond`` when it is ``isinstance(<expr>, C)``, ``(C, D)`` or ``C | D``; else none."""
    cond = _unparenthesized(cond)
    if cond is None or cond.type != "call":
        return []
    func, args = cond.child_by_field_name("function"), cond.child_by_field_name("arguments")
    if func is None or args is None or func.text != b"isinstance" or len(args.named_children) != 2 or args.named_children[0].text != expr:
        return []
    classes, todo = [], [args.named_children[1]]
    while todo:
        cls = todo.pop()
        if cls.type in ("tuple", "binary_operator"):
            todo.extend(reversed(cls.named_children))
        elif cls.type in ("identifier", "attribute"):
            classes.append(name_text(cls))
        elif cls.type != "comment":
            classes.append("")
    return classes


_GUARDS = {
    "except_clause": _except_guard,
    "while_statement": _branch_guard,
    "case_clause": _match_guard,
    "if_statement": _branch_guard,
    "elif_clause": _branch_guard,
    "conditional_expression": functools.partial(_ternary_guard, read_classes=_isinstance_classes, kind="checked_class"),
    "boolean_operator": functools.partial(_and_guard, read_classes=_isinstance_classes, kind="checked_class"),
    **dict.fromkeys(_COMPREHENSIONS, functools.partial(_comprehension_guard, read_classes=_isinstance_classes, kind="checked_class")),
}


_ORDINARY_GUARDS = {
    "block": _ordinary_earlier_guard,
    "except_clause": _except_guard,
    "if_statement": _ordinary_branch_guard,
    "elif_clause": _ordinary_branch_guard,
    "conditional_expression": functools.partial(_ternary_guard, read_classes=_ordinary_isinstance_classes, kind="annotation"),
    "boolean_operator": functools.partial(_and_guard, read_classes=_ordinary_isinstance_classes, kind="annotation"),
    **dict.fromkeys(_COMPREHENSIONS, functools.partial(_comprehension_guard, read_classes=_ordinary_isinstance_classes, kind="annotation")),
}


def _targets(target: Any) -> list[Any]:
    """The names and attributes that a target sets: both of ``a, b.c``, and not the ``b``, which keeps its object."""
    found, todo = [], [target]
    while todo:
        each = todo.pop()
        if each.type in _TARGET_GROUPS:
            todo += each.named_children
        else:
            found.append(each)
    return found


def _parse_callee(
    func_node: Any,
    call_line: int,
    arg_count: int,
    source_node_id: str,
    file_path: str,
    enclosing_class_id: str | None,
    *,
    is_called: bool = True,
) -> RawCall | None:
    """Build a RawCall from the callee expression of a call, with the place of the called name where it has one. *is_called*: not so for what is
    only named, ``self.__class__ = Other``: that makes no object of the class."""
    while func_node.type == "parenthesized_expression" and func_node.named_children:
        func_node = func_node.named_children[0]
    raw = _read_callee(func_node, call_line, arg_count, source_node_id, file_path, enclosing_class_id, is_called=is_called)
    name = func_node if func_node.type == "identifier" else func_node.child_by_field_name("attribute")
    if raw is None and func_node.type == "attribute" and name is not None:
        raw = RawCall(
            caller_node_id=source_node_id, caller_file=file_path, call_name=name_text(name), call_line=call_line, call_type="attribute",
            arg_count=arg_count, receiver="<expr>", attr_chain=None, enclosing_class_id=enclosing_class_id, unread=True,
        )
    if raw is not None and name is not None:
        place = (name.start_point[0] + 1, name.start_point[1])
        if raw.call_type == "own_class":  # a checker would tell what the word ``type`` is
            raw.written = place
        else:
            raw.at = place
            raw.span = _span(func_node) if name is not func_node else None
    elif raw is not None and func_node.type == "subscript":
        raw.value_at = (func_node.start_point[0] + 1, func_node.start_point[1])
    return raw


def _span(node: Any) -> Span:
    (line, column), (end_line, end_column) = node.start_point, node.end_point
    return line + 1, column, end_line + 1, end_column


def _read_callee(
    func_node: Any,
    call_line: int,
    arg_count: int,
    source_node_id: str,
    file_path: str,
    enclosing_class_id: str | None,
    *,
    is_called: bool,
) -> RawCall | None:
    """What our own rules make of the callee expression; None when they cannot tell what a method is called on."""
    if func_node.type == "identifier":
        # Simple call: foo()
        name = func_node.text.decode("utf-8", errors="replace")
        return RawCall(
            caller_node_id=source_node_id,
            caller_file=file_path,
            call_name=name,
            call_line=call_line,
            call_type="simple",
            arg_count=arg_count,
            receiver=None,
            attr_chain=None,
            enclosing_class_id=enclosing_class_id,
        )

    if is_called and enclosing_class_id and (read := _class_read(func_node)) is not None:
        return RawCall(
            caller_node_id=source_node_id, caller_file=file_path, call_name=read[0], call_line=call_line, call_type="own_class",
            arg_count=arg_count, receiver=read[1], attr_chain=None, enclosing_class_id=enclosing_class_id,
        )

    if func_node.type == "attribute":
        return _parse_attribute_callee(func_node, call_line, arg_count, source_node_id, file_path, enclosing_class_id)
    hint = _receiver_expr_hint(func_node)
    if hint is None:
        return None
    return RawCall(  # make()(x), checks[0](x): a call of what the expression gives (``_value_called``)
        caller_node_id=source_node_id, caller_file=file_path, call_name=_NO_NAME, call_line=call_line, call_type="simple",
        arg_count=arg_count, receiver=None, attr_chain=None, enclosing_class_id=enclosing_class_id, receiver_hint=hint,
    )


def _class_read(func_node: Any) -> tuple[str, str] | None:
    """What reads the class of an object, and the name of the object, in ``type(self)`` and ``self.__class__``."""
    if func_node.type == "attribute":
        read, of = func_node.child_by_field_name("attribute"), func_node.child_by_field_name("object")
        named = read is not None and of is not None and read.text == b"__class__" and of.type == "identifier"
        return ("__class__", name_text(of)) if named else None
    fn, args = (func_node.child_by_field_name(part) if func_node.type == "call" else None for part in ("function", "arguments"))
    given = args.named_children if args is not None else []
    if fn is None or fn.text != b"type" or [one.type for one in given] != ["identifier"]:
        return None
    return "type", name_text(given[0])


def _parse_attribute_callee(
    func_node: Any,
    call_line: int,
    arg_count: int,
    source_node_id: str,
    file_path: str,
    enclosing_class_id: str | None,
) -> RawCall | None:
    """Build a RawCall for ``<obj>.m(...)``: super, a call's result, self, a guard-narrowed receiver, self.x, a
    name, or a chain."""
    obj = func_node.child_by_field_name("object")
    attr = func_node.child_by_field_name("attribute")
    if not obj or not attr:
        return None
    method_name = attr.text.decode("utf-8", errors="replace")

    # Chained call: ``super().m()``, ``T(...).m()``, ``f(...).m()``, ``a.f(...).m()``. The inner call is
    # found separately by recursion; the outer one is typed by what the inner returns.
    if obj.type == "call":
        inner = obj.child_by_field_name("function")
        if inner is not None and inner.type == "identifier" and inner.text == b"super":
            return RawCall(
                caller_node_id=source_node_id, caller_file=file_path, call_name=method_name,
                call_line=call_line, call_type="super_method", arg_count=arg_count, receiver="super",
                attr_chain=None, enclosing_class_id=enclosing_class_id,
            )
        return _typed_receiver_call(
            obj, "<call>", method_name, call_line, arg_count, source_node_id, file_path, enclosing_class_id,
        )

    # self.method()
    if obj.type == "identifier" and obj.text.decode("utf-8", errors="replace") == "self":
        guard, checked_at = _receiver_check(func_node, obj)
        return RawCall(
            caller_node_id=source_node_id,
            caller_file=file_path,
            call_name=method_name,
            call_line=call_line,
            call_type="self_method",
            arg_count=arg_count,
            receiver="self",
            attr_chain=None,
            enclosing_class_id=enclosing_class_id,
            receiver_hint=guard if guard is not None and guard[0] == "checked_class" else None,
            guarded=guard is not None and guard[0] == "checked_class",
            ordinary_guard_at=checked_at,
        )

    # ``x.m()`` / ``self.x.m()`` under ``except E as x`` or ``if isinstance(x, C)``: x is that class here
    narrowed = _narrowed_call(func_node, obj, method_name, call_line, arg_count, source_node_id, file_path, enclosing_class_id)
    if narrowed is not None:
        return narrowed

    # self.client.method()
    if obj.type == "attribute":
        inner_obj = obj.child_by_field_name("object")
        inner_attr = obj.child_by_field_name("attribute")
        if inner_obj and inner_obj.type == "identifier" and inner_obj.text.decode("utf-8", errors="replace") == "self" and inner_attr:
            attr_name = inner_attr.text.decode("utf-8", errors="replace")
            return RawCall(
                caller_node_id=source_node_id,
                caller_file=file_path,
                call_name=method_name,
                call_line=call_line,
                call_type="self_attr_method",
                arg_count=arg_count,
                receiver="self",
                attr_chain=[attr_name, method_name],
                enclosing_class_id=enclosing_class_id,
            )

    # obj.method() -- generic attribute call
    if obj.type == "identifier":
        receiver_name = obj.text.decode("utf-8", errors="replace")
        return RawCall(
            caller_node_id=source_node_id,
            caller_file=file_path,
            call_name=method_name,
            call_line=call_line,
            call_type="attribute",
            arg_count=arg_count,
            receiver=receiver_name,
            attr_chain=None,
            enclosing_class_id=enclosing_class_id,
        )

    # ``a.b.m()``, ``a[k].m()``, ``self.a.b.m()``: typed step by step at resolution
    return _typed_receiver_call(
        obj, _chain_receiver(obj), method_name, call_line, arg_count, source_node_id, file_path, enclosing_class_id,
    )


def _chain_receiver(node: Any) -> str:
    """The receiver text of ``<chain>.m()``: a dotted name ``a.b.c`` keeps its text, which ``import a.b.c`` binds
    (tier 2), unless it starts at ``self``; anything else is ``<expr>``."""
    parts: list[str] = []
    while node is not None and node.type == "attribute":
        attr = node.child_by_field_name("attribute")
        parts.append(attr.text.decode("utf-8", errors="replace") if attr is not None else "")
        node = node.child_by_field_name("object")
    if node is None or node.type != "identifier" or node.text == b"self" or "" in parts:
        return "<expr>"
    return ".".join([node.text.decode("utf-8", errors="replace"), *reversed(parts)])


def _narrowed_call(
    func_node: Any, obj: Any, method_name: str, call_line: int, arg_count: int,
    source_node_id: str, file_path: str, enclosing_class_id: str | None,
) -> RawCall | None:
    """``x.m()`` / ``a.b.m()`` where a guard around the call names the receiver's class or rules classes out
    (``_guard_binding``)."""
    hint, checked_at = _receiver_check(func_node, obj)
    if hint is not None and hint[0] == "not_instance":
        hint = _all_but_these(hint, _receiver_expr_hint(obj))
    if hint is None:
        return None
    receiver = obj.text.decode("utf-8", errors="replace") if obj.type == "identifier" else "<expr>"
    call = _typed_receiver_call(
        obj, receiver, method_name, call_line, arg_count, source_node_id, file_path, enclosing_class_id, hint,
    )
    if call is not None:
        call.guarded = checked_at is not None
        call.ordinary_guard_at = checked_at
    return call


def _typed_receiver_call(
    obj: Any, receiver: str, method_name: str, call_line: int, arg_count: int,
    source_node_id: str, file_path: str, enclosing_class_id: str | None, hint: tuple[str, str] | None = None,
) -> RawCall | None:
    """``<obj>.m()`` typed at resolution from ``hint`` (a guard's class), else from ``obj``'s ``_receiver_expr_hint``
    (``receiver`` ``<call>`` / ``<expr>`` for a call or a chain); None when there is none (never matched by name)."""
    guarded, hint = hint is not None, hint or _receiver_expr_hint(obj)
    if hint is None:
        return None
    return RawCall(
        caller_node_id=source_node_id, caller_file=file_path, call_name=method_name,
        call_line=call_line, call_type="attribute", arg_count=arg_count, receiver=receiver,
        attr_chain=None, enclosing_class_id=enclosing_class_id, receiver_hint=hint, guarded=guarded,
        ordinary_hint=_receiver_expr_hint(obj) if guarded else None,
    )


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------


def _resolve_call(
    call: RawCall,
    same_file_index: dict[tuple[str, str], str],
    import_name_index: Mapping[tuple[str, str], str],
    class_method_index: dict[tuple[str, str], str],
    name_to_nodes: dict[str, list[Node]],
    graph: KnowledgeGraph,
    stats: _ResolutionStats,
    module_import_names: dict[str, frozenset[str]] | None = None,
    classes: _ClassResolver | None = None,
) -> Edge | None:
    """Resolve a single call through the 4-tier cascade. First match wins."""
    stats.total += 1
    if call.text_methods and classes is not None:
        return _resolve_text_method(call, classes)
    if call.call_type in ("path", "named"):
        return _resolve_path(call, classes, stats)
    simple = call.call_type == "simple"
    # A bare name bound in the caller's own scope is that local binding, never a
    # module-level symbol; one bound by a local import is resolved only via imports.
    local = simple and call.call_name in call.local_names
    local_import = simple and call.call_name in call.local_imports

    # A simple call to the enclosing function's own name is recursion: it binds
    # to the caller itself. Stop here, so it never falls through to the fuzzy
    # tier (which would link an unrelated same-named function elsewhere). An import
    # in the function that takes the name is what the call runs instead.
    if simple and not local_import and same_file_index.get((call.caller_file, call.call_name)) == call.caller_node_id:
        stats.resolved += 1
        stats.self_calls += 1
        return None

    # A bare call to a nested def visible from here (own or an enclosing def's): that def's node.
    if simple and call.local_defs and call.call_name in call.local_defs:
        target = call.local_defs[call.call_name]
        stats.resolved += 1
        if target == call.caller_node_id:
            stats.self_calls += 1
            return None
        stats.same_file += 1
        return Edge(
            source_id=call.caller_node_id,
            target_id=target,
            type=EdgeType.CALLS,
            confidence=1.0,
            metadata=_build_edge_metadata(call, "same_file"),
        )

    # ``type(self)(...)``, ``self.__class__(...)``: a constructor call on the class of the object, the enclosing one or one below
    if call.call_type == "own_class":
        bound = call.local_names | call.local_imports | call.file_defs
        if not call.on_own or call.enclosing_class_id is None:  # another object, whose class is not known here
            return None
        if call.call_name in bound or import_name_index.get((call.caller_file, call.call_name)):  # another ``type``
            return None
        stats.resolved += 1
        stats.receiver_method += 1
        return Edge(
            source_id=call.caller_node_id,
            target_id=call.enclosing_class_id,
            type=EdgeType.CALLS,
            confidence=0.8,
            metadata=_build_edge_metadata(call, "receiver_method"),
        )

    # ``cls(...)`` in a classmethod (or ``__new__``): a constructor call on the enclosing class
    if simple and call.call_name == "cls" and call.enclosing_class_id:
        caller = graph.get_node(call.caller_node_id)
        if caller is not None and ("@classmethod" in (caller.decorators or []) or caller.name in ("__new__", "__init_subclass__")):
            stats.resolved += 1
            stats.receiver_method += 1
            return Edge(
                source_id=call.caller_node_id,
                target_id=call.enclosing_class_id,
                type=EdgeType.CALLS,
                confidence=0.8,
                metadata=_build_edge_metadata(call, "receiver_method"),
            )

    if local:
        stats.scope_bound += 1
        stats.skipped += 1
        return None

    # Tier 1: Same-file (confidence 1.0) -- simple calls only
    edge = None if local_import else _resolve_tier1(call, same_file_index, graph, classes)
    if edge is not None:
        stats.resolved += 1
        stats.same_file += 1
        return edge

    # Tier 2: Import-resolved (confidence 1.0)
    # ``x.m()`` where x is bound in the caller's scope is not the imported x
    receiver_local = call.call_type == "attribute" and (call.receiver or "").split(".", 1)[0] in call.local_names
    edge = None if receiver_local else _resolve_tier2(call, import_name_index, class_method_index, classes)
    if edge is not None:
        stats.resolved += 1
        stats.import_resolved += 1
        return edge

    # Tier 3: Receiver method (confidence 0.8)
    edge = _resolve_tier3(call, class_method_index, import_name_index, same_file_index, graph, classes)
    if edge is not None:
        stats.resolved += 1
        stats.receiver_method += 1
        return edge

    # Tier 4: Global fuzzy (confidence 0.5) -- simple calls only. A bare name the
    # file or function imports, that tiers 1-2 did not resolve, comes from outside
    # the repo: never match it by name.
    if simple and (local_import or call.call_name in (module_import_names or {}).get(call.caller_file, ())):
        stats.scope_bound += 1
        stats.skipped += 1
        return None
    # ... nor a name the calling file defines itself in a scope the parser does not extract, or imports in another function
    own = classes is not None and classes.own_imports.has(call.caller_file, call.call_name)
    if simple and (call.call_name in call.file_defs or own):
        stats.scope_bound += 1
        stats.skipped += 1
        return None
    edge = _resolve_tier4(call, name_to_nodes)
    if edge is not None:
        stats.resolved += 1
        stats.global_fuzzy += 1
        return edge

    stats.skipped += 1
    logger.debug(
        "Unresolved call: %s (type=%s) in %s at line %d",
        call.call_name,
        call.call_type,
        call.caller_file,
        call.call_line,
    )
    return None


def _resolve_path(call: RawCall, classes: _ClassResolver | None, stats: _ResolutionStats) -> Edge | None:
    """What a path written as text names, or a name that an object's own method is given. It only may be used as one: nothing here says
    what is done with the text."""
    target = None
    if call.call_type == "named":
        if call.on_own and call.enclosing_class_id is not None and classes is not None:
            beside = classes.same_file.get((call.caller_file, call.call_name)) or ""  # a function beside a class that has none of the name
            target = classes.lookup(call.enclosing_class_id, call.call_name) or (beside if beside.endswith(f":{NodeKind.FUNCTION}") else None)
    elif call.receiver and classes is not None:
        target = classes.at_path(call.receiver)
    if target is None or target == call.caller_node_id:
        stats.skipped += 1
        return None
    stats.resolved += 1
    stats.import_resolved += 1
    return Edge(
        source_id=call.caller_node_id, target_id=target, type=EdgeType.REFERENCES, confidence=MAY_RUN,
        metadata=_build_edge_metadata(call, "import_resolved"),
    )


def _resolve_tier1(
    call: RawCall,
    same_file_index: dict[tuple[str, str], str],
    graph: KnowledgeGraph,
    classes: _ClassResolver | None,
) -> Edge | None:
    """Tier 1: Same-file resolution (confidence 1.0). Simple calls only. A class body's own statements see the classes
    it holds first (``class Manager: ...`` then ``objects = Manager()``)."""
    if call.call_type != "simple":
        return None
    body, _, kind = call.caller_node_id.rpartition(":")
    held = f"{body}.{call.call_name}:{kind}" if kind == NodeKind.CLASS else None
    target_id = _existing(graph, held) or same_file_index.get((call.caller_file, call.call_name))
    if target_id is None and classes is not None:
        target_id = classes.constant(call.caller_file, call.call_name)
    if target_id is None:
        return None
    # Don't create self-referential edges
    if target_id == call.caller_node_id:
        return None
    return Edge(
        source_id=call.caller_node_id,
        target_id=target_id,
        type=EdgeType.CALLS,
        confidence=1.0,
        metadata=_build_edge_metadata(call, "same_file"),
    )


def _resolve_tier2(
    call: RawCall,
    import_name_index: Mapping[tuple[str, str], str],
    class_method_index: dict[tuple[str, str], str],
    classes: _ClassResolver | None = None,
) -> Edge | None:
    """Tier 2: Import-resolved (confidence 1.0)."""
    if call.call_type == "simple":
        target_id = import_name_index.get((call.caller_file, call.call_name))
        if target_id is None and classes is not None:
            target_id = classes.star_member(call.caller_file, call.call_name)
        if target_id is not None:
            return Edge(
                source_id=call.caller_node_id,
                target_id=target_id,
                type=EdgeType.CALLS,
                confidence=1.0,
                metadata=_build_edge_metadata(call, "import_resolved"),
            )

    # For attribute calls: receiver.method() where receiver is an imported name
    if call.call_type == "attribute" and call.receiver:
        target_id = import_name_index.get((call.caller_file, call.receiver))
        if target_id is None and classes is not None:
            target_id = classes.star_member(call.caller_file, call.receiver)
        if classes is not None:
            named = classes.behind(target_id or classes.constant(call.caller_file, call.receiver))
            target_id = named or classes.module_of(call.receiver, call.caller_file)
        if target_id is not None:
            # The import resolves to a class -- look up the method on it -- or to a
            # module: a name it defines at top level, else one it imports (re-export).
            method_id = class_method_index.get((target_id, call.call_name))
            if method_id is None and classes is not None:
                method_id = classes.module_member(target_id, call.call_name)
            if method_id is not None:
                return Edge(
                    source_id=call.caller_node_id,
                    target_id=method_id,
                    type=EdgeType.CALLS,
                    confidence=1.0,
                    metadata=_build_edge_metadata(call, "import_resolved"),
                )

    return None


def _module_member(
    module_id: str, name: str, same_file_index: dict[tuple[str, str], str], import_name_index: Mapping[tuple[str, str], str],
) -> str | None:
    """What ``m.<name>`` is, ``module_id`` being module m's File node: a top-level def or class of m, else a name m
    imports (a re-export: ``from .core import Option`` in a package's ``__init__.py``). A submodule, or a
    ``module_id`` that is not a module, -> None."""
    if not module_id.endswith(f":{NodeKind.FILE}"):
        return None
    module_file = module_id.rsplit(":", 2)[0]
    member = same_file_index.get((module_file, name)) or import_name_index.get((module_file, name))
    return member if member is not None and not member.endswith(f":{NodeKind.FILE}") else None


def _resolve_tier3(
    call: RawCall,
    class_method_index: dict[tuple[str, str], str],
    import_name_index: Mapping[tuple[str, str], str],
    same_file_index: dict[tuple[str, str], str],
    graph: KnowledgeGraph,
    classes: _ClassResolver | None = None,
) -> Edge | None:
    """Tier 3: Receiver method resolution (confidence 0.8)."""
    if classes is None:
        classes = _ClassResolver(graph, import_name_index, same_file_index, class_method_index)

    # self.method() / cls.method() -- the enclosing class or its bases
    is_cls = call.call_type == "attribute" and call.receiver == "cls" and call.receiver_hint is None
    if (call.call_type == "self_method" or is_cls) and call.enclosing_class_id:
        guarded = call.receiver_hint if call.call_type == "self_method" else None  # ``isinstance(self, C)``: C's method first
        named = classes.from_hint(guarded, call.caller_file, call.enclosing_class_id, call.scope_hints) if guarded is not None else None
        named_first = named is not None and classes._is_subclass(named, call.enclosing_class_id)
        seen = [(owner, classes.lookup(owner, call.call_name)) for owner in (named, call.enclosing_class_id) if owner is not None]
        found = [(owner, method_id) for owner, method_id in seen if method_id is not None]
        if found:  # a C that is no subclass: a class with both as bases runs that of the base it names first
            either = not named_first and len({method_id for _, method_id in found}) > 1
            owner, method_id = classes.ways.take(found, unsure=True) if either else found[0]
            return Edge(
                source_id=call.caller_node_id,
                target_id=method_id,
                type=EdgeType.CALLS,
                confidence=0.8,
                metadata={**_build_edge_metadata(call, "receiver_method"), "dispatch_from": owner},
            )

    # super().method() -- the bases of the enclosing class
    if call.call_type == "super_method" and call.enclosing_class_id:
        method_id = classes.lookup_bases(call.enclosing_class_id, call.call_name)
        if method_id is not None:
            return Edge(
                source_id=call.caller_node_id,
                target_id=method_id,
                type=EdgeType.CALLS,
                confidence=0.8,
                metadata=_build_edge_metadata(call, "receiver_method"),
            )

    # self.client.method() -- resolve self.client's type, then look up method
    if call.call_type == "self_attr_method" and call.enclosing_class_id and call.attr_chain:
        attr_name = call.attr_chain[0]  # "client"
        method_name = call.attr_chain[1]  # "method"

        resolved_class_id = classes.attr_type(call.enclosing_class_id, attr_name) or _resolve_self_attr_type(
            call.enclosing_class_id,
            attr_name,
            class_method_index,
            import_name_index,
            same_file_index,
            graph,
        )
        if resolved_class_id is not None:
            method_id = classes.lookup(resolved_class_id, method_name)
            if method_id is not None:
                meta = _build_edge_metadata(call, "receiver_method")
                _mark_declared(meta, resolved_class_id, classes.exact_attr(call.enclosing_class_id, attr_name, None))
                return Edge(
                    source_id=call.caller_node_id,
                    target_id=method_id,
                    type=EdgeType.CALLS,
                    confidence=0.8,
                    metadata=meta,
                )

    # x.method() where x has a known type: from the caller's scope, or from the module an imported x comes from
    typed = classes.ways.once(call, lambda: _receiver_type(call, classes)) if call.call_type == "attribute" else None
    method_id = classes.lookup(typed[0], call.call_name) if typed is not None else None
    if typed is None or method_id is None:
        return None
    meta = _build_edge_metadata(call, "receiver_method")
    _mark_declared(meta, *typed)
    return Edge(source_id=call.caller_node_id, target_id=method_id, type=EdgeType.CALLS, confidence=0.8, metadata=meta)


def _resolve_text_method(call: RawCall, classes: _ClassResolver) -> Edge | None:
    typed = classes.ways.once(call, lambda: _receiver_type(call, classes, class_objects=False))
    if typed is None or _on_class_object(call, classes):
        return None
    owner, exact = typed
    target = _text_target(owner, call.text_methods, classes)
    if target is None:
        if exact is None:
            meta = _build_edge_metadata(call, "text_protocol")
            meta["text_hooks"] = list(call.text_methods)
            key = (call.caller_node_id, owner, call.call_line, call.call_at, call.text_methods)
            classes.open_text_calls[key] = (call.caller_node_id, owner, meta)
        return None
    name = target.rsplit(":", 2)[1].rsplit(".", 1)[-1]
    made = replace(call, call_name=name, arg_count=int(name == "__format__"))
    meta = _build_edge_metadata(made, "text_protocol")
    if exact is None:
        meta["dispatch_from"] = owner
        meta["text_hooks"] = list(call.text_methods)
    return Edge(call.caller_node_id, target, EdgeType.CALLS, 0.8, meta)


def _text_target(owner: str, hooks: Sequence[str], classes: _ClassResolver) -> str | None:
    for name in hooks:
        target = classes.lookup(owner, name)
        method = classes.graph.get_node(target) if target is not None else None
        declared = classes._class_around(method) if method is not None else None
        for cid in classes.lineage(owner):
            if cid == declared:
                return target
            cls = classes.graph.get_node(cid)
            if cls is not None and classes._binds(cls, name):
                return None
            if method is None and len(hooks) > 1 and not _text_inherits_default(cid, name, classes):
                return None
    return None


def _text_inherits_default(class_id: str, hook: str, classes: _ClassResolver) -> bool:
    """An unknown base may implement the hook. Built-in exceptions use object's empty-format fallback."""
    bases = classes._bases(class_id)
    if all(None not in options for options, _ in bases):
        return True
    cls = classes.graph.get_node(class_id)
    statement = classes.statement(cls) if cls is not None else None
    if hook != "__format__" or cls is None or statement is None:
        return False
    names = [name for name in (cls.metadata or {}).get("base_classes", ()) if "=" not in name]
    for name, (options, unsure) in zip(names, bases, strict=True):
        if None not in options:
            continue
        builtin = getattr(builtins, name, None)
        if (
            unsure
            or not isinstance(builtin, type)
            or not issubclass(builtin, BaseException)
            or builtin.__format__ is not object.__format__
            or not _is_builtin(_module_of(statement), name, reads=True)
        ):
            return False
    return True


def _mark_declared(meta: dict[str, Any], class_id: str, exact: _Exact) -> None:
    """Say on a link that its receiver is declared to be of the class, or that it is so if a subclass has a member of its own."""
    if exact is None:
        meta["dispatch_from"] = class_id
    elif exact:
        meta[_DISPATCH_IF] = [class_id, sorted(map(list, exact))]


def _unless_its_own(found: _Exact, on: _Exact, owner: str, member: str) -> _Exact:
    """``found`` for what a member gives, where ``on`` tells of the object that is asked: one of a class below ``owner`` can have
    another member of the name."""
    return None if found is None else found | ({(owner, member)} if on is None else on)


def _call_of_a_value(call: RawCall, classes: _ClassResolver, *, by_type: bool = False) -> Edge | None:
    """A call of no function's or method's name: of an object (``fail = Fail()``, then ``fail()`` runs ``Fail.__call__``),
    or of a class that a parameter, a variable or an attribute holds (``kind: type[Cart]``, then ``kind()``), or that is
    nested in the object's class (``self.Item()``). ``by_type``: the ``__call__`` of the type that is written for the value."""
    if call.call_type == "simple":
        found = _value_called(call, classes, by_type=by_type)
    else:
        owner = _owner_of_called(call, classes)
        own = call.call_type == "self_method"
        found = classes.called_attribute(owner[0], call.call_name, owner[1], own=own, by_type=by_type) if owner is not None else None
        if found is None and owner is None and call.call_type == "attribute" and call.receiver not in call.local_names:
            found = classes.called_module_value(call.caller_file, f"{call.receiver}.{call.call_name}", by_type=by_type)
    if found is None or found[0] in (call.caller_node_id, _NO_NODE) or (by_type and not found[0].endswith(_CALL_METHOD)):
        return None
    target, cls, exact = found
    meta = _build_edge_metadata(call, "receiver_method")
    if cls is not None:
        _mark_declared(meta, cls, exact)
    return Edge(source_id=call.caller_node_id, target_id=target, type=EdgeType.CALLS, confidence=0.8, metadata=meta)


def _is_given(edge: Edge) -> bool:
    """Whether a call runs a def that something gave back, and no method of an object."""
    meta = edge.metadata or {}
    return meta.get("resolution_tier") == "receiver_method" and edge.target_id.endswith(f":{NodeKind.FUNCTION}")


def _value_called(call: RawCall, classes: _ClassResolver, *, by_type: bool) -> _Called | None:
    """``f()``: what the value of f runs, as the caller's scope types it, else the module that f is imported from; ``make()()``:
    what the value that make gives runs."""
    hint = call.receiver_hint or (call.scope_hints or {}).get(call.call_name)
    if hint is not None:
        head = _named_first(hint)
        if (
            hint[0] == "item_of"
            and head in call.local_names - call.local_imports
            and head not in (call.scope_hints or {})
            and head not in ("self", "cls")
        ):
            return None
        return classes.called_value(hint, call.caller_file, call.enclosing_class_id, call.scope_hints, by_type=by_type)
    if call.call_name in call.local_names or call.call_name in (call.local_defs or {}):
        return None
    return classes.called_module_value(call.caller_file, call.call_name, by_type=by_type)


def _owner_of_called(call: RawCall, classes: _ClassResolver) -> tuple[str, _Exact] | None:
    """The class of ``x`` in ``x.f()``, and ``exact`` of it."""
    if call.call_type == "self_method" or (call.receiver == "cls" and call.receiver_hint is None):
        return (call.enclosing_class_id, None) if call.enclosing_class_id is not None else None
    if call.call_type == "self_attr_method" and call.enclosing_class_id and call.attr_chain:
        cls = classes.attr_type(call.enclosing_class_id, call.attr_chain[0])
        return (cls, classes.exact_attr(call.enclosing_class_id, call.attr_chain[0], None)) if cls is not None else None
    return classes.ways.once(call, lambda: _receiver_type(call, classes)) if call.call_type == "attribute" else None


def _by_default(call: RawCall, classes: _ClassResolver, given: tuple[str, str]) -> tuple[str, _Exact] | None:
    """As ``_receiver_type`` for a parameter that may be what its default names, read where the ``def`` stands. Possible, never certain: a
    caller can hand in another."""
    scope = classes.module_hints(call.caller_file)
    cls = classes.from_hint(given, call.caller_file, None, scope)
    if cls is None and (name := _written(given)) is not None:  # ``main=views.MAIN``
        value = classes.imported_value(call.caller_file, name)
        cls = value[0] if value is not None else None
    cls = classes.ways.take([cls, None], unsure=True) if cls is not None else None
    return (cls, classes.exact(given, call.caller_file, None, scope)) if cls is not None else None


def _receiver_type(call: RawCall, classes: _ClassResolver, *, class_objects: bool = True) -> tuple[str, _Exact] | None:
    """The class of ``x`` in ``x.m()``, and whether it is of just that class (``exact``; else a subclass may run instead). A hint
    of the caller's scope types x; else an x the caller does not bind itself is a class object
    (``Cart.empty()``: exactly that class), or an imported value (``from m import x``, ``m.x``) of the type m's module
    scope gives it."""
    hint = call.receiver_hint
    head = _named_first(hint) if hint else (call.receiver or "").partition(".")[0]
    if head is not None and head in call.defaults and head not in (call.scope_hints or {}):
        return _by_default(call, classes, _with_first(hint or _with_first(("name", ""), call.receiver or ""), call.defaults[head]))
    if hint and head in call.local_names - call.local_imports and head not in (call.scope_hints or {}) and head not in ("self", "cls"):
        if call.guarded:
            classes._undecided()
        return None  # ``views.View()`` where ``views`` is a parameter, not the module that the file imports
    cls = classes.from_hint(hint, call.caller_file, call.enclosing_class_id, call.scope_hints) if hint else None
    if cls is not None and hint is not None:
        return cls, classes.exact(hint, call.caller_file, call.enclosing_class_id, call.scope_hints)
    if call.guarded and hint is not None and hint[0] not in ("not_instance", "checked_class"):
        if classes._builtin_type(hint, call.caller_file, call.enclosing_class_id, call.scope_hints, 0) is None:
            classes._undecided()
    receiver = call.receiver or ""
    if receiver.partition(".")[0] in call.local_names:
        return None
    named = classes.class_object(receiver, call.caller_file) if class_objects else None
    return (named, _SURELY) if named is not None else classes.imported_value(call.caller_file, receiver)


def _resolve_self_attr_type(
    class_node_id: str,
    attr_name: str,
    class_method_index: dict[tuple[str, str], str],
    import_name_index: Mapping[tuple[str, str], str],
    same_file_index: dict[tuple[str, str], str],
    graph: KnowledgeGraph,
) -> str | None:
    """Resolve self.attr to the class node ID of the attribute's type.

    Strategy:
    1. Find __init__ method on the class
    2. Parse __init__ parameters for type annotations (e.g., client: SomeClient)
    3. Check class-level type annotations in the class body
    4. Resolve the type name to a class node via import/same-file index
    """
    # Extract file_path from class_node_id
    parts = class_node_id.rsplit(":", 2)
    if len(parts) < 3:
        return None
    file_path = parts[0]

    # Step 1: Look for __init__ and parse parameter types
    init_id = class_method_index.get((class_node_id, "__init__"))
    if init_id:
        init_node = graph.get_node(init_id)
        if init_node and init_node.parameters:
            type_name = _extract_param_type(init_node.parameters, attr_name)
            if type_name:
                resolved = _resolve_type_name(type_name, file_path, import_name_index, same_file_index)
                if resolved:
                    return resolved

    # Step 2: Check class body for type annotations
    class_node = graph.get_node(class_node_id)
    if class_node and class_node.metadata:
        fields = class_node.metadata.get("fields")
        if isinstance(fields, dict) and attr_name in fields:
            type_name = fields[attr_name]
            resolved = _resolve_type_name(type_name, file_path, import_name_index, same_file_index)
            if resolved:
                return resolved

    logger.debug("Could not resolve self.%s type in class %s", attr_name, class_node_id)
    return None


def _extract_param_type(parameters: str, param_name: str) -> str | None:
    """Extract type annotation for a parameter from a parameter string.

    Parameters string example: "(self, client: SomeClient, timeout: int = 30)"
    """
    for match in _PARAM_TYPE_RE.finditer(parameters):
        if match.group(1) == param_name:
            return match.group(2)
    return None


def _resolve_type_name(
    type_name: str,
    file_path: str,
    import_name_index: Mapping[tuple[str, str], str],
    same_file_index: dict[tuple[str, str], str],
) -> str | None:
    """Resolve a type name to a class node ID."""
    # Check import index first (most common case)
    target_id = import_name_index.get((file_path, type_name))
    if target_id is not None:
        return target_id

    # Check same-file index
    target_id = same_file_index.get((file_path, type_name))
    if target_id is not None:
        return target_id

    return None


def _resolve_tier4(
    call: RawCall,
    name_to_nodes: dict[str, list[Node]],
) -> Edge | None:
    """Tier 4: Global fuzzy match (confidence 0.5). Simple calls only."""
    if call.call_type != "simple":
        return None

    # Blocklist check -- only applies to tier 4
    if call.call_name in BUILTIN_BLOCKLIST:
        return None

    candidates = name_to_nodes.get(call.call_name)
    if not candidates:
        return None

    # Filter out self-references
    candidates = [c for c in candidates if c.id != call.caller_node_id]
    if not candidates:
        return None

    if len(candidates) == 1:
        return Edge(
            source_id=call.caller_node_id,
            target_id=candidates[0].id,
            type=EdgeType.CALLS,
            confidence=0.5,
            metadata=_build_edge_metadata(call, "global_fuzzy"),
        )

    # Multiple candidates: pick closest by directory distance
    scored = sorted(candidates, key=lambda c: _directory_distance(call.caller_file, c.file_path))

    # If the top two have the same distance, it's ambiguous -- skip
    if len(scored) >= 2 and _directory_distance(call.caller_file, scored[0].file_path) == _directory_distance(call.caller_file, scored[1].file_path):
        logger.debug(
            "Ambiguous global fuzzy match for '%s' in %s -- skipping",
            call.call_name,
            call.caller_file,
        )
        return None

    return Edge(
        source_id=call.caller_node_id,
        target_id=scored[0].id,
        type=EdgeType.CALLS,
        confidence=0.5,
        metadata=_build_edge_metadata(call, "global_fuzzy"),
    )


# ---------------------------------------------------------------------------
# Utilities
# ---------------------------------------------------------------------------


def _directory_distance(file_a: str, file_b: str) -> int:
    """Count non-shared path components between two file paths.

    Lower = closer. Same directory = 0.
    """
    parts_a = Path(file_a).parent.parts
    parts_b = Path(file_b).parent.parts
    shared = 0
    for a, b in zip(parts_a, parts_b):
        if a == b:
            shared += 1
        else:
            break
    return (len(parts_a) - shared) + (len(parts_b) - shared)
