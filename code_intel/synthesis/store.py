"""Feature documentation storage: Pinecone vector store + markdown file writer.

Wraps the Pinecone SDK with section-based upsert, semantic search (with reranking),
and deletion operations for the ``code-intel`` index, ``features`` namespace.
Also provides the ``write_feature_doc`` orchestrator that persists synthesized
feature documentation to markdown files, JSON index, and Pinecone.
"""

from __future__ import annotations

import logging
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from code_intel.extras import require
from code_intel.synthesis.assembler import AssembledContext
from code_intel.synthesis.synthesizer import SynthesisResult

if TYPE_CHECKING:
    from code_intel.synthesis.index import FeatureIndex

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Pinecone configuration
# ---------------------------------------------------------------------------

PINECONE_INDEX = "code-intel"
PINECONE_NAMESPACE = "features"
BATCH_SIZE = 96
RERANKER_MODEL = "bge-reranker-v2-m3"
MAX_CHANGED_FILES = 50
MAX_TAGS = 20


# ---------------------------------------------------------------------------
# Slug generation
# ---------------------------------------------------------------------------


def generate_slug(name: str) -> str:
    """Generate a URL-safe slug from a feature name.

    Lowercases, replaces spaces with hyphens, strips non-alphanumeric
    characters (except hyphens), and removes leading/trailing hyphens.
    Falls back to ``"feature"`` if the result is empty.
    """
    slug = re.sub(r"[^a-z0-9-]", "", name.lower().replace(" ", "-")).strip("-")
    return slug if slug else "feature"


def _slugify_section(name: str) -> str:
    """Create a safe ID fragment from a section heading."""
    return re.sub(r"[^a-z0-9-]", "", name.lower().replace(" ", "-")).strip("-") or "section"


# ---------------------------------------------------------------------------
# Frontmatter parsing
# ---------------------------------------------------------------------------


def _parse_frontmatter(content: str) -> tuple[dict[str, Any], str]:
    """Parse YAML-like frontmatter from markdown content.

    Supports simple ``key: value`` pairs and list items (``- item``).
    Returns ``(metadata_dict, body_string)``.  If no frontmatter is present
    (content doesn't start with ``---``), returns ``({}, content)``.
    """
    if not content.startswith("---"):
        return {}, content

    # Split on the closing --- delimiter
    parts = content.split("---", 2)
    if len(parts) < 3:
        return {}, content

    raw_meta = parts[1].strip()
    body = parts[2].lstrip("\n")

    metadata: dict[str, Any] = {}
    current_key: str | None = None
    current_list: list[str] | None = None

    for line in raw_meta.split("\n"):
        stripped = line.strip()
        if not stripped:
            continue

        # List item continuation
        if stripped.startswith("- ") and current_key is not None and current_list is not None:
            current_list.append(stripped[2:].strip().strip('"').strip("'"))
            continue

        # Flush any accumulated list
        if current_key is not None and current_list is not None:
            metadata[current_key] = current_list
            current_key = None
            current_list = None

        # Key: value pair
        if ":" in stripped:
            key, _, value = stripped.partition(":")
            key = key.strip()
            value = value.strip().strip('"').strip("'")

            if not value:
                # Start of a list
                current_key = key
                current_list = []
            else:
                metadata[key] = value

    # Flush final list
    if current_key is not None and current_list is not None:
        metadata[current_key] = current_list

    return metadata, body


# ---------------------------------------------------------------------------
# Markdown section chunking for Pinecone
# ---------------------------------------------------------------------------


def _chunk_markdown_sections(
    slug: str,
    markdown_body: str,
    frontmatter: dict[str, Any],
) -> list[dict[str, object]]:
    """Split a markdown body by ``## `` headers into Pinecone-ready records.

    Each non-empty section becomes a record with rich metadata for external
    consumers (self-contained -- all metadata is in the record).
    """
    # Split on ## headers
    sections: list[tuple[str, str]] = []
    current_name = "Introduction"
    current_lines: list[str] = []

    for line in markdown_body.split("\n"):
        if line.startswith("## "):
            text = "\n".join(current_lines).strip()
            if text:
                sections.append((current_name, text))
            current_name = line[3:].strip()
            current_lines = []
        else:
            current_lines.append(line)

    # Flush last section
    text = "\n".join(current_lines).strip()
    if text:
        sections.append((current_name, text))

    tags_raw = frontmatter.get("tags", [])
    tags = tags_raw if isinstance(tags_raw, list) else []

    changed_files_raw = frontmatter.get("changed_files", [])
    changed_files = changed_files_raw if isinstance(changed_files_raw, list) else []

    records: list[dict[str, object]] = []
    for section_name, section_text in sections:
        records.append(
            {
                "_id": f"feature:{slug}:{_slugify_section(section_name)}",
                "content": f"{section_name}\n\n{section_text}",
                "feature_slug": slug,
                "feature_name": str(frontmatter.get("title", "")),
                "section": section_name,
                "date": str(frontmatter.get("date", "")),
                "scope_type": str(frontmatter.get("scope_type", "")),
                "tags": tags[:MAX_TAGS],
                "changed_files": changed_files[:MAX_CHANGED_FILES],
            }
        )

    return records


# ---------------------------------------------------------------------------
# FeatureStore class (Pinecone)
# ---------------------------------------------------------------------------


class FeatureStore:
    """Pinecone-backed vector store for feature documentation sections.

    Uses integrated embeddings (llama-text-embed-v2) -- the ``content``
    field in each record is embedded server-side on upsert.
    """

    def __init__(self, api_key: str | None = None) -> None:
        key = api_key or os.getenv("PINECONE_API_KEY")
        if not key:
            raise ValueError("Pinecone API key required via argument or PINECONE_API_KEY env var")
        pinecone = require("intent", "pinecone")
        self._client = pinecone.Pinecone(api_key=key)
        self._index = self._client.Index(PINECONE_INDEX)

    def upsert_feature(self, slug: str, sections: list[dict[str, object]]) -> int:
        """Upsert feature sections, replacing any existing vectors for this slug.

        Deletes old vectors first, then upserts new section records in
        batches of 96.  Returns the count of records upserted.
        """
        self.delete_by_prefix(f"feature:{slug}:")

        total = 0
        for i in range(0, len(sections), BATCH_SIZE):
            batch = sections[i : i + BATCH_SIZE]
            self._index.upsert_records(PINECONE_NAMESPACE, batch)
            total += len(batch)
            logger.debug("Upserted batch %d (%d records)", i // BATCH_SIZE + 1, len(batch))
        return total

    def search(
        self,
        query: str,
        top_k: int = 20,
        top_n: int = 5,
        tags: list[str] | None = None,
    ) -> Any:
        """Search feature sections with optional tag filter and reranking.

        Args:
            query: Natural language search query.
            top_k: Number of candidates to retrieve before reranking.
            top_n: Number of results to return after reranking.
            tags: Optional tag filter (Pinecone ``$in`` on tags field).

        Returns:
            Raw Pinecone search results.
        """
        search_query: dict[str, Any] = {
            "top_k": top_k,
            "inputs": {"text": query},
        }

        if tags:
            search_query["filter"] = {"tags": {"$in": tags}}

        rerank_params: dict[str, Any] = {
            "model": RERANKER_MODEL,
            "top_n": top_n,
            "rank_fields": ["content"],
        }

        results = self._index.search(
            namespace=PINECONE_NAMESPACE,
            query=search_query,
            rerank=rerank_params,
        )
        return results

    def delete_by_prefix(self, id_prefix: str) -> None:
        """Delete all records whose ID starts with the given prefix."""
        ids_to_delete: list[str] = []
        for id_batch in self._index.list(namespace=PINECONE_NAMESPACE, prefix=id_prefix):
            ids_to_delete.extend(id_batch)

        if ids_to_delete:
            for i in range(0, len(ids_to_delete), 1000):
                batch = ids_to_delete[i : i + 1000]
                self._index.delete(ids=batch, namespace=PINECONE_NAMESPACE)
            logger.info("Deleted %d records with prefix '%s'", len(ids_to_delete), id_prefix)
        else:
            logger.info("No records found with prefix '%s'", id_prefix)

    def delete_namespace(self) -> None:
        """Delete all records in the features namespace (for full backfill)."""
        self._index.delete(delete_all=True, namespace=PINECONE_NAMESPACE)
        logger.info("Deleted all records in namespace '%s'", PINECONE_NAMESPACE)


# ---------------------------------------------------------------------------
# write_feature_doc orchestrator
# ---------------------------------------------------------------------------


def write_feature_doc(
    result: SynthesisResult,
    ctx: AssembledContext,
    docs_dir: Path,
    index: FeatureIndex,
    feature_store: FeatureStore | None = None,
) -> Path:
    """Persist synthesized feature documentation to markdown, JSON index, and Pinecone.

    This is the main orchestrator for feature storage:
    1. Enrich the existing markdown frontmatter with rich metadata
    2. Add wikilinks for related features
    3. Write ``docs_dir/{slug}.md``
    4. Update the JSON index
    5. Regenerate ``_index.md``
    6. Upsert sections to Pinecone (best-effort)

    Args:
        result: The SynthesisResult from synthesize_feature().
        ctx: The AssembledContext used for synthesis.
        docs_dir: Directory for markdown output (e.g. ``docs/features``).
        index: FeatureIndex for JSON index management.
        feature_store: Optional FeatureStore for Pinecone upsert.

    Returns:
        Path to the written markdown file.
    """
    from code_intel.synthesis.prompts import insert_wikilinks

    slug = generate_slug(result.feature_name)
    date_str = datetime.now(tz=UTC).strftime("%Y-%m-%d")

    # Infer scope type
    scope_desc = ctx.scope_description
    if scope_desc.startswith("PR"):
        scope_type = "pr"
    elif "recent" in scope_desc.lower():
        scope_type = "recent"
    else:
        scope_type = "range"

    # Build tags from communities (deduplicated)
    tags = list(dict.fromkeys(ctx.communities))

    # Key symbols (first 10)
    key_symbols = [s["name"] for s in ctx.changed_symbols[:10]]

    # Parse the existing markdown to get the body
    _existing_fm, body = _parse_frontmatter(result.markdown)

    # Build enriched frontmatter
    enriched_fm: dict[str, Any] = {
        "title": result.feature_name,
        "date": date_str,
        "scope": ctx.scope_description,
        "scope_type": scope_type,
        "slug": slug,
        "tags": tags,
        "changed_files": ctx.changed_files,
        "key_symbols": key_symbols,
    }

    # Render enriched frontmatter as YAML
    fm_lines = ["---"]
    fm_lines.append(f'title: "{enriched_fm["title"]}"')
    fm_lines.append(f"date: {enriched_fm['date']}")
    fm_lines.append(f'scope: "{enriched_fm["scope"]}"')
    fm_lines.append(f"scope_type: {enriched_fm['scope_type']}")
    fm_lines.append(f"slug: {enriched_fm['slug']}")

    if enriched_fm["tags"]:
        fm_lines.append("tags:")
        for tag in enriched_fm["tags"]:
            fm_lines.append(f"  - {tag}")
    else:
        fm_lines.append("tags: []")

    if enriched_fm["changed_files"]:
        fm_lines.append("changed_files:")
        for f in enriched_fm["changed_files"]:
            fm_lines.append(f"  - {f}")
    else:
        fm_lines.append("changed_files: []")

    if enriched_fm["key_symbols"]:
        fm_lines.append("key_symbols:")
        for sym in enriched_fm["key_symbols"]:
            fm_lines.append(f"  - {sym}")
    else:
        fm_lines.append("key_symbols: []")

    fm_lines.append("---")

    # Combine enriched frontmatter with body
    enriched_markdown = "\n".join(fm_lines) + "\n\n" + body.lstrip("\n")

    # Insert wikilinks for related features
    index_items = index.items()
    enriched_markdown = insert_wikilinks(enriched_markdown, slug, index_items)

    # Write markdown file
    docs_dir.mkdir(parents=True, exist_ok=True)
    output_path = docs_dir / f"{slug}.md"
    output_path.write_text(enriched_markdown)
    logger.info("Wrote feature doc: %s", output_path)

    # Extract summary for index entry
    summary = ""
    for line in body.split("\n"):
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            summary = stripped[:200]
            break

    # Update JSON index
    index.update(
        slug,
        {
            "title": result.feature_name,
            "date": date_str,
            "scope": ctx.scope_description,
            "scope_type": scope_type,
            "tags": tags,
            "changed_files": ctx.changed_files,
            "key_symbols": key_symbols,
            "summary": summary,
        },
    )

    # Regenerate _index.md
    index.generate_index_md(docs_dir)

    # Best-effort Pinecone upsert
    if feature_store is not None:
        try:
            sections = _chunk_markdown_sections(slug, body, enriched_fm)
            count = feature_store.upsert_feature(slug, sections)
            logger.info("Upserted %d sections to Pinecone for '%s'", count, slug)
        except Exception:  # noqa: BLE001 - optional upload: the doc is already written locally
            logger.warning("Pinecone upsert failed for '%s', continuing", slug, exc_info=True)

    return output_path
