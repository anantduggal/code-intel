"""Identifier-aware tokenizer: punctuation never sticks to words; identifiers match whole and by their parts."""

from __future__ import annotations

import json

import pytest

from code_intel.tests.shop_fixture import build_shop_repo
from search.bm25 import BM25Index, build_bm25_index
from search.engine import load_search_engine
from search.tokenizer import TOKENIZER_VERSION, tokenize


def test_punctuation_does_not_stick_to_words():
    assert tokenize("file, (file) file: 'file'") == ["file"] * 4


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("get_user_name", ["get_user_name", "get", "user", "name"]),
        ("HTTPResponse", ["httpresponse", "http", "response"]),
        ("getHTTPResponse", ["gethttpresponse", "get", "http", "response"]),
        ("__init__", ["__init__", "init"]),
        ("utf8", ["utf8", "utf", "8"]),
        ("OrderService.place", ["orderservice", "order", "service", "place"]),
        ("shop/orders.py", ["shop", "orders", "py"]),
        ("café_menu", ["café_menu", "café", "menu"]),
    ],
)
def test_identifiers_yield_whole_and_parts(text, expected):
    assert tokenize(text) == expected


def test_separators_alone_yield_nothing():
    assert tokenize(" _ , () -- ") == []


def test_a_quoted_constant_in_code_is_findable(tmp_path):
    repo, index_dir, _ = build_shop_repo(tmp_path)
    hits = load_search_engine(index_dir, repo).search("WELCOME10", top_k=3)
    assert hits[0].node_id == "shop/cart.py:apply_discount:Function"


def test_whole_identifier_outranks_documents_with_only_its_parts():
    index = build_bm25_index({
        "exact": "def add_item(self, sku)",
        "parts": "add an item to the list; add another item",
    })
    assert index.search("add_item")[0][0] == "exact"


def test_index_records_its_tokenizer(tmp_path):
    path = tmp_path / "bm25_index.json"
    build_bm25_index({"a": "cart"}).save(path)
    assert json.loads(path.read_text())["tokenizer"] == TOKENIZER_VERSION
    assert not BM25Index.load(path).needs_rebuild


def test_an_index_from_an_older_version_asks_for_a_rebuild(tmp_path):
    repo, index_dir, _ = build_shop_repo(tmp_path)
    engine = load_search_engine(index_dir, repo)
    assert engine.notice == ""
    header = json.loads((index_dir / "bm25_index.json").read_text())
    header.pop("tokenizer")
    (index_dir / "bm25_index.json").write_text(json.dumps(header))
    stale = load_search_engine(index_dir, repo)
    assert stale.meta.needs_rebuild
    assert "code-intel build" in stale.notice
