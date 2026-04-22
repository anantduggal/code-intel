"""Tests for the api_surface MCP tool formatting and path matching."""

from __future__ import annotations


class TestBuildPathMatchClause:
    """Tests for _build_path_match_clause path-to-Cypher translation."""

    def test_exact_path_produces_contains(self) -> None:
        """Exact path like /v1/invoices uses CONTAINS on node.name."""
        from code_intel.mcp.tools.api_surface import _build_path_match_clause

        clause, params = _build_path_match_clause("/v1/invoices", "ep", "p")
        assert "ep.name CONTAINS $p" in clause
        assert params == {"p": "/v1/invoices"}

    def test_wildcard_path_strips_star_and_uses_contains(self) -> None:
        """Wildcard path like /v1/invoice* strips * and uses CONTAINS with stripped value."""
        from code_intel.mcp.tools.api_surface import _build_path_match_clause

        clause, params = _build_path_match_clause("/v1/invoice*", "ep", "p")
        assert "ep.name CONTAINS $p" in clause
        assert params == {"p": "/v1/invoice"}

    def test_normalized_path_with_param(self) -> None:
        """Path with :param like /v1/invoices/:id uses CONTAINS."""
        from code_intel.mcp.tools.api_surface import _build_path_match_clause

        clause, params = _build_path_match_clause("/v1/invoices/:id", "ep", "p")
        assert "ep.name CONTAINS $p" in clause
        assert params == {"p": "/v1/invoices/:id"}


class TestResolveModulePath:
    """Tests for _resolve_module_path module-to-filepath conversion."""

    def test_invoice_module(self) -> None:
        """Module 'invoice' maps to full frontend file path."""
        from code_intel.mcp.tools.api_surface import _resolve_module_path

        result = _resolve_module_path("invoice")
        assert result == "frontend/packages/app/src/api/modules/invoice.ts"

    def test_draft_module(self) -> None:
        """Module 'draft' maps to full frontend file path."""
        from code_intel.mcp.tools.api_surface import _resolve_module_path

        result = _resolve_module_path("draft")
        assert result == "frontend/packages/app/src/api/modules/draft.ts"

    def test_complex_module_name(self) -> None:
        """Module with hyphen maps correctly."""
        from code_intel.mcp.tools.api_surface import _resolve_module_path

        result = _resolve_module_path("invoice-translate")
        assert result == "frontend/packages/app/src/api/modules/invoice-translate.ts"


class TestFormatMatchedEndpoints:
    """Tests for _format_matched_endpoints formatting grouped pairs."""

    def test_endpoint_with_callers(self) -> None:
        """Formats an endpoint with its FE callers grouped under it."""
        from code_intel.mcp.tools.api_surface import _format_matched_endpoints

        endpoints = [
            {
                "id": "ep1",
                "name": "GET /v1/invoices",
                "file_path": "example/services/invoice/handler.py",
                "start_line": 42,
            },
        ]
        caller_map = {
            "ep1": [
                {
                    "name": "GET /v1/invoices",
                    "file_path": "frontend/packages/app/src/api/modules/invoice.ts",
                    "start_line": 10,
                },
            ],
        }
        output = _format_matched_endpoints(endpoints, caller_map)
        assert "GET /v1/invoices" in output
        assert "handler.py" in output
        assert "invoice.ts" in output

    def test_endpoint_without_callers(self) -> None:
        """Endpoint with no callers still appears in output."""
        from code_intel.mcp.tools.api_surface import _format_matched_endpoints

        endpoints = [
            {
                "id": "ep1",
                "name": "POST /v1/upload",
                "file_path": "example/services/upload/handler.py",
                "start_line": 10,
            },
        ]
        caller_map: dict[str, list[dict]] = {}
        output = _format_matched_endpoints(endpoints, caller_map)
        assert "POST /v1/upload" in output
        assert "handler.py" in output


class TestFormatOrphanSection:
    """Tests for _format_orphan_section unmatched FE calls and uncalled BE endpoints."""

    def test_unmatched_fe_calls(self) -> None:
        """Shows unmatched FE calls section."""
        from code_intel.mcp.tools.api_surface import _format_orphan_section

        unmatched_fe = [
            {
                "name": "POST /v1/missing",
                "file_path": "frontend/packages/app/src/api/modules/invoice.ts",
                "start_line": 55,
            },
        ]
        uncalled_be: list[dict] = []
        output = _format_orphan_section(unmatched_fe, uncalled_be)
        assert "Unmatched FE calls" in output
        assert "POST /v1/missing" in output
        assert "Uncalled BE endpoints" in output
        assert "None" in output.split("Uncalled BE endpoints")[1]

    def test_uncalled_be_endpoints(self) -> None:
        """Shows uncalled BE endpoints section."""
        from code_intel.mcp.tools.api_surface import _format_orphan_section

        unmatched_fe: list[dict] = []
        uncalled_be = [
            {
                "name": "DELETE /v1/old",
                "file_path": "example/services/old/handler.py",
                "start_line": 20,
            },
        ]
        output = _format_orphan_section(unmatched_fe, uncalled_be)
        assert "Unmatched FE calls" in output
        assert "Uncalled BE endpoints" in output
        assert "DELETE /v1/old" in output

    def test_no_orphans(self) -> None:
        """Both sections show 'None' when no orphans."""
        from code_intel.mcp.tools.api_surface import _format_orphan_section

        output = _format_orphan_section([], [])
        assert "Unmatched FE calls" in output
        assert "Uncalled BE endpoints" in output
        # Both should have "None" after their headers
        assert output.count("None") >= 2


class TestApiSurfaceHints:
    """Tests for api_surface_hints function."""

    def test_basic_hints_with_matches(self) -> None:
        """Hints for matched endpoints suggest context and feature_flag."""
        from code_intel.mcp.hints import api_surface_hints

        output = api_surface_hints(match_count=3, unmatched_fe_count=0, uncalled_be_count=0)
        assert "## Next Steps" in output
        assert "context" in output.lower()
        assert "feature_flag" in output.lower()

    def test_unmatched_fe_hint(self) -> None:
        """Unmatched FE calls trigger specific hint."""
        from code_intel.mcp.hints import api_surface_hints

        output = api_surface_hints(match_count=1, unmatched_fe_count=2, uncalled_be_count=0)
        assert "unmatched" in output.lower() or "missing" in output.lower()

    def test_uncalled_be_hint(self) -> None:
        """Uncalled BE endpoints trigger dead code hint."""
        from code_intel.mcp.hints import api_surface_hints

        output = api_surface_hints(match_count=1, unmatched_fe_count=0, uncalled_be_count=3)
        assert "uncalled" in output.lower() or "dead" in output.lower()

    def test_no_matches_hint(self) -> None:
        """No matches produces appropriate suggestion."""
        from code_intel.mcp.hints import api_surface_hints

        output = api_surface_hints(match_count=0, unmatched_fe_count=0, uncalled_be_count=0)
        assert "## Next Steps" in output
