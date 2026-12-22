"""Tests for code_intel.graph_diff (the graph-diff gate for refactors)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.graph_diff import diff_graphs, format_text, load_graph, main
from code_intel.models import Edge, Node
from pipeline.symbol_table import SymbolTable


def _fn(name: str, path: str = "shop/orders.py", line: int = 1) -> Node:
    return Node(id=f"{path}:{name}:{NodeKind.FUNCTION}", name=name, kind=NodeKind.FUNCTION, file_path=path, start_line=line)


def _graph(nodes: list[Node], edges: list[tuple[str, str, EdgeType]] | None = None, conf: float = 1.0) -> KnowledgeGraph:
    g = KnowledgeGraph()
    for n in nodes:
        g.add_node(n)
    for s, t, ty in edges or []:
        g.add_edge(Edge(source_id=s, target_id=t, type=ty, confidence=conf))
    return g


@pytest.fixture
def base() -> KnowledgeGraph:
    a, b, c = _fn("place_order"), _fn("checkout"), _fn("total", "shop/cart.py")
    return _graph([a, b, c], [(a.id, b.id, EdgeType.CALLS), (b.id, c.id, EdgeType.CALLS)])


def test_identical_graphs(base: KnowledgeGraph) -> None:
    d = diff_graphs(base, base, attrs=True)
    assert d.identical and d.ratio == 0.0
    assert (d.nodes_a, d.edges_a) == (3, 2)
    assert "IDENTICAL" in format_text(d)


def test_added_and_removed_nodes_and_edges(base: KnowledgeGraph) -> None:
    a, b, c, w = _fn("place_order"), _fn("checkout"), _fn("total", "shop/cart.py"), _fn("widget", "shop/widget.py")
    after = _graph([a, b, w], [(a.id, b.id, EdgeType.CALLS), (a.id, w.id, EdgeType.CALLS)])
    d = diff_graphs(base, after)
    assert d.nodes_only_a == [c.id]
    assert d.nodes_only_b == [w.id]
    assert d.edges_only_a == [(b.id, c.id, "CALLS")]
    assert d.edges_only_b == [(a.id, w.id, "CALLS")]
    assert d.by_kind(d.nodes_only_a) == {"Function": 1}
    assert d.by_type(d.edges_only_b) == {"CALLS": 1}
    assert d.differing == 4 and not d.identical


def test_duplicate_edges_are_a_multiset(base: KnowledgeGraph) -> None:
    a, b = _fn("place_order"), _fn("checkout")
    after = _graph(list(base.iter_nodes()), [(e.source_id, e.target_id, e.type) for e in base.iter_edges()] + [(a.id, b.id, EdgeType.CALLS)])
    d = diff_graphs(base, after)
    assert d.edges_only_b == [(a.id, b.id, "CALLS")]


def test_attrs_detects_changed_fields(base: KnowledgeGraph) -> None:
    moved = [_fn("place_order", line=9), _fn("checkout"), _fn("total", "shop/cart.py")]
    after = _graph(moved, [(e.source_id, e.target_id, e.type) for e in base.iter_edges()], conf=0.5)
    assert diff_graphs(base, after).identical  # ids and edge triples are unchanged
    d = diff_graphs(base, after, attrs=True)
    assert d.nodes_changed == [moved[0].id]
    assert len(d.edges_changed) == 2


def test_all_columns_sees_what_attrs_does_not(base: KnowledgeGraph) -> None:
    sized = [_fn("place_order"), _fn("checkout"), _fn("total", "shop/cart.py")]
    sized[2].size_bytes, sized[2].line_count = 120, 7  # what a stale File row looked like after a non-source commit
    after = _graph(sized, [(e.source_id, e.target_id, e.type) for e in base.iter_edges()])
    assert diff_graphs(base, after, attrs=True).nodes_changed == []
    assert diff_graphs(base, after, all_columns=True).nodes_changed == [sized[2].id]


def test_ignore_kinds_and_types(base: KnowledgeGraph) -> None:
    a = _fn("place_order")
    folder = Node(id="shop:shop:Folder", name="shop", kind=NodeKind.FOLDER, file_path="shop")
    after = _graph([*base.iter_nodes(), folder], [(e.source_id, e.target_id, e.type) for e in base.iter_edges()] + [(folder.id, a.id, EdgeType.CONTAINS)])
    assert not diff_graphs(base, after).identical
    assert diff_graphs(base, after, ignore_kinds=frozenset({"Folder"}), ignore_types=frozenset({"CONTAINS"})).identical


def test_cli_exit_codes_and_json(base: KnowledgeGraph, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "a").mkdir()
    KnowledgeGraph.serialize(base, SymbolTable(), tmp_path / "a" / "graph.pickle")
    smaller = _graph([_fn("place_order"), _fn("checkout"), _fn("total", "shop/cart.py")], [])
    KnowledgeGraph.serialize(smaller, SymbolTable(), tmp_path / "b.pickle")

    assert load_graph(tmp_path / "a").node_count == 3  # a directory holding graph.pickle
    assert main([str(tmp_path / "a"), str(tmp_path / "a")]) == 0
    capsys.readouterr()
    assert main([str(tmp_path / "a"), str(tmp_path / "b.pickle"), "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["edges"]["only_a"]["count"] == 2 and report["ratio"] == pytest.approx(2 / 5)
    assert main([str(tmp_path / "a"), str(tmp_path / "b.pickle"), "--max-ratio", "0.5"]) == 0


def test_a_graph_with_a_kind_this_version_does_not_have_says_to_build_again(
    base: KnowledgeGraph, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    saved = tmp_path / "graph.pickle"
    KnowledgeGraph.serialize(base, SymbolTable(), saved)
    saved.write_bytes(saved.read_bytes().replace(b"Function", b"GoneKind"))  # as long as before, so still a pickle
    with pytest.raises(SystemExit) as stopped:
        main([str(saved), str(saved)])
    assert stopped.value.code == 2
    assert capsys.readouterr().err == (
        "a stored graph cannot be read: 'GoneKind' is not a valid NodeKind. Build it again: code-intel build\n"
    )
