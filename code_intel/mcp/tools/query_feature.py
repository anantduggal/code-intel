"""Query-feature tool for the code-intelligence MCP server.

Searches synthesized feature documentation sections stored in Pinecone
with optional tag filtering and bge-reranker-v2-m3 reranking.
"""

from __future__ import annotations

import logging
from typing import Any

from mcp.server.fastmcp import FastMCP

from code_intel.mcp.formatting import ShownField, present_fields
from code_intel.synthesis.store import FeatureStore

logger = logging.getLogger(__name__)

_SNIPPET_MAX = 500

#: The meta line: each of these fields whose value is truthy, in this order.
_META: tuple[ShownField, ...] = (
    ("date", lambda date: f"date: {date}"),
    ("scope_type", lambda scope: f"scope: {scope}"),
)


def _format_hit(hit: dict[str, Any]) -> str:
    """Format a single Pinecone search hit as a markdown block."""
    fields = hit.get("fields", hit)
    feature_slug = fields.get("feature_slug", "?")
    feature_name = fields.get("feature_name", feature_slug)
    section = fields.get("section", "?")
    score = hit.get("_score", 0.0)
    content = str(fields.get("content", ""))[:_SNIPPET_MAX]

    lines = [f"### {feature_name} -- {section}", f"**slug:** {feature_slug} | **score:** {score:.3f}"]
    meta = present_fields(fields, _META)
    if meta:
        lines.append(" | ".join(meta))

    if content:
        lines.append(f"\n> {content}")

    return "\n".join(lines)


def register_query_feature_tool(mcp: FastMCP, store: FeatureStore) -> None:
    """Register the query_feature tool on the given MCP server.

    Args:
        mcp: The FastMCP server instance.
        store: FeatureStore for Pinecone search operations.
    """

    @mcp.tool()
    async def query_feature(
        query: str,
        top_k: int = 20,
        top_n: int = 5,
        tags: str = "",
    ) -> str:
        """Search synthesized feature documentation by concept or question. Returns relevant sections from feature docs ranked by semantic similarity.

        Args:
            query: Natural language question (e.g. "how does the widget pipeline work?").
            top_k: Initial retrieval count before reranking (default 20).
            top_n: Number of results to return after reranking (default 5).
            tags: Optional comma-separated tag filter (e.g. "auth,widgets").
        """
        tag_list = [t.strip() for t in tags.split(",") if t.strip()] if tags else []

        try:
            results = store.search(
                query,
                top_k=top_k,
                top_n=top_n,
                tags=tag_list or None,
            )
        except Exception:
            logger.exception("Pinecone search failed for query_feature")
            return "Error: Unable to search features. Check Pinecone connection."

        hits = list(results) if results else []

        if not hits:
            return (
                "## Feature Search Results\n\n"
                "No feature sections found matching query.\n\n"
                "## Next Steps\n\n"
                "- Try broader search terms or remove the tag filter\n"
                "- Use `list_features` to browse all features\n"
                "- Use `query_intent` for developer intent behind these features"
            )

        parts: list[str] = [f"## Feature Search Results ({len(hits)})\n"]

        for hit in hits:
            parts.append(_format_hit(hit))
            parts.append("")

        parts.append("## Next Steps\n")
        parts.append("- Use `feature_context` to read the full feature document")
        parts.append("- Use `list_features` to browse all features")
        parts.append("- Use `query_intent` for developer intent behind these features")

        return "\n".join(parts)
