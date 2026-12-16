"""Fast paths for long queries change nothing: the same scores bit for bit, the same matched terms, the same literal hits.

An issue-length query repeats common words dozens of times and is longer than any source line. The fast paths
compute each distinct term once, gather matched terms through one slot array, and skip files whose lines are all
shorter than a piece of the query. These tests pin each one against the direct computation.
"""

from __future__ import annotations

import math

import numpy as np
import pytest

from code_intel.tests.shop_fixture import build_shop_repo
from search.bm25 import BM25Index
from search.engine import load_search_engine
from search.segments import write_segments
from search.tokenizer import tokenize


def _direct_scores(postings, tokens, k1, b):
    """The per-occurrence BM25 the fast path must equal: every token scored from scratch, in query order."""
    n = len(postings.lengths)
    scores = np.zeros(n, dtype=np.float32)
    for term in tokens:
        hits = list(postings.live(term))
        df = sum(len(ids) for ids, _ in hits)
        if not df:
            continue
        idf = np.float32(math.log(1 + (n - df + 0.5) / (df + 0.5)))
        for ids, tf in hits:
            tf = tf.astype(np.float32)
            norm = k1 * (1 - b + b * postings.lengths[ids] / postings.average)
            scores[ids] += (idf * ((tf * (k1 + 1)) / (tf + norm))).astype(np.float32)
    return scores


@pytest.fixture()
def segmented(tmp_path):
    docs = {
        "a": "the cart total is the sum of the items in the cart",
        "b": "apply the discount code to the order total",
        "c": "the order is placed when the customer pays for the order",
        "d": "find an order by id in the order store",
    }
    path = tmp_path / "bm25_index.json"
    write_segments(path, docs, incremental=False)
    docs["b"] = "apply a discount code to an order total twice"  # a second segment, with a dead row in the first
    write_segments(path, docs, incremental=True, dirty=frozenset({"b"}))
    return BM25Index.load(path)


def test_repeated_terms_score_bit_for_bit_as_scored_one_by_one(segmented):
    query = "the order total the the cart order the discount the order store unknownword the"
    tokens = tokenize(query)
    p = segmented._postings
    for k1, b in ((segmented.k1, segmented.b), (1.2, 0.5), (segmented.k1, segmented.b)):  # the norm cache follows (k1, b)
        fast, direct = p.scores(tokens, k1, b), _direct_scores(p, tokens, k1, b)
        assert fast.dtype == direct.dtype and np.array_equal(fast, direct)


def test_matched_terms_are_the_terms_each_document_contains(segmented):
    terms = ["order", "cart", "discount", "twice", "unknownword"]
    assert segmented.terms_in(["d", "b", "a", "missing"], terms) == {
        "d": {"order"},
        "b": {"order", "discount", "twice"},
        "a": {"cart"},
        "missing": set(),
    }


def test_literal_skip_keeps_matches_that_span_lines_and_drops_only_impossible_ones(tmp_path):
    root, index_dir, _ = build_shop_repo(tmp_path)
    literal = load_search_engine(index_dir, root).literal
    assert literal is not None
    spanning = 'if qty <= 0:\n            raise ValueError("quantity must be a positive number of units")'
    assert literal.search(spanning)[0] == "shop/cart.py:Cart.add_item:Method"
    assert literal.search("self.items.append((product_id, qty))") == ["shop/cart.py:Cart.add_item:Method"]
    longer_than_any_line = "the cart " * 40
    assert literal.search(longer_than_any_line) == []
