"""Tests for pipeline/validation.py -- depth validation and build stats computation.

Covers:
  - BFS depth from entry point handlers through CALLS edges
  - Cycle safety (no infinite loops)
  - Multi-handler averaging
  - Empty graph / no entry points edge cases
  - Node counts by kind, edge counts by type
"""

import logging

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline.validation import compute_build_stats, validate_call_depth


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
# validate_call_depth tests
# ---------------------------------------------------------------------------


class TestValidateCallDepth:
    """Tests for validate_call_depth function."""

    def test_deep_graph_returns_correct_max_depth(self) -> None:
        """EntryPoint->ROUTES_TO->Handler->CALLS->Fn->CALLS->DeeperFn => max_depth=2."""
        nodes = [
            _make_node("ep", NodeKind.ENDPOINT),
            _make_node("handler", NodeKind.FUNCTION),
            _make_node("fn", NodeKind.FUNCTION),
            _make_node("deeper_fn", NodeKind.FUNCTION),
        ]
        edges = [
            Edge(source_id="ep", target_id="handler", type=EdgeType.ROUTES_TO),
            Edge(source_id="handler", target_id="fn", type=EdgeType.CALLS),
            Edge(source_id="fn", target_id="deeper_fn", type=EdgeType.CALLS),
        ]
        graph = _build_graph(nodes, edges)
        result = validate_call_depth(graph)

        assert result["max_depth"] == 2
        assert result["has_deep_paths"] is True
        assert result["entry_point_count"] == 1

    def test_shallow_graph_one_hop(self) -> None:
        """Single CALLS hop => max_depth=1, has_deep_paths=False."""
        nodes = [
            _make_node("ep", NodeKind.ENDPOINT),
            _make_node("handler", NodeKind.FUNCTION),
            _make_node("fn", NodeKind.FUNCTION),
        ]
        edges = [
            Edge(source_id="ep", target_id="handler", type=EdgeType.ROUTES_TO),
            Edge(source_id="handler", target_id="fn", type=EdgeType.CALLS),
        ]
        graph = _build_graph(nodes, edges)
        result = validate_call_depth(graph)

        assert result["max_depth"] == 1
        assert result["has_deep_paths"] is False

    def test_no_entry_points_returns_zeros(self, caplog: pytest.LogCaptureFixture) -> None:
        """Graph with no entry points => zeros and warning logged."""
        nodes = [_make_node("fn1"), _make_node("fn2")]
        edges = [Edge(source_id="fn1", target_id="fn2", type=EdgeType.CALLS)]
        graph = _build_graph(nodes, edges)

        with caplog.at_level(logging.WARNING, logger="pipeline.validation"):
            result = validate_call_depth(graph)

        assert result["max_depth"] == 0
        assert result["entry_point_count"] == 0
        assert result["has_deep_paths"] is False
        assert result["avg_depth"] == 0.0
        assert any("No multi-hop CALLS paths" in msg for msg in caplog.messages)

    def test_entry_point_no_routes_to(self) -> None:
        """Entry point exists but has no ROUTES_TO edge => empty handlers."""
        nodes = [_make_node("ep", NodeKind.ENDPOINT), _make_node("fn")]
        edges = [Edge(source_id="ep", target_id="fn", type=EdgeType.CALLS)]
        graph = _build_graph(nodes, edges)
        result = validate_call_depth(graph)

        assert result["entry_point_count"] == 0
        assert result["has_deep_paths"] is False

    def test_cycle_does_not_infinite_loop(self) -> None:
        """A->B->A cycle must terminate without error."""
        nodes = [
            _make_node("ep", NodeKind.ENDPOINT),
            _make_node("handler"),
            _make_node("a"),
            _make_node("b"),
        ]
        edges = [
            Edge(source_id="ep", target_id="handler", type=EdgeType.ROUTES_TO),
            Edge(source_id="handler", target_id="a", type=EdgeType.CALLS),
            Edge(source_id="a", target_id="b", type=EdgeType.CALLS),
            Edge(source_id="b", target_id="a", type=EdgeType.CALLS),  # cycle back
        ]
        graph = _build_graph(nodes, edges)
        result = validate_call_depth(graph)

        # Cycle: handler->a (depth 1), a->b (depth 2), b->a already visited => stop
        assert result["max_depth"] == 2
        assert result["has_deep_paths"] is True

    def test_avg_depth_across_multiple_handlers(self) -> None:
        """Two handlers: one deep (3), one shallow (1) => avg_depth = 2.0."""
        nodes = [
            _make_node("ep1", NodeKind.ENDPOINT),
            _make_node("ep2", NodeKind.WORKFLOW),
            _make_node("h1"),
            _make_node("h2"),
            _make_node("fn_a"),
            _make_node("fn_b"),
            _make_node("fn_c"),
            _make_node("fn_d"),
        ]
        edges = [
            # ep1 -> h1 -> fn_a -> fn_b -> fn_c (depth 3)
            Edge(source_id="ep1", target_id="h1", type=EdgeType.ROUTES_TO),
            Edge(source_id="h1", target_id="fn_a", type=EdgeType.CALLS),
            Edge(source_id="fn_a", target_id="fn_b", type=EdgeType.CALLS),
            Edge(source_id="fn_b", target_id="fn_c", type=EdgeType.CALLS),
            # ep2 -> h2 -> fn_d (depth 1)
            Edge(source_id="ep2", target_id="h2", type=EdgeType.ROUTES_TO),
            Edge(source_id="h2", target_id="fn_d", type=EdgeType.CALLS),
        ]
        graph = _build_graph(nodes, edges)
        result = validate_call_depth(graph)

        assert result["max_depth"] == 3
        assert result["avg_depth"] == 2.0  # (3 + 1) / 2
        assert result["entry_point_count"] == 2
        assert result["has_deep_paths"] is True

    def test_handler_with_no_calls_returns_zero_depth(self) -> None:
        """Handler exists via ROUTES_TO but makes no CALLS => depth 0 for that handler."""
        nodes = [
            _make_node("ep", NodeKind.ENDPOINT),
            _make_node("handler"),
        ]
        edges = [
            Edge(source_id="ep", target_id="handler", type=EdgeType.ROUTES_TO),
        ]
        graph = _build_graph(nodes, edges)
        result = validate_call_depth(graph)

        assert result["max_depth"] == 0
        assert result["entry_point_count"] == 1
        assert result["has_deep_paths"] is False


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
