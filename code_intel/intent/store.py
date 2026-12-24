"""Pinecone vector store for intent records.

Wraps the Pinecone SDK with batch upsert, search (with reranking), and
deletion operations for the ``code-intel`` index, ``intent`` namespace.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Collection
from typing import Any

from code_intel.extras import require
from code_intel.intent.models import BATCH_SIZE, PINECONE_INDEX, PINECONE_NAMESPACE, RERANKER_MODEL, IntentRecord

logger = logging.getLogger(__name__)


class IntentStore:
    """Pinecone-backed vector store for intent records.

    Uses integrated embeddings (llama-text-embed-v2) — the ``content``
    field in each record is embedded server-side on upsert.
    """

    def __init__(self, api_key: str | None = None) -> None:
        key = api_key or os.getenv("PINECONE_API_KEY")
        if not key:
            raise ValueError("Pinecone API key required via argument or PINECONE_API_KEY env var")
        pinecone = require("intent", "pinecone")
        self._client = pinecone.Pinecone(api_key=key)
        self._index = self._client.Index(PINECONE_INDEX)

    def upsert_batch(self, records: list[IntentRecord]) -> int:
        """Upsert intent records in batches of 96.

        Returns the total number of records upserted.
        """
        total = 0
        for i in range(0, len(records), BATCH_SIZE):
            batch = records[i : i + BATCH_SIZE]
            dicts = [r.to_pinecone_dict() for r in batch]
            self._index.upsert_records(PINECONE_NAMESPACE, dicts)
            total += len(batch)
            logger.debug("Upserted batch %d (%d records)", i // BATCH_SIZE + 1, len(batch))
        return total

    def search(
        self,
        query: str,
        top_k: int = 20,
        top_n: int = 10,
        source_type: str | None = None,
    ) -> list[dict[str, Any]]:
        """Search intent records with optional source_type filter and reranking.

        Args:
            query: Natural language search query.
            top_k: Number of candidates to retrieve before reranking.
            top_n: Number of results to return after reranking.
            source_type: Optional filter (e.g. "commit", "comment").

        Returns:
            List of result dicts from Pinecone.
        """
        search_query: dict[str, Any] = {
            "top_k": top_k,
            "inputs": {"text": query},
        }

        if source_type is not None:
            search_query["filter"] = {"source_type": {"$eq": source_type}}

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

    def delete_saying(self, id_prefix: str, contents: Collection[str], of_this_project: Callable[[str], bool]) -> None:
        """Delete the records under *id_prefix* whose content is one of *contents*, where the commit that they name is *of_this_project*."""
        if not contents:
            return
        ids = [i for batch in self._index.list(namespace=PINECONE_NAMESPACE, prefix=id_prefix) for i in batch]
        for n in range(0, len(ids), BATCH_SIZE):
            held = self._index.fetch(ids=ids[n : n + BATCH_SIZE], namespace=PINECONE_NAMESPACE).vectors
            said = {i: record.metadata or {} for i, record in held.items()}
            self._delete([i for i, m in said.items() if m.get("content") in contents and of_this_project(m.get("commit_sha", ""))])

    def delete_by_prefix(self, id_prefix: str) -> None:
        """Delete all records whose ID starts with the given prefix.

        Useful for re-indexing a specific source type (e.g. all commit records).
        Lists matching IDs then deletes them in batches.
        """
        # Pinecone list() returns IDs matching a prefix within the namespace
        ids_to_delete: list[str] = []
        for id_batch in self._index.list(namespace=PINECONE_NAMESPACE, prefix=id_prefix):
            ids_to_delete.extend(id_batch)

        self._delete(ids_to_delete)
        logger.info("Deleted %d records with prefix '%s'", len(ids_to_delete), id_prefix)

    def _delete(self, ids: list[str]) -> None:
        """In batches of 1000 (Pinecone limit)."""
        for i in range(0, len(ids), 1000):
            self._index.delete(ids=ids[i : i + 1000], namespace=PINECONE_NAMESPACE)
