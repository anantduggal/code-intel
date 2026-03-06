"""Link-doc tool for the code-intelligence MCP server.

Creates design document linkage records in Pinecone, connecting external
documentation (Notion pages, Google Docs, etc.) to code symbols and files
so they surface in ``query_intent`` searches.
"""

from __future__ import annotations

import hashlib
import logging

from mcp.server.fastmcp import FastMCP

from code_intel.intent.models import IntentRecord
from code_intel.intent.store import IntentStore

logger = logging.getLogger(__name__)


def register_link_doc_tool(mcp: FastMCP, store: IntentStore) -> None:
    """Register the link_doc tool on the given MCP server.

    Args:
        mcp: The FastMCP server instance.
        store: IntentStore for upserting linkage records.
    """

    @mcp.tool()
    async def link_doc(
        doc_url: str,
        title: str,
        symbol_ids: list[str] | None = None,
        file_paths: list[str] | None = None,
        description: str = "",
    ) -> str:
        """Link a design document (Notion, Google Doc, etc.) to code symbols or files.

        Creates an intent record connecting the document to the codebase for
        'why was this built?' queries.

        Args:
            doc_url: URL of the design document.
            title: Human-readable title for the document.
            symbol_ids: Optional list of code symbol IDs to link.
            file_paths: Optional list of file paths to link.
            description: Optional description of what the document covers.
        """
        symbols = symbol_ids or []
        files = file_paths or []

        # Build stable ID from doc URL
        url_hash = hashlib.sha256(doc_url.encode()).hexdigest()[:16]
        record_id = f"doc:{url_hash}"

        # Build content for embedding
        linked_parts: list[str] = []
        if symbols:
            linked_parts.append(f"Linked symbols: {', '.join(symbols)}")
        if files:
            linked_parts.append(f"Linked files: {', '.join(files)}")
        linked_str = "\n".join(linked_parts)

        content = f"{title}\n\n{description}\n\n{linked_str}".strip()

        record = IntentRecord(
            _id=record_id,
            content=content,
            source_type="doc_link",
            commit_sha="",
            pr_number=None,
            author="",
            date="",
            file_paths=files,
            symbol_ids=symbols,
            annotation_type="",
            raw_text=f"{title}: {doc_url}",
        )

        try:
            store.upsert_batch([record])
        except Exception:
            logger.exception("Failed to upsert doc link record")
            return "Error: Unable to create document link. Check Pinecone connection and API key."

        return (
            f"Linked document '{title}' to {len(symbols)} symbol(s) and {len(files)} file(s).\n\n"
            f"**Record ID:** `{record_id}`\n"
            f"**URL:** {doc_url}\n\n"
            "## Next Steps\n\n"
            "- Intent records for this doc are now searchable via `query_intent`\n"
            "- Use `query_intent` with source_type='doc_link' to find all linked documents"
        )
