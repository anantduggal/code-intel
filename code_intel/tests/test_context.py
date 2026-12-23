"""Tests for the context tool: consolidated query batching and count header formatting.

Verifies that format_context() produces correct 360-degree views with all
sections (callers, callees, processes, community, heritage, types) and that
the count header uses "Top N X" when truncated at _TOP_N, "X (N)" otherwise.
"""

from code_intel.constants import EdgeType, NodeKind
from code_intel.db import KuzuAdapter
from code_intel.dispatch import HeldFits
from code_intel.graph import KnowledgeGraph
from code_intel.mcp.serving import ServingGraph
from code_intel.mcp.tools.context import format_context
from code_intel.models import Edge, Node


class TestContextBatching:
    """Integration tests for consolidated context queries on real KuzuDB."""

    TARGET_ID = "app.py:handle_request:Function"

    def _build_context_graph(self, db_path):
        """Build a rich fixture graph with all relationship types."""
        graph = KnowledgeGraph()

        # Target function
        graph.add_node(Node(
            id=self.TARGET_ID, name="handle_request",
            kind=NodeKind.FUNCTION, file_path="app.py", start_line=10,
            parameters="(self, request: Request)", docstring="Handle incoming request.",
        ))

        # 12 callers (so top-10 truncation is testable)
        for i in range(12):
            caller_id = f"callers.py:caller_{i}:Function"
            graph.add_node(Node(
                id=caller_id, name=f"caller_{i}",
                kind=NodeKind.FUNCTION, file_path="callers.py", start_line=10 + i,
            ))
            graph.add_edge(Edge(
                source_id=caller_id, target_id=self.TARGET_ID,
                type=EdgeType.CALLS, confidence=round(0.5 + i * 0.04, 2),
            ))

        # 3 callees
        for i in range(3):
            callee_id = f"callees.py:callee_{i}:Function"
            graph.add_node(Node(
                id=callee_id, name=f"callee_{i}",
                kind=NodeKind.FUNCTION, file_path="callees.py", start_line=20 + i,
            ))
            graph.add_edge(Edge(
                source_id=self.TARGET_ID, target_id=callee_id,
                type=EdgeType.CALLS, confidence=0.9,
            ))

        # 1 process
        proc_id = "processes:auth_flow:Process"
        graph.add_node(Node(
            id=proc_id, name="auth_flow",
            kind=NodeKind.PROCESS, file_path="processes",
        ))
        graph.add_edge(Edge(
            source_id=self.TARGET_ID, target_id=proc_id,
            type=EdgeType.STEP_IN_PROCESS, confidence=1.0,
        ))

        # 1 community + 2 peers
        comm_id = "communities:api_handlers:Community"
        graph.add_node(Node(
            id=comm_id, name="api_handlers",
            kind=NodeKind.COMMUNITY, file_path="communities",
        ))
        graph.add_edge(Edge(
            source_id=self.TARGET_ID, target_id=comm_id,
            type=EdgeType.MEMBER_OF, confidence=1.0,
        ))
        for i in range(2):
            peer_id = f"peers.py:peer_{i}:Function"
            graph.add_node(Node(
                id=peer_id, name=f"peer_{i}",
                kind=NodeKind.FUNCTION, file_path="peers.py", start_line=30 + i,
            ))
            graph.add_edge(Edge(
                source_id=peer_id, target_id=comm_id,
                type=EdgeType.MEMBER_OF, confidence=1.0,
            ))

        # Heritage: 1 parent (target extends BaseHandler)
        parent_id = "base.py:BaseHandler:Class"
        graph.add_node(Node(
            id=parent_id, name="BaseHandler",
            kind=NodeKind.CLASS, file_path="base.py", start_line=1,
        ))
        graph.add_edge(Edge(
            source_id=self.TARGET_ID, target_id=parent_id,
            type=EdgeType.EXTENDS, confidence=1.0,
        ))

        # Heritage: 1 child (ChildHandler extends target)
        child_id = "child.py:ChildHandler:Class"
        graph.add_node(Node(
            id=child_id, name="ChildHandler",
            kind=NodeKind.CLASS, file_path="child.py", start_line=5,
        ))
        graph.add_edge(Edge(
            source_id=child_id, target_id=self.TARGET_ID,
            type=EdgeType.EXTENDS, confidence=1.0,
        ))

        # 1 type
        type_id = "types.py:RequestModel:Class"
        graph.add_node(Node(
            id=type_id, name="RequestModel",
            kind=NodeKind.CLASS, file_path="types.py", start_line=1,
        ))
        graph.add_edge(Edge(
            source_id=self.TARGET_ID, target_id=type_id,
            type=EdgeType.USES_TYPE, confidence=1.0,
        ))

        adapter = KuzuAdapter(db_path)
        adapter.init_db()
        adapter.bulk_load(graph)
        return adapter

    def test_consolidated_output_matches(self, tmp_path):
        """All sections present with correct data after consolidation."""
        adapter = self._build_context_graph(tmp_path / "db_consolidated")
        output = format_context(self.TARGET_ID, adapter, staleness_header="", include=["all"])

        # Identity
        assert "# handle_request" in output
        assert "app.py:10" in output

        # Callers (should have 10 shown out of 12)
        assert "Callers" in output
        # At least some caller names present
        assert "caller_11" in output  # highest confidence

        # Callees
        assert "Callees" in output
        assert "callee_0" in output

        # Processes
        assert "auth_flow" in output

        # Community
        assert "api_handlers" in output
        assert "peer_0" in output

        # Heritage
        assert "BaseHandler" in output
        assert "ChildHandler" in output

        # Types
        assert "RequestModel" in output

        # Next Steps
        assert "Next Steps" in output

    def test_all_sections_present(self, tmp_path):
        """Verify all expected markdown headers are in output."""
        adapter = self._build_context_graph(tmp_path / "db_sections")
        output = format_context(self.TARGET_ID, adapter, staleness_header="", include=["all"])

        expected_headers = [
            "# handle_request",
            "Callers",
            "Callees",
            "Processes",
            "Community",
            "Heritage",
            "Types",
            "Next Steps",
        ]
        for header in expected_headers:
            assert header in output, f"Missing section: {header}"

    def test_empty_symbol(self, tmp_path):
        """Lone symbol with no edges produces all (none) markers in full mode."""
        graph = KnowledgeGraph()
        graph.add_node(Node(
            id="alone.py:lonely:Function", name="lonely",
            kind=NodeKind.FUNCTION, file_path="alone.py", start_line=1,
        ))
        adapter = KuzuAdapter(tmp_path / "db_empty")
        adapter.init_db()
        adapter.bulk_load(graph)

        output = format_context("alone.py:lonely:Function", adapter, staleness_header="", include=["all"])

        assert "# lonely" in output
        # All relationship sections should show (none)
        assert output.count("(none)") >= 4  # callers, callees, community, heritage or types

    def test_count_header_format(self, tmp_path):
        """Truncated callers show the true total and how many are listed; non-truncated callees show the count."""
        adapter = self._build_context_graph(tmp_path / "db_headers")
        output = format_context(self.TARGET_ID, adapter, staleness_header="", include=["all"])

        # 12 callers, top 10 shown: the header states the true total (it used to say "Top 10" and hide the 12)
        assert "## Callers (12, showing 10)" in output
        # 3 callees, all shown -> "## Callees (3)"
        assert "## Callees (3)" in output


class _FieldlessItems(ServingGraph):
    """A serving graph whose processes, heritage and used types are items with no fields: reading one raises."""

    def __init__(self) -> None:  # no database behind it, and no interface
        self.fits = HeldFits.of(KnowledgeGraph())

    def callees(self, seeds: list[str]) -> list[tuple]:
        return []

    def find_node(self, symbol_id: str) -> list[object]:
        row: list[object] = [None] * 17
        row[1], row[2], row[3] = "add", "Function", "shop/cart.py"
        return row

    def context_calls(self, symbol_id: str, limit: int, scope: object) -> tuple[list, list, int, int]:
        return [], [], 0, 0

    def relations(self, symbol_id: str, scope: object) -> dict[str, list[dict]]:
        return {"STEP_IN_PROCESS": [{}, {}], "EXTENDS": [{}], "USES_TYPE": [{}, {}, {}]}

    def children(self, symbol_id: str) -> list[dict]:
        return [{}]


def test_a_compact_section_counts_its_items_without_reading_them():
    """The compact overview is the cheap first answer: a section that is not expanded is a count, and its items are
    not formatted, or even read."""
    reply = format_context("shop/cart.py:add:Function", _FieldlessItems(), "", include_hints=False)
    assert "Processes: 2\nCommunity: (none)\nHeritage: 2\nTypes: 3" in reply
