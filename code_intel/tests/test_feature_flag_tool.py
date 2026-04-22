"""Tests for the feature_flag MCP tool formatting and wildcard matching."""

from __future__ import annotations

import json


class TestBuildKeyMatchClause:
    """Tests for _build_key_match_clause wildcard-to-Cypher translation."""

    def test_exact_match_no_wildcard(self) -> None:
        """Exact key without wildcards produces equality clause."""
        from code_intel.mcp.tools.feature_flag import _build_key_match_clause

        clause, params = _build_key_match_clause("checkout-v2", "flag", "k")
        assert clause == "flag.name = $k"
        assert params == {"k": "checkout-v2"}

    def test_prefix_match_trailing_wildcard(self) -> None:
        """Trailing * produces STARTS WITH via starts_with()."""
        from code_intel.mcp.tools.feature_flag import _build_key_match_clause

        clause, params = _build_key_match_clause("invoice*", "flag", "k")
        assert clause == "starts_with(flag.name, $k)"
        assert params == {"k": "invoice"}

    def test_contains_match_double_wildcard(self) -> None:
        """Wildcards on both ends produce CONTAINS clause."""
        from code_intel.mcp.tools.feature_flag import _build_key_match_clause

        clause, params = _build_key_match_clause("*paywall*", "flag", "k")
        assert clause == "flag.name CONTAINS $k"
        assert params == {"k": "paywall"}

    def test_suffix_match_leading_wildcard(self) -> None:
        """Leading * only produces ENDS WITH clause."""
        from code_intel.mcp.tools.feature_flag import _build_key_match_clause

        clause, params = _build_key_match_clause("*paywall", "flag", "k")
        assert clause == "flag.name ENDS WITH $k"
        assert params == {"k": "paywall"}


class TestFormatFlagHeader:
    """Tests for _format_flag_header output."""

    def test_cross_repo_variant_flag(self) -> None:
        """Cross-repo flag with variant schema shows type and status."""
        from code_intel.mcp.tools.feature_flag import _format_flag_header

        metadata = {
            "repo": "cross",
            "flag_key": "checkout-v2",
            "schema_type": "variant",
            "possible_values": ["control", "test"],
        }
        header = _format_flag_header("checkout-v2", metadata)
        assert "## Feature Flag: checkout-v2" in header
        assert "DEFAULT_VARIANTS" in header
        assert "control" in header
        assert "test" in header
        assert "Active on both FE and BE" in header

    def test_fe_only_flag_shows_missing_be(self) -> None:
        """FE-only flag (be_missing=True) shows missing status."""
        from code_intel.mcp.tools.feature_flag import _format_flag_header

        metadata = {
            "repo": "fe",
            "flag_key": "fe-only-flag",
            "schema_type": "toggle",
            "be_missing": True,
        }
        header = _format_flag_header("fe-only-flag", metadata)
        assert "FE only" in header
        assert "not in BE" in header

    def test_be_only_flag_shows_missing_fe(self) -> None:
        """BE-only flag (fe_missing=True) shows missing status."""
        from code_intel.mcp.tools.feature_flag import _format_flag_header

        metadata = {
            "repo": "be",
            "flag_key": "be-only-flag",
            "schema_type": "enum",
            "fe_missing": True,
        }
        header = _format_flag_header("be-only-flag", metadata)
        assert "BE only" in header
        assert "not in FE" in header


class TestFormatFESection:
    """Tests for _format_fe_section with gated components and renders children."""

    def test_gated_components_with_renders(self) -> None:
        """FE section shows gated components with gate type and renders children."""
        from code_intel.mcp.tools.feature_flag import _format_fe_section

        gates = [
            {
                "id": "frontend/src/Checkout.tsx:CheckoutPage:Component",
                "name": "CheckoutPage",
                "kind": "Component",
                "file_path": "frontend/src/Checkout.tsx",
                "start_line": 10,
                "repo": "fe",
                "gate_type": "enabled",
            },
        ]
        renders = {
            "frontend/src/Checkout.tsx:CheckoutPage:Component": [
                {"name": "CheckoutChat", "kind": "Component"},
                {"name": "CheckoutPreview", "kind": "Component"},
            ],
        }
        output = _format_fe_section(gates, renders)
        assert "### Frontend" in output
        assert "1 gated" in output
        assert "CheckoutPage" in output
        assert "gate: enabled" in output
        assert "renders CheckoutChat, CheckoutPreview" in output

    def test_empty_fe_section(self) -> None:
        """Empty FE section returns empty string."""
        from code_intel.mcp.tools.feature_flag import _format_fe_section

        output = _format_fe_section([], {})
        assert output == ""


class TestFormatBESection:
    """Tests for _format_be_section with gated functions."""

    def test_gated_functions(self) -> None:
        """BE section shows gated functions with gate type."""
        from code_intel.mcp.tools.feature_flag import _format_be_section

        gates = [
            {
                "id": "example/services/checkout/handler.py:create_session:Function",
                "name": "create_session",
                "kind": "Function",
                "file_path": "example/services/checkout/handler.py",
                "start_line": 42,
                "repo": "be",
                "gate_type": "enabled",
            },
        ]
        output = _format_be_section(gates)
        assert "### Backend" in output
        assert "1 gated" in output
        assert "create_session" in output
        assert "gate: enabled" in output

    def test_empty_be_section(self) -> None:
        """Empty BE section returns empty string."""
        from code_intel.mcp.tools.feature_flag import _format_be_section

        output = _format_be_section([])
        assert output == ""


class TestFormatDeadSignals:
    """Tests for _format_dead_signals output."""

    def test_active_on_both(self) -> None:
        """No missing signals shows 'active on both' message."""
        from code_intel.mcp.tools.feature_flag import _format_dead_signals

        metadata = {"repo": "cross"}
        output = _format_dead_signals(metadata)
        assert "None" in output
        assert "active on both" in output.lower() or "exists on both" in output.lower()

    def test_be_missing(self) -> None:
        """be_missing flag shows warning."""
        from code_intel.mcp.tools.feature_flag import _format_dead_signals

        metadata = {"repo": "fe", "be_missing": True}
        output = _format_dead_signals(metadata)
        assert "not in BE" in output or "BE" in output

    def test_fe_missing(self) -> None:
        """fe_missing flag shows warning."""
        from code_intel.mcp.tools.feature_flag import _format_dead_signals

        metadata = {"repo": "be", "fe_missing": True}
        output = _format_dead_signals(metadata)
        assert "not in FE" in output or "FE" in output


class TestFeatureFlagHints:
    """Tests for feature_flag_hints function."""

    def test_single_flag_with_gates(self) -> None:
        """Hints for a single flag with gates suggest context and api_surface."""
        from code_intel.mcp.hints import feature_flag_hints

        output = feature_flag_hints(flag_count=1, fe_gate_count=3, be_gate_count=2, has_dead_signal=False)
        assert "## Next Steps" in output
        assert "context" in output.lower()

    def test_dead_signal_hint(self) -> None:
        """Dead signal triggers cleanup hint."""
        from code_intel.mcp.hints import feature_flag_hints

        output = feature_flag_hints(flag_count=1, fe_gate_count=1, be_gate_count=0, has_dead_signal=True)
        assert "dead" in output.lower() or "cleanup" in output.lower()

    def test_multiple_flags_hint(self) -> None:
        """Multiple matched flags suggest using exact key."""
        from code_intel.mcp.hints import feature_flag_hints

        output = feature_flag_hints(flag_count=5, fe_gate_count=0, be_gate_count=0, has_dead_signal=False)
        assert "exact" in output.lower() or "focused" in output.lower()
