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
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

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
# Matching one PR to its page
# ---------------------------------------------------------------------------

# What became of one PR; each outcome is one of EnrichmentResult's counts.
_Outcome = Literal["high", "medium", "none", "error"]
_Confidence = Literal["high", "medium"]


@dataclass(frozen=True)
class _LinkedPr:
    """A PR as its saved link describes it: what the Notion tiers search by, and what its record carries."""

    key: str  # the state file's key for the PR: its number, as text
    linear_issue_id: str
    linear_issue_title: str
    title: str
    commit_sha: str


def _find_notion_page(notion: NotionClient, pr: _LinkedPr) -> tuple[dict[str, Any], _Confidence] | None:
    """Search Notion for the PR's design doc: by its Linear issue's title ("high"), else by its own title ("medium")."""
    page: dict[str, Any] | None = None
    confidence: _Confidence = "high"
    if pr.linear_issue_id and pr.linear_issue_title:
        pages = _notion_search(notion, pr.linear_issue_title)
        if pages:
            page = pages[0]
    if page is None and pr.title:
        pages = _notion_search(notion, pr.title)
        if pages:
            page, confidence = pages[0], "medium"
    return None if page is None else (page, confidence)


def _page_record(pr: _LinkedPr, page_id: str, page_title: str, content: str, confidence: _Confidence) -> IntentRecord:
    """The intent record for a PR's Notion page.

    Its id is a digest of the page id, so a re-run overwrites the page's record, and PRs that share a page share it.
    """
    page_id_hash = hashlib.sha256(page_id.encode()).hexdigest()[:16]
    return IntentRecord(
        _id=f"notion:{page_id_hash}",
        content=content,
        source_type=SOURCE_TYPE_NOTION,
        commit_sha=pr.commit_sha,
        pr_number=int(pr.key) if pr.key.isdigit() else None,
        author="",
        date="",
        file_paths=[],
        symbol_ids=[],
        annotation_type="",
        raw_text=_smart_truncate(f"{page_title} {content}", _MAX_CONTENT_BYTES),
        match_confidence=confidence,
        linear_issue_id=pr.linear_issue_id,
        notion_page_id=page_id,
    )


def _match_pr(notion: NotionClient, pr: _LinkedPr) -> tuple[_Outcome, IntentRecord | None]:
    """Match one PR to its Notion page: the outcome and, on a match, the record to upsert.

    A page without an id, or one that yields no content, is the "error" outcome. Reading the page and its blocks fails
    softly inside the content extraction; any other failure raises, for the caller to count.
    """
    found = _find_notion_page(notion, pr)
    if found is None:
        logger.debug("No Notion page found for PR #%s: %s", pr.key, pr.title or pr.linear_issue_id)
        return "none", None
    page, confidence = found
    page_id = page.get("id", "")
    if not page_id:
        return "error", None
    content = _extract_notion_content(notion, page_id)
    if not content:
        return "error", None
    # The title is the search hit's, which can differ from the retrieved page's that opens the content.
    return confidence, _page_record(pr, page_id, _extract_page_title(page), content, confidence)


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
    outcomes: Counter[_Outcome] = Counter()
    for pr_key, link in links.items():
        if not full_enrichment and link.get("notion_page_id"):
            continue  # incremental mode: this PR already has its page
        pr = _LinkedPr(
            key=pr_key,
            linear_issue_id=link.get("linear_issue_id", ""),
            linear_issue_title=link.get("linear_issue_title", ""),
            title=link.get("pr_title", ""),
            commit_sha=link.get("commit_sha", ""),
        )
        # The guard covers the search, the record and the saved page id: one bad PR counts as an error. A page id that
        # fails to save leaves its record queued, so that PR is upserted and also counted as an error.
        try:
            outcome, record = _match_pr(notion, pr)
            if record is not None:
                records.append(record)
                # Read back by the cross-reference backfill, and by the next incremental run.
                link["notion_page_id"] = record.notion_page_id
        except Exception:  # noqa: BLE001 - one PR must not stop the batch; it counts as an error
            logger.warning("Error processing PR #%s for Notion enrichment", pr_key, exc_info=True)
            outcome = "error"
        outcomes[outcome] += 1

    upserted = 0
    if records:
        upserted = store.upsert_batch(records)
        logger.info("Upserted %d Notion doc records", upserted)

    return EnrichmentResult(
        records_upserted=upserted,
        high_confidence=outcomes["high"],
        medium_confidence=outcomes["medium"],
        no_match=outcomes["none"],
        errors=outcomes["error"],
    )
