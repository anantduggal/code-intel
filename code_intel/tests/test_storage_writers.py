import builtins
import io
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.db import SYMBOL_COLUMNS, GraphStore
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from search.bm25 import BM25Index, build_bm25_index
from search.build import write_search_indexes
from search.text_repr import generate_body_representations, generate_text_representations


def dump(db):
    return (sorted(db.query(f"SELECT {SYMBOL_COLUMNS} FROM CodeNode")),
            sorted(db.query("SELECT a.id,b.id,r.type, r.confidence, r.metadata FROM Link r JOIN CodeNode a ON a.num = "
                            "r.source JOIN CodeNode b ON b.num = r.target")))


@pytest.mark.parametrize("recursive", [False, True])
def test_delta_matches_full_write(tmp_path, recursive):
    old = KnowledgeGraph()
    new = KnowledgeGraph()
    for name in "abcde":
        node = Node(name, name, NodeKind.FUNCTION, "cart.py")
        if name != "e":
            old.add_node(node)
        if name != "d":
            new.add_node(replace(node, source="new", parameters="(n)") if name == "a" else node)
    for graph in (old, new):
        graph.add_edge(Edge("a", "b", EdgeType.CALLS))
        graph.add_edge(Edge("b", "c", EdgeType.CALLS, 0.7 if graph is old else 0.8, {"line": 9}))
        graph.add_edge(Edge("c", "b", EdgeType.CALLS))
        if recursive:
            graph.add_edge(Edge("a", "a", EdgeType.CALLS))
    old.add_edge(Edge("b", "c", EdgeType.USES_TYPE))
    old.add_edge(Edge("d", "c", EdgeType.CALLS))
    new.add_edge(Edge("e", "c", EdgeType.CALLS))
    db = GraphStore(tmp_path / "edit.db")
    db.init_db()
    db.bulk_load(old)
    delta: Any = SimpleNamespace(
        full=False, files_changed=(), nodes_upsert=[new.get_node("a"), new.get_node("e")], nodes_delete=["d"],
        edges_upsert=[e for e in new.iter_edges() if e.target_id == "c"],
        edges_delete=[("b", "c", "USES_TYPE"), ("d", "c", "CALLS")],
    )
    with patch.object(db, "bulk_load", side_effect=AssertionError("unexpected reload")):
        assert db.apply_delta(new, delta)
    expected = GraphStore(tmp_path / "expected.db")
    expected.init_db()
    expected.bulk_load(new)
    assert dump(db) == dump(expected)
    assert db.query("SELECT count(*) FROM Link") == [(new.edge_count,)]


def test_body_only_delta_uses_live_idf_and_untouched_sources(tmp_path, monkeypatch):
    graph = KnowledgeGraph()
    for name in ("cart", "other"):
        graph.add_node(Node(name, name, NodeKind.FUNCTION, name + ".py", start_line=1, end_line=1))
        (tmp_path / (name + ".py")).write_text("discount = cart")
    roots = {"": tmp_path}
    meta = generate_text_representations(graph)
    write_search_indexes(graph, tmp_path, meta, source_roots=roots)
    (tmp_path / "cart.py").write_text("basket = cart + cart + cart")
    full = build_bm25_index(generate_body_representations(graph, roots))
    opened = []

    def track(file, *args, **kwargs):
        if str(file).endswith(".py"):
            opened.append(Path(file).name)
        return real(file, *args, **kwargs)

    real = open
    for module in (builtins, io):  # what is opened, by whatever helper; pathlib uses io's
        monkeypatch.setattr(module, "open", track)
    delta: Any = SimpleNamespace(full=False, search_dirty=frozenset({"cart"}))
    write_search_indexes(graph, tmp_path, meta, source_roots=roots, delta=delta)
    assert opened == ["cart.py"]
    patched = BM25Index.load(tmp_path / "bm25_body.json")
    for query in ("discount", "cart", "basket"):
        assert patched.search(query) == full.search(query)


def test_ten_private_revisions_in_one_process(tmp_path):
    """Each update starts from a copy of the file before, with a writer of its own."""
    import shutil

    def snapshot(i):
        graph = KnowledgeGraph()
        graph.add_node(Node(f"temp{i}", "temp", NodeKind.FUNCTION, "cart.py"))
        graph.add_node(Node("parent", "parent", NodeKind.FUNCTION, "cart.py"))
        graph.add_node(Node("child", "child", NodeKind.METHOD, "cart.py", source=str(i)))
        graph.add_edge(Edge("parent", "child", EdgeType.CALLS, 1.0, {"line": i}))
        return graph

    base = tmp_path / "0.db"
    db = GraphStore(base)
    db.init_db()
    db.bulk_load(snapshot(0))
    db.close()
    for i in range(1, 11):
        graph = snapshot(i)
        target = tmp_path / f"{i}.db"
        shutil.copyfile(base, target)
        db = GraphStore(target)
        db.init_db()
        try:
            delta: Any = SimpleNamespace(
                full=False, files_changed=(), nodes_upsert=[graph.get_node("child"), graph.get_node(f"temp{i}")],
                nodes_delete=[f"temp{i - 1}"], edges_upsert=list(graph.iter_edges()), edges_delete=[],
            )
            with patch.object(db, "bulk_load", side_effect=AssertionError("unexpected reload")):
                db.apply_delta(graph, delta)
            assert db.find_node("child")[14] == str(i)
            assert db.query("SELECT count(*) FROM Link") == [(1,)]
            assert db.query("SELECT r.metadata FROM Link r JOIN CodeNode a ON a.num = r.source JOIN CodeNode b ON b.num "
                            "= r.target") == [(f'{{"line": {i}}}',)]
        finally:
            db.close()
        base = target


def test_two_replaced_endpoints_preserve_relationship_count(tmp_path):
    graph = KnowledgeGraph()
    for name in "abc":
        graph.add_node(Node(name, name, NodeKind.FUNCTION, "cart.py"))
    for left, right in (("a", "b"), ("b", "a"), ("a", "c")):
        graph.add_edge(Edge(left, right, EdgeType.CALLS))
    db = GraphStore(tmp_path / "graph.db")
    db.init_db()
    db.bulk_load(graph)
    for node in graph.iter_nodes():
        node.start_line = 1
    delta: Any = SimpleNamespace(
        full=False, files_changed=(), nodes_upsert=graph.nodes(), nodes_delete=[], edges_upsert=[], edges_delete=[],
    )
    db.apply_delta(graph, delta)
    assert db.query("SELECT count(*) FROM Link") == [(3,)]
    assert len(dump(db)[1]) == 3


def test_small_edit_preserves_incoming_edges_and_nullable_fields(tmp_path):
    old = KnowledgeGraph()
    new = KnowledgeGraph()
    for graph in (old, new):
        graph.add_node(Node("caller", "caller", NodeKind.FUNCTION, "a.py"))
        graph.add_node(Node("callee", "callee", NodeKind.FUNCTION, "b.py", start_line=1, is_test=True))
        graph.add_edge(Edge("caller", "callee", EdgeType.CALLS))
        graph.add_edge(Edge("callee", "callee", EdgeType.CALLS, 0.5 if graph is old else 0.9))
    new.add_node(Node("callee", "renamed", NodeKind.FUNCTION, "b.py", parameters="()", decorators=["test"]))
    new.add_node(Node("size", "size", NodeKind.CONSTANT, "b.py", metadata={"repo": "shop"}))
    new.add_edge(Edge("callee", "size", EdgeType.CALLS, metadata={"line": 4}))
    delta: Any = SimpleNamespace(
        full=False, files_changed=(), nodes_delete=(), edges_delete=(),
        nodes_upsert=new.nodes()[1:], edges_upsert=new.edges()[1:],
    )
    with GraphStore(tmp_path / "edit.db") as db, GraphStore(tmp_path / "clean.db") as clean:
        db.init_db()
        db.bulk_load(old)
        clean.init_db()
        clean.bulk_load(new)
        with patch.object(db, "bulk_load", side_effect=AssertionError("unexpected reload")):
            db.apply_delta(new, delta)
        assert dump(db) == dump(clean)


def test_single_file_upsert_never_scans_the_graph(tmp_path, monkeypatch):
    graph = KnowledgeGraph()
    for i in range(100):
        graph.add_node(Node(str(i), str(i), NodeKind.FILE, f"{i}.py"))
    graph.add_edge(Edge("1", "0", EdgeType.IMPORTS))
    with GraphStore(tmp_path / "graph.db") as db:
        db.init_db()
        db.bulk_load(graph)
        node = graph.get_node("0")
        assert node is not None
        edited = replace(node, line_count=17)
        graph.add_node(edited)
        delta: Any = SimpleNamespace(
            full=False, files_changed=("0.py",), nodes_delete=(), edges_delete=(),
            nodes_upsert=(edited,), edges_upsert=(),
        )
        for name in ("iter_nodes", "iter_edges", "nodes", "edges", "node_ids"):
            monkeypatch.setattr(graph, name, lambda: pytest.fail("unexpected whole-graph scan"))
        db.apply_delta(graph, delta)
        stored = db.find_node("0")
        assert stored is not None and stored[8] == 17
        assert db.query("SELECT count(*) FROM Link") == [(1,)]
