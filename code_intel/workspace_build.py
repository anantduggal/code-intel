"""``code-intel build`` when ``.code-intel.toml`` lists several ``[[repos]]``.

Each repository is built on its own through the single build's stages: languages (TS/JS at its real paths, as
``build --repo`` builds it: :mod:`pipeline.ts_real_paths`), entry points, API clients (TS/JS),
heritage, types, dead code and coupling. Between entry points and API clients each one waits for the others, so an API
call can link to a route another repository serves. Each graph then moves under its mount and joins the others
(:class:`pipeline.workspace_graph.WorkspaceGraph`); communities and processes run once, on the merged graph. Dead code
and coupling run before them here and after them in a single build: neither reads the other's output.
"""

from __future__ import annotations

import logging
import subprocess
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import click

from code_intel.cli import _fail, require_files  # the CLI's one error style; cli imports this module only inside build
from code_intel.freshness.current import workspace_commits, workspace_fingerprint, workspace_scans, workspace_states
from code_intel.freshness.unreadable import as_noted, keep_texts
from code_intel.graph import KnowledgeGraph
from code_intel.workspace import RepoMount, Workspace
from pipeline.repo_files import noted, refused
from pipeline.scan import left_out, printable
from pipeline.ts_real_paths import build_languages_at_real_paths
from pipeline.workspace_graph import RepoGraph, WorkspaceGraph, stamp_derived

if TYPE_CHECKING:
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
    digest: str,
) -> None:
    """Build every repository of ``scan.config`` into one graph and write what a single build writes (database,
    pickle, search indexes, manifest) plus ``workspace.json``, next to ``db_path``. ``--frontend`` is refused (a
    frontend is one more ``[[repos]]`` entry); ``--incremental`` runs a full build and ``--enrich`` is skipped, each
    saying so. ``digest`` is that of the build's inputs (:func:`code_intel.freshness.current.inputs_digest`)."""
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
    commits = workspace_commits(workspace)  # before the history is read: one that moves meanwhile is a change
    merged, scans = _build_repositories(workspace, scan, plugins, disabled, log)
    _report_excluded(scans)
    graph = _whole_graph_stages(merged.graph, workspace, log)
    _write_outputs(graph, merged.symtab, workspace, scans, config_dir, db_path, log, digest, commits)
    if not_read := left_out((repo.root for repo in workspace.repos), scan.scanner, verbose, refused()):
        click.echo(f"  {not_read}")
    _print_summary(graph, workspace, db_path, start)


def _progress_log(verbose: bool, start: float) -> Log:
    """Elapsed seconds and a message per build step, printed only with ``--verbose`` (as the single build does)."""
    if not verbose:
        return lambda _msg: None
    logging.basicConfig(level=logging.INFO, format="  [%(name)s] %(message)s")
    return lambda msg: click.echo(printable(f"  [{time.time() - start:5.1f}s] {msg}"))


def _require_git(workspace: Workspace) -> None:
    """Every repository is walked through ``git ls-files``, so each must sit inside a git work tree."""
    for repo in workspace.repos:
        inside = subprocess.run(["git", "-C", str(repo.root), "rev-parse", "--is-inside-work-tree"], capture_output=True)
        if inside.returncode != 0:
            _fail(
                f"[[repos]] {repo.name}: {repo.root} is not inside a git repository (code-intel asks git which files are the project's)",
                f"point the entry's root at a git checkout, or run `git init` in {repo.root}",
            )
        require_files(repo.root)


def _build_repositories(
    workspace: Workspace, scan: ScanContext, plugins: list[LanguagePlugin], disabled: set[str], log: Log
) -> tuple[WorkspaceGraph, dict[str, ScanContext]]:
    """Every repository built alone and merged under its mount; also each one's scan (its exclude counts)."""
    scans = workspace_scans(workspace, scan)
    workspace_states(workspace, scans, noted())  # taken now, before anything is parsed
    builds = [_RepoBuild.start(repo, plugins, disabled, scans[repo.name], log) for repo in workspace.repos]
    merged = WorkspaceGraph()
    for build in builds:
        merged.add(build.finish())
    return merged, scans


@dataclass
class _RepoBuild:
    """One repository between the two halves of its build: its languages and routes, then the analysis over them."""

    repo: RepoMount
    graph: KnowledgeGraph
    symtab: SymbolTable

    @classmethod
    def start(cls, repo: RepoMount, plugins: list[LanguagePlugin], disabled: set[str], scan: ScanContext, log: Log) -> _RepoBuild:
        """Languages and entry points, which finds the routes the repository serves."""
        from pipeline.entry_points import detect_entry_points

        log(f"Repository {repo.name} ({repo.root}) -> {repo.mount or '/'}")
        plans = _plans(repo, plugins, disabled, scan, log)
        built = build_languages_at_real_paths(plans)
        return cls(repo, detect_entry_points(built.graph, repo.root), built.symtab)

    def finish(self) -> RepoGraph:
        """Heritage, types, dead code and coupling, in the single build's order."""
        from pipeline.coupling import detect_coupling
        from pipeline.dead_code import detect_dead_code
        from pipeline.heritage import analyze_heritage
        from pipeline.type_analyzer import analyze_types

        graph, root = self.graph, self.repo.root
        graph = analyze_heritage(graph, self.symtab, root)
        graph = analyze_types(graph, self.symtab, root)
        graph = detect_coupling(detect_dead_code(graph, root), root)
        return RepoGraph(self.repo.name, self.repo.mount, graph, self.symtab)


def _plans(repo: RepoMount, plugins: list[LanguagePlugin], disabled: set[str], scan: ScanContext, log: Log) -> list[RepoPlan]:
    from pipeline.build import repo_plans

    try:
        plans = repo_plans(repo, plugins, disabled=disabled, scan=scan, log=log)
    except ValueError as exc:  # select_plugins: an unknown language in the entry's `languages`
        _fail(f"[[repos]] {repo.name}: {exc}")
    return plans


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
    from pipeline.api_client_mapper import match_api_calls
    from pipeline.community import detect_communities
    from pipeline.process_detector import detect_processes

    match_api_calls(graph)  # a request may reach a route of any repository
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
    digest: str,
    commits: dict[str, str],
) -> None:
    """What a single build writes, with the same calls and options, plus ``workspace.json``, which maps each mount back
    to its repository. code_intel/tests/test_workspace_build.py checks the file list against a single build's."""
    from code_intel.db import GraphStore
    from code_intel.skills.sites import Mounts
    from code_intel.skills.words import renew
    from search.bm25 import build_bm25_index
    from search.build import write_search_indexes
    from search.text_repr import generate_text_representations

    output_dir = db_path.parent
    output_dir.mkdir(parents=True, exist_ok=True)
    log("Saving the graph...")
    db_path.unlink(missing_ok=True)  # in the staging folder: a copy of the graph before
    adapter = GraphStore(db_path)
    adapter.init_db()
    adapter.bulk_load(graph)
    roots = {r.mount: r.root for r in workspace.repos}
    renew(adapter, Mounts.by_root(roots))
    log("Serializing graph pickle...")
    pickle_checksum = KnowledgeGraph.serialize(graph, symtab, output_dir / "graph.pickle")
    log("Building search indexes...")
    text = generate_text_representations(graph)
    write_search_indexes(graph, output_dir, text, build_bm25=build_bm25_index, source_roots=roots, embedder="auto")
    _write_embeddings(text, output_dir)
    workspace.save_sidecar(output_dir)
    _write_manifest(graph, symtab, workspace, scans, config_dir, output_dir, pickle_checksum, digest, commits)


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
    digest: str,
    commits: dict[str, str],
) -> None:
    from pipeline.fingerprint import create_manifest, listed

    manifest = create_manifest(_root_repository(workspace).root, None, graph.node_count, graph.edge_count, symtab)
    manifest.repo_root = str(config_dir.resolve())  # the workspace folder: its .code-intel.toml names every repository
    manifest.pickle_checksum = pickle_checksum
    manifest.path_filter = workspace_fingerprint(workspace, scans)
    manifest.inputs_digest = digest
    manifest.commits = commits
    manifest.looked_for = noted()
    mounted = {repo.mount: repo.root for repo in workspace.repos}
    manifest.read_files = as_noted(workspace_states(workspace, scans, noted()), mounted)
    manifest.as_before = sorted(noted().as_before)
    keep_texts(output_dir, manifest.read_files, mounted)
    manifest.excluded = _excluded(scans)
    manifest.listed = listed(next(iter(scans.values())).scanner, [repo.root for repo in workspace.repos])
    manifest.save(output_dir)


def _print_summary(graph: KnowledgeGraph, workspace: Workspace, db_path: Path, start: float) -> None:
    nodes = Counter((n.metadata or {}).get("repo") for n in graph.iter_nodes())
    per_repo = ", ".join(f"{r.name} {nodes.get(r.name, 0)}" for r in workspace.repos)
    click.echo(
        f"\nBuild complete in {time.time() - start:.1f}s\n"
        f"  Repositories: {len(workspace.repos)} (nodes: {per_repo})\n"
        f"  Nodes: {graph.node_count}\n"
        f"  Edges: {graph.edge_count}\n"
        f"  Database: {db_path}"
    )
