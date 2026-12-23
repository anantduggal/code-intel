"""Derive a review graph from a commit without touching the graph used for before/after checks."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from copy import copy
from pathlib import Path

from code_intel.constants import EdgeType, NodeKind
from code_intel.freshness.refresh import MAX_CASCADE_FILES, Fallback, SourceState, refresh_sources
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from code_intel.review.snapshot import WORKTREE, _plans, git
from pipeline.build import POST_CALLS
from pipeline.build_memory import build_collection_interval
from pipeline.dead_code import detect_dead_code
from pipeline.entry_points import ROUTE_NODE_KINDS
from pipeline.fingerprint import ChangedFileSet
from pipeline.languages import load_plugins
from pipeline.module_roots import ANY_NAME, repo_tops
from pipeline.parse_cache import with_parse_session
from pipeline.references import _python_sources, _registered_names, collect_name_reads
from pipeline.repo_files import noting_reads
from pipeline.scan import disabled_languages
from pipeline.symbol_table import SymbolTable
from pipeline.ts_real_paths import TsSource

_DECLARATIONS = {NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.CLASS, NodeKind.CONSTANT}
_CONFIG = {".code-intel.toml", ".gitattributes", "pyproject.toml", "setup.cfg", "setup.py", "tsconfig.json", "package.json"}


def _changed(repo: Path, before: str, after: str) -> set[str]:
    # Both sides of a rename matter. Never run Git under the exported scratch tree.
    refs = [before] if after == WORKTREE else [before, after]
    names = git(repo, "diff", "--name-only", "--no-renames", "-z", *refs, "--")
    return set(str(names).split("\0")) - {""}


def _inputs(graph: KnowledgeGraph, paths: set[str], files: list[str], ts: TsSource, disabled: set[str]) -> ChangedFileSet | Fallback:
    if any(Path(p).name in _CONFIG for p in paths):
        return Fallback("build configuration or export rules changed")
    if POST_CALLS.get() or not graph.sources_kept:
        return Fallback("overlay or missing type dependencies")
    others = [p for p in load_plugins() if p.id != "python" and p.id not in disabled]
    unsupported = ts.scan.source_predicate("be", lambda path: any(p.owns(path) for p in others))
    if any(map(unsupported, paths)):
        return Fallback("changed language has no review refresh")
    if "python" in disabled:
        return Fallback("Python analysis disabled")
    # Compare membership as well as the diff. A worktree can add untracked files.
    python = ts.scan.source_predicate("be", lambda p: p.endswith(".py"))
    old = {n.file_path for n in graph.iter_nodes() if n.kind == NodeKind.FILE and python(n.file_path)}
    new = set(filter(python, files))
    delta = ChangedFileSet(added=sorted(new - old), removed=sorted(old - new), modified=sorted(old & new & paths))
    if delta.total_count > MAX_CASCADE_FILES:
        return Fallback(f"{delta.total_count} Python files exceed the parse budget of {MAX_CASCADE_FILES}")
    return delta


def _private(node: Node) -> Node:
    # Passes replace metadata fields, including dead-code results on unchanged nodes.
    # The source text and nested parser facts are immutable for a surviving definition.
    result = copy(node)
    if node.metadata is not None:
        result.metadata = node.metadata.copy()
    return result


def _state(base: KnowledgeGraph) -> SourceState:
    # Rebuild registrations together: the same route may be declared by multiple
    # files. Storage deduplication would also erase distinct call sites in review.
    graph = KnowledgeGraph(
        _import_sources=base._import_sources.copy(),
        _type_sources=base._type_sources.copy(),
        _import_digests=base._import_digests.copy(),
        _checked=base._checked.copy(),
        _unanswered=base._unanswered,
    )
    symbols = SymbolTable()
    for node in base.iter_nodes():
        if node.kind in ROUTE_NODE_KINDS:
            continue
        fresh = _private(node)
        graph.add_node(fresh)
        if fresh.kind in _DECLARATIONS and fresh.file_path.endswith(".py"):
            symbols.add(fresh)
    graph._edges = [e for e in base.iter_edges() if e.type != EdgeType.ROUTES_TO]
    return SourceState(graph, symbols, replay_routes=True)


def _phase(edge: Edge) -> int:
    if edge.type == EdgeType.CALLS:
        return _CALL_PHASE.get(edge.metadata.get("resolution_tier", ""), 4)
    if edge.type == EdgeType.IMPORTS:
        return 3 if edge.metadata.get("deferred") else 2
    return _PHASE.get(edge.type, 13)


_CALL_PHASE = {"override_dispatch": 5, "test_client": 7, "unwrap": 8, "request": 10}
_PHASE = {
    EdgeType.CONTAINS: 0,
    EdgeType.DEFINES: 1,
    EdgeType.ROUTES_TO: 6,
    EdgeType.CALLS_ENDPOINT: 9,
    EdgeType.EXTENDS: 11,
    EdgeType.IMPLEMENTS: 11,
    EdgeType.USES_TYPE: 12,
}


def _finish(graph: KnowledgeGraph) -> None:
    """Capped evidence reads callers in pass and file order. Keep repeated sites in source order."""
    pending = {n.id for n in graph.iter_nodes() if n.kind == NodeKind.EXTERNAL_MODULE}
    groups: dict[tuple[int, str], list[Edge]] = defaultdict(list)
    for edge in graph.iter_edges():
        pending.discard(edge.target_id)
        source = graph.get_node(edge.source_id)
        groups[_phase(edge), source.file_path if source else ""].append(edge)
    graph._edges = [edge for group in sorted(groups) for edge in groups[group]]
    for key in pending:
        del graph._nodes[key]
    graph.clear_layer2()


def _read_inputs(graph: KnowledgeGraph, root: Path) -> tuple[frozenset[str], frozenset[str]]:
    files = (n.file_path for n in graph.iter_nodes() if n.kind == NodeKind.FILE)
    return repo_tops(files, root), _registered_names(graph)


def _naming(graph: KnowledgeGraph, root: Path, names: frozenset[str]) -> set[str] | None:
    """The Python files whose bytes contain one of *names*. A read is spelled in the file that makes it, so only these
    files' name reads can change when *names* become (or stop being) package roots or registered names. None (every
    file) when the root becomes or stops being a package (ANY_NAME: then no import names an outside module, in any
    file), or when a name was decoded from a non-UTF-8 source (U+FFFD), which raw bytes cannot match."""
    if ANY_NAME in names or any("\ufffd" in name for name in names):
        return None
    needles = [name.encode() for name in names]
    return {node.file_path for node, source in _python_sources(graph, root, None) if any(n in source for n in needles)}


@build_collection_interval()
@noting_reads
@with_parse_session
def update(
    repo: Path, before: str, after: str, base: KnowledgeGraph, root: Path, files: list[str], log: Callable[[str], None]
) -> KnowledgeGraph | Fallback:
    """Use the CLI's source invalidation, never its storage normalization or search stages."""
    paths = _changed(repo, before, after)
    if after == WORKTREE:
        paths.update(str(git(repo, "ls-files", "--others", "--exclude-standard", "-z")).split("\0"))
    ts, _ = _plans(root, files, log)
    disabled = disabled_languages(ts.scan, {p.id for p in load_plugins()})
    delta = _inputs(base, paths, files, ts, disabled)
    if isinstance(delta, Fallback):
        return delta
    work = _state(base)
    refused = refresh_sources(work, delta, root, ts, log, disabled)
    if refused:
        return refused
    graph = work.graph
    (tops, registered), (new_tops, new_registered) = _read_inputs(base, root), _read_inputs(graph, root)
    if (tops, registered) != (new_tops, new_registered):
        # A new package or registering decorator can change foreign-name reads in unrelated files: in the files that
        # name it. The changed and cascade files were read with the new inputs already.
        changed = (tops ^ new_tops) | (registered ^ new_registered)
        collect_name_reads(graph, root, changed_files=_naming(graph, root, changed))
    _finish(graph)
    return detect_dead_code(graph, root)
