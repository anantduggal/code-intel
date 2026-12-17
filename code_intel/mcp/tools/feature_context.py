"""Feature-context tool for the code-intelligence MCP server.

Retrieves the full synthesized feature document by slug, returning
parsed frontmatter metadata plus the complete markdown body.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP

from code_intel.synthesis.frontmatter import parse_frontmatter

logger = logging.getLogger(__name__)


def register_feature_context_tool(mcp: FastMCP, docs_dir: Path) -> None:
    """Register the feature_context tool on the given MCP server.

    Args:
        mcp: The FastMCP server instance.
        docs_dir: Path to the feature documentation directory.
    """

    @mcp.tool()
    async def feature_context(slug: str) -> str:
        """Retrieve the full synthesized feature document by slug. Returns parsed frontmatter metadata plus complete markdown body.

        Args:
            slug: The feature slug (e.g. "billing-pipeline-redesign").
        """
        doc_path = docs_dir / f"{slug}.md"

        if not doc_path.exists():
            # List available features for discoverability
            available = sorted(p.stem for p in docs_dir.glob("*.md") if p.name != "_index.md")
            if available:
                feature_list = ", ".join(available[:20])
                return (
                    f"Error: Feature '{slug}' not found.\n\n"
                    f"Available features: {feature_list}\n\n"
                    "## Next Steps\n\n"
                    "- Use `list_features` to browse the full feature catalog\n"
                    "- Use `query_feature` to search by concept"
                )
            return (
                f"Error: Feature '{slug}' not found. No feature documents exist yet.\n\n"
                "## Next Steps\n\n"
                "- Run `synthesize` to generate feature documentation"
            )

        content = doc_path.read_text()
        metadata, body = parse_frontmatter(content)

        parts: list[str] = []

        # Header
        title = metadata.get("title", slug)
        parts.append(f"## Feature: {title}\n")

        # Metadata block
        _append_metadata(parts, metadata)

        # Full body
        parts.append("")
        parts.append(body)

        # Next-step hints
        parts.append("\n## Next Steps\n")
        parts.append("- Use `query_feature` to find related features")
        parts.append("- Use `context` to explore symbols mentioned in this document")

        return "\n".join(parts)


def _append_metadata(parts: list[str], metadata: dict[str, Any]) -> None:
    """Append formatted metadata lines to parts list."""
    date = metadata.get("date", "")
    scope = metadata.get("scope", "")
    scope_type = metadata.get("scope_type", "")
    tags = metadata.get("tags", [])
    changed_files = metadata.get("changed_files", [])
    key_symbols = metadata.get("key_symbols", [])

    meta_lines: list[str] = []
    if date:
        meta_lines.append(f"**Date:** {date}")
    if scope:
        meta_lines.append(f"**Scope:** {scope}")
    if scope_type:
        meta_lines.append(f"**Scope type:** {scope_type}")
    if tags:
        tags_str = ", ".join(tags) if isinstance(tags, list) else str(tags)
        meta_lines.append(f"**Tags:** {tags_str}")
    if changed_files:
        count = len(changed_files) if isinstance(changed_files, list) else 0
        meta_lines.append(f"**Changed files:** {count}")
    if key_symbols:
        syms = ", ".join(key_symbols) if isinstance(key_symbols, list) else str(key_symbols)
        meta_lines.append(f"**Key symbols:** {syms}")

    if meta_lines:
        parts.append(" | ".join(meta_lines))
