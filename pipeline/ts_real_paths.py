"""A repository's own TS/JS, at its real paths.

The walker uses the mount of a separate frontend. Join the skeleton once, then parse, resolve and trace through
the same writable view as an update. A real frontend/ folder can contain files of other languages.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING

from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph
from pipeline.build import LanguageBuild, RepoPlan, apply_post_calls, build_languages, language_phases, select_plugins
from pipeline.symbol_table import SymbolTable
from pipeline.ts_file_walker import SourceFiles, reads_its_own, source_files
from pipeline.ts_files import OwnTypeScript, belongs
from pipeline.workspace_graph import FRONTEND, RepoGraph, WorkspaceGraph, _Move

if TYPE_CHECKING:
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
    """Put the TS walk at its real paths before parsing. Apply overlays once, to the whole graph."""
    ts = [plan for plan in plans if plan.ctx.side == "fe"]
    rest = language_phases([plan for plan in plans if plan.ctx.side != "fe"])
    if not ts:
        rest.graph = apply_post_calls(rest.graph, rest.symtab, plans)
        return rest

    def joined(walk: KnowledgeGraph) -> OwnTypeScript:
        rest.graph = skeleton_at_real_paths(rest.graph, walk)
        return ts_alone(rest.graph)

    built = language_phases(ts, after_walk=joined)
    graph = rest.graph
    graph._unanswered |= built.graph.unanswered
    graph.kept.update(built.graph.kept)
    rest.symtab.merge(built.symtab)
    return LanguageBuild(apply_post_calls(graph, rest.symtab, _as_joined(plans)), rest.symtab, rest.ran + built.ran)


def _as_joined(plans: list[RepoPlan]) -> list[RepoPlan]:
    """The plans as the joined graph holds their files: the TS/JS plan's at the repository's real paths, not under
    ``frontend/``. Precise mode places an index by its repository's mount, so with ``frontend/`` an index of one
    package (``packages/core``) would be looked for under ``frontend/packages/core/`` and match nothing."""
    return [replace(plan, ctx=replace(plan.ctx, mount="")) if plan.ctx.side == "fe" else plan for plan in plans]


def skeleton_at_real_paths(root_walk: KnowledgeGraph, ts_walk: KnowledgeGraph) -> KnowledgeGraph:
    """``root_walk`` (the repository's full walk) joined with its TS/JS walk at real paths: the File/Folder skeleton
    of a build of the repository's own TS/JS, for an incremental build to sync against."""
    rest, ts = root_walk, ts_walk
    joined = WorkspaceGraph(stamp_repo=False)
    joined.add(RepoGraph("", "", rest, SymbolTable()))
    joined.add(RepoGraph("", "", ts, SymbolTable(), ts_under_frontend=True))
    # Only TS paths move. A Python receiver can depend on declarations it
    # never imports. Dropping these reads here would leave a stale call target
    # on the next edit just because an unrelated JS file exists in the tree.
    joined.graph._import_sources = rest._import_sources.copy()
    joined.graph._type_sources = rest._type_sources.copy()
    joined.graph._import_digests = rest._import_digests.copy()
    joined.graph._checked = {**rest.checked()}
    joined.graph._unanswered = rest.unanswered | ts.unanswered
    joined.graph.kept = {**rest.kept, **ts.kept}
    return joined.graph


def ts_file_paths(graph: KnowledgeGraph) -> set[str]:
    """The paths frontend_files would see in ts_alone, without moving the symbols and links."""
    mount = FRONTEND + "/"
    move = _Move(mount, fold_frontend=False)
    return {
        path
        for node in graph.iter_nodes()
        if node.kind == NodeKind.FILE and belongs(node) and (path := move.path(node.file_path)).startswith(mount)
    }


def ts_alone(graph: KnowledgeGraph) -> OwnTypeScript:
    """A view for the TS stages. No rows move in either direction."""
    return OwnTypeScript(graph)
