"""Query tool implementation for the code-intelligence MCP server.

Formats BM25 search results as structured markdown with optional process
grouping, staleness headers, and context-aware next-step hints.
"""

from __future__ import annotations

from code_intel.mcp.formatting import format_symbol_ref
from code_intel.mcp.hints import query_hints
from search.hybrid import SearchResult

_SNIPPET_MAX = 120


def _parse_node_id(node_id: str) -> tuple[str, str, str]:
    """Parse composite node ID ``{file_path}:{symbol_name}:{kind}`` into parts.

    Returns ``(file_path, symbol_name, kind)``.  Handles edge cases where
    file_path or symbol_name might contain colons by splitting from the right.
    """
    parts = node_id.rsplit(":", 2)
    if len(parts) == 3:
        return parts[0], parts[1], parts[2]
    if len(parts) == 2:
        return parts[0], parts[1], ""
    return node_id, node_id, ""


def _format_single_result(result: SearchResult) -> str:
    """Format a single search result as a markdown bullet."""
    file_path, name, kind = _parse_node_id(result.node_id)
    ref = format_symbol_ref(name, file_path, None)
    kind_label = f" ({kind})" if kind else ""
    snippet = result.text_snippet[:_SNIPPET_MAX].replace("\n", " ").strip()
    lines = [f"- **{ref}**{kind_label} (score: {result.score:.3f})"]
    if snippet:
        lines.append(f"  {snippet}")
    return "\n".join(lines)


def format_query_results(
    results: list[SearchResult],
    process_groups: dict[str, list[SearchResult]] | None,
    staleness_header: str,
) -> str:
    """Format query results as structured markdown.

    Args:
        results: Flat list of search results.
        process_groups: Optional mapping of process name to results in that
            group.  The key ``"_ungrouped"`` holds results not in any process.
            Pass ``None`` to disable grouping.
        staleness_header: Pre-formatted staleness warning (may be empty).

    Returns:
        Markdown string ready to return from the MCP tool.
    """
    parts: list[str] = []

    # Staleness header (at the very top)
    if staleness_header:
        parts.append(staleness_header)

    # Summary line
    count = len(results)
    if count == 0:
        parts.append("## Query Results\n")
        parts.append("No results found.\n")
        parts.append(query_hints(0, False, None))
        return "\n".join(parts)

    parts.append(f"## Query Results ({count})\n")

    # Determine if we have meaningful process groups
    has_groups = process_groups is not None and len(process_groups) > 0 and not (len(process_groups) == 1 and "_ungrouped" in process_groups)

    if has_groups and process_groups is not None:
        # Sort groups: named processes first (alphabetical), _ungrouped last
        for group_name in sorted(k for k in process_groups if k != "_ungrouped"):
            group_results = process_groups[group_name]
            parts.append(f"### {group_name}\n")
            for r in group_results:
                parts.append(_format_single_result(r))
            parts.append("")

        ungrouped = process_groups.get("_ungrouped", [])
        if ungrouped:
            parts.append("### Other Results\n")
            for r in ungrouped:
                parts.append(_format_single_result(r))
            parts.append("")
    else:
        for r in results:
            parts.append(_format_single_result(r))
        parts.append("")

    # Next-step hints
    top_node_id = results[0].node_id if results else None
    parts.append(query_hints(count, has_groups, top_node_id))

    return "\n".join(parts)
