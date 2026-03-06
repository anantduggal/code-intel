"""Detect-changes tool implementation for the code-intelligence MCP server.

Maps git diff output to graph symbols, showing which functions, classes, and
methods are affected by recent code changes.  Changed files with no mapped
symbols are reported as unmapped changes.
"""

from __future__ import annotations

import subprocess
from typing import Any

from code_intel.db import KuzuAdapter
from code_intel.mcp.formatting import format_symbol_ref
from code_intel.mcp.hints import detect_changes_hints


def _get_changed_files(repo_path: str, ref: str | None) -> list[str]:
    """Get list of changed file paths from git diff.

    Args:
        repo_path: Path to the git repository root.
        ref: Git ref to diff against (commit SHA, branch, range).
            If None, diffs staged+unstaged working tree against HEAD.

    Returns:
        List of changed file paths (all files, not just Python).
    """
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


def format_detect_changes(
    adapter: KuzuAdapter,
    repo_path: str,
    ref: str | None,
    staleness_header: str,
) -> str:
    """Map git diff to graph nodes showing which symbols changed.

    Args:
        adapter: KuzuAdapter for Cypher graph queries.
        repo_path: Path to the git repository root.
        ref: Git ref to diff against, or None for working tree changes.
        staleness_header: Pre-formatted staleness warning (may be empty).

    Returns:
        Structured markdown with changed symbols grouped by file, plus
        unmapped changes footer and next-step hints.
    """
    parts: list[str] = []

    if staleness_header:
        parts.append(staleness_header)

    # Get all changed files from git
    all_changed = _get_changed_files(repo_path, ref)

    if not all_changed:
        parts.append("# Detected Changes\n")
        parts.append("No changes detected.\n")
        parts.append(detect_changes_hints(0, 0))
        return "\n".join(parts)

    # Separate Python files for graph lookup
    py_files = [f for f in all_changed if f.endswith(".py")]
    non_py_files = [f for f in all_changed if not f.endswith(".py")]

    # Map Python files to graph nodes
    nodes = _map_files_to_nodes(adapter, py_files) if py_files else []

    # Track which Python files have mapped symbols
    mapped_py_files: set[str] = {n["file_path"] for n in nodes}
    unmapped_py_files = [f for f in py_files if f not in mapped_py_files]
    unmapped_files = non_py_files + unmapped_py_files

    parts.append(f"# Detected Changes ({len(nodes)} symbols in {len(all_changed)} files)\n")

    if nodes:
        # Group nodes by file_path
        by_file: dict[str, list[dict[str, Any]]] = {}
        for node in nodes:
            by_file.setdefault(node["file_path"], []).append(node)

        for file_path in sorted(by_file):
            parts.append(f"### {file_path}\n")
            for n in by_file[file_path]:
                ref_str = format_symbol_ref(n["name"], n["file_path"], n["start_line"])
                parts.append(f"- {ref_str} ({n['kind']})")
            parts.append("")
    else:
        parts.append("No Python symbols mapped to changed files.\n")

    # Unmapped changes footer
    if unmapped_files:
        parts.append(f"### Unmapped Changes: {len(unmapped_files)} files\n")
        for f in sorted(unmapped_files):
            parts.append(f"- {f}")
        parts.append("")

    # Next-step hints
    parts.append(detect_changes_hints(len(nodes), len(unmapped_files)))

    return "\n".join(parts)
