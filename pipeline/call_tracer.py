"""Extract call expressions and resolve them to CALLS edges via 4-tier resolution.

Pipeline stage: takes a KnowledgeGraph enriched with IMPORTS edges (Phase 4),
extracts call expressions from function/method bodies via tree-sitter, resolves
each through a tiered strategy, and creates CALLS edges with confidence scoring.

Resolution tiers (first match wins):
  1. Same-file   (1.0) -- call name matches a symbol defined in the same file
  2. Import-resolved (1.0) -- call name was imported into this file
  3. Receiver method (0.8) -- self.method(), self.client.method(), obj.method()
  4. Global fuzzy (0.5) -- unique name match across the codebase (blocklist applied)"""

from __future__ import annotations

import functools
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tree_sitter import Parser

from code_intel.constants import MAY_RUN as MAY_RUN
from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph, is_derived
from code_intel.models import Edge, Node
from pipeline._call_tracing.bindings import _NOBODY_KNOWS
from pipeline._call_tracing.bindings import _collect_receiver_hints as _collect_receiver_hints
from pipeline._call_tracing.callee_syntax import _parse_call_node as _parse_call_node
from pipeline._call_tracing.callee_syntax import _walk_for_calls as _walk_for_calls
from pipeline._call_tracing.dispatch import _DISPATCH_IF, _call_of_a_value, _is_given, _on_class_object, _resolve_call, _resolve_guarded
from pipeline._call_tracing.dispatch import _receiver_type as _receiver_type
from pipeline._call_tracing.imports import _NONE_OF_ITS_OWN, _has_method, _links, _ResolutionStats
from pipeline._call_tracing.indices import (
    _build_class_method_index,
    _build_import_name_index,
    _build_name_to_nodes_index,
    _build_same_file_index,
)
from pipeline._call_tracing.indices import import_bound_names as import_bound_names
from pipeline._call_tracing.indices import import_edges as import_edges
from pipeline._call_tracing.indices import names_imported_by_file as names_imported_by_file
from pipeline._call_tracing.model import PY_LANGUAGE as PY_LANGUAGE
from pipeline._call_tracing.model import RawCall as RawCall
from pipeline._call_tracing.model import _is_property as _is_property
from pipeline._call_tracing.model import _Named as _Named
from pipeline._call_tracing.model import logger as logger
from pipeline._call_tracing.passes import (
    _MADE_UNLESS,
    _OPEN_SELF_CALLS,
    _OPEN_TEXT_CALLS,
    _add_constructor_inits,
    _add_override_dispatch,
    _as_reference,
    _checked,
    _FieldUses,
    _is_open_self_call,
    _place_of_use,
    _said,
    _set_own,
    _through_aliases,
    _VariableUses,
)
from pipeline._call_tracing.passes import _keeps_what_is_set as _keeps_what_is_set
from pipeline._call_tracing.passes import is_fuzzy as is_fuzzy
from pipeline._call_tracing.resolver import _ClassResolver as _ClassResolver
from pipeline._call_tracing.scope_syntax import _LOCAL_BINDING_FENCES as _LOCAL_BINDING_FENCES
from pipeline._call_tracing.scope_syntax import _LOCAL_BINDING_TYPES as _LOCAL_BINDING_TYPES
from pipeline._call_tracing.scope_syntax import _build_edge_metadata as _build_edge_metadata
from pipeline._call_tracing.scope_syntax import _collect_local_bindings as _collect_local_bindings
from pipeline._call_tracing.scope_syntax import _count_call_args as _count_call_args
from pipeline._call_tracing.scope_syntax import _isinstance_classes as _isinstance_classes
from pipeline._call_tracing.scope_syntax import _one_of as _one_of
from pipeline._call_tracing.scope_syntax import _own_nodes as _own_nodes
from pipeline._call_tracing.scope_syntax import _place
from pipeline._call_tracing.scope_syntax import _scope_nodes as _scope_nodes
from pipeline._call_tracing.scope_syntax import _Stands as _Stands
from pipeline._call_tracing.walk import _extract_calls_from_file as _extract_calls_from_file
from pipeline._call_tracing.walk import _Found as _Found
from pipeline._call_tracing.walk import _merged as _merged
from pipeline._call_tracing.walk import _walk_scope_statement as _walk_scope_statement
from pipeline.checker import Answers, symbol_at
from pipeline.languages.of_file import is_python
from pipeline.loads_by_path import link_loads
from pipeline.module_scope import Binders as Binders
from pipeline.py_field_links import FieldLinks
from pipeline.py_fixtures import may_ask
from pipeline.py_reaching import reaching as reaching
from pipeline.py_subclass_hooks import link_subclass_hooks
from pipeline.symbol_table import SymbolTable
from pipeline.used_values import OPEN_VALUES, open_values
from pipeline.used_values import link_used_values as link_used_values

if TYPE_CHECKING:
    from pipeline._call_tracing.model import RawCall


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
    recursive_sites: list[RawCall] = []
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
        recursive_sites.extend(call for call in calls if call.recursive)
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
                    call,
                    same_file_index,
                    import_name_index,
                    class_method_index,
                    name_to_nodes,
                    graph,
                    next(once, _ResolutionStats()),
                    module_import_names,
                    classes,
                )
                if edge is not None and behind:
                    target = classes.behind(edge.target_id)
                    sure = edge.confidence if target is None or not target.endswith(f":{NodeKind.METHOD}") else min(edge.confidence, 0.8)
                    edge = (
                        replace(edge, target_id=target, confidence=sure) if target not in (None, edge.target_id, edge.source_id) else None
                    )
                if not call.as_value and not call.text_methods and (edge is None or is_fuzzy(edge)):
                    edge = _call_of_a_value(call, classes) or edge
                if edge is not None and call.one_of:
                    edge = replace(edge, confidence=min(edge.confidence, MAY_RUN))
                if edge is not None and call.as_value:
                    return _as_reference(
                        edge,
                        graph,
                        only_sets=call.only_sets,
                        on_class=functools.partial(_on_class_object, call, classes),
                        as_base=call.as_base,
                    )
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
            if not call.as_value and any(
                _is_given(edge) for edge in links
            ):  # ``def make() -> Runs: ..; return inner``: who calls that calls both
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
                made.append(
                    [
                        call.call_name,
                        call.call_line,
                        call.arg_count,
                        call.call_at and [*call.call_at],
                        *sorted((said or {}).keys() - {call.caller_node_id}),
                    ]
                )
        if fields is not None:
            fields.done(path)
        classes.imports.own = _NONE_OF_ITS_OWN
        for edge in classes.fixtures_of(path, asking.get(path, ())):
            graph.add_edge(edge)
        # Even a file that lost its last call must forget its old dependencies.
        kept = {
            k: v for k, v in (file_node.metadata or {}).items() if k not in (_OPEN_SELF_CALLS, _OPEN_TEXT_CALLS, _MADE_UNLESS, OPEN_VALUES)
        }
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
    graph.remove_edges(
        [edge for kind in (EdgeType.CALLS, EdgeType.REFERENCES) for edge in graph.get_edges(edge_type=kind) if is_derived(edge)]
    )
    link_loads(graph, repo_path, changed_files, classes.fixture)
    link_used_values(graph, classes)
    dispatched = _add_override_dispatch(graph, classes, class_method_index)
    inits = _add_constructor_inits(graph, classes)
    link_subclass_hooks(graph, classes)
    for call in recursive_sites:
        fn = graph.get_node(call.caller_node_id)
        if fn is None:
            continue
        if fn.decorators:
            # Ordinary resolution and its derived uses are already complete.
            decorator_reads: set[str] = set()
            classes.reads = decorator_reads
            allowed, _ = classes._decorated_binding(fn, for_call=True)
            graph.add_type_sources(fn.file_path, decorator_reads)
            classes.reads = None
            if not allowed:
                continue
        graph.add_edge(Edge(call.caller_node_id, call.caller_node_id, EdgeType.CALLS, 1.0, _build_edge_metadata(call, "same_file")))

    logger.info(
        "Override dispatch: %d edges; constructor __init__: %d edges; names read and resolved: %d", dispatched, inits, value_stats.resolved
    )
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


def class_resolver(graph: KnowledgeGraph, repo_path: Path | None) -> _ClassResolver:
    """The class resolver over ``graph``'s indexes, as call tracing builds it: heritage and type analysis name base
    classes and annotations with it too (pipeline.type_names), so all three resolve a name alike."""
    return _ClassResolver(
        graph, _build_import_name_index(graph), _build_same_file_index(graph), _build_class_method_index(graph), repo_path
    )
