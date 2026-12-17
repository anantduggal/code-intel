"""BM25 keyword index (Okapi BM25, k1=1.5, b=0.75) on the ``bm25s`` engine.

Scoring is ``idf * tf * (k1 + 1) / (tf + k1 * (1 - b + b * dl / avgdl))`` with ``idf = ln((N - df + 0.5) / (df + 0.5) + 1)``
-- bm25s ``method="atire", idf_method="lucene"`` -- the same scores the earlier pure-Python index produced.  Tokens
come from ``search.tokenizer.tokenize`` on both sides.

On disk, ``save(path)`` writes a small JSON header at ``path`` (doc ids and parameters) and the score matrix in a
sibling ``<stem>.bm25s/`` directory, which loads an order of magnitude faster than the old all-JSON inverted index.
``load`` still reads the old format (an ``inverted_index`` inside the JSON), so indexes built by earlier versions
keep working until the next build.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
from collections.abc import Collection, Sequence
from pathlib import Path
from typing import Any

import bm25s
import numpy as np

from search.segments import FORMAT, Postings
from search.tokenizer import TOKENIZER_VERSION, tokenize

logger = logging.getLogger(__name__)

_FORMAT = "bm25s-v1"


def _model(k1: float, b: float) -> bm25s.BM25:
    return bm25s.BM25(k1=k1, b=b, method="atire", idf_method="lucene")


class BM25Index:
    """BM25 index over documents identified by string ids.

    Build with ``add_document`` + ``build`` (or ``build_bm25_index``), query with ``search``.
    """

    def __init__(self, k1: float = 1.5, b: float = 0.75):
        self.k1 = k1
        self.b = b
        self.doc_ids: list[str] = []
        #: Tokenizer the index was built with (None: an index from before versions were recorded).
        self.tokenizer: str | None = TOKENIZER_VERSION
        self._postings: Postings | None = None
        self._pending: list[list[str]] = []
        self._engine: bm25s.BM25 | None = None
        self._index_of: dict[str, int] | None = None

    @property
    def doc_count(self) -> int:
        return len(self.doc_ids)

    @property
    def needs_rebuild(self) -> bool:
        """True when the index was built with another tokenizer than the one queries use now."""
        return self.tokenizer != TOKENIZER_VERSION

    def add_document(self, doc_id: str, text: str) -> None:
        """Add a document. Call build() after all documents are added."""
        self.doc_ids.append(doc_id)
        self._pending.append(tokenize(text))

    def build(self) -> None:
        """Compute the score matrix. Call after all documents are added."""
        if self.doc_ids and any(self._pending):
            engine = _model(self.k1, self.b)
            engine.index(self._pending, show_progress=False)
            self._engine = engine
        self._pending = []

    def prepare_lookup(self, body: BM25Index | None = None) -> None:
        """Prepare one row map for matching search terms in this server revision.

        Metadata and body have independent files, but usually the same document
        order. Share their immutable IDs and lookup table only after checking
        every row. Older or partial builds may differ even at the same size.
        """
        if self._index_of is None:
            self._index_of = {d: i for i, d in enumerate(self.doc_ids)}
        if body is not None and body.doc_ids == self.doc_ids:
            body.doc_ids = self.doc_ids.copy()
            body._index_of = self._index_of

    def index_of(self, doc_id: str) -> int | None:
        if self._index_of is None:
            self.prepare_lookup()
        return self._index_of.get(doc_id)

    def document_frequency(self, token: str) -> int:
        """How many current documents contain ``token`` (0 for a token the index has never seen)."""
        if self._postings is not None:
            return sum(len(ids) for ids, _ in self._postings.live(token))
        if self._engine is not None and token in self._engine.vocab_dict:
            return int(self._engine.get_scores([token]).astype(bool).sum())
        return 0

    def has_term(self, token: str) -> bool:
        """True when some document contains ``token`` (an already tokenized term)."""
        if self._postings is not None:
            return any(len(ids) for ids, _ in self._postings.live(token))
        return self._engine is not None and token in self._engine.vocab_dict

    def terms_in(self, doc_ids: Sequence[str], tokens: Sequence[str]) -> dict[str, set[str]]:
        """For each of ``doc_ids``, the subset of ``tokens`` its document contains."""
        out: dict[str, set[str]] = {d: set() for d in doc_ids}
        rows = {i: d for d in doc_ids if (i := self.index_of(d)) is not None}
        if not rows:
            return out
        # slot[row] = position in ``names`` for the wanted rows, -1 elsewhere: one gather per posting list instead of
        # an np.isin sort per token (~300 distinct tokens x 100 results for an issue: 7 ms -> under 2 ms on Django).
        names = list(rows.values())
        slot = np.full(self.doc_count, -1, dtype=np.int64)
        slot[np.fromiter(rows, dtype=np.int64)] = np.arange(len(names))

        def mark(token: str, ids: np.ndarray) -> None:
            hit = slot[ids]
            for j in hit[hit >= 0]:
                out[names[j]].add(token)

        if self._postings is not None:
            for token in tokens:
                for ids, _ in self._postings.live(token):
                    mark(token, ids)
            return out
        if self._engine is None:
            return out
        indices, indptr = self._engine.scores["indices"], self._engine.scores["indptr"]
        for token in tokens:
            tid = self._engine.vocab_dict.get(token)
            if tid is not None:
                mark(token, indices[indptr[tid] : indptr[tid + 1]])
        return out

    def mask(self, allowed: Collection[str]) -> np.ndarray:
        """Boolean mask over this index's documents for a set of allowed doc ids (for ``search(allow=...)``)."""
        mask = np.zeros(self.doc_count, dtype=bool)
        for doc_id in allowed:
            i = self.index_of(doc_id)
            if i is not None:
                mask[i] = True
        return mask

    def search(self, query: str, top_k: int = 20, allow: np.ndarray | None = None) -> list[tuple[str, float]]:
        """Top ``top_k`` (doc_id, score) pairs with a positive score, best first.

        ``allow`` is an optional boolean mask (see ``mask``): documents outside it are dropped *before* the top-k cut,
        so a filter never shortens the result list while other matching documents exist.
        """
        return self.search_tokens(tokenize(query), top_k, allow)

    def search_tokens(self, tokens: list[str], top_k: int = 20, allow: np.ndarray | None = None) -> list[tuple[str, float]]:
        """``search`` for a query that is already tokens."""
        if self._postings is not None:
            scores = self._postings.scores(tokens, self.k1, self.b)
        elif self._engine is not None:
            tokens = [t for t in tokens if t in self._engine.vocab_dict]
            if not tokens:
                return []
            scores = self._engine.get_scores(tokens)
        else:
            return []
        if allow is not None:
            scores = np.where(allow, scores, 0.0)
        hits = np.flatnonzero(scores > 0)
        if hits.size == 0:
            return []
        if hits.size > top_k:
            part = np.argpartition(-scores[hits], top_k - 1)[:top_k]
            hits = hits[part]
        order = hits[np.lexsort((hits, -scores[hits]))]  # score desc, then doc order (deterministic ties)
        return [(self.doc_ids[i], float(scores[i])) for i in order[:top_k]]

    # -- persistence --
    def _arrays_dir(self, path: Path) -> Path:
        return path.with_name(path.stem + ".bm25s")

    def save(self, path: str | Path) -> None:
        """Write the JSON header at ``path`` and the score matrix beside it."""
        if self._postings is not None:
            raise ValueError("Use write_segments to update a segmented index")
        path = Path(path)
        arrays = self._arrays_dir(path)
        if arrays.exists():
            shutil.rmtree(arrays)
        if self._engine is not None:
            self._engine.save(str(arrays))
        header: dict[str, Any] = {
            "format": _FORMAT,
            "arrays": arrays.name if self._engine is not None else None,
            "doc_ids": self.doc_ids,
            "tokenizer": self.tokenizer,
            "k1": self.k1,
            "b": self.b,
        }
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(header))
        os.replace(tmp, path)
        logger.info("Saved BM25 index (%d docs) to %s", self.doc_count, path)

    @classmethod
    def load(cls, path: str | Path) -> BM25Index:
        path = Path(path)
        data = json.loads(path.read_text())
        index = cls(k1=data.get("k1", 1.5), b=data.get("b", 0.75))
        index.doc_ids = list(data["doc_ids"])
        index.tokenizer = data.get("tokenizer")
        if data.get("format") == FORMAT:
            index._postings = Postings(path, data)
        elif data.get("format") == _FORMAT:
            if data.get("arrays"):
                index._engine = bm25s.BM25.load(str(path.with_name(data["arrays"])), mmap=True)
        elif "inverted_index" in data:
            # Index written by an earlier version: rebuild the matrix from its postings (same tokens, same tf).
            docs: list[list[str]] = [[] for _ in index.doc_ids]
            for term, postings in data["inverted_index"].items():
                for doc_idx, tf in postings.items():
                    docs[int(doc_idx)].extend([term] * tf)
            index._pending = docs
            index.build()
            logger.info("Converted a legacy BM25 index at %s in memory -- rebuild to store the faster format", path)
        else:
            raise ValueError(f"unrecognised BM25 index format in {path}")
        logger.info("Loaded BM25 index (%d docs) from %s", index.doc_count, path)
        return index


def build_bm25_index(text_representations: dict[str, str], k1: float = 1.5, b: float = 0.75) -> BM25Index:
    """Build a BM25 index from ``node_id -> text`` representations."""
    index = BM25Index(k1=k1, b=b)
    for doc_id, text in text_representations.items():
        index.add_document(doc_id, text)
    index.build()
    logger.info("Built BM25 index: %d documents", index.doc_count)
    return index
