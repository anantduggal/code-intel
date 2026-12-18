"""The one-shot refresh needs no materialized map of the target graph's edges."""

from unittest.mock import patch

from code_intel.constants import EdgeType, NodeKind
from code_intel.freshness.delta import compute_storage_delta, consume_normalized_delta, storage_fingerprint
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node


def _graph(updated: bool) -> KnowledgeGraph:
    graph = KnowledgeGraph()
    for key in ("caller", "callee", "peer", "member", "body", "new" if updated else "old"):
        name = "renamed" if updated and key == "callee" else key
        graph.add_node(Node(key, name, NodeKind.FUNCTION, f"{key}.py"))
    graph.add_node(Node("group", "group", NodeKind.COMMUNITY, "", metadata={"revision": int(updated)}))
    graph.add_edge(Edge("caller", "callee", EdgeType.CALLS))
    graph.add_edge(Edge("callee", "peer", EdgeType.CALLS))
    graph.add_edge(Edge("member", "group", EdgeType.MEMBER_OF))
    graph.add_edge(Edge("peer", "peer", EdgeType.CALLS, metadata={"revision": int(updated)}))
    graph.add_edge(Edge("caller", "new" if updated else "old", EdgeType.CALLS))
    graph.add_edge(Edge("caller", "callee", EdgeType.CALLS, confidence=0.1))
    graph.add_edge(Edge("caller", "missing", EdgeType.CALLS))
    graph.normalize_for_storage()
    return graph


def test_normalized_refresh_consumes_keys_and_keeps_dirty_neighbors() -> None:
    base, head = _graph(False), _graph(True)
    before = storage_fingerprint(base)
    expected, after = compute_storage_delta(before, head, ["body.py"])
    assert before == storage_fingerprint(base)
    assert after == storage_fingerprint(head)
    with patch("code_intel.freshness.delta._stored_edges", side_effect=AssertionError):
        private = storage_fingerprint(base, normalized=True)
        assert private == before
        delta = consume_normalized_delta(private, head, ["body.py", "body.py"])
        assert delta == expected
        assert list(private.edges) == [("caller", "old", "CALLS")]
        assert delta.edges_delete == (("caller", "old", "CALLS"),)
        assert [e.target_id for e in delta.edges_upsert] == ["peer", "new"]
        assert delta.search_dirty == {"caller", "callee", "peer", "member", "group", "new", "body"}
        assert delta.search_delete == {"old"}
        assert consume_normalized_delta(after, head, ()).empty
        assert not after.edges
