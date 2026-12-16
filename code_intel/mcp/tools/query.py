"""Query tool implementation for the code-intelligence MCP server.

Formats BM25 search results as structured markdown with optional process
grouping, staleness headers, and context-aware next-step hints.
"""

from __future__ import annotations

import re

from code_intel.mcp.formatting import format_symbol_ref
from code_intel.mcp.hints import query_hints
from code_intel.mcp.scope import _REPO_LABELS, _REPO_ORDER, ScopeType, filter_results_by_scope
from search.hybrid import SearchResult

_SNIPPET_MAX = 120

_MODE_HEADERS = {
    "hybrid": "## Search Results (hybrid: BM25 + semantic)",
    "bm25": "## Search Results (bm25 only)",
    "semantic": "## Search Results (semantic only)",
}
_FALLBACK_HEADER = "## Search Results (bm25 only -- hybrid unavailable)"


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
    ref = format_symbol_ref(name, file_path, result.start_line)
    kind_label = f" ({kind})" if kind else ""
    snippet = result.text_snippet[:_SNIPPET_MAX].replace("\n", " ").strip()
    lines = [f"- **{ref}**{kind_label}{_match_tag(result)} (score: {result.score:.3f}){_matched(result)}"]
    if snippet:
        lines.append(f"  {snippet}")
    return "\n".join(lines)


def _format_compact_result(result: SearchResult, rank: int, show_rank_detail: bool = False) -> str:
    """Format a single search result as a compact one-liner (no snippet)."""
    file_path, name, kind = _parse_node_id(result.node_id)
    kind_label = f" ({kind})" if kind else ""
    ref = format_symbol_ref(name, file_path, result.start_line)
    line = f"{rank}. {ref}{kind_label}{_match_tag(result)} -- score: {result.score:.3f}{_matched(result)}"
    if show_rank_detail:
        line += f" {_format_rank_detail(result)}"
    return line


def _match_tag(result: SearchResult) -> str:
    """Mark results pinned because the query is exactly their name."""
    return " [exact name]" if "exact" in result.sources else ""


def _matched(result: SearchResult) -> str:
    """Which query terms the result contains (multi-term queries), so a weak hit reads as one."""
    return f" -- matched: {', '.join(result.matched_terms)}" if result.matched_terms else ""


def _no_results(query: str) -> str:
    """Next steps when nothing matched: a literal grep, and the query as plain words."""
    q = query.strip().replace("'", "")
    words = " ".join(w for w in re.split(r"[\W_]+", re.sub(r"([a-z])([A-Z])", r"\1 \2", q)) if w).lower()
    lines = [f"No results for `{q}`: no symbol, index record or source line matches it.\n", "## Next Steps\n", f"- `grep -rn '{q}' .` to check the working tree"]
    if words and words != q.lower():
        lines.append(f"- query `{words}` to search for its words instead")
    return "\n".join(lines)


def _format_rank_detail(result: SearchResult) -> str:
    """Format BM25/semantic rank provenance for a single result."""
    bm25 = f"#{result.bm25_rank}" if result.bm25_rank is not None else "--"
    semantic = f"#{result.semantic_rank}" if result.semantic_rank is not None else "--"
    return f"(BM25: {bm25}, Semantic: {semantic})"


def _repo_from_node_id(node_id: str) -> str:
    """Classify a node_id into a repo key using prefix conventions."""
    if node_id.startswith("frontend/"):
        return "fe"
    if node_id.startswith("flag:"):
        return "cross"
    return "be"


def format_query_results(
    results: list[SearchResult],
    process_groups: dict[str, list[SearchResult]] | None,
    staleness_header: str,
    include_hints: bool = True,
    include: list[str] | None = None,
    mode: str | None = None,
    fallback: bool = False,
    scope: ScopeType = None,
    prefiltered: bool = False,
    query: str | None = None,
) -> str:
    """Format query results as structured markdown.

    Args:
        results: Flat list of search results.
        process_groups: Optional mapping of process name to results in that
            group.  The key ``"_ungrouped"`` holds results not in any process.
            Pass ``None`` to disable grouping.
        staleness_header: Pre-formatted staleness warning (may be empty).
        include_hints: Include the Next Steps hint section (default True).
        include: Sections to expand. None = compact numbered list (no snippets,
            no process groups). ``["all"]`` = full output.
            Valid tags: snippets, process_groups, rank_detail, all.
        mode: Search mode used (hybrid, bm25, semantic). When provided, the
            results header indicates the active mode.
        fallback: True when hybrid was requested but fell back to BM25.
        scope: Repo filter. When set, only results matching that repo are shown.
            When None, results spanning multiple repos are partitioned into sections.
        prefiltered: True when the search already applied ``scope`` before ranking (then no post-filter here).
        query: The query, for concrete next steps when nothing matched.

    Returns:
        Markdown string ready to return from the MCP tool.
    """
    # Apply scope filtering (post-BM25 filter by node_id prefix)
    if scope is not None and not prefiltered:
        results = filter_results_by_scope(results, scope, node_id_attr="node_id")

    parts: list[str] = []

    # Staleness header (at the very top)
    if staleness_header:
        parts.append(staleness_header)

    # Summary line
    count = len(results)
    if count == 0:
        parts.append("## Query Results\n")
        if query:
            parts.append(_no_results(query))
            return "\n".join(parts)
        parts.append("No results found.\n")
        if include_hints:
            parts.append(query_hints(0, False, None))
        return "\n".join(parts)

    # Determine expansion mode
    expand_all = include is not None and "all" in include
    expand = set(include or [])
    show_snippets = expand_all or "snippets" in expand
    show_groups = expand_all or "process_groups" in expand
    show_rank_detail = expand_all or "rank_detail" in expand

    # Mode-aware header
    if fallback:
        header = f"{_FALLBACK_HEADER} ({count})\n"
    elif mode is not None:
        base = _MODE_HEADERS.get(mode, "## Search Results")
        header = f"{base} ({count})\n"
    else:
        header = f"## Query Results ({count})\n"
    parts.append(header)

    # Determine if we have meaningful process groups
    has_groups = process_groups is not None and len(process_groups) > 0 and not (len(process_groups) == 1 and "_ungrouped" in process_groups)

    # Determine if repo partitioning is needed (unscoped, multi-repo)
    repos_present = {_repo_from_node_id(r.node_id) for r in results} if scope is None else set()
    partition_by_repo = scope is None and len(repos_present) > 1

    if partition_by_repo:
        # Group results by repo, render in canonical order (be, fe, cross)
        repo_groups: dict[str, list[SearchResult]] = {}
        for r in results:
            repo_groups.setdefault(_repo_from_node_id(r.node_id), []).append(r)

        global_rank = 1
        for repo_key in _REPO_ORDER:
            group = repo_groups.get(repo_key)
            if not group:
                continue
            label = _REPO_LABELS[repo_key]
            parts.append(f"## {label} ({len(group)} results)\n")
            for r in group:
                if show_snippets:
                    parts.append(_format_single_result(r))
                else:
                    parts.append(_format_compact_result(r, global_rank, show_rank_detail=show_rank_detail))
                global_rank += 1
            parts.append("")
    elif show_groups and has_groups and process_groups is not None:
        # Sort groups: named processes first (alphabetical), _ungrouped last
        for group_name in sorted(k for k in process_groups if k != "_ungrouped"):
            group_results = process_groups[group_name]
            parts.append(f"### {group_name}\n")
            for r in group_results:
                if show_snippets:
                    parts.append(_format_single_result(r))
                else:
                    rank = results.index(r) + 1 if r in results else 0
                    parts.append(_format_compact_result(r, rank, show_rank_detail=show_rank_detail))
            parts.append("")

        ungrouped = process_groups.get("_ungrouped", [])
        if ungrouped:
            parts.append("### Other Results\n")
            for r in ungrouped:
                if show_snippets:
                    parts.append(_format_single_result(r))
                else:
                    rank = results.index(r) + 1 if r in results else 0
                    parts.append(_format_compact_result(r, rank, show_rank_detail=show_rank_detail))
            parts.append("")
    elif show_snippets:
        # Show full results with snippets (no process grouping)
        for r in results:
            parts.append(_format_single_result(r))
        parts.append("")
    else:
        # Compact mode: numbered list, no snippets, no process groups
        for rank, r in enumerate(results, 1):
            parts.append(_format_compact_result(r, rank, show_rank_detail=show_rank_detail))
        parts.append("")

    # Next-step hints
    if include_hints:
        top_node_id = results[0].node_id if results else None
        parts.append(query_hints(count, has_groups, top_node_id))

    return "\n".join(parts)
