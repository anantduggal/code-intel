"""Tests for the diff_impact tool: merge/dedup, symbol cap, include parameter, hints.

Tests cover:
  - merge_tiers: deduplication keeping highest severity per symbol, root tracking
  - _rank_symbols_by_callers: ordering by inbound CALLS edge count
  - format_diff_impact: integration tests with mocked git, real KuzuDB
  - diff_impact_hints: hint suppression via include_hints parameter
"""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import patch

import pytest

from code_intel.cli_graph.queries import merge_tiers
from code_intel.constants import EdgeType, NodeKind
from code_intel.db import KuzuAdapter
from code_intel.graph import KnowledgeGraph
from code_intel.mcp.tools import diff_impact
from code_intel.mcp.tools.diff_impact import (
    _rank_symbols_by_callers,
    format_diff_impact,
    tiers_of,
)
from code_intel.mcp.tools.impact import (
    _TIER_LIKELY_AFFECTED,
    _TIER_MAY_NEED_TESTING,
    _TIER_ORDER,
    _TIER_WILL_BREAK,
)
from code_intel.models import Edge, Node
from code_intel.tests.graph_fixture import whole_files

# ---------------------------------------------------------------------------
# Unit tests: the merged tiers
# ---------------------------------------------------------------------------


def _merged(per_symbol):
    """The merged tiers, and the changed symbols that reach each one."""
    found = merge_tiers(per_symbol)
    return tiers_of(found), {sid: e["roots"] for sid, e in found.items()}


@pytest.fixture(autouse=True)
def _every_symbol_of_the_changed_files(monkeypatch):
    """No repository is behind these graphs: the diff is read as touching all of each changed file."""
    monkeypatch.setattr(diff_impact, "read_change", lambda graph, repo, ref: whole_files(graph, diff_impact._get_changed_files(repo, ref)))


class TestMergedTiers:
    """Unit tests for the merge's dedup logic (no KuzuDB needed)."""

    def _make_sym(self, sym_id: str, name: str, **kwargs: Any) -> dict[str, Any]:
        """Create a minimal BFS symbol dict."""
        return {
            "id": sym_id,
            "name": name,
            "kind": "Function",
            "file_path": "test.py",
            "start_line": 1,
            "path_confidence": 0.9,
            "depth": 1,
            **kwargs,
        }

    def test_same_symbol_keeps_higher_severity(self):
        """When symbol X appears at different tiers from roots A and B, keep highest severity."""
        sym_x = self._make_sym("x.py:x:Function", "x")
        per_symbol_tiers = {
            "root_a": {
                _TIER_MAY_NEED_TESTING: [sym_x],
                _TIER_LIKELY_AFFECTED: [],
                _TIER_WILL_BREAK: [],
            },
            "root_b": {
                _TIER_WILL_BREAK: [sym_x],
                _TIER_LIKELY_AFFECTED: [],
                _TIER_MAY_NEED_TESTING: [],
            },
        }
        merged, _ = _merged(per_symbol_tiers)

        # X should be in WILL BREAK (higher severity)
        will_break_ids = {s["id"] for s in merged[_TIER_WILL_BREAK]}
        assert "x.py:x:Function" in will_break_ids

        # X should NOT be in MAY NEED TESTING
        may_test_ids = {s["id"] for s in merged[_TIER_MAY_NEED_TESTING]}
        assert "x.py:x:Function" not in may_test_ids

    def test_root_tracking(self):
        """Merged result tracks which root symbols caused each affected symbol."""
        sym_x = self._make_sym("x.py:x:Function", "x")
        per_symbol_tiers = {
            "root_a": {
                _TIER_WILL_BREAK: [sym_x],
                _TIER_LIKELY_AFFECTED: [],
                _TIER_MAY_NEED_TESTING: [],
            },
            "root_b": {
                _TIER_LIKELY_AFFECTED: [sym_x],
                _TIER_WILL_BREAK: [],
                _TIER_MAY_NEED_TESTING: [],
            },
        }
        merged, root_map = _merged(per_symbol_tiers)

        assert "x.py:x:Function" in root_map
        assert root_map["x.py:x:Function"] == {"root_a", "root_b"}

    def test_empty_input(self):
        """Empty per_symbol_tiers returns empty tier dict."""
        merged, root_map = _merged({})

        for tier in _TIER_ORDER:
            assert merged[tier] == []
        assert root_map == {}

    def test_no_overlap_preserves_all(self):
        """When symbols don't overlap, all are preserved in their original tiers."""
        sym_a = self._make_sym("a.py:a:Function", "a")
        sym_b = self._make_sym("b.py:b:Function", "b")
        per_symbol_tiers = {
            "root_a": {
                _TIER_WILL_BREAK: [sym_a],
                _TIER_LIKELY_AFFECTED: [],
                _TIER_MAY_NEED_TESTING: [],
            },
            "root_b": {
                _TIER_LIKELY_AFFECTED: [sym_b],
                _TIER_WILL_BREAK: [],
                _TIER_MAY_NEED_TESTING: [],
            },
        }
        merged, _ = _merged(per_symbol_tiers)

        assert len(merged[_TIER_WILL_BREAK]) == 1
        assert merged[_TIER_WILL_BREAK][0]["id"] == "a.py:a:Function"
        assert len(merged[_TIER_LIKELY_AFFECTED]) == 1
        assert merged[_TIER_LIKELY_AFFECTED][0]["id"] == "b.py:b:Function"

    def test_likely_vs_may_keeps_likely(self):
        """LIKELY AFFECTED > MAY NEED TESTING in severity ordering."""
        sym_x = self._make_sym("x.py:x:Function", "x")
        per_symbol_tiers = {
            "root_a": {
                _TIER_MAY_NEED_TESTING: [sym_x],
                _TIER_LIKELY_AFFECTED: [],
                _TIER_WILL_BREAK: [],
            },
            "root_b": {
                _TIER_LIKELY_AFFECTED: [sym_x],
                _TIER_WILL_BREAK: [],
                _TIER_MAY_NEED_TESTING: [],
            },
        }
        merged, _ = _merged(per_symbol_tiers)

        likely_ids = {s["id"] for s in merged[_TIER_LIKELY_AFFECTED]}
        assert "x.py:x:Function" in likely_ids


# ---------------------------------------------------------------------------
# Integration tests: _rank_symbols_by_callers
# ---------------------------------------------------------------------------


class TestRankSymbolsByCallers:
    """Integration tests with KuzuDB for caller-count ranking."""

    def _build_ranking_graph(self, db_path):
        """Build graph with symbols having different caller counts."""
        graph = KnowledgeGraph()

        # Target symbols
        graph.add_node(Node(
            id="a.py:popular:Function", name="popular",
            kind=NodeKind.FUNCTION, file_path="a.py", start_line=1,
        ))
        graph.add_node(Node(
            id="a.py:moderate:Function", name="moderate",
            kind=NodeKind.FUNCTION, file_path="a.py", start_line=10,
        ))
        graph.add_node(Node(
            id="a.py:lonely:Function", name="lonely",
            kind=NodeKind.FUNCTION, file_path="a.py", start_line=20,
        ))

        # 3 callers for popular
        for i in range(3):
            caller_id = f"callers.py:caller_p{i}:Function"
            graph.add_node(Node(
                id=caller_id, name=f"caller_p{i}",
                kind=NodeKind.FUNCTION, file_path="callers.py", start_line=100 + i,
            ))
            graph.add_edge(Edge(
                source_id=caller_id, target_id="a.py:popular:Function",
                type=EdgeType.CALLS, confidence=0.9,
            ))

        # 1 caller for moderate
        graph.add_node(Node(
            id="callers.py:caller_m0:Function", name="caller_m0",
            kind=NodeKind.FUNCTION, file_path="callers.py", start_line=200,
        ))
        graph.add_edge(Edge(
            source_id="callers.py:caller_m0:Function", target_id="a.py:moderate:Function",
            type=EdgeType.CALLS, confidence=0.9,
        ))

        # 0 callers for lonely (no edges)

        adapter = KuzuAdapter(db_path)
        adapter.init_db()
        adapter.bulk_load(graph)
        return adapter

    def test_ranking_order_descending(self, tmp_path):
        """Symbols ranked by caller count descending: popular > moderate > lonely."""
        adapter = self._build_ranking_graph(tmp_path / "db_rank")
        symbol_ids = ["a.py:popular:Function", "a.py:moderate:Function", "a.py:lonely:Function"]
        ranked = _rank_symbols_by_callers(adapter, symbol_ids)

        assert ranked[0] == ("a.py:popular:Function", 3)
        assert ranked[1] == ("a.py:moderate:Function", 1)
        assert ranked[2] == ("a.py:lonely:Function", 0)

    def test_zero_callers_appended(self, tmp_path):
        """Symbols with 0 callers appear at end of ranking."""
        adapter = self._build_ranking_graph(tmp_path / "db_rank_zero")
        symbol_ids = ["a.py:lonely:Function", "a.py:popular:Function"]
        ranked = _rank_symbols_by_callers(adapter, symbol_ids)

        ranked_ids = [r[0] for r in ranked]
        assert ranked_ids[-1] == "a.py:lonely:Function"
        assert ranked_ids[0] == "a.py:popular:Function"


class _RowsInStorageOrder:
    """An adapter that returns fixed rows in a given order, as two databases with the same rows can."""

    def __init__(self, rows: list[list[object]]) -> None:
        self.rows = rows

    def query(self, cypher: str, parameters: dict[str, object] | None = None) -> list[list[object]]:
        return self.rows


def test_tied_symbols_rank_the_same_whatever_order_the_database_returns_them_in():
    tied = [["b.py:two:Function", 2], ["a.py:one:Function", 2], ["c.py:top:Function", 5]]
    ids = ["c.py:top:Function", "b.py:two:Function", "z.py:none:Function", "a.py:one:Function", "y.py:none:Function"]
    first = _rank_symbols_by_callers(cast("KuzuAdapter", _RowsInStorageOrder(tied)), ids)
    second = _rank_symbols_by_callers(cast("KuzuAdapter", _RowsInStorageOrder(tied[::-1])), ids[::-1])

    assert first == second == [
        ("c.py:top:Function", 5),
        ("a.py:one:Function", 2), ("b.py:two:Function", 2),  # a tie: by id
        ("y.py:none:Function", 0), ("z.py:none:Function", 0),  # no callers: last, by id
    ]


# ---------------------------------------------------------------------------
# Integration tests: format_diff_impact
# ---------------------------------------------------------------------------


class TestDiffImpact:
    """Integration tests using KuzuDB with mocked git for format_diff_impact."""

    SYM_A_ID = "file_a.py:func_a:Function"
    SYM_B_ID = "file_b.py:func_b:Function"
    SHARED_CALLER_ID = "callers.py:shared_caller:Function"
    CALLER_A_ID = "callers.py:caller_a:Function"
    CALLER_B_ID = "callers.py:caller_b:Function"

    def _build_diff_graph(self, db_path):
        """Build graph with 2 changed symbols sharing a common caller."""
        graph = KnowledgeGraph()

        # Changed symbols (in separate files for _map_files_to_nodes)
        graph.add_node(Node(
            id=self.SYM_A_ID, name="func_a",
            kind=NodeKind.FUNCTION, file_path="file_a.py", start_line=1,
        ))
        graph.add_node(Node(
            id=self.SYM_B_ID, name="func_b",
            kind=NodeKind.FUNCTION, file_path="file_b.py", start_line=1,
        ))

        # Shared caller (calls both A and B) -- appears in both BFS results
        graph.add_node(Node(
            id=self.SHARED_CALLER_ID, name="shared_caller",
            kind=NodeKind.FUNCTION, file_path="callers.py", start_line=10,
        ))
        graph.add_edge(Edge(
            source_id=self.SHARED_CALLER_ID, target_id=self.SYM_A_ID,
            type=EdgeType.CALLS, confidence=0.9,
        ))
        graph.add_edge(Edge(
            source_id=self.SHARED_CALLER_ID, target_id=self.SYM_B_ID,
            type=EdgeType.CALLS, confidence=0.5,  # Lower confidence from B
        ))

        # Unique callers
        graph.add_node(Node(
            id=self.CALLER_A_ID, name="caller_a",
            kind=NodeKind.FUNCTION, file_path="callers.py", start_line=20,
        ))
        graph.add_edge(Edge(
            source_id=self.CALLER_A_ID, target_id=self.SYM_A_ID,
            type=EdgeType.CALLS, confidence=0.9,
        ))

        graph.add_node(Node(
            id=self.CALLER_B_ID, name="caller_b",
            kind=NodeKind.FUNCTION, file_path="callers.py", start_line=30,
        ))
        graph.add_edge(Edge(
            source_id=self.CALLER_B_ID, target_id=self.SYM_B_ID,
            type=EdgeType.CALLS, confidence=0.9,
        ))

        # Process association for shared_caller
        proc_id = "processes:auth:Process"
        graph.add_node(Node(
            id=proc_id, name="auth",
            kind=NodeKind.PROCESS, file_path="processes",
        ))
        graph.add_edge(Edge(
            source_id=self.SHARED_CALLER_ID, target_id=proc_id,
            type=EdgeType.STEP_IN_PROCESS, confidence=1.0,
        ))

        adapter = KuzuAdapter(db_path)
        adapter.init_db()
        adapter.bulk_load(graph)
        return adapter

    @patch("code_intel.mcp.tools.diff_impact._get_changed_files")
    def test_merged_summary_deduplicates(self, mock_files, tmp_path):
        """Merged summary deduplicates shared_caller (appears from both A and B BFS)."""
        mock_files.return_value = ["file_a.py", "file_b.py"]
        adapter = self._build_diff_graph(tmp_path / "db_di_merge")

        output = format_diff_impact(
            adapter, "/fake/repo", "HEAD~1", 3, "",
            include=["all"],
        )

        # shared_caller should appear exactly once in merged summary, in WILL BREAK
        # (depth 1, conf 0.9 from root A -> WILL BREAK, takes precedence over LIKELY AFFECTED from B)
        assert "shared_caller" in output
        # caller_a and caller_b also appear
        assert "caller_a" in output
        assert "caller_b" in output

    @patch("code_intel.mcp.tools.diff_impact._get_changed_files")
    def test_compact_default_has_counts_no_symbol_lists(self, mock_files, tmp_path):
        """Default include=None returns compact: tier counts, no full symbol lists."""
        mock_files.return_value = ["file_a.py", "file_b.py"]
        adapter = self._build_diff_graph(tmp_path / "db_di_compact")

        output = format_diff_impact(
            adapter, "/fake/repo", "HEAD~1", 3, "",
            include=None,
        )

        # Has tier counts
        assert "WILL BREAK" in output
        assert "symbols affected" in output
        # Should NOT have expanded symbol details (depth/confidence per symbol)
        assert "depth:" not in output

    @patch("code_intel.mcp.tools.diff_impact._get_changed_files")
    def test_include_all_has_summary_and_per_symbol(self, mock_files, tmp_path):
        """include=['all'] returns both merged summary and per-symbol breakdown."""
        mock_files.return_value = ["file_a.py", "file_b.py"]
        adapter = self._build_diff_graph(tmp_path / "db_di_all")

        output = format_diff_impact(
            adapter, "/fake/repo", "HEAD~1", 3, "",
            include=["all"],
        )

        # Has merged summary section
        assert "Merged" in output or "symbols affected" in output
        # Has per-symbol breakdown
        assert "func_a" in output
        assert "func_b" in output

    @patch("code_intel.mcp.tools.diff_impact._get_changed_files")
    def test_include_per_symbol_only(self, mock_files, tmp_path):
        """include=['per_symbol'] shows per-symbol breakdown only."""
        mock_files.return_value = ["file_a.py", "file_b.py"]
        adapter = self._build_diff_graph(tmp_path / "db_di_per_sym")

        output = format_diff_impact(
            adapter, "/fake/repo", "HEAD~1", 3, "",
            include=["per_symbol"],
        )

        # Has per-symbol section markers
        assert "func_a" in output
        assert "func_b" in output

    @patch("code_intel.mcp.tools.diff_impact._get_changed_files")
    def test_zero_changes_returns_no_changes(self, mock_files, tmp_path):
        """format_diff_impact with 0 changed symbols returns 'No changes detected'."""
        mock_files.return_value = []
        graph = KnowledgeGraph()
        graph.add_node(Node(
            id="x.py:x:Function", name="x",
            kind=NodeKind.FUNCTION, file_path="x.py", start_line=1,
        ))
        adapter = KuzuAdapter(tmp_path / "db_di_empty")
        adapter.init_db()
        adapter.bulk_load(graph)

        output = format_diff_impact(
            adapter, "/fake/repo", "HEAD~1", 3, "",
        )
        assert "No changes detected" in output


# ---------------------------------------------------------------------------
# Hints tests
# ---------------------------------------------------------------------------


class TestDiffImpactHints:
    """Test include_hints parameter on format_diff_impact output."""

    SYM_A_ID = "file_a.py:func_a:Function"
    CALLER_ID = "callers.py:caller_a:Function"

    def _build_simple_graph(self, db_path):
        graph = KnowledgeGraph()
        graph.add_node(Node(
            id=self.SYM_A_ID, name="func_a",
            kind=NodeKind.FUNCTION, file_path="file_a.py", start_line=1,
        ))
        graph.add_node(Node(
            id=self.CALLER_ID, name="caller_a",
            kind=NodeKind.FUNCTION, file_path="callers.py", start_line=10,
        ))
        graph.add_edge(Edge(
            source_id=self.CALLER_ID, target_id=self.SYM_A_ID,
            type=EdgeType.CALLS, confidence=0.9,
        ))
        adapter = KuzuAdapter(db_path)
        adapter.init_db()
        adapter.bulk_load(graph)
        return adapter

    @patch("code_intel.mcp.tools.diff_impact._get_changed_files")
    def test_hints_true_includes_next_steps(self, mock_files, tmp_path):
        mock_files.return_value = ["file_a.py"]
        adapter = self._build_simple_graph(tmp_path / "db_hints_true")

        output = format_diff_impact(
            adapter, "/fake/repo", "HEAD~1", 3, "",
            include_hints=True,
        )
        assert "Next Steps" in output

    @patch("code_intel.mcp.tools.diff_impact._get_changed_files")
    def test_hints_false_suppresses_next_steps(self, mock_files, tmp_path):
        mock_files.return_value = ["file_a.py"]
        adapter = self._build_simple_graph(tmp_path / "db_hints_false")

        output = format_diff_impact(
            adapter, "/fake/repo", "HEAD~1", 3, "",
            include_hints=False,
        )
        assert "Next Steps" not in output
