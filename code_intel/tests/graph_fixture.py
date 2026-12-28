"""Build a real (Python-only) knowledge graph from a small on-disk fixture repo.

Runs the same stages as a full build, in the same order: walk -> parse -> imports -> calls ->
entry points -> heritage -> dead code. Git runs with an empty global config, so these tests do
not depend on the user's git setup.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from code_intel.constants import EdgeType
from code_intel.db import GraphStore
from code_intel.graph import KnowledgeGraph
from code_intel.pr.change_impact import Change
from code_intel.pr.diff import symbols_in_files
from code_intel.pr.removed import RemovedImpact
from code_intel.tests.hermetic_git import GIT_SETTINGS
from pipeline.invariants import check_invariants

_GIT_ENV = {**os.environ, "GIT_CONFIG_GLOBAL": GIT_SETTINGS, "GIT_CONFIG_NOSYSTEM": "1"}


def whole_files(adapter: GraphStore, paths: list[str]) -> Change:
    """The change that touched the code of every symbol of *paths*, for a graph with no repository behind it."""
    rows = [{**s, "change": "modified", "lines_changed": 1, "callers": 0} for s in symbols_in_files(adapter, paths)]
    return Change(rows, rows, RemovedImpact([], {}, {}), len(paths), [])


def store(graph: KnowledgeGraph, db: Path) -> None:
    """The graph as a build leaves it, in the database file ``db``."""
    db.parent.mkdir(parents=True, exist_ok=True)
    db.unlink(missing_ok=True)
    with GraphStore(db) as adapter:
        adapter.init_db()
        adapter.bulk_load(graph)


def write_repo(root: Path, files: dict[str, str]) -> Path:
    """Write *files* under *root* and stage them in a fresh git repo (the walker lists tracked files)."""
    root.mkdir(parents=True, exist_ok=True)
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True, env=_GIT_ENV)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True, env=_GIT_ENV)
    return root


def build_graph(root: Path, files: dict[str, str]) -> KnowledgeGraph:
    """Build the graph of a fixture repo in any language with ``code-intel build --repo``."""
    from click.testing import CliRunner

    from code_intel.cli import cli
    from code_intel.graph_diff import load_graph

    repo = write_repo(root / "repo", files)
    commit = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "init"]
    subprocess.run(commit, cwd=repo, check=True, env=_GIT_ENV)
    result = CliRunner(env={"GIT_CONFIG_GLOBAL": GIT_SETTINGS, "GIT_CONFIG_NOSYSTEM": "1"}).invoke(
        cli, ["build", "--repo", str(repo), "--db", str(root / "out" / "graph.db")]
    )
    assert result.exit_code == 0, result.output
    return load_graph(root / "out")


def build_python_graph(root: Path, files: dict[str, str], *, dead_code: bool = True) -> KnowledgeGraph:
    """Build the graph for a fixture repo through the real pipeline stages."""
    from pipeline import checker
    from pipeline.call_tracer import trace_calls
    from pipeline.dead_code import detect_dead_code
    from pipeline.entry_points import detect_entry_points
    from pipeline.file_walker import walk_repo
    from pipeline.heritage import analyze_heritage
    from pipeline.import_resolver import resolve_imports
    from pipeline.languages.python_checker import ask_project
    from pipeline.parser import parse_repo
    from pipeline.references import collect_name_reads

    write_repo(root, files)
    old = {k: os.environ.get(k) for k in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM")}
    os.environ["GIT_CONFIG_GLOBAL"], os.environ["GIT_CONFIG_NOSYSTEM"] = GIT_SETTINGS, "1"
    try:
        graph = walk_repo(root)
        graph, symbol_table = parse_repo(graph, root)
        graph = resolve_imports(graph, symbol_table, root)
        answers = ask_project(graph, root) if checker.wanted() else None  # so every test can run with the checker, too
        graph = trace_calls(graph, symbol_table, root, answers=answers)
        graph = collect_name_reads(graph, root)
        graph = detect_entry_points(graph, root)
        graph = analyze_heritage(graph, symbol_table, root)
        if dead_code:
            graph = detect_dead_code(graph, root)
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    unknown_call_tiers = [violation for violation in check_invariants(graph) if violation.check == "calls_have_known_tier"]
    assert not unknown_call_tiers, unknown_call_tiers
    return graph


def call_pairs(graph: KnowledgeGraph) -> set[tuple[str, str]]:
    """All (source_id, target_id) CALLS pairs."""
    return {(e.source_id, e.target_id) for e in graph.get_edges(edge_type=EdgeType.CALLS)}


def called_by(graph: KnowledgeGraph, source_id: str) -> dict[str, list[float]]:
    """What the source calls, and how sure each of its links to it is, the least sure first."""
    found: dict[str, list[float]] = {}
    for edge in graph.get_edges(edge_type=EdgeType.CALLS, source_id=source_id):
        found.setdefault(edge.target_id, []).append(edge.confidence)
    return {target: sorted(sure) for target, sure in found.items()}


def call_edge(graph: KnowledgeGraph, source_id: str, target_id: str):
    """The CALLS edge source -> target, or None."""
    for edge in graph.get_edges(edge_type=EdgeType.CALLS, source_id=source_id):
        if edge.target_id == target_id:
            return edge
    return None


def dead_status(graph: KnowledgeGraph, node_id: str) -> str | None:
    """The node's dead_status ("dead", "alive", ...), or None if the node is missing."""
    node = graph.get_node(node_id)
    if node is None:
        return None
    return (node.metadata or {}).get("dead_status")


def alive_reason(graph: KnowledgeGraph, node_id: str) -> str:
    node = graph.get_node(node_id)
    return ((node.metadata or {}).get("alive_reason") or "") if node else ""
