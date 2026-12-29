"""The framework stage: plug-in endpoints become Endpoint nodes + ROUTES_TO edges; plug-in roots feed dead code.

``detect_framework_endpoints`` runs inside the entry-point stage (``pipeline/entry_points.py``).
``framework_alive_roots`` and ``framework_decorator_rules`` run inside dead-code detection.

Endpoint ids stay ``endpoint:<METHOD>:<path>`` (the API-surface matcher and older graphs rely on it). Two handlers
of the same method and path share the node, which keeps the first declaration (sorted by file, then line; what the
application serves before what tests alone load, and there what is certain before what is possible) and gets one ROUTES_TO
edge per handler.
"""

from __future__ import annotations

import logging
import time
import weakref
from collections import defaultdict
from collections.abc import Mapping, Sequence, Set
from pathlib import Path
from typing import Any

from code_intel.constants import LOADED_BY_TESTS, MAY_RUN, PATH_TEXTS, EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline import repo_files
from pipeline.frameworks import EndpointHit, FrameworkPlugin, load_frameworks
from pipeline.frameworks.click_parameters import link_click_parameters
from pipeline.frameworks.context import FileCache, FrameworkCtx, PreviousNotes
from pipeline.frameworks.flask_references import link_flask_references
from pipeline.frameworks.test_clients import link_test_clients
from pipeline.frameworks.wrapped_calls import link_wrapped_calls
from pipeline.parse_cache import let_go_of_typescript

logger = logging.getLogger(__name__)

_LAST_TIMINGS: dict[str, float] = {}

# One build's file cache, handed from the endpoint stage to the alive stage (which releases it).
# Keyed by id(graph) with a finalizer, so an abandoned build frees it too. Re-reading and re-parsing in the
# alive stage cost Django 2,788 file reads (17.4 MB) a second time per build.
_BUILD_FILES: dict[int, tuple[tuple, FileCache]] = {}


_WATCHED: set[int] = set()  # graphs with a finalizer already (one per graph, not one per build)


def _forget(key: int) -> None:
    _BUILD_FILES.pop(key, None)
    _WATCHED.discard(key)


def _hand_over(graph: KnowledgeGraph, roots: Sequence[tuple[str, Path]], cache: FileCache) -> None:
    key = id(graph)
    if key not in _WATCHED:
        weakref.finalize(graph, _forget, key)
        _WATCHED.add(key)
    _BUILD_FILES[key] = (_roots_key(roots), cache)


def _end_stage(ctx: FrameworkCtx) -> None:
    # Both indexes point back to their context. A build defers cyclic collection.
    ctx.__dict__.pop("_ts_index", None)
    ctx.__dict__.pop("_py_index", None)
    trees = ctx.file_cache.trees
    for key in [key for key in trees if key[1] == "typescript"]:
        del trees[key]
    let_go_of_typescript()


def _take_over(graph: KnowledgeGraph, roots: Sequence[tuple[str, Path]]) -> FileCache | None:
    entry = _BUILD_FILES.pop(id(graph), None)
    if entry is None or entry[0] != _roots_key(roots):
        return None
    return entry[1]


def _roots_key(roots: Sequence[tuple[str, Path]]) -> tuple:
    return tuple(sorted((m, str(Path(r).resolve())) for m, r in roots))


def repo_sections(repo_path: Path | None) -> Mapping[str, Mapping[str, Any]]:
    """The ``.code-intel.toml`` sections of a repository (empty when absent or unreadable)."""
    if repo_path is None:
        return {}
    from code_intel.repo_config import CONFIG_FILENAME, ConfigError, find_config, load_repo_config

    repo_files.is_file(repo_path, repo_path / CONFIG_FILENAME)  # noted: it decides which routes there are
    if find_config(repo_path) is None:
        return {}
    try:
        return load_repo_config(repo_path).sections
    except ConfigError as exc:
        logger.warning("framework stage: %s (using defaults)", exc)
        return {}


_Said = tuple[dict[str, Any], float]  # what a link from a route to its handler says, and how sure it is


def endpoint_id(hit: EndpointHit) -> str:
    return f"endpoint:{hit.method}:{hit.path}"


def endpoint_node(hit: EndpointHit) -> Node:
    return Node(
        id=endpoint_id(hit),
        name=f"{hit.method} {hit.path}",
        kind=NodeKind.ENDPOINT,
        file_path=hit.file_path,
        start_line=hit.line,
        end_line=hit.line,
        metadata={
            "http_method": hit.method.lower() if hit.method.isalpha() and hit.method not in ("ANY", "WS") else hit.method,
            "route_path": hit.path,
            "framework": hit.framework,
            **dict(hit.metadata),
        },
    )


@repo_files.route_stage
def detect_framework_endpoints(
    graph: KnowledgeGraph,
    roots: Sequence[tuple[str, Path]],
    *,
    sections: Mapping[str, Mapping[str, Any]] | None = None,
    plugins: list[FrameworkPlugin] | None = None,
    previous: PreviousNotes | None = None,
) -> int:
    """Make the graph's framework Endpoint nodes and their ROUTES_TO edges the routes every plug-in finds in every
    file; returns the number of routes found.

    Every file counts, in an incremental build too: a route's path can come from another file (a router mounted
    with a prefix), so a change to that file alone moves routes declared elsewhere. What a Python file itself says is
    noted with it (``pynotes.py``), so only the changed ones are read. Routes found again keep their nodes, and with
    them the edges other stages drew to them.
    """
    if sections is None:
        sections = repo_sections(roots[0][1] if roots else None)
    plugins = plugins if plugins is not None else load_frameworks(sections)
    t_start = time.perf_counter()
    ctx = FrameworkCtx(graph, roots, config=sections, previous=previous)
    _hand_over(graph, roots, ctx.file_cache)
    hits: list[EndpointHit] = []
    path_texts: dict[str, set[tuple[int, str]]] = defaultdict(set)
    for plugin in plugins:
        t0 = time.perf_counter()
        try:
            hits.extend(plugin.endpoints(ctx))
            for path, texts in plugin.path_texts(ctx).items():
                path_texts[path].update(texts)
        except Exception as exc:  # one plug-in never breaks a build
            logger.warning("framework plug-in %s failed on endpoints: %s", plugin.id, exc, exc_info=True)
        _LAST_TIMINGS[f"endpoints:{plugin.id}"] = time.perf_counter() - t0
    hits.sort(key=lambda h: (h.file_path, h.line, h.method, h.path, h.handler_id or ""))
    _place_routes(graph, hits)
    _note_path_texts(graph, path_texts)
    t0 = time.perf_counter()
    linked = link_test_clients(graph, ctx)  # tests that request a route reach its handler
    linked += link_flask_references(graph, ctx, hits)
    linked += link_wrapped_calls(graph, ctx)  # and those that call it past its decorators
    linked += link_click_parameters(graph, ctx)
    ctx.keep_notes()
    _end_stage(ctx)
    _LAST_TIMINGS["test_links"] = time.perf_counter() - t0
    _LAST_TIMINGS["endpoints"] = time.perf_counter() - t_start
    logger.info("Framework endpoints: %d routes from %d plug-ins, %d framework call links, in %.3fs", len(hits),
                len(plugins), linked, _LAST_TIMINGS["endpoints"])
    return len(hits)


@repo_files.route_stage
def finds_routes_in(languages: Set[str], repo_path: Path) -> bool:
    """Whether a plug-in looks for routes in files of one of these languages."""
    plugins = load_frameworks(repo_sections(repo_path))
    return any(not languages.isdisjoint(getattr(plugin, "route_languages", plugin.languages)) for plugin in plugins)


def _note_path_texts(graph: KnowledgeGraph, path_texts: Mapping[str, set[tuple[int, str]]]) -> None:
    """Each file says where it writes the path of a route: who looks for the lines that ask for one leaves that out."""
    for node in graph.iter_nodes():
        if node.kind == NodeKind.FILE and (path_texts.get(node.file_path) or PATH_TEXTS in (node.metadata or {})):
            kept = {key: value for key, value in (node.metadata or {}).items() if key != PATH_TEXTS}
            texts = [[line, text] for line, text in sorted(path_texts.get(node.file_path, ()))]
            node.metadata = kept | ({PATH_TEXTS: texts} if texts else {})


def _place_routes(graph: KnowledgeGraph, hits: Sequence[EndpointHit]) -> None:
    """Make the framework endpoints and their ROUTES_TO edges exactly *hits* (sorted): a full build starts with none,
    an incremental one with those it stored. A route still there keeps its node and edges; a node another stage made
    under a route's id is left as it is."""
    ours = {n.id for n in graph.iter_nodes() if n.kind == NodeKind.ENDPOINT and (n.metadata or {}).get("framework")}
    nodes, routes = _routes_of(graph, hits)
    gone = ours - nodes.keys()
    graph.remove_nodes(gone)
    graph.remove_edges_for_sources(gone)
    graph.remove_edges_for_targets(gone)
    holding = _keep_holding_routes(graph, ours, nodes, routes)
    for nid, node in nodes.items():
        if nid in ours or graph.get_node(nid) is None:
            graph.add_node(node)
    for (nid, handler), (metadata, sure) in routes.items():
        if (nid, handler) not in holding:
            graph.add_edge(Edge(source_id=nid, target_id=handler, type=EdgeType.ROUTES_TO, confidence=sure, metadata=metadata))


def _routes_of(
    graph: KnowledgeGraph, hits: Sequence[EndpointHit]
) -> tuple[dict[str, Node], dict[tuple[str, str], _Said]]:
    """The endpoint node of each route (its first declaration's), and (endpoint, handler) -> what its link says, the framework and what
    serves it where tests alone load that, with how sure it is, for each handler the graph has, in declaration order."""
    nodes: dict[str, Node] = {}
    routes: dict[tuple[str, str], _Said] = {}
    tests: dict[tuple[str, str | None], set[str]] = defaultdict(set)  # of the endpoint alone, and with each handler
    for hit in hits:
        for one in ((endpoint_id(hit), None), (endpoint_id(hit), hit.handler_id)):
            tests[one].update(hit.tests or ("",))  # the application comes before all tests
    def noted(nid: str, handler: str | None) -> dict[str, Any]:
        return {} if "" in tests[nid, handler] else {LOADED_BY_TESTS: sorted(tests[nid, handler])}

    for hit in sorted(hits, key=lambda hit: (bool(hit.tests), bool(hit.metadata.get("prefix_dynamic")))):
        node = endpoint_node(hit)
        node.metadata = {**(node.metadata or {}), **noted(node.id, None)}
        node = nodes.setdefault(node.id, node)
        if hit.handler_id is not None and graph.get_node(hit.handler_id) is not None:
            said = {"framework": hit.framework, **noted(node.id, hit.handler_id)}
            routes.setdefault((node.id, hit.handler_id), (said, 1.0 if hit.sure else MAY_RUN))
    return nodes, routes


def _keep_holding_routes(
    graph: KnowledgeGraph, ours: set[str], nodes: Mapping[str, Node], routes: Mapping[tuple[str, str], _Said]
) -> set[tuple[str, str]]:
    """Remove the stored ROUTES_TO edges of framework endpoints that no route draws any more; returns the
    (endpoint, handler) pairs whose stored edge still holds."""
    stored = [e for e in graph.get_edges(EdgeType.ROUTES_TO) if e.source_id in nodes]
    holding = {(e.source_id, e.target_id) for e in stored if routes.get((e.source_id, e.target_id)) == (e.metadata or {}, e.confidence)}
    graph.remove_edges([e for e in stored if e.source_id in ours and (e.source_id, e.target_id) not in holding])
    return holding


def framework_decorator_rules(repo_path: Path | None = None, sections=None, plugins=None):
    """(reason prefix, compiled pattern) for every plug-in, in registry order (the dead-code decorator classifier)."""
    if plugins is None:
        plugins = load_frameworks(sections if sections is not None else repo_sections(repo_path))
    out = []
    for plugin in plugins:
        out.extend(plugin.decorator_rules())
    return out


def framework_alive_roots(
    graph: KnowledgeGraph,
    repo_path: Path,
    roots: Sequence[tuple[str, Path]] | None = None,
    *,
    sections=None,
    plugins: list[FrameworkPlugin] | None = None,
) -> dict[str, str]:
    """Symbol id -> reason, from every plug-in that applies, plus the handlers of framework-detected endpoints."""
    if sections is None:
        sections = repo_sections(repo_path)
    plugins = plugins if plugins is not None else load_frameworks(sections)
    t_start = time.perf_counter()
    roots = roots or [("", repo_path)]
    ctx = FrameworkCtx(graph, roots, config=sections, file_cache=_take_over(graph, roots))
    out: dict[str, str] = {}
    # Handlers of endpoints a framework plug-in found (legacy endpoints keep their own rules)
    framework_eps = {
        n.id: n.name for n in graph.iter_nodes()
        if n.kind == NodeKind.ENDPOINT and (n.metadata or {}).get("framework")
    }
    if framework_eps:
        for edge in graph.iter_edges():
            if edge.type == EdgeType.ROUTES_TO and edge.source_id in framework_eps:
                out.setdefault(edge.target_id, f"alive_framework: route {framework_eps[edge.source_id]}")
    for plugin in plugins:
        t0 = time.perf_counter()
        try:
            if plugin.applies(ctx):
                for nid, reason in plugin.alive(ctx).items():
                    out.setdefault(nid, reason)
        except Exception as exc:
            logger.warning("framework plug-in %s failed on alive roots: %s", plugin.id, exc, exc_info=True)
        _LAST_TIMINGS[f"alive:{plugin.id}"] = time.perf_counter() - t0
    _end_stage(ctx)
    _LAST_TIMINGS["alive"] = time.perf_counter() - t_start
    logger.info("Framework alive roots: %d in %.3fs (%s)", len(out), _LAST_TIMINGS["alive"],
                ", ".join(f"{k.split(':', 1)[1]} {v:.3f}" for k, v in _LAST_TIMINGS.items() if k.startswith("alive:")))
    return out


def last_timings() -> dict[str, float]:
    """Seconds per plug-in phase in the last stage run (for ``build --profile`` style reports and the bench)."""
    return dict(_LAST_TIMINGS)
