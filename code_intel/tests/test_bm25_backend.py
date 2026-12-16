"""BM25Index on bm25s: the same scores as the earlier pure-Python index, the faster on-disk format, legacy loads."""

from __future__ import annotations

import json
import math

import pytest

from search.bm25 import BM25Index, build_bm25_index
from search.tokenizer import tokenize

DOCS = {
    "orders": "place order for cart, cancel order",
    "cart": "cart add item quantity",
    "checkout": "checkout cart total order",
    "flags": "dark mode flag",
    "empty": "",
}


def _expected(query: str, k1: float = 1.5, b: float = 0.75) -> dict[str, float]:
    """Okapi BM25 with Lucene idf, computed by hand (the formula the earlier index used)."""
    toks = {d: tokenize(t) for d, t in DOCS.items()}
    n = len(toks)
    avgdl = sum(len(t) for t in toks.values()) / n
    out: dict[str, float] = {}
    for d, terms in toks.items():
        score = 0.0
        for q in tokenize(query):
            tf = terms.count(q)
            if not tf:
                continue
            df = sum(1 for t in toks.values() if q in t)
            idf = math.log((n - df + 0.5) / (df + 0.5) + 1)
            score += idf * tf * (k1 + 1) / (tf + k1 * (1 - b + b * len(terms) / avgdl))
        if score > 0:
            out[d] = score
    return out


@pytest.mark.parametrize("query", ["order", "cart order", "dark mode", "quantity total"])
def test_scores_match_okapi_bm25(query):
    got = dict(build_bm25_index(DOCS).search(query, top_k=10))
    want = _expected(query)
    assert got.keys() == want.keys()
    for d in want:
        assert got[d] == pytest.approx(want[d], rel=1e-5)


def test_results_are_sorted_and_cut(tmp_path):
    hits = build_bm25_index(DOCS).search("cart order", top_k=2)
    assert len(hits) == 2
    assert hits[0][1] >= hits[1][1]


def test_unknown_terms_and_empty_index_return_nothing():
    assert build_bm25_index(DOCS).search("zebra") == []
    assert build_bm25_index({}).search("order") == []
    assert build_bm25_index({"a": "", "b": ""}).search("order") == []


def test_save_load_round_trip(tmp_path):
    index = build_bm25_index(DOCS)
    path = tmp_path / "bm25_index.json"
    index.save(path)
    assert (tmp_path / "bm25_index.bm25s").is_dir()
    loaded = BM25Index.load(path)
    assert loaded.doc_ids == index.doc_ids
    assert loaded.search("cart order") == index.search("cart order")
    index.save(path)  # saving over an existing index replaces it
    assert BM25Index.load(path).search("cart order") == index.search("cart order")


def test_loads_an_index_written_by_the_earlier_version(tmp_path):
    ids = list(DOCS)
    inverted: dict[str, dict[str, int]] = {}
    for i, d in enumerate(ids):
        for t in tokenize(DOCS[d]):
            inverted.setdefault(t, {}).setdefault(str(i), 0)
            inverted[t][str(i)] += 1
    path = tmp_path / "bm25_index.json"
    path.write_text(json.dumps({"doc_ids": ids, "inverted_index": inverted, "k1": 1.5, "b": 0.75, "doc_count": len(ids)}))
    assert BM25Index.load(path).search("cart order") == build_bm25_index(DOCS).search("cart order")


def test_allow_mask_filters_before_the_cut():
    index = build_bm25_index(DOCS)
    top = index.search("order", top_k=1)
    assert top[0][0] == "orders"
    filtered = index.search("order", top_k=1, allow=index.mask({"checkout", "flags", "missing-id"}))
    assert [d for d, _ in filtered] == ["checkout"]
