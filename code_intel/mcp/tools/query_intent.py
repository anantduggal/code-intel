"""Query-intent tool for the code-intelligence MCP server.

Searches developer intent records (commit messages, PR descriptions, review
comments, inline comments) stored in Pinecone with optional source_type
filtering and bge-reranker-v2-m3 reranking.
"""

from __future__ import annotations

import logging
from typing import Any

from mcp.server.fastmcp import FastMCP

from code_intel.intent.store import IntentStore

logger = logging.getLogger(__name__)

_SNIPPET_MAX = 500


def _format_hit(hit: dict[str, Any]) -> str:
    """Format a single Pinecone search hit as a markdown block."""
    fields = hit.get("fields", hit)
    _id = hit.get("_id", fields.get("_id", "?"))
    source_type = fields.get("source_type", "?")
    score = hit.get("_score", 0.0)
    raw_text = str(fields.get("raw_text", ""))[:_SNIPPET_MAX]
    commit_sha = fields.get("commit_sha", "")
    pr_number = fields.get("pr_number", "")
    author = fields.get("author", "")
    date = fields.get("date", "")
    linear_issue_id = fields.get("linear_issue_id", "")
    notion_page_id = fields.get("notion_page_id", "")
    match_confidence = fields.get("match_confidence", "")

    lines = [f"### {_id}"]
    lines.append(f"**source:** {source_type} | **score:** {score:.3f}")

    meta_parts: list[str] = []
    if commit_sha:
        meta_parts.append(f"commit: `{commit_sha[:10]}`")
    if pr_number:
        meta_parts.append(f"PR: #{pr_number}")
    if author:
        meta_parts.append(f"author: {author}")
    if date:
        meta_parts.append(f"date: {date}")
    if meta_parts:
        lines.append(" | ".join(meta_parts))

    # Provenance chain (code -> commit -> PR -> Linear -> Notion)
    provenance_parts: list[str] = []
    if commit_sha:
        provenance_parts.append(f"commit `{commit_sha[:10]}`")
    if pr_number:
        provenance_parts.append(f"PR #{pr_number}")
    if linear_issue_id:
        provenance_parts.append(f"Linear {linear_issue_id}")
    if notion_page_id:
        provenance_parts.append("Notion doc")
    if len(provenance_parts) > 1:
        lines.append(f"**provenance:** {' -> '.join(provenance_parts)}")
    if match_confidence:
        lines.append(f"**match confidence:** {match_confidence}")

    if raw_text:
        lines.append(f"\n> {raw_text}")

    return "\n".join(lines)


def _group_cross_source(results: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Group search results that share the same linear_issue_id or notion_page_id.

    Returns a dict mapping group keys (e.g., "Linear ENG-123" or "Notion abc123")
    to the list of hits that share that identifier. Hits with both linear_issue_id
    and notion_page_id empty are skipped. Only groups with 2+ hits are included.
    """
    groups: dict[str, list[dict[str, Any]]] = {}
    for hit in results:
        fields = hit.get("fields", hit)
        linear_id = fields.get("linear_issue_id", "")
        notion_id = fields.get("notion_page_id", "")

        if not linear_id and not notion_id:
            continue

        if linear_id:
            key = f"Linear {linear_id}"
            groups.setdefault(key, []).append(hit)
        if notion_id:
            key = f"Notion {notion_id[:12]}"
            groups.setdefault(key, []).append(hit)

    return {k: v for k, v in groups.items() if len(v) >= 2}


def register_query_intent_tool(mcp: FastMCP, store: IntentStore) -> None:
    """Register the query_intent tool on the given MCP server.

    Args:
        mcp: The FastMCP server instance.
        store: IntentStore for Pinecone search operations.
    """

    @mcp.tool()
    async def query_intent(
        query: str,
        source_type: str = "",
        top_k: int = 20,
        top_n: int = 10,
    ) -> str:
        """Search developer intent records -- commit messages, PR descriptions, review comments, inline code comments, Linear issues, and Notion docs.

        Returns results ranked by relevance with bge-reranker-v2-m3 reranking.
        Results may include provenance chains (commit -> PR -> Linear issue -> Notion doc).

        Args:
            query: Natural language question (e.g. "why was the widget pipeline rewritten?").
            source_type: Optional filter -- "commit", "pr_description", "pr_review", "comment", "linear_issue", "notion_doc", or "" for all.
            top_k: Initial retrieval count before reranking (default 20).
            top_n: Number of results to return after reranking (default 10).
        """
        try:
            results = store.search(
                query,
                top_k=top_k,
                top_n=top_n,
                source_type=source_type or None,
            )
        except Exception:
            logger.exception("Pinecone search failed for query_intent")
            return "Error: Unable to search intent records. Check Pinecone connection and API key."

        if not results:
            return (
                "## Intent Search Results\n\n"
                "No intent records found matching query.\n\n"
                "## Next Steps\n\n"
                "- Try broader search terms or remove the source_type filter\n"
                "- Run `query` to search the structural code graph instead"
            )

        parts: list[str] = [f"## Intent Search Results ({len(results)})\n"]

        for hit in results:
            parts.append(_format_hit(hit))
            parts.append("")

        # Cross-source grouping
        groups = _group_cross_source(results)
        if groups:
            parts.append("## Cross-Source Links\n")
            for group_key, group_hits in groups.items():
                parts.append(f"### {group_key}")
                for hit in group_hits:
                    parts.append(f"  - {hit.get('_id', '?')} ({hit.get('fields', hit).get('source_type', '?')})")
                parts.append("")

        # Next-step hints
        parts.append("## Next Steps\n")
        parts.append("- Use `context` tool to explore symbols mentioned in these results")
        parts.append(
            "- Use `query_intent` with a `source_type` filter to narrow results "
            "(commit, pr_description, pr_review, comment, linear_issue, notion_doc)"
        )
        parts.append("- Use `link_doc` to associate a design document with related code symbols")
        parts.append("- Results may include provenance chains (commit -> PR -> Linear issue -> Notion doc)")

        return "\n".join(parts)
