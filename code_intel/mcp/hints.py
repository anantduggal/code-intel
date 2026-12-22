"""Context-aware next-step hint generation for MCP tool responses.

Each function produces a ``## Next Steps`` footer section with natural-language
suggestions that vary based on the actual results returned by the tool.  Hints
never include tool-call syntax -- the agent translates them into tool calls.
"""

from __future__ import annotations


def query_hints(result_count: int, has_process_groups: bool, top_node_id: str | None) -> str:
    """Generate next-step hints for the query tool.

    Args:
        result_count: Number of search results returned.
        has_process_groups: Whether results were grouped by process.
        top_node_id: The node_id of the top result, or None if no results.
    """
    lines = ["\n## Next Steps\n"]

    if result_count > 0:
        if top_node_id:
            lines.append("- Pick a symbol (e.g. the top result) and run context to see its full relationship map")
        else:
            lines.append("- Pick a symbol and run context to see its full relationship map")
        if has_process_groups:
            lines.append("- Results are grouped by process -- run impact on any symbol to see its blast radius")
        lines.append("- Run impact on a symbol to understand what breaks if it changes")
    else:
        lines.append("- Try a broader search term or different keywords")
        lines.append("- Use cypher for direct graph queries if you know the structure")

    return "\n".join(lines)


def context_hints(
    caller_count: int,
    callee_count: int,
    has_processes: bool,
    is_dead: bool | None,
) -> str:
    """Generate next-step hints for the context tool.

    Args:
        caller_count: Total number of callers for this symbol.
        callee_count: Total number of callees for this symbol.
        has_processes: Whether the symbol participates in any process.
        is_dead: Whether the symbol is flagged as dead code, or None if unknown.
    """
    lines = ["\n## Next Steps\n"]

    if caller_count > 0:
        lines.append(f"- Found {caller_count} caller(s) -- run impact to see the full blast radius if this symbol changes")
    if is_dead:
        lines.append("- This symbol appears to be dead code -- consider whether it can be safely removed")
    if has_processes:
        lines.append("- This symbol is part of a process pipeline -- explore the process to see the full flow")
    if callee_count > 0:
        lines.append(f"- This symbol calls {callee_count} other symbol(s) -- run context on any of them for details")
    if caller_count == 0 and not is_dead:
        lines.append("- No callers found -- check if this is an entry point or potentially dead code")

    return "\n".join(lines)


def impact_hints(total_affected: int, tier_counts: dict[str, int]) -> str:
    """Generate next-step hints for the impact tool.

    Args:
        total_affected: Total number of symbols affected across all tiers.
        tier_counts: Mapping of tier name to number of affected symbols
                     (e.g. ``{"WILL BREAK": 5, "LIKELY AFFECTED": 12}``).
    """
    lines = ["\n## Next Steps\n"]

    will_break = tier_counts.get("WILL BREAK", 0)
    if will_break > 0:
        lines.append(f"- Review the {will_break} WILL BREAK symbol(s) first -- these are direct dependents")
    if total_affected > 0:
        lines.append("- Run context on any affected symbol to understand its own dependencies")
        lines.append("- Check coupling for co-change risks -- files that historically change together")
    else:
        lines.append(
            "- No dependents found in the graph -- dynamic dispatch, string lookups and callers outside this repo "
            "are not tracked: search for its name before changing it"
        )

    return "\n".join(lines)


def detect_changes_hints(changed_count: int, unmapped_count: int) -> str:
    """Generate next-step hints for the detect_changes tool.

    Args:
        changed_count: Number of graph symbols found in changed files.
        unmapped_count: Number of changed files with no mapped symbols.
    """
    lines = ["\n## Next Steps\n"]

    if changed_count > 0:
        lines.append("- Run impact on any changed symbol to see its blast radius")
        lines.append("- Run context on a symbol for its full relationship map")
    else:
        lines.append("- No symbols mapped -- changes may be in config, docs, or non-Python files")

    if unmapped_count > 0:
        lines.append(f"- {unmapped_count} file(s) had no mapped symbols -- review manually")

    return "\n".join(lines)


def dead_code_hints(confirmed_count: int, possibly_count: int, unreachable_count: int = 0) -> str:
    """Generate next-step hints for the dead_code tool.

    Args:
        confirmed_count: Number of confirmed dead symbols.
        possibly_count: Number of possibly dead symbols.
        unreachable_count: Number of dead symbols only dead code refers to.
    """
    lines = ["\n## Next Steps\n"]

    if confirmed_count > 0:
        lines.append(f"- Review the {confirmed_count} confirmed dead symbol(s) -- these are safe removal candidates")
    if unreachable_count > 0:
        lines.append(f"- Delete the {unreachable_count} unreachable symbol(s) together with the dead code that refers to them")
    if possibly_count > 0:
        lines.append("- Run context on possibly-dead symbols to verify they are truly unreachable")
    if confirmed_count == 0 and possibly_count == 0 and unreachable_count == 0:
        lines.append("- No dead code detected -- the codebase looks clean")
        lines.append("- Try scoping to a specific path for focused analysis")

    return "\n".join(lines)


def coupling_hints(pair_count: int, top_score: float | None) -> str:
    """Generate next-step hints for the coupling tool.

    Args:
        pair_count: Number of coupling pairs found.
        top_score: The highest Jaccard score, or None if no pairs.
    """
    lines = ["\n## Next Steps\n"]

    if pair_count > 0:
        if top_score is not None and top_score >= 0.5:
            lines.append("- High coupling detected -- these files should be reviewed together during changes")
        lines.append("- Run detect_changes to see if any coupled files were recently modified")
        lines.append("- Run impact on symbols in coupled files to understand shared dependencies")
    else:
        lines.append("- No coupling data found -- this file may change independently")
        lines.append("- Run context on symbols in this file to explore other relationships")

    return "\n".join(lines)


def diff_impact_hints(total_affected: int, will_break: int, capped: bool, notes: bool = False) -> str:
    """Generate next-step hints for the diff_impact tool.

    Args:
        total_affected: Affected symbols across all tiers, and places that still use what the diff removed.
        will_break: Number of symbols in the WILL BREAK tier.
        capped: Whether the changed symbol list was capped at the limit.
        notes: Whether part of the diff is not covered, as the notes above the hints say.
    """
    lines = ["\n## Next Steps\n"]

    if total_affected > 0:
        if will_break:
            lines.append("- Review WILL BREAK symbols first -- these are direct dependents of changed code")
        lines.append("- Run context on any affected symbol to see its full relationship map")
        lines.append("- Run impact on a specific changed symbol for detailed per-symbol analysis")
    elif notes:
        lines.append("- No dependents found for the changed functions and classes -- check what the notes say was not followed")
    else:
        lines.append("- No downstream dependents found -- changes appear safe to ship")

    if capped:
        lines.append("- Some changed symbols were omitted -- pass a narrower ref to see them")

    return "\n".join(lines)


def feature_flag_hints(flag_count: int, fe_gate_count: int, be_gate_count: int, has_dead_signal: bool) -> str:
    """Generate next-step hints for the feature_flag tool.

    Args:
        flag_count: Number of matched feature flags.
        fe_gate_count: Total number of FE gated components across all flags.
        be_gate_count: Total number of BE gated functions across all flags.
        has_dead_signal: Whether any matched flag has a dead signal (fe_missing or be_missing).
    """
    lines = ["\n## Next Steps\n"]

    if fe_gate_count > 0:
        lines.append("- Run context on a gated component to explore its full dependency tree")
    if fe_gate_count > 0 or be_gate_count > 0:
        lines.append("- Run api_surface to see what endpoints the gated components call")
    if has_dead_signal:
        lines.append("- Dead flag signal detected -- consider cleanup")
    if flag_count > 1:
        lines.append("- Multiple flags matched -- use an exact key for focused analysis")
    if fe_gate_count == 0 and be_gate_count == 0:
        lines.append("- No gated symbols found -- the flag may not be wired into any code")

    return "\n".join(lines)


def api_surface_hints(match_count: int, unmatched_fe_count: int, uncalled_be_count: int) -> str:
    """Generate next-step hints for the api_surface tool.

    Args:
        match_count: Number of matched FE-BE endpoint pairs.
        unmatched_fe_count: Number of FE API calls with no matching BE endpoint.
        uncalled_be_count: Number of BE endpoints with no FE callers.
    """
    lines = ["\n## Next Steps\n"]

    if match_count > 0:
        lines.append("- Run context on a BE endpoint handler to explore its full implementation")
        lines.append("- Run feature_flag to check if any matched endpoints are gated by feature flags")
    else:
        lines.append("- Try a broader path or different module name")
        lines.append("- Use cypher for direct graph queries if you know the endpoint structure")

    if unmatched_fe_count > 0:
        lines.append("- Unmatched FE calls may indicate missing BE endpoints or URL mismatch")
    if uncalled_be_count > 0:
        lines.append("- Uncalled BE endpoints may be dead code -- verify with dead_code tool")

    return "\n".join(lines)


def cypher_hints(row_count: int) -> str:
    """Generate next-step hints for the cypher tool.

    Args:
        row_count: Number of rows returned by the query.
    """
    lines = ["\n## Next Steps\n"]

    if row_count > 0:
        lines.append("- Refine your query with additional WHERE clauses or different RETURN columns")
        lines.append("- Use the schema resource for node/edge property reference")
    else:
        lines.append("- Check your query syntax and property names")
        lines.append("- Use the schema resource (`repo://schema`) to discover available node types and properties")

    return "\n".join(lines)
