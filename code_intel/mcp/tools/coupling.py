"""Coupling tool implementation for the code-intelligence MCP server.

Shows files that historically change together with a given file, based on
COUPLED_WITH edges in the knowledge graph.  Displays co-change pairs with
Jaccard scores in a markdown table.
"""

from __future__ import annotations

import json
from typing import Any

from code_intel.db import KuzuAdapter
from code_intel.mcp.formatting import format_symbol_table
from code_intel.mcp.hints import coupling_hints
from code_intel.mcp.scope import ScopeType, build_scope_clause


def _query_coupling(
    adapter: KuzuAdapter, file_path: str, scope: ScopeType = None
) -> list[dict[str, Any]]:
    """Get files coupled with the given file, sorted by score descending.

    Args:
        adapter: KuzuAdapter for Cypher queries.
        file_path: The file to find coupling partners for.
        scope: When set, both nodes must match the scope (same-repo coupling only).

    Returns:
        List of dicts with other_file, score, co_change_count, sample_commits.
    """
    scope_clause_a, scope_params_a = build_scope_clause("a", scope, param_name="scope_a")
    scope_clause_b, scope_params_b = build_scope_clause("b", scope, param_name="scope_b")
    query_str = (
        "MATCH (a:CodeNode)-[r:CodeRelation]->(b:CodeNode) "
        f"WHERE r.type = 'COUPLED_WITH' AND (a.file_path = $fp OR b.file_path = $fp)"
        f"{scope_clause_a}{scope_clause_b} "
        "RETURN a.file_path, b.file_path, r.confidence, r.metadata "
        "ORDER BY r.confidence DESC"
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
    adapter: KuzuAdapter,
    file_path: str,
    staleness_header: str,
    include_hints: bool = True,
    scope: ScopeType = None,
) -> str:
    """Show files that historically change together with the given file.

    Args:
        adapter: KuzuAdapter for Cypher graph queries.
        file_path: The file to analyze coupling for.
        staleness_header: Pre-formatted staleness warning (may be empty).
        include_hints: Include the Next Steps hint section (default True).
        scope: Repo filter -- both coupled files must match scope when set.

    Returns:
        Structured markdown with coupling table and next-step hints.
    """
    parts: list[str] = []

    if staleness_header:
        parts.append(staleness_header)

    parts.append(f"# Change Coupling: {file_path}\n")

    # Check if file exists in graph
    file_rows = adapter.query(
        "MATCH (n:CodeNode) WHERE n.file_path = $fp RETURN count(n)",
        {"fp": file_path},
    )
    file_count = int(file_rows[0][0]) if file_rows else 0
    if file_count == 0:
        parts.append(f"File `{file_path}` not found in the graph.\n")
        if include_hints:
            parts.append(coupling_hints(0, None))
        return "\n".join(parts)

    pairs = _query_coupling(adapter, file_path, scope=scope)

    if not pairs:
        parts.append("No coupling data found for this file.\n")
        if include_hints:
            parts.append(coupling_hints(0, None))
        return "\n".join(parts)

    # Build markdown table
    headers = ["File", "Score", "Co-changes", "Recent Commits"]
    table_rows: list[list[Any]] = []
    for p in pairs:
        commits_str = ", ".join(p["sample_commits"][:3]) if p["sample_commits"] else "-"
        table_rows.append(
            [
                p["other_file"],
                f"{p['score']:.3f}",
                str(p["co_change_count"]),
                commits_str,
            ]
        )

    parts.append(format_symbol_table(table_rows, headers))
    parts.append("")

    # Next-step hints
    if include_hints:
        top_score = pairs[0]["score"] if pairs else None
        parts.append(coupling_hints(len(pairs), top_score))

    return "\n".join(parts)
