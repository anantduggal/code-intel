"""Detect dead, suspected, and deprecated symbols in the knowledge graph.

Pipeline stage: takes a KnowledgeGraph enriched with CALLS edges (Phase 5),
IMPLEMENTS edges (Phase 6), and node metadata from Phases 1-6. Enriches every
symbol node with reachability status (dead/suspected/deprecated/alive) and
provenance reasoning.

Detection passes:
  1. Pluggable alive classifiers (framework, protocol, dunder, test, etc.)
  2. What nothing in use leads to, by one search from what is in use
  3. Which of that is in a circle: functions that only call each other
  4. Suspected detection: test-only reachability or single low-confidence caller
  5. Deprecated detection: @deprecated, DeprecationWarning, AGENTS.md keywords
  6. Hierarchical rollup: dead files (all symbols dead), dead dirs (all files dead)
"""

from __future__ import annotations

import ast
import logging
import re
import textwrap
import time
from collections import defaultdict, deque
from collections.abc import Callable, Container, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from itertools import chain
from pathlib import Path
from types import MappingProxyType
from typing import Any, NamedTuple

from code_intel.constants import DUNDER_METHODS, MODULE_HOOKS, RUNS, USED_ON_VALUE, EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph, places_of
from code_intel.models import Edge, Node
from pipeline import repo_files
from pipeline.agent_guides import folder_purposes
from pipeline.config_paths import config_paths
from pipeline.handed_over import handed_over, is_module
from pipeline.languages.of_file import is_python
from pipeline.languages.ts_given import given_paths
from pipeline.languages.ts_loads import loaded_exports
from pipeline.languages.ts_outside import named_in_pages, offered_to_others
from pipeline.launchers import launched_modules
from pipeline.module_effects import ModuleEffects
from pipeline.overrides import override_roots
from pipeline.package_names import table, toml
from pipeline.py_imports import imported_as, records
from pipeline.references import MAX_LINES_PER_NAME
from pipeline.source import parse_python, python_tree, read_source, read_source_text
from pipeline.test_paths import is_only_a_conftest, is_test_path, is_test_place
from pipeline.ts_file_walker import is_ts
from pipeline.ts_import_liveness import import_liveness
from pipeline.ts_parser import IDLE_LINES
from pipeline.unseen_uses import unseen_uses
from pipeline.unused_imports import NOQA, mark_dead_imports, unread_imports_of

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Type alias for pluggable classifiers (DEAD-011)
# ---------------------------------------------------------------------------

Classifier = Callable[[Node, KnowledgeGraph], str | None]

# ---------------------------------------------------------------------------
# Report dataclass (DEAD-009)
# ---------------------------------------------------------------------------


@dataclass
class DeadCodeReport:
    """A single dead/suspected/deprecated symbol finding."""

    symbol_id: str
    symbol_name: str
    file_path: str
    reason: str
    confidence: float
    status: str  # "dead", "suspected", "deprecated"


# ---------------------------------------------------------------------------
# Symbol kinds targeted by dead code detection
# ---------------------------------------------------------------------------

_FUNCTIONS = frozenset({NodeKind.FUNCTION, NodeKind.COMPONENT, NodeKind.HOOK})  # the latter two are React's
_SYMBOL_KINDS: frozenset[NodeKind] = _FUNCTIONS | {NodeKind.CLASS, NodeKind.METHOD, NodeKind.CONSTANT}

# Regex for deprecated decorator
_DEPRECATED_RE: re.Pattern[str] = re.compile(r"@deprecated")

# Regex to extract function names from Depends() calls
_DEPENDS_RE: re.Pattern[str] = re.compile(r"Depends\((\w+)")


# ---------------------------------------------------------------------------
# Individual classifiers
# ---------------------------------------------------------------------------


def _framework_rules(repo_path: Path | None = None) -> list[tuple[str, re.Pattern[str]]]:
    """Decorator rules of the framework plug-ins (``pipeline/frameworks``), in registry order."""
    from pipeline.frameworks.stage import framework_decorator_rules

    return framework_decorator_rules(repo_path)


def _classify_framework(node: Node, graph: KnowledgeGraph, rules: list[tuple[str, re.Pattern[str]]] | None = None) -> str | None:
    """DEAD-002/DEAD-008: Framework decorators make a symbol alive."""
    if not node.decorators:
        return None
    for dec_str in node.decorators:
        for reason_prefix, pattern in rules if rules is not None else _framework_rules():
            if pattern.search(dec_str):
                return f"{reason_prefix}: {dec_str}"
    return None


def _classify_dunder(node: Node, graph: KnowledgeGraph) -> str | None:
    """DEAD-004: what Python itself calls is alive: a class's dunder methods, and a module's ``__getattr__`` and ``__dir__``."""
    reason = (node.metadata or {}).get("dead_code_root")
    if isinstance(reason, str) and reason.startswith("alive_dunder: "):
        return reason
    if node.name in (DUNDER_METHODS if node.kind == NodeKind.METHOD else MODULE_HOOKS if node.kind == NodeKind.FUNCTION else ()):
        return f"alive_dunder: {node.name}"
    return None


def _classify_exported(node: Node, graph: KnowledgeGraph) -> str | None:
    """DEAD-008: __init__.py re-exports are alive."""
    if node.file_path.endswith("__init__.py"):
        return "alive_exported: __init__.py re-export"
    return None


def _in_test_code(node: Node) -> bool:
    """``is_test`` from the parser, else (languages whose parser does not set it, such as TS) the file's path.
    Python keeps the parser's answer alone, so its results do not change."""
    return node.is_test is True or (not is_python(node) and is_test_path(node.file_path))


def _is_test_site(node: Node) -> bool:
    """Whether a use from *node* is a test's: test code, or a helper in a test folder."""
    return _in_test_code(node) or is_test_place(node.file_path)


def _classify_test(node: Node, graph: KnowledgeGraph) -> str | None:
    """DEAD-007: Test functions and fixtures are alive. A helper in a ``conftest.py`` beside the code is when something uses it."""
    if _in_test_code(node) and not is_only_a_conftest(node.file_path):
        return "alive_test: test function"
    return None


def _classify_pydantic(node: Node, graph: KnowledgeGraph) -> str | None:
    """DEAD-005: Pydantic models and their methods are alive."""
    if node.metadata and node.metadata.get("is_pydantic"):
        return "alive_pydantic: Pydantic model"
    # For methods: check if the parent class is a Pydantic model
    if node.kind == NodeKind.METHOD:
        # Build a quick lookup of Pydantic class IDs
        for other in graph.iter_nodes():
            if other.kind == NodeKind.CLASS and other.metadata and other.metadata.get("is_pydantic"):
                # Check if this class defines the method via DEFINES edge
                defines_edges = graph.get_edges(edge_type=EdgeType.DEFINES, source_id=other.id)
                for edge in defines_edges:
                    if edge.target_id == node.id:
                        return "alive_pydantic: method on Pydantic model"
    return None


def _classify_fastapi_depends(node: Node, graph: KnowledgeGraph) -> str | None:
    """DEAD-006: Functions used in FastAPI Depends() are alive."""
    if node.kind != NodeKind.FUNCTION:
        return None
    # Scan all nodes' parameters for Depends(node.name)
    depends_pattern = f"Depends({node.name})"
    for other in graph.iter_nodes():
        if other.parameters and depends_pattern in other.parameters:
            return "alive_fastapi_depends: Depends()"
        if other.source and depends_pattern in other.source:
            return "alive_fastapi_depends: Depends()"
    return None


def _classify_signal(node: Node, graph: KnowledgeGraph) -> str | None:
    """DEAD-008: Signal handler fallback for patterns not caught by _classify_framework.

    The primary signal patterns (@receiver, @connect, @signal_handler, @on_event)
    are already handled by the framework plug-ins' decorator rules in _classify_framework.
    This classifier catches any remaining signal-like decorators.
    """
    if not node.decorators:
        return None
    for dec_str in node.decorators:
        lower_dec = dec_str.lower()
        if any(kw in lower_dec for kw in ("receiver(", "connect(", "signal_handler", "on_event")):
            return f"alive_signal: {dec_str}"
    return None


# ---------------------------------------------------------------------------
# Default classifier list (DEAD-011)
# ---------------------------------------------------------------------------

DEFAULT_CLASSIFIERS: list[Classifier] = [
    _classify_framework,  # DEAD-002, DEAD-008 (@property, Celery, signal handlers)
    _classify_dunder,  # DEAD-004
    _classify_exported,  # DEAD-008 (__init__.py exports)
    _classify_test,  # DEAD-007
    _classify_pydantic,  # DEAD-005
    _classify_fastapi_depends,  # DEAD-006
    _classify_signal,  # DEAD-008 (signal handlers fallback)
]


# ---------------------------------------------------------------------------
# Forward BFS helpers (FWD-01 through FWD-05)
# ---------------------------------------------------------------------------


def _should_propagate_defines(method_name: str, method_node: Node | None) -> bool:
    """Determine if a method should be marked alive when its class is reached.

    Rules:
      - Dunder (__x__): True -- called implicitly by Python
      - Private (_x, __x without trailing __): False -- internal helpers
      - Public (no prefix): True -- callable via instance.method(), covers @property
    """
    # Dunder methods: starts and ends with double underscore
    if method_name.startswith("__") and method_name.endswith("__"):
        return True
    # Private methods (single _ or name-mangled __): do NOT auto-vivify
    if method_name.startswith("_"):
        return False
    # Public methods: alive (includes @property since they have public names)
    return True


def _forward_bfs(
    graph: KnowledgeGraph,
    symbol_ids: set[str],
    alive_reasons: dict[str, str],
) -> set[str]:
    """Forward BFS from entry points to build the alive set.

    Starts from targets of ROUTES_TO edges (endpoint handlers, workflow classes,
    activity functions) and classifier-alive symbols. Traverses CALLS edges forward
    and DEFINES edges for public/dunder methods on reached classes.

    Args:
        graph: KnowledgeGraph with nodes + edges.
        symbol_ids: Set of symbol node IDs to consider.
        alive_reasons: Dict of symbol_id -> reason from classifiers.

    Returns:
        Set of symbol IDs reachable from entry points via CALLS+DEFINES.
    """
    t0 = time.monotonic()

    # Build forward CALLS index: source_id -> set of target_ids
    calls_forward: dict[str, set[str]] = defaultdict(set)
    for edge in _direct_calls(graph):
        calls_forward[edge.source_id].add(edge.target_id)
    for user, used, _ in _implied_uses(graph):
        calls_forward[user].add(used)

    # Build DEFINES index: class_id -> list of (method_id, method_name)
    defines_index: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for edge in graph.get_edges(edge_type=EdgeType.DEFINES):
        target = graph.get_node(edge.target_id)
        if target and target.kind == NodeKind.METHOD:
            defines_index[edge.source_id].append((target.id, target.name))

    # Collect BFS seeds: targets of ROUTES_TO edges that are symbols
    route_seeds: set[str] = set()
    for edge in graph.get_edges(edge_type=EdgeType.ROUTES_TO):
        if edge.target_id in symbol_ids:
            route_seeds.add(edge.target_id)

    # Also add classifier-alive symbols as seeds (they are "entry points"
    # in the sense that classifiers have determined they're externally invoked)
    classifier_seeds = set(alive_reasons.keys()) & symbol_ids

    seeds = route_seeds | classifier_seeds

    logger.info(
        "Forward BFS seeds: %d entry point handlers + %d classifier-alive",
        len(route_seeds),
        len(classifier_seeds),
    )

    # BFS with deque for O(1) popleft
    alive: set[str] = set(seeds)
    queue: deque[str] = deque(seeds)

    while queue:
        current = queue.popleft()
        node = graph.get_node(current)

        # If current node is a Class, follow DEFINES edges for public/dunder methods
        if node and node.kind == NodeKind.CLASS:
            for method_id, method_name in defines_index.get(current, []):
                if method_id in alive:
                    continue
                if _should_propagate_defines(method_name, graph.get_node(method_id)):
                    alive.add(method_id)
                    queue.append(method_id)

        # Follow CALLS edges forward (NOT USES_TYPE)
        for target_id in calls_forward.get(current, set()):
            if target_id not in alive and target_id in symbol_ids:
                alive.add(target_id)
                queue.append(target_id)

    elapsed_ms = (time.monotonic() - t0) * 1000
    logger.info("Forward BFS: %d alive from %d seeds (%.1fms)", len(alive), len(seeds), elapsed_ms)

    return alive


# ---------------------------------------------------------------------------
# Comparison report (FWD-07)
# ---------------------------------------------------------------------------

_COMPARISON_TOP_N = 50


def _compare_classifications(
    symbol_ids: set[str],
    forward_alive: set[str],
    dead_candidates: set[str],
    alive_reasons: dict[str, str],
    callers_of: dict[str, set[str]],
    symbol_by_id: dict[str, Node],
) -> list[dict[str, str]]:
    """Compare forward BFS vs bottom-up fixed-point classifications.

    Key disagreement: symbol NOT in forward_alive AND NOT in dead_candidates
    (forward says dead, bottom-up says alive -- the symbol has live callers
    in the bottom-up view but no path from entry points in forward BFS).

    Returns top 50 disagreements sorted by caller count descending.
    """
    # Derive bottom-up alive set: symbols not in dead_candidates and not classifier-alive
    # (bottom-up considers them alive because they have live callers)
    bottomup_alive = symbol_ids - dead_candidates

    # Forward alive set (already computed)
    # Forward dead = symbol_ids - forward_alive

    # Classification buckets
    agree_alive = 0
    agree_dead = 0
    fwd_only_dead = 0  # forward says dead, bottom-up says alive
    bu_only_dead = 0   # bottom-up says dead, forward says alive

    disagreements: list[dict[str, str]] = []

    for nid in symbol_ids:
        fwd_alive = nid in forward_alive
        bu_alive = nid in bottomup_alive

        if fwd_alive and bu_alive:
            agree_alive += 1
        elif not fwd_alive and not bu_alive:
            agree_dead += 1
        elif not fwd_alive and bu_alive:
            # Forward says dead, bottom-up says alive -- key disagreement
            fwd_only_dead += 1
            node = symbol_by_id.get(nid)
            if node:
                disagreements.append({
                    "symbol_id": nid,
                    "symbol_name": node.name,
                    "file_path": node.file_path,
                    "forward_class": "dead",
                    "bottomup_class": "alive",
                    "caller_count": str(len(callers_of.get(nid, set()))),
                })
        else:
            # Forward says alive, bottom-up says dead
            bu_only_dead += 1

    # Sort by caller count descending (higher impact first)
    disagreements.sort(key=lambda d: int(d["caller_count"]), reverse=True)
    top_n = disagreements[:_COMPARISON_TOP_N]

    logger.info(
        "Forward vs bottom-up: %d agree-dead, %d agree-alive, %d forward-only-dead, %d bottomup-only-dead",
        agree_dead,
        agree_alive,
        fwd_only_dead,
        bu_only_dead,
    )

    if top_n:
        lines = [f"  {d['symbol_name']} ({d['file_path']}) callers={d['caller_count']}" for d in top_n]
        logger.info("Top %d disagreements (forward=dead, bottomup=alive):\n%s", len(top_n), "\n".join(lines))

    return top_n


# ---------------------------------------------------------------------------
# Router mount verification (FWD-09)
# ---------------------------------------------------------------------------


def _verify_router_mounts(
    graph: KnowledgeGraph,
    symbol_ids: set[str],
) -> set[str]:
    """Find endpoint handlers on unmounted APIRouters.

    Returns set of symbol IDs whose endpoints are on routers that have
    no include_router() call site resolvable via the graph.
    """
    # Collect all Endpoint nodes
    endpoint_nodes = [n for n in graph.iter_nodes() if n.kind == NodeKind.ENDPOINT]
    if not endpoint_nodes:
        return set()

    # For each Endpoint, follow ROUTES_TO to find handler symbol
    # Then check if the Endpoint's source file has an APIRouter with include_router() CALLS edge
    unmounted: set[str] = set()

    # Build index: file_path -> set of Endpoint nodes in that file
    file_endpoints: dict[str, list[Node]] = defaultdict(list)
    for ep in endpoint_nodes:
        file_endpoints[ep.file_path].append(ep)

    # The include_router() CALLS edges, once, with their source and target nodes. The checks below used to rescan
    # every CALLS edge for every endpoint file (and every ROUTES_TO edge per endpoint): O(files x edges). With
    # framework plug-ins reporting Django's 914 routes that was 58 of 94 s of dead-code detection (profiled,
    # background QoS); the per-file checks are the same three as before, over this short list.
    include_calls: list[tuple[Edge, Node | None, Node]] = []
    for edge in graph.iter_edges():
        if edge.type != EdgeType.CALLS:
            continue
        target = graph.get_node(edge.target_id)
        if target and "include_router" in target.name:
            include_calls.append((edge, graph.get_node(edge.source_id), target))
    routes_from: dict[str, list[str]] = defaultdict(list)
    for edge in graph.iter_edges():
        if edge.type == EdgeType.ROUTES_TO:
            routes_from[edge.source_id].append(edge.target_id)

    # For each file with endpoints, check if there is an include_router CALLS edge
    # whose target references the router defined in this file
    # Heuristic: if ANY include_router call targets something in the same file,
    # the router is considered mounted. Otherwise, flag endpoints.
    for file_path, eps in file_endpoints.items():
        module_stem = file_path.replace("/", ".").replace(".py", "")
        file_has_mount = False
        # 1. a call from another file whose args name this file's module (or path)
        for edge, source, _target in include_calls:
            if source and source.file_path != file_path:
                args_text = (edge.metadata or {}).get("args", "")
                if module_stem in args_text or file_path in args_text:
                    file_has_mount = True
                    break
        # 2. a call in the same file (app.include_router(router) next to the endpoints)
        if not file_has_mount:
            file_has_mount = any(source and source.file_path == file_path for _e, source, _t in include_calls)
        # 3. an include_router target node defined in this file
        if not file_has_mount:
            file_has_mount = any(target.file_path == file_path for _e, _s, target in include_calls)

        if not file_has_mount:
            # Flag all handler symbols from these endpoints
            for ep in eps:
                for target_id in routes_from.get(ep.id, ()):
                    if target_id in symbol_ids:
                        unmounted.add(target_id)

    if unmounted:
        logger.info("Router mount verification: %d handlers on unmounted routers", len(unmounted))

    return unmounted


# ---------------------------------------------------------------------------
# What is in use, and circles (DEAD-001)
# ---------------------------------------------------------------------------


def _reached(starts: Iterable[str], step: Mapping[str, Iterable[str]]) -> set[str]:
    """The starts, and all that the steps lead to from them."""
    seen = set(starts)
    todo = list(seen)
    while todo:
        for further in step.get(todo.pop(), ()):
            if further not in seen:
                seen.add(further)
                todo.append(further)
    return seen


def strongly_connected_components(edges: Iterable[tuple[str, str]]) -> list[list[str]]:
    """Strongly connected components of a directed graph given as (source, target) pairs.

    Iterative Tarjan (no recursion limit on long chains or big cycles), linear in vertices + edges. Vertices are
    visited in first-seen order and each component lists its vertices in the order Tarjan pops them, so the output
    is deterministic for a given edge order.
    """
    succ: dict[str, list[str]] = {}
    for s, t in edges:
        succ.setdefault(s, []).append(t)
        succ.setdefault(t, [])
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    out: list[list[str]] = []
    counter = 0
    for root in succ:
        if root in index:
            continue
        index[root] = low[root] = counter
        counter += 1
        stack.append(root)
        on_stack.add(root)
        work: list[tuple[str, int]] = [(root, 0)]
        while work:
            v, i = work[-1]
            nbrs = succ[v]
            if i < len(nbrs):
                work[-1] = (v, i + 1)
                w = nbrs[i]
                if w not in index:
                    index[w] = low[w] = counter
                    counter += 1
                    stack.append(w)
                    on_stack.add(w)
                    work.append((w, 0))
                elif w in on_stack:
                    low[v] = min(low[v], index[w])
                continue
            work.pop()
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[v])
            if low[v] == index[v]:
                comp: list[str] = []
                while True:
                    w = stack.pop()
                    on_stack.discard(w)
                    comp.append(w)
                    if w == v:
                        break
                out.append(comp)
    return out


def _in_cycles(dead: set[str], callers_of: dict[str, set[str]]) -> set[str]:
    """Those of the dead that use each other in a circle."""
    links = [(caller, nid) for nid in dead for caller in callers_of.get(nid, ()) if caller in dead]
    return {nid for circle in strongly_connected_components(links) if len(circle) > 1 for nid in circle}


# ---------------------------------------------------------------------------
# Suspected detection
# ---------------------------------------------------------------------------


def _framework_roots(
    graph: KnowledgeGraph, repo_path: Path, symbol_by_id: dict[str, Node], roots: Sequence[tuple[str, Path]]
) -> tuple[dict[str, str], frozenset[str]]:
    """The framework plug-ins' roots among the symbols, and the classes they claim by a base or a route. A user's
    ``[dead_code] alive_patterns`` (the config plug-in) or a path in a settings file keeps a class without saying which of its
    methods run, so neither claims one."""
    from pipeline.frameworks.stage import framework_alive_roots

    alive = {nid: r for nid, r in framework_alive_roots(graph, repo_path, roots).items() if nid in symbol_by_id}
    claimed = frozenset(
        nid
        for nid, reason in alive.items()
        if symbol_by_id[nid].kind == NodeKind.CLASS and not reason.startswith(("alive_framework: config:", "alive_framework: settings:"))
    )
    return alive, claimed


#: Stands for a symbol's whole path in a string, among the names that are read.
_PATH_IN_TEXT = '"'


def _paths_in_text(graph: KnowledgeGraph) -> dict[str, list[tuple[str, int]]]:
    """Where a string holds the path of a symbol (``HANDLERS = {"add": "shop.cart.add"}``), and so of the class of a method:
    whoever holds the text can load it."""
    links = [edge for edge in graph.get_edges(edge_type=EdgeType.REFERENCES) if edge.metadata.get("call_type") == "path"]
    class_of = _method_classes(graph) if links else {}
    found: dict[str, set[tuple[str, int]]] = defaultdict(set)
    for edge in links:
        user = graph.get_node(edge.source_id)
        if user is None:
            continue
        for used in (edge.target_id, class_of.get(edge.target_id)):
            if used is not None:
                found[used].add((user.file_path, edge.metadata["call_line"]))
    return {used: sorted(places) for used, places in found.items()}


def _read_reason(key: str, bare: str, where: str) -> str:
    """Why a read at *where* keeps a symbol named *bare* alive: its path in a string, its name, a getattr prefix, or a
    computed dispatch."""
    if key == _PATH_IN_TEXT:
        return f"its path is in a string at {where}"
    if key == bare:
        return f"name '{bare}' is read at {where} (unresolved)"
    prefix = key.removeprefix("self.")[:-1]
    if not prefix:
        return f"a method of its class family is called by a computed getattr on self at {where}"
    return f"names starting '{prefix}' are looked up by getattr at {where}"


def _self_reaches(reader_cls: str | None, target_cls: str | None, family: Callable[[str], set[str]]) -> bool:
    """Whether getattr on self, read in *reader_cls* (None: outside any class, such as a property factory), can
    reach a symbol of *target_cls*. Self is an instance, so only a method; in a class, only one of its family."""
    if target_cls is None:
        return False
    return reader_cls is None or target_cls in family(reader_cls)


def _around(spans: Iterable[tuple[int, int, str]], lines: Iterable[int]) -> Iterator[tuple[int, list[tuple[int, str]]]]:
    """Each of the *lines* with those of the *spans* (first line, last line, id) that it is in: (length, id), the shortest first."""
    waiting, begun = sorted(spans, reverse=True), list[tuple[int, int, str]]()
    for line in sorted(lines):
        while waiting and waiting[-1][0] <= line:
            begun.append(waiting.pop())
        begun = [span for span in begun if span[1] >= line]
        yield line, sorted((end - start, sid) for start, end, sid in begun)


def _name_read_demotions(
    graph: KnowledgeGraph,
    symbol_by_id: dict[str, Node],
    dead_candidates: set[str],
    callers_of: dict[str, set[str]],
    in_text: dict[str, list[tuple[str, int]]],
    by_modules: Mapping[str, list[tuple[str, int]]] = MappingProxyType({}),
) -> tuple[dict[str, str], dict[str, str], set[str], set[str]]:
    """Dead candidates whose bare name is read outside their own definition -> reason; for every candidate that
    stays dead, what the name-read check found (its evidence must say why reads did not count, not "0 reads");
    the candidates that stay dead although their name is read outside them (only dead code refers to them); and every symbol
    whose path is in a string outside of itself and of the tests, in code that can run.

    Uses the ``name_reads`` that pipeline/references.py stores on File nodes (no-op
    without them). A dead ``foo`` stays confirmed only if no ``foo`` / ``x.foo`` /
    ``getattr(x, "foo")`` / ``__all__`` entry, and no string that is its path, exists outside its own span in live code:
    self-recursion and reads from other dead symbols do not count. Callees of a kept
    symbol are kept too: if the caller may be alive, so may they.
    """
    wanted = {symbol_by_id[nid].name.rsplit(".", 1)[-1] for nid in dead_candidates}
    has_reads = bool(by_modules)
    reads: dict[str, list[tuple[str, int]]] = defaultdict(list)
    files_with_reads: set[str] = set()
    # the parser keeps at most MAX_LINES_PER_NAME lines per (file, name): a full list may hide a later read in live
    # code, so reads from a full list are never discounted as "inside dead code"
    capped: set[tuple[str, str]] = set()
    # lines with several definitions or statements on them: such a line does not say which of them reads
    shared: set[tuple[str, int]] = set()
    for node in graph.iter_nodes():
        if node.kind == NodeKind.FILE and node.metadata and "name_reads" in node.metadata:
            files_with_reads.add(node.file_path)
            shared.update((node.file_path, line) for line in node.metadata.get("shared_lines", ()))
            for name, lines in (node.metadata["name_reads"] or {}).items():
                has_reads = True
                if name in wanted or name.endswith("*"):
                    reads[name].extend((node.file_path, line) for line in lines)
                if len(lines) >= MAX_LINES_PER_NAME:
                    capped.add((node.file_path, name))
    for name, places in by_modules.items():
        reads[name].extend(places)
    resolved = "0 uses outside its definition (each use is resolved, not searched by its name)"
    if not has_reads and not in_text:
        return {}, {nid: resolved for nid in dead_candidates if symbol_by_id[nid].file_path not in files_with_reads}, set(), set()

    # getattr(x, "do_" + cmd) is stored as "do_*", getattr(self, "do_" + cmd) as "self.do_*"
    prefix_keys = sorted(k for k in reads if k.endswith("*"))
    asked: dict[str, set[int]] = defaultdict(set)
    for file_path, line in chain(*(reads[name] for name in (wanted & reads.keys()) | set(prefix_keys)), *in_text.values()):
        asked[file_path].add(line)
    # A read inside dead code keeps nothing alive. The read is charged to its innermost enclosing function, method or
    # class, and that reader is dead when it is a dead candidate, or a method of a dead class: nothing can run a
    # method of a class nobody creates, even an override its base calls on `self` or a dunder. Why: a dead module's
    # helper used by its dead sibling was kept (planted unused_module: 0/6 on click, rich and code-intel at 81a8c9a),
    # and so were maintainer-removed chains (click OptionGroup._create_option_list reading _share_option_mappings).
    # Module-level reads always count: `HANDLERS = {"x": handler}` is how registries are built, read dynamically.
    spans: dict[str, list[tuple[int, int, str]]] = defaultdict(list)
    enclosing = _FUNCTIONS | {NodeKind.METHOD, NodeKind.CLASS}
    for sid, sym in symbol_by_id.items():
        if sym.file_path in asked and sym.start_line and sym.kind in enclosing:
            spans[sym.file_path].append((sym.start_line, sym.end_line or sym.start_line, sid))
    class_of: dict[str, str] = {}
    for edge in graph.get_edges(edge_type=EdgeType.DEFINES):
        src, dst = symbol_by_id.get(edge.source_id), symbol_by_id.get(edge.target_id)
        if src is not None and dst is not None and src.kind == NodeKind.CLASS and dst.kind == NodeKind.METHOD:
            class_of[edge.target_id] = edge.source_id

    owner: dict[tuple[str, int], str | None] = {}
    for file_path, lines in asked.items():
        for line, inside in _around(spans.get(file_path, ()), lines):
            if len(inside) > 1 and inside[0][0] == inside[1][0]:
                shared.add((file_path, line))
            owner[file_path, line] = inside[0][1] if inside and (file_path, line) not in shared else None

    # getattr on self reaches the reader's class, its bases and its subclasses, not a same-prefix method of any class:
    # unscoped, one `getattr(self, "_get_%s_permissions" % x)` kept 29 unrelated `_get_*` methods alive on Django
    bases: dict[str, set[str]] = defaultdict(set)
    subs: dict[str, set[str]] = defaultdict(set)
    for edge in graph.get_edges(edge_type=EdgeType.EXTENDS):
        if edge.source_id in symbol_by_id and edge.target_id in symbol_by_id:
            bases[edge.source_id].add(edge.target_id)
            subs[edge.target_id].add(edge.source_id)

    family_cache: dict[str, set[str]] = {}

    def family(cls: str) -> set[str]:
        if cls not in family_cache:
            family_cache[cls] = _reached([cls], bases) | _reached([cls], subs)
        return family_cache[cls]

    def reader_class(reader: str | None) -> str | None:
        """The class whose instance ``self`` is at a read in *reader*: the class itself, a method's class, or for a
        nested def the class of the method it sits in (``nested_in``, followed outward). None outside any class."""
        seen: set[str] = set()
        while reader is not None and reader in symbol_by_id and reader not in seen:
            seen.add(reader)
            node = symbol_by_id[reader]
            if node.kind == NodeKind.CLASS:
                return reader
            if reader in class_of:
                return class_of[reader]
            reader = (node.metadata or {}).get("nested_in")
        return None

    def sites(nid: str, bare: str) -> list[tuple[str, int, str]]:
        """Reads that may reach *nid*: of its name, of every getattr prefix its name starts with, then of its path."""
        out = [(f, ln, bare) for f, ln in sorted(reads.get(bare, ()))]
        for key in prefix_keys:
            scoped = key.startswith("self.")
            prefix = key[5:-1] if scoped else key[:-1]
            if not bare.startswith(prefix) or bare == prefix:
                continue
            for f, ln in sorted(reads[key]):
                if scoped and not _self_reaches(reader_class(owner[(f, ln)]), class_of.get(nid), family):
                    continue
                out.append((f, ln, key))
        return out + [(f, ln, _PATH_IN_TEXT) for f, ln in in_text.get(nid, ())]

    demoted: dict[str, str] = {}

    def is_dead(sid: str | None) -> bool:
        return sid is not None and sid in dead_candidates and sid not in demoted

    def can_run(place: tuple[str, int]) -> bool:
        reader = owner[place]
        return not (is_dead(reader) or is_dead(class_of.get(reader or "")))

    changed = True
    while changed:  # fixed point: a symbol kept alive here makes the reads inside it count on the next pass
        changed = False
        for nid in sorted(dead_candidates - demoted.keys()):
            if is_dead(class_of.get(nid)):
                continue  # a method of a dead class cannot run, whatever reads its name; revisited if the class is kept
            node = symbol_by_id[nid]
            bare = node.name.rsplit(".", 1)[-1]
            start, end = node.start_line or 0, node.end_line or node.start_line or 0
            for file_path, line, key in sites(nid, bare):
                if file_path == node.file_path and start <= line <= end and (file_path, line) not in shared:
                    continue
                if (file_path, key) not in capped and not can_run((file_path, line)):
                    continue
                demoted[nid] = _read_reason(key, bare, f"{file_path}:{line}")
                changed = True
                break
        for nid in sorted(dead_candidates - demoted.keys()):
            via = next((c for c in sorted(callers_of.get(nid, ())) if c in demoted), None)
            if via is not None:
                demoted[nid] = f"reached from kept-alive {symbol_by_id[via].name}"
                changed = True
    notes: dict[str, str] = {}
    referenced: set[str] = set()  # stays dead, yet its name is read outside it: something refers to it
    for nid in dead_candidates - demoted.keys():
        node = symbol_by_id[nid]
        cls = class_of.get(nid)
        dead_class = f"its class {symbol_by_id[cls].name} is dead, so it cannot run" if cls and is_dead(cls) else ""
        if node.file_path not in files_with_reads:
            notes[nid] = dead_class or resolved
            continue
        others = _reads_outside(node, sites(nid, node.name.rsplit(".", 1)[-1]))
        if others:
            referenced.add(nid)
        note = _read_note(dead_class, others, owner, symbol_by_id)
        if note:
            notes[nid] = note
    logger.info("Name-read rule: %d dead symbols kept alive by a read of their name", len(demoted))
    text_sites = {nid: [(*place, _PATH_IN_TEXT) for place in places if can_run(place)] for nid, places in in_text.items()}
    in_live_text = {
        nid for nid in text_sites.keys() & symbol_by_id.keys()
        if any(not is_test_path(path) for path, _ in _reads_outside(symbol_by_id[nid], text_sites[nid]))
    }
    return demoted, notes, referenced, in_live_text


class _Dead(NamedTuple):
    """The symbols that nothing uses, and what _name_read_demotions says of them."""

    candidates: set[str]
    in_cycles: set[str]
    gaps: dict[str, str]
    notes: dict[str, str]
    read_in_dead: set[str]
    in_live_text: set[str]


def _named_by_modules(
    graph: KnowledgeGraph, repo_path: Path, symbol_by_id: dict[str, Node], dead_candidates: set[str]
) -> dict[str, list[tuple[str, int]]]:
    """Name -> where a JavaScript or TypeScript module may name a function that a script defines for all files of the page. A module's
    ``name_reads`` leave out what it neither defines nor imports; this is asked for a candidate in a script only, so hardly ever."""
    files = [n for n in graph.iter_nodes() if n.kind == NodeKind.FILE and is_ts(n)]
    scripts = {n.file_path for n in files if (n.metadata or {}).get("script")}
    wanted = {symbol_by_id[nid].name for nid in dead_candidates if symbol_by_id[nid].file_path in scripts}
    found: dict[str, list[tuple[str, int]]] = defaultdict(list)
    for path in (n.file_path for n in files if wanted and n.file_path not in scripts):
        try:
            text = read_source_text(repo_path / path, encoding="utf-8", errors="replace")
        except OSError:  # it cannot be told, so it counts
            text = " ".join(wanted)
        if wanted.isdisjoint(_BARE_WORD.findall(text)):
            continue
        for number, line in enumerate(text.splitlines(), 1):
            for name in wanted.intersection(_BARE_WORD.findall(line)):
                found[name].append((path, number))
    return found


_BARE_WORD = re.compile(r"(?<![\w$.])[A-Za-z_$][\w$]*")


def _reads_outside(node: Node, sites: list[tuple[str, int, str]]) -> list[tuple[str, int]]:
    """The (file, line) read sites of *node*'s name outside its own definition."""
    start, end = node.start_line or 0, node.end_line or node.start_line or 0
    return [(f, ln) for f, ln, _ in sites if not (f == node.file_path and start <= ln <= end)]


def _read_note(
    dead_class: str, others: list[tuple[str, int]], owner: dict[tuple[str, int], str | None], symbol_by_id: dict[str, Node]
) -> str:
    """What the name-read check found for a symbol that stays dead: why its class cannot run, and where (in code
    that cannot run) its name is read; "" when there is nothing to say."""
    if not others:
        return dead_class
    f, ln = others[0]
    reader = owner[(f, ln)]
    where = f"{symbol_by_id[reader].name} at {f}:{ln}" if reader else f"{f}:{ln}"
    more = f" and {len(others) - 1} more" if len(others) > 1 else ""
    if dead_class:
        return f"{dead_class} (its name is read at {where}{more})"
    return f"its name is read only inside dead code ({where}{more})"


def _detect_suspected(
    symbol_ids: set[str],
    dead_candidates: set[str],
    alive_reasons: dict[str, str],
    callers_of: dict[str, set[str]],
    caller_confidence: dict[tuple[str, str], float],
    test_node_ids: set[str],
    in_live_text: set[str],
    extended: set[str],
) -> dict[str, str]:
    """Find suspected-dead symbols (test-only callers or single low-confidence caller). None of *in_live_text*: other code than
    the tests holds their path in a string. And of those *extended* by other code than the tests, or written for them, none for its test-only callers."""
    suspected: dict[str, str] = {}

    for nid in symbol_ids - dead_candidates:
        if nid in alive_reasons or nid in in_live_text:
            continue
        callers = callers_of.get(nid, set())
        if not callers:
            continue  # Already handled as dead_candidate

        live_callers = callers - dead_candidates
        if not live_callers:
            continue  # All callers are dead; should already be dead_candidate

        # Check: all live callers are in test files
        if nid not in extended and all(c in test_node_ids for c in live_callers):
            suspected[nid] = "only reachable through test files"
            continue

        # Check: single caller with low confidence (<=0.5)
        if len(live_callers) == 1:
            caller = next(iter(live_callers))
            conf = caller_confidence.get((caller, nid), 1.0)
            if conf <= 0.5:
                suspected[nid] = f"single low-confidence caller ({conf})"

    return suspected


# ---------------------------------------------------------------------------
# Deprecated detection
# ---------------------------------------------------------------------------


# Patterns that indicate a directory IS deprecated/legacy (strict matching)
_DEPRECATED_DIR_RE: re.Pattern[str] = re.compile(r"\b(legacy|deprecated)\b", re.IGNORECASE)


#: The methods of a class that run where somebody makes an object of it, or a class below it.
_RUN_BY_ITS_USERS = frozenset({"__init__", "__new__", "__post_init__", "__init_subclass__"})


def _warns_that_it_goes(node: Node, imports: Sequence[Mapping[str, Any]], categories: Container[str]) -> bool:
    """Whether a def itself calls ``warnings.warn(..., DeprecationWarning)``, or ``warn(DeprecationWarning(...))``; of a class, whether what
    its users run does. Not one that catches the warning or has a def that gives it inside, and no class that is such a warning."""
    try:
        (own,) = parse_python(textwrap.dedent(node.source or "")).body
    except (SyntaxError, ValueError, RecursionError):
        return False
    parts = own.body if isinstance(own, ast.ClassDef) else [own]
    todo: list[ast.AST] = []
    for each in parts:
        if isinstance(each, (ast.FunctionDef, ast.AsyncFunctionDef)) and (each is own or each.name in _RUN_BY_ITS_USERS):
            todo += each.body
    while todo:
        each = todo.pop()
        if isinstance(each, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        if isinstance(each, ast.Call) and ("warnings", "warn") in imported_as(imports, ast.unparse(each.func)):
            given = (*each.args, *(keyword.value for keyword in each.keywords))
            named = (value.func if isinstance(value, ast.Call) else value for value in given)
            if any(ast.unparse(name).rpartition(".")[2] in categories for name in named if isinstance(name, (ast.Name, ast.Attribute))):
                return True
        todo += ast.iter_child_nodes(each)
    return False


def _deprecation_warnings(graph: KnowledgeGraph) -> set[str]:
    """What Python's warnings for what goes are called, and the classes of the repository below them."""
    names = {"DeprecationWarning", "PendingDeprecationWarning"}
    below = [(e.source_id.split(":")[1], e.target_id.split(":")[1]) for e in graph.get_edges(edge_type=EdgeType.EXTENDS)]
    while more := {cls for cls, base in below if base in names} - names:
        names |= more
    return names


def _detect_deprecated(
    symbol_ids: set[str],
    symbol_by_id: dict[str, Node],
    repo_path: Path,
    graph: KnowledgeGraph,
) -> dict[str, str]:
    """Detect deprecated symbols via decorators, DeprecationWarning, and AGENTS.md."""
    deprecated: dict[str, str] = {}
    categories = _deprecation_warnings(graph)

    for nid in symbol_ids:
        node = symbol_by_id[nid]
        # Check decorators for @deprecated
        if node.decorators:
            for dec in node.decorators:
                if _DEPRECATED_RE.search(dec):
                    deprecated[nid] = f"deprecated_decorator: {dec}"
                    break
        if nid not in deprecated and node.source and "warn" in node.source and is_python(node):
            file_node = graph.get_node(f"{node.file_path}:{Path(node.file_path).name}:{NodeKind.FILE}")
            if _warns_that_it_goes(node, records(file_node), categories):
                deprecated[nid] = "deprecated_warning: it warns with a DeprecationWarning"

    # AGENTS.md directory-level deprecated detection
    intents = folder_purposes(repo_path)
    deprecated_dirs: dict[str, str] = {}
    for directory, intent_text in intents.items():
        if _DEPRECATED_DIR_RE.search(intent_text):
            deprecated_dirs[directory] = intent_text

    if deprecated_dirs:
        for nid in symbol_ids:
            if nid in deprecated:
                continue
            node = symbol_by_id[nid]
            for dir_path, intent_text in deprecated_dirs.items():
                # Check if the node's file is in the deprecated directory
                if node.file_path.startswith(dir_path + "/") or node.file_path == dir_path:
                    # Truncate intent for readability
                    short_intent = intent_text[:60] + "..." if len(intent_text) > 60 else intent_text
                    deprecated[nid] = f"deprecated_directory: {dir_path}/ ({short_intent})"
                    break

    return deprecated


# ---------------------------------------------------------------------------
# Evidence for a dead verdict
# ---------------------------------------------------------------------------


def _dead_kind(called: bool, in_dead_cycle: bool, read_in_dead_code: bool) -> tuple[str, str]:
    """(dead_reason, dead_detail) of a dead symbol. "confirmed": nothing refers to it, so it can be deleted on its
    own. "orphaned_chain": only dead code refers to it (calls it, or reads its name), so it goes with that code.

    Why the split (docs/decisions/0072-dead-code-tiers.md): a reference from dead code is still a reference. A
    reader who deletes a chain member alone leaves a dangling name in the code that refers to it, and a labeler who
    searches for the name finds that reference.
    """
    if called:
        return ("dead cycle: SCC with no external callers" if in_dead_cycle else "transitively dead: all callers dead"), "orphaned_chain"
    if read_in_dead_code:
        # its name is read only inside dead code, or it is a method of a dead class: nothing that runs refers to it
        return "zero callers; nothing that can run refers to it", "orphaned_chain"
    return "zero callers, no alive classification", "confirmed"


def _unread_imports_of(graph: KnowledgeGraph, dead: set[str]) -> dict[str, str]:
    """Dead symbol -> the place of an import that takes it and is never read: without the symbol, that file no longer loads."""
    found: dict[str, str] = {}
    for edge in graph.get_edges(edge_type=EdgeType.IMPORTS):
        if edge.target_id not in dead:
            continue
        file_node, target = graph.get_node(edge.source_id), graph.get_node(edge.target_id)
        bound = edge.metadata.get("alias") or (target.name if target is not None else "")
        line = next((u.line for u in unread_imports_of(file_node) if u.bound == bound), None) if file_node is not None else None
        if file_node is not None and line is not None:
            found.setdefault(edge.target_id, f"{file_node.file_path}:{line}")
    return found


LEGACY_EXPORT_EVIDENCE = "not exported, not an entry point"


def dead_export_evidence(mark: object) -> str:
    """Describe the symbol's own export mark after its liveness gates have declined it."""
    if mark is True:
        return "exported, but no package gives it out"
    if mark is False:
        return "not exported"
    return "not an entry point"


def _dead_evidence(
    node: Node, callers: set[str], symbol_by_id: dict[str, Node], in_cycle: bool, read_note: str | None = None, taken_at: str | None = None
) -> str:
    """Why this symbol is dead, as the checks that came back empty, so a reader can audit the verdict.

    Every dead symbol has passed the same gates: no CALLS edge from live code, no string there that is its path, no read of
    its name outside its own definition (the name-read rule), and none of the liveness roots (exports, public API, entry points,
    framework decorators, protocol methods, configured whitelists). The text names them, plus the dead callers
    of a transitively dead symbol, because "dead" without a reason is not something a developer deletes on.
    """
    def ref(cid: str) -> str:
        c = symbol_by_id.get(cid)
        return f"{c.name} ({c.file_path}:{c.start_line})" if c else cid

    if not callers:
        head = "0 callers"
    elif in_cycle:
        head = f"only called inside a dead cycle ({', '.join(ref(c) for c in sorted(callers)[:3])})"
    else:
        head = f"only called by dead code: {', '.join(ref(c) for c in sorted(callers)[:3])}"
        if len(callers) > 3:
            head += f" and {len(callers) - 3} more"
    parts = [head, read_note or "0 name reads outside its definition", dead_export_evidence((node.metadata or {}).get("exported"))]
    if taken_at is not None:
        parts.insert(1, f"imported at {taken_at}, where nothing reads it: that import goes with it")
    decorators = [d for d in (node.decorators or []) if d]
    if decorators:
        parts.append("decorators " + ", ".join(f"@{d.lstrip('@')}" for d in decorators[:2]) + " (no known registry)")
    else:
        parts.append("no registry / framework decorator")
    return "; ".join(parts)


# ---------------------------------------------------------------------------
# Hierarchical rollup
# ---------------------------------------------------------------------------


def _compute_rollups(
    graph: KnowledgeGraph,
    dead_ids: set[str],
    symbol_ids: set[str],
) -> tuple[set[str], set[str]]:
    """Compute dead files and dead directories from per-symbol data.

    A file is dead if every symbol defined in it is dead.
    A directory is dead if every file in it is dead.
    """
    # Group symbols by file
    file_symbols: dict[str, set[str]] = defaultdict(set)
    for nid in symbol_ids:
        node = graph.get_node(nid)
        if node:
            file_symbols[node.file_path].add(nid)

    # Dead files: all symbols dead
    dead_files: set[str] = set()
    for fp, syms in file_symbols.items():
        if syms and syms.issubset(dead_ids):
            dead_files.add(fp)

    # Dead directories: all files dead
    dir_files: dict[str, set[str]] = defaultdict(set)
    for fp in file_symbols:
        parent = str(Path(fp).parent)
        dir_files[parent].add(fp)

    dead_dirs: set[str] = set()
    for dir_path, files in dir_files.items():
        if files and files.issubset(dead_files):
            dead_dirs.add(dir_path)

    return dead_files, dead_dirs


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Declared entry points: console/GUI scripts and plugin entry points
# ---------------------------------------------------------------------------


def _declared_entry_points(repo_path: Path) -> dict[str, str]:
    """Return {"pkg.mod:attr": script_name} from pyproject.toml and setup.cfg.

    Covers [project.scripts], [project.gui-scripts], [project.entry-points.*],
    [tool.poetry.scripts] and setup.cfg [options.entry_points]. A missing or
    unparsable file yields no entries.
    """
    targets: dict[str, str] = {}
    for file, scripts_in in (("pyproject.toml", _scripts_in_pyproject), ("setup.cfg", _scripts_in_setup_cfg)):
        if (found := repo_files.settings(repo_path, repo_path / file, most=None)) is not None:
            targets |= found.ask(scripts_in)
    return targets


def _by_target(scripts: Iterable[tuple[str, object]]) -> dict[str, str]:
    targets: dict[str, str] = {}
    for name, value in scripts:
        if isinstance(value, dict):  # poetry: {reference = "...", type = "console"}
            value = value.get("reference") or value.get("callable") or ""
        if isinstance(value, str) and ":" in value:
            ref = value.split("[", 1)[0].strip()  # drop extras: "pkg.mod:main [cli]"
            targets[ref] = name
    return targets


def _toml(text: str, file: str) -> dict[str, Any]:
    try:
        import tomllib

        return tomllib.loads(text)
    except ValueError as exc:
        logger.warning("Could not read %s: %s", file, exc)
        return {}


@repo_files.asks
def _scripts_in_pyproject(text: str) -> dict[str, str]:
    data = _toml(text, "pyproject.toml")
    project = table(data, "project")
    groups = [table(project, "scripts"), table(project, "gui-scripts")]
    groups += [table(project, "entry-points", group) for group in table(project, "entry-points")]
    return _by_target(chain.from_iterable(group.items() for group in (*groups, table(data, "tool", "poetry", "scripts"))))


@repo_files.asks
def _scripts_in_setup_cfg(text: str) -> dict[str, str]:
    import configparser

    cfg = configparser.ConfigParser()
    try:
        cfg.read_string(text)
    except (ValueError, configparser.Error) as exc:
        logger.warning("Could not read %s: %s", "setup.cfg", exc)
    if not cfg.has_section("options.entry_points"):
        return {}
    lines = (line.partition("=") for _group, body in cfg.items("options.entry_points") for line in body.splitlines())
    return _by_target((name.strip(), value.strip()) for name, equals, value in lines if equals)


# Methods a stdlib base class calls implicitly: base class name -> (method names, name prefixes).
STDLIB_PROTOCOL_METHODS: dict[str, tuple[frozenset[str], tuple[str, ...]]] = {}
_IO_METHODS = frozenset({
    "read", "read1", "readall", "readinto", "readinto1", "readline", "readlines", "write", "writelines",
    "readable", "writable", "seekable", "seek", "tell", "truncate", "flush", "close", "fileno", "isatty", "detach",
})
_IO_READ_WRITE = frozenset({"read", "read1", "readall", "readinto", "readinto1", "readline", "readlines", "write",
                            "writelines"})
for _base in ("IOBase", "RawIOBase", "BufferedIOBase", "TextIOBase"):
    STDLIB_PROTOCOL_METHODS[_base] = (_IO_METHODS, ())
STDLIB_PROTOCOL_METHODS.update({
    "NodeVisitor": (frozenset({"generic_visit", "visit"}), ("visit_",)),
    "NodeTransformer": (frozenset({"generic_visit", "visit"}), ("visit_",)),
    "Handler": (frozenset({"emit", "flush", "close", "handle", "format", "createLock", "acquire", "release"}), ()),
    "StreamHandler": (frozenset({"emit", "flush", "close", "format"}), ()),
    "Formatter": (frozenset({"format", "formatTime", "formatException", "formatStack", "formatMessage", "usesTime",
                             "get_value", "get_field", "format_field", "convert_field", "parse", "check_unused_args"}),
                  ()),
    "Filter": (frozenset({"filter"}), ()),
    "JSONEncoder": (frozenset({"default", "encode", "iterencode"}), ()),
    "Thread": (frozenset({"run"}), ()),
    "BaseRequestHandler": (frozenset({"setup", "handle", "finish"}), ()),
    "StreamRequestHandler": (frozenset({"setup", "handle", "finish"}), ()),
    "BaseHTTPRequestHandler": (frozenset({"handle", "log_message", "log_request", "log_error"}), ("do_",)),
    "SimpleHTTPRequestHandler": (frozenset({"handle", "log_message", "translate_path"}), ("do_",)),
    "HTMLParser": (frozenset({"close", "reset"}), ("handle_",)),
    "Cmd": (frozenset({"default", "emptyline", "precmd", "postcmd", "preloop", "postloop", "completedefault"}),
            ("do_", "help_", "complete_")),
    "TestCase": (frozenset({"setUp", "tearDown", "setUpClass", "tearDownClass", "asyncSetUp", "asyncTearDown"}),
                 ("test",)),
    "Action": (frozenset({"format_usage"}), ()),
    "TextWrapper": (frozenset({"_handle_long_word", "_wrap_chunks", "_split", "_split_chunks", "_munge_whitespace",
                               "_fix_sentence_endings", "wrap", "fill"}), ()),
})
# Duck-typed protocols looked up by name on any object (IPython's display protocol).
_DUCK_PROTOCOL_PREFIXES = ("_repr_", "_ipython_")

_ASV_PREFIXES = ("time_", "timeraw_", "mem_", "peakmem_", "track_")
_ASV_HOOKS = frozenset({"setup", "teardown", "setup_cache"})


def _dead_code_config(repo_path: Path) -> tuple[list[str], list[str]]:
    """(root / ignore-name globs, decorator globs) that keep symbols alive.

    Read from ``[dead_code]`` in ``.code-intel.toml`` (``roots``, ``alive_patterns``, ``alive_decorators``) plus
    ``[tool.code-intel.dead-code]`` in pyproject.toml, else ``[tool.vulture]``. A name glob matches the bare name,
    the qualified name, or ``path:qualname`` (``app/plugins/*.py:*``, ``app/tasks.py:send_*``).
    """
    pyproject, own = (repo_files.settings(repo_path, repo_path / name, most=None) for name in ("pyproject.toml", ".code-intel.toml"))
    names, decorators = pyproject.ask(_kept_by_pyproject) if pyproject is not None else ([], [])
    more_names, more_decorators = own.ask(_kept_by_our_settings) if own is not None else ([], [])
    return [*names, *(x for x in more_names if x not in names)], [*decorators, *(x for x in more_decorators if x not in decorators)]


@repo_files.asks
def _kept_by_our_settings(text: str) -> tuple[list[str], list[str]]:
    section = table(_toml(text, ".code-intel.toml"), "dead_code")
    names = [x for key in ("roots", "alive_patterns") for x in _as_str_list(section.get(key))]
    return list(dict.fromkeys(names)), list(dict.fromkeys(_as_str_list(section.get("alive_decorators"))))


def _as_str_list(value: object) -> list[str]:
    if value is None:
        return []
    return [x for x in (value if isinstance(value, list) else [value]) if isinstance(x, str)]


@repo_files.asks
def _kept_by_pyproject(text: str) -> tuple[list[str], list[str]]:
    """(ignore_names, ignore_decorators) globs from ``[tool.code-intel.dead-code]``, else ``[tool.vulture]``."""
    tool = table(_toml(text, "pyproject.toml"), "tool")
    own = table(tool, "code-intel").get("dead-code")
    if isinstance(own, dict):
        names, decorators = own.get("ignore-names", []), own.get("ignore-decorators", [])
    else:
        vulture = table(tool, "vulture")
        names, decorators = vulture.get("ignore_names", []), vulture.get("ignore_decorators", [])
    return _as_str_list(names), _as_str_list(decorators)


def _asv_benchmark_dir(repo_path: Path) -> str | None:
    """The asv benchmark directory (repo-relative) when ``asv.conf.json`` exists, else None."""
    conf = repo_files.settings(repo_path, repo_path / "asv.conf.json", most=None)
    return conf.ask(_benchmark_dir) if conf is not None else None


@repo_files.asks
def _benchmark_dir(text: str) -> str:
    import json

    try:
        data = json.loads("\n".join(line for line in text.splitlines() if not line.lstrip().startswith("//")))
    except ValueError:
        data = {}
    bench = data.get("benchmark_dir", "benchmarks") if isinstance(data, dict) else "benchmarks"
    return str(bench).strip("./") or "benchmarks"


def _whitelist_roots(graph: KnowledgeGraph, symbol_by_id: dict[str, Node], repo_path: Path) -> dict[str, str]:
    """Alive roots that no call or read reveals (vulture's whitelist idea, as data)."""
    import fnmatch

    roots: dict[str, str] = {}
    ignore_names, ignore_decorators = _dead_code_config(repo_path)
    for nid, node in symbol_by_id.items():
        bare = node.name.rsplit(".", 1)[-1]
        qual = nid.rsplit(":", 2)[1] if nid.count(":") >= 2 else (node.qualified_name or node.name)
        for pattern in ignore_names:
            if (
                fnmatch.fnmatchcase(bare, pattern)
                or fnmatch.fnmatchcase(node.qualified_name or "", pattern)
                or (":" in pattern and fnmatch.fnmatchcase(f"{node.file_path}:{qual}", pattern))
            ):
                roots[nid] = f"alive_whitelist: ignore-names / root pattern '{pattern}'"
                break
        else:
            for dec in node.decorators or ():
                normal = "@" + dec.lstrip("@").split("(", 1)[0].strip()
                pattern = next((p for p in ignore_decorators if fnmatch.fnmatchcase(normal, p)), None)
                if pattern is not None:
                    roots[nid] = f"alive_whitelist: ignore-decorators pattern '{pattern}'"
                    break

    # Stdlib protocol methods: a class whose (transitive, in-repo) base is a known stdlib base
    parents: dict[str, set[str]] = defaultdict(set)  # in-repo class -> in-repo base classes
    for edge in graph.get_edges(edge_type=EdgeType.EXTENDS):
        if edge.target_id in symbol_by_id:  # external bases are placeholder nodes, not classes
            parents[edge.source_id].add(edge.target_id)
    internal_parent_names = {cid: {pid.rsplit(":", 2)[1].rsplit(".", 1)[-1] for pid in pids} for cid, pids in parents.items()}
    own_families: dict[str, set[str]] = {}
    for nid, node in symbol_by_id.items():
        if node.kind != NodeKind.CLASS:
            continue
        fams = set()
        for base in (node.metadata or {}).get("base_classes") or ():
            name = base.split("[", 1)[0].rsplit(".", 1)[-1].strip()
            if name in STDLIB_PROTOCOL_METHODS and name not in internal_parent_names.get(nid, ()):
                fams.add(name)
        own_families[nid] = fams

    def families(cid: str, seen: frozenset[str] = frozenset()) -> set[str]:
        out = set(own_families.get(cid, ()))
        for pid in parents.get(cid, ()):
            if pid not in seen:
                out |= families(pid, seen | {cid})
        return out

    for nid, node in symbol_by_id.items():
        if node.kind != NodeKind.METHOD:
            continue
        bare = node.name.rsplit(".", 1)[-1]
        if len(bare) > 4 and bare.startswith("__") and bare.endswith("__"):
            roots.setdefault(nid, f"alive_dunder: {bare}")
        elif bare.startswith(_DUCK_PROTOCOL_PREFIXES) and bare.endswith("_"):
            roots.setdefault(nid, f"alive_protocol: {bare} (IPython display protocol)")

    # Duck-typed streams: a class with a read/write method and another file-protocol method is file-like,
    # and the stdlib (TextIOWrapper, print, shutil, ...) calls its file-protocol methods.
    io_methods: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for edge in graph.get_edges(edge_type=EdgeType.DEFINES):
        method = symbol_by_id.get(edge.target_id)
        if method is not None and method.kind == NodeKind.METHOD:
            bare = method.name.rsplit(".", 1)[-1]
            if bare in _IO_METHODS:
                io_methods[edge.source_id].append((edge.target_id, bare))
    for methods in io_methods.values():
        names = {bare for _, bare in methods}
        if len(names) >= 2 and names & _IO_READ_WRITE:
            for mid, bare in methods:
                roots.setdefault(mid, f"alive_protocol: {bare} of a file-like class (called by stdlib io)")

    for edge in graph.get_edges(edge_type=EdgeType.DEFINES):
        method = symbol_by_id.get(edge.target_id)
        if method is None or method.kind != NodeKind.METHOD or edge.source_id not in own_families:
            continue
        bare = method.name.rsplit(".", 1)[-1]
        for fam in sorted(families(edge.source_id)):
            names, prefixes = STDLIB_PROTOCOL_METHODS[fam]
            if bare in names or bare.startswith(prefixes):
                roots.setdefault(edge.target_id, f"alive_protocol: {fam}.{bare} is called by the stdlib base")
                break

    # asv benchmarks: discovered by name under the benchmark dir
    bench_dir = _asv_benchmark_dir(repo_path)
    if bench_dir is not None:
        prefix = bench_dir.rstrip("/") + "/"
        suites: dict[str, list[str]] = defaultdict(list)  # class id -> its hook methods
        suite_ids: set[str] = set()
        for nid, node in symbol_by_id.items():
            if not node.file_path.startswith(prefix) or node.kind not in (NodeKind.FUNCTION, NodeKind.METHOD):
                continue
            bare = node.name.rsplit(".", 1)[-1]
            cls_id = None
            if node.kind == NodeKind.METHOD:
                cls_id = f"{node.file_path}:{nid.rsplit(':', 2)[1].rsplit('.', 1)[0]}:{NodeKind.CLASS}"
            if bare.startswith(_ASV_PREFIXES):
                roots.setdefault(nid, "alive_framework: asv benchmark")
                if cls_id is not None:
                    suite_ids.add(cls_id)
            elif cls_id is not None and bare in _ASV_HOOKS:
                suites[cls_id].append(nid)
        for cls_id in suite_ids:  # a class is a suite only if asv finds a benchmark in it
            if cls_id in symbol_by_id:
                roots.setdefault(cls_id, "alive_framework: asv benchmark suite")
            for hook in suites.get(cls_id, ()):
                roots.setdefault(hook, "alive_framework: asv benchmark setup/teardown")
    return roots


_REGISTER_CALLS = frozenset({"append", "add", "register", "setdefault", "update", "insert", "extend", "appendleft"})


def _stores_a_parameter(fn: ast.AST) -> bool:
    """True when *fn*, or a function nested in it, stores one of the parameters in a container: the body of a
    registering decorator (`REGISTRY[name] = fn`, `HOOKS.append(fn)`, `setattr(ns, name, fn)`)."""
    params: set[str] = set()
    for node in ast.walk(fn):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            a = node.args
            params.update(x.arg for x in [*a.posonlyargs, *a.args, *a.kwonlyargs])
            params.update(x.arg for x in (a.vararg, a.kwarg) if x is not None)

    def is_param(expr: ast.expr | None) -> bool:
        return isinstance(expr, ast.Name) and expr.id in params

    for node in ast.walk(fn):
        if isinstance(node, ast.Assign) and is_param(node.value):
            if any(isinstance(t, ast.Subscript) for t in node.targets):
                return True
        elif isinstance(node, ast.Call):
            f = node.func
            args = [*node.args, *(k.value for k in node.keywords)]
            if isinstance(f, ast.Attribute) and f.attr in _REGISTER_CALLS and any(is_param(x) for x in args):
                return True
            if isinstance(f, ast.Name) and f.id == "setattr" and len(node.args) == 3 and is_param(node.args[2]):
                return True
    return False


#: What :func:`_stores_a_parameter` looks for has one of these in its text.
_STORING = ("[", "setattr", *sorted(_REGISTER_CALLS))


def _function_of(own_text: str, name: str) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    """The function whose lines these are; None where they do not stand alone (a string in it begins further left)."""
    try:
        body = python_tree(textwrap.dedent(own_text)).body
    except (SyntaxError, ValueError):
        return None
    alone = body[0] if len(body) == 1 else None
    return alone if isinstance(alone, (ast.FunctionDef, ast.AsyncFunctionDef)) and alone.name == name else None


def _function_at(text: str, name: str, first: int) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    """The function in a file's text that starts at the line *first*, or whose first decorator does."""
    try:
        tree = python_tree(text)
    except (SyntaxError, ValueError):
        return None
    found = [d for d in ast.walk(tree) if isinstance(d, (ast.FunctionDef, ast.AsyncFunctionDef)) and d.name == name]
    return min((d for d in found if first <= d.lineno < first + 20), key=lambda d: d.lineno, default=None)


def _registry_decorator_roots(symbol_by_id: dict[str, Node], repo_path: Path) -> dict[str, str]:
    """Symbols decorated by an in-repo decorator (or decorator factory) that stores what it decorates in a registry.

    Why: `@register_invariant` / `@_register("first")` put the function in a dict or list that is read by iterating
    it, so no call or name read ever reaches the function. main 81a8c9a confirmed such functions dead (found by
    running code-intel on code-intel; planted registry_decorator controls 3/3 on click, rich and code-intel).
    Matching is by the decorator's bare name, which errs toward alive.
    """
    users: dict[str, list[str]] = defaultdict(list)
    for nid, node in symbol_by_id.items():
        for dec in node.decorators or ():
            head = dec.lstrip("@").split("(", 1)[0].strip().rsplit(".", 1)[-1]
            if head.isidentifier():
                users[head].append(nid)
    if not users:
        return {}
    candidates: dict[str, list[Node]] = defaultdict(list)
    for node in symbol_by_id.values():
        if node.kind in (NodeKind.FUNCTION, NodeKind.METHOD) and is_python(node):
            if node.name.rsplit(".", 1)[-1] in users and node.start_line:
                candidates[node.file_path].append(node)
    registrars: dict[str, str] = {}
    for file_path, nodes in candidates.items():
        try:
            text = read_source_text(repo_path / file_path, encoding="utf-8", errors="replace")
        except OSError:
            continue
        lines = text.split("\n")
        for node in nodes:
            bare, first = node.name.rsplit(".", 1)[-1], node.start_line or 0
            own = "\n".join(lines[first - 1 : node.end_line])
            if not any(word in own for word in _STORING):  # nearly all
                continue
            fn = _function_of(own, bare) or _function_at(text, bare, first)
            if fn is not None and _stores_a_parameter(fn):
                registrars.setdefault(bare, f"{file_path}:{node.start_line}")
    roots: dict[str, str] = {}
    for head, where in registrars.items():
        for nid in users[head]:
            roots[nid] = f"alive_registered: @{head} stores it in a registry ({where})"
    if roots:
        logger.info("Registry decorators: %d symbols registered by %d in-repo decorators", len(roots), len(registrars))
    return roots


_MARKER_FACTORIES = frozenset({"HookimplMarker", "HookspecMarker"})


def _marker_decorator_roots(graph: KnowledgeGraph, symbol_by_id: dict[str, Node], repo_path: Path) -> dict[str, str]:
    """Functions decorated by a module-level name bound to a plugin marker: ``impl = pluggy.HookimplMarker("shop")``.

    Why: the marker's name is the project's choice, so no pattern on the decorator text finds `@impl` (a planted
    pluggy control was confirmed dead with `@hookimpl` patterns in place). The binding says what it is.
    """
    markers: dict[str, str] = {}
    for node in graph.iter_nodes():
        if node.kind != NodeKind.FILE or not is_python(node):
            continue
        try:
            source = read_source(repo_path / node.file_path)
        except OSError:
            continue
        if b"Marker(" not in source:
            continue
        try:
            tree = python_tree(source.decode("utf-8", "replace"))
        except (SyntaxError, ValueError):
            continue
        for stmt in tree.body:
            if not (isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Call)):
                continue
            func = stmt.value.func
            head = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
            if head in _MARKER_FACTORIES:
                for target in stmt.targets:
                    if isinstance(target, ast.Name):
                        markers.setdefault(target.id, f"{head} at {node.file_path}:{stmt.lineno}")
    if not markers:
        return {}
    roots: dict[str, str] = {}
    for nid, node in symbol_by_id.items():
        for dec in node.decorators or ():
            head = dec.lstrip("@").split("(", 1)[0].strip().rsplit(".", 1)[-1]
            if head in markers:
                roots[nid] = f"alive_plugin: @{head} is a {markers[head]}"
                break
    return roots


def _export_roots(graph: KnowledgeGraph, symbol_by_id: dict[str, Node]) -> dict[str, str]:
    """Symbols a module explicitly exports: ``__all__`` entries, ``import X as X`` re-exports (PEP 484), and what it imports without reading
    it and says so (``# noqa: F401``)."""
    roots: dict[str, str] = {}
    dunder_all: dict[str, set[str]] = {}
    on_purpose: dict[tuple[str, str], int] = {}
    for node in graph.iter_nodes():
        if node.kind == NodeKind.FILE and node.metadata:
            if node.metadata.get("dunder_all"):
                dunder_all[node.file_path] = set(node.metadata["dunder_all"])
            for unread in unread_imports_of(node):
                if NOQA in unread.flag_set:  # the line says that it stays: others take the name from here
                    on_purpose[(node.file_path, unread.bound)] = unread.line
    # names a module binds by import -> target symbol
    for edge in graph.get_edges(edge_type=EdgeType.IMPORTS):
        if edge.target_id not in symbol_by_id or edge.metadata.get("deferred"):
            continue
        file_path = edge.source_id.rsplit(":", 2)[0]
        target_name = symbol_by_id[edge.target_id].name
        bound = edge.metadata.get("alias") or target_name
        if edge.metadata.get("alias") == target_name:
            roots.setdefault(edge.target_id, f"alive_exported: explicit re-export in {file_path}")
        elif bound in dunder_all.get(file_path, ()):
            roots.setdefault(edge.target_id, f"alive_exported: in __all__ of {file_path}")
        elif (file_path, bound) in on_purpose:
            roots.setdefault(edge.target_id, f"alive_exported: imported on purpose at {file_path}:{on_purpose[(file_path, bound)]}")
    for nid, node in symbol_by_id.items():
        if node.kind != NodeKind.METHOD and node.name in dunder_all.get(node.file_path, ()):
            roots.setdefault(nid, f"alive_exported: in __all__ of {node.file_path}")
    return roots


_NON_PACKAGE_DIRS = frozenset({"tests", "test", "testing", "examples", "example", "docs", "doc", "tools", "scripts",
                               "benchmarks", "bench"})


_PACKAGING_FILES = ("pyproject.toml", "setup.py", "setup.cfg")


def _library_dirs(graph: KnowledgeGraph, repo_path: Path) -> list[str]:
    """Project directories, repo-relative ("" for the root), whose packages are a library's public API.

    ``[tool.code-intel.dead-code] public-api`` at the root decides: true makes the repository a library, false
    makes it an application. "auto" (the default) takes the root when it is a library, and each subproject with its
    own packaging metadata that is one too (``src/open-r1/setup.py`` in a research repository).
    """
    setting = _public_api_setting(repo_path)
    if isinstance(setting, bool):
        return [""] if setting else []
    inits = [Path(n.file_path) for n in graph.iter_nodes() if n.kind == NodeKind.FILE and n.name == "__init__.py"]
    own = [""] if _is_library(repo_path, repo_path, inits) else []
    return own + [d for d in _subproject_dirs(graph, repo_path) if _is_library(repo_path, repo_path / d, inits)]


def _public_api_setting(repo_path: Path) -> bool | str:
    settings = repo_files.settings(repo_path, repo_path / "pyproject.toml")
    return settings.ask(_public_api_in) if settings is not None else "auto"


@repo_files.asks
def _public_api_in(text: str) -> bool | str:
    setting = table(toml(text), "tool", "code-intel", "dead-code").get("public-api", "auto")
    return setting if isinstance(setting, bool) else "auto"


@repo_files.asks
def _is_packaged_with_scripts(text: str) -> tuple[bool, bool]:
    """Whether a pyproject.toml is the metadata of a package, and whether that has a command."""
    data = toml(text)
    project, poetry = table(data, "project"), table(data, "tool", "poetry")
    return bool(project or poetry), bool(project.get("scripts") or project.get("gui-scripts") or poetry.get("scripts"))


def _is_library(repo_path: Path, project_dir: Path, inits: Iterable[Path]) -> bool:
    """A library has packaging metadata ([project], [tool.poetry], setup.py or setup.cfg), and declares no console or GUI scripts in any
    of them, or a package of it exports names for others to import: Flask has a command, and is a library. *inits*: the ``__init__.py``
    files of the repository, by their path in it."""
    settings = repo_files.settings(repo_path, project_dir / "pyproject.toml")
    packaged, is_program = settings.ask(_is_packaged_with_scripts) if settings is not None else (False, False)
    if not packaged and not any(repo_files.is_file(repo_path, project_dir / name) for name in ("setup.py", "setup.cfg")):
        return False
    return not (is_program or _setup_declares_scripts(repo_path, project_dir)) or _exports_names(repo_path, project_dir, inits)


def _exports_names(repo_path: Path, project_dir: Path, inits: Iterable[Path]) -> bool:
    """Whether a package of the project says which names it is imported for: ``__all__``, or ``from .app import Flask as Flask``."""
    folders = {project_dir, project_dir / "src", project_dir / "lib"}
    for init in sorted(inits):
        package = (repo_path / init).parent
        if package.parent not in folders or package.name in _NON_PACKAGE_DIRS or _private_or_vendored((package.name,)):
            continue
        try:
            tree = python_tree(repo_files.read_text(repo_path, repo_path / init))
        except (OSError, SyntaxError, ValueError, RecursionError, MemoryError):
            continue
        for statement in tree.body:
            if isinstance(statement, ast.ImportFrom) and any(a.asname == a.name for a in statement.names):
                return True
            if isinstance(statement, (ast.Assign, ast.AnnAssign)) and statement.value is not None:
                targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
                if any(isinstance(t, ast.Name) and t.id == "__all__" for t in targets) and getattr(statement.value, "elts", True):
                    return True
    return False


def _setup_declares_scripts(repo_path: Path, project_dir: Path) -> bool:
    # setup.py too: Django declared django-admin there until 2019, then in setup.cfg; checking only setup.cfg
    # made the same project a library at some commits and an app at others (git-history oracle, 3 Django parents)
    both = (repo_files.settings(repo_path, project_dir / name) for name in ("setup.cfg", "setup.py"))
    return any(settings.ask(_names_scripts) for settings in both if settings is not None)


@repo_files.asks
def _names_scripts(text: str) -> bool:
    return "console_scripts" in text or "gui_scripts" in text


_VENDORED_DIRS = frozenset({"vendor", "vendored", "third_party", "thirdparty", "site-packages"})


def _subproject_dirs(graph: KnowledgeGraph, repo_path: Path) -> list[str]:
    """Directories below the root that hold Python files and their own packaging metadata, outside tests, docs,
    examples and the other non-package directories, and outside private (``_vendor``) and vendored ones: a copy of
    someone else's library is not this repository's API."""
    dirs: set[str] = set()
    for node in graph.iter_nodes():
        if node.kind == NodeKind.FILE and is_python(node):
            parts = Path(node.file_path).parts[:-1]
            dirs.update("/".join(parts[:i]) for i in range(1, len(parts) + 1))
    return sorted(
        d
        for d in dirs
        if not _NON_PACKAGE_DIRS.intersection(Path(d).parts) and not _private_or_vendored(Path(d).parts)
        and any(repo_files.is_file(repo_path, repo_path / d / name) for name in _PACKAGING_FILES)
    )


def _private_or_vendored(parts: tuple[str, ...]) -> bool:
    return any(p.startswith(("_", ".")) or p in _VENDORED_DIRS for p in parts)


def _public_api_roots(
    graph: KnowledgeGraph, symbol_by_id: dict[str, Node], library_dirs: list[str], repo_path: Path
) -> dict[str, str]:
    """A library's public API: public names in public modules of its packages (no ``_`` component), and the public
    names a public package's ``__init__`` imports. A module the repository's own launchers run is a program, not API
    (pipeline/launchers.py)."""
    package_dirs = {
        str(Path(n.file_path).parent) for n in graph.iter_nodes()
        if n.kind == NodeKind.FILE and n.file_path.endswith("__init__.py")
    }
    files = {node.file_path for node in symbol_by_id.values()}
    launched = launched_modules(repo_path, files)
    modules = {f: _api_module(f, library_dirs, package_dirs) for f in files - launched}
    roots: dict[str, str] = {}
    for nid, node in symbol_by_id.items():
        module = modules.get(node.file_path) if not node.is_test else None
        qual = nid.rsplit(":", 2)[1]  # "Cls.method" for methods; Node.name is the bare name
        if module is not None and not any(p.startswith("_") for p in qual.split(".")):
            roots[nid] = f"alive_public_api: public API of a library, in {module}"
    for nid, reason in _reexport_roots(graph, symbol_by_id, _public_inits(package_dirs, library_dirs)).items():
        roots.setdefault(nid, reason)
    exported = {nid for nid in _export_roots(graph, symbol_by_id) if _project_parts(Path(symbol_by_id[nid].file_path).parts, library_dirs, package_dirs)}
    for nid, reason in _public_methods(graph, symbol_by_id, roots.keys() | exported).items():
        roots.setdefault(nid, reason)
    return roots


def _public_methods(graph: KnowledgeGraph, symbol_by_id: dict[str, Node], public: set[str]) -> dict[str, str]:
    """The public methods of each public class, its own and those it inherits: ``httpx.Client.get``, whose class stands in a private module."""
    above: dict[str, list[str]] = defaultdict(list)
    for edge in graph.get_edges(edge_type=EdgeType.EXTENDS):
        above[edge.source_id].append(edge.target_id)
    of_public = {nid: symbol_by_id[nid].name for nid in sorted(public) if symbol_by_id[nid].kind == NodeKind.CLASS}
    todo = list(of_public)
    while todo:
        cls = todo.pop()
        for base in above.get(cls, ()):
            if base not in of_public:
                of_public[base] = of_public[cls]
                todo.append(base)
    return {
        edge.target_id: f"alive_public_api: a public method of {of_public[edge.source_id]}, which the library exports"
        for edge in graph.get_edges(edge_type=EdgeType.DEFINES)
        if edge.source_id in of_public and (method := symbol_by_id.get(edge.target_id)) is not None
        and method.kind == NodeKind.METHOD and not method.name.rpartition(".")[2].startswith("_")
    }


def _reexport_roots(graph: KnowledgeGraph, symbol_by_id: dict[str, Node], public_inits: set[str]) -> dict[str, str]:
    """Public names a public package's ``__init__`` imports: reachable as ``pkg.name``."""
    roots: dict[str, str] = {}
    for edge in graph.get_edges(edge_type=EdgeType.IMPORTS):
        target = symbol_by_id.get(edge.target_id)
        if target is None or edge.metadata.get("deferred") or edge.source_id.rsplit(":", 2)[0] not in public_inits:
            continue
        bound = edge.metadata.get("alias") or target.name
        if not bound.startswith("_"):
            roots.setdefault(edge.target_id, f"alive_public_api: re-exported by {edge.source_id.rsplit(':', 2)[0]}")
    return roots


def _api_module(file_path: str, library_dirs: list[str], package_dirs: set[str]) -> str | None:
    """The dotted public module that a file is, or None: outside every library's packages, or a private module or in a
    private package."""
    path = Path(file_path)
    if path.suffix != ".py" or not any(str(p) in package_dirs for p in path.parents):
        return None  # a folder in a package needs no __init__.py of its own to be imported
    parts = _project_parts(path.parts, library_dirs, package_dirs)
    if not parts or parts[0] in _NON_PACKAGE_DIRS or _is_private_module(parts[:-1], path.stem):
        return None
    return ".".join(parts[:-1] + ([] if path.stem == "__init__" else [path.stem]))


def _is_private_module(packages: list[str], stem: str) -> bool:
    return any(p.startswith("_") for p in packages) or (stem.startswith("_") and stem not in ("__init__", "__main__"))


def _public_inits(package_dirs: set[str], library_dirs: list[str]) -> set[str]:
    """The ``__init__.py`` of every public package of a library: a public name it imports is reachable as
    ``pkg.name``."""
    out: set[str] = set()
    for path in sorted(package_dirs):
        parts = _project_parts(Path(path).parts, library_dirs, package_dirs)
        if parts and parts[0] not in _NON_PACKAGE_DIRS and not any(p.startswith("_") for p in parts):
            out.add(f"{path}/__init__.py" if path != "." else "__init__.py")
    return out


def _project_parts(parts: tuple[str, ...], library_dirs: list[str], package_dirs: set[str]) -> list[str] | None:
    """*parts* relative to the deepest library directory that holds them, without a leading ``src`` or ``lib`` that
    is not itself a package; None outside every library."""
    path = "/".join(parts)
    lib = max((d for d in library_dirs if not d or path.startswith(f"{d}/")), key=len, default=None)
    if lib is None:
        return None
    rel = list(parts[len(Path(lib).parts) if lib else 0 :])
    if rel and rel[0] in ("src", "lib") and (f"{lib}/{rel[0]}" if lib else rel[0]) not in package_dirs:
        rel = rel[1:]
    return rel


def _module_names_for_file(file_path: str) -> set[str]:
    """Dotted module names a file can be imported as ("src/pkg/a.py" -> {"src.pkg.a", "pkg.a"})."""
    if not file_path.endswith(".py"):
        return set()
    dotted = file_path[: -len(".py")].replace("/", ".")
    if dotted.endswith(".__init__"):
        dotted = dotted[: -len(".__init__")]
    names = {dotted}
    for prefix in ("src.", "lib."):
        if dotted.startswith(prefix):
            names.add(dotted[len(prefix):])
    return names


def _entry_point_roots(symbol_by_id: dict[str, Node], repo_path: Path) -> dict[str, str]:
    """Map node_id -> alive reason for symbols named by declared entry points."""
    targets = _declared_entry_points(repo_path)
    if not targets:
        return {}
    wanted: dict[tuple[str, str], str] = {}
    for ref, script in targets.items():
        module, _, attr = ref.partition(":")
        attr = attr.strip()
        if module and attr:
            wanted[(module.strip(), attr)] = script
            head = attr.split(".", 1)[0]  # "obj.method": keep the object alive too
            wanted.setdefault((module.strip(), head), script)
    roots: dict[str, str] = {}
    for nid, node in symbol_by_id.items():
        for module in _module_names_for_file(node.file_path):
            script = wanted.get((module, node.name))
            if script is not None:
                roots[nid] = f"alive_entry: declared entry point '{script}'"
                break
    return roots


def _is_dispatch(edge: Edge) -> bool:
    """A link to a method that may run: only on an object of its class, which somebody has to make."""
    return (edge.metadata or {}).get("resolution_tier") in ("override_dispatch", USED_ON_VALUE)


def _direct_calls(graph: KnowledgeGraph) -> list[Edge]:
    """The edges whose source runs its target (a tag and a hook, too) that are uses as they stand: all but dispatch, whose users
    _implied_uses names instead."""
    return [e for kind in RUNS for e in graph.get_edges(edge_type=kind) if not _is_dispatch(e)]


def _implied_uses(graph: KnowledgeGraph) -> list[tuple[str, str, float]]:
    """(user, used, confidence) for the uses that are not direct calls: nested defs, overrides reached by dispatch,
    methods that implement one of a base, an interface or a trait, and what a class is built on."""
    return _nested_uses(graph) + _dispatch_uses(graph) + _base_uses(graph)


def _base_uses(graph: KnowledgeGraph) -> list[tuple[str, str, float]]:
    """A class that is used needs the classes and interfaces it is built on: ``class Sub extends Live``, ``new Sub()``."""
    classes = tuple(f":{kind}" for kind in (NodeKind.CLASS, NodeKind.INTERFACE))
    links = [e for kind in (EdgeType.EXTENDS, EdgeType.IMPLEMENTS) for e in graph.get_edges(edge_type=kind)]
    return [(e.source_id, e.target_id, e.confidence) for e in links if e.source_id.endswith(classes)]


def _nested_uses(graph: KnowledgeGraph) -> list[tuple[str, str, float]]:
    """A def or class nested in a def lives as long as its owner, when the owner uses it.

    It is reached by being returned, passed or registered (``return wrapper``, ``@app.tool()`` on a closure,
    ``executor.submit(work)``, ``formatter_class = Fancy``), none of which is a CALLS edge. Since 2026-12-16 nested
    defs are their own nodes (``outer.inner``), and since 2026-12-17 nested classes. Counting the owner as a user
    keeps them exactly as alive as before, when their body was part of the owner. A def whose owner never reads its
    name (``unread_nested`` on its File node, pipeline/unused_nested.py) gets no use: nothing else can see it.
    """
    unread = _unread_nested_lines(graph)
    return [(owner, n.id, 1.0) for n in graph.iter_nodes()
            if n.kind in _FUNCTIONS | {NodeKind.CLASS} and (owner := (n.metadata or {}).get("nested_in"))
            and n.start_line not in unread.get(n.file_path, ())]


def _unread_nested_lines(graph: KnowledgeGraph) -> dict[str, set[int]]:
    """File path -> first lines of the nested defs its owners never read (``unread_nested``)."""
    return {n.file_path: set(lines) for n in graph.iter_nodes()
            if n.kind == NodeKind.FILE and (lines := (n.metadata or {}).get("unread_nested"))}


def _dispatch_uses(graph: KnowledgeGraph) -> list[tuple[str, str, float]]:
    """An override reached by dispatch (``self.m()`` in a base class), or a method by what is used on a value, runs only on
    an instance of its class or of a subclass, so those classes are its users, not the calling site (rapid type analysis).
    Taking the calling site kept every override of a never-built subclass alive. The same holds for a method that implements
    another, which whoever has the interface may call; for one that takes the place of code (``replaces_code``) only if somebody
    calls that."""
    dispatch = [e for e in graph.get_edges(edge_type=EdgeType.CALLS) if _is_dispatch(e)]
    implementing = [e for e in graph.get_edges(edge_type=EdgeType.IMPLEMENTS) if e.source_id.endswith(f":{NodeKind.METHOD}")]
    if not dispatch and not implementing:
        return []
    class_of, subclasses = _method_classes(graph), _subclass_index(graph)
    uses: list[tuple[str, str, float]] = []
    wanted = _wanted_methods(graph, implementing)
    for e in implementing:
        if e.metadata.get("replaces_code") and e.target_id not in wanted:
            continue
        cls = class_of.get(e.source_id)
        users = _reached([cls], subclasses) if cls is not None else {e.target_id}
        sure = 1.0 if (e.metadata or {}).get("by_shape") else e.confidence  # Go: it does fit, and nobody says so in the code
        uses.extend((user, e.source_id, sure) for user in sorted(users))
    for e in dispatch:
        cls = class_of.get(e.target_id)
        caller = graph.get_node(e.source_id)
        if e.target_id.endswith(f":{NodeKind.CLASS}") and caller is not None and _is_test_site(caller):
            continue  # a test's attribute holds it (``box_class = Box``): no reason to skip the name-read rule
        users = _reached([cls], subclasses) if cls is not None else {e.source_id}
        uses.extend((user, e.target_id, e.confidence) for user in sorted(users))
    return uses


def _wanted_methods(graph: KnowledgeGraph, implementing: list[Edge]) -> set[str]:
    """The methods with code of their own that a call may reach through another one: those that something names, but for the methods
    that take their place (``super.save()``), and those that stand for one that is wanted themselves."""
    below: dict[str, set[str]] = defaultdict(set)
    for e in implementing:
        below[e.target_id].add(e.source_id)
    if not any(e.metadata.get("replaces_code") for e in implementing):
        return set()
    named = {e.target_id for e in (*_direct_calls(graph), *graph.get_edges(edge_type=EdgeType.REFERENCES)) if e.source_id not in below[e.target_id]}
    wanted: set[str] = set()
    todo = [*named, *(e.source_id for e in implementing if not e.metadata.get("replaces_code"))]
    while todo:
        if (method := todo.pop()) not in wanted:
            wanted.add(method)
            todo += below[method]
    return wanted


def _method_classes(graph: KnowledgeGraph) -> dict[str, str]:
    """Method id -> the class that defines it."""
    return {e.target_id: e.source_id for e in graph.get_edges(edge_type=EdgeType.DEFINES)
            if (owner := graph.get_node(e.source_id)) is not None and owner.kind == NodeKind.CLASS}


def _subclass_index(graph: KnowledgeGraph) -> dict[str, set[str]]:
    subclasses: dict[str, set[str]] = defaultdict(set)
    for e in graph.get_edges(edge_type=EdgeType.EXTENDS):
        subclasses[e.target_id].add(e.source_id)
    return subclasses


def detect_dead_code(
    graph: KnowledgeGraph,
    repo_path: Path,
    classifiers: list[Classifier] | None = None,
    frontend_root: Path | None = None,
    judged: bool = True,
) -> KnowledgeGraph:
    """Detect dead, suspected, and deprecated symbols.

    Args:
        graph: KnowledgeGraph with nodes + edges from Phases 1-6.
        repo_path: Absolute path to the repository root.
        classifiers: Optional list of alive classifiers. Defaults to
            DEFAULT_CLASSIFIERS if not provided.
        frontend_root: The ``--frontend`` repository, whose files the graph holds under ``frontend/``.
        judged: False where nobody asks who is dead: then only the symbols with a way in are marked, with their ``alive_reason``.

    Returns:
        The same KnowledgeGraph with dead_status metadata on every symbol node.
    """
    ways = ways_in(graph, repo_path, classifiers, frontend_root)
    if judged:
        return who_is_dead(ways)
    for nid in ways.alive.keys() - ways.deprecated.keys():  # it keeps this reason in the second half, which judges only what nothing in use leads to
        node = ways.symbols[nid]
        node.metadata = {**(node.metadata or {}), "alive_reason": ways.alive[nid]}
    return graph


@dataclass(frozen=True)
class Ways:
    """What the first half of the search has found, for the second one (:func:`who_is_dead`)."""

    graph: KnowledgeGraph
    repo_path: Path
    roots: list[tuple[str, Path]]
    files: list[Node]
    symbols: dict[str, Node]
    alive: dict[str, str]  # symbol -> the way in
    not_imported: dict[str, str]
    offered: dict[str, str]
    deprecated: dict[str, str]


@repo_files.whole_graph_stage
def ways_in(
    graph: KnowledgeGraph,
    repo_path: Path,
    classifiers: list[Classifier] | None = None,
    frontend_root: Path | None = None,
) -> Ways:
    """The first half of :func:`detect_dead_code`: where somebody from outside comes in, as an entry that is declared, a handler of a framework
    or an export, and what is deprecated."""
    active_classifiers = classifiers if classifiers is not None else DEFAULT_CLASSIFIERS
    roots = [("", repo_path)] + ([("frontend/", frontend_root)] if frontend_root is not None else [])

    # 1. Collect symbol nodes
    symbol_by_id: dict[str, Node] = {}
    symbol_ids: set[str] = set()
    # nobody looked for the uses in these files: neither were the names collected that they read, nor did their plug-in resolve each use
    files = [n for n in graph.iter_nodes() if n.kind == NodeKind.FILE]
    unproven = {n.file_path for n in files if (n.metadata or {}).keys().isdisjoint(("name_reads", "dead_code_uses"))}
    for node in graph.iter_nodes():
        # a language plug-in below L3 marks its symbols calls_traced=False: with no CALLS edges, every one of
        # them would look dead, so they are left out (no dead_status, reported as alive). A plug-in whose calls are
        # traced but whose entry points are not modelled yet marks dead_code_roots=False, for the same reason
        # (docs/decisions/0012-dead-code-roots-before-dead-code.md)
        meta = node.metadata or {}
        skipped = meta.get("calls_traced") is False or meta.get("dead_code_roots") is False
        if node.kind in _SYMBOL_KINDS and not skipped and node.file_path not in unproven:
            symbol_by_id[node.id] = node
            symbol_ids.add(node.id)

    logger.info("Dead code detection: %d symbols", len(symbol_ids))

    # 2b. Pre-compute indices for expensive classifiers (Phase 19 perf fix)
    # Pydantic: set of method IDs defined by Pydantic classes
    all_nodes = graph.iter_nodes()
    pydantic_class_ids = {n.id for n in all_nodes if n.kind == NodeKind.CLASS and n.metadata and n.metadata.get("is_pydantic")}
    pydantic_method_ids: set[str] = set()
    if pydantic_class_ids:
        for edge in graph.get_edges(edge_type=EdgeType.DEFINES):
            if edge.source_id in pydantic_class_ids:
                pydantic_method_ids.add(edge.target_id)

    # FastAPI Depends: set of function names referenced in Depends() calls
    depends_names: set[str] = set()
    for node in all_nodes:
        for text in (node.parameters, node.source):
            if text and "Depends(" in text:
                depends_names.update(_DEPENDS_RE.findall(text))

    # Build optimized classifiers that use O(1) lookups instead of O(N) scans
    def _fast_classify_pydantic(node: Node, _graph: KnowledgeGraph) -> str | None:
        if node.metadata and node.metadata.get("is_pydantic"):
            return "alive_pydantic: Pydantic model"
        if node.kind == NodeKind.METHOD and node.id in pydantic_method_ids:
            return "alive_pydantic: method on Pydantic model"
        return None

    def _fast_classify_fastapi_depends(node: Node, _graph: KnowledgeGraph) -> str | None:
        if node.kind == NodeKind.FUNCTION and node.name in depends_names:
            return "alive_fastapi_depends: Depends()"
        return None

    framework_rules = _framework_rules(repo_path)

    def _fast_classify_framework(node: Node, _graph: KnowledgeGraph) -> str | None:
        return _classify_framework(node, _graph, framework_rules)

    # Swap expensive classifiers with fast versions
    classifier_replacements: dict[Classifier, Classifier] = {
        _classify_framework: _fast_classify_framework,
        _classify_pydantic: _fast_classify_pydantic,
        _classify_fastapi_depends: _fast_classify_fastapi_depends,
    }
    optimized_classifiers = [classifier_replacements.get(c, c) for c in active_classifiers]

    logger.info(
        "Pre-computed indices: %d pydantic methods, %d Depends names",
        len(pydantic_method_ids),
        len(depends_names),
    )

    # 3. Classify alive symbols (DEAD-002 through DEAD-008, DEAD-011)
    alive_reasons: dict[str, str] = {}
    for nid, node in symbol_by_id.items():
        for classifier in optimized_classifiers:
            reason = classifier(node, graph)
            if reason is not None:
                alive_reasons[nid] = reason
                break

    # 3a. Declared entry points (console scripts, plugin entry points)
    for nid, reason in _entry_point_roots(symbol_by_id, repo_path).items():
        alive_reasons.setdefault(nid, reason)

    # 3a'. Whitelists: configured globs, stdlib protocol methods, asv benchmarks
    for nid, reason in _whitelist_roots(graph, symbol_by_id, repo_path).items():
        alive_reasons.setdefault(nid, reason)
    for nid, reason in _registry_decorator_roots(symbol_by_id, repo_path).items():
        alive_reasons.setdefault(nid, reason)
    for nid, reason in _marker_decorator_roots(graph, symbol_by_id, repo_path).items():
        alive_reasons.setdefault(nid, reason)
    # 3a'''. Framework plug-ins: handlers, hooks and conventions a framework calls (pipeline/frameworks). Computed
    # first: a class a plug-in claims is left to it by the override rule, but overrides keep their place as reasons.
    framework_roots, claimed = _framework_roots(graph, repo_path, symbol_by_id, roots)
    not_imported, offered = offered_to_others(graph, [mount for mount, _ in roots])
    overrides = override_roots(graph, symbol_by_id, repo_path, claimed)
    for nid, reason in overrides.items():
        if is_python(symbol_by_id[nid]):
            alive_reasons.setdefault(nid, reason)
    for nid, reason in framework_roots.items():
        alive_reasons.setdefault(nid, reason)

    # 3a''. Exports (explicit re-exports, __all__) and, for libraries, the public API
    for nid, reason in _export_roots(graph, symbol_by_id).items():
        alive_reasons.setdefault(nid, reason)
    if library_dirs := _library_dirs(graph, repo_path):
        for nid, reason in _public_api_roots(graph, symbol_by_id, library_dirs, repo_path).items():
            alive_reasons.setdefault(nid, reason)

    # 3a''''. Roots a language plug-in knows and no Python rule can see (a Rust `fn main`, trait impl items, a crate's
    # public API): "alive_<category>: why" in metadata["dead_code_root"] (docs/decisions/0060-plugin-dead-code-roots.md)
    for nid, node in symbol_by_id.items():
        reason = (node.metadata or {}).get("dead_code_root")
        if isinstance(reason, str) and reason.startswith("alive_"):
            alive_reasons.setdefault(nid, reason)
    # Of a base in TypeScript nothing says which methods it calls: any reason that knows more comes first
    for nid, reason in overrides.items():
        alive_reasons.setdefault(nid, reason)

    logger.info("Alive classifications: %d", len(alive_reasons))
    deprecated = _detect_deprecated(symbol_ids, symbol_by_id, repo_path, graph)
    return Ways(graph, repo_path, roots, files, symbol_by_id, alive_reasons, not_imported, offered, deprecated)


@repo_files.whole_graph_stage
def who_is_dead(ways: Ways) -> KnowledgeGraph:
    """The second half of :func:`detect_dead_code`: what nothing in use leads to."""
    graph, repo_path, roots, files, symbol_by_id = ways.graph, ways.repo_path, ways.roots, ways.files, ways.symbols
    symbol_ids, alive_reasons, deprecated = set(symbol_by_id), dict(ways.alive), ways.deprecated

    # 2. Build inverted CALLS index (DEAD-001)
    callers_of: dict[str, set[str]] = defaultdict(set)
    caller_confidence: dict[tuple[str, str], float] = {}
    for edge in _direct_calls(graph):
        callers_of[edge.target_id].add(edge.source_id)
        # A review keeps each call site. A later guess cannot undo a resolved call.
        pair = (edge.source_id, edge.target_id)
        caller_confidence[pair] = max(caller_confidence.get(pair, 0.0), edge.confidence)
    for user, used, confidence in _implied_uses(graph):
        callers_of[used].add(user)
        caller_confidence.setdefault((user, used), confidence)
    file_ids = {node.file_path: node.id for node in files}
    idle = {(n.file_path, name): set(lines) for n in files for name, lines in (n.metadata or {}).get(IDLE_LINES, {}).items()}
    # A symbol passed on, a constant read, or a class named as a type, is used by whoever does so.
    for edge in chain(graph.get_edges(edge_type=EdgeType.REFERENCES), graph.get_edges(edge_type=EdgeType.USES_TYPE)):
        if edge.metadata.get("call_type") == "path":  # a path in a string: the name-read rule judges it, and says where it stands
            continue
        target = symbol_by_id.get(edge.target_id)
        if target is not None and (lines := idle.get((target.file_path, target.name))) and edge.source_id.startswith(f"{target.file_path}:"):
            if set() < {place[0] for place in places_of(edge.metadata)} <= lines:
                continue  # ``export default Card``, ``Card.displayName = "Card"``
        used = target if edge.type == EdgeType.REFERENCES else None
        if used is not None and used.kind == NodeKind.CONSTANT and is_python(used):
            continue  # the name-read rule judges it, by every read of its name, also where no link can say whose it is
        user, source = symbol_by_id.get(edge.source_id) if edge.type == EdgeType.REFERENCES else None, edge.source_id
        if user is not None and user.kind == NodeKind.CONSTANT and is_python(user):
            source = file_ids[user.file_path]  # ``TABLE = {"a": table}``: the file runs that line, whoever asks for TABLE, a framework too
        callers_of[edge.target_id].add(source)
        pair = (source, edge.target_id)
        caller_confidence[pair] = max(caller_confidence.get(pair, 0.0), edge.confidence)
    # 2a. Uses a language plug-in sees that are not calls (a Rust function passed as a value, a call written in a
    # macro body): metadata["dead_code_refs"] lists the symbols a node keeps alive while it is alive itself
    # (docs/decisions/0060-plugin-dead-code-roots.md)
    for node in graph.iter_nodes():
        for target in (node.metadata or {}).get("dead_code_refs") or ():
            callers_of[target].add(node.id)
            caller_confidence[(node.id, target)] = 1.0  # also where a possible call names the same two
    for user, target in import_liveness(graph, files, (mount for mount, _ in roots)):
        callers_of[target].add(user)
        caller_confidence[(user, target)] = 1.0
    # A macro call outside of any function has its file as the user, and the file is no test: what only its test modules use has a user of its own.
    tests_of_a_file = set[str]()
    for file in files:
        for target in (file.metadata or {}).get("used_by_tests") or ():
            tests = f"{file.id}#tests"
            tests_of_a_file.add(tests)
            callers_of[target].discard(file.id)
            callers_of[target].add(tests)
            caller_confidence[(tests, target)] = 1.0
    loaded, perhaps_loaded = loaded_exports(graph)
    sources = [node.file_path for node in files if is_module(node)]
    given, perhaps_given = handed_over(graph, [*given_paths(graph), *config_paths(roots, sources)])
    perhaps_loaded = perhaps_given | perhaps_loaded
    for loader, targets in loaded.items():
        for target in targets:
            callers_of[target].add(loader)
            caller_confidence[(loader, target)] = 1.0
    # A symbol's use of itself keeps nothing alive: a function only it calls (recursion) is as dead as one nothing
    # calls. The Python tracer records no such edge; the C, C++ and Rust plug-ins do, as their compilers' indexes do.
    for nid, users in callers_of.items():
        users.discard(nid)

    # Nor does a special method keep its own class alive (``isinstance(other, Pair)`` in ``Pair.__eq__``): Python calls it on an
    # object of the class, so somebody else must have made one.
    for method, cls in _method_classes(graph).items():
        if alive_reasons.get(method, "").startswith("alive_dunder"):
            callers_of.get(cls, set()).discard(method)

    # 3a'''''. What a language plug-in cannot judge: something it cannot read may use the symbol (a Rust attribute macro). Such a
    # symbol keeps what it uses, and where nothing else uses it, it is suspected with that reason (rust_macros.py)
    unsure = {
        nid: reason
        for nid, node in symbol_by_id.items()
        if nid not in alive_reasons and isinstance(reason := (node.metadata or {}).get("dead_code_unsure"), str)
    }

    for nid, reason in given.items():  # a package has them, and calls what it wants
        if nid in symbol_by_id:
            alive_reasons.setdefault(nid, f"alive_reference: {reason}")

    # 3b. Forward BFS from entry points (FWD-01 through FWD-05)
    forward_alive = _forward_bfs(graph, symbol_ids, alive_reasons)

    # 3c. Router mount verification (FWD-09)
    unmounted_endpoints = _verify_router_mounts(graph, symbol_ids)

    # 4. What nothing in use leads to (DEAD-001), 5. which of that is in a circle, 5b. name-read rule
    in_text = _paths_in_text(graph)
    used_by: dict[str, set[str]] = defaultdict(set)
    for nid in symbol_ids:
        for user in callers_of.get(nid, ()):
            used_by[user].add(nid)
    beside = used_by.keys() - symbol_ids  # a file, or what nobody judges: it runs, and so does what it uses

    def dead_without(kept: dict[str, str]) -> _Dead:
        # From what is in use on, not "are all its callers dead?": two that call each other answer that with no, for each other and for all
        # that only they use.
        dead_candidates = symbol_ids - _reached(kept.keys() | beside, used_by)
        scc_dead = _in_cycles(dead_candidates, callers_of)
        by_modules = _named_by_modules(graph, repo_path, symbol_by_id, dead_candidates)
        read = _name_read_demotions(graph, symbol_by_id, dead_candidates, callers_of, in_text, by_modules)
        return _Dead(dead_candidates - read[0].keys(), scc_dead, *read)

    # Name-read rule: a zero-caller symbol whose name is read anywhere outside its own definition is ALIVE,
    # not "possibly dead". Why: an unresolved read is a gap in the call graph (a value reference, an attribute
    # call the resolver missed), not evidence of death. On click 8.1.8 the old "possibly dead" tier listed 51
    # such symbols and nearly all were alive (convert/_clamp overrides, Config, the Windows console classes).
    # The read is kept as ``dead_gap`` so the gaps can be reported to the call-graph owners and counted.
    found = dead_without(alive_reasons | unsure)
    # 5c. No use is seen, but a load by an unknown path may mean it, or there may be a use that nothing here shows, or a symbol like that uses
    # it: at most suspected
    in_pages = named_in_pages((n for nid in found.candidates if is_ts(n := symbol_by_id[nid])), roots)
    # dead_detail -> symbol -> reason; the first that has a symbol knows most of it
    perhaps = {"perhaps_loaded": perhaps_loaded, "named_in_page": in_pages, "file_not_imported": ways.not_imported, "offered": ways.offered}
    detail_of = {nid: detail for detail, those in reversed(perhaps.items()) for nid in those if nid in found.candidates}
    perhaps_loaded = {nid: perhaps[detail][nid] for nid, detail in detail_of.items()}
    others = {nid: symbol_by_id[nid] for nid in found.candidates - perhaps_loaded.keys()}
    # a Rust call on a value of unknown type (rust_unplaced.py)
    unplaced = {nid: reason for nid, node in others.items() if isinstance(reason := (node.metadata or {}).get("dead_code_unplaced"), str)}
    unseen = unseen_uses(graph, others, repo_path) | unplaced
    if in_doubt := perhaps_loaded | unseen:
        before, found = found.candidates, dead_without(alive_reasons | unsure | in_doubt)
        for nid in sorted(before - found.candidates - in_doubt.keys()):
            user = next((symbol_by_id[c] for c in sorted(callers_of.get(nid, ())) if c in in_doubt), None)
            of = f"by {user.name} ({user.file_path}:{user.start_line})" if user is not None else "in code"
            unseen[nid] = f"it is used {of} that may be in use, though nothing shows it"
    dead_candidates, scc_dead, name_read_gaps, read_notes, read_in_dead, in_live_text = found

    # 6. Suspected detection
    test_node_ids = tests_of_a_file
    # A parser can mark one symbol as a test without marking the file.
    test_sites: dict[tuple[str, bool, bool], bool] = {}
    for node in graph.iter_nodes():
        key = (node.file_path, node.is_test is True, is_python(node))
        if key not in test_sites:
            test_sites[key] = _is_test_site(node)
        if test_sites[key]:
            test_node_ids.add(node.id)

    extended = {e.target_id for e in graph.get_edges(edge_type=EdgeType.EXTENDS) if e.source_id not in test_node_ids}
    extended |= {nid for nid in symbol_ids if is_only_a_conftest(symbol_by_id[nid].file_path)}  # tests are what it is for
    suspected = _detect_suspected(
        symbol_ids, dead_candidates, alive_reasons, callers_of, caller_confidence, test_node_ids, in_live_text, extended
    )
    suspected |= perhaps_loaded

    for nid, reason in unsure.items():
        if not callers_of.get(nid, set()) - dead_candidates:
            suspected[nid] = reason

    # 7. Compare forward vs bottom-up classifications
    _compare_classifications(
        symbol_ids, forward_alive, dead_candidates, alive_reasons, callers_of, symbol_by_id
    )

    # 8. Store metadata on nodes (DEAD-010) + dead_detail (FWD-06)
    taken_at = _unread_imports_of(graph, dead_candidates)
    for nid in symbol_ids:
        node = symbol_by_id[nid]
        if node.metadata is None:
            node.metadata = {}
        if "handed" in node.metadata and (nid in dead_candidates or nid in unseen or nid in suspected):
            continue  # ``app.get("/x", (c) => ...)`` in a function is in use when that is: its row says it for all of them

        if nid in dead_candidates:
            node.metadata["dead_status"] = "dead"
            node.metadata["dead_confidence"] = 1.0
            # Determine specific reason and dead_detail
            callers = callers_of.get(nid, set())
            node.metadata["dead_reason"], node.metadata["dead_detail"] = _dead_kind(
                bool(callers), nid in scc_dead, nid in read_in_dead
            )
            node.metadata["dead_evidence"] = _dead_evidence(
                node, callers, symbol_by_id, nid in scc_dead, read_notes.get(nid), taken_at.get(nid)
            )
        elif nid in unseen:
            node.metadata["dead_status"] = "suspected"
            node.metadata["dead_confidence"] = 0.7
            node.metadata["dead_reason"] = f"not seen in use, but {unseen[nid]}"
            node.metadata["dead_detail"] = "unplaced_call" if nid in unplaced else "unseen_use"
        elif nid in name_read_gaps:
            node.metadata["dead_status"] = "alive"
            node.metadata["alive_reason"] = f"kept alive: {name_read_gaps[nid]}"
            node.metadata["dead_gap"] = name_read_gaps[nid]
        elif nid in suspected:
            node.metadata["dead_status"] = "suspected"
            node.metadata["dead_confidence"] = 0.7
            node.metadata["dead_reason"] = suspected[nid]
            # Determine suspected dead_detail
            reason_text = suspected[nid]
            if nid in perhaps_loaded:
                node.metadata["dead_detail"] = detail_of[nid]
            elif reason_text == unsure.get(nid):
                node.metadata["dead_detail"] = "given_to_macro"
            elif "test" in reason_text:
                node.metadata["dead_detail"] = "test_only"
            elif "low-confidence" in reason_text or "low_confidence" in reason_text:
                node.metadata["dead_detail"] = "low_confidence"
        elif nid in deprecated:
            node.metadata["dead_status"] = "deprecated"
            node.metadata["dead_confidence"] = 1.0
            node.metadata["dead_reason"] = deprecated[nid]
            # Determine deprecated dead_detail from reason prefix
            dep_reason = deprecated[nid]
            if dep_reason.startswith("deprecated_decorator"):
                node.metadata["dead_detail"] = "deprecated_decorator"
            elif dep_reason.startswith("deprecated_warning"):
                node.metadata["dead_detail"] = "deprecated_warning"
            elif dep_reason.startswith("deprecated_directory"):
                node.metadata["dead_detail"] = "deprecated_directory"
            else:
                node.metadata["dead_detail"] = "deprecated"
        else:
            node.metadata["dead_status"] = "alive"
            node.metadata["alive_reason"] = alive_reasons.get(nid, "has live callers")

    # 8b. Override dead_detail for unmounted router endpoints (FWD-09)
    for nid in unmounted_endpoints & dead_candidates:
        node = symbol_by_id[nid]
        node.metadata["dead_detail"] = "unreachable_endpoint"
        node.metadata["dead_status"] = "suspected"
        node.metadata["dead_confidence"] = 0.8
        node.metadata["dead_reason"] = "endpoint handler on unmounted APIRouter"

    # 9. Hierarchical rollup
    dead_files, dead_dirs = _compute_rollups(graph, dead_candidates, symbol_ids)

    # Store rollup metadata on FILE and FOLDER nodes
    for node in graph.iter_nodes():
        if node.kind == NodeKind.FILE and node.file_path in dead_files:
            if node.metadata is None:
                node.metadata = {}
            node.metadata["dead_status"] = "dead"
            node.metadata["dead_reason"] = "all symbols dead"
        elif node.kind == NodeKind.FOLDER:
            # Folder node file_path is the directory path
            if node.file_path in dead_dirs:
                if node.metadata is None:
                    node.metadata = {}
                node.metadata["dead_status"] = "dead"
                node.metadata["dead_reason"] = "all files dead"

    logger.info(
        "%d dead files, %d dead dirs",
        len(dead_files),
        len(dead_dirs),
    )

    # 9b. Imports nothing reads (Python): what the parser found unread, minus re-exports and kept-on-purpose imports
    dead_import_count = mark_dead_imports(graph, ModuleEffects(graph, repo_path).run_by)
    logger.info("%d dead imports", dead_import_count)

    # 10. Build report list (DEAD-009)
    reports: list[DeadCodeReport] = []
    for nid in symbol_ids:
        node = symbol_by_id[nid]
        meta = node.metadata or {}
        status = meta.get("dead_status", "alive")
        if status in ("dead", "suspected", "deprecated"):
            reports.append(
                DeadCodeReport(
                    symbol_id=nid,
                    symbol_name=node.name,
                    file_path=node.file_path,
                    reason=meta.get("dead_reason", ""),
                    confidence=meta.get("dead_confidence", 1.0),
                    status=status,
                )
            )

    # 11. Log summary
    dead_count = sum(1 for r in reports if r.status == "dead")
    suspected_count = sum(1 for r in reports if r.status == "suspected")
    deprecated_count = sum(1 for r in reports if r.status == "deprecated")
    alive_count = len(symbol_ids) - len(reports)

    logger.info(
        "Dead code summary: %d dead, %d suspected, %d deprecated, %d alive",
        dead_count,
        suspected_count,
        deprecated_count,
        alive_count,
    )

    # 12. Return graph
    return graph
