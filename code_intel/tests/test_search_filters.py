"""Filters (tests, kinds, scope) apply before ranking, so a filtered list is never cut short."""

from __future__ import annotations

import pytest

from code_intel.mcp.tools.query import format_query_results
from code_intel.tests.shop_fixture import build_shop_repo
from search.engine import SearchEngine, load_search_engine
from search.hybrid import SearchResult

WIDGET = 'def render_widget(cart):\n    """Draw the cart widget."""\n    return "cart widget"\n'


@pytest.fixture()
def shop(tmp_path):
    repo, index_dir, graph = build_shop_repo(tmp_path, extra_files={"frontend/widget.py": WIDGET})
    return load_search_engine(index_dir, repo), graph


def _kind(graph, node_id):
    return graph.get_node(node_id).kind.value


def test_excluding_tests_still_fills_the_list(shop):
    engine, _ = shop
    everything = engine.search("checkout order cart", top_k=50)
    non_test = [r.node_id for r in everything if not r.node_id.startswith("tests/")]
    assert any(r.node_id.startswith("tests/") for r in everything)
    got = [r.node_id for r in engine.search("checkout order cart", top_k=3, include_tests=False)]
    assert got == non_test[:3]


def test_kinds_keep_only_those_kinds(shop):
    engine, graph = shop
    hits = engine.search("cart", top_k=10, kinds=["Class"])
    assert hits and {_kind(graph, r.node_id) for r in hits} == {"Class"}
    assert hits[0].node_id == "shop/cart.py:Cart:Class"


def test_kinds_also_filter_exact_name_pins(shop):
    engine, graph = shop
    hits = engine.search("Cart", top_k=5, kinds=["Method"])
    assert "shop/cart.py:Cart:Class" not in [r.node_id for r in hits]
    assert {_kind(graph, r.node_id) for r in hits} == {"Method"}


def test_scope_selects_the_repo(shop):
    engine, _ = shop
    fe = [r.node_id for r in engine.search("cart widget", top_k=10, scope="fe")]
    be = [r.node_id for r in engine.search("cart widget", top_k=10, scope="be")]
    assert fe and all(d.startswith("frontend/") for d in fe)
    assert be and not any(d.startswith("frontend/") for d in be)


def test_literal_list_respects_filters(shop):
    engine, _ = shop
    hits = engine.search("return checkout(", top_k=5, include_tests=False)
    assert all(not r.node_id.startswith("tests/") for r in hits)


def test_semantic_results_are_filtered(tmp_path):
    repo, index_dir, _ = build_shop_repo(tmp_path)
    test_id = "tests/test_checkout.py:test_checkout_places_order:Function"
    engine = load_search_engine(
        index_dir, repo, semantic=lambda q, k: [(test_id, 0.9), ("shop/checkout.py:checkout:Function", 0.8)]
    )
    hits = [r.node_id for r in engine.search("anything", top_k=5, mode="semantic", include_tests=False)]
    assert hits == ["shop/checkout.py:checkout:Function"]


def test_filters_need_the_symbol_index(shop):
    engine, _ = shop
    bare = SearchEngine(meta=engine.meta, text_reprs={}, symbols=None)
    assert not bare.can_filter
    assert bare.search("cart", top_k=3)
    with pytest.raises(ValueError, match="symbol index"):
        bare.search("cart", include_tests=False)


def test_prefiltered_results_are_not_filtered_again():
    page = SearchResult(node_id="frontend/cart.tsx:CartPage", score=1.0, text_snippet="cart page", bm25_rank=1, semantic_rank=None)
    shown = format_query_results([page], None, "", scope="be", prefiltered=True)
    hidden = format_query_results([page], None, "", scope="be")
    assert "CartPage [frontend/cart.tsx]" in shown
    assert "CartPage [frontend/cart.tsx]" not in hidden
