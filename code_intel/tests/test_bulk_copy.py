"""Exercise actual COPY boundaries, including columns with only nulls."""

import json

from code_intel import db
from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node


def test_typed_copy_preserves_rows_across_batches(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "_COPY_ROWS", 2)
    graph = KnowledgeGraph()
    for name in ("a", "b", "c"):
        graph.add_node(Node(name, name, NodeKind.FUNCTION, "shop.py"))
    graph.add_node(Node(
        "size", "basket", NodeKind.CONSTANT, "sizes.py",
        size_bytes=2**53 + 1, is_async=False, is_test=True, decorators=[],
        source="cart('☕')\n", metadata={"repo": "shop"},
    ))
    for target in ("b", "c", "size", "missing"):
        graph.add_edge(Edge("a", target, EdgeType.CALLS, 0.1))
    graph.add_edge(Edge("a", "b", EdgeType.CALLS, 0.9, {"line": 2}))
    graph.add_edge(Edge("a", "b", EdgeType.CALLS, 0.9, {"line": 3}))
    adapter = db.KuzuAdapter(tmp_path / "graph.db")
    adapter.init_db()
    adapter.bulk_load(graph)
    assert adapter.find_node("a")[4:15] == [None] * 11
    assert adapter.find_node("size")[7:] == [
        2**53 + 1, None, None, "[]", None, False, True, "cart('☕')\n", "shop", '{"repo": "shop"}',
    ]
    edges = adapter.find_edges_by_type(EdgeType.CALLS)
    assert len(edges) == 3
    assert {row[4]: (row[2], json.loads(row[3])) for row in edges} == {
        "b": (0.9, {"line": 2, "places": [[2], [3]]}), "c": (0.1, {}), "size": (0.1, {}),
    }
