"""Unit tests for pipeline.invariants on hand-built graphs."""

from __future__ import annotations

from click.testing import CliRunner

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline.invariants import check_invariants, diff_layer1
from pipeline.symbol_table import SymbolTable


def _shop_graph() -> KnowledgeGraph:
    g = KnowledgeGraph()
    g.add_node(Node(id="shop:shop:Folder", name="shop", kind=NodeKind.FOLDER, file_path="shop"))
    g.add_node(Node(id="shop/cart.py:cart.py:File", name="cart.py", kind=NodeKind.FILE, file_path="shop/cart.py"))
    g.add_node(Node(id="shop/cart.py:total:Function", name="total", kind=NodeKind.FUNCTION, file_path="shop/cart.py",
                    start_line=1, end_line=2))
    g.add_node(Node(id="shop/cart.py:add:Function", name="add", kind=NodeKind.FUNCTION, file_path="shop/cart.py",
                    start_line=4, end_line=5))
    g.add_node(Node(id="community:0:Community", name="cart", kind=NodeKind.COMMUNITY, file_path=""))
    g.add_edge(Edge("shop:shop:Folder", "shop/cart.py:cart.py:File", EdgeType.CONTAINS))
    g.add_edge(Edge("shop/cart.py:cart.py:File", "shop/cart.py:total:Function", EdgeType.DEFINES))
    g.add_edge(Edge("shop/cart.py:cart.py:File", "shop/cart.py:add:Function", EdgeType.DEFINES))
    g.add_edge(Edge("shop/cart.py:add:Function", "shop/cart.py:total:Function", EdgeType.CALLS, 1.0,
                    {"resolution_tier": "same_file"}))
    g.add_edge(Edge("shop/cart.py:add:Function", "community:0:Community", EdgeType.MEMBER_OF))
    return g


def _checks(g: KnowledgeGraph, **kw) -> set[str]:
    return {v.check for v in check_invariants(g, **kw)}


def test_clean_graph_has_no_violations() -> None:
    g = _shop_graph()
    assert check_invariants(g, baseline=g, tracked_files={"shop/cart.py"}) == []


def test_dangling_edge() -> None:
    g = _shop_graph()
    g.add_edge(Edge("shop/cart.py:add:Function", "shop/gone.py:x:Function", EdgeType.CALLS, 1.0,
                    {"resolution_tier": "same_file"}))
    assert "no_dangling_edges" in _checks(g)


def test_orphan_community() -> None:
    g = _shop_graph()
    g.add_node(Node(id="community:9:Community", name="empty", kind=NodeKind.COMMUNITY, file_path=""))
    assert "community_has_member" in _checks(g)


def test_nested_file_without_folder_parent() -> None:
    g = _shop_graph()
    g.add_node(Node(id="shop/orders.py:orders.py:File", name="orders.py", kind=NodeKind.FILE,
                    file_path="shop/orders.py"))
    assert "nested_paths_have_folder_parent" in _checks(g)
    # Root-level files have no folder parent by design.
    g.add_node(Node(id="setup.py:setup.py:File", name="setup.py", kind=NodeKind.FILE, file_path="setup.py"))
    assert {v.examples[0] for v in check_invariants(g) if v.check == "nested_paths_have_folder_parent"} == {
        "shop/orders.py:orders.py:File"}


def test_ghost_symbols_and_untracked_files() -> None:
    g = _shop_graph()
    g.add_node(Node(id="shop/old.py:gone:Function", name="gone", kind=NodeKind.FUNCTION, file_path="shop/old.py"))
    assert "symbols_have_file_node" in _checks(g)
    assert "file_nodes_are_tracked" in _checks(_shop_graph(), tracked_files={"shop/basket.py"})


def test_calls_need_known_tier_and_confidence_range() -> None:
    g = _shop_graph()
    g.add_edge(Edge("shop/cart.py:total:Function", "shop/cart.py:add:Function", EdgeType.CALLS, 1.5, {}))
    assert {"calls_have_known_tier", "confidence_in_range"} <= _checks(g)


def test_count_bands_against_baseline() -> None:
    base = _shop_graph()
    for i in range(30):
        base.add_node(Node(id=f"shop/cart.py:f{i}:Function", name=f"f{i}", kind=NodeKind.FUNCTION,
                           file_path="shop/cart.py"))
        base.add_edge(Edge("shop/cart.py:cart.py:File", f"shop/cart.py:f{i}:Function", EdgeType.DEFINES))
    cand = _shop_graph()
    checks = _checks(cand, baseline=base)
    assert "node_count_band:Function" in checks
    assert "edge_count_band:DEFINES" in checks
    # Within slack: no band violation.
    assert not any(c.startswith("edge_count_band") for c in _checks(_shop_graph(), baseline=_shop_graph()))


def test_diff_layer1_ignores_layer2_and_sees_spans() -> None:
    a, b = _shop_graph(), _shop_graph()
    b.add_node(Node(id="community:5:Community", name="x", kind=NodeKind.COMMUNITY, file_path=""))
    b.add_edge(Edge("shop/cart.py:total:Function", "community:5:Community", EdgeType.MEMBER_OF))
    assert diff_layer1(a, b).empty
    b.get_node("shop/cart.py:total:Function").start_line = 3
    d = diff_layer1(a, b)
    assert not d.empty and d.summary()["stale_nodes"] == {"Function": 1}


def test_check_command_exit_codes(tmp_path) -> None:
    from code_intel.cli import cli

    good = tmp_path / "good"
    good.mkdir()
    KnowledgeGraph.serialize(_shop_graph(), SymbolTable(), good / "graph.pickle")
    res = CliRunner().invoke(cli, ["check", "--db", str(good / "graph.db")])
    assert res.exit_code == 0, res.output
    assert "0 violations" in res.output

    bad = tmp_path / "bad"
    bad.mkdir()
    g = _shop_graph()
    g.add_node(Node(id="community:9:Community", name="empty", kind=NodeKind.COMMUNITY, file_path=""))
    KnowledgeGraph.serialize(g, SymbolTable(), bad / "graph.pickle")
    res = CliRunner().invoke(cli, ["check", "--db", str(bad / "graph.db"), "--baseline", str(good / "graph.db")])
    assert res.exit_code == 1
    assert "community_has_member" in res.output


def test_remove_orphan_layer2_nodes() -> None:
    g = _shop_graph()
    g.add_node(Node(id="community:9:Community", name="empty", kind=NodeKind.COMMUNITY, file_path=""))
    g.add_node(Node(id="process:checkout:Process", name="checkout", kind=NodeKind.PROCESS, file_path=""))
    g.add_node(Node(id="process:cart:Process", name="cart", kind=NodeKind.PROCESS, file_path=""))
    g.add_edge(Edge("shop/cart.py:add:Function", "process:cart:Process", EdgeType.STEP_IN_PROCESS))
    assert g.remove_orphan_layer2_nodes() == (1, 1)
    assert g.get_node("community:9:Community") is None
    assert g.get_node("process:checkout:Process") is None
    # Communities and processes that still have members stay.
    assert g.get_node("community:0:Community") is not None
    assert g.get_node("process:cart:Process") is not None
    assert check_invariants(g) == []
    assert g.remove_orphan_layer2_nodes() == (0, 0)
