"""Symbol index and exact-name pinning in the search engine."""

from __future__ import annotations

import json

import pytest

from code_intel.tests.shop_fixture import build_shop_repo
from search.engine import load_search_engine
from search.symbols import SYMBOLS_FILE, SymbolEntry, SymbolIndex, load_symbol_index, normalize_name_query


@pytest.fixture()
def shop(tmp_path):
    return build_shop_repo(tmp_path)


def _entry(id_: str, kind: str = "Function", is_test: bool = False) -> SymbolEntry:
    path, key, _ = id_.rsplit(":", 2)
    return SymbolEntry(id_, key.rsplit(".", 1)[-1], key, kind, path, 1, 2, "be", is_test)


def test_build_writes_a_symbol_index_covering_every_node(shop):
    _, index_dir, graph = shop
    data = json.loads((index_dir / SYMBOLS_FILE).read_text())
    assert data["format"] == 1
    assert len(data["entries"]) == graph.node_count


def test_symbol_index_round_trips(shop, tmp_path):
    _, index_dir, _ = shop
    index = SymbolIndex.load(index_dir / SYMBOLS_FILE)
    index.save(tmp_path / "again.json")
    again = SymbolIndex.load(tmp_path / "again.json")
    assert again.entries == index.entries
    place = again.get("shop/orders.py:OrderService.place:Method")
    assert place is not None and (place.start_line, place.end_line) == (7, 11)


def test_exact_matches_name_method_key_and_id():
    index = SymbolIndex([_entry("shop/orders.py:OrderService.place:Method", "Method"), _entry("shop/orders.py:find_order:Function")])
    assert index.exact("find_order") == ["shop/orders.py:find_order:Function"]
    assert index.exact("OrderService.place") == ["shop/orders.py:OrderService.place:Method"]
    assert index.exact("place") == ["shop/orders.py:OrderService.place:Method"]
    assert index.exact("shop/orders.py:find_order:Function") == ["shop/orders.py:find_order:Function"]
    assert index.exact("`find_order()`") == ["shop/orders.py:find_order:Function"]


def test_exact_never_pins_multi_word_or_unknown_queries():
    index = SymbolIndex([_entry("shop/orders.py:find_order:Function")])
    assert index.exact("find order") == []
    assert index.exact("no_such_symbol") == []
    assert index.exact("") == []


def test_exact_orders_case_then_source_before_tests_then_kind():
    index = SymbolIndex(
        [
            _entry("tests/test_cart.py:Cart:Class", "Class", is_test=True),
            _entry("shop/cart.py:Cart.cart:Method", "Method"),
            _entry("shop/cart.py:Cart:Class", "Class"),
            _entry("shop/models.py:cart:Function"),
        ]
    )
    assert index.exact("Cart") == [
        "shop/cart.py:Cart:Class",  # case-exact, not a test, a class
        "tests/test_cart.py:Cart:Class",  # case-exact but a test
        "shop/models.py:cart:Function",  # case-insensitive match
        "shop/cart.py:Cart.cart:Method",
    ]


def test_communities_and_folders_are_never_pinned():
    index = SymbolIndex([_entry("community:3:Community", "Community"), _entry("shop:shop:Folder", "Folder")])
    assert index.exact("3") == []
    assert index.exact("shop") == []


def test_normalize_name_query():
    assert normalize_name_query("  `checkout()` ") == "checkout"
    assert normalize_name_query("'Cart'") == "Cart"


def test_exact_name_beats_symbols_that_mention_it(shop):
    """``checkout`` is mentioned by its test and its module; the definition must come first."""
    repo, index_dir, _ = shop
    engine = load_search_engine(index_dir, repo)
    results = engine.search("checkout", top_k=5)
    assert results[0].node_id == "shop/checkout.py:checkout:Function"
    assert "exact" in results[0].sources


def test_pinned_results_are_not_repeated(shop):
    repo, index_dir, _ = shop
    ids = [r.node_id for r in load_search_engine(index_dir, repo).search("checkout", top_k=20)]
    assert len(ids) == len(set(ids))


def test_include_tests_false_drops_test_symbols(shop):
    repo, index_dir, _ = shop
    ids = [r.node_id for r in load_search_engine(index_dir, repo).search("checkout", top_k=20, include_tests=False)]
    assert ids and not any(i.startswith("tests/") for i in ids)


def test_semantic_modes_need_a_provider(shop):
    repo, index_dir, _ = shop
    engine = load_search_engine(index_dir, repo)
    with pytest.raises(ValueError):
        engine.search("checkout", mode="hybrid")


def test_hybrid_mode_fuses_the_semantic_list(shop):
    repo, index_dir, _ = shop
    engine = load_search_engine(index_dir, repo, semantic=lambda q, k: [("shop/flags.py:is_dark_mode:Function", 0.9)])
    results = engine.search("which theme is on", top_k=5, mode="hybrid")
    assert results[0].node_id == "shop/flags.py:is_dark_mode:Function"
    assert results[0].semantic_rank == 1


def test_index_without_symbols_json_falls_back_to_the_graph_pickle(shop):
    repo, index_dir, _ = shop
    (index_dir / SYMBOLS_FILE).unlink()
    assert load_symbol_index(index_dir) is not None
    assert load_search_engine(index_dir, repo).search("checkout")[0].node_id == "shop/checkout.py:checkout:Function"
