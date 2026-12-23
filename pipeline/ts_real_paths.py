"""A repository's own TS/JS, at its real paths.

The TS stages (walk, parse, imports, calls) and the API-client mapper read TS/JS under ``frontend/``: the layout of
the deprecated ``build --frontend``. So a repository's TS/JS is built there, alone, then moved to its real paths and
joined to the repository's other languages. Built alone, every ``frontend/`` path in it is a TS/JS path, so a real
top-level ``frontend/`` folder of the repository never mixes with it.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING

from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph
from pipeline.build import LanguageBuild, RepoPlan, apply_post_calls, build_languages, language_phases, select_plugins
from pipeline.symbol_table import SymbolTable
from pipeline.ts_file_walker import SourceFiles, is_ts_path, source_files
from pipeline.workspace_graph import FRONTEND, RepoGraph, WorkspaceGraph

if TYPE_CHECKING:
    from code_intel.models import Node
    from pipeline.languages import LanguagePlugin
    from pipeline.scan import ScanContext


@dataclass(frozen=True)
class TsSource:
    """Where a one-repository build reads TS/JS, and where its graph puts it.

    Whether the repository tracks TS/JS is found on first use (``real_paths``: one ``git ls-files``, which the full
    build's walk reuses), so an incremental build with nothing to do, which needs no answer, never pays for it."""

    repo: Path
    frontend: Path | None  # the deprecated --frontend tree, whose TS/JS stays under frontend/ in the graph
    typescript: LanguagePlugin | None  # the plug-in; None when disabled or not installed
    scan: ScanContext

    @cached_property
    def real_paths(self) -> bool:
        """True when the build reads the repository's own TS/JS, at its real paths: no ``--frontend``, and the walk
        keeps a tracked file of it. A Python repository whose only JS is a committed bundle builds as before."""
        if self.frontend is not None:
            return False
        return bool(self.typescript is not None and self.sources.kept)

    @cached_property
    def sources(self) -> SourceFiles:
        """The TS/JS files the walk reads and the ones it leaves out, among those the repository's patterns keep."""
        root = self.frontend or self.repo
        keep = self.scan.source_predicate("be" if self.frontend is None else "fe", lambda _path: True)
        return source_files(root, [f for f in self.scan.scanner.files(root) if keep(f)])

    @property
    def root(self) -> Path | None:
        """The tree the TS stages read; None: no TS/JS."""
        return self.frontend or (self.repo if self.real_paths else None)

    def build_languages(self, plans: list[RepoPlan]) -> LanguageBuild:
        """The language phases of ``plans``, with the TS/JS where this source puts it."""
        return build_languages_at_real_paths(plans) if self.real_paths else build_languages(plans)

    def map_api_clients(self, graph: KnowledgeGraph) -> KnowledgeGraph:
        """``graph`` with the API calls of this TS/JS, linked to its routes, where this source puts TS/JS."""
        from pipeline.api_client_mapper import map_api_clients

        assert self.root is not None, "no TS/JS to map"
        if not self.real_paths:
            return map_api_clients(graph, self.root)
        map_api_clients_at_real_paths(graph, self.root)
        return graph


def ts_source(
    repo: Path, frontend: Path | None, plugins: list[LanguagePlugin], disabled: set[str], scan: ScanContext
) -> tuple[TsSource, ScanContext]:
    """Where a build of ``repo`` reads TS/JS, and the scan to read it with: ``frontend`` (the deprecated ``--frontend``
    tree) when given, else the repository's own TS/JS, which follows the repository's patterns. The one way every
    build of one repository chooses (``code-intel build``, review's snapshots)."""
    typescript = next(iter(select_plugins(plugins, ["typescript"], disabled)), None)
    # Without --frontend, any TS/JS is the repository's own. A repository with none never reads the fe side
    scan = scan if frontend else scan.ts_of_root()
    return TsSource(repo, frontend, typescript, scan), scan


def build_languages_at_real_paths(plans: list[RepoPlan]) -> LanguageBuild:
    """``build_languages`` for one repository whose TS/JS plan (side ``fe``) is mounted at ``frontend/``
    (``legacy_plans`` over the repository itself, ``repo_plans``), with that TS/JS built alone and then joined to
    the other languages at its real paths. The ``POST_CALLS`` overlays (precise mode) run once, on the join."""
    ts = [plan for plan in plans if plan.ctx.side == "fe"]
    rest = language_phases([plan for plan in plans if plan.ctx.side != "fe"])
    if not ts:
        rest.graph = apply_post_calls(rest.graph, rest.symtab, plans)
        return rest
    built = language_phases(ts)
    graph, ts_symbols = _join(rest.graph, built.graph, built.symtab)
    rest.symtab.merge(ts_symbols)  # the other languages' table stays as built, bare-name entries included
    return LanguageBuild(apply_post_calls(graph, rest.symtab, _as_joined(plans)), rest.symtab, rest.ran + built.ran)


def _as_joined(plans: list[RepoPlan]) -> list[RepoPlan]:
    """The plans as the joined graph holds their files: the TS/JS plan's at the repository's real paths, not under
    ``frontend/``. Precise mode places an index by its repository's mount, so with ``frontend/`` an index of one
    package (``packages/core``) would be looked for under ``frontend/packages/core/`` and match nothing."""
    return [replace(plan, ctx=replace(plan.ctx, mount="")) if plan.ctx.side == "fe" else plan for plan in plans]


def skeleton_at_real_paths(root_walk: KnowledgeGraph, repo: Path, scan: ScanContext) -> KnowledgeGraph:
    """``root_walk`` (the repository's full walk) joined with its TS/JS walk at real paths: the File/Folder skeleton
    of a build of the repository's own TS/JS, for an incremental build to sync against."""
    from pipeline.ts_file_walker import walk_ts_repo

    ts_walk = walk_ts_repo(repo, **scan.walk_kwargs("fe", repo))
    return _join(root_walk, ts_walk, SymbolTable())[0]


def _join(rest: KnowledgeGraph, ts: KnowledgeGraph, ts_symtab: SymbolTable) -> tuple[KnowledgeGraph, SymbolTable]:
    """One repository's two halves as one graph: ``ts`` (built under ``frontend/``) moved to its real paths. Only
    folders meet (both walks make ``src/``): one node, one CONTAINS edge per child. Nothing is stamped."""
    joined = WorkspaceGraph(stamp_repo=False)
    joined.add(RepoGraph("", "", rest, SymbolTable()))
    joined.add(RepoGraph("", "", ts, ts_symtab, ts_under_frontend=True))
    # Only TS paths move. A Python receiver can depend on declarations it
    # never imports. Dropping these reads here would leave a stale call target
    # on the next edit just because an unrelated JS file exists in the tree.
    joined.graph._import_sources = rest._import_sources.copy()
    joined.graph._type_sources = rest._type_sources.copy()
    joined.graph._import_digests = rest._import_digests.copy()
    joined.graph._sources_kept = rest.sources_kept
    return joined.graph, joined.symtab


def ts_alone(graph: KnowledgeGraph) -> KnowledgeGraph:
    """The repository's own TS/JS in ``graph`` as the TS stages build it: alone, under ``frontend/``. For an update, which
    gives it back with ``put_ts_back``. A link to something else (an endpoint) keeps the id it has."""
    part = KnowledgeGraph()
    for node in _ts_nodes(graph):
        part.add_node(node)
    for edge in graph.iter_edges():
        if part.get_node(edge.source_id) is not None:
            part.add_edge(edge)
    alone = WorkspaceGraph(stamp_repo=False)
    alone.add(RepoGraph("", FRONTEND + "/", part, SymbolTable()))
    return alone.graph


def put_ts_back(graph: KnowledgeGraph, symbols: SymbolTable, ts: KnowledgeGraph, ts_symbols: SymbolTable, files: set[str]) -> None:
    """Take the files that an update did again, and all links of the TS/JS, from ``ts`` (``ts_alone``) into ``graph``. Every
    other file keeps the nodes it has, which ``symbols`` holds too."""
    moved = WorkspaceGraph(stamp_repo=False)
    moved.add(RepoGraph("", "", ts, ts_symbols, ts_under_frontend=True))
    before = _ts_nodes(graph)
    graph.remove_edges_for_sources({node.id for node in before})
    graph.remove_nodes({node.id for node in before if node.file_path in files})
    for node in moved.graph.iter_nodes():
        if node.file_path in files:
            graph.add_node(node)
    for edge in moved.graph.iter_edges():
        graph.add_edge(edge)
    symbols.merge(moved.symtab)


def _ts_nodes(graph: KnowledgeGraph) -> list[Node]:
    """The files and symbols of the TS/JS. What a later stage found in it (an endpoint, an API call) has an id of its own."""
    return [n for n in graph.iter_nodes() if n.kind != NodeKind.FOLDER and is_ts_path(n.file_path) and n.id.startswith(f"{n.file_path}:")]


def map_api_clients_at_real_paths(graph: KnowledgeGraph, root: Path, endpoints: Iterable[Node] | None = None) -> None:
    """Add the API calls of the TS/JS under ``root``, at their real paths, linked to the routes in ``endpoints``
    (default: ``graph``'s own).

    map_api_clients reads only Endpoint nodes and adds APICall nodes (file paths under ``frontend/``) and their
    CALLS_ENDPOINT edges, so it runs on a graph of the endpoints, and only what it adds joins ``graph``. An APICall
    id already holds the path inside the repository, and an endpoint id none, so ids and edges join as they are."""
    from pipeline.api_client_mapper import map_api_clients

    routes = KnowledgeGraph()
    for node in graph.iter_nodes() if endpoints is None else endpoints:
        if node.kind == NodeKind.ENDPOINT:
            routes.add_node(node)
    map_api_clients(routes, root)
    for node in routes.iter_nodes():
        if node.kind == NodeKind.API_CALL:
            graph.add_node(replace(node, file_path=node.file_path.removeprefix(FRONTEND + "/")))
    for edge in routes.iter_edges():
        graph.add_edge(edge)
