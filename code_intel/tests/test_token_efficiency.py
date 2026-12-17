"""Tests for token efficiency: hint suppression and tool description enrichment.

Verifies that all 8 format_* functions accept an ``include_hints`` parameter
(default True) that suppresses the "Next Steps" section when set to False,
and that all 8 tool docstrings contain required descriptive elements.
"""

from __future__ import annotations

from code_intel.constants import EdgeType, NodeKind
from code_intel.db import KuzuAdapter
from code_intel.graph import KnowledgeGraph
from code_intel.mcp.tools.context import format_context
from code_intel.mcp.tools.coupling import format_coupling
from code_intel.mcp.tools.cypher import format_cypher
from code_intel.mcp.tools.dead_code import format_dead_code
from code_intel.mcp.tools.detect_changes import format_detect_changes
from code_intel.mcp.tools.impact import format_impact
from code_intel.mcp.tools.query import format_query_results
from code_intel.models import Edge, Node
from search.hybrid import SearchResult


class TestHintsSuppression:
    """Verify include_hints=False suppresses Next Steps for all 7 tools."""

    TARGET_ID = "app.py:handle_request:Function"

    def _build_context_graph(self, db_path):
        """Build a minimal fixture graph for context/impact tests."""
        graph = KnowledgeGraph()

        # Target function
        graph.add_node(Node(
            id=self.TARGET_ID, name="handle_request",
            kind=NodeKind.FUNCTION, file_path="app.py", start_line=10,
            parameters="(self, request: Request)", docstring="Handle incoming request.",
        ))

        # 1 caller
        caller_id = "callers.py:caller_a:Function"
        graph.add_node(Node(
            id=caller_id, name="caller_a",
            kind=NodeKind.FUNCTION, file_path="callers.py", start_line=5,
        ))
        graph.add_edge(Edge(
            source_id=caller_id, target_id=self.TARGET_ID,
            type=EdgeType.CALLS, confidence=0.9,
        ))

        # 1 callee
        callee_id = "callees.py:callee_a:Function"
        graph.add_node(Node(
            id=callee_id, name="callee_a",
            kind=NodeKind.FUNCTION, file_path="callees.py", start_line=20,
        ))
        graph.add_edge(Edge(
            source_id=self.TARGET_ID, target_id=callee_id,
            type=EdgeType.CALLS, confidence=0.9,
        ))

        adapter = KuzuAdapter(db_path)
        adapter.init_db()
        adapter.bulk_load(graph)
        return adapter

    # -- context --

    def test_context_hints_true(self, tmp_path):
        adapter = self._build_context_graph(tmp_path / "db_ctx_true")
        output = format_context(self.TARGET_ID, adapter, "", include_hints=True)
        assert "Next Steps" in output

    def test_context_hints_false(self, tmp_path):
        adapter = self._build_context_graph(tmp_path / "db_ctx_false")
        output = format_context(self.TARGET_ID, adapter, "", include_hints=False)
        assert "Next Steps" not in output

    def test_context_default_includes_hints(self, tmp_path):
        adapter = self._build_context_graph(tmp_path / "db_ctx_default")
        output = format_context(self.TARGET_ID, adapter, "")
        assert "Next Steps" in output

    # -- impact --

    def test_impact_hints_true(self, tmp_path):
        adapter = self._build_context_graph(tmp_path / "db_imp_true")
        output = format_impact(self.TARGET_ID, adapter, 3, "", include_hints=True)
        assert "Next Steps" in output

    def test_impact_hints_false(self, tmp_path):
        adapter = self._build_context_graph(tmp_path / "db_imp_false")
        output = format_impact(self.TARGET_ID, adapter, 3, "", include_hints=False)
        assert "Next Steps" not in output

    # -- query --

    def test_query_hints_true(self):
        results = [SearchResult(node_id="a.py:foo:Function", score=1.0, bm25_rank=1, semantic_rank=None, text_snippet="")]
        output = format_query_results(results, None, "", include_hints=True)
        assert "Next Steps" in output

    def test_query_hints_false(self):
        results = [SearchResult(node_id="a.py:foo:Function", score=1.0, bm25_rank=1, semantic_rank=None, text_snippet="")]
        output = format_query_results(results, None, "", include_hints=False)
        assert "Next Steps" not in output

    def test_query_empty_hints_false(self):
        output = format_query_results([], None, "", include_hints=False)
        assert "Next Steps" not in output

    # -- dead_code --

    def test_dead_code_hints_false(self, tmp_path):
        graph = KnowledgeGraph()
        graph.add_node(Node(
            id="a.py:dead_func:Function", name="dead_func",
            kind=NodeKind.FUNCTION, file_path="a.py", start_line=1,
            metadata={"dead_status": "dead", "dead_reason": "no callers"},
        ))
        adapter = KuzuAdapter(tmp_path / "db_dc_false")
        adapter.init_db()
        adapter.bulk_load(graph)
        output = format_dead_code(adapter, None, "", include_hints=False)
        assert isinstance(output, str)  # the success path returns text; bad input returns an error result
        assert "Next Steps" not in output

    def test_dead_code_hints_true(self, tmp_path):
        graph = KnowledgeGraph()
        graph.add_node(Node(
            id="a.py:dead_func2:Function", name="dead_func2",
            kind=NodeKind.FUNCTION, file_path="a.py", start_line=1,
            metadata={"dead_status": "dead", "dead_reason": "no callers"},
        ))
        adapter = KuzuAdapter(tmp_path / "db_dc_true")
        adapter.init_db()
        adapter.bulk_load(graph)
        output = format_dead_code(adapter, None, "", include_hints=True)
        assert isinstance(output, str)  # the success path returns text; bad input returns an error result
        assert "Next Steps" in output

    # -- detect_changes --

    def test_detect_changes_hints_false(self, tmp_path):
        """With no changes detected, should still suppress hints."""
        graph = KnowledgeGraph()
        graph.add_node(Node(
            id="a.py:foo:Function", name="foo",
            kind=NodeKind.FUNCTION, file_path="a.py", start_line=1,
        ))
        adapter = KuzuAdapter(tmp_path / "db_dtc_false")
        adapter.init_db()
        adapter.bulk_load(graph)
        # Use a nonexistent repo path so git diff returns nothing
        output = format_detect_changes(adapter, "/nonexistent/repo", None, "", include_hints=False)
        assert "Next Steps" not in output

    def test_detect_changes_hints_true(self, tmp_path):
        graph = KnowledgeGraph()
        graph.add_node(Node(
            id="a.py:foo:Function", name="foo",
            kind=NodeKind.FUNCTION, file_path="a.py", start_line=1,
        ))
        adapter = KuzuAdapter(tmp_path / "db_dtc_true")
        adapter.init_db()
        adapter.bulk_load(graph)
        output = format_detect_changes(adapter, "/nonexistent/repo", None, "", include_hints=True)
        assert "Next Steps" in output

    # -- coupling --

    def test_coupling_hints_false(self, tmp_path):
        graph = KnowledgeGraph()
        graph.add_node(Node(
            id="a.py:foo:Function", name="foo",
            kind=NodeKind.FUNCTION, file_path="a.py", start_line=1,
        ))
        adapter = KuzuAdapter(tmp_path / "db_coup_false")
        adapter.init_db()
        adapter.bulk_load(graph)
        # File exists but no coupling data -> still has hints section by default
        output = format_coupling(adapter, "a.py", "", include_hints=False)
        assert "Next Steps" not in output

    def test_coupling_hints_true(self, tmp_path):
        graph = KnowledgeGraph()
        graph.add_node(Node(
            id="a.py:foo:Function", name="foo",
            kind=NodeKind.FUNCTION, file_path="a.py", start_line=1,
        ))
        adapter = KuzuAdapter(tmp_path / "db_coup_true")
        adapter.init_db()
        adapter.bulk_load(graph)
        output = format_coupling(adapter, "a.py", "", include_hints=True)
        assert "Next Steps" in output

    # -- cypher --

    def test_cypher_hints_false(self, tmp_path):
        graph = KnowledgeGraph()
        graph.add_node(Node(
            id="a.py:foo:Function", name="foo",
            kind=NodeKind.FUNCTION, file_path="a.py", start_line=1,
        ))
        adapter = KuzuAdapter(tmp_path / "db_cyp_false")
        adapter.init_db()
        adapter.bulk_load(graph)
        output = format_cypher(adapter, "MATCH (n:CodeNode) RETURN n.id LIMIT 1", "", include_hints=False)
        assert "Next Steps" not in output

    def test_cypher_hints_true(self, tmp_path):
        graph = KnowledgeGraph()
        graph.add_node(Node(
            id="a.py:foo:Function", name="foo",
            kind=NodeKind.FUNCTION, file_path="a.py", start_line=1,
        ))
        adapter = KuzuAdapter(tmp_path / "db_cyp_true")
        adapter.init_db()
        adapter.bulk_load(graph)
        output = format_cypher(adapter, "MATCH (n:CodeNode) RETURN n.id LIMIT 1", "", include_hints=True)
        assert "Next Steps" in output


class TestScopedContext:
    """Verify include parameter controls section expansion for context and impact tools."""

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

        # 3 callers
        for i in range(3):
            caller_id = f"callers.py:caller_{i}:Function"
            graph.add_node(Node(
                id=caller_id, name=f"caller_{i}",
                kind=NodeKind.FUNCTION, file_path="callers.py", start_line=10 + i,
            ))
            graph.add_edge(Edge(
                source_id=caller_id, target_id=self.TARGET_ID,
                type=EdgeType.CALLS, confidence=0.9,
            ))

        # 2 callees
        for i in range(2):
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

    def _build_impact_graph(self, db_path):
        """Build a fixture graph for impact analysis tests."""
        graph = KnowledgeGraph()

        root_id = self.TARGET_ID
        graph.add_node(Node(
            id=root_id, name="handle_request",
            kind=NodeKind.FUNCTION, file_path="app.py", start_line=10,
        ))

        # 2 direct callers (WILL BREAK tier: depth=1, conf>=0.8)
        for i in range(2):
            caller_id = f"app.py:direct_caller_{i}:Function"
            graph.add_node(Node(
                id=caller_id, name=f"direct_caller_{i}",
                kind=NodeKind.FUNCTION, file_path="app.py", start_line=20 + i,
            ))
            graph.add_edge(Edge(
                source_id=caller_id, target_id=root_id,
                type=EdgeType.CALLS, confidence=0.9,
            ))

        # 1 indirect caller (LIKELY AFFECTED tier: depth=2, conf>=0.5)
        indirect_id = "app.py:indirect_caller:Function"
        graph.add_node(Node(
            id=indirect_id, name="indirect_caller",
            kind=NodeKind.FUNCTION, file_path="app.py", start_line=30,
        ))
        graph.add_edge(Edge(
            source_id=indirect_id, target_id="app.py:direct_caller_0:Function",
            type=EdgeType.CALLS, confidence=0.7,
        ))

        # 1 process associated with direct_caller_0
        proc_id = "processes:auth_flow:Process"
        graph.add_node(Node(
            id=proc_id, name="auth_flow",
            kind=NodeKind.PROCESS, file_path="processes",
        ))
        graph.add_edge(Edge(
            source_id="app.py:direct_caller_0:Function", target_id=proc_id,
            type=EdgeType.STEP_IN_PROCESS, confidence=1.0,
        ))

        adapter = KuzuAdapter(db_path)
        adapter.init_db()
        adapter.bulk_load(graph)
        return adapter

    # -- context: compact default (include=None) --

    def test_context_compact_default(self, tmp_path):
        """include=None returns compact output: identity + count-only lines, no full symbol lists."""
        adapter = self._build_context_graph(tmp_path / "db_ctx_compact")
        output = format_context(self.TARGET_ID, adapter, "", include=None)

        # Identity always present
        assert "# handle_request" in output
        assert "app.py:10" in output

        # Compact: count-only lines (no ## headers for sections, no full symbol refs with confidence)
        assert "Callers: 3" in output
        assert "Callees: 2" in output
        assert "Processes: 1" in output
        assert "Heritage: 2" in output
        assert "Types: 1" in output

        # Should NOT have full caller/callee listings
        assert "- caller_0 [" not in output

    def test_context_include_all(self, tmp_path):
        """include=['all'] returns full output matching pre-phase-29 behavior."""
        adapter = self._build_context_graph(tmp_path / "db_ctx_all")
        output = format_context(self.TARGET_ID, adapter, "", include=["all"])

        # Full output has ## section headers
        assert "## Callers" in output or "## Top" in output
        assert "## Callees" in output
        assert "## Processes" in output
        assert "## Community" in output
        assert "## Heritage" in output
        assert "## Types" in output

        # Full output lists the callers
        assert "- caller_0 [" in output

    def test_context_include_callers_only(self, tmp_path):
        """include=['callers'] expands only callers section."""
        adapter = self._build_context_graph(tmp_path / "db_ctx_callers")
        output = format_context(self.TARGET_ID, adapter, "", include=["callers"])

        # Callers expanded: one row per caller, with file:line
        assert "- caller_0 [" in output

        # Other sections still compact
        assert "Callees: 2" in output
        assert "Processes: 1" in output

    def test_context_include_multiple(self, tmp_path):
        """include=['callers', 'heritage'] expands both sections."""
        adapter = self._build_context_graph(tmp_path / "db_ctx_multi")
        output = format_context(self.TARGET_ID, adapter, "", include=["callers", "heritage"])

        # Both expanded
        assert "- caller_0 [" in output  # callers expanded
        assert "BaseHandler" in output  # heritage expanded
        assert "ChildHandler" in output

        # Others still compact
        assert "Callees: 2" in output
        assert "Processes: 1" in output
        assert "Types: 1" in output

    def test_context_include_unknown_tag(self, tmp_path):
        """include=['unknown_tag'] is silently ignored, returns compact."""
        adapter = self._build_context_graph(tmp_path / "db_ctx_unknown")
        output = format_context(self.TARGET_ID, adapter, "", include=["unknown_tag"])

        # Should be compact (same as default)
        assert "Callers: 3" in output
        assert "- caller_0 [" not in output

    # -- impact: compact default (include=None) --

    def test_impact_compact_default(self, tmp_path):
        """include=None returns compact: summary line + process names, no symbol lists."""
        adapter = self._build_impact_graph(tmp_path / "db_imp_compact")
        output = format_impact(self.TARGET_ID, adapter, 3, "", include=None)

        # Summary line always present
        assert "Impact Analysis: handle_request" in output
        assert "symbols affected" in output

        # Compact: no full symbol listings with depth/confidence
        assert "depth:" not in output

        # Process names should appear on compact
        assert "auth_flow" in output

    def test_impact_include_all(self, tmp_path):
        """include=['all'] returns full output matching pre-phase-29 behavior."""
        adapter = self._build_impact_graph(tmp_path / "db_imp_all")
        output = format_impact(self.TARGET_ID, adapter, 3, "", include=["all"])

        # Full output has tier section headers with symbol lists
        assert "## WILL BREAK" in output
        assert "## LIKELY AFFECTED" in output
        assert "## MAY NEED TESTING" in output

        # Full output has depth/path_confidence per symbol
        assert "depth:" in output
        assert "path_confidence:" in output

    def test_impact_include_will_break(self, tmp_path):
        """include=['will_break'] expands only WILL BREAK tier symbols."""
        adapter = self._build_impact_graph(tmp_path / "db_imp_wb")
        output = format_impact(self.TARGET_ID, adapter, 3, "", include=["will_break"])

        # WILL BREAK expanded
        assert "## WILL BREAK" in output
        assert "direct_caller_0" in output
        assert "depth:" in output

    def test_impact_include_processes(self, tmp_path):
        """include=['processes'] shows full process info per tier."""
        adapter = self._build_impact_graph(tmp_path / "db_imp_proc")
        output = format_impact(self.TARGET_ID, adapter, 3, "", include=["processes"])

        # Process details should appear with tier breakdown
        assert "Affected processes" in output
        assert "auth_flow" in output


class TestScopedQuery:
    """Verify include parameter controls section expansion for query tool."""

    def _make_results(self, count: int = 3) -> list[SearchResult]:
        """Create test SearchResult objects."""
        return [
            SearchResult(
                node_id=f"app.py:func_{i}:Function",
                score=1.0 - i * 0.1,
                bm25_rank=i + 1,
                semantic_rank=None,
                text_snippet=f"This is the snippet for func_{i} doing something important.",
            )
            for i in range(count)
        ]

    def _make_process_groups(self, results: list[SearchResult]) -> dict[str, list[SearchResult]]:
        """Create test process groups."""
        return {
            "auth_flow": [results[0]],
            "_ungrouped": results[1:],
        }

    def test_query_compact_default(self):
        """include=None returns compact: name, kind, file:line, score -- no snippets, no process groups."""
        results = self._make_results()
        process_groups = self._make_process_groups(results)
        output = format_query_results(results, process_groups, "", include=None)

        # Has results count
        assert "Query Results (3)" in output

        # Compact: numbered list with score, no snippets
        assert "score:" in output
        # Should NOT have snippet text
        assert "snippet for func_" not in output
        # Should NOT have process group headers
        assert "### `auth_flow`" not in output

    def test_query_include_all(self):
        """include=['all'] returns full output with snippets and process groups."""
        results = self._make_results()
        process_groups = self._make_process_groups(results)
        output = format_query_results(results, process_groups, "", include=["all"])

        # Full output has snippets
        assert "snippet for func_0" in output
        # Full output has process group headers
        assert "### `auth_flow`" in output

    def test_query_include_snippets(self):
        """include=['snippets'] adds text snippets to results."""
        results = self._make_results()
        output = format_query_results(results, None, "", include=["snippets"])

        # Should have snippet text
        assert "snippet for func_0" in output
        # Should NOT have process group headers
        assert "### `auth_flow`" not in output

    def test_query_include_process_groups(self):
        """include=['process_groups'] shows process-grouped layout."""
        results = self._make_results()
        process_groups = self._make_process_groups(results)
        output = format_query_results(results, process_groups, "", include=["process_groups"])

        # Should have process group headers
        assert "### `auth_flow`" in output

    def test_query_empty_results_unchanged(self):
        """Empty results message stays the same regardless of include."""
        output = format_query_results([], None, "", include=["all"])
        assert "No results found" in output


class TestScopedDeadCode:
    """Verify include parameter controls section expansion for dead_code tool."""

    def _build_dead_code_graph(self, db_path):
        """Build a fixture graph with dead and suspected dead symbols."""
        graph = KnowledgeGraph()

        # 2 confirmed dead
        for i in range(2):
            graph.add_node(Node(
                id=f"dead.py:dead_func_{i}:Function",
                name=f"dead_func_{i}",
                kind=NodeKind.FUNCTION,
                file_path="dead.py",
                start_line=10 + i,
                metadata={"dead_status": "dead", "dead_reason": "no callers"},
            ))

        # 3 possibly dead (suspected)
        for i in range(3):
            graph.add_node(Node(
                id=f"suspect.py:suspect_func_{i}:Function",
                name=f"suspect_func_{i}",
                kind=NodeKind.FUNCTION,
                file_path="suspect.py",
                start_line=20 + i,
                metadata={"dead_status": "suspected", "dead_reason": "entry point exemption"},
            ))

        adapter = KuzuAdapter(db_path)
        adapter.init_db()
        adapter.bulk_load(graph)
        return adapter

    def test_dead_code_default_lists_confirmed(self, tmp_path):
        """include=None lists the confirmed-dead symbols (the answer) and only counts the possibly-dead tier.

        Before, the default printed counts and named nothing, so an agent had to know to pass include=["all"].
        """
        adapter = self._build_dead_code_graph(tmp_path / "db_dc_compact")
        output = format_dead_code(adapter, None, "", include=None)
        assert isinstance(output, str)  # the success path returns text; bad input returns an error result

        assert "2 confirmed in 1 files" in output
        assert "dead_func_0" in output and "dead.py" in output
        assert "suspect_func_0" not in output
        assert "3 possibly dead" in output

    def test_dead_code_include_all(self, tmp_path):
        """include=['all'] returns full output with symbol lists."""
        adapter = self._build_dead_code_graph(tmp_path / "db_dc_all")
        output = format_dead_code(adapter, None, "", include=["all"])
        assert isinstance(output, str)  # the success path returns text; bad input returns an error result

        # Full output has section headers and symbol names
        assert "## Confirmed dead" in output
        assert "## Possibly dead" in output
        assert "dead_func_0" in output
        assert "suspect_func_0" in output

    def test_dead_code_include_confirmed(self, tmp_path):
        """include=['confirmed'] expands only confirmed dead section."""
        adapter = self._build_dead_code_graph(tmp_path / "db_dc_conf")
        output = format_dead_code(adapter, None, "", include=["confirmed"])
        assert isinstance(output, str)  # the success path returns text; bad input returns an error result

        # Confirmed expanded
        assert "## Confirmed dead" in output
        assert "dead_func_0" in output

        # Possibly dead NOT expanded (compact)
        assert "suspect_func_0" not in output

    def test_dead_code_include_possibly_dead(self, tmp_path):
        """include=['possibly_dead'] expands only possibly dead section."""
        adapter = self._build_dead_code_graph(tmp_path / "db_dc_poss")
        output = format_dead_code(adapter, None, "", include=["possibly_dead"])
        assert isinstance(output, str)  # the success path returns text; bad input returns an error result

        # Possibly dead expanded; the confirmed list is the answer and is always shown
        assert "## Possibly dead" in output
        assert "suspect_func_0" in output
        assert "dead_func_0" in output


class TestToolDescriptions:
    """Verify all 8 tool docstrings contain enriched content markers."""

    def _get_tool_docstrings(self) -> dict[str, str]:
        """Extract tool docstrings from app.py source using AST.

        The cypher tool uses an f-string docstring (for schema injection),
        which the AST parser sees as a JoinedStr rather than a Constant.
        For cypher, we extract the raw f-string text from source instead.
        """
        import ast
        import re
        from pathlib import Path

        app_path = Path(__file__).parent.parent / "explorer" / "app.py"
        source = app_path.read_text()
        tree = ast.parse(source)

        # The core tools (search, callers, impact, context, cypher) carry short descriptions instead: see
        # test_tool_surface.py. The long-form contract below still holds for the opt-in tools.
        tool_names = {"query", "detect_changes", "diff_impact", "dead_code", "coupling"}
        docstrings: dict[str, str] = {}

        for node in ast.walk(tree):
            if isinstance(node, ast.AsyncFunctionDef) and node.name in tool_names:
                doc = ast.get_docstring(node)
                if doc:
                    docstrings[node.name] = doc
                elif node.name == "cypher":
                    # f-string docstring: extract from source lines
                    func_source = ast.get_source_segment(source, node)
                    if func_source:
                        # Find content between f""" and """
                        match = re.search(r'f"""(.*?)"""', func_source, re.DOTALL)
                        if match:
                            docstrings["cypher"] = match.group(1).strip()
        return docstrings

    def test_all_seven_tools_have_docstrings(self):
        docs = self._get_tool_docstrings()
        expected = {"query", "detect_changes", "diff_impact", "dead_code", "coupling"}
        assert set(docs.keys()) == expected, f"Missing docstrings for: {expected - set(docs.keys())}"

    def test_docstrings_contain_args(self):
        docs = self._get_tool_docstrings()
        for name, doc in docs.items():
            assert "Args:" in doc, f"{name} docstring missing 'Args:'"

    def test_docstrings_contain_output(self):
        docs = self._get_tool_docstrings()
        for name, doc in docs.items():
            assert "Output:" in doc, f"{name} docstring missing 'Output:'"

    def test_docstrings_contain_related(self):
        docs = self._get_tool_docstrings()
        for name, doc in docs.items():
            assert "Related:" in doc, f"{name} docstring missing 'Related:'"

    def test_docstrings_contain_parameter_examples(self):
        """Each docstring should contain at least one concrete parameter example."""
        docs = self._get_tool_docstrings()
        # Each tool should have a concrete example in its Args section
        example_markers = {
            "query": "authentication",
            "detect_changes": "HEAD~3",
            "diff_impact": "HEAD~3",
            "dead_code": "app/api/",
            "coupling": "auth.py",
        }
        for name, marker in example_markers.items():
            assert marker in docs[name], f"{name} docstring missing parameter example containing '{marker}'"

    def test_docstrings_contain_include_hints(self):
        docs = self._get_tool_docstrings()
        for name, doc in docs.items():
            assert "include_hints" in doc, f"{name} docstring missing 'include_hints' parameter"
