"""Tests for feature flag detector (Phase 39 - FLAG-01, FLAG-02, FLAG-03, FLAG-04).

Tests cover:
- FE schema extraction: TOGGLE, DEFAULT_VARIANTS, ENUM with quoted+unquoted keys
- BE enum extraction: all enum classes, category assignment, _missing_ skip
- Cross-repo merge: shared/FE-only/BE-only flags, SAME_FLAG edges
- Node ID format: flag:{key}:FeatureFlag
- FE GATES edge detection: inline chained, variable binding, destructured, getFeatureFlag
- BE GATES edge detection: FlagExperiment references with gate_type classification
- Multi-hop flag tracing: flag -> GATES -> component -> RENDERS -> child
- End-to-end detect_feature_flags integration
"""

from __future__ import annotations

import textwrap
from pathlib import Path

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline.feature_flag_detector import (
    _create_flag_nodes_and_edges,
    _detect_be_gates,
    _detect_fe_gates,
    _extract_be_flags,
    _extract_fe_flags,
    detect_feature_flags,
)

# ---------------------------------------------------------------------------
# Sample sources
# ---------------------------------------------------------------------------

SAMPLE_FE_SOURCE = textwrap.dedent("""\
    import { z } from 'zod';

    const TOGGLE = z.boolean();
    const DEFAULT_VARIANTS = z.enum(['control', 'test']);
    const ENUM = <T extends string>(arg: T, ...args: T[]) => z.enum([arg, ...args]);

    const FeatureFlagSchemas = {
      show_tooltip: TOGGLE,
      'checkout-v2': DEFAULT_VARIANTS,
      'dark-mode': ENUM('control', 'test', 'test_v2'),
    } as const satisfies Record<string, any>;
""")

SAMPLE_BE_SOURCE = textwrap.dedent("""\
    from enum import Enum
    from typing import Any


    class FlagExperiment(str, Enum):
        UNKNOWN = "unknown"
        CHECKOUT_V2 = "checkout-v2"
        ENABLE_ADDRESS_AUTOCOMPLETE = "enable_address_autocomplete"
        RECOMMENDATIONS_CAROUSEL = "recommendations_carousel"

        @classmethod
        def _missing_(cls, value: Any) -> "FlagExperiment":
            return cls.UNKNOWN

    class FlagMobileExperiment(str, Enum):
        ENABLE_MOBILE_WISHLIST_V2 = "enable_mobile_wishlist_v2"

    class FlagBypasses(str, Enum):
        BYPASS_RATE_LIMIT = "bypass_rate_limit"

    class FlagPayload(str, Enum):
        GIFT_WRAP_OPTIONS = "gift_wrap_options"
""")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _write_fe_fixture(tmp_path: Path, source: str = SAMPLE_FE_SOURCE) -> Path:
    """Write FE flag source to expected path under a synthetic frontend root."""
    frontend = tmp_path / "frontend"
    fe_dir = frontend / "packages" / "app" / "src" / "featureflags"
    fe_dir.mkdir(parents=True)
    (fe_dir / "useFeatureFlag.ts").write_text(source, encoding="utf-8")
    return frontend


def _write_be_fixture(tmp_path: Path, source: str = SAMPLE_BE_SOURCE) -> Path:
    """Write BE posthog schema to expected path under a synthetic BE root."""
    be_root = tmp_path / "be"
    schema_dir = be_root / "example" / "core" / "models" / "flags"
    schema_dir.mkdir(parents=True)
    (schema_dir / "flag_schema.py").write_text(source, encoding="utf-8")
    return be_root


# ---------------------------------------------------------------------------
# TestFESchemaExtraction
# ---------------------------------------------------------------------------


class TestFESchemaExtraction:
    """Tests for _extract_fe_flags: tree-sitter parsing of FeatureFlagSchemas."""

    def test_extracts_correct_count(self, tmp_path: Path) -> None:
        frontend = _write_fe_fixture(tmp_path)
        flags = _extract_fe_flags(frontend)
        assert len(flags) == 3

    def test_toggle_schema_type(self, tmp_path: Path) -> None:
        frontend = _write_fe_fixture(tmp_path)
        flags = _extract_fe_flags(frontend)
        assert flags["show_tooltip"]["schema_type"] == "toggle"
        assert flags["show_tooltip"]["possible_values"] == ["true", "false"]

    def test_default_variants_schema_type(self, tmp_path: Path) -> None:
        frontend = _write_fe_fixture(tmp_path)
        flags = _extract_fe_flags(frontend)
        assert flags["checkout-v2"]["schema_type"] == "variant"
        assert flags["checkout-v2"]["possible_values"] == ["control", "test"]

    def test_enum_schema_type(self, tmp_path: Path) -> None:
        frontend = _write_fe_fixture(tmp_path)
        flags = _extract_fe_flags(frontend)
        assert flags["dark-mode"]["schema_type"] == "enum"
        assert flags["dark-mode"]["possible_values"] == ["control", "test", "test_v2"]

    def test_unquoted_key(self, tmp_path: Path) -> None:
        frontend = _write_fe_fixture(tmp_path)
        flags = _extract_fe_flags(frontend)
        assert "show_tooltip" in flags

    def test_quoted_key(self, tmp_path: Path) -> None:
        frontend = _write_fe_fixture(tmp_path)
        flags = _extract_fe_flags(frontend)
        assert "checkout-v2" in flags
        assert "dark-mode" in flags

    def test_missing_file_returns_empty(self, tmp_path: Path) -> None:
        flags = _extract_fe_flags(tmp_path / "nonexistent")
        assert flags == {}


# ---------------------------------------------------------------------------
# TestBEEnumExtraction
# ---------------------------------------------------------------------------


class TestBEEnumExtraction:
    """Tests for _extract_be_flags: regex parsing of FlagExperiment enums."""

    def test_extracts_all_members(self, tmp_path: Path) -> None:
        be_root = _write_be_fixture(tmp_path)
        flags = _extract_be_flags(be_root)
        # 4 enum classes: FlagExperiment(3 real + UNKNOWN), FlagMobileExperiment(1),
        # FlagBypasses(1), FlagPayload(1) = 7 total (UNKNOWN is not skipped,
        # only _missing_ is skipped)
        expected_keys = {
            "unknown",
            "checkout-v2",
            "enable_address_autocomplete",
            "recommendations_carousel",
            "enable_mobile_wishlist_v2",
            "bypass_rate_limit",
            "gift_wrap_options",
        }
        assert set(flags.keys()) == expected_keys

    def test_experiment_class_assignment(self, tmp_path: Path) -> None:
        be_root = _write_be_fixture(tmp_path)
        flags = _extract_be_flags(be_root)
        assert flags["checkout-v2"]["enum_class"] == "FlagExperiment"

    def test_mobile_class_assignment(self, tmp_path: Path) -> None:
        be_root = _write_be_fixture(tmp_path)
        flags = _extract_be_flags(be_root)
        assert flags["enable_mobile_wishlist_v2"]["enum_class"] == "FlagMobileExperiment"

    def test_bypass_class_assignment(self, tmp_path: Path) -> None:
        be_root = _write_be_fixture(tmp_path)
        flags = _extract_be_flags(be_root)
        assert flags["bypass_rate_limit"]["enum_class"] == "FlagBypasses"

    def test_payload_class_assignment(self, tmp_path: Path) -> None:
        be_root = _write_be_fixture(tmp_path)
        flags = _extract_be_flags(be_root)
        assert flags["gift_wrap_options"]["enum_class"] == "FlagPayload"

    def test_experiment_category(self, tmp_path: Path) -> None:
        be_root = _write_be_fixture(tmp_path)
        flags = _extract_be_flags(be_root)
        assert flags["checkout-v2"]["category"] == "experiment"

    def test_mobile_category(self, tmp_path: Path) -> None:
        be_root = _write_be_fixture(tmp_path)
        flags = _extract_be_flags(be_root)
        assert flags["enable_mobile_wishlist_v2"]["category"] == "mobile"

    def test_bypass_category(self, tmp_path: Path) -> None:
        be_root = _write_be_fixture(tmp_path)
        flags = _extract_be_flags(be_root)
        assert flags["bypass_rate_limit"]["category"] == "bypass"

    def test_payload_category(self, tmp_path: Path) -> None:
        be_root = _write_be_fixture(tmp_path)
        flags = _extract_be_flags(be_root)
        assert flags["gift_wrap_options"]["category"] == "payload"

    def test_skips_missing_method(self, tmp_path: Path) -> None:
        be_root = _write_be_fixture(tmp_path)
        flags = _extract_be_flags(be_root)
        # No key should have _missing_ as enum_name
        for info in flags.values():
            assert not info["enum_name"].startswith("_")

    def test_enum_name_preserved(self, tmp_path: Path) -> None:
        be_root = _write_be_fixture(tmp_path)
        flags = _extract_be_flags(be_root)
        assert flags["checkout-v2"]["enum_name"] == "CHECKOUT_V2"

    def test_missing_file_returns_empty(self, tmp_path: Path) -> None:
        flags = _extract_be_flags(tmp_path / "nonexistent")
        assert flags == {}


# ---------------------------------------------------------------------------
# TestCrossRepoMatching
# ---------------------------------------------------------------------------


class TestCrossRepoMatching:
    """Tests for _create_flag_nodes_and_edges: merge logic."""

    def _build_test_data(self) -> tuple[dict[str, dict[str, object]], dict[str, dict[str, str]]]:
        fe_flags: dict[str, dict[str, object]] = {
            "checkout-v2": {"schema_type": "variant", "possible_values": ["control", "test"]},
            "fe-only-flag": {"schema_type": "toggle", "possible_values": ["true", "false"]},
        }
        be_flags: dict[str, dict[str, str]] = {
            "checkout-v2": {"enum_name": "CHECKOUT_V2", "enum_class": "FlagExperiment", "category": "experiment"},
            "be-only-flag": {"enum_name": "BE_ONLY_FLAG", "enum_class": "FlagBypasses", "category": "bypass"},
        }
        return fe_flags, be_flags

    def test_total_node_count(self) -> None:
        graph = KnowledgeGraph()
        fe_flags, be_flags = self._build_test_data()
        _create_flag_nodes_and_edges(graph, fe_flags, be_flags)
        flag_nodes = [n for n in graph.nodes() if n.kind == NodeKind.FEATURE_FLAG]
        assert len(flag_nodes) == 3  # checkout-v2, fe-only-flag, be-only-flag

    def test_cross_repo_metadata(self) -> None:
        graph = KnowledgeGraph()
        fe_flags, be_flags = self._build_test_data()
        _create_flag_nodes_and_edges(graph, fe_flags, be_flags)
        node = graph.get_node("flag:checkout-v2:FeatureFlag")
        assert node is not None
        assert node.metadata is not None
        assert node.metadata["repo"] == "cross"
        # Has both FE and BE metadata
        assert node.metadata["schema_type"] == "variant"
        assert node.metadata["be_enum_name"] == "CHECKOUT_V2"

    def test_fe_only_metadata(self) -> None:
        graph = KnowledgeGraph()
        fe_flags, be_flags = self._build_test_data()
        _create_flag_nodes_and_edges(graph, fe_flags, be_flags)
        node = graph.get_node("flag:fe-only-flag:FeatureFlag")
        assert node is not None
        assert node.metadata is not None
        assert node.metadata["repo"] == "fe"
        assert node.metadata["be_missing"] is True

    def test_be_only_metadata(self) -> None:
        graph = KnowledgeGraph()
        fe_flags, be_flags = self._build_test_data()
        _create_flag_nodes_and_edges(graph, fe_flags, be_flags)
        node = graph.get_node("flag:be-only-flag:FeatureFlag")
        assert node is not None
        assert node.metadata is not None
        assert node.metadata["repo"] == "be"
        assert node.metadata["fe_missing"] is True

    def test_same_flag_edge_for_cross_repo(self) -> None:
        graph = KnowledgeGraph()
        fe_flags, be_flags = self._build_test_data()
        _create_flag_nodes_and_edges(graph, fe_flags, be_flags)
        same_flag_edges = graph.get_edges(edge_type=EdgeType.SAME_FLAG)
        assert len(same_flag_edges) == 1
        edge = same_flag_edges[0]
        assert edge.source_id == "flag:checkout-v2:FeatureFlag"
        assert "FlagExperiment" in edge.target_id

    def test_no_same_flag_edge_for_fe_only(self) -> None:
        graph = KnowledgeGraph()
        fe_flags, be_flags = self._build_test_data()
        _create_flag_nodes_and_edges(graph, fe_flags, be_flags)
        same_flag_edges = graph.get_edges(edge_type=EdgeType.SAME_FLAG)
        source_ids = {e.source_id for e in same_flag_edges}
        assert "flag:fe-only-flag:FeatureFlag" not in source_ids

    def test_no_same_flag_edge_for_be_only(self) -> None:
        graph = KnowledgeGraph()
        fe_flags, be_flags = self._build_test_data()
        _create_flag_nodes_and_edges(graph, fe_flags, be_flags)
        same_flag_edges = graph.get_edges(edge_type=EdgeType.SAME_FLAG)
        source_ids = {e.source_id for e in same_flag_edges}
        assert "flag:be-only-flag:FeatureFlag" not in source_ids

    def test_counts_returned(self) -> None:
        graph = KnowledgeGraph()
        fe_flags, be_flags = self._build_test_data()
        fe_only, be_only, cross = _create_flag_nodes_and_edges(graph, fe_flags, be_flags)
        assert fe_only == 1
        assert be_only == 1
        assert cross == 1


# ---------------------------------------------------------------------------
# TestFeatureFlagNodes
# ---------------------------------------------------------------------------


class TestFeatureFlagNodes:
    """Tests for FeatureFlag node structure and ID format."""

    def test_node_id_format(self) -> None:
        graph = KnowledgeGraph()
        fe_flags: dict[str, dict[str, object]] = {
            "my-flag": {"schema_type": "toggle", "possible_values": ["true", "false"]},
        }
        _create_flag_nodes_and_edges(graph, fe_flags, {})
        node = graph.get_node("flag:my-flag:FeatureFlag")
        assert node is not None

    def test_node_kind(self) -> None:
        graph = KnowledgeGraph()
        fe_flags: dict[str, dict[str, object]] = {
            "my-flag": {"schema_type": "toggle", "possible_values": ["true", "false"]},
        }
        _create_flag_nodes_and_edges(graph, fe_flags, {})
        node = graph.get_node("flag:my-flag:FeatureFlag")
        assert node is not None
        assert node.kind == NodeKind.FEATURE_FLAG

    def test_node_name_is_flag_key(self) -> None:
        graph = KnowledgeGraph()
        fe_flags: dict[str, dict[str, object]] = {
            "my-flag": {"schema_type": "toggle", "possible_values": ["true", "false"]},
        }
        _create_flag_nodes_and_edges(graph, fe_flags, {})
        node = graph.get_node("flag:my-flag:FeatureFlag")
        assert node is not None
        assert node.name == "my-flag"

    def test_node_file_path_empty(self) -> None:
        graph = KnowledgeGraph()
        fe_flags: dict[str, dict[str, object]] = {
            "my-flag": {"schema_type": "toggle", "possible_values": ["true", "false"]},
        }
        _create_flag_nodes_and_edges(graph, fe_flags, {})
        node = graph.get_node("flag:my-flag:FeatureFlag")
        assert node is not None
        assert node.file_path == ""

    def test_node_metadata_has_flag_key(self) -> None:
        graph = KnowledgeGraph()
        fe_flags: dict[str, dict[str, object]] = {
            "my-flag": {"schema_type": "toggle", "possible_values": ["true", "false"]},
        }
        _create_flag_nodes_and_edges(graph, fe_flags, {})
        node = graph.get_node("flag:my-flag:FeatureFlag")
        assert node is not None
        assert node.metadata is not None
        assert node.metadata["flag_key"] == "my-flag"

    def test_be_node_has_flag_category(self) -> None:
        graph = KnowledgeGraph()
        be_flags: dict[str, dict[str, str]] = {
            "my-be-flag": {"enum_name": "MY_BE_FLAG", "enum_class": "FlagPayload", "category": "payload"},
        }
        _create_flag_nodes_and_edges(graph, {}, be_flags)
        node = graph.get_node("flag:my-be-flag:FeatureFlag")
        assert node is not None
        assert node.metadata is not None
        assert node.metadata["flag_category"] == "payload"


# ---------------------------------------------------------------------------
# TestDetectFeatureFlags (integration)
# ---------------------------------------------------------------------------


class TestDetectFeatureFlags:
    """Integration test for detect_feature_flags end-to-end."""

    def test_end_to_end(self, tmp_path: Path) -> None:
        frontend = _write_fe_fixture(tmp_path)
        be_root = _write_be_fixture(tmp_path)

        graph = KnowledgeGraph()
        result = detect_feature_flags(graph, frontend, be_root)

        # Check that the graph was enriched
        flag_nodes = [n for n in result.nodes() if n.kind == NodeKind.FEATURE_FLAG]
        # FE: show_tooltip, checkout-v2, dark-mode (3)
        # BE: unknown, checkout-v2, enable_address_autocomplete, recommendations_carousel,
        #     enable_mobile_wishlist_v2, bypass_rate_limit, gift_wrap_options (7)
        # Shared: checkout-v2 (1 merged node)
        # Total: 3 + 7 - 1 = 9
        assert len(flag_nodes) == 9

        # Check cross-repo flag
        cross_node = result.get_node("flag:checkout-v2:FeatureFlag")
        assert cross_node is not None
        assert cross_node.metadata is not None
        assert cross_node.metadata["repo"] == "cross"

        # Check SAME_FLAG edge exists for cross-repo flag
        same_flag_edges = result.get_edges(edge_type=EdgeType.SAME_FLAG)
        assert len(same_flag_edges) >= 1
        cross_edge_sources = {e.source_id for e in same_flag_edges}
        assert "flag:checkout-v2:FeatureFlag" in cross_edge_sources

    def test_returns_graph(self, tmp_path: Path) -> None:
        frontend = _write_fe_fixture(tmp_path)
        be_root = _write_be_fixture(tmp_path)
        graph = KnowledgeGraph()
        result = detect_feature_flags(graph, frontend, be_root)
        assert result is graph


# ---------------------------------------------------------------------------
# FE GATES edge detection test fixtures
# ---------------------------------------------------------------------------

# TSX source with multiple flag usage patterns in components/hooks
SAMPLE_FE_COMPONENT_SOURCE = textwrap.dedent("""\
    import React from 'react';
    import { useFeatureFlag, getFeatureFlag } from '../featureflags/useFeatureFlag';

    export function FeaturePanel() {
      const isEnabled = useFeatureFlag('show_tooltip').enabled;
      return <div>{isEnabled && <Tooltip />}</div>;
    }

    export function VariantPanel() {
      const variant = useFeatureFlag('checkout-v2').is('test');
      return <div>{variant ? <TestFlow /> : <ControlFlow />}</div>;
    }

    export function BoundFlagPanel() {
      const flag = useFeatureFlag('dark-mode');
      if (flag.enabled) {
        return <DarkModeEditor />;
      }
      return <Fallback />;
    }

    export function DestructuredPanel() {
      const { enabled } = useFeatureFlag('show_tooltip');
      return <div>{enabled && <TooltipV2 />}</div>;
    }

    export function DisabledPanel() {
      if (!useFeatureFlag('show_tooltip').enabled) {
        return <Fallback />;
      }
      return <MainContent />;
    }

    export function GetFlagPanel() {
      const ff = getFeatureFlag('checkout-v2');
      return <div>{ff.enabled && <AgentPanel />}</div>;
    }

    export function DynamicKeyPanel() {
      const key = getDynamicKey();
      const flag = useFeatureFlag(key);
      return <div>{flag.enabled && <DynamicContent />}</div>;
    }
""")


def _write_fe_component_fixture(tmp_path: Path, source: str = SAMPLE_FE_COMPONENT_SOURCE) -> Path:
    """Write a TSX component file under frontend/packages/app/src/components/."""
    frontend = tmp_path / "frontend"
    comp_dir = frontend / "packages" / "app" / "src" / "components"
    comp_dir.mkdir(parents=True, exist_ok=True)
    (comp_dir / "FeaturePanels.tsx").write_text(source, encoding="utf-8")
    return frontend


def _build_fe_gates_graph(tmp_path: Path) -> tuple[KnowledgeGraph, Path]:
    """Build a graph with frontend/ symbol nodes + FeatureFlag nodes for FE GATES testing."""
    frontend = _write_fe_component_fixture(tmp_path)
    graph = KnowledgeGraph()

    file_path = "frontend/packages/app/src/components/FeaturePanels.tsx"

    # Add File node
    graph.add_node(Node(
        id=f"{file_path}::File",
        name="FeaturePanels.tsx",
        kind=NodeKind.FILE,
        file_path=file_path,
    ))

    # Add Component/Function nodes matching the TSX source line ranges
    graph.add_node(Node(
        id=f"{file_path}:FeaturePanel:Component",
        name="FeaturePanel",
        kind=NodeKind.COMPONENT,
        file_path=file_path,
        start_line=4,
        end_line=7,
    ))
    graph.add_node(Node(
        id=f"{file_path}:VariantPanel:Component",
        name="VariantPanel",
        kind=NodeKind.COMPONENT,
        file_path=file_path,
        start_line=9,
        end_line=12,
    ))
    graph.add_node(Node(
        id=f"{file_path}:BoundFlagPanel:Component",
        name="BoundFlagPanel",
        kind=NodeKind.COMPONENT,
        file_path=file_path,
        start_line=14,
        end_line=20,
    ))
    graph.add_node(Node(
        id=f"{file_path}:DestructuredPanel:Component",
        name="DestructuredPanel",
        kind=NodeKind.COMPONENT,
        file_path=file_path,
        start_line=22,
        end_line=25,
    ))
    graph.add_node(Node(
        id=f"{file_path}:DisabledPanel:Component",
        name="DisabledPanel",
        kind=NodeKind.COMPONENT,
        file_path=file_path,
        start_line=27,
        end_line=32,
    ))
    graph.add_node(Node(
        id=f"{file_path}:GetFlagPanel:Component",
        name="GetFlagPanel",
        kind=NodeKind.COMPONENT,
        file_path=file_path,
        start_line=34,
        end_line=37,
    ))
    graph.add_node(Node(
        id=f"{file_path}:DynamicKeyPanel:Component",
        name="DynamicKeyPanel",
        kind=NodeKind.COMPONENT,
        file_path=file_path,
        start_line=39,
        end_line=43,
    ))

    # Add FeatureFlag nodes
    for key in ("show_tooltip", "checkout-v2", "dark-mode"):
        graph.add_node(Node(
            id=f"flag:{key}:FeatureFlag",
            name=key,
            kind=NodeKind.FEATURE_FLAG,
            file_path="",
            metadata={"flag_key": key, "repo": "fe"},
        ))

    return graph, frontend


# ---------------------------------------------------------------------------
# TestFEGatesDetection
# ---------------------------------------------------------------------------


class TestFEGatesDetection:
    """Tests for _detect_fe_gates: GATES edges from FeatureFlag to FE components."""

    def test_inline_enabled_creates_gates_edge(self, tmp_path: Path) -> None:
        graph, frontend = _build_fe_gates_graph(tmp_path)
        fe_flags = {"show_tooltip": {}, "checkout-v2": {}, "dark-mode": {}}
        _detect_fe_gates(graph, frontend, fe_flags)
        # FeaturePanel uses useFeatureFlag('show_tooltip').enabled
        edges = [e for e in graph.get_edges(edge_type=EdgeType.GATES) if e.target_id.endswith(":FeaturePanel:Component")]
        assert len(edges) >= 1
        edge = edges[0]
        assert edge.source_id == "flag:show_tooltip:FeatureFlag"
        assert edge.metadata["gate_type"] == "enabled"
        assert edge.metadata.get("variant") is None

    def test_a_test_that_reads_a_flag_is_not_gated_by_it(self, tmp_path: Path) -> None:
        """TS test files are walked now (marked is_test). A test that reads or sets a flag exercises it; the flag
        does not gate that code, so no GATES edge points at it. The other components keep theirs."""
        graph, frontend = _build_fe_gates_graph(tmp_path)
        for n in graph.iter_nodes():
            if n.name == "FeaturePanel":
                n.is_test = True
        _detect_fe_gates(graph, frontend, {"show_tooltip": {}, "checkout-v2": {}, "dark-mode": {}})
        targets = {e.target_id.rsplit(":", 2)[-2] for e in graph.get_edges(edge_type=EdgeType.GATES)}
        assert "FeaturePanel" not in targets
        assert targets  # the non-test components are still gated

    def test_inline_is_variant_creates_gates_edge(self, tmp_path: Path) -> None:
        graph, frontend = _build_fe_gates_graph(tmp_path)
        fe_flags = {"show_tooltip": {}, "checkout-v2": {}, "dark-mode": {}}
        _detect_fe_gates(graph, frontend, fe_flags)
        # VariantPanel uses useFeatureFlag('checkout-v2').is('test')
        edges = [e for e in graph.get_edges(edge_type=EdgeType.GATES) if e.target_id.endswith(":VariantPanel:Component")]
        assert len(edges) >= 1
        edge = edges[0]
        assert edge.source_id == "flag:checkout-v2:FeatureFlag"
        assert edge.metadata["gate_type"] == "variant"
        assert edge.metadata["variant"] == "test"

    def test_variable_binding_creates_gates_edge(self, tmp_path: Path) -> None:
        graph, frontend = _build_fe_gates_graph(tmp_path)
        fe_flags = {"show_tooltip": {}, "checkout-v2": {}, "dark-mode": {}}
        _detect_fe_gates(graph, frontend, fe_flags)
        # BoundFlagPanel uses const flag = useFeatureFlag('dark-mode'); flag.enabled
        edges = [e for e in graph.get_edges(edge_type=EdgeType.GATES) if e.target_id.endswith(":BoundFlagPanel:Component")]
        assert len(edges) >= 1
        edge = edges[0]
        assert edge.source_id == "flag:dark-mode:FeatureFlag"

    def test_destructured_creates_gates_edge(self, tmp_path: Path) -> None:
        graph, frontend = _build_fe_gates_graph(tmp_path)
        fe_flags = {"show_tooltip": {}, "checkout-v2": {}, "dark-mode": {}}
        _detect_fe_gates(graph, frontend, fe_flags)
        # DestructuredPanel uses const { enabled } = useFeatureFlag('show_tooltip')
        edges = [e for e in graph.get_edges(edge_type=EdgeType.GATES) if e.target_id.endswith(":DestructuredPanel:Component")]
        assert len(edges) >= 1
        edge = edges[0]
        assert edge.source_id == "flag:show_tooltip:FeatureFlag"
        assert edge.metadata["gate_type"] == "enabled"

    def test_negated_creates_disabled_gate(self, tmp_path: Path) -> None:
        graph, frontend = _build_fe_gates_graph(tmp_path)
        fe_flags = {"show_tooltip": {}, "checkout-v2": {}, "dark-mode": {}}
        _detect_fe_gates(graph, frontend, fe_flags)
        # DisabledPanel uses !useFeatureFlag('show_tooltip').enabled
        edges = [e for e in graph.get_edges(edge_type=EdgeType.GATES) if e.target_id.endswith(":DisabledPanel:Component")]
        assert len(edges) >= 1
        edge = edges[0]
        assert edge.metadata["gate_type"] == "disabled"

    def test_get_feature_flag_creates_gates_edge(self, tmp_path: Path) -> None:
        graph, frontend = _build_fe_gates_graph(tmp_path)
        fe_flags = {"show_tooltip": {}, "checkout-v2": {}, "dark-mode": {}}
        _detect_fe_gates(graph, frontend, fe_flags)
        # GetFlagPanel uses getFeatureFlag('checkout-v2').enabled (via binding)
        edges = [e for e in graph.get_edges(edge_type=EdgeType.GATES) if e.target_id.endswith(":GetFlagPanel:Component")]
        assert len(edges) >= 1
        edge = edges[0]
        assert edge.source_id == "flag:checkout-v2:FeatureFlag"

    def test_dynamic_key_skipped(self, tmp_path: Path) -> None:
        graph, frontend = _build_fe_gates_graph(tmp_path)
        fe_flags = {"show_tooltip": {}, "checkout-v2": {}, "dark-mode": {}}
        _detect_fe_gates(graph, frontend, fe_flags)
        # DynamicKeyPanel uses useFeatureFlag(key) -- variable, not string literal
        edges = [e for e in graph.get_edges(edge_type=EdgeType.GATES) if e.target_id.endswith(":DynamicKeyPanel:Component")]
        assert len(edges) == 0

    def test_gates_edge_target_is_enclosing_symbol(self, tmp_path: Path) -> None:
        graph, frontend = _build_fe_gates_graph(tmp_path)
        fe_flags = {"show_tooltip": {}, "checkout-v2": {}, "dark-mode": {}}
        _detect_fe_gates(graph, frontend, fe_flags)
        # All GATES edges should target a Component node
        gates_edges = graph.get_edges(edge_type=EdgeType.GATES)
        for edge in gates_edges:
            target = graph.get_node(edge.target_id)
            assert target is not None, f"GATES target not found: {edge.target_id}"
            assert target.kind in (NodeKind.COMPONENT, NodeKind.HOOK, NodeKind.FUNCTION, NodeKind.METHOD)


# ---------------------------------------------------------------------------
# BE GATES edge detection test fixtures
# ---------------------------------------------------------------------------

SAMPLE_BE_CONSUMING_SOURCE = textwrap.dedent("""\
    from example.core.models.flags.flag_schema import FlagExperiment
    from example.helpers.experiment import ExperimentHelper
    from example.helpers.posthog import get_posthog_client


    def check_checkout(username: str) -> bool:
        return ExperimentHelper.is_experiment_enabled(
            FlagExperiment.CHECKOUT_V2, username
        )


    def get_asr_variant(username: str) -> str:
        return ExperimentHelper.get_experiment_variant_key(
            FlagExperiment.ENABLE_ADDRESS_AUTOCOMPLETE, username
        )


    def direct_sdk_call(username: str) -> str:
        return get_posthog_client().get_feature_flag(
            FlagExperiment.RECOMMENDATIONS_CAROUSEL, username
        )


    def bare_reference(username: str) -> None:
        flag = FlagExperiment.CHECKOUT_V2
        print(flag)
""")


def _write_be_consuming_fixture(tmp_path: Path, source: str = SAMPLE_BE_CONSUMING_SOURCE) -> Path:
    """Write a Python file with FlagExperiment references under a synthetic BE root."""
    be_root = tmp_path / "be"
    svc_dir = be_root / "example" / "services" / "invoice"
    svc_dir.mkdir(parents=True, exist_ok=True)
    (svc_dir / "flag_checks.py").write_text(source, encoding="utf-8")
    return be_root


def _build_be_gates_graph(tmp_path: Path) -> tuple[KnowledgeGraph, Path]:
    """Build a graph with BE function nodes + FeatureFlag nodes for BE GATES testing."""
    be_root = _write_be_consuming_fixture(tmp_path)
    graph = KnowledgeGraph()

    file_path = "example/services/invoice/flag_checks.py"

    # Add Function nodes matching the Python source
    graph.add_node(Node(
        id=f"{file_path}:check_checkout:Function",
        name="check_checkout",
        kind=NodeKind.FUNCTION,
        file_path=file_path,
        start_line=6,
        end_line=9,
    ))
    graph.add_node(Node(
        id=f"{file_path}:get_asr_variant:Function",
        name="get_asr_variant",
        kind=NodeKind.FUNCTION,
        file_path=file_path,
        start_line=12,
        end_line=15,
    ))
    graph.add_node(Node(
        id=f"{file_path}:direct_sdk_call:Function",
        name="direct_sdk_call",
        kind=NodeKind.FUNCTION,
        file_path=file_path,
        start_line=18,
        end_line=21,
    ))
    graph.add_node(Node(
        id=f"{file_path}:bare_reference:Function",
        name="bare_reference",
        kind=NodeKind.FUNCTION,
        file_path=file_path,
        start_line=24,
        end_line=26,
    ))

    # Add FeatureFlag nodes
    be_flags = {
        "checkout-v2": {"enum_name": "CHECKOUT_V2", "enum_class": "FlagExperiment", "category": "experiment"},
        "enable_address_autocomplete": {"enum_name": "ENABLE_ADDRESS_AUTOCOMPLETE", "enum_class": "FlagExperiment", "category": "experiment"},
        "recommendations_carousel": {"enum_name": "RECOMMENDATIONS_CAROUSEL", "enum_class": "FlagExperiment", "category": "experiment"},
    }
    for key, info in be_flags.items():
        graph.add_node(Node(
            id=f"flag:{key}:FeatureFlag",
            name=key,
            kind=NodeKind.FEATURE_FLAG,
            file_path="",
            metadata={"flag_key": key, "repo": "be", **info},
        ))

    return graph, be_root


# ---------------------------------------------------------------------------
# TestBEGatesDetection
# ---------------------------------------------------------------------------


class TestBEGatesDetection:
    """Tests for _detect_be_gates: GATES edges from FeatureFlag to BE functions."""

    def test_is_experiment_enabled_creates_gates_edge(self, tmp_path: Path) -> None:
        graph, be_root = _build_be_gates_graph(tmp_path)
        be_flags = {
            "checkout-v2": {"enum_name": "CHECKOUT_V2", "enum_class": "FlagExperiment", "category": "experiment"},
            "enable_address_autocomplete": {"enum_name": "ENABLE_ADDRESS_AUTOCOMPLETE", "enum_class": "FlagExperiment", "category": "experiment"},
            "recommendations_carousel": {"enum_name": "RECOMMENDATIONS_CAROUSEL", "enum_class": "FlagExperiment", "category": "experiment"},
        }
        _detect_be_gates(graph, be_root, be_flags)
        edges = [e for e in graph.get_edges(edge_type=EdgeType.GATES) if "check_checkout" in e.target_id]
        assert len(edges) == 1
        assert edges[0].source_id == "flag:checkout-v2:FeatureFlag"
        assert edges[0].metadata["gate_type"] == "enabled"

    def test_get_variant_key_creates_gates_edge(self, tmp_path: Path) -> None:
        graph, be_root = _build_be_gates_graph(tmp_path)
        be_flags = {
            "checkout-v2": {"enum_name": "CHECKOUT_V2", "enum_class": "FlagExperiment", "category": "experiment"},
            "enable_address_autocomplete": {"enum_name": "ENABLE_ADDRESS_AUTOCOMPLETE", "enum_class": "FlagExperiment", "category": "experiment"},
            "recommendations_carousel": {"enum_name": "RECOMMENDATIONS_CAROUSEL", "enum_class": "FlagExperiment", "category": "experiment"},
        }
        _detect_be_gates(graph, be_root, be_flags)
        edges = [e for e in graph.get_edges(edge_type=EdgeType.GATES) if "get_asr_variant" in e.target_id]
        assert len(edges) == 1
        assert edges[0].source_id == "flag:enable_address_autocomplete:FeatureFlag"
        assert edges[0].metadata["gate_type"] == "variant"

    def test_sdk_call_creates_gates_edge(self, tmp_path: Path) -> None:
        graph, be_root = _build_be_gates_graph(tmp_path)
        be_flags = {
            "checkout-v2": {"enum_name": "CHECKOUT_V2", "enum_class": "FlagExperiment", "category": "experiment"},
            "enable_address_autocomplete": {"enum_name": "ENABLE_ADDRESS_AUTOCOMPLETE", "enum_class": "FlagExperiment", "category": "experiment"},
            "recommendations_carousel": {"enum_name": "RECOMMENDATIONS_CAROUSEL", "enum_class": "FlagExperiment", "category": "experiment"},
        }
        _detect_be_gates(graph, be_root, be_flags)
        edges = [e for e in graph.get_edges(edge_type=EdgeType.GATES) if "direct_sdk_call" in e.target_id]
        assert len(edges) == 1
        assert edges[0].source_id == "flag:recommendations_carousel:FeatureFlag"
        assert edges[0].metadata["gate_type"] == "sdk_call"

    def test_bare_reference_creates_gates_edge(self, tmp_path: Path) -> None:
        graph, be_root = _build_be_gates_graph(tmp_path)
        be_flags = {
            "checkout-v2": {"enum_name": "CHECKOUT_V2", "enum_class": "FlagExperiment", "category": "experiment"},
            "enable_address_autocomplete": {"enum_name": "ENABLE_ADDRESS_AUTOCOMPLETE", "enum_class": "FlagExperiment", "category": "experiment"},
            "recommendations_carousel": {"enum_name": "RECOMMENDATIONS_CAROUSEL", "enum_class": "FlagExperiment", "category": "experiment"},
        }
        _detect_be_gates(graph, be_root, be_flags)
        edges = [e for e in graph.get_edges(edge_type=EdgeType.GATES) if "bare_reference" in e.target_id]
        assert len(edges) == 1
        assert edges[0].metadata["gate_type"] == "reference"

    def test_be_gates_target_is_function_node(self, tmp_path: Path) -> None:
        graph, be_root = _build_be_gates_graph(tmp_path)
        be_flags = {
            "checkout-v2": {"enum_name": "CHECKOUT_V2", "enum_class": "FlagExperiment", "category": "experiment"},
            "enable_address_autocomplete": {"enum_name": "ENABLE_ADDRESS_AUTOCOMPLETE", "enum_class": "FlagExperiment", "category": "experiment"},
            "recommendations_carousel": {"enum_name": "RECOMMENDATIONS_CAROUSEL", "enum_class": "FlagExperiment", "category": "experiment"},
        }
        _detect_be_gates(graph, be_root, be_flags)
        gates_edges = graph.get_edges(edge_type=EdgeType.GATES)
        for edge in gates_edges:
            target = graph.get_node(edge.target_id)
            assert target is not None, f"GATES target not found: {edge.target_id}"
            assert target.kind in (NodeKind.FUNCTION, NodeKind.METHOD)

    def test_be_long_function_still_gets_gates_edge(self, tmp_path: Path) -> None:
        """A function with >10 lines still gets GATES edge (reads raw file, not node.source)."""
        be_root = tmp_path / "be"
        svc_dir = be_root / "example" / "services" / "invoice"
        svc_dir.mkdir(parents=True, exist_ok=True)
        # Write a function that spans many lines
        long_source = "from example.core.models.flags.flag_schema import FlagExperiment\n"
        long_source += "from example.helpers.experiment import ExperimentHelper\n\n\n"
        long_source += "def long_function(username: str) -> bool:\n"
        for i in range(20):
            long_source += f"    x_{i} = {i}\n"
        long_source += "    return ExperimentHelper.is_experiment_enabled(\n"
        long_source += "        FlagExperiment.CHECKOUT_V2, username\n"
        long_source += "    )\n"
        (svc_dir / "long_func.py").write_text(long_source, encoding="utf-8")

        graph = KnowledgeGraph()
        file_path = "example/services/invoice/long_func.py"
        graph.add_node(Node(
            id=f"{file_path}:long_function:Function",
            name="long_function",
            kind=NodeKind.FUNCTION,
            file_path=file_path,
            start_line=5,
            end_line=27,
        ))
        graph.add_node(Node(
            id="flag:checkout-v2:FeatureFlag",
            name="checkout-v2",
            kind=NodeKind.FEATURE_FLAG,
            file_path="",
            metadata={"flag_key": "checkout-v2", "repo": "be"},
        ))
        be_flags = {
            "checkout-v2": {"enum_name": "CHECKOUT_V2", "enum_class": "FlagExperiment", "category": "experiment"},
        }
        _detect_be_gates(graph, be_root, be_flags)
        edges = graph.get_edges(edge_type=EdgeType.GATES)
        assert len(edges) == 1
        assert edges[0].target_id == f"{file_path}:long_function:Function"


# ---------------------------------------------------------------------------
# TestMultiHopTracing
# ---------------------------------------------------------------------------


class TestMultiHopTracing:
    """Tests for multi-hop flag tracing: flag -> GATES -> hook -> USES_HOOK edge chain."""

    def test_flag_to_hook_to_component_traversable(self) -> None:
        """flag -> GATES -> hook, hook -> USES_HOOK -> component is traversable."""
        graph = KnowledgeGraph()

        # Create nodes
        graph.add_node(Node(
            id="flag:test-flag:FeatureFlag",
            name="test-flag",
            kind=NodeKind.FEATURE_FLAG,
            file_path="",
        ))
        graph.add_node(Node(
            id="frontend/src/hooks/useTestFlag.ts:useTestFlag:Hook",
            name="useTestFlag",
            kind=NodeKind.HOOK,
            file_path="frontend/src/hooks/useTestFlag.ts",
            start_line=1,
            end_line=5,
        ))
        graph.add_node(Node(
            id="frontend/src/Feature.tsx:FeaturePanel:Component",
            name="FeaturePanel",
            kind=NodeKind.COMPONENT,
            file_path="frontend/src/Feature.tsx",
            start_line=1,
            end_line=20,
        ))

        # GATES edge from flag to hook
        graph.add_edge(Edge(
            source_id="flag:test-flag:FeatureFlag",
            target_id="frontend/src/hooks/useTestFlag.ts:useTestFlag:Hook",
            type=EdgeType.GATES,
            metadata={"gate_type": "enabled"},
        ))
        # USES_HOOK edge from component to hook
        graph.add_edge(Edge(
            source_id="frontend/src/Feature.tsx:FeaturePanel:Component",
            target_id="frontend/src/hooks/useTestFlag.ts:useTestFlag:Hook",
            type=EdgeType.USES_HOOK,
        ))

        # Traverse: flag -> GATES -> hook
        gates_edges = graph.get_edges(edge_type=EdgeType.GATES, source_id="flag:test-flag:FeatureFlag")
        assert len(gates_edges) == 1
        hook_id = gates_edges[0].target_id
        assert hook_id == "frontend/src/hooks/useTestFlag.ts:useTestFlag:Hook"

        # hook -> USES_HOOK -> component (reverse: find edges targeting the hook)
        uses_hook_edges = [e for e in graph.get_edges(edge_type=EdgeType.USES_HOOK) if e.target_id == hook_id]
        assert len(uses_hook_edges) == 1
        component_id = uses_hook_edges[0].source_id
        assert component_id == "frontend/src/Feature.tsx:FeaturePanel:Component"


# ---------------------------------------------------------------------------
# TestFlagTracing (FLAG-04: full UI tree tracing)
# ---------------------------------------------------------------------------


class TestFlagTracing:
    """Tests validating FLAG-04: Given a flag key, trace the full UI tree the flag controls."""

    def test_flag_gates_component_renders_child(self) -> None:
        """flag -> GATES -> component -> RENDERS -> child is fully traversable."""
        graph = KnowledgeGraph()

        # Create nodes
        graph.add_node(Node(
            id="flag:test-flag:FeatureFlag",
            name="test-flag",
            kind=NodeKind.FEATURE_FLAG,
            file_path="",
        ))
        graph.add_node(Node(
            id="frontend/src/Feature.tsx:FeaturePanel:Component",
            name="FeaturePanel",
            kind=NodeKind.COMPONENT,
            file_path="frontend/src/Feature.tsx",
            start_line=1,
            end_line=20,
        ))
        graph.add_node(Node(
            id="frontend/src/Feature.tsx:ChildWidget:Component",
            name="ChildWidget",
            kind=NodeKind.COMPONENT,
            file_path="frontend/src/Feature.tsx",
            start_line=22,
            end_line=30,
        ))

        # GATES edge from flag to parent component
        graph.add_edge(Edge(
            source_id="flag:test-flag:FeatureFlag",
            target_id="frontend/src/Feature.tsx:FeaturePanel:Component",
            type=EdgeType.GATES,
            metadata={"gate_type": "enabled"},
        ))
        # RENDERS edge from parent to child
        graph.add_edge(Edge(
            source_id="frontend/src/Feature.tsx:FeaturePanel:Component",
            target_id="frontend/src/Feature.tsx:ChildWidget:Component",
            type=EdgeType.RENDERS,
        ))

        # Traverse: flag -> GATES -> FeaturePanel
        gates_edges = graph.get_edges(edge_type=EdgeType.GATES, source_id="flag:test-flag:FeatureFlag")
        assert len(gates_edges) == 1
        parent_id = gates_edges[0].target_id
        assert parent_id == "frontend/src/Feature.tsx:FeaturePanel:Component"

        # Traverse: FeaturePanel -> RENDERS -> ChildWidget
        renders_edges = graph.get_edges(edge_type=EdgeType.RENDERS, source_id=parent_id)
        assert len(renders_edges) == 1
        child_id = renders_edges[0].target_id
        assert child_id == "frontend/src/Feature.tsx:ChildWidget:Component"

        # Verify the full path
        node = graph.get_node(child_id)
        assert node is not None
        assert node.name == "ChildWidget"
