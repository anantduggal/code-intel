"""Answer-first replies: impact lists production code first and says how complete it is; counts are totals."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.db import KuzuAdapter
from code_intel.graph import KnowledgeGraph
from code_intel.mcp.tools.callers import format_callers
from code_intel.mcp.tools.context import format_context
from code_intel.mcp.tools.impact_answer import format_impact_answer
from code_intel.models import Edge, Node


def _node(path: str, name: str, line: int, kind: NodeKind = NodeKind.FUNCTION, **kw) -> Node:
    return Node(id=f"{path}:{name}:{kind.value}", name=name.split(".")[-1], kind=kind, file_path=path,
                start_line=line, end_line=line + 3, **kw)


@pytest.fixture()
def adapter(tmp_path: Path):
    """price <- cart_total <- checkout <- place_order <- api_order (a chain), plus a test and 12 callers of log."""
    g = KnowledgeGraph()
    chain = [
        _node("shop/pricing.py", "price", 5),
        _node("shop/cart.py", "Cart.cart_total", 20, kind=NodeKind.METHOD),
        _node("shop/checkout.py", "checkout", 8),
        _node("shop/orders.py", "place_order", 14),
        _node("shop/api.py", "api_order", 30),
    ]
    test = _node("tests/test_pricing.py", "test_price", 3, is_test=True)
    log = _node("shop/log.py", "log", 1)
    lonely = _node("shop/flags.py", "is_dark_mode", 2)
    loggers = [_node(f"shop/m{i}.py", f"step_{i}", 10 + i) for i in range(12)]
    for n in [*chain, test, log, lonely, *loggers]:
        g.add_node(n)
    for caller, callee in zip(chain[1:], chain):
        g.add_edge(Edge(source_id=caller.id, target_id=callee.id, type=EdgeType.CALLS, confidence=0.95))
    g.add_edge(Edge(source_id=test.id, target_id=chain[0].id, type=EdgeType.CALLS, confidence=0.95))
    for n in loggers:
        g.add_edge(Edge(source_id=n.id, target_id=log.id, type=EdgeType.CALLS, confidence=0.95))
    a = KuzuAdapter(tmp_path / "graph.db")
    a.init_db()
    a.bulk_load(g)
    return a


PRICE = "shop/pricing.py:price:Function"


def test_impact_lists_production_code_first_and_tests_as_files(adapter):
    out = format_impact_answer(PRICE, adapter, max_depth=5)
    assert out.startswith("## Changing `price` [shop/pricing.py:5] affects 4 symbols in 4 files, and 1 test in 1 file")
    assert out.index("Cart.cart_total") < out.index("checkout") < out.index("place_order")
    assert "`Cart.cart_total`:20 -- will break (direct caller)" in out
    assert "Tests to run (1 file): tests/test_pricing.py" in out
    assert "test_price" not in out.split("Tests to run")[0]


def test_no_callers_is_reported_as_unknown_risk(adapter):
    out = format_impact_answer("shop/flags.py:is_dark_mode:Function", adapter)
    assert "no callers found" in out
    assert "Risk unknown, not zero" in out


def test_a_depth_cut_makes_the_answer_a_lower_bound(adapter):
    assert "Lower bound" in format_impact_answer(PRICE, adapter, max_depth=2)
    assert "Lower bound" not in format_impact_answer(PRICE, adapter, max_depth=5)


def test_context_counts_are_totals_not_list_lengths(adapter):
    out = format_context("shop/log.py:log:Function", adapter, "", include=["callers"])
    assert "## Callers (12, showing 10)" in out
    assert "+2 more" in out
    assert "Callers: 12" in format_context("shop/log.py:log:Function", adapter, "")


def test_rows_use_names_the_tools_accept_back(adapter):
    out = format_callers(PRICE, adapter)
    assert "Cart.cart_total [shop/cart.py:20] (Method)" in out
    assert "-- id" not in out
