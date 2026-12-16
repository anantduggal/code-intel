"""Literal retriever: verbatim substring search mapped to the innermost enclosing symbol."""

from __future__ import annotations

import json

import pytest

from code_intel.tests.shop_fixture import build_shop_repo
from search.build import MANIFEST_FILE, load_source_roots
from search.engine import load_search_engine
from search.literal import LiteralIndex, looks_like_literal
from search.symbols import load_symbol_index


@pytest.fixture()
def shop(tmp_path):
    return build_shop_repo(tmp_path)


def _literal(shop) -> LiteralIndex:
    repo, index_dir, _ = shop
    symbols = load_symbol_index(index_dir)
    assert symbols is not None
    return LiteralIndex(symbols, {"": repo})


def test_error_message_maps_to_the_function_that_raises_it(shop):
    assert _literal(shop).search("order not found in the order store") == ["shop/orders.py:find_order:Function"]


def test_innermost_symbol_wins_over_its_class(shop):
    assert _literal(shop).search("cannot place an order for an empty cart") == ["shop/orders.py:OrderService.place:Method"]


def test_module_level_text_maps_to_the_file(shop):
    assert _literal(shop).search('"""Feature switches."""') == ["shop/flags.py:shop/flags.py:File"]


def test_non_test_files_come_first_and_ids_are_unique(shop):
    hits = _literal(shop).search("checkout(")
    assert hits[0].startswith("shop/")
    assert hits[-1].startswith("tests/")
    assert len(hits) == len(set(hits))


def test_allow_restricts_the_candidates(shop):
    hits = _literal(shop).search("checkout(", allow={"tests/test_checkout.py:test_checkout_places_order:Function"})
    assert hits == ["tests/test_checkout.py:test_checkout_places_order:Function"]


def test_short_and_missing_queries_return_nothing(shop):
    lit = _literal(shop)
    assert lit.search("ab") == []
    assert lit.search("this text is nowhere in the shop") == []


def test_data_and_doc_files_are_not_searched(tmp_path):
    repo, index_dir, graph = build_shop_repo(tmp_path, extra_files={"notes.md": "order not found in the order store\n"})
    assert graph.get_node("notes.md:notes.md:File") is not None
    symbols = load_symbol_index(index_dir)
    assert symbols is not None
    assert LiteralIndex(symbols, {"": repo}).search("order not found in the order store") == ["shop/orders.py:find_order:Function"]


def test_unreadable_files_are_skipped(shop):
    repo, _, _ = shop
    (repo / "shop/cart.py").unlink()
    assert _literal(shop).search("order not found in the order store") == ["shop/orders.py:find_order:Function"]


def test_looks_like_literal():
    assert looks_like_literal("order not found in the order store")
    assert looks_like_literal('code == "WELCOME10"')
    assert not looks_like_literal("find_order")
    assert not looks_like_literal("OrderService.place")
    assert not looks_like_literal("abc")


def test_engine_ranks_a_pasted_message_first(shop):
    repo, index_dir, _ = shop
    results = load_search_engine(index_dir, repo).search("quantity must be a positive number of units")
    assert results[0].node_id == "shop/cart.py:Cart.add_item:Method"
    assert "literal" in results[0].sources


def test_manifest_records_source_roots_and_falls_back_to_repo_root(shop, tmp_path):
    repo, index_dir, _ = shop
    recorded = json.loads((index_dir / MANIFEST_FILE).read_text())["source_roots"]
    assert recorded == {"": str(repo.resolve())}
    (index_dir / MANIFEST_FILE).write_text(json.dumps({"format": 1, "source_roots": {"": "/no/such/dir"}}))
    assert load_source_roots(index_dir, repo) == {"": repo}
