"""Pipeline composition integration tests (Phase 43 - PIPE-pipeline-composition, E2E-regression).

Tests cover:
- Synthetic TSX parsed into Component nodes with RENDERS edges
- Feature flag detection from useFeatureFlag call creates FeatureFlag node + GATES edge
- API client mapping with manually-added Endpoint creates CALLS_ENDPOINT edge
- Full pipeline output loads into KuzuDB and is queryable via Cypher
- All pipeline stages compose without error into a single KnowledgeGraph
"""

from __future__ import annotations

import os
import textwrap
from pathlib import Path

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.db import KuzuAdapter
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node

# ---------------------------------------------------------------------------
# Synthetic source files
# ---------------------------------------------------------------------------

SAMPLE_TSX_COMPONENT = textwrap.dedent("""\
    import React from 'react';
    import { useFeatureFlag } from '../featureflags/useFeatureFlag';

    export function TestPage() {
      const flag = useFeatureFlag('pipeline-test-flag');
      if (!flag.enabled) return null;
      return (
        <div>
          <ChildComponent />
        </div>
      );
    }

    export function ChildComponent() {
      return <div>Child</div>;
    }
""")

SAMPLE_TS_API_MODULE = textwrap.dedent("""\
    import request from '../request';

    export function getTest() {
        return request.get('/v1/pipeline-test');
    }
""")

# Minimal FeatureFlagSchemas source for _extract_fe_flags
SAMPLE_FE_FLAG_SCHEMA = textwrap.dedent("""\
    import { z } from 'zod';

    const TOGGLE = z.boolean();

    const FeatureFlagSchemas = {
      'pipeline-test-flag': TOGGLE,
    } as const satisfies Record<string, any>;
""")

# Minimal tsconfig.json
SAMPLE_TSCONFIG = '{"compilerOptions": {"paths": {"@/*": ["src/*"]}}}'

# Minimal pnpm-workspace.yaml
SAMPLE_PNPM_WORKSPACE = "packages:\n  - 'packages/*'\n"

# Minimal package.json
SAMPLE_PACKAGE_JSON = '{"name": "@frontend/app"}'


# ---------------------------------------------------------------------------
# Fixture: build synthetic Frontend tree + run pipeline
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def pipeline_result(tmp_path_factory: pytest.TempPathFactory) -> tuple[KuzuAdapter, KnowledgeGraph]:
    """Build synthetic Frontend tree, run pipeline stages, load into KuzuDB.

    Returns (adapter, graph) for tests to query.
    """
    from pipeline.api_client_mapper import map_api_clients
    from pipeline.feature_flag_detector import detect_feature_flags
    from pipeline.ts_file_walker import walk_ts_repo
    from pipeline.ts_import_resolver import resolve_ts_imports
    from pipeline.ts_parser import parse_ts_repo

    base = tmp_path_factory.mktemp("pipeline")
    frontend = base / "frontend"

    # Create directory structure
    comp_dir = frontend / "packages" / "app" / "src" / "modules" / "test" / "components"
    comp_dir.mkdir(parents=True)
    api_dir = frontend / "packages" / "app" / "src" / "api" / "modules"
    api_dir.mkdir(parents=True)
    flag_dir = frontend / "packages" / "app" / "src" / "featureflags"
    flag_dir.mkdir(parents=True)

    # Write synthetic source files
    (comp_dir / "TestPage.tsx").write_text(SAMPLE_TSX_COMPONENT)
    (api_dir / "test.ts").write_text(SAMPLE_TS_API_MODULE)
    (flag_dir / "useFeatureFlag.ts").write_text(SAMPLE_FE_FLAG_SCHEMA)

    # Write config files
    (frontend / "packages" / "app" / "tsconfig.json").write_text(SAMPLE_TSCONFIG)
    (frontend / "pnpm-workspace.yaml").write_text(SAMPLE_PNPM_WORKSPACE)
    (frontend / "packages" / "app" / "package.json").write_text(SAMPLE_PACKAGE_JSON)

    # Initialize git repo (walk_ts_repo uses `git ls-files` to discover tracked files)
    os.system(f"cd {frontend} && git init -q && git add -A && git commit -q -m 'init'")

    # Stage 1: Walk TS repo to discover files
    graph = walk_ts_repo(frontend, subdirs=None)

    # Stage 2: Parse TS/TSX to extract symbols
    graph, symbol_table = parse_ts_repo(graph, frontend)

    # Stage 3: Resolve imports (patches __unresolved__ targets in RENDERS/CALLS edges)
    graph = resolve_ts_imports(graph, symbol_table, frontend)

    # Stage 4: Detect feature flags (needs FE schema + parsed symbols for GATES)
    # Use base as dummy BE root (no BE flags needed for this test)
    be_root = base / "be"
    be_root.mkdir(exist_ok=True)
    graph = detect_feature_flags(graph, frontend, be_root)

    # Stage 5: Manually add Endpoint node, then run map_api_clients
    graph.add_node(
        Node(
            id="endpoint:GET:/v1/pipeline-test",
            name="GET /v1/pipeline-test",
            kind=NodeKind.ENDPOINT,
            file_path="example/some_handler.py",
            metadata={"http_method": "GET", "route_path": "/v1/pipeline-test"},
        )
    )
    graph = map_api_clients(graph, frontend)

    # Stage 6: Prune unresolved edges before KuzuDB load
    # In production, additional pipeline stages resolve most targets.
    # In the minimal synthetic tree, some remain dangling. KuzuDB requires
    # referential integrity, so we drop edges whose targets have no matching node.
    valid_node_ids = {n.id for n in graph.nodes()}
    graph._edges = [
        e for e in graph._edges
        if e.source_id in valid_node_ids and e.target_id in valid_node_ids
    ]

    # Stage 7: Load into KuzuDB
    db_path = base / "test_pipeline.db"
    adapter = KuzuAdapter(db_path)
    adapter.init_db()
    adapter.bulk_load(graph)

    return adapter, graph


# ---------------------------------------------------------------------------
# Tests: Component nodes from parsed TSX
# ---------------------------------------------------------------------------


def test_pipeline_produces_component_nodes(
    pipeline_result: tuple[KuzuAdapter, KnowledgeGraph],
) -> None:
    """After running ts_parser on synthetic TSX, graph contains Component nodes for TestPage and ChildComponent."""
    _adapter, graph = pipeline_result

    component_nodes = [n for n in graph.nodes() if n.kind == NodeKind.COMPONENT]
    component_names = {n.name for n in component_nodes}

    assert "TestPage" in component_names, f"TestPage not found in components: {component_names}"
    assert "ChildComponent" in component_names, f"ChildComponent not found in components: {component_names}"


# ---------------------------------------------------------------------------
# Tests: RENDERS edges between components
# ---------------------------------------------------------------------------


def test_pipeline_produces_renders_edges(
    pipeline_result: tuple[KuzuAdapter, KnowledgeGraph],
) -> None:
    """After running ts_parser, RENDERS edges connect TestPage -> ChildComponent."""
    _adapter, graph = pipeline_result

    renders_edges = [e for e in graph.edges() if e.type == EdgeType.RENDERS]

    # Find the TestPage -> ChildComponent RENDERS edge
    test_page_renders = [
        e
        for e in renders_edges
        if "TestPage" in e.source_id and "ChildComponent" in e.target_id
    ]
    assert len(test_page_renders) >= 1, (
        f"No RENDERS edge from TestPage to ChildComponent. "
        f"All RENDERS edges: {[(e.source_id, e.target_id) for e in renders_edges]}"
    )


# ---------------------------------------------------------------------------
# Tests: Feature flag detection
# ---------------------------------------------------------------------------


def test_pipeline_feature_flag_detection(
    pipeline_result: tuple[KuzuAdapter, KnowledgeGraph],
) -> None:
    """After detect_feature_flags, FeatureFlag node exists for 'pipeline-test-flag' with GATES edge."""
    _adapter, graph = pipeline_result

    # Check FeatureFlag node exists
    flag_nodes = [n for n in graph.nodes() if n.kind == NodeKind.FEATURE_FLAG]
    flag_keys = {n.name for n in flag_nodes}
    assert "pipeline-test-flag" in flag_keys, f"pipeline-test-flag not found in flags: {flag_keys}"

    # Check GATES edge exists from flag to enclosing component
    gates_edges = [e for e in graph.edges() if e.type == EdgeType.GATES]
    flag_node_id = f"flag:pipeline-test-flag:FeatureFlag"
    flag_gates = [e for e in gates_edges if e.source_id == flag_node_id]
    assert len(flag_gates) >= 1, (
        f"No GATES edge from {flag_node_id}. "
        f"All GATES edges: {[(e.source_id, e.target_id) for e in gates_edges]}"
    )

    # The GATES edge should point to the TestPage component (which contains the useFeatureFlag call)
    gate_target_ids = {e.target_id for e in flag_gates}
    testpage_targeted = any("TestPage" in tid for tid in gate_target_ids)
    assert testpage_targeted, f"GATES edge does not target TestPage. Targets: {gate_target_ids}"


# ---------------------------------------------------------------------------
# Tests: API call mapping
# ---------------------------------------------------------------------------


def test_pipeline_api_call_mapping(
    pipeline_result: tuple[KuzuAdapter, KnowledgeGraph],
) -> None:
    """After map_api_clients with manually-added Endpoint, CALLS_ENDPOINT edge connects APICall to Endpoint."""
    _adapter, graph = pipeline_result

    # Check APICall node was created for GET /v1/pipeline-test
    api_nodes = [n for n in graph.nodes() if n.kind == NodeKind.API_CALL]
    pipeline_test_calls = [n for n in api_nodes if "pipeline-test" in n.id]
    assert len(pipeline_test_calls) >= 1, (
        f"No APICall node for /v1/pipeline-test. "
        f"All APICall nodes: {[n.id for n in api_nodes]}"
    )

    # Check CALLS_ENDPOINT edge exists
    ce_edges = [e for e in graph.edges() if e.type == EdgeType.CALLS_ENDPOINT]
    pipeline_ce = [
        e for e in ce_edges if "pipeline-test" in e.source_id or "pipeline-test" in e.target_id
    ]
    assert len(pipeline_ce) >= 1, (
        f"No CALLS_ENDPOINT edge for pipeline-test. "
        f"All CALLS_ENDPOINT edges: {[(e.source_id, e.target_id) for e in ce_edges]}"
    )

    # Verify the edge connects APICall -> Endpoint
    for edge in pipeline_ce:
        assert edge.target_id == "endpoint:GET:/v1/pipeline-test"


# ---------------------------------------------------------------------------
# Tests: KuzuDB loading and Cypher queries
# ---------------------------------------------------------------------------


def test_pipeline_loads_into_kuzu(
    pipeline_result: tuple[KuzuAdapter, KnowledgeGraph],
) -> None:
    """After bulk_load into KuzuDB, Cypher queries return consistent results matching the in-memory graph."""
    adapter, graph = pipeline_result

    # Query all nodes from KuzuDB
    kuzu_nodes = adapter.query("MATCH (n:CodeNode) RETURN n.id, n.kind")
    kuzu_node_ids = {row[0] for row in kuzu_nodes}

    # Verify in-memory graph nodes are present in KuzuDB
    memory_node_ids = {n.id for n in graph.nodes()}
    assert memory_node_ids.issubset(kuzu_node_ids), (
        f"Missing nodes in KuzuDB: {memory_node_ids - kuzu_node_ids}"
    )

    # Query Component nodes from KuzuDB
    kuzu_components = adapter.query(
        "MATCH (n:CodeNode) WHERE n.kind = $kind RETURN n.name",
        {"kind": NodeKind.COMPONENT.value},
    )
    kuzu_comp_names = {row[0] for row in kuzu_components}
    assert "TestPage" in kuzu_comp_names
    assert "ChildComponent" in kuzu_comp_names

    # Query RENDERS edges from KuzuDB
    kuzu_renders = adapter.query(
        "MATCH (a:CodeNode)-[r:CodeRelation]->(b:CodeNode) "
        "WHERE r.type = $edge_type RETURN a.id, b.id",
        {"edge_type": EdgeType.RENDERS.value},
    )
    assert len(kuzu_renders) >= 1, "No RENDERS edges found in KuzuDB"

    # Query FeatureFlag node from KuzuDB
    kuzu_flags = adapter.query(
        "MATCH (n:CodeNode) WHERE n.kind = $kind RETURN n.name",
        {"kind": NodeKind.FEATURE_FLAG.value},
    )
    kuzu_flag_names = {row[0] for row in kuzu_flags}
    assert "pipeline-test-flag" in kuzu_flag_names

    # Query GATES edges from KuzuDB
    kuzu_gates = adapter.query(
        "MATCH (a:CodeNode)-[r:CodeRelation]->(b:CodeNode) "
        "WHERE r.type = $edge_type RETURN a.id, b.id",
        {"edge_type": EdgeType.GATES.value},
    )
    assert len(kuzu_gates) >= 1, "No GATES edges found in KuzuDB"

    # Query CALLS_ENDPOINT edges from KuzuDB
    kuzu_ce = adapter.query(
        "MATCH (a:CodeNode)-[r:CodeRelation]->(b:CodeNode) "
        "WHERE r.type = $edge_type RETURN a.id, b.id",
        {"edge_type": EdgeType.CALLS_ENDPOINT.value},
    )
    assert len(kuzu_ce) >= 1, "No CALLS_ENDPOINT edges found in KuzuDB"
