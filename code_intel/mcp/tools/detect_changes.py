"""Detect-changes tool implementation for the code-intelligence MCP server.

Maps git diff output to graph symbols, showing which functions, classes, and
methods are affected by recent code changes.  Changed files with no mapped
symbols are reported as unmapped changes.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Mapping
from typing import Any

from code_intel.db import GraphStore, among, by_place
from code_intel.git_settings import without_writing
from code_intel.gitref import BadRef, bad_ref_message, check_ref, check_repository
from code_intel.mcp.formatting import format_symbol_ref
from code_intel.mcp.hints import detect_changes_hints
from code_intel.mcp.scope import _REPO_LABELS, _REPO_ORDER, ScopeType
from pipeline.languages import all_extensions, load_plugins
from pipeline.languages.of_file import LANGUAGE, suffix, with_ending

# The installed language plug-ins.
_PLUGINS = load_plugins()
# Files whose change can change the graph: every language plug-in's extensions.
_GRAPH_EXTENSIONS = set(all_extensions(_PLUGINS))
# Legacy scopes: "be" is the root repository's language, "fe" the --frontend mount's.
_SCOPE_LANGUAGE = {"be": "python", "fe": "typescript"}


def _scope_extensions(scope: str) -> tuple[str, ...]:
    """The file extensions of a legacy scope's language; none when that language's plug-in is not installed."""
    plugin = next((p for p in _PLUGINS if p.id == _SCOPE_LANGUAGE[scope]), None)
    return tuple(sorted(plugin.extensions)) if plugin else ()


def _is_graph_file(file_path: str) -> bool:
    """True when a change to ``file_path`` can change the graph: some language plug-in reads its extension."""
    return any(file_path.endswith(ext) for ext in _GRAPH_EXTENSIONS)


def _programs(adapter: GraphStore, changed: list[str]) -> dict[str, str]:
    """The language of each changed file without an ending that the graph has, as its first line named it."""
    asked = [path for path in changed if not suffix(path)]
    rows = (
        adapter.query(f"SELECT file_path, metadata FROM CodeNode WHERE kind = 'File' AND file_path {among('files')}", {"files": asked})
        if asked
        else []
    )
    return {path: language for path, metadata in rows if (language := json.loads(metadata or "{}").get(LANGUAGE)) is not None}


def _in_scope(graph_files: list[str], scope: ScopeType, programs: Mapping[str, str]) -> list[str]:
    """The changed graph files a scope keeps. "be" and "fe" keep their language's files. Without a scope, or with
    any other value, every file is kept."""
    if isinstance(scope, str) and scope in _SCOPE_LANGUAGE:
        extensions = _scope_extensions(scope)
        return [f for f in graph_files if with_ending(f, programs.get(f)).endswith(extensions)]
    return graph_files


def _get_changed_files(repo_path: str, ref: str | None) -> list[str]:
    """Get list of changed file paths from git diff.

    Args:
        repo_path: Path to the git repository root.
        ref: Git ref to diff against (commit SHA, branch, range).
            If None, diffs staged+unstaged working tree against HEAD.

    Returns:
        List of changed file paths (all files, not just Python).

    Raises:
        BadRef: ``ref`` is not a commit-ish or a range of them (checked before it reaches ``git diff``), or
            NotARepository: no git repository holds ``repo_path`` (an exported tree), so there is no diff to read.
    """
    if ref is not None:
        check_ref(repo_path, ref)
    cmd = ["git", "diff", "--name-only", "--diff-filter=ACMR", "HEAD" if ref is None else ref]

    try:
        with without_writing(repo_path) as env:
            result = subprocess.run(cmd, cwd=repo_path, env=env, capture_output=True, text=True, timeout=30)
    except (subprocess.SubprocessError, OSError):
        return []

    if result.returncode != 0:
        check_repository(repo_path)  # no repository is no answer, never "no changes", and neither is a branch without a commit
        check_ref(repo_path, ref or "HEAD")
        return []
    return [f for f in result.stdout.strip().splitlines() if f]


def _map_files_to_nodes(adapter: GraphStore, file_paths: list[str]) -> list[dict[str, Any]]:
    """Query graph for all symbols defined in the changed files."""
    rows = adapter.query(
        f"SELECT id, name, kind, file_path, start_line FROM CodeNode WHERE file_path {among('files')} "
        f"AND kind IN ('Function', 'Class', 'Method') ORDER BY {by_place()}",
        {"files": file_paths},
    )
    return [{"id": r[0], "name": r[1], "kind": r[2], "file_path": r[3], "start_line": r[4]} for r in rows]


def _map_changes(adapter: GraphStore, changed: list[str], scope: ScopeType) -> tuple[list[dict[str, Any]], list[str]]:
    """The symbols defined in the changed files the scope keeps, and the changed files no symbol was mapped to.

    Only files some language reads can map to symbols, and the scope narrows those. So a changed file no language
    reads is always unmapped, and a graph file outside the scope is not listed at all.
    """
    programs = _programs(adapter, changed)
    read = [f for f in changed if f in programs or _is_graph_file(f)]
    graph_files = _in_scope(read, scope, programs)
    nodes = _map_files_to_nodes(adapter, graph_files) if graph_files else []
    mapped_files = {n["file_path"] for n in nodes}
    not_read = [f for f in changed if f not in read]
    without_symbols = [f for f in graph_files if f not in mapped_files]
    return nodes, not_read + without_symbols


def _repo_from_file(file_path: str) -> str:
    """Classify a file path into a repo key."""
    if file_path.startswith("frontend/"):
        return "fe"
    return "be"


def _grouped(nodes: list[dict[str, Any]], key: Callable[[dict[str, Any]], str]) -> dict[str, list[dict[str, Any]]]:
    """``nodes`` grouped by ``key``, each group in the nodes' own order."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for node in nodes:
        groups.setdefault(key(node), []).append(node)
    return groups


def _file_lines(nodes: list[dict[str, Any]]) -> list[str]:
    """A ``### file`` heading per changed file, in path order, each followed by its symbols and a blank line."""
    lines: list[str] = []
    by_file = _grouped(nodes, lambda n: n["file_path"])
    for file_path in sorted(by_file):
        symbols = by_file[file_path]
        lines.append(f"### {file_path}\n")
        lines += [f"- {format_symbol_ref(n['name'], n['file_path'], n['start_line'])} ({n['kind']})" for n in symbols]
        lines.append("")
    return lines


def _symbol_lines(nodes: list[dict[str, Any]], scope: ScopeType) -> list[str]:
    """The changed symbols by file. An unscoped diff that spans more than one repository gets a ``##`` heading per
    repository, in ``_REPO_ORDER``, with its files under it."""
    if not nodes:
        return ["No symbols mapped to changed files.\n"]
    if scope is not None:
        return _file_lines(nodes)
    by_repo = _grouped(nodes, lambda n: _repo_from_file(n["file_path"]))
    if len(by_repo) <= 1:
        return _file_lines(nodes)
    lines: list[str] = []
    for repo_key in _REPO_ORDER:
        if group := by_repo.get(repo_key):
            lines.append(f"## {_REPO_LABELS[repo_key]} ({len(group)} symbols)\n")
            lines += _file_lines(group)
    return lines


def _unmapped_lines(files: list[str]) -> list[str]:
    """The changed files no symbol was mapped to, in path order: files no language reads, and graph files with no
    symbol in the graph."""
    if not files:
        return []
    return [f"### Unmapped Changes: {len(files)} files\n", *(f"- {f}" for f in sorted(files)), ""]


def format_detect_changes(
    adapter: GraphStore,
    repo_path: str,
    ref: str | None,
    staleness_header: str,
    include_hints: bool = True,
    scope: ScopeType = None,
) -> str:
    """Map git diff to graph nodes showing which symbols changed.

    Args:
        adapter: The stored graph.
        repo_path: Path to the git repository root.
        ref: Git ref to diff against, or None for working tree changes.
        staleness_header: Pre-formatted staleness warning (may be empty).
        include_hints: Include the Next Steps hint section (default True).
        scope: Repo filter. "fe" keeps the TypeScript plug-in's files (.ts, .tsx, .js and the
            rest), "be" keeps .py files, None shows all partitioned by repo.

    Returns:
        Structured markdown with changed symbols grouped by file, plus
        unmapped changes footer and next-step hints.
    """
    parts: list[str] = [staleness_header] if staleness_header else []
    try:
        all_changed = _get_changed_files(repo_path, ref)
    except BadRef as exc:
        return "\n".join([*parts, bad_ref_message(exc)])

    if not all_changed:
        parts += ["# Detected Changes\n", "No changes detected.\n"]
        if include_hints:
            parts.append(detect_changes_hints(0, 0))
        return "\n".join(parts)

    nodes, unmapped_files = _map_changes(adapter, all_changed, scope)
    parts.append(f"# Detected Changes ({len(nodes)} symbols in {len(all_changed)} files)\n")
    parts += _symbol_lines(nodes, scope)
    parts += _unmapped_lines(unmapped_files)
    if include_hints:
        parts.append(detect_changes_hints(len(nodes), len(unmapped_files)))
    return "\n".join(parts)
