"""Coupling tool implementation for the code-intelligence MCP server.

Shows files that historically change together with a given file, based on
COUPLED_WITH edges in the knowledge graph.  Displays co-change pairs with
Jaccard scores in a markdown table.
"""

from __future__ import annotations

import json
from typing import Any

from code_intel.db import LINKS, GraphStore
from code_intel.mcp.formatting import format_symbol_table
from code_intel.mcp.hints import coupling_hints
from code_intel.mcp.scope import ScopeType, build_scope_clause

#: The columns of the coupling table.
_HEADERS = ["File", "Score", "Co-changes", "Recent Commits"]


def _query_coupling(
    adapter: GraphStore, file_path: str, scope: ScopeType = None
) -> list[dict[str, Any]]:
    """Get files coupled with the given file, sorted by score descending.

    Args:
        adapter: The stored graph.
        file_path: The file to find coupling partners for.
        scope: When set, both nodes must match the scope (same-repo coupling only).

    Returns:
        List of dicts with other_file, score, co_change_count, sample_commits.
    """
    scope_clause_a, scope_params_a = build_scope_clause("a", scope, param_name="scope_a")
    scope_clause_b, scope_params_b = build_scope_clause("b", scope, param_name="scope_b")
    pairs = (
        "SELECT a.file_path AS one, b.file_path AS other, r.confidence AS confidence, r.metadata "
        f"FROM {LINKS} WHERE r.type = 'COUPLED_WITH'{scope_clause_a}{scope_clause_b}"
    )
    # two questions, not an OR: that would read every link
    query_str = (
        f"SELECT * FROM ({pairs} AND a.file_path = :fp UNION {pairs} AND b.file_path = :fp) "
        "ORDER BY confidence IS NOT NULL, confidence DESC, one, other"
    )
    params: dict[str, Any] = {"fp": file_path}
    params.update(scope_params_a)
    params.update(scope_params_b)
    rows = adapter.query(query_str, params)

    seen: set[tuple[str, str]] = set()
    results: list[dict[str, Any]] = []
    for r in rows:
        file_a, file_b = r[0], r[1]
        pair = tuple(sorted([file_a, file_b]))
        if pair in seen:
            continue
        seen.add(pair)

        other_file = file_b if file_a == file_path else file_a
        metadata = json.loads(r[3]) if r[3] else {}
        results.append(
            {
                "other_file": other_file,
                "score": r[2],
                "co_change_count": metadata.get("co_change_count", 0),
                "sample_commits": metadata.get("sample_commits", []),
            }
        )
    return results


def format_coupling(
    adapter: GraphStore,
    file_path: str,
    staleness_header: str,
    include_hints: bool = True,
    scope: ScopeType = None,
) -> str:
    """Show files that historically change together with the given file.

    Args:
        adapter: The stored graph.
        file_path: The file to analyze coupling for.
        staleness_header: Pre-formatted staleness warning (may be empty).
        include_hints: Include the Next Steps hint section (default True).
        scope: Repo filter -- both coupled files must match scope when set.

    Returns:
        Structured markdown with coupling table and next-step hints.
    """
    parts = [staleness_header] if staleness_header else []
    parts.append(f"# Change Coupling: {file_path}\n")
    if not _file_in_graph(adapter, file_path):
        return _without_pairs(parts, f"File `{file_path}` not found in the graph.\n", include_hints)
    pairs = _query_coupling(adapter, file_path, scope=scope)
    if not pairs:
        return _without_pairs(parts, "No coupling data found for this file.\n", include_hints)
    parts.append(format_symbol_table([_table_row(p) for p in pairs], _HEADERS))
    parts.append("")
    if include_hints:
        parts.append(coupling_hints(len(pairs), pairs[0]["score"]))
    return "\n".join(parts)


def _file_in_graph(adapter: GraphStore, file_path: str) -> bool:
    """Whether the graph has a node whose file_path is exactly ``file_path`` (a non-zero count)."""
    rows = adapter.query("SELECT count(*) FROM CodeNode WHERE file_path = :fp", {"fp": file_path})
    return (int(rows[0][0]) if rows else 0) != 0


def _without_pairs(parts: list[str], message: str, include_hints: bool) -> str:
    """The reply when there is no table: appends ``message`` (and the no-coupling hints, if asked for) to ``parts`` and
    joins them."""
    parts.append(message)
    if include_hints:
        parts.append(coupling_hints(0, None))
    return "\n".join(parts)


def _table_row(pair: dict[str, Any]) -> list[str]:
    """One coupled file as a row: its path, score, co-change count, and the first three of its sample commits as stored
    ("-" when it has none)."""
    commits = ", ".join(pair["sample_commits"][:3]) if pair["sample_commits"] else "-"
    return [pair["other_file"], f"{pair['score']:.3f}", str(pair["co_change_count"]), commits]
