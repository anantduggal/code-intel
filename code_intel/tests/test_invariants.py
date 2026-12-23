"""Unit tests for pipeline.invariants on hand-built graphs."""

from __future__ import annotations

from click.testing import CliRunner

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline.invariants import check_invariants, diff_layer1, layer2_report, search_ghosts, strict_violations
from pipeline.symbol_table import SymbolTable


def _get(graph: KnowledgeGraph, node_id: str) -> Node:
    """``graph.get_node`` for a node the test knows exists."""
    node = graph.get_node(node_id)
    assert node is not None, node_id
    return node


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


def _strict(a: KnowledgeGraph, b: KnowledgeGraph) -> set[str]:
    return {v.check for v in strict_violations(a, b)}


def test_strict_is_exact_where_count_bands_are_not() -> None:
    base = _shop_graph()
    assert strict_violations(_shop_graph(), base) == []

    conf = _shop_graph()  # same edge count, different confidence: the count band passes
    conf._edges = [Edge(e.source_id, e.target_id, e.type, 0.5, e.metadata) if e.type == EdgeType.CALLS else e
                   for e in conf.iter_edges()]
    assert "edge_count_band:CALLS" not in _checks(conf, baseline=base)
    assert _strict(conf, base) == {"strict_missing_edges", "strict_stale_edges", "strict_stored_edges"}

    span = _shop_graph()
    _get(span, "shop/cart.py:total:Function").end_line = 3
    assert _strict(span, base) == {"strict_missing_nodes", "strict_stale_nodes", "strict_stored_columns"}

    attrs = _shop_graph()
    _get(attrs, "shop/cart.py:total:Function").parameters = "(self, cart)"
    assert _strict(attrs, base) == {"strict_node_attrs", "strict_stored_columns"}

    dead = _shop_graph()  # Layer-2 metadata is a stored column too: it fails, and the report says which counts moved
    _get(dead, "shop/cart.py:total:Function").metadata = {"dead_status": "dead"}
    assert _strict(dead, base) == {"strict_stored_columns"}
    assert layer2_report(dead, base) == {"dead_status:dead": (1, 0)}


def test_strict_compares_every_stored_column() -> None:
    """File.size_bytes / line_count went stale, and the key-attribute comparison never looked at them."""
    base = _shop_graph()
    sized = _shop_graph()
    node = _get(sized, "shop/cart.py:total:Function")
    node.size_bytes, node.line_count = 999, 42
    [v] = strict_violations(sized, base)
    assert v.check == "strict_stored_columns" and v.count == 1
    assert "'size_bytes': 1" in v.message and "'line_count': 1" in v.message
    assert v.examples == ["shop/cart.py:total:Function [size_bytes, line_count]"]

    reordered = _shop_graph()  # the database stores metadata as JSON text, so key order is a difference
    n = _get(reordered, "shop/cart.py:total:Function")
    n.metadata = {"b": 1, "a": 2}
    base2 = _shop_graph()
    _get(base2, "shop/cart.py:total:Function").metadata = {"a": 2, "b": 1}
    assert _strict(reordered, base2) == {"strict_stored_columns"}


def test_strict_compares_coupling_exactly_and_reports_layer2() -> None:
    def coupled(count: int) -> KnowledgeGraph:
        g = _shop_graph()
        g.add_node(Node(id="shop/order.py:order.py:File", name="order.py", kind=NodeKind.FILE,
                        file_path="shop/order.py"))
        g.add_edge(Edge("shop/cart.py:cart.py:File", "shop/order.py:order.py:File", EdgeType.COUPLED_WITH, 1.0,
                        {"co_change_count": count}))
        return g

    assert strict_violations(coupled(3), coupled(3)) == []
    assert _strict(coupled(4), coupled(3)) == {"strict_coupling", "strict_stored_edges"}

    split = _shop_graph()  # a Layer-2 split is a stored difference now; layer2_report explains it
    split.add_node(Node(id="community:1:Community", name="cart2", kind=NodeKind.COMMUNITY, file_path=""))
    split.add_edge(Edge("shop/cart.py:total:Function", "community:1:Community", EdgeType.MEMBER_OF))
    assert _strict(split, _shop_graph()) == {"strict_stored_extra_nodes", "strict_stored_edges"}
    assert layer2_report(split, _shop_graph()) == {"edges:MEMBER_OF": (2, 1), "nodes:Community": (2, 1)}


def test_search_ghosts(tmp_path) -> None:
    import json

    g = _shop_graph()
    assert search_ghosts(g, tmp_path) is None  # no sidecars: nothing to check
    (tmp_path / "text_representations.json").write_text(json.dumps({"shop/cart.py:total:Function": "total"}))
    (tmp_path / "bm25_index.json").write_text(json.dumps({"doc_ids": ["shop/cart.py:total:Function"]}))
    assert search_ghosts(g, tmp_path) is None
    (tmp_path / "bm25_index.json").write_text(json.dumps({"doc_ids": ["community:7:Community"]}))
    v = search_ghosts(g, tmp_path)
    assert v is not None and v.examples == ["community:7:Community"]


def test_check_strict_command(tmp_path) -> None:
    from code_intel.cli import cli

    base, cand = tmp_path / "full", tmp_path / "inc"
    base.mkdir()
    cand.mkdir()
    KnowledgeGraph.serialize(_shop_graph(), SymbolTable(), base / "graph.pickle")
    g = _shop_graph()
    _get(g, "shop/cart.py:total:Function").parameters = "(cart)"
    KnowledgeGraph.serialize(g, SymbolTable(), cand / "graph.pickle")

    lenient = CliRunner().invoke(cli, ["check", "--db", str(cand / "graph.db"), "--baseline", str(base / "graph.db")])
    assert lenient.exit_code == 0, lenient.output
    strict = CliRunner().invoke(cli, ["check", "--db", str(cand / "graph.db"), "--baseline", str(base / "graph.db"),
                                      "--strict"])
    assert strict.exit_code == 1 and "strict_node_attrs" in strict.output and "(strict)" in strict.output
    same = CliRunner().invoke(cli, ["check", "--db", str(base / "graph.db"), "--baseline", str(base / "graph.db"),
                                    "--strict"])
    assert same.exit_code == 0, same.output
    alone = CliRunner().invoke(cli, ["check", "--db", str(base / "graph.db"), "--strict"])
    assert alone.exit_code == 2


def test_every_call_tier_a_build_step_makes_is_known() -> None:
    """The dogfood job failed for a day: framework steps added test_client and unwrap CALLS edges, and
    calls_have_known_tier did not know either tier, so `code-intel check` failed on code-intel's own graph."""
    from code_intel.scip.overlay import TIER as SCIP
    from pipeline.checker import TIER as CHECKER
    from pipeline.frameworks.test_clients import TIER as TEST_CLIENT
    from pipeline.frameworks.wrapped_calls import TIER as UNWRAP
    from pipeline.invariants import CALL_RESOLUTION_TIERS

    assert {SCIP, CHECKER, TEST_CLIENT, UNWRAP} <= CALL_RESOLUTION_TIERS
