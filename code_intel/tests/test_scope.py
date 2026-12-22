"""Tests for repo derivation, scope clause generation, partitioning, and integration."""

from __future__ import annotations

import inspect
import json

from code_intel.db import _derive_repo
from code_intel.mcp.scope import build_scope_clause, filter_results_by_scope, format_repo_sections, partition_results_by_repo
from code_intel.mcp.tools import dead_code


class TestDeriveRepo:
    """Tests for _derive_repo function that classifies nodes by repo."""

    def test_frontend_prefix_returns_fe(self) -> None:
        """Nodes with frontend/ prefix should be classified as 'fe'."""
        result = _derive_repo("frontend/packages/app/src/App.tsx:App:Component", "Component", None)
        assert result == "fe"

    def test_the_repository_in_the_metadata_wins(self) -> None:
        """A [[repos]] build stamps each node with its repository's name."""
        result = _derive_repo("frontend/src/a.ts:f:Function", "Function", json.dumps({"repo": "shop"}))
        assert result == "shop"

    def test_no_frontend_prefix_returns_be(self) -> None:
        """Nodes without frontend/ prefix should return 'be'."""
        result = _derive_repo("example/services/auth/handler.py:login:Function", "Function", None)
        assert result == "be"

    def test_no_metadata_returns_be(self) -> None:
        """Nodes with no metadata should return 'be'."""
        result = _derive_repo("core/config.py:Config:Class", "Class", None)
        assert result == "be"


class TestBuildScopeClause:
    """Tests for build_scope_clause Cypher fragment generator."""

    def test_scope_fe(self) -> None:
        clause, params = build_scope_clause("n", "fe")
        assert clause == " AND n.repo = $scope"
        assert params == {"scope": "fe"}

    def test_scope_none(self) -> None:
        clause, params = build_scope_clause("n", None)
        assert clause == ""
        assert params == {}

    def test_scope_be_custom_alias(self) -> None:
        clause, params = build_scope_clause("sym", "be")
        assert clause == " AND sym.repo = $scope"
        assert params == {"scope": "be"}

    def test_scope_invalid(self) -> None:
        clause, params = build_scope_clause("n", "invalid")  # type: ignore[arg-type]
        assert clause == ""
        assert params == {}

    def test_the_removed_scope_cross_filters_nothing(self) -> None:
        """Only feature-flag nodes ever were "cross". Whoever still sends it must not read that nothing is affected."""
        assert build_scope_clause("n", "cross") == ("", {})  # type: ignore[arg-type]
        assert dead_code._languages(None, "cross") is None  # this tool refuses a word it does not know, but not this one
        results = [{"node_id": "frontend/src/App.tsx:App:Component"}, {"node_id": "shop/auth.py:login:Function"}]
        assert filter_results_by_scope(results, "cross") == results  # type: ignore[arg-type]

    def test_custom_param_name(self) -> None:
        clause, params = build_scope_clause("n", "fe", param_name="repo_filter")
        assert clause == " AND n.repo = $repo_filter"
        assert params == {"repo_filter": "fe"}


class TestPartitionResultsByRepo:
    """Tests for partition_results_by_repo grouping function."""

    def test_groups_by_repo(self) -> None:
        results = [
            {"name": "login", "repo": "be"},
            {"name": "App", "repo": "fe"},
            {"name": "logout", "repo": "be"},
        ]
        grouped = partition_results_by_repo(results)
        assert set(grouped.keys()) == {"be", "fe"}
        assert len(grouped["be"]) == 2
        assert len(grouped["fe"]) == 1

    def test_omits_empty_keys(self) -> None:
        results = [{"name": "login", "repo": "be"}]
        grouped = partition_results_by_repo(results)
        assert "fe" not in grouped

    def test_empty_input(self) -> None:
        grouped = partition_results_by_repo([])
        assert grouped == {}

    def test_custom_repo_key(self) -> None:
        results = [{"name": "x", "source_repo": "fe"}]
        grouped = partition_results_by_repo(results, repo_key="source_repo")
        assert "fe" in grouped


class TestFormatRepoSections:
    """Tests for format_repo_sections markdown formatter."""

    def test_correct_order_be_fe(self) -> None:
        items = [
            {"name": "App", "repo": "fe"},
            {"name": "login", "repo": "be"},
        ]
        output = format_repo_sections(items, lambda x: f"- {x['name']}")
        lines = output.strip().split("\n")
        # be comes first, then fe
        headers = [line for line in lines if line.startswith("##")]
        assert "Backend" in headers[0]
        assert "Frontend" in headers[1]
        assert len(headers) == 2

    def test_omits_empty_sections(self) -> None:
        items = [{"name": "login", "repo": "be"}]
        output = format_repo_sections(items, lambda x: f"- {x['name']}")
        assert "Frontend" not in output
        assert "Backend" in output

    def test_includes_count_in_header(self) -> None:
        items = [
            {"name": "a", "repo": "be"},
            {"name": "b", "repo": "be"},
        ]
        output = format_repo_sections(items, lambda x: f"- {x['name']}")
        assert "## Backend (2 results)" in output


class TestFilterResultsByScope:
    """Tests for filter_results_by_scope (BM25 post-filter)."""

    def test_filter_fe(self) -> None:
        results = [
            {"node_id": "frontend/src/App.tsx:App:Component"},
            {"node_id": "example/services/auth.py:login:Function"},
        ]
        filtered = filter_results_by_scope(results, "fe")
        assert len(filtered) == 1
        assert filtered[0]["node_id"].startswith("frontend/")

    def test_filter_be(self) -> None:
        results = [
            {"node_id": "frontend/src/App.tsx:App:Component"},
            {"node_id": "example/services/auth.py:login:Function"},
        ]
        filtered = filter_results_by_scope(results, "be")
        assert len(filtered) == 1
        assert "example/" in filtered[0]["node_id"]

    def test_filter_none_returns_all(self) -> None:
        results = [
            {"node_id": "frontend/src/App.tsx:App:Component"},
            {"node_id": "example/services/auth.py:login:Function"},
        ]
        filtered = filter_results_by_scope(results, None)
        assert len(filtered) == 2

    def test_custom_node_id_attr(self) -> None:
        results = [{"id": "frontend/src/App.tsx:App:Component"}]
        filtered = filter_results_by_scope(results, "fe", node_id_attr="id")
        assert len(filtered) == 1


# ---------------------------------------------------------------------------
# Integration tests: verify scope wiring through tool stack
# ---------------------------------------------------------------------------


class TestScopeQueryIntegration:
    """Integration tests for scope in query tool formatting."""

    def test_format_query_results_scoped_fe(self) -> None:
        """format_query_results with scope='fe' returns only frontend/ results."""
        from code_intel.mcp.tools.query import format_query_results
        from search.hybrid import SearchResult

        results = [
            SearchResult(node_id="frontend/src/App.tsx:App:Component", score=0.9, bm25_rank=1, semantic_rank=None, text_snippet="App component"),
            SearchResult(node_id="example/services/auth.py:login:Function", score=0.8, bm25_rank=2, semantic_rank=None, text_snippet="Login handler"),
        ]
        output = format_query_results(results, None, "", include_hints=False, scope="fe")
        assert "App" in output
        assert "login" not in output

    def test_format_query_results_scoped_be(self) -> None:
        """format_query_results with scope='be' returns only BE results."""
        from code_intel.mcp.tools.query import format_query_results
        from search.hybrid import SearchResult

        results = [
            SearchResult(node_id="frontend/src/App.tsx:App:Component", score=0.9, bm25_rank=1, semantic_rank=None, text_snippet="App component"),
            SearchResult(node_id="example/services/auth.py:login:Function", score=0.8, bm25_rank=2, semantic_rank=None, text_snippet="Login handler"),
        ]
        output = format_query_results(results, None, "", include_hints=False, scope="be")
        assert "login" in output
        assert "App" not in output

    def test_format_query_results_unscoped_returns_all(self) -> None:
        """format_query_results with scope=None returns all results."""
        from code_intel.mcp.tools.query import format_query_results
        from search.hybrid import SearchResult

        results = [
            SearchResult(node_id="frontend/src/App.tsx:App:Component", score=0.9, bm25_rank=1, semantic_rank=None, text_snippet="App component"),
            SearchResult(node_id="example/services/auth.py:login:Function", score=0.8, bm25_rank=2, semantic_rank=None, text_snippet="Login handler"),
        ]
        output = format_query_results(results, None, "", include_hints=False, scope=None)
        assert "App" in output
        assert "login" in output

    def test_format_query_results_unscoped_partitions_multi_repo(self) -> None:
        """format_query_results with scope=None partitions results by repo when multi-repo."""
        from code_intel.mcp.tools.query import format_query_results
        from search.hybrid import SearchResult

        results = [
            SearchResult(node_id="frontend/src/App.tsx:App:Component", score=0.9, bm25_rank=1, semantic_rank=None, text_snippet="App"),
            SearchResult(node_id="example/services/auth.py:login:Function", score=0.8, bm25_rank=2, semantic_rank=None, text_snippet="Login"),
        ]
        output = format_query_results(results, None, "", include_hints=False, scope=None)
        assert "## Backend" in output
        assert "## Frontend" in output


class TestScopeToolSignatures:
    """Verify scope parameter presence/absence on tool signatures."""

    def test_all_non_cypher_tools_have_scope(self) -> None:
        """All 7 non-cypher tool format functions accept a scope parameter."""
        from code_intel.mcp.tools.context import format_context
        from code_intel.mcp.tools.coupling import format_coupling
        from code_intel.mcp.tools.dead_code import format_dead_code
        from code_intel.mcp.tools.detect_changes import format_detect_changes
        from code_intel.mcp.tools.diff_impact import format_diff_impact
        from code_intel.mcp.tools.impact import format_impact
        from code_intel.mcp.tools.query import format_query_results

        for fn in [format_query_results, format_context, format_impact, format_dead_code, format_detect_changes, format_diff_impact, format_coupling]:
            sig = inspect.signature(fn)
            assert "scope" in sig.parameters, f"{fn.__name__} missing scope parameter"

    def test_cypher_tool_has_no_scope(self) -> None:
        """The cypher format function does NOT have a scope parameter."""
        from code_intel.mcp.tools.cypher import format_cypher

        sig = inspect.signature(format_cypher)
        assert "scope" not in sig.parameters

    def test_mcp_instructions_contains_scope_docs(self) -> None:
        """With the scoped opt-in tools served, the server instructions document the scope parameter."""
        from code_intel.mcp.surface import enabled_tools, instructions

        text = instructions(enabled_tools({"CODE_INTEL_TOOLS": "core,dead_code"}))
        assert "scope" in text
        assert "'fe'" in text
        assert "'be'" in text
        assert "cross" not in text

    def test_cypher_schema_includes_repo(self) -> None:
        """_cypher_schema string mentions 'repo' column."""
        # Need to read the schema string from within the register_tools closure.
        # We check the source code directly since the schema is defined as a local.
        import code_intel.explorer.app as app_module

        source = inspect.getsource(app_module.register_tools)
        assert "repo, metadata" in source


class TestScopeDetectChangesExtensions:
    """Verify detect_changes supports TS/TSX files."""

    def test_graph_extensions_includes_ts_tsx_py(self) -> None:
        """_GRAPH_EXTENSIONS contains .py, .ts, and .tsx."""
        from code_intel.mcp.tools.detect_changes import _GRAPH_EXTENSIONS

        assert ".py" in _GRAPH_EXTENSIONS
        assert ".ts" in _GRAPH_EXTENSIONS
        assert ".tsx" in _GRAPH_EXTENSIONS

    def test_graph_extensions_no_other_extensions(self) -> None:
        """_GRAPH_EXTENSIONS holds the parsed source extensions only (plain JavaScript is parsed since JS support)."""
        from code_intel.mcp.tools.detect_changes import _GRAPH_EXTENSIONS

        assert {".js", ".jsx", ".mjs", ".cjs"} <= _GRAPH_EXTENSIONS
        assert ".json" not in _GRAPH_EXTENSIONS
        assert ".md" not in _GRAPH_EXTENSIONS


class TestScopeBuildClauseIntegration:
    """Verify build_scope_clause integrates cleanly into existing WHERE clauses."""

    def test_clause_concatenates_with_existing_where(self) -> None:
        """build_scope_clause output appends cleanly to an existing WHERE clause."""
        base_where = "WHERE n.kind = 'Function'"
        clause, params = build_scope_clause("n", "be")
        full_where = base_where + clause
        assert full_where == "WHERE n.kind = 'Function' AND n.repo = $scope"
        assert params == {"scope": "be"}

    def test_clause_none_leaves_where_unchanged(self) -> None:
        """build_scope_clause with None doesn't alter the existing WHERE clause."""
        base_where = "WHERE n.kind = 'Function'"
        clause, params = build_scope_clause("n", None)
        full_where = base_where + clause
        assert full_where == "WHERE n.kind = 'Function'"
        assert params == {}


class TestScopeResourceSchema:
    """Verify schema resource documents the repo field."""

    def test_node_properties_include_repo(self) -> None:
        """_NODE_PROPERTIES string in resources.py includes the repo field."""
        from code_intel.mcp.resources import _NODE_PROPERTIES

        assert "repo" in _NODE_PROPERTIES
