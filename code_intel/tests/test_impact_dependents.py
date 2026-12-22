"""Impact follows every dependent edge (not only CALLS), reaches a class through its members, ranks
downstream callees after callers, lists the tests that reach the symbol, and never calls an empty
result "safe"."""

from __future__ import annotations

from code_intel.constants import EdgeType, NodeKind
from code_intel.db import KuzuAdapter
from code_intel.graph import KnowledgeGraph
from code_intel.mcp.tools.impact import (
    _TIER_LIKELY_AFFECTED,
    _TIER_WILL_BREAK,
    _batch_bfs,
    _batch_callees,
    format_impact,
    rank_impact_files,
)
from code_intel.models import Edge, Node

CART = "shop/core.py:Cart:Class"
TOTAL = "shop/core.py:Cart.total:Method"
MAKE_CART = "shop/core.py:make_cart:Function"
PAY = "shop/checkout.py:pay:Function"
GIFT = "shop/special.py:GiftCart:Class"
WRAP = "shop/special.py:wrap:Function"
PRICE_OF = "shop/types.py:price_of:Function"
API_FILE = "shop/api.py:api.py:File"
ROUND = "shop/money.py:round_money:Function"
TEST_TOTAL = "tests/test_cart.py:test_total:Function"
LONELY = "shop/unused.py:lonely:Function"


def _node(nid: str, kind: NodeKind, line: int = 1, is_test: bool = False) -> Node:
    file_path, name, _ = nid.split(":")
    return Node(id=nid, name=name.rsplit(".", 1)[-1], kind=kind, file_path=file_path, start_line=line, is_test=is_test)


def _adapter(tmp_path) -> KuzuAdapter:
    g = KnowledgeGraph()
    for nid, kind in [
        (CART, NodeKind.CLASS), (TOTAL, NodeKind.METHOD), (MAKE_CART, NodeKind.FUNCTION), (PAY, NodeKind.FUNCTION),
        (GIFT, NodeKind.CLASS), (WRAP, NodeKind.FUNCTION), (PRICE_OF, NodeKind.FUNCTION), (API_FILE, NodeKind.FILE),
        (ROUND, NodeKind.FUNCTION), (LONELY, NodeKind.FUNCTION),
    ]:
        g.add_node(_node(nid, kind))
    g.add_node(_node(TEST_TOTAL, NodeKind.FUNCTION, is_test=True))
    for src, dst, etype, conf in [
        (CART, TOTAL, EdgeType.DEFINES, 1.0),
        (PAY, TOTAL, EdgeType.CALLS, 1.0),  # reaches Cart only through its member
        (GIFT, CART, EdgeType.EXTENDS, 1.0),
        (WRAP, GIFT, EdgeType.CALLS, 1.0),  # depth 2, through the subclass
        (PRICE_OF, CART, EdgeType.USES_TYPE, 1.0),
        (API_FILE, CART, EdgeType.IMPORTS, 1.0),
        (TEST_TOTAL, TOTAL, EdgeType.CALLS, 1.0),
        (TEST_TOTAL, MAKE_CART, EdgeType.CALLS, 1.0),
        (TOTAL, ROUND, EdgeType.CALLS, 0.8),
    ]:
        g.add_edge(Edge(source_id=src, target_id=dst, type=etype, confidence=conf))
    adapter = KuzuAdapter(tmp_path / "impact.db")
    adapter.init_db()
    adapter.bulk_load(g)
    return adapter


def _affected(tiers) -> dict[str, dict]:
    return {s["id"]: s for syms in tiers.values() for s in syms}


def test_class_impact_follows_members_subclasses_type_uses_and_imports(tmp_path) -> None:
    tiers = _batch_bfs(_adapter(tmp_path), CART, max_depth=3)
    affected = _affected(tiers)
    assert {PAY, GIFT, WRAP, PRICE_OF, API_FILE, TEST_TOTAL} <= set(affected)
    assert affected[GIFT]["via"] == "EXTENDS"
    assert affected[PRICE_OF]["via"] == "USES_TYPE"
    assert affected[API_FILE]["via"] == "IMPORTS"
    assert affected[WRAP]["depth"] == 2
    assert GIFT in {s["id"] for s in tiers[_TIER_WILL_BREAK]}
    assert TOTAL not in affected  # a member is part of the seed, not a dependent


def test_callees_are_ranked_after_callers_and_cut_at_k(tmp_path) -> None:
    adapter = _adapter(tmp_path)
    callees = _batch_callees(adapter, TEST_TOTAL)
    assert [c["id"] for c in callees][:2] in ([TOTAL, MAKE_CART], [MAKE_CART, TOTAL])
    tiers = _batch_bfs(adapter, TOTAL, max_depth=3)
    files = rank_impact_files(tiers, _batch_callees(adapter, TOTAL), k=5, exclude_files={"shop/core.py"})
    assert files.index("shop/checkout.py") < files.index("shop/money.py")  # callers first
    assert len(rank_impact_files(tiers, [], k=1)) == 1


def test_a_test_seed_reports_what_it_exercises(tmp_path) -> None:
    out = format_impact(TEST_TOTAL, _adapter(tmp_path), 3, "", include=["all"])
    assert "EXERCISED BY THIS TEST" in out
    assert "total" in out and "make_cart" in out


def test_impact_lists_the_tests_that_reach_the_symbol(tmp_path) -> None:
    out = format_impact(CART, _adapter(tmp_path), 3, "")
    assert "tests/test_cart.py" in out
    (tmp_path / "full").mkdir()
    assert "via EXTENDS" in format_impact(CART, _adapter(tmp_path / "full"), 3, "", include=["all"])


def test_no_dependents_is_never_called_safe(tmp_path) -> None:
    out = format_impact(LONELY, _adapter(tmp_path), 3, "")
    assert "safe" not in out.lower()
    assert "not tracked" in out


def test_ranked_files_take_callees_only_for_a_test_seed(tmp_path) -> None:
    adapter = _adapter(tmp_path)
    assert "shop/core.py" in format_impact(TEST_TOTAL, adapter, 3, "").split("top 5): ", 1)[1]
    source_line = format_impact(TOTAL, adapter, 3, "").split("top 5): ", 1)[1].splitlines()[0]
    assert "shop/money.py" not in source_line  # a callee of a source seed is not ranked in


def test_every_kind_of_use_and_the_methods_of_every_kind_of_type_count(tmp_path) -> None:
    parse, load = "lib.rs:parse:Function", "main.rs:load:Function"
    sink, write, run = "sink.go:Sink:Interface", "sink.go:Sink.Write:Method", "main.go:run:Function"
    level, label, show = "level.rs:Level:Enum", "level.rs:Level.label:Method", "main.rs:show:Function"
    badge, page, use_row = "row.tsx:Badge:Component", "app.tsx:Page:Component", "row.tsx:useRow:Hook"
    g = KnowledgeGraph()
    for nid in (parse, load, sink, write, run, level, label, show, badge, page, use_row):
        g.add_node(_node(nid, NodeKind(nid.rsplit(":", 1)[1])))
    for src, dst, etype in [
        (load, parse, EdgeType.REFERENCES), (sink, write, EdgeType.DEFINES), (run, write, EdgeType.CALLS),
        (level, label, EdgeType.DEFINES), (show, label, EdgeType.CALLS),
        (page, badge, EdgeType.RENDERS), (page, use_row, EdgeType.USES_HOOK),
    ]:
        g.add_edge(Edge(source_id=src, target_id=dst, type=etype, confidence=1.0))
    adapter = KuzuAdapter(tmp_path / "impact.db")
    adapter.init_db()
    adapter.bulk_load(g)
    for changed, user in ((parse, load), (write, run), (level, show), (badge, page), (use_row, page)):
        assert [s["id"] for s in _batch_bfs(adapter, changed, max_depth=1)[_TIER_WILL_BREAK]] == [user]


def test_who_only_calls_an_interface_s_method_breaks_with_the_method_not_with_the_interface(tmp_path) -> None:
    """The caller never names the interface: it breaks when this method changes, not when the interface gains another."""
    sink, write, sink_file = "sink.go:Sink:Interface", "sink.go:Sink.Write:Method", "sink.go:sink.go:File"
    run, take, both, far = (f"main.go:{n}:Function" for n in ("run", "take", "both", "far"))
    g = KnowledgeGraph()
    for nid in (sink_file, sink, write, run, take, both, far):
        g.add_node(_node(nid, NodeKind(nid.rsplit(":", 1)[1])))
    for src, dst, etype in [
        (sink_file, sink, EdgeType.DEFINES), (sink, write, EdgeType.DEFINES), (run, write, EdgeType.CALLS),
        (take, sink, EdgeType.USES_TYPE), (both, sink, EdgeType.USES_TYPE), (both, write, EdgeType.CALLS),
        (far, run, EdgeType.CALLS),
    ]:
        g.add_edge(Edge(source_id=src, target_id=dst, type=etype, confidence=1.0))
    adapter = KuzuAdapter(tmp_path / "impact.db")
    adapter.init_db()
    adapter.bulk_load(g)

    def rows(changed: str, tier: str) -> dict[str, int]:
        return {s["name"]: s["depth"] for s in _batch_bfs(adapter, changed, max_depth=3)[tier]}

    for changed in (sink, sink_file):
        assert rows(changed, _TIER_WILL_BREAK) == {"take": 1, "both": 1}
        assert rows(changed, _TIER_LIKELY_AFFECTED) == {"run": 1, "far": 2}
    assert rows(write, _TIER_WILL_BREAK) == {"run": 1, "both": 1}
