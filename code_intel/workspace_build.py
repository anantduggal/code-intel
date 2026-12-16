"""``code-intel build`` when ``.code-intel.toml`` lists several ``[[repos]]``.

Each repository is built on its own through the single build's stages: languages, entry points, API clients (TS/JS),
heritage, types, dead code and coupling. Between entry points and API clients each one waits for the others, so an API
call can link to a route another repository serves. Each graph then moves under its mount and joins the others
(:class:`pipeline.workspace_graph.WorkspaceGraph`); communities and processes run once, on the merged graph. Dead code
and coupling run before them here and after them in a single build: neither reads the other's output.

Feature flags pair one ``--frontend`` with one ``--repo`` (fixed flag files on each side), so they are not detected
here yet: a TS/JS repository says so.
"""

from __future__ import annotations

import hashlib
import logging
import subprocess
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import click

from code_intel.cli import _fail  # the CLI's one error style; cli imports this module only inside build
from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.workspace import RepoMount, Workspace
from pipeline.workspace_graph import FRONTEND, RepoGraph, WorkspaceGraph, stamp_derived

if TYPE_CHECKING:
    from code_intel.models import Node
    from pipeline.build import RepoPlan
    from pipeline.languages import LanguagePlugin
    from pipeline.scan import ScanContext
    from pipeline.symbol_table import SymbolTable

Log = Callable[[str], None]


def build_workspace(
    scan: ScanContext,
    config_dir: Path,
    db_path: Path,
    *,
    plugins: list[LanguagePlugin],
    disabled: set[str],
    frontend: str,
    incremental: bool,
    enrich: bool,
    verbose: bool,
) -> None:
    """Build every repository of ``scan.config`` into one graph and write what a single build writes (database,
    pickle, search indexes, manifest) plus ``workspace.json``, next to ``db_path``. ``--frontend`` is refused (a
    frontend is one more ``[[repos]]`` entry); ``--incremental`` runs a full build and ``--enrich`` is skipped, each
    saying so."""
    if frontend:
        _fail("--frontend cannot be combined with several [[repos]]", "add the frontend as one more [[repos]] entry")
    if incremental:
        click.echo("  Incremental builds of several repositories are not supported yet; running a full build")
    if enrich:
        click.echo("  Warning: --enrich is not supported with several repositories yet; skipped", err=True)
    start = time.time()
    log = _progress_log(verbose, start)
    workspace = Workspace.from_config(scan.config)
    _require_git(workspace)
    merged, scans = _build_repositories(workspace, scan, plugins, disabled, log)
    _report_excluded(scans)
    graph = _whole_graph_stages(merged.graph, workspace, log)
    _write_outputs(graph, merged.symtab, workspace, scans, config_dir, db_path, log)
    _print_summary(graph, workspace, db_path, start)


def _progress_log(verbose: bool, start: float) -> Log:
    """Elapsed seconds and a message per build step, printed only with ``--verbose`` (as the single build does)."""
    if not verbose:
        return lambda _msg: None
    logging.basicConfig(level=logging.INFO, format="  [%(name)s] %(message)s")
    return lambda msg: click.echo(f"  [{time.time() - start:5.1f}s] {msg}")


def _require_git(workspace: Workspace) -> None:
    """Every repository is walked through ``git ls-files``, so each must sit inside a git work tree."""
    for repo in workspace.repos:
        inside = subprocess.run(["git", "-C", str(repo.root), "rev-parse", "--is-inside-work-tree"], capture_output=True)
        if inside.returncode != 0:
            _fail(
                f"[[repos]] {repo.name}: {repo.root} is not inside a git repository (code-intel indexes the files git tracks)",
                f"point the entry's root at a git checkout, or run `git init && git add -A` in {repo.root}",
            )


def _build_repositories(
    workspace: Workspace, scan: ScanContext, plugins: list[LanguagePlugin], disabled: set[str], log: Log
) -> tuple[WorkspaceGraph, dict[str, ScanContext]]:
    """Every repository built alone and merged under its mount; also each one's scan (its exclude counts)."""
    from pipeline.scan import Scanner, repo_scan_context

    scanner = Scanner()
    scans = {repo.name: repo_scan_context(scan.config, repo.spec, scanner) for repo in workspace.repos}
    builds = [_RepoBuild.start(repo, plugins, disabled, scans[repo.name], log) for repo in workspace.repos]
    if any(build.has_ts for build in builds):
        click.echo("  Feature flags are not detected across several [[repos]] yet; skipped")
    endpoints = [node for build in builds for node in build.endpoints()]
    merged = WorkspaceGraph()
    for build in builds:
        merged.add(build.finish(endpoints))
    return merged, scans


@dataclass
class _RepoBuild:
    """One repository between the two halves of its build: before and after the routes of every repository are known."""

    repo: RepoMount
    graph: KnowledgeGraph
    symtab: SymbolTable
    has_ts: bool

    @classmethod
    def start(cls, repo: RepoMount, plugins: list[LanguagePlugin], disabled: set[str], scan: ScanContext, log: Log) -> _RepoBuild:
        """Languages and entry points, which finds the routes the repository serves."""
        from pipeline.build import build_languages
        from pipeline.entry_points import detect_entry_points

        log(f"Repository {repo.name} ({repo.root}) -> {repo.mount or '/'}")
        plans = _plans(repo, plugins, disabled, scan, log)
        built = build_languages(plans)
        has_ts = any(plan.ctx.side == "fe" for plan in plans)
        return cls(repo, detect_entry_points(built.graph, repo.root), built.symtab, has_ts)

    def endpoints(self) -> list[Node]:
        return [node for node in self.graph.iter_nodes() if node.kind == NodeKind.ENDPOINT]

    def finish(self, endpoints: list[Node]) -> RepoGraph:
        """API clients (TS/JS only), heritage, types, dead code and coupling, in the single build's order."""
        from pipeline.coupling import detect_coupling
        from pipeline.dead_code import detect_dead_code
        from pipeline.heritage import analyze_heritage
        from pipeline.type_analyzer import analyze_types

        graph, root = self.graph, self.repo.root
        if self.has_ts:
            _map_api_clients(graph, root, endpoints)
        graph = analyze_heritage(graph, self.symtab, root)
        graph = analyze_types(graph, self.symtab, root)
        graph = detect_coupling(detect_dead_code(graph, root), root)
        return RepoGraph(self.repo.name, self.repo.mount, graph, self.symtab, self.has_ts)


def _plans(repo: RepoMount, plugins: list[LanguagePlugin], disabled: set[str], scan: ScanContext, log: Log) -> list[RepoPlan]:
    from pipeline.build import repo_plans

    try:
        plans = repo_plans(repo, plugins, disabled=disabled, scan=scan, log=log)
    except ValueError as exc:  # select_plugins: an unknown language in the entry's `languages`
        _fail(f"[[repos]] {repo.name}: {exc}")
    if any(plan.ctx.side == "fe" for plan in plans) and (repo.root / FRONTEND).exists():
        # TS/JS is built under frontend/ (the single-repository layout), so a real top-level frontend/ folder would
        # share its paths and folder ids: once built, the two cannot be told apart.
        _fail(
            f"[[repos]] {repo.name}: its top-level {FRONTEND}/ folder clashes with the layout TS/JS is built in",
            "list that folder as its own [[repos]] entry, or leave typescript out of this entry's languages",
        )
    return plans


def _map_api_clients(graph: KnowledgeGraph, root: Path, endpoints: list[Node]) -> None:
    """Add the API calls of the TS/JS under ``root``, linked to the routes any repository of the workspace serves.

    map_api_clients reads only Endpoint nodes and adds APICall nodes and their CALLS_ENDPOINT edges, so it runs on a
    graph of every repository's endpoints, and only what it adds joins ``graph``. An edge to another repository's
    endpoint finds that node in the merge: endpoint ids carry no path."""
    from pipeline.api_client_mapper import map_api_clients

    routes = KnowledgeGraph()
    for node in endpoints:
        routes.add_node(node)
    map_api_clients(routes, root)
    for node in routes.iter_nodes():
        if node.kind == NodeKind.API_CALL:
            graph.add_node(node)
    for edge in routes.iter_edges():
        graph.add_edge(edge)


def _report_excluded(scans: dict[str, ScanContext]) -> None:
    for name, counts in _excluded(scans).items():
        dropped = ", ".join(f"{p} ({n})" for p, n in counts.items())
        click.echo(f"  Excluded {sum(counts.values())} {name} file(s) by pattern: {dropped}")


def _excluded(scans: dict[str, ScanContext]) -> dict[str, dict[str, int]]:
    """Dropped-path counts per pattern, per repository that dropped something."""
    totals = {name: sum((Counter(c) for c in scan.excluded().values()), Counter()) for name, scan in scans.items()}
    return {name: dict(counts) for name, counts in totals.items() if counts}


def _root_repository(workspace: Workspace) -> RepoMount:
    """The repository mounted at the workspace root, else the first: graph-wide stages and the manifest use it."""
    return next((r for r in workspace.repos if r.mount == ""), workspace.repos[0])


def _whole_graph_stages(graph: KnowledgeGraph, workspace: Workspace, log: Log) -> KnowledgeGraph:
    from pipeline.community import detect_communities
    from pipeline.process_detector import detect_processes

    root = _root_repository(workspace).root
    log("Detecting communities...")
    graph = detect_communities(graph, root)
    log("Detecting processes...")
    graph = detect_processes(graph, root)
    stamp_derived(graph)
    return graph


def _write_outputs(
    graph: KnowledgeGraph,
    symtab: SymbolTable,
    workspace: Workspace,
    scans: dict[str, ScanContext],
    config_dir: Path,
    db_path: Path,
    log: Log,
) -> None:
    """What a single build writes, with the same calls and options, plus ``workspace.json``, which maps each mount back
    to its repository. code_intel/tests/test_workspace_build.py checks the file list against a single build's."""
    from code_intel.db import KuzuAdapter
    from search.bm25 import build_bm25_index
    from search.build import write_search_indexes
    from search.text_repr import generate_text_representations

    output_dir = db_path.parent
    output_dir.mkdir(parents=True, exist_ok=True)
    log("Saving to KuzuDB...")
    adapter = KuzuAdapter(db_path)
    adapter.init_db()
    adapter.drop_and_recreate()
    adapter.bulk_load(graph)
    log("Serializing graph pickle...")
    pickle_checksum = KnowledgeGraph.serialize(graph, symtab, output_dir / "graph.pickle")
    log("Building search indexes...")
    text = generate_text_representations(graph)
    roots = {r.mount: r.root for r in workspace.repos}
    write_search_indexes(graph, output_dir, text, build_bm25=build_bm25_index, source_roots=roots, embedder="auto")
    _write_embeddings(text, output_dir)
    workspace.save_sidecar(output_dir)
    _write_manifest(graph, symtab, workspace, scans, config_dir, output_dir, pickle_checksum)


def _write_embeddings(text: dict[str, str], output_dir: Path) -> None:
    from search.embeddings import build_embedding_index

    try:
        index = build_embedding_index(text, cache_dir=output_dir)
        index.save(output_dir / "embedding_index")
    except Exception as exc:  # noqa: BLE001 -- the single build's policy: search works without the embedding index
        click.echo(f"  Warning: Embedding index skipped ({exc})", err=True)


def _write_manifest(
    graph: KnowledgeGraph,
    symtab: SymbolTable,
    workspace: Workspace,
    scans: dict[str, ScanContext],
    config_dir: Path,
    output_dir: Path,
    pickle_checksum: str,
) -> None:
    from pipeline.fingerprint import create_manifest

    manifest = create_manifest(_root_repository(workspace).root, None, graph.node_count, graph.edge_count, symtab)
    manifest.repo_root = str(config_dir.resolve())  # the workspace folder: its .code-intel.toml names every repository
    manifest.pickle_checksum = pickle_checksum
    manifest.path_filter = _workspace_fingerprint(workspace, scans)
    manifest.excluded = _excluded(scans)
    manifest.save(output_dir)


def _workspace_fingerprint(workspace: Workspace, scans: dict[str, ScanContext]) -> str:
    """The manifest's ``path_filter``: every repository's name, mount and patterns. It never equals a single
    repository's pattern fingerprint, so an incremental single build over this graph falls back to a full build."""
    blob = "\n".join(f"{r.name}={r.mount}={scans[r.name].fingerprint() or ''}" for r in workspace.repos)
    return "repos:" + hashlib.sha256(blob.encode()).hexdigest()[:16]


def _print_summary(graph: KnowledgeGraph, workspace: Workspace, db_path: Path, start: float) -> None:
    from pipeline.validation import validate_call_depth

    nodes = Counter((n.metadata or {}).get("repo") for n in graph.iter_nodes())
    per_repo = ", ".join(f"{r.name} {nodes.get(r.name, 0)}" for r in workspace.repos)
    click.echo(
        f"\nBuild complete in {time.time() - start:.1f}s\n"
        f"  Repositories: {len(workspace.repos)} (nodes: {per_repo})\n"
        f"  Nodes: {graph.node_count}\n"
        f"  Edges: {graph.edge_count}\n"
        f"  Database: {db_path}\n"
        f"  Entry points: {validate_call_depth(graph)['entry_point_count']}"
    )
