"""Zero-result discipline: an identifier nothing contains returns nothing, with a next step; weak hits show it."""

from __future__ import annotations

import pytest

from code_intel.mcp.tools.query import format_query_results
from code_intel.tests.shop_fixture import build_shop_repo
from search.engine import load_search_engine, looks_like_identifier


@pytest.fixture()
def engine(tmp_path):
    repo, index_dir, _ = build_shop_repo(tmp_path)
    return load_search_engine(index_dir, repo)


@pytest.mark.parametrize("query", ["zzqx_marker_no_such_string", "CartFrobnicator", "OrderService.plaec", "cart_v9"])
def test_an_identifier_nothing_contains_returns_nothing(engine, query):
    assert engine.is_unknown_identifier(query)
    assert engine.search(query) == []


@pytest.mark.parametrize(
    "query",
    ["apply_discount", "OrderService.place", "`find_order()`", "WELCOME10", "DARK_MODE_FLAG", "cart_total"],
)
def test_real_identifiers_still_return_results(engine, query):
    assert not engine.is_unknown_identifier(query)
    assert engine.search(query)


def test_an_identifier_only_in_source_text_counts_as_known(tmp_path):
    body = "def ship(order):\n    tracking_ref_xq = order.id\n    return tracking_ref_xq\n"
    repo, index_dir, _ = build_shop_repo(tmp_path, extra_files={"shop/shipping.py": body})
    engine = load_search_engine(index_dir, repo)
    assert next(r.node_id for r in engine.search("tracking_ref_xq")) == "shop/shipping.py:ship:Function"


def test_plain_words_and_short_names_are_not_judged(engine):
    assert not looks_like_identifier("empty cart")
    assert not looks_like_identifier("cart")
    assert not looks_like_identifier("a_b")  # too short to be sure it is not a fragment


def test_zero_results_reply_gives_next_steps():
    text = format_query_results([], None, "", query="CartFrobnicator")
    assert "grep -rn 'CartFrobnicator' ." in text
    assert "query `cart frobnicator`" in text


def test_multi_word_results_show_their_matched_terms(engine):
    results = engine.search("empty cart order", top_k=5)
    assert results[0].matched_terms
    assert all(set(r.matched_terms) <= {"empty", "cart", "order"} for r in results)
    weak = [r for r in results if len(r.matched_terms) == 1]
    text = format_query_results(results, None, "", query="empty cart order")
    assert "matched: " in text
    if weak:
        assert f"matched: {weak[0].matched_terms[0]}" in text


def test_single_term_queries_have_no_matched_terms_line(engine):
    assert all(not r.matched_terms for r in engine.search("cart", top_k=3))
