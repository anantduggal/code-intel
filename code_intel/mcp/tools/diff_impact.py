"""Diff impact tool implementation for the code-intelligence MCP server.

A single-call blast radius analysis for all changed symbols in a git diff, on the same reading of the diff as
``code-intel diff-impact`` (:mod:`code_intel.pr.change_impact`).  One call: git ref in, full blast radius out.

Eliminates the multi-step "detect_changes -> impact x N" workflow that
LLM agents currently must orchestrate.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

from code_intel.db import KuzuAdapter
from code_intel.gitref import BadRef, bad_ref_message
from code_intel.mcp.formatting import format_symbol_ref
from code_intel.mcp.hints import diff_impact_hints
from code_intel.mcp.scope import ScopeType
from code_intel.mcp.tools.detect_changes import _get_changed_files
from code_intel.mcp.tools.impact import (
    _TIER_ORDER,
    _batch_process_lookup,
    _filter_tiers_by_scope,
)
from code_intel.pr.change_impact import Change, dependents, read_change

logger = logging.getLogger(__name__)

# Maximum changed symbols to analyse before capping.
_MAX_CHANGED_SYMBOLS = 25
# Removed names listed, and places listed for each.
_MAX_REMOVED = 10
_MAX_PLACES = 5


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
# The reply: format_diff_impact, then its steps in the order it takes them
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
    try:
        _get_changed_files(repo_path, ref)  # refuses a ref that is no commit before any other git command sees it
    except BadRef as exc:
        return staleness_header + bad_ref_message(exc)
    change = read_change(adapter, repo_path, ref)

    parts: list[str] = [staleness_header] if staleness_header else []
    if not change.changed and not change.removed.listed:
        parts += ["# Diff Impact\n", *_note_lines(change)]
        parts.append("No changed functions, methods or classes in the graph.\n" if change.files else "No changes detected.\n")
        if include_hints:
            parts.append(diff_impact_hints(0, 0, False, bool(change.notes)))
        return "\n".join(parts)

    radius = _blast_radius(adapter, change, max_depth, scope)
    logger.info(f"diff_impact completed in {time.perf_counter() - start:.3f}s")
    parts += _report_lines(radius, include)
    if include_hints:
        found = _tier_total(radius.merged) + sum(len(_places(x)) for x in change.removed.listed)
        parts.append(diff_impact_hints(found, len(radius.merged["WILL BREAK"]), radius.capped, bool(change.notes)))
    return "\n".join(parts)


@dataclass(frozen=True)
class _BlastRadius:
    """What the traversal found: the changed symbols analysed (``_cap_changed``), each one's own tiers, and the tiers
    merged across them, with the processes those reach. Only the merged tiers are filtered by the scope."""

    change: Change
    symbols: list[dict[str, Any]]
    capped: bool
    per_symbol: dict[str, dict[str, list[dict[str, Any]]]]
    merged: dict[str, list[dict[str, Any]]]
    processes: dict[str, list[str]]


def _blast_radius(adapter: KuzuAdapter, change: Change, max_depth: int, scope: ScopeType) -> _BlastRadius:
    """Traverse from every changed symbol across all repositories. The scope then filters the merged tiers, and so the
    summary and the tier lists; each changed symbol's own tiers, in the per-symbol section, stay unfiltered."""
    symbols, capped = _cap_changed(adapter, change.code)
    found = dependents(adapter, symbols, change.removed, max_depth)
    merged = tiers_of(found.merged)
    if scope is not None:
        merged = _filter_tiers_by_scope(merged, scope)
    return _BlastRadius(change, symbols, capped, found.per_seed, merged, _batch_process_lookup(adapter, merged))


def tiers_of(merged: dict[str, dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """The rows of merged dependents by tier."""
    out: dict[str, list[dict[str, Any]]] = {t: [] for t in _TIER_ORDER}
    for entry in merged.values():
        out[entry["tier"]].append(entry["sym"])
    return out


def _cap_changed(adapter: KuzuAdapter, symbols: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], bool]:
    """The changed symbols to traverse from, and whether the cap applied. Up to ``_MAX_CHANGED_SYMBOLS`` symbols are
    all kept. Beyond that, only those whose ids rank among the ``_MAX_CHANGED_SYMBOLS`` most called are kept, in their
    original order."""
    if len(symbols) <= _MAX_CHANGED_SYMBOLS:
        return symbols, False
    ranked = _rank_symbols_by_callers(adapter, [s["id"] for s in symbols])
    top_ids = {sid for sid, _ in ranked[:_MAX_CHANGED_SYMBOLS]}
    return [s for s in symbols if s["id"] in top_ids], True


def _report_lines(radius: _BlastRadius, include: list[str] | None) -> list[str]:
    """The title, the one-line summary, then the sections ``include`` expands, in a fixed order."""
    sections, list_affected = _expanded(include)
    process_names = _process_names(radius.processes)
    lines = [*_header_lines(radius), *_note_lines(radius.change), _summary_line(radius.merged, process_names), "", *_removed_lines(radius.change.removed.listed)]
    if "summary" in sections:
        lines += _tier_lists(radius.merged)
    if "processes" in sections:
        lines += _process_lines(radius.processes, process_names)
    if "per_symbol" in sections:
        lines += _per_symbol_lines(radius.symbols, radius.per_symbol, list_affected)
    return lines


def _expanded(include: list[str] | None) -> tuple[frozenset[str], bool]:
    """The sections ``include`` expands ("summary", "processes", "per_symbol"), and whether the per-symbol section
    lists each changed symbol's affected symbols. "all" turns on everything."""
    expand_all = include is not None and "all" in include
    tags = frozenset(include or [])
    if expand_all:
        return frozenset({"summary", "processes", "per_symbol"}), True
    return tags, False


def _note_lines(change: Change) -> list[str]:
    """What of the diff the rest of the answer does not cover."""
    return [*(f"*Note: {note}.*" for note in change.notes), ""] if change.notes else []


def _header_lines(radius: _BlastRadius) -> list[str]:
    """The title, the cap warning when the changed symbols were capped, and how many changed in text alone."""
    changed, code = len(radius.change.changed), len(radius.change.code)
    if radius.capped:
        lines = [
            f"# Diff Impact ({_MAX_CHANGED_SYMBOLS} of {changed} symbols, capped at {_MAX_CHANGED_SYMBOLS})\n",
            f"*{code} symbols changed in code (showing top {_MAX_CHANGED_SYMBOLS} by caller count). "
            "Pass a narrower ref to see the others, or run impact on one of them.*\n",
        ]
    else:
        lines = [f"# Diff Impact ({changed} changed symbols)\n"]
    if changed > code:
        lines.append(f"*{changed - code} changed only in a docstring, a comment, layout or an attribute that nothing names: not traversed.*\n")
    return lines


def _places(removed: dict[str, Any]) -> list[str]:
    """Every ``file:line`` that still uses a removed definition, those that break first."""
    return [f"{ref['file_path']}:{line}" for key in ("referenced_by", "rebound", "unclear") for ref in removed[key] for line in ref["lines"]]


def _removed_lines(removed: list[dict[str, Any]]) -> list[str]:
    """What the diff removed and code still uses. It is always shown: a use at module level is in no tier, and an unclear
    one is in none either."""
    lines: list[str] = []
    for key, title in (
        ("referenced_by", "Removed, but still used"),
        ("rebound", "Removed, and another definition answers now"),
        ("unclear", "Unclear uses of removed names"),
    ):
        used = [x for x in removed if x[key]]
        if not used:
            continue
        lines.append(f"## {title} ({len(used)})\n")
        for x in used[:_MAX_REMOVED]:
            at = [f"{ref['file_path']}:{line}" for ref in x[key] for line in ref["lines"]]
            more = f" (+{len(at) - _MAX_PLACES} more)" if len(at) > _MAX_PLACES else ""
            lines.append(f"- {x['name']} (was {x['file_path']}:{x['old_line']}): {', '.join(at[:_MAX_PLACES])}{more}")
        if len(used) > _MAX_REMOVED:
            lines.append(f"- … and {len(used) - _MAX_REMOVED} more names")
        lines.append("")
    return lines


def _tier_total(tiers: dict[str, list[dict[str, Any]]]) -> int:
    """How many symbols the tiers hold."""
    return sum(len(tiers[t]) for t in _TIER_ORDER)


def _tier_counts(tiers: dict[str, list[dict[str, Any]]]) -> list[str]:
    """``"3 WILL BREAK"``, ``"1 LIKELY AFFECTED"``, …: the size of each tier that holds a symbol, in tier order."""
    return [f"{len(tiers[t])} {t}" for t in _TIER_ORDER if len(tiers[t]) > 0]


def _process_names(tier_processes: dict[str, list[str]]) -> set[str]:
    """Every process any tier reaches."""
    names: set[str] = set()
    for procs in tier_processes.values():
        names.update(procs)
    return names


def _summary_line(merged_tiers: dict[str, list[dict[str, Any]]], process_names: set[str]) -> str:
    """The merged blast radius in one line, always shown: the total, each tier's size, and the processes reached."""
    parts = [f"**{_tier_total(merged_tiers)} symbols affected**", *_tier_counts(merged_tiers)]
    return " -- ".join([*parts, f"{len(process_names)} processes impacted"])


def _affected_line(sym: dict[str, Any]) -> str:
    """One affected symbol, with how far it is from the change and how sure the path to it is."""
    ref_str = format_symbol_ref(sym["name"], sym["file_path"], sym["start_line"])
    return f"- {ref_str} (depth: {sym['depth']}, path_confidence: {sym['path_confidence']:.2f})"


def _tier_lists(merged_tiers: dict[str, list[dict[str, Any]]]) -> list[str]:
    """A ``##`` list of the affected symbols per non-empty tier."""
    lines: list[str] = []
    for tier_name in _TIER_ORDER:
        if tier_syms := merged_tiers[tier_name]:
            lines += [f"## {tier_name} ({len(tier_syms)})\n", *[_affected_line(s) for s in tier_syms], ""]
    return lines


def _process_lines(tier_processes: dict[str, list[str]], process_names: set[str]) -> list[str]:
    """The processes each tier reaches. Nothing at all, not even the closing blank line, when no tier reaches one
    (and then a tier missing from ``tier_processes`` is never looked up)."""
    if not process_names:
        return []
    lines = [f"**Affected processes ({t}):** {', '.join(tier_processes[t])}" for t in _TIER_ORDER if tier_processes[t]]
    return [*lines, ""]


def _per_symbol_lines(
    symbols: list[dict[str, Any]], per_symbol_tiers: dict[str, dict[str, list[dict[str, Any]]]], list_affected: bool
) -> list[str]:
    """A ``###`` line per changed symbol with its own blast radius by tier, and with ``list_affected`` the symbols
    it reaches."""
    lines = ["## Per-Symbol Breakdown\n"]
    for sym in symbols:
        sym_tiers = per_symbol_tiers[sym["id"]]
        counts = _tier_counts(sym_tiers)
        ref_str = format_symbol_ref(sym["name"], sym["file_path"], sym["start_line"])
        if counts:
            lines.append(f"### {ref_str}: {_tier_total(sym_tiers)} affected ({', '.join(counts)})\n")
        else:
            lines.append(f"### {ref_str}: 0 affected\n")
        if list_affected:
            for tier_name in _TIER_ORDER:
                lines += [_affected_line(s) for s in sym_tiers[tier_name]]
            lines.append("")
    return [*lines, ""]
