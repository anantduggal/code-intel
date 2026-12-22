"""Tests for the impact tool: tier classification boundaries and batch BFS/process integration.

Tier classification uses path confidence (product of edge confidences along a BFS path) with two thresholds:
  - WILL BREAK: a direct use >= 0.7 (see test_tier_rule.py)
  - LIKELY AFFECTED: any other path >= 0.3
  - MAY NEED TESTING: cumulative < 0.3

The batch integration tests verify that _batch_bfs and _batch_process_lookup
produce semantically equivalent results to the original per-node queries,
using real KuzuDB-backed graphs.
"""

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.db import KuzuAdapter
from code_intel.graph import KnowledgeGraph
from code_intel.mcp.tools.impact import (
    _TIER_LIKELY_AFFECTED,
    _TIER_MAY_NEED_TESTING,
    _TIER_WILL_BREAK,
    _batch_bfs,
    _batch_process_lookup,
    _classify_tier,
    format_impact,
)
from code_intel.models import Edge, Node


@pytest.mark.parametrize(
    ("cumulative_confidence", "expected"),
    [
        # --- WILL BREAK: cumulative >= 0.7 ---
        pytest.param(0.7, _TIER_WILL_BREAK, id="cumul0.7-will-break-boundary"),
        pytest.param(0.8, _TIER_WILL_BREAK, id="cumul0.8-will-break"),
        pytest.param(0.9, _TIER_WILL_BREAK, id="cumul0.9-will-break"),
        pytest.param(1.0, _TIER_WILL_BREAK, id="cumul1.0-will-break"),
        # --- LIKELY AFFECTED: 0.3 <= cumulative < 0.7 ---
        pytest.param(0.3, _TIER_LIKELY_AFFECTED, id="cumul0.3-likely-affected-boundary"),
        pytest.param(0.5, _TIER_LIKELY_AFFECTED, id="cumul0.5-likely-affected"),
        pytest.param(0.63, _TIER_LIKELY_AFFECTED, id="cumul0.63-likely-affected"),
        pytest.param(0.69, _TIER_LIKELY_AFFECTED, id="cumul0.69-likely-affected"),
        # --- MAY NEED TESTING: cumulative < 0.3 ---
        pytest.param(0.0, _TIER_MAY_NEED_TESTING, id="cumul0.0-may-need-testing"),
        pytest.param(0.1, _TIER_MAY_NEED_TESTING, id="cumul0.1-may-need-testing"),
        pytest.param(0.25, _TIER_MAY_NEED_TESTING, id="cumul0.25-may-need-testing"),
        pytest.param(0.29, _TIER_MAY_NEED_TESTING, id="cumul0.29-may-need-testing-boundary"),
        # --- Additional edge cases ---
        pytest.param(0.54, _TIER_LIKELY_AFFECTED, id="cumul0.54-likely-affected"),
        pytest.param(0.252, _TIER_MAY_NEED_TESTING, id="cumul0.252-may-need-testing"),
        pytest.param(0.999, _TIER_WILL_BREAK, id="cumul0.999-will-break"),
    ],
)
def test_classify_tier(cumulative_confidence: float, expected: str) -> None:
    """Verify _classify_tier returns the correct tier for boundary cases, for a direct use and for a longer path."""
    assert _classify_tier(cumulative_confidence, cumulative_confidence) == expected
    further = _TIER_LIKELY_AFFECTED if expected == _TIER_WILL_BREAK else expected
    assert _classify_tier(cumulative_confidence, 0.0) == further


# ---------------------------------------------------------------------------
# Batch BFS & Process Lookup integration tests
# ---------------------------------------------------------------------------


class TestBatchImpact:
    """Integration tests for _batch_bfs and _batch_process_lookup on real KuzuDB.

    Graph structure:
        root <-- caller_b (0.9) <-- caller_d (0.7) <-- caller_f (0.4)
        root <-- caller_c (0.9) <-- caller_e (0.6)
        root <-- shared_caller (0.9)  (also called by caller_b path but visited-set dedup)
        caller_b -[STEP_IN_PROCESS]-> auth_process
        caller_d -[STEP_IN_PROCESS]-> auth_process

    Edges are CALLS going FROM caller TO target (caller calls target).
    BFS traverses reverse direction: given root, find who calls root, then who calls them, etc.
    """

    ROOT_ID = "app.py:handle_request:Function"
    CALLER_B_ID = "app.py:caller_b:Function"
    CALLER_C_ID = "app.py:caller_c:Function"
    CALLER_D_ID = "app.py:caller_d:Function"
    CALLER_E_ID = "app.py:caller_e:Function"
    CALLER_F_ID = "app.py:caller_f:Function"
    SHARED_CALLER_ID = "app.py:shared_caller:Function"
    AUTH_PROCESS_ID = "processes:auth_process:Process"

    def _build_impact_graph(self, db_path):
        """Build and load a KuzuDB test graph for impact analysis."""
        graph = KnowledgeGraph()

        # Function nodes
        for node_id, name in [
            (self.ROOT_ID, "handle_request"),
            (self.CALLER_B_ID, "caller_b"),
            (self.CALLER_C_ID, "caller_c"),
            (self.CALLER_D_ID, "caller_d"),
            (self.CALLER_E_ID, "caller_e"),
            (self.CALLER_F_ID, "caller_f"),
            (self.SHARED_CALLER_ID, "shared_caller"),
        ]:
            graph.add_node(Node(
                id=node_id, name=name, kind=NodeKind.FUNCTION,
                file_path="app.py", start_line=10,
            ))

        # Process node
        graph.add_node(Node(
            id=self.AUTH_PROCESS_ID, name="auth_process",
            kind=NodeKind.PROCESS, file_path="processes",
        ))

        # CALLS edges (caller -> target, meaning caller calls target)
        # Depth 1: B calls root, C calls root, shared_caller calls root
        graph.add_edge(Edge(
            source_id=self.CALLER_B_ID, target_id=self.ROOT_ID,
            type=EdgeType.CALLS, confidence=0.9,
        ))
        graph.add_edge(Edge(
            source_id=self.CALLER_C_ID, target_id=self.ROOT_ID,
            type=EdgeType.CALLS, confidence=0.9,
        ))
        graph.add_edge(Edge(
            source_id=self.SHARED_CALLER_ID, target_id=self.ROOT_ID,
            type=EdgeType.CALLS, confidence=0.9,
        ))

        # Depth 2: D calls B, E calls C
        graph.add_edge(Edge(
            source_id=self.CALLER_D_ID, target_id=self.CALLER_B_ID,
            type=EdgeType.CALLS, confidence=0.7,
        ))
        graph.add_edge(Edge(
            source_id=self.CALLER_E_ID, target_id=self.CALLER_C_ID,
            type=EdgeType.CALLS, confidence=0.6,
        ))

        # Depth 3: F calls D
        graph.add_edge(Edge(
            source_id=self.CALLER_F_ID, target_id=self.CALLER_D_ID,
            type=EdgeType.CALLS, confidence=0.4,
        ))

        # shared_caller also calls caller_b (creates dedup scenario)
        graph.add_edge(Edge(
            source_id=self.SHARED_CALLER_ID, target_id=self.CALLER_B_ID,
            type=EdgeType.CALLS, confidence=0.9,
        ))

        # STEP_IN_PROCESS edges: caller_b and caller_d participate in auth_process
        graph.add_edge(Edge(
            source_id=self.CALLER_B_ID, target_id=self.AUTH_PROCESS_ID,
            type=EdgeType.STEP_IN_PROCESS, confidence=1.0,
        ))
        graph.add_edge(Edge(
            source_id=self.CALLER_D_ID, target_id=self.AUTH_PROCESS_ID,
            type=EdgeType.STEP_IN_PROCESS, confidence=1.0,
        ))

        adapter = KuzuAdapter(db_path)
        adapter.init_db()
        adapter.bulk_load(graph)
        return adapter

    def test_batch_bfs_three_depth_levels(self, tmp_path):
        """BFS from root produces correct tier assignments across 3 depths."""
        adapter = self._build_impact_graph(tmp_path / "db_bfs_3depth")
        tiers = _batch_bfs(adapter, self.ROOT_ID, max_depth=3)

        # Depth 1, cumulative 0.9 -> WILL BREAK: B, C, shared_caller
        will_break_ids = {s["id"] for s in tiers[_TIER_WILL_BREAK]}
        assert will_break_ids == {self.CALLER_B_ID, self.CALLER_C_ID, self.SHARED_CALLER_ID}

        # Depth 2, cumulative 0.63 and 0.54 -> LIKELY AFFECTED: D, E
        likely_ids = {s["id"] for s in tiers[_TIER_LIKELY_AFFECTED]}
        assert likely_ids == {self.CALLER_D_ID, self.CALLER_E_ID}

        # Depth 3, cumulative 0.252 -> MAY NEED TESTING: F
        may_test_ids = {s["id"] for s in tiers[_TIER_MAY_NEED_TESTING]}
        assert may_test_ids == {self.CALLER_F_ID}

        # Verify cumulative path_confidence values
        wb_by_id = {s["id"]: s for s in tiers[_TIER_WILL_BREAK]}
        assert wb_by_id[self.CALLER_B_ID]["path_confidence"] == pytest.approx(0.9)
        assert wb_by_id[self.CALLER_C_ID]["path_confidence"] == pytest.approx(0.9)
        assert wb_by_id[self.SHARED_CALLER_ID]["path_confidence"] == pytest.approx(0.9)

        la_by_id = {s["id"]: s for s in tiers[_TIER_LIKELY_AFFECTED]}
        assert la_by_id[self.CALLER_D_ID]["path_confidence"] == pytest.approx(0.63)
        assert la_by_id[self.CALLER_E_ID]["path_confidence"] == pytest.approx(0.54)

        mnt_by_id = {s["id"]: s for s in tiers[_TIER_MAY_NEED_TESTING]}
        assert mnt_by_id[self.CALLER_F_ID]["path_confidence"] == pytest.approx(0.252)

    def test_batch_bfs_visited_dedup(self, tmp_path):
        """shared_caller appears exactly once despite multiple paths."""
        adapter = self._build_impact_graph(tmp_path / "db_bfs_dedup")
        tiers = _batch_bfs(adapter, self.ROOT_ID, max_depth=3)

        # Collect all symbol IDs across all tiers
        all_ids = []
        for tier_symbols in tiers.values():
            all_ids.extend(s["id"] for s in tier_symbols)

        # shared_caller must appear exactly once
        assert all_ids.count(self.SHARED_CALLER_ID) == 1

        # Total unique symbols: B, C, shared_caller, D, E, F = 6
        assert len(all_ids) == 6

    def test_batch_bfs_empty_graph(self, tmp_path):
        """A symbol with no callers returns all-empty tiers."""
        # Build a graph with a single isolated node
        graph = KnowledgeGraph()
        graph.add_node(Node(
            id="lonely.py:alone:Function", name="alone",
            kind=NodeKind.FUNCTION, file_path="lonely.py",
        ))
        adapter = KuzuAdapter(tmp_path / "db_bfs_empty")
        adapter.init_db()
        adapter.bulk_load(graph)

        tiers = _batch_bfs(adapter, "lonely.py:alone:Function", max_depth=3)

        for tier_name in [_TIER_WILL_BREAK, _TIER_LIKELY_AFFECTED, _TIER_MAY_NEED_TESTING]:
            assert tiers[tier_name] == []

    def test_batch_process_lookup(self, tmp_path):
        """_batch_process_lookup returns correct {tier: [process_names]} mapping."""
        adapter = self._build_impact_graph(tmp_path / "db_proc_lookup")
        tiers = _batch_bfs(adapter, self.ROOT_ID, max_depth=3)
        tier_processes = _batch_process_lookup(adapter, tiers)

        # WILL BREAK tier has caller_b which is in auth_process
        assert "auth_process" in tier_processes[_TIER_WILL_BREAK]

        # LIKELY AFFECTED tier has caller_d which is in auth_process
        assert "auth_process" in tier_processes[_TIER_LIKELY_AFFECTED]

        # MAY NEED TESTING tier has caller_f which has no process
        assert tier_processes[_TIER_MAY_NEED_TESTING] == []

    def test_batch_process_lookup_no_processes(self, tmp_path):
        """Symbols with no STEP_IN_PROCESS edges return empty lists per tier."""
        # Build graph with callers but no process associations
        graph = KnowledgeGraph()
        graph.add_node(Node(
            id="x.py:root:Function", name="root",
            kind=NodeKind.FUNCTION, file_path="x.py",
        ))
        graph.add_node(Node(
            id="x.py:caller_a:Function", name="caller_a",
            kind=NodeKind.FUNCTION, file_path="x.py", start_line=5,
        ))
        graph.add_edge(Edge(
            source_id="x.py:caller_a:Function", target_id="x.py:root:Function",
            type=EdgeType.CALLS, confidence=0.9,
        ))

        adapter = KuzuAdapter(tmp_path / "db_no_proc")
        adapter.init_db()
        adapter.bulk_load(graph)

        tiers = _batch_bfs(adapter, "x.py:root:Function", max_depth=3)
        tier_processes = _batch_process_lookup(adapter, tiers)

        for tier_name in tier_processes:
            assert tier_processes[tier_name] == []

    def test_format_impact_semantic_equivalence(self, tmp_path):
        """format_impact produces output with expected tier counts and symbol names."""
        adapter = self._build_impact_graph(tmp_path / "db_format")
        output = format_impact(
            symbol_id=self.ROOT_ID,
            adapter=adapter,
            max_depth=3,
            staleness_header="",
            include=["all"],
        )

        # Verify tier counts in output
        assert "WILL BREAK (3)" in output
        assert "LIKELY AFFECTED (2)" in output
        assert "MAY NEED TESTING (1)" in output

        # Verify symbol names appear
        assert "caller_b" in output
        assert "caller_c" in output
        assert "caller_d" in output
        assert "caller_e" in output
        assert "caller_f" in output
        assert "shared_caller" in output

        # Verify summary line
        assert "6 symbols affected" in output

        # Verify output shows path_confidence (not confidence) for expanded symbols
        assert "path_confidence:" in output

        # Verify process association appears
        assert "auth_process" in output
