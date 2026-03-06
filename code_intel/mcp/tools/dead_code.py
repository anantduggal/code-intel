"""Dead-code tool implementation for the code-intelligence MCP server.

Lists unreachable symbols grouped into two tiers: Confirmed Dead (no inbound
edges and no exemption) and Possibly Dead (no inbound edges but has an
exemption flag such as entry point, test utility, or dynamic invocation).
"""

from __future__ import annotations

import json
from typing import Any

from code_intel.db import KuzuAdapter
from code_intel.mcp.formatting import format_symbol_ref
from code_intel.mcp.hints import dead_code_hints


def _query_dead_symbols(adapter: KuzuAdapter, path: str | None) -> list[dict[str, Any]]:
    """Query symbols with dead/suspected/deprecated status from the graph.

    Args:
        adapter: KuzuAdapter for Cypher queries.
        path: Optional file path prefix to scope the analysis.

    Returns:
        List of dicts with id, name, kind, file_path, start_line,
        dead_status, and dead_reason.
    """
    where_clause = "WHERE n.kind IN ['Function', 'Class', 'Method']"
    params: dict[str, Any] = {}
    if path:
        where_clause += " AND starts_with(n.file_path, $path)"
        params["path"] = path

    rows = adapter.query(
        f"MATCH (n:CodeNode) {where_clause} RETURN n.id, n.name, n.kind, n.file_path, n.start_line, n.metadata",
        params,
    )

    results: list[dict[str, Any]] = []
    for row in rows:
        metadata = json.loads(row[5]) if row[5] else {}
        dead_status = metadata.get("dead_status", "alive")
        if dead_status in ("dead", "suspected", "deprecated"):
            results.append(
                {
                    "id": row[0],
                    "name": row[1],
                    "kind": row[2],
                    "file_path": row[3],
                    "start_line": row[4],
                    "dead_status": dead_status,
                    "dead_reason": metadata.get("dead_reason", ""),
                }
            )
    return results


def format_dead_code(
    adapter: KuzuAdapter,
    path: str | None,
    staleness_header: str,
) -> str:
    """List unreachable symbols grouped by Confirmed Dead vs Possibly Dead.

    Args:
        adapter: KuzuAdapter for Cypher graph queries.
        path: Optional file path prefix to scope the analysis.
        staleness_header: Pre-formatted staleness warning (may be empty).

    Returns:
        Structured markdown with two-tier dead code listing and next-step hints.
    """
    parts: list[str] = []

    if staleness_header:
        parts.append(staleness_header)

    parts.append("# Dead Code Analysis\n")
    if path:
        parts.append(f"**Scope:** `{path}`\n")

    symbols = _query_dead_symbols(adapter, path)

    if not symbols:
        parts.append("No dead code detected.\n")
        parts.append(dead_code_hints(0, 0))
        return "\n".join(parts)

    # Split into two tiers
    confirmed: list[dict[str, Any]] = []
    possibly: list[dict[str, Any]] = []
    for sym in symbols:
        if sym["dead_status"] == "dead":
            confirmed.append(sym)
        else:
            possibly.append(sym)

    # Sort within each group by file_path
    confirmed.sort(key=lambda s: s["file_path"])
    possibly.sort(key=lambda s: s["file_path"])

    # Confirmed Dead section
    parts.append(f"## Confirmed Dead ({len(confirmed)})\n")
    if confirmed:
        for sym in confirmed:
            ref = format_symbol_ref(sym["name"], sym["file_path"], sym["start_line"])
            reason = f" -- {sym['dead_reason']}" if sym["dead_reason"] else ""
            parts.append(f"- {ref} ({sym['kind']}){reason}")
    else:
        parts.append("(none)")
    parts.append("")

    # Possibly Dead section
    parts.append(f"## Possibly Dead ({len(possibly)})\n")
    if possibly:
        for sym in possibly:
            ref = format_symbol_ref(sym["name"], sym["file_path"], sym["start_line"])
            reason = f" -- {sym['dead_reason']}" if sym["dead_reason"] else ""
            parts.append(f"- {ref} ({sym['kind']}){reason}")
    else:
        parts.append("(none)")
    parts.append("")

    # Next-step hints
    parts.append(dead_code_hints(len(confirmed), len(possibly)))

    return "\n".join(parts)
