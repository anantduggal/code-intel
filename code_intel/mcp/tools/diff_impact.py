"""Diff impact tool implementation for the code-intelligence MCP server.

Composes existing detect_changes and impact primitives into a single-call
blast radius analysis for all changed symbols in a git diff.  One call:
git ref in, full blast radius out.

Eliminates the multi-step "detect_changes -> impact x N" workflow that
LLM agents currently must orchestrate.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from code_intel.db import KuzuAdapter
from code_intel.gitref import BadRef, bad_ref_message
from code_intel.mcp.formatting import format_symbol_ref
from code_intel.mcp.hints import diff_impact_hints
from code_intel.mcp.scope import ScopeType
from code_intel.mcp.tools.detect_changes import _GRAPH_EXTENSIONS, _get_changed_files, _map_files_to_nodes
from code_intel.mcp.tools.impact import (
    _TIER_LIKELY_AFFECTED,
    _TIER_MAY_NEED_TESTING,
    _TIER_ORDER,
    _TIER_WILL_BREAK,
    _batch_bfs,
    _batch_process_lookup,
    _filter_tiers_by_scope,
)

logger = logging.getLogger(__name__)

# Tier severity ordering for dedup (higher = more severe).
_TIER_SEVERITY: dict[str, int] = {
    _TIER_MAY_NEED_TESTING: 0,
    _TIER_LIKELY_AFFECTED: 1,
    _TIER_WILL_BREAK: 2,
}

# Maximum changed symbols to analyse before capping.
_MAX_CHANGED_SYMBOLS = 25


# ---------------------------------------------------------------------------
# Merge / dedup helpers
# ---------------------------------------------------------------------------


def _merge_bfs_results(
    per_symbol_tiers: dict[str, dict[str, list[dict[str, Any]]]],
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, set[str]]]:
    """Merge multiple BFS tier dicts into one, keeping highest severity per symbol.

    Args:
        per_symbol_tiers: Mapping of root_symbol_id -> tier dict from ``_batch_bfs``.

    Returns:
        Tuple of (merged_tiers, root_map).
        - merged_tiers: dict mapping tier names to lists of symbol dicts.
        - root_map: dict mapping affected symbol_id to set of root symbol_ids
          that caused it to appear.
    """
    # Track: symbol_id -> {sym dict, tier name, root set}
    merged: dict[str, dict[str, Any]] = {}

    for root_id, tiers in per_symbol_tiers.items():
        for tier_name, symbols in tiers.items():
            for sym in symbols:
                sym_id = sym["id"]
                existing = merged.get(sym_id)
                if existing is None:
                    merged[sym_id] = {
                        "sym": sym,
                        "tier": tier_name,
                        "roots": {root_id},
                    }
                else:
                    existing["roots"].add(root_id)
                    if _TIER_SEVERITY[tier_name] > _TIER_SEVERITY[existing["tier"]]:
                        existing["tier"] = tier_name
                        existing["sym"] = sym  # keep the higher-severity entry data

    # Reconstruct tier dict and root map
    result: dict[str, list[dict[str, Any]]] = {t: [] for t in _TIER_ORDER}
    root_map: dict[str, set[str]] = {}

    for entry in merged.values():
        result[entry["tier"]].append(entry["sym"])
        root_map[entry["sym"]["id"]] = entry["roots"]

    return result, root_map


def _rank_symbols_by_callers(
    adapter: KuzuAdapter, symbol_ids: list[str],
) -> list[tuple[str, int]]:
    """Rank symbols by inbound CALLS edge count (descending).

    Symbols with 0 inbound callers are appended at end with count 0.

    Args:
        adapter: KuzuAdapter for Cypher queries.
        symbol_ids: List of symbol IDs to rank.

    Returns:
        List of (symbol_id, caller_count) tuples ordered by caller_count desc, then by symbol id.
    """
    rows = adapter.query(
        "MATCH (caller:CodeNode)-[r:CodeRelation]->(target:CodeNode) "
        "WHERE target.id IN $ids AND r.type = 'CALLS' "
        "RETURN target.id, count(caller) AS caller_count",
        {"ids": symbol_ids},
    )
    counts = {r[0]: r[1] for r in rows}
    # Symbols with 0 callers have no row and rank last. Ties go by id: the cut at _MAX_CHANGED_SYMBOLS must not
    # depend on the order the database returns tied rows in, which nothing defines. Before this, one click database
    # answered ref=HEAD~3 with 851 affected symbols in 14 runs of 15 and with 846 in the other.
    ranked = [(sid, counts.get(sid, 0)) for sid in dict.fromkeys(symbol_ids)]
    return sorted(ranked, key=lambda r: (-r[1], r[0]))


# ---------------------------------------------------------------------------
# Main format function
# ---------------------------------------------------------------------------


def format_diff_impact(
    adapter: KuzuAdapter,
    repo_path: str,
    ref: str | None,
    max_depth: int,
    staleness_header: str,
    include_hints: bool = True,
    include: list[str] | None = None,
    scope: ScopeType = None,
) -> str:
    """Analyse blast radius for all changed symbols in a git diff.

    Args:
        adapter: KuzuAdapter for Cypher queries.
        repo_path: Path to the git repository root.
        ref: Git ref to diff against (e.g. "HEAD~3", "main..HEAD").
            If None, diffs working tree against HEAD.
        max_depth: Maximum BFS traversal depth.
        staleness_header: Pre-formatted staleness warning (may be empty).
        include_hints: Include the Next Steps hint section (default True).
        include: Sections to expand. None = compact summary with counts only.
            ``["all"]`` = full output. Selective tags: summary, per_symbol, processes.
        scope: Repo filter applied to BFS output tiers after traversal.

    Returns:
        Structured markdown with merged blast radius and per-symbol breakdowns.
    """
    start = time.perf_counter()

    # Step 1: Get changed files (Python + TypeScript)
    try:
        all_changed = _get_changed_files(repo_path, ref)
    except BadRef as exc:
        return staleness_header + bad_ref_message(exc)
    graph_files = [f for f in all_changed if any(f.endswith(ext) for ext in _GRAPH_EXTENSIONS)]

    # Step 2: Map to graph symbols
    symbols = _map_files_to_nodes(adapter, graph_files) if graph_files else []

    parts: list[str] = []
    if staleness_header:
        parts.append(staleness_header)

    if not symbols:
        parts.append("# Diff Impact\n")
        parts.append("No changes detected.\n")
        if include_hints:
            parts.append(diff_impact_hints(0, 0, False))
        return "\n".join(parts)

    # Step 3: Cap at _MAX_CHANGED_SYMBOLS
    capped = False
    if len(symbols) > _MAX_CHANGED_SYMBOLS:
        ranked = _rank_symbols_by_callers(adapter, [s["id"] for s in symbols])
        top_ids = {sid for sid, _ in ranked[:_MAX_CHANGED_SYMBOLS]}
        symbols = [s for s in symbols if s["id"] in top_ids]
        capped = True

    changed_count = len(symbols)

    # Step 4: BFS per changed symbol
    per_symbol_tiers: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for sym in symbols:
        per_symbol_tiers[sym["id"]] = _batch_bfs(adapter, sym["id"], max_depth)

    # Step 5: Merge results
    merged_tiers, _root_map = _merge_bfs_results(per_symbol_tiers)

    # Step 5b: Filter merged tiers by scope (traverse all repos, filter display)
    if scope is not None:
        merged_tiers = _filter_tiers_by_scope(merged_tiers, scope)

    # Step 6: Process lookup on merged tiers
    tier_processes = _batch_process_lookup(adapter, merged_tiers)

    elapsed = time.perf_counter() - start
    logger.info(f"diff_impact completed in {elapsed:.3f}s")

    # Determine expansion mode
    expand_all = include is not None and "all" in include
    expand = set(include or [])

    all_process_names: set[str] = set()
    for procs in tier_processes.values():
        all_process_names.update(procs)

    # -- Format header --
    tier_counts = {t: len(merged_tiers[t]) for t in _TIER_ORDER}
    total_affected = sum(tier_counts.values())

    if capped:
        parts.append(f"# Diff Impact ({changed_count} of {changed_count} symbols, capped at {_MAX_CHANGED_SYMBOLS})\n")
    else:
        parts.append(f"# Diff Impact ({changed_count} changed symbols)\n")

    # Cap warning
    if capped:
        parts.append(
            f"*{changed_count} changed symbols (showing top {_MAX_CHANGED_SYMBOLS} by caller count). "
            "Use detect_changes for full list, then impact on specific symbols.*\n"
        )

    # -- Merged summary line (always shown) --
    summary_parts = [f"**{total_affected} symbols affected**"]
    for tier_name in _TIER_ORDER:
        count = tier_counts[tier_name]
        if count > 0:
            summary_parts.append(f"{count} {tier_name}")
    summary_parts.append(f"{len(all_process_names)} processes impacted")
    parts.append(" -- ".join(summary_parts))
    parts.append("")

    # -- Expanded merged summary (with full symbol lists per tier) --
    if expand_all or "summary" in expand:
        for tier_name in _TIER_ORDER:
            tier_syms = merged_tiers[tier_name]
            if not tier_syms:
                continue
            parts.append(f"## {tier_name} ({len(tier_syms)})\n")
            for sym in tier_syms:
                ref_str = format_symbol_ref(sym["name"], sym["file_path"], sym["start_line"])
                parts.append(f"- {ref_str} (depth: {sym['depth']}, path_confidence: {sym['path_confidence']:.2f})")
            parts.append("")

    # -- Expanded processes --
    if expand_all or "processes" in expand:
        if all_process_names:
            for tier_name in _TIER_ORDER:
                procs = tier_processes[tier_name]
                if procs:
                    parts.append(f"**Affected processes ({tier_name}):** {', '.join(procs)}")
            parts.append("")

    # -- Per-symbol breakdown --
    if expand_all or "per_symbol" in expand:
        parts.append("## Per-Symbol Breakdown\n")
        for sym in symbols:
            sym_tiers = per_symbol_tiers[sym["id"]]
            sym_counts = {t: len(sym_tiers[t]) for t in _TIER_ORDER}
            sym_total = sum(sym_counts.values())
            ref_str = format_symbol_ref(sym["name"], sym["file_path"], sym["start_line"])

            count_parts = []
            for tier_name in _TIER_ORDER:
                c = sym_counts[tier_name]
                if c > 0:
                    count_parts.append(f"{c} {tier_name}")

            if count_parts:
                parts.append(f"### {ref_str}: {sym_total} affected ({', '.join(count_parts)})\n")
            else:
                parts.append(f"### {ref_str}: 0 affected\n")

            # Expanded per-symbol symbol lists when "all"
            if expand_all:
                for tier_name in _TIER_ORDER:
                    for s in sym_tiers[tier_name]:
                        s_ref = format_symbol_ref(s["name"], s["file_path"], s["start_line"])
                        parts.append(f"- {s_ref} (depth: {s['depth']}, path_confidence: {s['path_confidence']:.2f})")
                parts.append("")
        parts.append("")

    # -- Hints --
    if include_hints:
        parts.append(diff_impact_hints(total_affected, changed_count, capped))

    return "\n".join(parts)
