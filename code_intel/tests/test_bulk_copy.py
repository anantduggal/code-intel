"""A full write stores every value as it is, and one link for each source, target and type."""

import json

from code_intel.constants import EdgeType, NodeKind
from code_intel.db import GraphStore
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node


def test_a_full_write_preserves_rows(tmp_path):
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
    adapter = GraphStore(tmp_path / "graph.db")
    adapter.init_db()
    adapter.bulk_load(graph)
    plain, size = adapter.find_node("a"), adapter.find_node("size")
    assert plain is not None and plain[4:15] == (None,) * 11
    assert size is not None and size[7:] == (
        2**53 + 1, None, None, "[]", None, False, True, "cart('☕')\n", "shop", '{"repo": "shop"}',
    )
    edges = adapter.query("SELECT target_id, confidence, metadata FROM CodeRelation WHERE type = 'CALLS'")
    assert len(edges) == 3
    calls = [[0.1, {}, ["line"]], [0.9, {}], [0.9, {"line": 3}]]  # what each says other than the link, and what it does not say
    assert {target: (confidence, json.loads(metadata)) for target, confidence, metadata in edges} == {
        "b": (0.9, {"line": 2, "places": [[2], [3]], "calls": calls}), "c": (0.1, {}), "size": (0.1, {}),
    }
