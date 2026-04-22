"""Impact tool implementation for the code-intelligence MCP server.

Performs blast-radius analysis via Python-side BFS over reverse CALLS edges,
classifying affected symbols into three confidence tiers: WILL BREAK,
LIKELY AFFECTED, and MAY NEED TESTING.

BFS traversal and process lookup use batch Cypher queries (one per depth level
for BFS, one total for process associations) to avoid N+1 query patterns.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from code_intel.db import KuzuAdapter
from code_intel.mcp.formatting import format_symbol_ref
from code_intel.mcp.hints import impact_hints
from code_intel.mcp.scope import ScopeType, filter_results_by_scope

logger = logging.getLogger(__name__)

# Tier names in display order.
_TIER_WILL_BREAK = "WILL BREAK"
_TIER_LIKELY_AFFECTED = "LIKELY AFFECTED"
_TIER_MAY_NEED_TESTING = "MAY NEED TESTING"
_TIER_ORDER = [_TIER_WILL_BREAK, _TIER_LIKELY_AFFECTED, _TIER_MAY_NEED_TESTING]

# Cumulative confidence thresholds for tier classification.
_CUMULATIVE_WILL_BREAK_THRESHOLD = 0.7
_CUMULATIVE_LIKELY_AFFECTED_THRESHOLD = 0.3

# Maximum symbols displayed per tier before truncation.
_MAX_PER_TIER = 20


def format_impact(
    symbol_id: str,
    adapter: KuzuAdapter,
    max_depth: int,
    staleness_header: str,
    include_hints: bool = True,
    include: list[str] | None = None,
    scope: ScopeType = None,
) -> str:
    """Analyse the blast radius of changing a symbol.

    Args:
        symbol_id: The composite node ID (``file_path:name:kind``).
        adapter: KuzuAdapter for Cypher queries.
        max_depth: Maximum BFS depth (default 3).
        staleness_header: Pre-formatted staleness warning (may be empty).
        include_hints: Include the Next Steps hint section (default True).
        include: Sections to expand. None = compact summary with counts only.
            ``["all"]`` = full output. ``["will_break"]`` = expand only that tier.
            Valid tags: will_break, likely_affected, may_need_testing, processes, all.
        scope: Repo filter applied to BFS output (traversal crosses repos, display filters).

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

    # -- Batch BFS traversal + process grouping --
    start = time.perf_counter()
    tiers = _batch_bfs(adapter, symbol_id, max_depth)

    # Filter BFS output by scope (traverse all repos, filter display)
    if scope is not None:
        tiers = _filter_tiers_by_scope(tiers, scope)

    tier_processes = _batch_process_lookup(adapter, tiers)
    elapsed = time.perf_counter() - start
    logger.info(f"Impact BFS completed in {elapsed:.3f}s")

    all_process_names: set[str] = set()
    for procs in tier_processes.values():
        all_process_names.update(procs)

    # Determine expansion mode
    expand_all = include is not None and "all" in include
    expand = set(include or [])

    # Tag mapping: include tag -> tier display name
    _TAG_TO_TIER = {
        "will_break": _TIER_WILL_BREAK,
        "likely_affected": _TIER_LIKELY_AFFECTED,
        "may_need_testing": _TIER_MAY_NEED_TESTING,
    }

    # -- Format response --
    parts: list[str] = []

    if staleness_header:
        parts.append(staleness_header)

    parts.append(f"# Impact Analysis: {symbol_name}\n")

    # Summary line (always shown -- this IS the compact output)
    tier_counts = {t: len(tiers[t]) for t in _TIER_ORDER}
    total = sum(tier_counts.values())
    summary_parts = [f"**{total} symbols affected**"]
    for tier_name in _TIER_ORDER:
        count = tier_counts[tier_name]
        if count > 0:
            summary_parts.append(f"{count} {tier_name}")
    summary_parts.append(f"{len(all_process_names)} processes impacted")
    parts.append(" -- ".join(summary_parts))

    # Compact mode: show process names on summary
    if not expand_all and "processes" not in expand:
        if all_process_names:
            parts.append(f"Processes: {', '.join(sorted(all_process_names))}")
    parts.append("")

    # Tier sections (only expanded when requested)
    for tier_name in _TIER_ORDER:
        # Find matching tag for this tier
        tier_tag = next((tag for tag, tn in _TAG_TO_TIER.items() if tn == tier_name), None)
        should_expand_tier = expand_all or (tier_tag is not None and tier_tag in expand)

        if not should_expand_tier:
            continue

        symbols = tiers[tier_name]
        parts.append(f"## {tier_name} ({len(symbols)})\n")
        if symbols:
            displayed = symbols[:_MAX_PER_TIER]
            for sym in displayed:
                ref = format_symbol_ref(sym["name"], sym["file_path"], sym["start_line"])
                parts.append(f"- {ref} (depth: {sym['depth']}, path_confidence: {sym['path_confidence']:.2f})")
            if len(symbols) > _MAX_PER_TIER:
                parts.append(f"- ...and {len(symbols) - _MAX_PER_TIER} more")
        else:
            parts.append("(none)")

        # Per-tier process details
        if expand_all or "processes" in expand:
            procs = tier_processes[tier_name]
            if procs:
                parts.append(f"\n**Affected processes:** {', '.join(procs)}")
        parts.append("")

    # Full process details section when processes tag used without tier expansion
    if "processes" in expand and not expand_all:
        # Show per-tier process breakdown if not already shown via tier expansion
        any_tier_expanded = any(
            (tag in expand) for tag in _TAG_TO_TIER
        )
        if not any_tier_expanded:
            for tier_name in _TIER_ORDER:
                procs = tier_processes[tier_name]
                if procs:
                    parts.append(f"**Affected processes ({tier_name}):** {', '.join(procs)}")
            parts.append("")

    # Next-step hints
    if include_hints:
        parts.append(impact_hints(total, tier_counts))

    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Batch query helpers
# ---------------------------------------------------------------------------


def _batch_query_callers(adapter: KuzuAdapter, target_ids: list[str]) -> list[dict[str, Any]]:
    """Query direct callers of multiple symbols in a single batch Cypher query.

    Args:
        adapter: KuzuAdapter for Cypher queries.
        target_ids: List of symbol IDs to find callers for.

    Returns:
        List of caller dicts with keys: id, name, kind, file_path, start_line,
        confidence (edge-level), target_id (which target this caller calls).
    """
    if not target_ids:
        return []
    rows = adapter.query(
        "MATCH (caller:CodeNode)-[r:CodeRelation]->(target:CodeNode) "
        "WHERE target.id IN $target_ids AND r.type = 'CALLS' "
        "RETURN caller.id, caller.name, caller.kind, caller.file_path, caller.start_line, "
        "r.confidence, target.id",
        {"target_ids": target_ids},
    )
    return [
        {
            "id": r[0],
            "name": r[1],
            "kind": r[2],
            "file_path": r[3],
            "start_line": r[4],
            "confidence": r[5],
            "target_id": r[6],
        }
        for r in rows
    ]


def _batch_query_processes(adapter: KuzuAdapter, symbol_ids: list[str]) -> dict[str, list[str]]:
    """Query process associations for multiple symbols in a single batch Cypher query.

    Args:
        adapter: KuzuAdapter for Cypher queries.
        symbol_ids: List of symbol IDs to find process associations for.

    Returns:
        Mapping of symbol_id -> list of process names.
    """
    if not symbol_ids:
        return {}
    rows = adapter.query(
        "MATCH (sym:CodeNode)-[r:CodeRelation]->(proc:CodeNode) "
        "WHERE sym.id IN $symbol_ids AND r.type = 'STEP_IN_PROCESS' "
        "RETURN sym.id, proc.name",
        {"symbol_ids": symbol_ids},
    )
    result: dict[str, list[str]] = {}
    for row in rows:
        sym_id, proc_name = row[0], row[1]
        result.setdefault(sym_id, []).append(proc_name)
    return result


# ---------------------------------------------------------------------------
# Extracted BFS and process lookup (importable by Phase 32 diff_impact)
# ---------------------------------------------------------------------------


def _batch_bfs(
    adapter: KuzuAdapter, symbol_id: str, max_depth: int
) -> dict[str, list[dict[str, Any]]]:
    """Perform BFS over reverse CALLS edges, classifying callers into tiers.

    Uses one batch Cypher query per depth level instead of per-node queries,
    reducing query count from O(N) to O(depth).

    Cumulative path confidence is the product of edge confidences along each
    BFS path.  Multi-path resolution picks the max cumulative confidence
    (optimistic -- strongest evidence wins).

    Designed for reuse by Phase 32's diff_impact tool.

    Args:
        adapter: KuzuAdapter for Cypher queries.
        symbol_id: Root symbol ID to start BFS from.
        max_depth: Maximum BFS depth.

    Returns:
        Dict mapping tier names to lists of caller dicts (with ``depth`` and
        ``path_confidence`` fields).
    """
    tiers: dict[str, list[dict[str, Any]]] = {t: [] for t in _TIER_ORDER}
    visited: set[str] = {symbol_id}
    current_level: set[str] = {symbol_id}
    cumulative_conf: dict[str, float] = {symbol_id: 1.0}
    # Track tier placement for multi-path upgrades: caller_id -> (tier, index)
    tier_placement: dict[str, tuple[str, int]] = {}

    for depth in range(1, max_depth + 1):
        callers = _batch_query_callers(adapter, list(current_level))
        next_level: set[str] = set()

        # First pass: compute best cumulative per unique caller_id at this level
        best_cumulative: dict[str, float] = {}
        caller_data: dict[str, dict[str, Any]] = {}
        for caller in callers:
            caller_id = caller["id"]
            parent_id = caller["target_id"]
            parent_cumulative = cumulative_conf.get(parent_id, 1.0)
            child_cumulative = parent_cumulative * caller["confidence"]

            if caller_id not in best_cumulative or child_cumulative > best_cumulative[caller_id]:
                best_cumulative[caller_id] = child_cumulative
                caller_data[caller_id] = caller

        # Second pass: classify and handle multi-path upgrades
        for caller_id, child_cumulative in best_cumulative.items():
            if caller_id in visited:
                # Multi-path upgrade: check if new path has higher cumulative
                if child_cumulative > cumulative_conf.get(caller_id, 0.0):
                    cumulative_conf[caller_id] = child_cumulative
                    new_tier = _classify_tier(child_cumulative)
                    if caller_id in tier_placement:
                        old_tier, old_idx = tier_placement[caller_id]
                        if old_tier != new_tier:
                            # Remove from old tier and add to new
                            tiers[old_tier][old_idx] = None  # type: ignore[assignment]
                            caller = caller_data[caller_id]
                            sym_dict = {
                                "id": caller["id"],
                                "name": caller["name"],
                                "kind": caller["kind"],
                                "file_path": caller["file_path"],
                                "start_line": caller["start_line"],
                                "depth": tiers[old_tier] and depth,  # keep original depth concept
                                "path_confidence": child_cumulative,
                            }
                            tier_placement[caller_id] = (new_tier, len(tiers[new_tier]))
                            tiers[new_tier].append(sym_dict)
                continue

            visited.add(caller_id)
            cumulative_conf[caller_id] = child_cumulative

            tier = _classify_tier(child_cumulative)
            caller = caller_data[caller_id]
            sym_dict = {
                "id": caller["id"],
                "name": caller["name"],
                "kind": caller["kind"],
                "file_path": caller["file_path"],
                "start_line": caller["start_line"],
                "depth": depth,
                "path_confidence": child_cumulative,
            }
            tier_placement[caller_id] = (tier, len(tiers[tier]))
            tiers[tier].append(sym_dict)
            next_level.add(caller_id)

        current_level = next_level
        if not current_level:
            break

    # Clean up None entries from multi-path upgrades
    for tier_name in _TIER_ORDER:
        tiers[tier_name] = [s for s in tiers[tier_name] if s is not None]

    return tiers


def _batch_process_lookup(
    adapter: KuzuAdapter, tiers: dict[str, list[dict[str, Any]]]
) -> dict[str, list[str]]:
    """Look up process associations for all symbols across all tiers in one query.

    Designed for reuse by Phase 32's diff_impact tool.

    Args:
        adapter: KuzuAdapter for Cypher queries.
        tiers: Dict mapping tier names to lists of caller dicts (from ``_batch_bfs``).

    Returns:
        Dict mapping tier names to sorted lists of process names.
    """
    # Collect all symbol IDs across all tiers
    all_symbol_ids: list[str] = []
    for tier_name in _TIER_ORDER:
        for sym in tiers[tier_name]:
            all_symbol_ids.append(sym["id"])

    # Single batch query for all process associations
    sym_to_procs = _batch_query_processes(adapter, all_symbol_ids)

    # Reconstruct per-tier process name sets
    tier_processes: dict[str, list[str]] = {}
    for tier_name in _TIER_ORDER:
        tier_procs: set[str] = set()
        for sym in tiers[tier_name]:
            tier_procs.update(sym_to_procs.get(sym["id"], []))
        tier_processes[tier_name] = sorted(tier_procs)

    return tier_processes


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _classify_tier(cumulative_confidence: float) -> str:
    """Classify a symbol into an impact tier based on cumulative path confidence."""
    if cumulative_confidence >= _CUMULATIVE_WILL_BREAK_THRESHOLD:
        return _TIER_WILL_BREAK
    if cumulative_confidence >= _CUMULATIVE_LIKELY_AFFECTED_THRESHOLD:
        return _TIER_LIKELY_AFFECTED
    return _TIER_MAY_NEED_TESTING


def _filter_tiers_by_scope(
    tiers: dict[str, list[dict[str, Any]]],
    scope: ScopeType,
) -> dict[str, list[dict[str, Any]]]:
    """Filter BFS tier results by scope using node_id prefix convention.

    Traversal crosses repos but display only shows matching scope.
    """
    filtered: dict[str, list[dict[str, Any]]] = {}
    for tier_name in _TIER_ORDER:
        filtered[tier_name] = filter_results_by_scope(tiers[tier_name], scope, node_id_attr="id")
    return filtered
