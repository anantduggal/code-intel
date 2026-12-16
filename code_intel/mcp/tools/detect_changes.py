"""Detect-changes tool implementation for the code-intelligence MCP server.

Maps git diff output to graph symbols, showing which functions, classes, and
methods are affected by recent code changes.  Changed files with no mapped
symbols are reported as unmapped changes.
"""

from __future__ import annotations

import subprocess
from typing import Any

from code_intel.db import KuzuAdapter
from code_intel.gitref import BadRef, bad_ref_message, check_ref
from code_intel.mcp.formatting import format_symbol_ref
from code_intel.mcp.hints import detect_changes_hints
from code_intel.mcp.scope import _REPO_LABELS, _REPO_ORDER, ScopeType
from pipeline.languages import all_extensions, load_plugins

# File extensions that map to graph symbols.
_PLUGINS = load_plugins()
# Files whose change can change the graph: every language plug-in's extensions.
_GRAPH_EXTENSIONS = set(all_extensions(_PLUGINS))
# Legacy scopes: "be" is the root repository's language, "fe" the --frontend mount's.
_SCOPE_LANGUAGE = {"be": "python", "fe": "typescript"}


def _scope_extensions(scope: str) -> tuple[str, ...]:
    plugin = next((p for p in _PLUGINS if p.id == _SCOPE_LANGUAGE[scope]), None)
    return tuple(sorted(plugin.extensions)) if plugin else ()


def _get_changed_files(repo_path: str, ref: str | None) -> list[str]:
    """Get list of changed file paths from git diff.

    Args:
        repo_path: Path to the git repository root.
        ref: Git ref to diff against (commit SHA, branch, range).
            If None, diffs staged+unstaged working tree against HEAD.

    Returns:
        List of changed file paths (all files, not just Python).

    Raises:
        BadRef: ``ref`` is not a commit-ish or a range of them (checked before it reaches ``git diff``).
    """
    if ref is not None:
        check_ref(repo_path, ref)
    if ref is None:
        cmd = ["git", "diff", "--name-only", "--diff-filter=ACMR", "HEAD"]
    else:
        cmd = ["git", "diff", "--name-only", "--diff-filter=ACMR", ref]

    try:
        result = subprocess.run(
            cmd,
            cwd=repo_path,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (subprocess.SubprocessError, OSError):
        return []

    if result.returncode != 0:
        return []
    return [f for f in result.stdout.strip().splitlines() if f]


def _map_files_to_nodes(adapter: KuzuAdapter, file_paths: list[str]) -> list[dict[str, Any]]:
    """Query graph for all symbols defined in the changed files."""
    rows = adapter.query(
        "MATCH (n:CodeNode) "
        "WHERE n.file_path IN $files "
        "AND n.kind IN ['Function', 'Class', 'Method'] "
        "RETURN n.id, n.name, n.kind, n.file_path, n.start_line "
        "ORDER BY n.file_path, n.start_line",
        {"files": file_paths},
    )
    return [{"id": r[0], "name": r[1], "kind": r[2], "file_path": r[3], "start_line": r[4]} for r in rows]


def _repo_from_file(file_path: str) -> str:
    """Classify a file path into a repo key."""
    if file_path.startswith("frontend/"):
        return "fe"
    return "be"


def format_detect_changes(
    adapter: KuzuAdapter,
    repo_path: str,
    ref: str | None,
    staleness_header: str,
    include_hints: bool = True,
    scope: ScopeType = None,
) -> str:
    """Map git diff to graph nodes showing which symbols changed.

    Args:
        adapter: KuzuAdapter for Cypher graph queries.
        repo_path: Path to the git repository root.
        ref: Git ref to diff against, or None for working tree changes.
        staleness_header: Pre-formatted staleness warning (may be empty).
        include_hints: Include the Next Steps hint section (default True).
        scope: Repo filter. "fe" keeps .ts/.tsx files, "be" keeps .py files,
            "cross" keeps nothing, None shows all partitioned by repo.

    Returns:
        Structured markdown with changed symbols grouped by file, plus
        unmapped changes footer and next-step hints.
    """
    parts: list[str] = []

    if staleness_header:
        parts.append(staleness_header)

    # Get all changed files from git
    try:
        all_changed = _get_changed_files(repo_path, ref)
    except BadRef as exc:
        return "\n".join([*parts, bad_ref_message(exc)])

    if not all_changed:
        parts.append("# Detected Changes\n")
        parts.append("No changes detected.\n")
        if include_hints:
            parts.append(detect_changes_hints(0, 0))
        return "\n".join(parts)

    # Separate graph-trackable files (.py and the TS/JS extensions) from others
    graph_files = [f for f in all_changed if any(f.endswith(ext) for ext in _GRAPH_EXTENSIONS)]
    non_graph_files = [f for f in all_changed if not any(f.endswith(ext) for ext in _GRAPH_EXTENSIONS)]

    # Apply scope filter to graph_files before mapping
    if scope == "fe":
        graph_files = [f for f in graph_files if f.endswith(_scope_extensions("fe"))]
    elif scope == "be":
        graph_files = [f for f in graph_files if f.endswith(_scope_extensions("be"))]
    elif scope == "cross":
        graph_files = []  # No changed files are cross-repo (flags are not files)

    # Map graph files to graph nodes
    nodes = _map_files_to_nodes(adapter, graph_files) if graph_files else []

    # Track which graph files have mapped symbols
    mapped_files: set[str] = {n["file_path"] for n in nodes}
    unmapped_graph_files = [f for f in graph_files if f not in mapped_files]
    unmapped_files = non_graph_files + unmapped_graph_files

    parts.append(f"# Detected Changes ({len(nodes)} symbols in {len(all_changed)} files)\n")

    if nodes:
        # Determine if repo partitioning is needed (unscoped, multi-repo)
        repos_present = {_repo_from_file(n["file_path"]) for n in nodes} if scope is None else set()
        partition_by_repo = scope is None and len(repos_present) > 1

        if partition_by_repo:
            # Group nodes by repo, then by file within each repo
            repo_nodes: dict[str, list[dict[str, Any]]] = {}
            for node in nodes:
                repo_nodes.setdefault(_repo_from_file(node["file_path"]), []).append(node)

            for repo_key in _REPO_ORDER:
                group = repo_nodes.get(repo_key)
                if not group:
                    continue
                label = _REPO_LABELS[repo_key]
                parts.append(f"## {label} ({len(group)} symbols)\n")
                by_file: dict[str, list[dict[str, Any]]] = {}
                for node in group:
                    by_file.setdefault(node["file_path"], []).append(node)
                for file_path in sorted(by_file):
                    parts.append(f"### {file_path}\n")
                    for n in by_file[file_path]:
                        ref_str = format_symbol_ref(n["name"], n["file_path"], n["start_line"])
                        parts.append(f"- {ref_str} ({n['kind']})")
                    parts.append("")
        else:
            # Group nodes by file_path
            by_file = {}
            for node in nodes:
                by_file.setdefault(node["file_path"], []).append(node)

            for file_path in sorted(by_file):
                parts.append(f"### {file_path}\n")
                for n in by_file[file_path]:
                    ref_str = format_symbol_ref(n["name"], n["file_path"], n["start_line"])
                    parts.append(f"- {ref_str} ({n['kind']})")
                parts.append("")
    else:
        parts.append("No symbols mapped to changed files.\n")

    # Unmapped changes footer
    if unmapped_files:
        parts.append(f"### Unmapped Changes: {len(unmapped_files)} files\n")
        for f in sorted(unmapped_files):
            parts.append(f"- {f}")
        parts.append("")

    # Next-step hints
    if include_hints:
        parts.append(detect_changes_hints(len(nodes), len(unmapped_files)))

    return "\n".join(parts)
