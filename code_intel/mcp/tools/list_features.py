"""List-features tool for the code-intelligence MCP server.

Provides a filterable catalog of synthesized feature documentation
from the local JSON index (no Pinecone required).
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP

from code_intel.synthesis.index import FeatureIndex

logger = logging.getLogger(__name__)


def register_list_features_tool(mcp: FastMCP, docs_dir: Path) -> None:
    """Register the list_features tool on the given MCP server.

    Args:
        mcp: The FastMCP server instance.
        docs_dir: Path to the feature documentation directory.
    """

    @mcp.tool()
    async def list_features(
        tags: str = "",
        scope_type: str = "",
        date_from: str = "",
        date_to: str = "",
    ) -> str:
        """List synthesized feature documentation with optional filtering by tags, scope type, and date range.

        Args:
            tags: Optional comma-separated tag filter (e.g. "auth,widgets").
            scope_type: Optional filter by scope type ("pr", "range", "recent").
            date_from: Optional start date filter (YYYY-MM-DD).
            date_to: Optional end date filter (YYYY-MM-DD).
        """
        tag_list = [t.strip() for t in tags.split(",") if t.strip()] if tags else []

        # Create fresh index each time to read latest state from disk
        index = FeatureIndex(docs_dir)
        features: list[dict[str, Any]] = index.list_features(
            tags=tag_list or None,
            scope_type=scope_type or None,
            date_from=date_from or None,
            date_to=date_to or None,
        )

        if not features:
            return (
                "## Feature Documentation (0 features)\n\n"
                "No features found matching filters.\n\n"
                "## Next Steps\n\n"
                "- Use `query_feature` for semantic search across feature content\n"
                "- Use `feature_context` to read a specific feature in full"
            )

        parts: list[str] = [f"## Feature Documentation ({len(features)} features)\n"]
        parts.append("| Feature | Scope | Date | Tags |")
        parts.append("|---------|-------|------|------|")

        for feat in features:
            title = feat.get("title", feat.get("slug", "?"))
            slug = feat.get("slug", "")
            scope = feat.get("scope_type", "")
            date = feat.get("date", "")
            feat_tags = feat.get("tags", [])
            tags_str = ", ".join(feat_tags) if isinstance(feat_tags, list) else str(feat_tags)
            parts.append(f"| [{title}]({slug}.md) | {scope} | {date} | {tags_str} |")

        parts.append("")
        parts.append("## Next Steps\n")
        parts.append("- Use `query_feature` for semantic search across feature content")
        parts.append("- Use `feature_context` to read a specific feature in full")

        return "\n".join(parts)
