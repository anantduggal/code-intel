"""A repository's own TS/JS, at its real paths.

The TS stages (walk, parse, imports, calls and the requests they send) read TS/JS under ``frontend/``: the layout of
the deprecated ``build --frontend``. So a repository's TS/JS is built there, alone, then moved to its real paths and
joined to the repository's other languages. Built alone, every ``frontend/`` path in it is a TS/JS path, so a real
top-level ``frontend/`` folder of the repository never mixes with it.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, replace
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING

from code_intel.constants import NodeKind
from code_intel.dispatch import DISPATCHES
from code_intel.graph import KnowledgeGraph
from pipeline.api_client_mapper import ASKED_ANEW, OF_REQUESTS, put_notes
from pipeline.build import LanguageBuild, RepoPlan, apply_post_calls, build_languages, language_phases, select_plugins
from pipeline.languages.ts_public_api import take_over_marks
from pipeline.languages.ts_sends import take_over_notes
from pipeline.symbol_table import SymbolTable
from pipeline.ts_file_walker import SourceFiles, is_ts, reads_its_own, source_files
from pipeline.workspace_graph import FRONTEND, RepoGraph, WorkspaceGraph, _Move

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
        return self.typescript is not None and reads_its_own(self.repo, self.scan)

    @cached_property
    def sources(self) -> SourceFiles:
        """The TS/JS files the walk reads and the ones it leaves out, among those the repository's patterns keep."""
        return source_files(self.frontend or self.repo, self._tracked)

    @cached_property
    def _tracked(self) -> list[str]:
        keep = self.scan.source_predicate("be" if self.frontend is None else "fe", lambda _path: True)
        return [f for f in self.scan.scanner.files(self.frontend or self.repo) if keep(f)]

    @property
    def root(self) -> Path | None:
        """The tree the TS stages read; None: no TS/JS."""
        return self.frontend or (self.repo if self.real_paths else None)

    def build_languages(self, plans: list[RepoPlan]) -> LanguageBuild:
        """The language phases of ``plans``, with the TS/JS where this source puts it."""
        return build_languages_at_real_paths(plans) if self.real_paths else build_languages(plans)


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


def skeleton_at_real_paths(root_walk: KnowledgeGraph, ts_walk: KnowledgeGraph) -> KnowledgeGraph:
    """``root_walk`` (the repository's full walk) joined with its TS/JS walk at real paths: the File/Folder skeleton
    of a build of the repository's own TS/JS, for an incremental build to sync against."""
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
    joined.graph._checked = {**rest.checked()}
    joined.graph._unanswered = rest.unanswered | ts.unanswered
    joined.graph.kept = {**rest.kept, **ts.kept}
    return joined.graph, joined.symtab


def ts_file_paths(graph: KnowledgeGraph) -> set[str]:
    """The paths frontend_files would see in ts_alone, without moving the symbols and links."""
    mount = FRONTEND + "/"
    move = _Move(mount, fold_frontend=False)
    return {
        path
        for node in graph.iter_nodes()
        if node.kind == NodeKind.FILE and _in_ts(node) and (path := move.path(node.file_path)).startswith(mount)
    }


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


def put_ts_back(
    graph: KnowledgeGraph,
    symbols: SymbolTable,
    ts: KnowledgeGraph,
    ts_symbols: SymbolTable,
    files: set[str],
    asked_again: Collection[str] = (),
) -> None:
    """Take the files that an update did again, and all links of the TS/JS, from ``ts`` (``ts_alone``) into ``graph``. Every
    other file keeps the nodes it has, which ``symbols`` holds too, but for the requests of those *asked_again*."""
    moved = WorkspaceGraph(stamp_repo=False)
    moved.add(RepoGraph("", "", ts, ts_symbols, ts_under_frontend=True))
    before = _ts_nodes(graph)
    graph.remove_edges_for_sources({node.id for node in before})
    requests = [node for node in graph.iter_nodes() if node.kind == NodeKind.API_CALL]  # the call tracer found them, too
    of_requests = {*files, *asked_again}
    gone = {node.id for node in before if node.file_path in files} | {node.id for node in requests if node.file_path in of_requests}
    graph.remove_nodes(gone)
    for node in moved.graph.iter_nodes():
        if node.file_path in (of_requests if node.kind == NodeKind.API_CALL else files):
            graph.add_node(node)
    for edge in moved.graph.iter_edges():
        graph.add_edge(edge)
    take_over_marks(graph, moved.graph)
    keys = (*ASKED_ANEW, *OF_REQUESTS)
    for node in moved.graph.iter_nodes():
        own = graph.get_node(node.id) if node.kind == NodeKind.FILE and node.file_path not in files else None
        if own is not None and any((own.metadata or {}).get(key) != (node.metadata or {}).get(key) for key in keys):
            put_notes(own, {key: (node.metadata or {}).get(key) for key in keys})
    for node in moved.graph.iter_nodes():  # whether another method takes a method's place is said by any file
        own = graph.get_node(node.id) if node.kind == NodeKind.METHOD else None
        if own is not None and (own.metadata or {}).get(DISPATCHES) != (mark := (node.metadata or {}).get(DISPATCHES)):
            own.metadata = {k: v for k, v in (own.metadata or {}).items() if k != DISPATCHES} | ({DISPATCHES: mark} if mark else {})
    take_over_notes(graph, moved.graph)
    symbols.merge(moved.symtab)


def _ts_nodes(graph: KnowledgeGraph) -> list[Node]:
    return [n for n in graph.iter_nodes() if n.kind != NodeKind.FOLDER and _in_ts(n)]


def _in_ts(node: Node) -> bool:
    """The files and symbols of the TS/JS. An endpoint and a request in it have an id of their own."""
    return is_ts(node) and node.id.startswith(f"{node.file_path}:")
