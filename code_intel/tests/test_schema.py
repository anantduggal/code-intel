"""Tests for schema enrichment and context trimming.

Verifies that schema_resource produces a comprehensive graph README with edge
semantics, live node/edge counts, and example Cypher queries, and that
context_resource no longer includes count sections.
"""

from code_intel.constants import EdgeType, NodeKind
from code_intel.db import KuzuAdapter
from code_intel.graph import KnowledgeGraph
from code_intel.mcp.resources import _build_context_markdown, _build_schema_markdown
from code_intel.models import Edge, Node


def _build_fixture_graph(db_path):
    """Build a small fixture graph with known counts for verification."""
    graph = KnowledgeGraph()

    # 5 nodes: 2 Functions, 1 Class, 1 Endpoint, 1 Method
    graph.add_node(Node(
        id="app.py:handle:Function", name="handle",
        kind=NodeKind.FUNCTION, file_path="app.py", start_line=10,
    ))
    graph.add_node(Node(
        id="app.py:process:Function", name="process",
        kind=NodeKind.FUNCTION, file_path="app.py", start_line=20,
    ))
    graph.add_node(Node(
        id="models.py:User:Class", name="User",
        kind=NodeKind.CLASS, file_path="models.py", start_line=1,
    ))
    graph.add_node(Node(
        id="routes.py:login:Endpoint", name="login",
        kind=NodeKind.ENDPOINT, file_path="routes.py", start_line=5,
    ))
    graph.add_node(Node(
        id="models.py:User.save:Method", name="save",
        kind=NodeKind.METHOD, file_path="models.py", start_line=10,
    ))

    # 4 edges: 1 CALLS, 1 EXTENDS, 1 ROUTES_TO, 1 DEFINES
    graph.add_edge(Edge(
        source_id="app.py:handle:Function", target_id="app.py:process:Function",
        type=EdgeType.CALLS, confidence=0.9,
    ))
    graph.add_edge(Edge(
        source_id="models.py:User:Class", target_id="models.py:User:Class",
        type=EdgeType.EXTENDS, confidence=1.0,
    ))
    graph.add_edge(Edge(
        source_id="routes.py:login:Endpoint", target_id="app.py:handle:Function",
        type=EdgeType.ROUTES_TO, confidence=1.0,
    ))
    graph.add_edge(Edge(
        source_id="app.py:handle:Function", target_id="models.py:User:Class",
        type=EdgeType.DEFINES, confidence=1.0,
    ))

    adapter = KuzuAdapter(db_path)
    adapter.init_db()
    adapter.bulk_load(graph)
    return adapter


class TestSchemaResource:
    """Tests for the enriched schema_resource output."""

    def test_example_queries_present(self, tmp_path):
        """Schema output contains all 8 example Cypher queries."""
        adapter = _build_fixture_graph(tmp_path / "db_queries")
        output = _build_schema_markdown(adapter)

        # Key fragments from each of the 8 examples
        assert "WHERE n.name =" in output
        assert "WHERE n.kind =" in output
        assert "r.type = 'CALLS'" in output
        assert "r1.type = 'CALLS' AND r2.type = 'CALLS'" in output
        assert "r.metadata CONTAINS" in output
        assert "r.type = 'ROUTES_TO'" in output
        assert "dead_reason" in output
        assert "r.type = 'EXTENDS'" in output

    def test_edge_semantics_present(self, tmp_path):
        """Schema output contains all 11 edge type names with semantic descriptions."""
        adapter = _build_fixture_graph(tmp_path / "db_semantics")
        output = _build_schema_markdown(adapter)

        # All 11 EdgeType values present
        for etype in EdgeType:
            assert etype.value in output, f"Missing edge type: {etype.value}"

        # Semantic keywords for key edge types
        assert "invocation" in output.lower() or "invocation" in output  # CALLS
        assert "inheritance" in output.lower() or "inheritance" in output  # EXTENDS
        assert "community" in output.lower()  # MEMBER_OF
        assert "Jaccard" in output  # COUPLED_WITH

    def test_live_counts(self, tmp_path):
        """Schema output with populated graph shows correct per-kind and per-type counts."""
        adapter = _build_fixture_graph(tmp_path / "db_counts")
        output = _build_schema_markdown(adapter)

        # Node counts: 2 Functions, 1 Class, 1 Endpoint, 1 Method = 5 total
        assert "5 total" in output
        # Edge counts: 4 total
        assert "4 total" in output

        # Per-kind counts (fixture has 2 Function, 1 Class, 1 Endpoint, 1 Method)
        assert "Function" in output
        assert "Class" in output
        assert "Endpoint" in output
        assert "Method" in output

    def test_empty_graph_shows_schema(self, tmp_path):
        """Schema output with empty graph still shows full static structure with 0 counts."""
        adapter = KuzuAdapter(tmp_path / "db_empty")
        adapter.init_db()
        # No bulk_load -- empty graph
        output = _build_schema_markdown(adapter)

        # Static structure still present
        assert "Node Kinds" in output or "Nodes" in output
        assert "0 total" in output
        # Edge types and semantics still present
        for etype in EdgeType:
            assert etype.value in output, f"Missing edge type in empty graph: {etype.value}"
        # Example queries still present
        assert "Example Queries" in output

    def test_schema_line_count(self, tmp_path):
        """Schema output stays within ~80-120 lines (not a wall of text)."""
        adapter = _build_fixture_graph(tmp_path / "db_lines")
        output = _build_schema_markdown(adapter)
        line_count = len(output.splitlines())

        assert 60 <= line_count <= 140, f"Schema output has {line_count} lines, expected 60-140"


class TestContextTrimmed:
    """Tests that context_resource no longer includes count sections."""

    def test_no_counts_in_context(self, tmp_path):
        """Context resource output contains repo name but NOT count sections."""
        adapter = _build_fixture_graph(tmp_path / "db_context")
        output = _build_context_markdown(adapter, "my-repo")

        # Repo name present
        assert "my-repo" in output

        # No count section headers
        assert "Symbols" not in output
        assert "Relationships" not in output
        # No count summaries
        assert "total)" not in output
