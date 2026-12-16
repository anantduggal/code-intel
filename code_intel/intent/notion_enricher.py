"""Notion doc enrichment pipeline -- link PRs to Notion design docs via Linear issues.

Searches Notion for pages matching Linear issue titles (Tier 1, high confidence)
or PR titles (Tier 2, medium confidence). Extracts structured content (title +
headings + first paragraph per heading) and upserts as IntentRecords to Pinecone.

Uses the official notion-client SDK for API calls with retry on transient errors.
"""

from __future__ import annotations

import functools
import hashlib
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import backoff

from code_intel.extras import require
from code_intel.intent.models import SOURCE_TYPE_NOTION, EnrichmentResult, EnrichmentState, IntentRecord
from code_intel.intent.store import IntentStore

if TYPE_CHECKING:
    from notion_client import Client as NotionClient

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Content extraction limits
# ---------------------------------------------------------------------------

_MAX_CONTENT_BYTES = 2048


# ---------------------------------------------------------------------------
# Notion API helpers with retry
# ---------------------------------------------------------------------------


@functools.cache
def _with_retry(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap *fn* with exponential backoff on Notion API errors (SDK imported on first use)."""
    errors = require("intent", "notion_client.errors")
    return backoff.on_exception(backoff.expo, errors.APIResponseError, max_tries=3, jitter=backoff.full_jitter)(fn)


def _notion_search(notion: NotionClient, query: str) -> list[dict[str, Any]]:
    """Search Notion for pages matching the query title, with retry."""
    return _with_retry(_notion_search_once)(notion, query)


def _notion_search_once(notion: NotionClient, query: str) -> list[dict[str, Any]]:
    results = notion.search(
        query=query,
        filter={"property": "object", "value": "page"},
        sort={"direction": "descending", "timestamp": "last_edited_time"},
    )
    return results.get("results", [])


def _notion_get_page(notion: NotionClient, page_id: str) -> dict[str, Any]:
    """Retrieve a Notion page by ID, with retry."""
    return _with_retry(_notion_get_page_once)(notion, page_id)


def _notion_get_page_once(notion: NotionClient, page_id: str) -> dict[str, Any]:
    return notion.pages.retrieve(page_id)


# ---------------------------------------------------------------------------
# Content extraction helpers
# ---------------------------------------------------------------------------


def _rich_text_to_plain(rich_text_array: list[dict[str, Any]]) -> str:
    """Extract plain text from a Notion rich_text array."""
    return "".join(item.get("plain_text", "") for item in rich_text_array)


def _extract_page_title(page: dict[str, Any]) -> str:
    """Extract the title from a Notion page's properties."""
    props = page.get("properties", {})
    for prop in props.values():
        if prop.get("type") == "title":
            return _rich_text_to_plain(prop.get("title", []))
    return ""


def _smart_truncate(text: str, max_bytes: int) -> str:
    """UTF-8 aware truncation to max_bytes."""
    if len(text.encode("utf-8")) <= max_bytes:
        return text
    # Start from approximate char count and trim
    truncated = text[:max_bytes]
    while len(truncated.encode("utf-8")) > max_bytes:
        truncated = truncated[:-1]
    return truncated


def _extract_notion_content(notion: NotionClient, page_id: str) -> str:
    """Extract structured content: title + headings + first paragraph per heading.

    Traverses block children and captures heading text plus the first non-empty
    paragraph under each heading. Final content is smart-truncated to 2KB.
    """
    try:
        page = _notion_get_page(notion, page_id)
    except Exception as exc:  # noqa: BLE001 - best effort: a page that cannot be read adds no context
        logger.warning("Failed to retrieve Notion page %s: %s", page_id, exc)
        return ""

    title = _extract_page_title(page)
    sections: list[str] = [title] if title else []
    found_paragraph = False

    try:
        helpers = require("intent", "notion_client.helpers")
        for block in helpers.iterate_paginated_api(notion.blocks.children.list, block_id=page_id):
            block_type = block.get("type", "")

            if block_type in ("heading_1", "heading_2", "heading_3"):
                text = _rich_text_to_plain(block[block_type].get("rich_text", []))
                if text.strip():
                    sections.append(f"## {text}")
                    found_paragraph = False
            elif block_type == "paragraph" and not found_paragraph:
                text = _rich_text_to_plain(block["paragraph"].get("rich_text", []))
                if text.strip():
                    sections.append(text)
                    found_paragraph = True
    except Exception as exc:  # noqa: BLE001 - best effort: keep the sections read so far
        logger.warning("Failed to extract blocks from Notion page %s: %s", page_id, exc)

    content = "\n\n".join(sections)
    return _smart_truncate(content, _MAX_CONTENT_BYTES)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def enrich_with_notion_docs(
    store: IntentStore,
    notion_token: str,
    enrichment_state: EnrichmentState,
    *,
    full_enrichment: bool = False,
) -> EnrichmentResult:
    """Search Notion for design docs linked to PRs and upsert to Pinecone.

    Pipeline:
    1. Load enrichment_state.enrichment_links to find PRs linked to Linear issues
    2. For each linked PR:
       - Tier 1 (high confidence): Search Notion using Linear issue title
       - Tier 2 (medium confidence): Search Notion using PR title
       - Tier 3 (no match): Log and continue
    3. Extract structured content from matched pages
    4. Create IntentRecords and batch upsert
    5. Update enrichment state with notion_page_id cross-references

    Args:
        store: IntentStore for Pinecone upsert.
        notion_token: Notion integration token.
        enrichment_state: Shared enrichment state with Linear links.
        full_enrichment: If True, reprocess all links ignoring previous Notion matches.

    Returns:
        EnrichmentResult with counts.

    Raises:
        ValueError: If notion_token is empty.
    """
    if not notion_token:
        raise ValueError("Notion integration token is required for enrichment")

    notion = require("intent", "notion_client").Client(auth=notion_token)

    links = enrichment_state.enrichment_links
    if not links:
        logger.info("No enrichment links found; skipping Notion enrichment")
        return EnrichmentResult(0, 0, 0, 0, 0)

    records: list[IntentRecord] = []
    high = 0
    medium = 0
    no_match = 0
    errors = 0

    for pr_key, link_data in links.items():
        # Skip PRs that already have a Notion page linked (incremental mode)
        if not full_enrichment and link_data.get("notion_page_id"):
            continue

        linear_issue_id = link_data.get("linear_issue_id", "")
        pr_title = link_data.get("pr_title", "")
        commit_sha = link_data.get("commit_sha", "")

        try:
            page: dict[str, Any] | None = None
            confidence = "none"

            # Tier 1: Search by Linear issue title (high confidence)
            if linear_issue_id:
                linear_title = link_data.get("linear_issue_title", "")
                if linear_title:
                    pages = _notion_search(notion, linear_title)
                    if pages:
                        page = pages[0]
                        confidence = "high"

            # Tier 2: Search by PR title (medium confidence)
            if page is None and pr_title:
                pages = _notion_search(notion, pr_title)
                if pages:
                    page = pages[0]
                    confidence = "medium"

            if page is not None:
                page_id = page.get("id", "")
                if not page_id:
                    errors += 1
                    continue

                # Extract content
                content = _extract_notion_content(notion, page_id)
                if not content:
                    errors += 1
                    continue

                page_title = _extract_page_title(page)
                raw_text = _smart_truncate(f"{page_title} {content}", _MAX_CONTENT_BYTES)

                # Build record ID: notion:{sha256(page_id)[:16]}
                page_id_hash = hashlib.sha256(page_id.encode()).hexdigest()[:16]

                pr_number: int | None = None
                if pr_key.isdigit():
                    pr_number = int(pr_key)

                record = IntentRecord(
                    _id=f"notion:{page_id_hash}",
                    content=content,
                    source_type=SOURCE_TYPE_NOTION,
                    commit_sha=commit_sha,
                    pr_number=pr_number,
                    author="",
                    date="",
                    file_paths=[],
                    symbol_ids=[],
                    annotation_type="",
                    raw_text=raw_text,
                    match_confidence=confidence,
                    linear_issue_id=linear_issue_id,
                    notion_page_id=page_id,
                )
                records.append(record)

                # Update enrichment state for cross-reference backfill
                link_data["notion_page_id"] = page_id

                if confidence == "high":
                    high += 1
                else:
                    medium += 1
            else:
                no_match += 1
                logger.debug("No Notion page found for PR #%s: %s", pr_key, pr_title or linear_issue_id)

        except Exception:  # noqa: BLE001 - one PR must not stop the batch; it is counted in `errors`
            logger.warning("Error processing PR #%s for Notion enrichment", pr_key, exc_info=True)
            errors += 1

    # Batch upsert
    upserted = 0
    if records:
        upserted = store.upsert_batch(records)
        logger.info("Upserted %d Notion doc records", upserted)

    return EnrichmentResult(
        records_upserted=upserted,
        high_confidence=high,
        medium_confidence=medium,
        no_match=no_match,
        errors=errors,
    )
