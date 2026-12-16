import random

import numpy as np
import pytest

from search.bm25 import BM25Index, build_bm25_index
from search.segments import write_segments


def test_delta_ranking_and_compaction(tmp_path):
    path = tmp_path / "body.json"
    docs = {"a": "cat cat dog", "b": "dog", "c": "", "d": "cat"}
    assert write_segments(path, docs, incremental=False) == 4
    assert write_segments(path, docs, incremental=True) == 0
    docs.pop("a")
    docs["b"] = "cat"
    docs["e"] = "cat cat cartShop2"
    assert write_segments(path, docs, incremental=True) == 2
    rng = random.Random(42)
    for i in range(20):
        docs[str(i)] = " ".join(rng.choices(["cat", "dog", "cartShop2", "店", "fish"], k=i+1))
        docs = dict(reversed(list(docs.items())))
        write_segments(path, docs, incremental=True)
        actual = BM25Index.load(path)
        expected = build_bm25_index(docs)
        assert actual.doc_ids == expected.doc_ids
        for query in ["cat", "dog dog", "cartShop2", "cat dog fish", "店", "unknown"]:
            for mask in (None, np.arange(len(docs)) % 2 == 0):
                got = actual.search(query, 100, mask)
                want = expected.search(query, 100, mask)
                assert [x for x, _ in got] == [x for x, _ in want]
                assert [v for _, v in got] == pytest.approx([v for _, v in want], rel=1e-6)


def test_legacy_to_empty(tmp_path):
    path = tmp_path / "body.json"
    build_bm25_index({"a": "abc"}).save(path)
    for docs in ({"a": ""}, {}, {"b": "abc"}, {}):
        write_segments(path, docs, incremental=True)
        assert BM25Index.load(path).search("abc") == build_bm25_index(docs).search("abc")


def test_deleted_terms_and_tokenizer_migration(tmp_path):
    import json
    path = tmp_path / "meta.json"
    docs = {"a": "obsolete", "b": "cart"}
    write_segments(path, docs, incremental=False)
    docs["a"] = "newCart"
    assert write_segments(path, docs, incremental=True, dirty=frozenset({"a"})) == 1
    index = BM25Index.load(path)
    assert not index.needs_rebuild
    assert not index.has_term("obsolete")
    assert index.has_term("newcart")
    assert index.terms_in(["a", "b"], ["obsolete", "newcart", "cart"]) == {"a": {"newcart", "cart"}, "b": {"cart"}}
    header = json.loads(path.read_text())
    header.pop("tokenizer")
    path.write_text(json.dumps(header))
    assert BM25Index.load(path).needs_rebuild
    assert write_segments(path, docs, incremental=True, dirty=frozenset()) == 2
