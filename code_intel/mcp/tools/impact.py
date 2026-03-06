"""Impact tool implementation for the code-intelligence MCP server.

Performs blast-radius analysis via Python-side BFS over reverse CALLS edges,
classifying affected symbols into three confidence tiers: WILL BREAK,
LIKELY AFFECTED, and MAY NEED TESTING.
"""

from __future__ import annotations

from typing import Any

from code_intel.db import KuzuAdapter
from code_intel.mcp.formatting import format_symbol_ref
from code_intel.mcp.hints import impact_hints

# Tier names in display order.
_TIER_WILL_BREAK = "WILL BREAK"
_TIER_LIKELY_AFFECTED = "LIKELY AFFECTED"
_TIER_MAY_NEED_TESTING = "MAY NEED TESTING"
_TIER_ORDER = [_TIER_WILL_BREAK, _TIER_LIKELY_AFFECTED, _TIER_MAY_NEED_TESTING]

# Maximum symbols displayed per tier before truncation.
_MAX_PER_TIER = 20


def format_impact(
    symbol_id: str,
    adapter: KuzuAdapter,
    max_depth: int,
    staleness_header: str,
) -> str:
    """Analyse the blast radius of changing a symbol.

    Args:
        symbol_id: The composite node ID (``file_path:name:kind``).
        adapter: KuzuAdapter for Cypher queries.
        max_depth: Maximum BFS depth (default 3).
        staleness_header: Pre-formatted staleness warning (may be empty).

    Returns:
        Structured markdown with tiered impact classification and affected
        processes.
    """
    row = adapter.find_node(symbol_id)
    if row is None:
        return (
            staleness_header
            + "## Symbol Not Found\n\n"
            + f"No symbol with ID `{symbol_id}` exists in the graph.\n\n"
            + "Run **query** first to search for valid symbol IDs."
        )

    symbol_name = row[1]  # name column

    # -- BFS traversal --
    tiers: dict[str, list[dict[str, Any]]] = {t: [] for t in _TIER_ORDER}
    visited: set[str] = {symbol_id}
    current_level: set[str] = {symbol_id}

    for depth in range(1, max_depth + 1):
        next_level: set[str] = set()
        for target_id in current_level:
            callers = _query_callers(adapter, target_id)
            for caller in callers:
                caller_id = caller["id"]
                if caller_id in visited:
                    continue
                visited.add(caller_id)

                confidence = caller["confidence"]
                tier = _classify_tier(depth, confidence)
                tiers[tier].append({**caller, "depth": depth})
                next_level.add(caller_id)

        current_level = next_level
        if not current_level:
            break

    # -- Process grouping per tier --
    tier_processes: dict[str, list[str]] = {}
    all_process_names: set[str] = set()
    for tier_name in _TIER_ORDER:
        tier_procs: set[str] = set()
        for sym in tiers[tier_name]:
            procs = _query_processes_for_symbol(adapter, sym["id"])
            tier_procs.update(procs)
        tier_processes[tier_name] = sorted(tier_procs)
        all_process_names.update(tier_procs)

    # -- Format response --
    parts: list[str] = []

    if staleness_header:
        parts.append(staleness_header)

    parts.append(f"# Impact Analysis: {symbol_name}\n")

    # Summary line
    tier_counts = {t: len(tiers[t]) for t in _TIER_ORDER}
    total = sum(tier_counts.values())
    summary_parts = [f"**{total} symbols affected**"]
    for tier_name in _TIER_ORDER:
        count = tier_counts[tier_name]
        if count > 0:
            summary_parts.append(f"{count} {tier_name}")
    summary_parts.append(f"{len(all_process_names)} processes impacted")
    parts.append(" -- ".join(summary_parts))
    parts.append("")

    # Tier sections
    for tier_name in _TIER_ORDER:
        symbols = tiers[tier_name]
        parts.append(f"## {tier_name} ({len(symbols)})\n")
        if symbols:
            displayed = symbols[:_MAX_PER_TIER]
            for sym in displayed:
                ref = format_symbol_ref(sym["name"], sym["file_path"], sym["start_line"])
                parts.append(f"- {ref} (depth: {sym['depth']}, confidence: {sym['confidence']:.1f})")
            if len(symbols) > _MAX_PER_TIER:
                parts.append(f"- ...and {len(symbols) - _MAX_PER_TIER} more")
        else:
            parts.append("(none)")

        procs = tier_processes[tier_name]
        if procs:
            parts.append(f"\n**Affected processes:** {', '.join(procs)}")
        parts.append("")

    # Next-step hints
    parts.append(impact_hints(total, tier_counts))

    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _classify_tier(depth: int, confidence: float) -> str:
    """Classify a symbol into an impact tier based on depth and confidence."""
    if depth == 1 and confidence >= 0.8:
        return _TIER_WILL_BREAK
    if depth <= 2 or confidence >= 0.5:
        return _TIER_LIKELY_AFFECTED
    return _TIER_MAY_NEED_TESTING


def _query_callers(adapter: KuzuAdapter, target_id: str) -> list[dict[str, Any]]:
    """Query direct callers (reverse CALLS edges) of a symbol."""
    rows = adapter.query(
        "MATCH (caller:CodeNode)-[r:CodeRelation]->(target:CodeNode) "
        "WHERE target.id = $target_id AND r.type = 'CALLS' "
        "RETURN caller.id, caller.name, caller.kind, caller.file_path, caller.start_line, r.confidence",
        {"target_id": target_id},
    )
    return [
        {
            "id": r[0],
            "name": r[1],
            "kind": r[2],
            "file_path": r[3],
            "start_line": r[4],
            "confidence": r[5],
        }
        for r in rows
    ]


def _query_processes_for_symbol(adapter: KuzuAdapter, symbol_id: str) -> list[str]:
    """Return process names associated with a symbol."""
    rows = adapter.query(
        "MATCH (sym:CodeNode)-[r:CodeRelation]->(proc:CodeNode) WHERE sym.id = $symbol_id AND r.type = 'STEP_IN_PROCESS' RETURN proc.name",
        {"symbol_id": symbol_id},
    )
    return [r[0] for r in rows]
