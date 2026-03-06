from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass, field
from pathlib import Path

from search.tokenizer import tokenize

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# BM25 Okapi helpers
# ---------------------------------------------------------------------------


def _idf(doc_freq: int, total_docs: int) -> float:
    """Inverse document frequency with standard BM25 Okapi formula."""
    return math.log((total_docs - doc_freq + 0.5) / (doc_freq + 0.5) + 1.0)


def _score_term(tf: int, idf: float, doc_len: int, avgdl: float, k1: float, b: float) -> float:
    """BM25 Okapi score for a single term in a single document."""
    numerator = tf * (k1 + 1)
    denominator = tf + k1 * (1 - b + b * doc_len / max(avgdl, 1.0))
    return idf * numerator / denominator


# ---------------------------------------------------------------------------
# BM25 Index
# ---------------------------------------------------------------------------


@dataclass
class BM25Index:
    """BM25 Okapi search index with inverted index for fast queries.

    Parameters:
        k1: Term frequency saturation parameter (default 1.5).
        b: Document length normalization parameter (default 0.75).
    """

    # Document data
    doc_ids: list[str] = field(default_factory=list)
    doc_lengths: list[int] = field(default_factory=list)
    doc_count: int = 0
    avgdl: float = 0.0

    # Inverted index: term -> {doc_index: term_frequency}
    inverted_index: dict[str, dict[int, int]] = field(default_factory=dict)

    # IDF cache: term -> idf_score (computed after all docs added)
    idf_cache: dict[str, float] = field(default_factory=dict)

    # Parameters
    k1: float = 1.5
    b: float = 0.75

    def add_document(self, doc_id: str, text: str) -> None:
        """Add a document to the index. Call build() after all documents are added."""
        tokens = tokenize(text)
        doc_idx = self.doc_count
        self.doc_ids.append(doc_id)
        self.doc_lengths.append(len(tokens))
        self.doc_count += 1

        for token in tokens:
            postings = self.inverted_index.setdefault(token, {})
            postings[doc_idx] = postings.get(doc_idx, 0) + 1

    def build(self) -> None:
        """Compute average document length and IDF scores. Call after all documents are added."""
        self.avgdl = sum(self.doc_lengths) / self.doc_count if self.doc_count > 0 else 0.0
        self.idf_cache = {term: _idf(len(postings), self.doc_count) for term, postings in self.inverted_index.items()}

    def search(self, query: str, top_k: int = 20) -> list[tuple[str, float]]:
        """Search the index and return top_k results as (doc_id, score) tuples sorted by relevance."""
        tokens = tokenize(query)
        if not tokens or self.doc_count == 0:
            return []

        # Collect candidate doc indices from inverted index
        candidates: dict[int, float] = {}
        for token in tokens:
            if token not in self.inverted_index:
                continue
            idf = self.idf_cache.get(token, 0.0)
            if idf == 0.0:
                continue
            for doc_idx, tf in self.inverted_index[token].items():
                score = _score_term(tf, idf, self.doc_lengths[doc_idx], self.avgdl, self.k1, self.b)
                candidates[doc_idx] = candidates.get(doc_idx, 0.0) + score

        # Sort by score descending, return top_k
        sorted_candidates = sorted(candidates.items(), key=lambda x: x[1], reverse=True)[:top_k]
        return [(self.doc_ids[doc_idx], score) for doc_idx, score in sorted_candidates]

    def save(self, path: str | Path) -> None:
        """Persist index to JSON file."""
        data = {
            "doc_ids": self.doc_ids,
            "doc_lengths": self.doc_lengths,
            "doc_count": self.doc_count,
            "avgdl": self.avgdl,
            "inverted_index": {term: {str(k): v for k, v in postings.items()} for term, postings in self.inverted_index.items()},
            "idf_cache": self.idf_cache,
            "k1": self.k1,
            "b": self.b,
        }
        with open(path, "w") as f:
            json.dump(data, f)
        logger.info("Saved BM25 index (%d docs) to %s", self.doc_count, path)

    @classmethod
    def load(cls, path: str | Path) -> BM25Index:
        """Load index from JSON file."""
        with open(path) as f:
            data = json.load(f)
        index = cls(
            doc_ids=data["doc_ids"],
            doc_lengths=data["doc_lengths"],
            doc_count=data["doc_count"],
            avgdl=data["avgdl"],
            inverted_index={term: {int(k): v for k, v in postings.items()} for term, postings in data["inverted_index"].items()},
            idf_cache=data["idf_cache"],
            k1=data["k1"],
            b=data["b"],
        )
        logger.info("Loaded BM25 index (%d docs) from %s", index.doc_count, path)
        return index


# ---------------------------------------------------------------------------
# Convenience builder for pipeline integration
# ---------------------------------------------------------------------------


def build_bm25_index(text_representations: dict[str, str], k1: float = 1.5, b: float = 0.75) -> BM25Index:
    """Build a BM25 index from text representations.

    Args:
        text_representations: Mapping of node_id -> text (from generate_text_representations).
        k1: BM25 term frequency saturation parameter.
        b: BM25 document length normalization parameter.

    Returns:
        A built BM25Index ready for searching.
    """
    index = BM25Index(k1=k1, b=b)
    for doc_id, text in text_representations.items():
        index.add_document(doc_id, text)
    index.build()
    logger.info("Built BM25 index: %d documents, %d unique terms", index.doc_count, len(index.inverted_index))
    return index
