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

from code_intel.db import GraphStore
from code_intel.gitref import BadRef, bad_ref_message
from code_intel.mcp.formatting import (
    because,
    by_title,
    field_places,
    format_changed_field,
    format_places,
    format_symbol_ref,
    users_of_values,
    with_values,
)
from code_intel.mcp.hints import diff_impact_hints
from code_intel.mcp.scope import ScopeType
from code_intel.mcp.tools.detect_changes import _get_changed_files
from code_intel.mcp.tools.impact import (
    _TIER_ORDER,
    _TIER_USES_IT,
    _batch_process_lookup,
    _filter_tiers_by_scope,
    surest_first,
)
from code_intel.pr.change_impact import Change, dependents, read_change

logger = logging.getLogger(__name__)

# Removed names listed, and places listed for each; include=["all"] lists every one.
_MAX_REMOVED = 10
_MAX_PLACES = 5


# ---------------------------------------------------------------------------
# The reply: format_diff_impact, then its steps in the order it takes them
# ---------------------------------------------------------------------------


def format_diff_impact(
    adapter: GraphStore,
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
        adapter: The stored graph.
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
    if not change.changed and not change.removed.listed and not change.fields:
        parts += ["# Diff Impact\n", *_note_lines(change)]
        parts.append("No changed functions, methods or classes in the graph.\n" if change.files else "No changes detected.\n")
        if include_hints:
            parts.append(diff_impact_hints(0, 0, bool(change.notes)))
        return "\n".join(parts)

    radius = _blast_radius(adapter, change, max_depth, scope)
    logger.info(f"diff_impact completed in {time.perf_counter() - start:.3f}s")
    parts += _report_lines(radius, include)
    if include_hints:
        found = _tier_total(radius.merged) + sum(len(_places(x)) for x in change.removed.listed) + sum(len(field_places(f)) for f in change.fields)
        parts.append(diff_impact_hints(found, len(radius.merged["WILL BREAK"]), len(radius.merged["MAY NOT FIT"]), bool(change.notes)))
    return "\n".join(parts)


@dataclass(frozen=True)
class _BlastRadius:
    """What the traversal found: each changed symbol's own tiers, and the tiers merged across them, with the processes
    those reach. Only the merged tiers are filtered by the scope."""

    change: Change
    per_symbol: dict[str, dict[str, list[dict[str, Any]]]]
    merged: dict[str, list[dict[str, Any]]]
    processes: dict[str, list[str]]


def _blast_radius(adapter: GraphStore, change: Change, max_depth: int, scope: ScopeType) -> _BlastRadius:
    """Traverse from every changed symbol across all repositories. The scope then filters the merged tiers, and so the
    summary and the tier lists; each changed symbol's own tiers, in the per-symbol section, stay unfiltered."""
    found = dependents(adapter, change, max_depth)
    merged = tiers_of(found.merged)
    if scope is not None:
        merged = _filter_tiers_by_scope(merged, scope)
    return _BlastRadius(change, found.per_seed, merged, _batch_process_lookup(adapter, merged))


def tiers_of(merged: dict[str, dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """The rows of merged dependents by tier."""
    out: dict[str, list[dict[str, Any]]] = {t: [] for t in _TIER_ORDER}
    for entry in merged.values():
        out[entry["tier"]].append(entry["sym"])
    return out


def _report_lines(radius: _BlastRadius, include: list[str] | None) -> list[str]:
    """The title, the one-line summary, then the sections ``include`` expands, in a fixed order."""
    sections, everything = _expanded(include)
    process_names = _process_names(radius.processes)
    lines = [*_header_lines(radius), *_note_lines(radius.change), _summary_line(radius, process_names), "", *_removed_lines(radius.change.removed.listed, everything), *_field_lines(radius.change.fields, everything)]
    if "summary" in sections:
        lines += _tier_lists(radius.merged)
    if "processes" in sections:
        lines += _process_lines(radius.processes, process_names)
    if "per_symbol" in sections:
        lines += _per_symbol_lines(radius.change.code, radius.per_symbol)
    return lines


def _expanded(include: list[str] | None) -> tuple[frozenset[str], bool]:
    """The sections ``include`` expands ("summary", "processes", "per_symbol"), and whether each list is whole. "all" turns
    on everything."""
    if include is not None and "all" in include:
        return frozenset({"summary", "processes", "per_symbol"}), True
    return frozenset(include or []), False


def _note_lines(change: Change) -> list[str]:
    """What of the diff the rest of the answer does not cover."""
    return [*(f"*Note: {note}.*" for note in change.notes), ""] if change.notes else []


def _header_lines(radius: _BlastRadius) -> list[str]:
    """The title, and how many changed in text alone."""
    changed, code = len(radius.change.changed), len(radius.change.code)
    lines = [f"# Diff Impact ({with_values(f'{changed} changed symbols', radius.change.fields)})\n"]
    if changed > code:
        lines.append(f"*{changed - code} changed only in a docstring, a comment, layout or an attribute that nothing names: not traversed.*\n")
    return lines


def _places(removed: dict[str, Any]) -> list[str]:
    """Every ``file:line`` that still uses a removed definition, those that break first."""
    return [f"{ref['file_path']}:{line}" for key in ("referenced_by", "rebound", "unclear") for ref in removed[key] for line in ref["lines"]]


def _field_lines(fields: list[dict[str, Any]], everything: bool) -> list[str]:
    """The changed fields and values, each with who sets and reads it and the other places that name it. These are in no tier."""
    lines: list[str] = []
    for title, found in by_title(fields):
        most, at = (len(found), None) if everything else (_MAX_REMOVED, _MAX_PLACES)
        lines += [f"## {title} ({len(found)})\n", *(f"- {format_changed_field(f, at)}" for f in found[:most])]
        what = title.rpartition(" ")[2]
        if len(found) > most:
            lines.append(f"- … and {len(found) - most} more {what}")
        if len(found) > most or (at is not None and any(len(field_places(f)) > at for f in found)):
            lines += ["", f'… every {what.removesuffix("s")} and place: `include=["all"]`']
        lines.append("")
    return lines


def _removed_lines(removed: list[dict[str, Any]], everything: bool) -> list[str]:
    """What the diff removed and code still uses. It is always shown: a use at module level is in no tier, and an unclear
    one is in none either. *everything* lists every name and place."""
    lines: list[str] = []
    most, places = (len(removed), None) if everything else (_MAX_REMOVED, _MAX_PLACES)
    cut = False
    for key, title in (
        ("referenced_by", "Removed, but still used"),
        ("rebound", "Removed, and another definition answers now"),
        ("unclear", "Unclear uses of removed names"),
    ):
        used = [x for x in removed if x[key]]
        if not used:
            continue
        lines.append(f"## {title} ({len(used)})\n")
        for x in used[:most]:
            at = [f"{ref['file_path']}:{line}{ref.get('where', '')}" for ref in x[key] for line in ref["lines"]]
            more = f" (+{len(at) - len(at[:places])} more)" if len(at) > len(at[:places]) else ""
            lines.append(f"- {x['name']} (was {x['file_path']}:{x['old_line']}): {', '.join(at[:places])}{more}")
            cut = cut or bool(more)
        if len(used) > most:
            lines.append(f"- … and {len(used) - most} more names")
            cut = True
        lines.append("")
    if cut:
        lines.append('… every name and place: `include=["all"]`\n')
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


def _summary_line(radius: _BlastRadius, process_names: set[str]) -> str:
    """The merged blast radius in one line, always shown: the total, each tier's size, how many places use a changed value, and the processes
    reached."""
    parts = [f"**{_tier_total(radius.merged)} symbols affected**", *_tier_counts(radius.merged)]
    used = users_of_values(radius.change.fields)
    return " -- ".join([*parts, *([used] if used else []), f"{len(process_names)} processes impacted"])


def _affected_line(sym: dict[str, Any]) -> str:
    """One affected symbol, with how far it is from the change, how sure the path to it is and the places of its calls."""
    ref_str = format_symbol_ref(sym["name"], sym["file_path"], sym["start_line"])
    at = f" at {places}" if (places := format_places(sym.get("called_at", []))) else ""
    return f"- {ref_str} (depth: {sym['depth']}, path_confidence: {sym['path_confidence']:.2f}){at}{because(sym)}"


def _tier_lists(merged_tiers: dict[str, list[dict[str, Any]]]) -> list[str]:
    """A ``##`` list of the affected symbols per non-empty tier, in the ``impact`` tool's order."""
    lines: list[str] = []
    for tier_name in _TIER_ORDER:
        if tier_syms := merged_tiers[tier_name]:
            title = f"{tier_name} ({len(tier_syms)})" + (", may behave differently" if tier_name == _TIER_USES_IT else "")
            lines += [f"## {title}\n", *[_affected_line(s) for s in sorted(tier_syms, key=surest_first)], ""]
    return lines


def _process_lines(tier_processes: dict[str, list[str]], process_names: set[str]) -> list[str]:
    """The processes each tier reaches. Nothing at all, not even the closing blank line, when no tier reaches one
    (and then a tier missing from ``tier_processes`` is never looked up)."""
    if not process_names:
        return []
    lines = [f"**Affected processes ({t}):** {', '.join(tier_processes[t])}" for t in _TIER_ORDER if tier_processes[t]]
    return [*lines, ""]


def _per_symbol_lines(symbols: list[dict[str, Any]], per_symbol_tiers: dict[str, dict[str, list[dict[str, Any]]]]) -> list[str]:
    """A ``###`` line per changed symbol with the size of its own blast radius by tier. What it reaches is not listed: the
    merged tiers name each of those once, and the changes of one diff reach the same ones again and again."""
    lines = ["## Per-Symbol Breakdown\n"]
    for sym in symbols:
        sym_tiers = per_symbol_tiers[sym["id"]]
        counts = _tier_counts(sym_tiers)
        ref_str = format_symbol_ref(sym["name"], sym["file_path"], sym["start_line"])
        if counts:
            lines.append(f"### {ref_str}: {_tier_total(sym_tiers)} affected ({', '.join(counts)})\n")
        else:
            lines.append(f"### {ref_str}: 0 affected\n")
    return [*lines, "What one of them reaches: `impact(symbol=NAME)`.", ""]
