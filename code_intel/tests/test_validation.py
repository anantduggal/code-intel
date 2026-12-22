"""Tests for pipeline/validation.py: node counts by kind, edge counts by type."""

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline.validation import compute_build_stats


def _make_node(node_id: str, kind: NodeKind = NodeKind.FUNCTION) -> Node:
    """Helper to build a minimal Node."""
    return Node(id=node_id, name=node_id, kind=kind, file_path="test.py")


def _build_graph(nodes: list[Node], edges: list[Edge]) -> KnowledgeGraph:
    """Helper to assemble a KnowledgeGraph from nodes and edges."""
    graph = KnowledgeGraph()
    for n in nodes:
        graph.add_node(n)
    for e in edges:
        graph.add_edge(e)
    return graph


# ---------------------------------------------------------------------------
# compute_build_stats tests
# ---------------------------------------------------------------------------


class TestComputeBuildStats:
    """Tests for compute_build_stats function."""

    def test_node_counts_by_kind(self) -> None:
        """Correct grouping of nodes by NodeKind."""
        nodes = [
            _make_node("f1", NodeKind.FILE),
            _make_node("f2", NodeKind.FILE),
            _make_node("fn1", NodeKind.FUNCTION),
            _make_node("cls1", NodeKind.CLASS),
        ]
        graph = _build_graph(nodes, [])
        result = compute_build_stats(graph)

        assert result["nodes_by_kind"]["File"] == 2
        assert result["nodes_by_kind"]["Function"] == 1
        assert result["nodes_by_kind"]["Class"] == 1

    def test_edge_counts_by_type(self) -> None:
        """Correct grouping of edges by EdgeType."""
        nodes = [_make_node("a"), _make_node("b"), _make_node("c")]
        edges = [
            Edge(source_id="a", target_id="b", type=EdgeType.CALLS),
            Edge(source_id="a", target_id="c", type=EdgeType.CALLS),
            Edge(source_id="b", target_id="c", type=EdgeType.IMPORTS),
        ]
        graph = _build_graph(nodes, edges)
        result = compute_build_stats(graph)

        assert result["edges_by_type"]["CALLS"] == 2
        assert result["edges_by_type"]["IMPORTS"] == 1

    def test_empty_graph_returns_empty_dicts(self) -> None:
        """Empty graph => empty node and edge count dicts."""
        graph = KnowledgeGraph()
        result = compute_build_stats(graph)

        assert result["nodes_by_kind"] == {}
        assert result["edges_by_type"] == {}
