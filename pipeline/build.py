"""The language part of a full build: repositories × language plug-ins, phase by phase.

    skeleton   the root repository is walked in full (every tracked file and folder); a repository mounted
               the legacy way (``--frontend``) gets its skeleton from its plug-ins' ``walk``
    parse      every (repository, plug-in), in order
    imports    every (repository, plug-in), in order
    calls      every (repository, plug-in), in order

Language-independent stages (entry points, API clients, heritage, types, communities, processes,
dead code, coupling) run afterwards: in ``code_intel.cli.build`` for one repository (``legacy_plans``), in
``code_intel.workspace_build`` for several ``[[repos]]`` (``repo_plans``).
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from code_intel.graph import KnowledgeGraph
from code_intel.profiling import stage
from pipeline import checker
from pipeline.languages import PHASES, UPDATED_BY_FILE, LanguagePlugin, RepoCtx, all_extensions
from pipeline.languages.of_file import language_of
from pipeline.repo_files import noting_for
from pipeline.symbol_table import SymbolTable

if TYPE_CHECKING:
    from code_intel.workspace import RepoMount
    from pipeline.scan import ScanContext


@dataclass
class RepoPlan:
    ctx: RepoCtx
    plugins: list[LanguagePlugin]
    full_walk: bool  # walk every tracked file (root repository) or only the plug-ins' own skeletons

    @property
    def walk_extensions(self) -> frozenset[str]:
        """The same config and enabled language files belong in fresh and refreshed root walks."""
        from pipeline.file_walker import DEFAULT_EXTENSIONS

        return DEFAULT_EXTENSIONS | all_extensions(self.plugins)


@dataclass
class LanguageBuild:
    graph: KnowledgeGraph
    symtab: SymbolTable
    ran: list[tuple[str, str, str]] = field(default_factory=list)  # (repo, plugin, phase)


#: Overlays that refine the language phases' graph after the calls phase and before any whole-graph analysis
#: (communities, dead code, processes), so those see the refined edges: ``(graph, symtab, plans) -> graph``. Empty by
#: default, so a build is unchanged unless a command sets one for its run. Precise mode (``code-intel build --scip``,
#: code_intel/scip) is the first.
POST_CALLS: ContextVar[tuple[Callable[[KnowledgeGraph, SymbolTable, list[RepoPlan]], KnowledgeGraph], ...]] = ContextVar(
    "post_calls", default=()
)


def select_plugins(
    plugins: list[LanguagePlugin],
    wanted: tuple[str, ...] | list[str],
    disabled: set[str],
    log: Callable[[str], None] = lambda _m: None,
) -> list[LanguagePlugin]:
    """The plug-ins for one repository: those named in ``wanted`` (registry order), minus disabled/unavailable ones."""
    by_id = {p.id: p for p in plugins}
    unknown = [w for w in wanted if w not in by_id]
    if unknown:
        raise ValueError(f"unknown language(s) {', '.join(unknown)}; known: {', '.join(by_id)}")
    out = []
    for p in plugins:
        if p.id not in wanted or p.id in disabled:
            continue
        if not p.available():
            log(f"Language {p.id} skipped: its grammar is not installed")
            continue
        out.append(p)
    return out


def merge_walk(graph: KnowledgeGraph, part: KnowledgeGraph) -> None:
    """Add a plan's files and folder links in build order. Two plans can share a folder."""
    for node in part.iter_nodes():
        graph.add_node(node)
    for edge in part.iter_edges():
        graph.add_edge(edge)


def build_languages(plans: list[RepoPlan], *, walk_root: Callable[[RepoPlan], KnowledgeGraph] | None = None) -> LanguageBuild:
    """Run the skeleton and the language phases for every repository plan, in order, then the ``POST_CALLS``
    overlays."""
    result = language_phases(plans, walk_root=walk_root)
    result.graph = apply_post_calls(result.graph, result.symtab, plans)
    return result


def apply_post_calls(graph: KnowledgeGraph, symtab: SymbolTable, plans: list[RepoPlan]) -> KnowledgeGraph:
    """The ``POST_CALLS`` overlays, once, over the language phases' whole graph."""
    for overlay in POST_CALLS.get():
        stage("overlay")
        graph = overlay(graph, symtab, plans)
    return graph


def language_phases(
    plans: list[RepoPlan],
    *,
    walk_root: Callable[[RepoPlan], KnowledgeGraph] | None = None,
    after_walk: Callable[[KnowledgeGraph], KnowledgeGraph] | None = None,
) -> LanguageBuild:
    """The skeleton and the language phases for every repository plan, in order, without the overlays (a build that
    joins graphs applies them once, to the join)."""
    from pipeline.file_walker import walk_repo

    def _walk_root(plan: RepoPlan) -> KnowledgeGraph:
        ctx = plan.ctx
        ctx.log("Walking repository...")
        walked = walk_repo(ctx.root, extensions=plan.walk_extensions, language=language_of(ctx.root, plan.plugins), **ctx.walk_kwargs())
        ctx.log(f"Found {walked.node_count} files/folders")
        return walked

    walk_root = walk_root or _walk_root
    graph = KnowledgeGraph()
    symtab = SymbolTable()
    result = LanguageBuild(graph, symtab)
    stage("walk")
    for plan in plans:
        if plan.full_walk:
            merge_walk(graph, walk_root(plan))
        else:
            for plugin in plan.plugins:
                part = plugin.walk(plan.ctx)
                if part is not None:
                    merge_walk(graph, part)
    if after_walk is not None:
        graph = after_walk(graph)
    for phase in PHASES:
        stage(phase)
        for plan in plans:
            for plugin in plan.plugins:
                if phase == "trace_calls" and checker.wanted():
                    stage("checker")
                    plan.ctx.answers = plugin.ask_checker(graph, plan.ctx)
                    checker.note_answer(graph, plugin.id, plan.ctx.answers)
                    stage(phase)
                with contextlib.nullcontext() if plugin.id in UPDATED_BY_FILE else noting_for(plugin.id):
                    graph = getattr(plugin, phase)(graph, symtab, plan.ctx)
                plan.ctx.answers = None  # one language's own, and large
                result.ran.append((plan.ctx.name, plugin.id, phase))
    result.graph = graph
    return result


def legacy_plans(
    repo_path: Path,
    frontend_root: Path | None,
    plugins: list[LanguagePlugin],
    *,
    disabled: set[str],
    scan=None,
    log: Callable[[str], None] = lambda _m: None,
    root_languages: list[str] | tuple[str, ...] | None = None,
    said: Mapping[str, checker.Answers] | None = None,
) -> list[RepoPlan]:
    """One repository's plans: the root repository, plus a TS/JS plan over ``frontend_root`` under ``frontend/``,
    the layout the TS stages read. ``frontend_root`` is the deprecated ``--frontend`` repository, or the root itself
    when it builds its own TS/JS (``pipeline.ts_real_paths`` then moves that TS/JS to its real paths).

    The root plan gets ``root_languages``; None or ["auto"] means every plug-in except typescript. ``said``: what a type checker has
    said of the root repository already, by language (:class:`code_intel.freshness.refresh.Fallback`).
    """
    root_ctx = RepoCtx(name="root", root=repo_path, mount="", side="be", scan=scan, workspace_root=repo_path, log=log, said=said or {})
    if not root_languages or list(root_languages) == ["auto"]:
        root_languages = [p.id for p in plugins if p.id != "typescript"]
    plans = [RepoPlan(root_ctx, select_plugins(plugins, list(root_languages), disabled, log), full_walk=True)]
    if frontend_root is not None and frontend_root.exists():
        fe_plugins = select_plugins(plugins, ["typescript"], disabled, log)
        if fe_plugins:
            fe_ctx = RepoCtx(
                name="frontend", root=frontend_root, mount="frontend/", side="fe", scan=scan, workspace_root=repo_path, log=log
            )
            plans.append(RepoPlan(fe_ctx, fe_plugins, full_walk=False))
    return plans


def repo_plans(
    repo: RepoMount,
    plugins: list[LanguagePlugin],
    *,
    disabled: set[str],
    scan: ScanContext,
    log: Callable[[str], None],
) -> list[RepoPlan]:
    """One ``[[repos]]`` entry, laid out as ``build --repo X --frontend X`` lays out one repository: its languages
    at the root, and TS/JS (when wanted) over the same folder under ``frontend/``. ``["auto"]`` means every plug-in."""
    wanted = [p.id for p in plugins] if list(repo.spec.languages) in ([], ["auto"]) else list(repo.spec.languages)
    root = RepoCtx(name=repo.name, root=repo.root, mount="", side="be", scan=scan, log=log)
    plans = [RepoPlan(root, select_plugins(plugins, [w for w in wanted if w != "typescript"], disabled, log), full_walk=True)]
    ts = select_plugins(plugins, ["typescript"], disabled, log) if "typescript" in wanted else []
    if ts:
        frontend = RepoCtx(name=repo.name, root=repo.root, mount="frontend/", side="fe", scan=scan, log=log)
        plans.append(RepoPlan(frontend, ts, full_walk=False))
    return plans
