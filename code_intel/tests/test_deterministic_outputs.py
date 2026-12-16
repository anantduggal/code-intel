"""impact, context and callers print byte-identical answers for the same graph, whatever order it was stored in.

Query results come back in storage order, so two builds of one graph (say, row inserts vs a bulk COPY) can return
ties in different orders. Golden answers and A/B runs need byte-stable outputs.
"""

from __future__ import annotations

import random
from pathlib import Path

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.db import KuzuAdapter
from code_intel.graph import KnowledgeGraph
from code_intel.mcp.tools.callers import format_callers
from code_intel.mcp.tools.context import format_context
from code_intel.mcp.tools.impact import format_impact
from code_intel.mcp.tools.impact_answer import format_impact_answer
from code_intel.models import Edge, Node

TARGET = "shop/pricing.py:apply_discount:Function"


def _node(path: str, name: str, line: int, kind: NodeKind = NodeKind.FUNCTION, is_test: bool = False) -> Node:
    return Node(id=f"{path}:{name}:{kind.value}", name=name.rsplit(".", 1)[-1], kind=kind, file_path=path,
                start_line=line, end_line=line + 3, qualified_name=f"{path}:{name}", is_test=is_test)


def _shop() -> tuple[list[Node], list[Edge]]:
    """apply_discount has many equal-confidence callers, callees, tests at two depths and a class child."""
    nodes = [_node("shop/pricing.py", "apply_discount", 10), _node("shop/pricing.py", "round_cents", 30),
             _node("shop/pricing.py", "clamp", 40), _node("shop/pricing.py", "Discount", 50, NodeKind.CLASS),
             _node("shop/pricing.py", "SeasonalDiscount", 70, NodeKind.CLASS)]
    edges = [Edge(source_id=TARGET, target_id=nodes[1].id, type=EdgeType.CALLS, confidence=0.9),
             Edge(source_id=TARGET, target_id=nodes[2].id, type=EdgeType.CALLS, confidence=0.9),
             Edge(source_id=nodes[4].id, target_id=nodes[3].id, type=EdgeType.EXTENDS, confidence=1.0)]
    for i, mod in enumerate(["cart", "checkout", "orders", "invoice", "refunds", "widget"]):
        caller = _node(f"shop/{mod}.py", f"total_{mod}", 5 + i)
        nodes.append(caller)
        edges.append(Edge(source_id=caller.id, target_id=TARGET, type=EdgeType.CALLS, confidence=0.9))
        test = _node(f"tests/test_{mod}.py", f"test_{mod}_total", 3, is_test=True)
        nodes.append(test)
        edges.append(Edge(source_id=test.id, target_id=caller.id, type=EdgeType.CALLS, confidence=0.9))
    for mod in ("pricing", "discounts"):
        test = _node(f"tests/test_{mod}.py", "test_applies_discount", 8, is_test=True)
        nodes.append(test)
        edges.append(Edge(source_id=test.id, target_id=TARGET, type=EdgeType.CALLS, confidence=0.9))
    return nodes, edges


def _build(tmp: Path, seed: int) -> KuzuAdapter:
    nodes, edges = _shop()
    rng = random.Random(seed)
    rng.shuffle(nodes)
    rng.shuffle(edges)
    g = KnowledgeGraph()
    for n in nodes:
        g.add_node(n)
    for e in edges:
        g.add_edge(e)
    with KuzuAdapter(tmp / f"g{seed}.db") as writer:
        writer.init_db()
        writer.bulk_load(g)
    reader = KuzuAdapter(tmp / f"g{seed}.db")
    reader.init_db(read_only=True)
    return reader


def _answers(adapter: KuzuAdapter) -> dict[str, str]:
    return {
        "impact": format_impact(TARGET, adapter, 3, "", include=["all"]),
        "impact_answer": format_impact_answer(TARGET, adapter, 3, "", symbols=None, include=["all"]),
        "impact_answer_short": format_impact_answer(TARGET, adapter, 3, "", symbols=None),
        "context": format_context(TARGET, adapter, "", include_hints=False, include=["all"]),
        "context_small_limit": format_context(TARGET, adapter, "", include_hints=False, include=["callers", "callees"]),
        "callers": format_callers(TARGET, adapter, ""),
        "context_class": format_context("shop/pricing.py:Discount:Class", adapter, "", include_hints=False,
                                        include=["all"]),
    }


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_answers_do_not_depend_on_storage_order(tmp_path, seed):
    base, other = _build(tmp_path, 0), _build(tmp_path, seed)
    try:
        a, b = _answers(base), _answers(other)
        for name in a:
            assert a[name] == b[name], name
    finally:
        base.close()
        other.close()


def test_tests_to_run_are_nearest_first(tmp_path):
    adapter = _build(tmp_path, 0)
    try:
        out = format_impact_answer(TARGET, adapter, 3, "", symbols=None)
        line = next(row for row in out.splitlines() if row.startswith("Tests to run"))
        listed = line.split(": ", 1)[1].split(", ")
        assert listed[:2] == ["tests/test_discounts.py", "tests/test_pricing.py"]  # depth 1, then alphabetical
    finally:
        adapter.close()


def test_callees_that_tie_on_file_and_line_keep_one_order():
    """Two callees on the same line (or both without a line) tie on (score, file, line): the id decides, not the row
    order Kuzu returns them in, so the same one survives the limit in every build."""
    from code_intel.mcp.tools.impact import _batch_callees

    rows = [("shop/a.py:f:Function", "f", "Function", "shop/a.py", 3, 1.0),
            ("shop/a.py:g:Function", "g", "Function", "shop/a.py", 3, 1.0),
            ("shop/a.py:h:Function", "h", "Function", "shop/a.py", None, 1.0)]

    class Rows:
        def __init__(self, order):
            self.order = order

        def query(self, cypher, params=None):
            return [] if "DEFINES" in cypher or "CONTAINS" in cypher else list(self.order)

    import code_intel.mcp.tools.impact as impact

    original = impact._seed_members
    impact._seed_members = lambda adapter, symbol_id: []
    try:
        one = [c["id"] for c in _batch_callees(Rows(rows), "shop/b.py:main:Function", limit=2)]
        two = [c["id"] for c in _batch_callees(Rows(rows[::-1]), "shop/b.py:main:Function", limit=2)]
    finally:
        impact._seed_members = original
    assert one == two == ["shop/a.py:h:Function", "shop/a.py:f:Function"]
