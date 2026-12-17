"""Feature documentation storage: Pinecone vector store + markdown file writer.

Wraps the Pinecone SDK with section-based upsert, semantic search (with reranking),
and deletion operations for the ``code-intel`` index, ``features`` namespace.
Also provides the ``write_feature_doc`` orchestrator that persists synthesized
feature documentation to markdown files, JSON index, and Pinecone.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

from code_intel.extras import require
from code_intel.synthesis.assembler import AssembledContext
from code_intel.synthesis.prompts import FeatureMeta, insert_wikilinks, slugify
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
# Frontmatter parsing
# ---------------------------------------------------------------------------


def _parse_frontmatter(content: str) -> tuple[dict[str, Any], str]:
    """``(front matter, body)`` of a markdown doc. The front matter runs from the opening ``---`` to the next ``---``
    anywhere after it (even inside a value). Without one (the doc does not start with ``---``, or has no second one)
    the front matter is ``{}`` and the body is the whole doc."""
    parts = content.split("---", 2) if content.startswith("---") else []
    if len(parts) < 3:
        return {}, content
    return _frontmatter_fields(parts[1].strip()), parts[2].lstrip("\n")


def _frontmatter_fields(text: str) -> dict[str, Any]:
    """The simple YAML this package writes: ``key: value``, and ``key:`` followed by ``- item`` lines for a list (so
    ``key: []`` is the string ``"[]"``). Double, then single, quote characters are stripped from both ends of a value
    or an item, whether or not they pair up; a value of only quotes counts as empty and starts a list. Blank lines are
    skipped; any other line ends a list, and one without a colon is ignored."""
    fields: dict[str, Any] = {}
    items: list[str] | None = None  # the list being read, if any
    for line in filter(None, map(str.strip, text.split("\n"))):
        if items is not None and line.startswith("- "):
            # The unquoting is written out twice, not as a helper: a call per line made reading 6% slower.
            items.append(line[2:].strip().strip('"').strip("'"))
            continue
        items = None
        key, colon, value = line.partition(":")
        if not colon:
            continue
        if value := value.strip().strip('"').strip("'"):
            fields[key.strip()] = value
        else:
            items = fields[key.strip()] = []
    return fields


# ---------------------------------------------------------------------------
# Markdown section chunking for Pinecone
# ---------------------------------------------------------------------------


def _chunk_markdown_sections(
    slug: str,
    markdown_body: str,
    frontmatter: dict[str, Any],
) -> list[dict[str, object]]:
    """One Pinecone record per non-empty section of the body, each carrying the doc's metadata (so a record found
    alone says which feature it is from). Each record's id is unique within the doc (see ``_section_ids``). Tags and
    changed files are capped; a value in the front matter that is not a list counts as an empty one."""
    sections = _sections(markdown_body)
    ids = _section_ids([name for name, _ in sections])
    tags, changed_files = _list(frontmatter, "tags"), _list(frontmatter, "changed_files")
    return [
        {
            "_id": f"feature:{slug}:{section_id}",
            "content": f"{name}\n\n{text}",
            "feature_slug": slug,
            "feature_name": str(frontmatter.get("title", "")),
            "section": name,
            "date": str(frontmatter.get("date", "")),
            "scope_type": str(frontmatter.get("scope_type", "")),
            "tags": tags[:MAX_TAGS],
            "changed_files": changed_files[:MAX_CHANGED_FILES],
        }
        for (name, text), section_id in zip(sections, ids, strict=True)
    ]


def _section_ids(headings: list[str]) -> list[str]:
    """Each heading's slug ("section" when nothing is left of it), made unique: Pinecone keeps one record per id, so a
    repeat (``A&B`` then ``AB``, or a heading "Introduction" after the intro text) would replace the earlier section.
    The first keeps the plain slug; a repeat takes the first free ``-2``, ``-3``, ..."""
    taken: set[str] = set()
    ids: list[str] = []
    for heading in headings:
        base = slugify(heading, empty="section")
        candidate, n = base, 1
        while candidate in taken:
            n += 1
            candidate = f"{base}-{n}"
        taken.add(candidate)
        ids.append(candidate)
    return ids


def _list(frontmatter: dict[str, Any], key: str) -> list[Any]:
    """The front matter's list under ``key``; [] when it is missing or not a list (the parser reads ``[]`` as text)."""
    value = frontmatter.get(key, [])
    return value if isinstance(value, list) else []


def _sections(markdown_body: str) -> list[tuple[str, str]]:
    """``(heading, text)`` for each ``## `` section with text, in order; text before the first heading is the
    "Introduction"."""
    sections: list[tuple[str, list[str]]] = [("Introduction", [])]
    for line in markdown_body.split("\n"):
        if line.startswith("## "):
            sections.append((line[3:].strip(), []))
        else:
            sections[-1][1].append(line)
    return [(name, text) for name, lines in sections if (text := "\n".join(lines).strip())]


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
    """Save a synthesized feature doc: ``docs_dir/{slug}.md``, its entry in the JSON index and ``_index.md``, and, when
    ``feature_store`` is given, its sections in Pinecone (best effort: a failure there is logged, not raised).

    The doc's front matter is written afresh (``FeatureMeta.of(result.feature_name, ctx)``: the title and slug come
    from the feature name, the rest from ``ctx``), replacing any in ``result.markdown``, and a Related Features
    section links the indexed docs that share its changed files.

    Returns:
        Path to the written markdown file.
    """
    meta = FeatureMeta.of(result.feature_name, ctx)
    _old_frontmatter, body = _parse_frontmatter(result.markdown)
    markdown = "\n".join(meta.yaml()) + "\n\n" + body.lstrip("\n")
    markdown = insert_wikilinks(markdown, meta.slug, index.items())

    docs_dir.mkdir(parents=True, exist_ok=True)
    output_path = docs_dir / f"{meta.slug}.md"
    output_path.write_text(markdown)
    logger.info("Wrote feature doc: %s", output_path)

    fields = meta.as_dict()
    entry = {key: value for key, value in fields.items() if key != "slug"}  # the slug is the index's key
    index.update(meta.slug, {**entry, "summary": _summary(body)})
    index.generate_index_md(docs_dir)

    if feature_store is not None:
        _upsert_sections(feature_store, meta.slug, body, fields)
    return output_path


def _summary(body: str) -> str:
    """The first line of the body that is neither blank nor a heading, cut to 200 characters; "" if there is none."""
    lines = (line.strip() for line in body.split("\n"))
    return next((line[:200] for line in lines if line and not line.startswith("#")), "")


def _upsert_sections(feature_store: FeatureStore, slug: str, body: str, frontmatter: dict[str, Any]) -> None:
    """Replace the doc's sections in Pinecone. Any failure, building the records included, is logged and swallowed."""
    try:
        count = feature_store.upsert_feature(slug, _chunk_markdown_sections(slug, body, frontmatter))
        logger.info("Upserted %d sections to Pinecone for '%s'", count, slug)
    except Exception:  # noqa: BLE001 - optional upload: the doc is already written locally
        logger.warning("Pinecone upsert failed for '%s', continuing", slug, exc_info=True)
