from __future__ import annotations

import functools
import hashlib
import json
import logging
import os
import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np

from code_intel.extras import MissingExtraError, has_extra, require
from search.local_embed import are_vectors

if TYPE_CHECKING:
    from google import genai

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

EMBEDDING_DIM = 768
BATCH_SIZE = 100
MODEL = "gemini-embedding-001"
#: The only model and dimension caches were written with before the key was recorded.
_LEGACY_CACHE_KEY = "gemini-embedding-001:768"
MAX_TEXT_LENGTH = 2048
MAX_WORKERS = 8


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------


def embeddings_configured() -> bool:
    """True when embedding credentials are set. No import of the vendor SDK, no network call."""
    return bool(os.environ.get("GCP_CREDENTIALS_JSON") or os.environ.get("GOOGLE_CREDENTIALS_JSON"))


def _init_genai_client() -> genai.Client:
    """Initialize the Google Gemini client from environment credentials."""
    creds_json = os.environ.get("GCP_CREDENTIALS_JSON") or os.environ.get("GOOGLE_CREDENTIALS_JSON")
    if not creds_json:
        if not has_extra("embeddings"):
            raise MissingExtraError("embeddings", "google.genai")
        raise ValueError(
            "GCP_CREDENTIALS_JSON or GOOGLE_CREDENTIALS_JSON environment variable is required for embeddings. Please ensure Secrets is properly configured."
        )

    genai = require("embeddings", "google.genai")
    service_account = require("embeddings", "google.oauth2.service_account")
    try:
        creds_data = json.loads(creds_json)
        creds = service_account.Credentials.from_service_account_info(creds_data, scopes=["https://www.googleapis.com/auth/cloud-platform"])

        project_id = os.environ.get("GCP_PROJECT_ID") or creds_data.get("project_id")
        if not project_id:
            raise ValueError("GCP_PROJECT_ID environment variable is required (or project_id in credentials JSON)")

        return genai.Client(credentials=creds, vertexai=True, project=project_id, location="us-central1")

    except json.JSONDecodeError as e:
        raise ValueError(f"Invalid JSON in GCP_CREDENTIALS_JSON/GOOGLE_CREDENTIALS_JSON: {e}") from e


def _clean_text(text: str) -> str:
    """Truncate and normalize whitespace for embedding input."""
    truncated = text[:MAX_TEXT_LENGTH]
    return re.sub(r"\s+", " ", truncated).strip()


def _hash_text(text: str) -> str:
    """Content hash of cleaned text for cache invalidation."""
    return hashlib.sha256(_clean_text(text).encode("utf-8")).hexdigest()[:16]


def _embed_batch(
    client: genai.Client,
    batch_texts: list[str],
    task_type: str,
    batch_num: int,
    total_batches: int,
) -> list[np.ndarray[Any, np.dtype[np.float32]]]:
    """Embed a single batch and return L2-normalized vectors."""
    genai_types = require("embeddings", "google.genai.types")
    cleaned = [_clean_text(t) for t in batch_texts]
    response = client.models.embed_content(
        model=MODEL,
        contents=cleaned,
        config=genai_types.EmbedContentConfig(task_type=task_type, output_dimensionality=EMBEDDING_DIM),
    )

    results: list[np.ndarray[Any, np.dtype[np.float32]]] = []
    for embedding in response.embeddings:
        v = np.array(embedding.values, dtype=np.float32)
        norm = np.linalg.norm(v)
        results.append(v / norm if norm > 0 else v)

    logger.info("Embedded batch %d/%d (%d texts)", batch_num, total_batches, len(batch_texts))
    return results


def _embed_texts_parallel(
    client: genai.Client,
    texts: list[str],
    task_type: str,
    max_workers: int = MAX_WORKERS,
) -> np.ndarray[Any, np.dtype[np.float32]]:
    """Embed texts in parallel batches using ThreadPoolExecutor."""
    if not texts:
        return np.zeros((0, EMBEDDING_DIM), dtype=np.float32)

    total_batches = (len(texts) + BATCH_SIZE - 1) // BATCH_SIZE

    # Build batch specs: (batch_index, start, end)
    batch_specs: list[tuple[int, int, int]] = []
    for i in range(0, len(texts), BATCH_SIZE):
        batch_specs.append((i // BATCH_SIZE, i, min(i + BATCH_SIZE, len(texts))))

    # Fire batches in parallel
    results_by_index: dict[int, list[np.ndarray[Any, np.dtype[np.float32]]]] = {}
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {executor.submit(_embed_batch, client, texts[start:end], task_type, idx + 1, total_batches): idx for idx, start, end in batch_specs}
        for future in as_completed(futures):
            idx = futures[future]
            results_by_index[idx] = future.result()

    # Reassemble in order
    all_vectors: list[np.ndarray[Any, np.dtype[np.float32]]] = []
    for idx in range(len(batch_specs)):
        all_vectors.extend(results_by_index[idx])

    return np.array(all_vectors, dtype=np.float32)


# ---------------------------------------------------------------------------
# Embedding cache
# ---------------------------------------------------------------------------


#: The files of a cache of vectors, in the folder of a graph.
CACHE_FILES = ("embedding_cache_manifest.json", "embedding_cache_matrix.npy", "embedding_cache_ids.json")


def default_cache_key() -> str:
    """What a cached vector depends on besides its text: the model and the output dimension."""
    return f"{MODEL}:{EMBEDDING_DIM}"


@dataclass
class _EmbeddingCache:
    """On-disk cache mapping content hashes to embedding vectors.

    A cache is only reused for the same ``key`` (model and dimension): vectors from another model are not
    comparable, and reusing them silently ruins semantic search. A manifest from before keys were recorded holds
    {node_id: hash} only; it was necessarily written with the defaults of the time, so it counts as that key.

    Cache files:
      - {cache_dir}/embedding_cache_manifest.json: {"key": ..., "hashes": {node_id: content_hash}}
      - {cache_dir}/embedding_cache_matrix.npy: (N, EMBEDDING_DIM) float32
      - {cache_dir}/embedding_cache_ids.json: ordered list of node_ids matching matrix rows
    """

    hashes: dict[str, str]  # node_id -> content_hash
    vectors: dict[str, np.ndarray[Any, np.dtype[np.float32]]]  # node_id -> vector
    key: str = _LEGACY_CACHE_KEY

    @classmethod
    def load(cls, cache_dir: Path, key: str | None = None) -> _EmbeddingCache:
        """Load cache from disk. Returns an empty cache if files don't exist, were made for another key or are damaged: it only saves
        requests, and a build that stopped at a damaged one would leave it to the next."""
        key = key or default_cache_key()
        try:
            return cls._read(cache_dir, key)
        except Exception as exc:  # noqa: BLE001 - each of its files fails in a way of its own
            logger.info("Embedding cache in %s cannot be read (%s): embedding everything again", cache_dir, exc)
            return cls(hashes={}, vectors={}, key=key)

    @classmethod
    def _read(cls, cache_dir: Path, key: str) -> _EmbeddingCache:
        manifest_path = cache_dir / "embedding_cache_manifest.json"
        matrix_path = cache_dir / "embedding_cache_matrix.npy"
        ids_path = cache_dir / "embedding_cache_ids.json"

        if not (manifest_path.exists() and matrix_path.exists() and ids_path.exists()):
            return cls(hashes={}, vectors={}, key=key)

        with open(manifest_path) as f:
            manifest = json.load(f)
        if isinstance(manifest, dict) and isinstance(manifest.get("hashes"), dict):
            stored_key, hashes = manifest.get("key", _LEGACY_CACHE_KEY), manifest["hashes"]
        else:
            stored_key, hashes = _LEGACY_CACHE_KEY, manifest
        if not isinstance(hashes, dict):
            raise ValueError(f"{manifest_path.name} holds no hashes")
        if stored_key != key:
            logger.info("Embedding cache was built for %s, not %s: embedding everything again", stored_key, key)
            return cls(hashes={}, vectors={}, key=key)
        matrix = np.load(str(matrix_path))
        with open(ids_path) as f:
            doc_ids = json.load(f)
        if not are_vectors(matrix, len(doc_ids), EMBEDDING_DIM):
            raise ValueError(f"{matrix_path.name} does not hold a vector for each symbol")

        vectors: dict[str, np.ndarray[Any, np.dtype[np.float32]]] = dict(zip(doc_ids, matrix, strict=True))

        logger.info("Loaded embedding cache: %d vectors", len(vectors))
        return cls(hashes=hashes, vectors=vectors, key=key)

    def save(self, cache_dir: Path) -> None:
        """Persist cache to disk."""
        cache_dir.mkdir(parents=True, exist_ok=True)

        with open(cache_dir / "embedding_cache_manifest.json", "w") as f:
            json.dump({"key": self.key, "hashes": self.hashes}, f)

        if self.vectors:
            ordered_ids = list(self.vectors.keys())
            matrix = np.array([self.vectors[nid] for nid in ordered_ids], dtype=np.float32)
            np.save(str(cache_dir / "embedding_cache_matrix.npy"), matrix)
            with open(cache_dir / "embedding_cache_ids.json", "w") as f:
                json.dump(ordered_ids, f)
        else:
            # Empty cache — write empty files
            np.save(str(cache_dir / "embedding_cache_matrix.npy"), np.zeros((0, EMBEDDING_DIM), dtype=np.float32))
            with open(cache_dir / "embedding_cache_ids.json", "w") as f:
                json.dump([], f)

        logger.info("Saved embedding cache: %d vectors", len(self.vectors))

    def get(self, node_id: str, content_hash: str) -> np.ndarray[Any, np.dtype[np.float32]] | None:
        """Return cached vector if hash matches, else None."""
        if self.hashes.get(node_id) == content_hash and node_id in self.vectors:
            return self.vectors[node_id]
        return None


# ---------------------------------------------------------------------------
# EmbeddingIndex dataclass
# ---------------------------------------------------------------------------


@dataclass
class EmbeddingIndex:
    """Semantic embedding index with L2-normalized vectors for cosine search via dot product."""

    doc_ids: list[str]
    matrix: np.ndarray[Any, np.dtype[np.float32]]  # shape (N, EMBEDDING_DIM), L2-normalized rows

    def search(self, query_embedding: list[float], top_k: int = 20) -> list[tuple[str, float]]:
        """Search by cosine similarity (dot product on L2-normed vectors)."""
        if len(self.doc_ids) == 0:
            return []

        q = np.array(query_embedding, dtype=np.float32)
        norm = np.linalg.norm(q)
        if norm > 0:
            q = q / norm

        scores = self.matrix @ q
        top_indices = np.argsort(scores)[-top_k:][::-1]
        return [(self.doc_ids[int(i)], float(scores[i])) for i in top_indices]

    def save(self, path: str | Path) -> None:
        """Save index to disk (matrix as .npy, doc_ids as JSON)."""
        np.save(f"{path}.npy", self.matrix)
        with open(f"{path}_doc_ids.json", "w") as f:
            json.dump(self.doc_ids, f)
        logger.info("Saved embedding index (%d docs) to %s", len(self.doc_ids), path)

    @classmethod
    def load(cls, path: str | Path) -> EmbeddingIndex:
        """Load index from disk."""
        matrix = np.load(f"{path}.npy")
        with open(f"{path}_doc_ids.json") as f:
            doc_ids = json.load(f)
        logger.info("Loaded embedding index (%d docs) from %s", len(doc_ids), path)
        return cls(doc_ids=doc_ids, matrix=matrix)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def build_embedding_index(
    text_representations: dict[str, str],
    client: genai.Client | None = None,
    cache_dir: Path | None = None,
    cache_key: str | None = None,
) -> EmbeddingIndex:
    """Build an embedding index from text representations.

    Uses incremental caching: only embeds texts whose content hash changed
    since the last build. Embeds new/changed texts in parallel batches.

    Args:
        text_representations: Mapping of node_id -> text (from generate_text_representations).
        client: Optional pre-initialized Gemini client. Created from env vars if None.
        cache_dir: Optional directory for embedding cache. Enables incremental builds.
        cache_key: What the vectors depend on besides the text (default: model and dimension); a cache made for
            another key is not reused.

    Returns:
        EmbeddingIndex ready for searching.
    """
    if client is None:
        client = _init_genai_client()

    doc_ids = list(text_representations.keys())

    # Load cache if available
    key = cache_key or default_cache_key()
    cache = _EmbeddingCache.load(cache_dir, key) if cache_dir else _EmbeddingCache(hashes={}, vectors={}, key=key)

    # Compute content hashes and partition into cached vs uncached
    current_hashes: dict[str, str] = {}
    uncached_ids: list[str] = []
    uncached_texts: list[str] = []
    cached_count = 0

    for nid in doc_ids:
        text = text_representations[nid]
        h = _hash_text(text)
        current_hashes[nid] = h

        cached_vec = cache.get(nid, h)
        if cached_vec is not None:
            cached_count += 1
        else:
            uncached_ids.append(nid)
            uncached_texts.append(text)

    logger.info(
        "Embedding cache: %d hits, %d misses (%.0f%% cached)",
        cached_count,
        len(uncached_ids),
        (cached_count / len(doc_ids) * 100) if doc_ids else 0,
    )

    # Embed uncached texts in parallel
    new_vectors: dict[str, np.ndarray[Any, np.dtype[np.float32]]] = {}
    if uncached_texts:
        matrix = _embed_texts_parallel(client, uncached_texts, task_type="RETRIEVAL_DOCUMENT")
        for i, nid in enumerate(uncached_ids):
            new_vectors[nid] = matrix[i]

    # Assemble final matrix in doc_ids order
    final_rows: list[np.ndarray[Any, np.dtype[np.float32]]] = []
    for nid in doc_ids:
        if nid in new_vectors:
            final_rows.append(new_vectors[nid])
        else:
            cached_vec = cache.get(nid, current_hashes[nid])
            if cached_vec is not None:
                final_rows.append(cached_vec)
            else:
                # Should not happen, but fallback to zero vector
                final_rows.append(np.zeros(EMBEDDING_DIM, dtype=np.float32))

    final_matrix = np.array(final_rows, dtype=np.float32) if final_rows else np.zeros((0, EMBEDDING_DIM), dtype=np.float32)

    # Update and save cache
    if cache_dir:
        updated_cache = _EmbeddingCache(hashes=current_hashes, vectors={}, key=key)
        for i, nid in enumerate(doc_ids):
            updated_cache.vectors[nid] = final_matrix[i]
        updated_cache.save(cache_dir)

    logger.info("Built embedding index: %d documents, %d dimensions", len(doc_ids), EMBEDDING_DIM)
    return EmbeddingIndex(doc_ids=doc_ids, matrix=final_matrix)


def embed_query(query: str, client: genai.Client | None = None) -> list[float]:
    """Embed a search query for use with EmbeddingIndex.search().

    Args:
        query: Search query text.
        client: Optional pre-initialized Gemini client. Created from env vars if None.

    Returns:
        List of floats representing the query embedding.
    """
    if client is None:
        client = _init_genai_client()

    matrix = _embed_texts_parallel(client, [query], task_type="RETRIEVAL_QUERY", max_workers=1)
    return matrix[0].tolist()


def make_cached_embed_query(client: genai.Client) -> Callable[[str], list[float]]:
    """Create an LRU-cached embed_query that captures the client via closure.

    The ``client`` argument is unhashable, so we wrap ``embed_query`` in a
    closure that only takes the hashable query string, making it safe for
    ``functools.lru_cache``.
    """

    @functools.lru_cache(maxsize=100)
    def _cached(query: str) -> list[float]:
        return embed_query(query, client=client)

    return _cached
