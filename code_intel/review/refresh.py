"""Derive a review graph from a commit without touching the graph used for before/after checks."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable
from copy import copy
from pathlib import Path

from code_intel.constants import EdgeType, NodeKind
from code_intel.freshness.refresh import (
    Fallback,
    SourceState,
    asked,
    by_language,
    decides_links,
    python_settings_changed,
    refresh_sources,
)
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from code_intel.review.snapshot import WORKTREE, _plans, diff_of_open_files, git
from pipeline.build import POST_CALLS
from pipeline.build_memory import build_collection_interval
from pipeline.dead_code import detect_dead_code
from pipeline.entry_points import ROUTE_NODE_KINDS
from pipeline.fingerprint import ChangedFileSet, _is_python_source
from pipeline.languages import load_plugins
from pipeline.languages.of_file import LANGUAGE, is_python, language_of
from pipeline.module_roots import ANY_NAME, repo_tops
from pipeline.parse_cache import with_parse_session
from pipeline.references import _python_sources, _registered_names, collect_name_reads
from pipeline.repo_files import RepoReads, noting_reads
from pipeline.scan import disabled_languages
from pipeline.symbol_table import SymbolTable
from pipeline.ts_file_walker import is_ts_path
from pipeline.ts_real_paths import TsSource

_DECLARATIONS = {NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.CLASS, NodeKind.CONSTANT}
_RULES = {".code-intel.toml", ".gitattributes"}  # what is read, and what git archive leaves out
MAX_CHANGED_FILES = 500  # with more, the head's graph is built from nothing


def _changed(repo: Path, before: str, after: str) -> set[str]:
    # Both sides of a rename matter. Never run Git under the exported scratch tree.
    args = ("--name-only", "--no-renames", "-z", before)
    names = diff_of_open_files(repo, *args, "--") if after == WORKTREE else str(git(repo, "diff", *args, after, "--"))
    return set(names.split("\0")) - {""}


def _inputs(
    root: Path, graph: KnowledgeGraph, notes: RepoReads, paths: set[str], files: list[str], ts: TsSource, disabled: set[str]
) -> tuple[ChangedFileSet, ChangedFileSet, bool] | Fallback:
    """The changed Python files, the changed TypeScript and JavaScript, and whether a file changed that says where the
    imports of these lead."""
    if any(Path(p).name in _RULES for p in paths):
        return Fallback("build configuration or export rules changed")
    if POST_CALLS.get():
        return Fallback("overlay")
    known = [n for n in graph.iter_nodes() if n.kind == NodeKind.FILE]
    there, now = {n.file_path for n in known}, set(files)
    # Of the files without an ending: what they were written in at the base, and what they are now.
    ask = language_of(ts.repo, [plugin for plugin in load_plugins() if plugin.id not in disabled])
    programs = {n.file_path: language for n in known if (language := (n.metadata or {}).get(LANGUAGE)) is not None}
    programs_now = {path: language for path in now if (language := ask(path)) is not None}
    changed = ChangedFileSet(added=sorted(now & paths - there), removed=sorted(paths - now), modified=sorted(now & paths & there))
    if (decides := decides_links(changed, notes.links)) is not None:
        return Fallback(f"{decides} changed, which decides links in files that did not")
    if (decides := python_settings_changed(root, graph, notes, changed)) is not None:
        return Fallback(f"{decides} changed what a Python project installs or tests, which decides links in files that did not")
    read = ts.scan.source_predicate("be", lambda _path: True)
    read_ones = ChangedFileSet(*(list(filter(read, some)) for some in (changed.added, changed.modified, changed.removed)))
    *_, other = by_language(read_ones, programs | programs_now)
    if any(path in programs_now or plugin.owns(path) for plugin in load_plugins() if plugin.id not in disabled for path in other):
        return Fallback("changed language has no review refresh")
    if "python" in disabled:
        return Fallback("Python analysis disabled")

    # Compare membership as well as the diff. A worktree holds untracked files, and those that an archive leaves out.
    def of(owns: Callable[[str], bool], read_now: Iterable[str]) -> ChangedFileSet:
        keep = ts.scan.source_predicate("be", owns)
        old, new = set(filter(keep, there)), set(filter(keep, read_now))
        return ChangedFileSet(added=sorted(new - old), removed=sorted(old - now), modified=sorted(old & now & paths))

    keep = ts.scan.source_predicate("be", lambda _path: True)
    old, new = {n.file_path for n in known if is_python(n)}, {p for p in now if _is_python_source(p, programs_now.get(p, ""))}
    old, new = set(filter(keep, old)), set(filter(keep, new))
    python = ChangedFileSet(added=sorted(new - old), removed=sorted(old - new), modified=sorted(old & new & paths))
    typescript = of(is_ts_path, ts.sources.kept) if "typescript" not in disabled else ChangedFileSet()
    if not typescript.is_empty and not (ts.real_paths and any(map(is_ts_path, there))):
        return Fallback("the first or the last TypeScript of the project")
    if (count := python.total_count + typescript.total_count) > MAX_CHANGED_FILES:
        return Fallback(f"{count} changed files, more than {MAX_CHANGED_FILES}")
    return python, typescript, asked(changed, notes.ts_imports) is not None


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
        if fresh.kind in _DECLARATIONS and is_python(fresh):
            symbols.add(fresh)
    graph._edges = [e for e in base.iter_edges() if e.type != EdgeType.ROUTES_TO]
    return SourceState(graph, symbols, replay_routes=True)


def _place(edge: Edge, path: str) -> tuple[int, int, str]:
    """Where a full build adds *edge*, whose source is in the file *path*: a repository's TypeScript is built alone and joined to
    the rest, and only then come the passes over both. Each pass goes from file to file."""
    if edge.type == EdgeType.CALLS:
        phase = _CALL_PHASE.get(edge.metadata.get("resolution_tier", ""), 4)
        if phase == 5 and "dispatch_of" not in edge.metadata:
            phase = 6  # what a ``self.x()`` that resolves to nothing may run comes after the overrides of what was resolved
        if "wrapper" in edge.metadata:
            phase = _PHASE[EdgeType.DEFINES]  # ``memo(Row)``: the parser adds it with the component
    elif edge.type == EdgeType.IMPORTS:
        phase = 3 if edge.metadata.get("deferred") else 2
    else:
        phase = _PHASE.get(edge.type, 15)
    if _PHASE[EdgeType.ROUTES_TO] <= phase < _PHASE[EdgeType.EXTENDS]:  # routes, and what is linked to them
        return 2, phase, path
    return 1 if is_ts_path(path) else 0 if phase < _PHASE[EdgeType.ROUTES_TO] else 2, phase, path


_CALL_PHASE = {"override_dispatch": 5, "constructor_init": 7, "test_client": 9, "unwrap": 10, "request": 12}
_PHASE = {
    EdgeType.CONTAINS: 0,
    EdgeType.DEFINES: 1,
    EdgeType.ROUTES_TO: 8,
    EdgeType.CALLS_ENDPOINT: 11,
    EdgeType.EXTENDS: 13,
    EdgeType.IMPLEMENTS: 13,
    EdgeType.USES_TYPE: 14,
}


def _finish(graph: KnowledgeGraph) -> None:
    """Capped evidence reads callers in pass and file order. Keep repeated sites in source order."""
    pending = {n.id for n in graph.iter_nodes() if n.kind == NodeKind.EXTERNAL_MODULE}
    groups: dict[tuple[int, int, str], list[Edge]] = defaultdict(list)
    for edge in graph.iter_edges():
        pending.discard(edge.target_id)
        source = graph.get_node(edge.source_id)
        groups[_place(edge, source.file_path if source else "")].append(edge)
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
    repo: Path, before: str, after: str, base: KnowledgeGraph, notes: RepoReads, root: Path, files: list[str], log: Callable[[str], None]
) -> KnowledgeGraph | Fallback:
    """Use the CLI's source invalidation, never its storage normalization or search stages."""
    paths = _changed(repo, before, after)
    if after == WORKTREE:
        paths.update(str(git(repo, "ls-files", "--others", "--exclude-standard", "-z")).split("\0"))
    ts, _ = _plans(root, files, log)
    disabled = disabled_languages(ts.scan, {p.id for p in load_plugins()})
    delta = _inputs(root, base, notes, paths, files, ts, disabled)
    if isinstance(delta, Fallback):
        return delta
    work = _state(base)
    refused = refresh_sources(work, *delta, root, ts, log, disabled)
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
