"""Query tool implementation for the code-intelligence MCP server.

Formats BM25 search results as structured markdown with optional process
grouping, staleness headers, and context-aware next-step hints.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from code_intel.mcp.formatting import format_symbol_ref
from code_intel.mcp.hints import query_hints
from code_intel.mcp.scope import _REPO_LABELS, _REPO_ORDER, ScopeType, filter_results_by_scope
from search.hybrid import SearchResult
from search.symbols import GROUP_KINDS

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


def _flat(text: str) -> str:
    """``text`` on one line: a name or path from the repository must not start an answer row of its own."""
    return " ".join(text.split())


def _inline(text: str) -> str:
    """A name from the repository, on one line and inert: a code span, so markdown in it shows as text. The fence is
    one backtick longer than the longest run of backticks inside it (CommonMark)."""
    text = _flat(text)
    fence = "`" * (max((len(run) for run in re.findall(r"`+", text)), default=0) + 1)
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def _ref_and_kind(result: SearchResult) -> tuple[str, str]:
    """How a result is named in the answer: ``name [file:line]`` and its kind; a group (it has no file of its own, and
    its id holds a key) by its own name and kind, a process also by its entry point's id, since two can share a name.
    The resolver takes the name, or the row as shown, back."""
    file_path, name, kind = _parse_node_id(result.node_id)
    kind = result.kind or kind
    if kind in GROUP_KINDS:
        if kind == "Process" and result.node_id.startswith("process:"):
            kind += f", entry {_inline(result.node_id.removeprefix('process:'))}"
        return _inline(result.name or name), kind
    return _flat(format_symbol_ref(name, file_path, result.start_line)), kind


def _format_single_result(result: SearchResult) -> str:
    """Format a single search result as a markdown bullet."""
    ref, kind = _ref_and_kind(result)
    kind_label = f" ({kind})" if kind else ""
    snippet = result.text_snippet[:_SNIPPET_MAX].replace("\n", " ").strip()
    lines = [f"- **{ref}**{kind_label}{_match_tag(result)} (score: {result.score:.3f}){_matched(result)}"]
    if snippet:
        lines.append(f"  {snippet}")
    return "\n".join(lines)


def _format_compact_result(result: SearchResult, rank: int, show_rank_detail: bool = False) -> str:
    """Format a single search result as a compact one-liner (no snippet)."""
    ref, kind = _ref_and_kind(result)
    kind_label = f" ({kind})" if kind else ""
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

    parts: list[str] = [staleness_header] if staleness_header else []
    if not results:
        return "\n".join(parts + _when_empty(query, include_hints))

    view = _View.of(include)
    parts.append(_title_line(len(results), mode, fallback))
    has_groups = _has_groups(process_groups)
    parts += _body_lines(results, process_groups, has_groups, view, unscoped=scope is None)
    if include_hints:
        parts.append(query_hints(len(results), has_groups, results[0].node_id))
    return "\n".join(parts)


@dataclass(frozen=True)
class _View:
    """Which optional parts of a result list are shown: one field per ``include`` tag."""

    snippets: bool
    process_groups: bool
    rank_detail: bool

    @classmethod
    def of(cls, include: list[str] | None) -> _View:
        """The view ``include`` asks for: "all" turns on every part."""
        expand_all = include is not None and "all" in include
        expand = set(include or [])
        return cls(
            snippets=expand_all or "snippets" in expand,
            process_groups=expand_all or "process_groups" in expand,
            rank_detail=expand_all or "rank_detail" in expand,
        )

    def line(self, result: SearchResult, rank: int) -> str:
        """One result: with its snippet, or as a numbered one-liner (``rank`` is ignored with snippets)."""
        if self.snippets:
            return _format_single_result(result)
        return _format_compact_result(result, rank, show_rank_detail=self.rank_detail)


def _when_empty(query: str | None, include_hints: bool) -> list[str]:
    """Nothing matched: concrete next steps for the query when there is one, else a plain note and the hints."""
    lines = ["## Query Results\n"]
    if query:
        lines.append(_no_results(query))
        return lines
    lines.append("No results found.\n")
    if include_hints:
        lines.append(query_hints(0, False, None))
    return lines


def _title_line(count: int, mode: str | None, fallback: bool) -> str:
    """The heading, naming the search mode when it is known, and the fallback when hybrid search was unavailable."""
    if fallback:
        return f"{_FALLBACK_HEADER} ({count})\n"
    if mode is not None:
        return f"{_MODE_HEADERS.get(mode, '## Search Results')} ({count})\n"
    return f"## Query Results ({count})\n"


def _has_groups(process_groups: dict[str, list[SearchResult]] | None) -> bool:
    """True when ``process_groups`` has a key besides "_ungrouped". An empty named group counts."""
    if not process_groups:
        return False
    return not (len(process_groups) == 1 and "_ungrouped" in process_groups)


def _body_lines(
    results: list[SearchResult],
    process_groups: dict[str, list[SearchResult]] | None,
    has_groups: bool,
    view: _View,
    unscoped: bool,
) -> list[str]:
    """The results: a section per repository when an unscoped list spans more than one; else a section per process,
    when asked for and there are named processes; else one numbered list."""
    if unscoped and len({_repo_from_node_id(r.node_id) for r in results}) > 1:
        return _repo_sections(results, view)
    # has_groups implies process_groups is not None; the check tells the type checker so.
    if view.process_groups and has_groups and process_groups is not None:
        return _process_sections(results, process_groups, view)
    return [view.line(r, rank) for rank, r in enumerate(results, 1)] + [""]


def _repo_sections(results: list[SearchResult], view: _View) -> list[str]:
    """A ``##`` section per repository, in ``_REPO_ORDER``. Ranks run on across the sections."""
    by_repo: dict[str, list[SearchResult]] = {}
    for r in results:
        by_repo.setdefault(_repo_from_node_id(r.node_id), []).append(r)
    lines: list[str] = []
    rank = 1
    for repo_key in _REPO_ORDER:
        group = by_repo.get(repo_key)
        if not group:
            continue
        lines.append(f"## {_REPO_LABELS[repo_key]} ({len(group)} results)\n")
        for r in group:
            lines.append(view.line(r, rank))
            rank += 1
        lines.append("")
    return lines


def _process_sections(results: list[SearchResult], process_groups: dict[str, list[SearchResult]], view: _View) -> list[str]:
    """A ``###`` section per named process, in ``sorted()`` order of the names, then "Other Results" for the
    ungrouped ones. A numbered line shows the result's rank in the full list (``_rank_in``)."""
    sections = [(name, process_groups[name]) for name in sorted(k for k in process_groups if k != "_ungrouped")]
    if ungrouped := process_groups.get("_ungrouped", []):
        sections.append(("Other Results", ungrouped))
    lines: list[str] = []
    for title, group in sections:
        lines.append(f"### {title if title == 'Other Results' else _inline(title)}\n")
        for r in group:
            # Only a numbered line shows the rank, and finding it is a linear search: skip it for snippets.
            lines.append(view.line(r, 0 if view.snippets else _rank_in(results, r)))
        lines.append("")
    return lines


def _rank_in(results: list[SearchResult], result: SearchResult) -> int:
    """``result``'s 1-based position in ``results``, comparing by value (so equal results share the first one's
    rank), or 0 when it is not in the list (a process can hold results the scope filtered out)."""
    return results.index(result) + 1 if result in results else 0
