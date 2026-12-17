"""Embedding neighbours: the functions whose code reads most like a changed function's, for design drift's siblings.

:func:`nearest` embeds the source of a changed function and of every candidate sibling with search's local embedding
model (:mod:`search.local_embed`: an open model run on this machine, no network) and returns the K closest. A
neighbour must also stand out from the rest of the repository: its cosine must reach the mean plus SD standard
deviations of the changed function's cosines to all candidates. So the bar is relative to the repository under review,
never a fixed number.

Without the optional model (fastembed and its files), :func:`nearest` returns nothing and design drift keeps its
structural siblings only. Each distinct text is embedded once per process.
"""

from __future__ import annotations

import hashlib
from typing import Any, Protocol

import numpy as np

from code_intel.models import Node
from code_intel.review.snapshot import Snapshot

K = 5  # at most this many embedding neighbours per changed function
SD = 2.0  # a neighbour's cosine is at least the mean plus SD standard deviations of all the candidates' cosines
MIN_CANDIDATES = 8  # fewer candidates give no stable mean and deviation


class Embedder(Protocol):
    """What :func:`nearest` needs of an embedder (``search.local_embed.LocalEmbedder`` has it)."""

    def document_text(self, record: str) -> str: ...

    def embed_documents(self, texts: list[str]) -> np.ndarray: ...


_state: dict[str, Any] = {"loaded": False, "embedder": None}
_vectors: dict[str, np.ndarray] = {}


def use_embedder(embedder: Embedder | None) -> None:
    """Set the embedder (a test's fake, or None to turn neighbours off); the cached vectors are dropped."""
    _state.update(loaded=True, embedder=embedder)
    _vectors.clear()


def embedder() -> Embedder | None:
    """The local embedding model, loaded once; None when fastembed or the model files are missing."""
    if not _state["loaded"]:
        from search.local_embed import load_local_embedder

        use_embedder(load_local_embedder())
    return _state["embedder"]


def source_text(snap: Snapshot, n: Node) -> str:
    """A function's own source, from its first line to its last."""
    lines = snap.lines(n.file_path)
    start, end = (n.start_line or 1) - 1, n.end_line or len(lines)
    return "\n".join(lines[start:end])


def vectors(model: Embedder, texts: list[str]) -> np.ndarray:
    """Unit vectors of the texts, each distinct text embedded once per process."""
    docs = [model.document_text(t) for t in texts]
    keys = [hashlib.sha1(d.encode()).hexdigest() for d in docs]
    todo = {k: d for k, d in zip(keys, docs) if k not in _vectors}
    if todo:
        _vectors.update(zip(todo, model.embed_documents(list(todo.values()))))
    return np.array([_vectors[k] for k in keys], dtype=np.float32)


def nearest(snap: Snapshot, n: Node, candidates: list[Node]) -> list[tuple[Node, float]]:
    """Up to K candidates whose code is closest to n's, each with its cosine, closest first; [] without a model."""
    model = embedder()
    if model is None or len(candidates) < MIN_CANDIDATES:
        return []
    matrix = vectors(model, [source_text(snap, n)] + [source_text(snap, m) for m in candidates]).astype(np.float64)
    cos = (matrix[1:] * matrix[0]).sum(axis=1)  # elementwise, not BLAS matmul: some BLAS builds warn spuriously
    bar = float(cos.mean() + SD * cos.std())
    order = np.argsort(-cos, kind="stable")[:K]
    return [(candidates[i], round(float(cos[i]), 3)) for i in order if cos[i] >= bar]
