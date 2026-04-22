"""Dead-code tool implementation for the code-intelligence MCP server.

Lists unreachable symbols grouped into two tiers: Confirmed Dead (no inbound
edges and no exemption) and Possibly Dead (no inbound edges but has an
exemption flag such as entry point, test utility, or dynamic invocation).
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

from code_intel.db import KuzuAdapter
from code_intel.mcp.formatting import format_symbol_ref
from code_intel.mcp.hints import dead_code_hints
from code_intel.mcp.scope import ScopeType, build_scope_clause

logger = logging.getLogger(__name__)


def _query_dead_symbols(
    adapter: KuzuAdapter, path: str | None, scope: ScopeType = None
) -> list[dict[str, Any]]:
    """Query symbols with dead/suspected/deprecated status from the graph.

    Args:
        adapter: KuzuAdapter for Cypher queries.
        path: Optional file path prefix to scope the analysis.
        scope: Repo filter injected as Cypher WHERE clause.

    Returns:
        List of dicts with id, name, kind, file_path, start_line,
        dead_status, dead_reason, and dead_detail.
    """
    where_clause = "WHERE n.kind IN ['Function', 'Class', 'Method']"
    where_clause += " AND n.metadata CONTAINS '\"dead_reason\"'"
    params: dict[str, Any] = {}
    if path:
        where_clause += " AND starts_with(n.file_path, $path)"
        params["path"] = path
    scope_clause, scope_params = build_scope_clause("n", scope)
    where_clause += scope_clause
    params.update(scope_params)

    start = time.perf_counter()
    rows = adapter.query(
        f"MATCH (n:CodeNode) {where_clause} RETURN n.id, n.name, n.kind, n.file_path, n.start_line, n.metadata",
        params,
    )
    elapsed = time.perf_counter() - start
    logger.info("Dead code query returned %d rows in %.3fs", len(rows), elapsed)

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
                    "dead_detail": metadata.get("dead_detail", ""),
                }
            )
    return results


def format_dead_code(
    adapter: KuzuAdapter,
    path: str | None,
    staleness_header: str,
    include_hints: bool = True,
    include: list[str] | None = None,
    scope: ScopeType = None,
) -> str:
    """List unreachable symbols grouped by Confirmed Dead vs Possibly Dead.

    Args:
        adapter: KuzuAdapter for Cypher graph queries.
        path: Optional file path prefix to scope the analysis.
        staleness_header: Pre-formatted staleness warning (may be empty).
        include_hints: Include the Next Steps hint section (default True).
        include: Sections to expand. None = compact counts only.
            ``["all"]`` = full output. ``["confirmed"]`` = expand only confirmed.
            Valid tags: confirmed, possibly_dead, all.
        scope: Repo filter injected into Cypher WHERE clause via build_scope_clause.

    Returns:
        Structured markdown with two-tier dead code listing and next-step hints.
    """
    parts: list[str] = []

    if staleness_header:
        parts.append(staleness_header)

    parts.append("# Dead Code Analysis\n")
    if path:
        parts.append(f"**Scope:** `{path}`\n")

    symbols = _query_dead_symbols(adapter, path, scope=scope)

    if not symbols:
        parts.append("No dead code detected.\n")
        if include_hints:
            parts.append(dead_code_hints(0, 0))
        return "\n".join(parts)

    # Determine expansion mode
    expand_all = include is not None and "all" in include
    expand = set(include or [])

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

    # Compact mode: single summary line
    if not expand_all and "confirmed" not in expand and "possibly_dead" not in expand:
        parts.append(f"Confirmed: {len(confirmed)} | Possibly dead: {len(possibly)}")
        parts.append("")
    else:
        # Confirmed Dead section
        if expand_all or "confirmed" in expand:
            parts.append(f"## Confirmed Dead ({len(confirmed)})\n")
            if confirmed:
                for sym in confirmed:
                    ref = format_symbol_ref(sym["name"], sym["file_path"], sym["start_line"])
                    detail = f" [{sym['dead_detail']}]" if sym.get("dead_detail") else ""
                    reason = f" -- {sym['dead_reason']}" if sym["dead_reason"] else ""
                    parts.append(f"- {ref} ({sym['kind']}){detail}{reason}")
            else:
                parts.append("(none)")
            parts.append("")

        # Possibly Dead section
        if expand_all or "possibly_dead" in expand:
            parts.append(f"## Possibly Dead ({len(possibly)})\n")
            if possibly:
                for sym in possibly:
                    ref = format_symbol_ref(sym["name"], sym["file_path"], sym["start_line"])
                    detail = f" [{sym['dead_detail']}]" if sym.get("dead_detail") else ""
                    reason = f" -- {sym['dead_reason']}" if sym["dead_reason"] else ""
                    parts.append(f"- {ref} ({sym['kind']}){detail}{reason}")
            else:
                parts.append("(none)")
            parts.append("")

    # Next-step hints
    if include_hints:
        parts.append(dead_code_hints(len(confirmed), len(possibly)))

    return "\n".join(parts)
