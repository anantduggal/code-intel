"""Local embeddings: an open model run on this machine, with no API key and no network at build or query time.

The records embedded are the contextual body records (``generate_body_representations``): a graph header (file,
class, signature, top callers and callees), the symbol's metadata, then its source, cut to the model's
``max_chars``. Test symbols are not embedded. They make up 40-60% of the records, BM25 still finds them, and on the
concept sets they only crowd out the code a description is after.

Vectors are cached by content: the key is the hash of the exact text embedded plus ``model:dim:record-version``.
A rebuild embeds only the records whose text changed, and a symbol that moved or was renamed keeps its vector.

Models load from ``CODE_INTEL_MODEL_DIR`` (default ``~/.cache/code-intel/models``) and never download on their own:
``code-intel models pull`` fetches one, or set ``CODE_INTEL_MODEL_DOWNLOAD=1``. fastembed (with onnxruntime) is
optional; without it, or without the model files, search is lexical as before.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

import numpy as np

from code_intel.extras import LOCAL_SEARCH, how_to_add

logger = logging.getLogger(__name__)

MODEL_ENV = "CODE_INTEL_EMBED_MODEL"
MODEL_DIR_ENV = "CODE_INTEL_MODEL_DIR"
DOWNLOAD_ENV = "CODE_INTEL_MODEL_DOWNLOAD"
THREADS_ENV = "CODE_INTEL_EMBED_THREADS"
DEFAULT_MODEL_DIR = Path.home() / ".cache" / "code-intel" / "models"

#: Bump when the embedded text changes shape (header fields, truncation), so cached vectors are not reused.
RECORD_VERSION = "body-v2"

#: EmbeddingIndex files <name>.npy and <name>_doc_ids.json, apart from the Gemini index (embedding_index), so a
#: build with both never mixes vectors of two models in one file
INDEX_NAME = "embedding_local"
MANIFEST_FILE = "embedding_manifest.json"
CACHE_FILE = "embedding_local_cache.npz"

_RETRIEVAL_PREFIX = "Represent this sentence for searching relevant passages: "


@dataclass(frozen=True)
class ModelSpec:
    name: str
    dim: int
    query_prefix: str = ""
    doc_prefix: str = ""
    max_chars: int = 800
    #: RRF weight of the semantic list for this model (measured on the concept sets: see the lane STATUS)
    semantic_weight: float = 1.0


MODELS: dict[str, ModelSpec] = {
    spec.name: spec
    for spec in (
        ModelSpec("ibm-granite/granite-embedding-small-english-r2", 384, max_chars=800, semantic_weight=2.0),
        ModelSpec("minishlab/potion-retrieval-32M", 512, max_chars=2000, semantic_weight=1.0),
        ModelSpec("BAAI/bge-small-en-v1.5", 384, query_prefix=_RETRIEVAL_PREFIX, max_chars=800),
        ModelSpec("jinaai/jina-embeddings-v2-base-code", 768, max_chars=800),
    )
}
DEFAULT_MODEL = "ibm-granite/granite-embedding-small-english-r2"


class LocalEmbedder:
    """A fastembed model behind two calls: ``embed_documents`` and ``embed_query``."""

    def __init__(self, spec: ModelSpec, model: Any) -> None:
        self.spec = spec
        self._model = model

    @property
    def key(self) -> str:
        return f"local:{self.spec.name}:{self.spec.dim}:{RECORD_VERSION}"

    def document_text(self, record: str) -> str:
        return self.spec.doc_prefix + record[: self.spec.max_chars]

    def embed_documents(self, texts: list[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, self.spec.dim), dtype=np.float32)
        return _normalized(np.array(list(self._model.embed(texts, batch_size=32)), dtype=np.float32))

    def embed_query(self, query: str) -> np.ndarray:
        return _normalized(np.array([next(iter(self._model.embed([self.spec.query_prefix + query])))], dtype=np.float32))[0]


def _normalized(m: np.ndarray) -> np.ndarray:
    return m / (np.linalg.norm(m, axis=1, keepdims=True) + 1e-12)


def quiet_onnxruntime() -> None:
    """Turn onnxruntime's telemetry off before it is imported (gate: no telemetry on by default).

    onnxruntime 1.32 on macOS ships Microsoft 1DS telemetry: creating its environment persists a device id under
    ~/Library/Application Support and starts an event logger. ``disable_telemetry_events()`` only runs once that
    environment exists, so the ``ORT_DISABLE_TELEMETRY`` variable, read when the library loads, is what stops it.
    Measured: without it a build logs "Failed to persist telemetry device ID" (the sandbox refused the write); with it
    the line is gone. A user who sets the variable themselves keeps their value.
    """
    os.environ.setdefault("ORT_DISABLE_TELEMETRY", "1")


def turned_off(env: Mapping[str, str]) -> bool:
    """Whether the user has turned local embeddings off, for builds and for searches alike."""
    return env.get(MODEL_ENV, DEFAULT_MODEL).lower() in ("", "none", "off")


def load_local_embedder(env: Mapping[str, str] | None = None) -> LocalEmbedder | None:
    """The configured local model, or None (with the reason logged) when the extra or the model files are missing."""
    env = os.environ if env is None else env
    if turned_off(env):
        return None
    name = env.get(MODEL_ENV, DEFAULT_MODEL)
    spec = MODELS.get(name)
    if spec is None:
        logger.warning("%s=%r is not a known local model (%s)", MODEL_ENV, name, ", ".join(MODELS))
        return None
    quiet_onnxruntime()
    try:
        import onnxruntime
        from fastembed import TextEmbedding
    except ImportError:
        logger.info("Local embeddings off: %s", how_to_add(LOCAL_SEARCH))
        return None
    if hasattr(onnxruntime, "disable_telemetry_events"):
        onnxruntime.disable_telemetry_events()  # no telemetry by default
    threads = int(env.get(THREADS_ENV, "0")) or None
    try:
        model = TextEmbedding(
            spec.name,
            cache_dir=str(Path(env.get(MODEL_DIR_ENV, DEFAULT_MODEL_DIR)).expanduser()),
            local_files_only=env.get(DOWNLOAD_ENV, "") != "1",
            threads=threads,
        )
    except Exception as exc:  # noqa: BLE001 - fastembed raises ValueError / OSError variants for a missing model
        logger.info("Local embeddings off: model %s not available locally (%s); run `code-intel models pull`",
                    spec.name, str(exc).splitlines()[0][:200])
        return None
    return LocalEmbedder(spec, model)


# -- index build -----------------------------------------------------------------------------------------------


def embeddable_ids(graph: Any) -> list[str]:
    """Symbols with a body (functions, methods, classes, components...), tests left out, in a stable order."""
    from search.symbols import looks_like_test_path
    from search.text_repr import BODY_KINDS

    return sorted(
        n.id for n in graph.iter_nodes()
        if n.kind in BODY_KINDS and not n.is_test and not looks_like_test_path(n.file_path or "")
    )


@dataclass
class EmbedStats:
    records: int = 0  # vectors in the index
    rendered: int = 0  # body records generated for this build (the rest were carried over unchanged)
    embedded: int = 0  # texts sent to the model (cache misses)
    reused: int = 0  # records that got a vector without the model
    seconds: float = 0.0
    extra: dict[str, Any] = field(default_factory=dict)


def _text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:32]


def are_vectors(matrix: np.ndarray, count: int, dim: int) -> bool:
    """Whether a stored *matrix* is what a build stores: *count* rows of *dim* numbers."""
    return matrix.dtype == np.float32 and matrix.shape == (count, dim) and bool(np.isfinite(matrix).all())


def _load_cache(path: Path, key: str, dim: int) -> tuple[list[str], list[str], np.ndarray]:
    """(ids, text hashes, vectors) of the last build, row-aligned; empty when it was another model or dimension, and when the file is damaged."""
    empty: tuple[list[str], list[str], np.ndarray] = ([], [], np.zeros((0, 0), np.float32))
    if not path.exists():
        return empty
    try:
        with np.load(path, allow_pickle=False) as data:
            if str(data["key"]) != key:
                logger.info("Embedding cache was built for %s, not %s: embedding everything again", data["key"], key)
                return empty
            ids, hashes, vectors = data["ids"], data["hashes"], data["vectors"]
        if ids.shape == hashes.shape == (len(ids),) and are_vectors(vectors, len(ids), dim):
            return ids.tolist(), hashes.tolist(), vectors
        logger.info("Embedding cache %s does not hold a vector for each symbol: embedding everything again", path)
    except Exception as exc:  # noqa: BLE001 - it only saves work, and each part of its format fails in a way of its own
        logger.info("Embedding cache %s cannot be read (%s): embedding everything again", path, exc)
    return empty


def _save_cache(path: Path, key: str, ids: list[str], hashes: list[str], matrix: np.ndarray) -> None:
    tmp = path.with_suffix(".tmp.npz")
    np.savez(tmp, key=np.array(key), ids=np.array(ids, dtype=str), hashes=np.array(hashes, dtype="U32"),
             vectors=matrix)
    os.replace(tmp, path)


def build_local_embedding_index(
    records: Mapping[str, str],
    doc_ids: Iterable[str],
    output_dir: str | Path,
    embedder: LocalEmbedder,
    *,
    unchanged: Iterable[str] = (),
    render: Callable[[set[str]], Mapping[str, str]] | None = None,
) -> EmbedStats:
    """Give every id in ``doc_ids`` a vector of its body record, calling the model only for text never seen before.

    - ``unchanged``: ids whose record is known not to have changed since the last build (an incremental build's
      clean set). They keep last build's vector and hash without rendering their record: rendering reads source and
      walks the graph, which the incremental build was made to avoid.
    - Every other id is rendered (from ``records``, or ``render(missing ids)``), hashed, and looked up by content, so
      a moved or renamed symbol with the same text keeps its vector.
    - Only texts with a new hash go to the model. Ids that no longer exist are dropped.
    """
    from search.embeddings import EmbeddingIndex

    start = time.perf_counter()
    output_dir = Path(output_dir)
    wanted = list(doc_ids)
    prev_ids, prev_hashes, prev_vectors = _load_cache(output_dir / CACHE_FILE, embedder.key, embedder.spec.dim)
    prev_row = {i: n for n, i in enumerate(prev_ids)}
    prev_by_hash = {h: n for n, h in enumerate(prev_hashes)}
    clean = set(unchanged)

    row_hash: dict[str, str] = {}
    vectors: dict[str, np.ndarray] = {}
    for i in wanted:
        if i in clean and i in prev_row:
            n = prev_row[i]
            row_hash[i] = prev_hashes[n]
            vectors[prev_hashes[n]] = prev_vectors[n]
    need = [i for i in wanted if i not in row_hash]
    texts = {i: records[i] for i in need if i in records}
    lacking = {i for i in need if i not in texts}
    if lacking and render is not None:
        texts.update({i: t for i, t in render(lacking).items() if i in lacking})
    misses: dict[str, str] = {}
    for i in need:
        if i not in texts:
            continue
        text = embedder.document_text(texts[i])
        h = row_hash[i] = _text_hash(text)
        if h in vectors:
            continue
        if h in prev_by_hash:
            vectors[h] = prev_vectors[prev_by_hash[h]]
        else:
            misses.setdefault(h, text)
    if misses:
        vectors.update(zip(misses, embedder.embed_documents(list(misses.values()))))

    ids = [i for i in wanted if i in row_hash]  # an id with no record (no source on disk) gets no vector
    hashes = [row_hash[i] for i in ids]
    dim = embedder.spec.dim
    matrix = np.array([vectors[h] for h in hashes], dtype=np.float32) if ids else np.zeros((0, dim), np.float32)
    EmbeddingIndex(doc_ids=ids, matrix=matrix).save(output_dir / INDEX_NAME)
    _save_cache(output_dir / CACHE_FILE, embedder.key, ids, hashes, matrix)
    fresh = sum(1 for h in hashes if h in misses)
    stats = EmbedStats(records=len(ids), rendered=len(texts), embedded=len(misses), reused=len(ids) - fresh,
                       seconds=round(time.perf_counter() - start, 2))
    manifest = {"format": 2, "provider": "local", "model": embedder.spec.name, "dim": dim, "key": embedder.key,
                "records": stats.records, "rendered": stats.rendered, "embedded": stats.embedded,
                "seconds": stats.seconds}
    (output_dir / MANIFEST_FILE).write_text(json.dumps(manifest, indent=1))
    return stats


# -- query time ------------------------------------------------------------------------------------------------


def read_manifest(index_dir: str | Path) -> dict[str, Any] | None:
    try:
        manifest = json.loads((Path(index_dir) / MANIFEST_FILE).read_text())
    except (OSError, ValueError):
        return None
    return manifest if manifest.get("provider") == "local" else None


def load_local_semantic(
    index_dir: str | Path, embedder: LocalEmbedder | None = None, env: Mapping[str, str] | None = None
) -> tuple[Callable[[str, int], list[tuple[str, float]]], ModelSpec] | None:
    """The semantic retriever over a local embedding index, or None when there is none or its model is missing.

    The query must be embedded by the model that built the index; a different configured model is not used. The index names
    the model, it does not turn it on: ``off`` stays off."""
    from search.embeddings import EmbeddingIndex

    manifest = read_manifest(index_dir)
    if manifest is None:
        return None
    if embedder is None:
        env = dict(os.environ if env is None else env)
        if turned_off(env):
            return None
        env[MODEL_ENV] = manifest["model"]
        embedder = load_local_embedder(env)
    if embedder is None or embedder.key != manifest.get("key"):
        return None
    index = EmbeddingIndex.load(Path(index_dir) / INDEX_NAME)
    embed = lru_cache(maxsize=256)(embedder.embed_query)

    def semantic(query: str, k: int) -> list[tuple[str, float]]:
        return index.search(embed(query).tolist(), top_k=k)

    return semantic, embedder.spec
