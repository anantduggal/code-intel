"""Pipeline composition integration tests (Phase 43 - PIPE-pipeline-composition, E2E-regression).

Tests cover:
- Synthetic TSX parsed into Component nodes with RENDERS edges
- API client mapping with manually-added Endpoint creates CALLS_ENDPOINT edge
- Full pipeline output loads into the store and can be asked
- All pipeline stages compose without error into a single KnowledgeGraph
"""

from __future__ import annotations

import os
import textwrap

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.db import GraphStore
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node

# ---------------------------------------------------------------------------
# Synthetic source files
# ---------------------------------------------------------------------------

SAMPLE_TSX_COMPONENT = textwrap.dedent("""\
    import React from 'react';

    export function TestPage() {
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
    export function getTest() {
        return fetch('/v1/pipeline-test');
    }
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
def pipeline_result(tmp_path_factory: pytest.TempPathFactory) -> tuple[GraphStore, KnowledgeGraph]:
    """Build synthetic Frontend tree, run pipeline stages, load into the store.

    Returns (adapter, graph) for tests to query.
    """
    from pipeline.api_client_mapper import match_api_calls
    from pipeline.languages.ts_calls import trace_ts_calls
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

    # Write synthetic source files
    (comp_dir / "TestPage.tsx").write_text(SAMPLE_TSX_COMPONENT)
    (api_dir / "test.ts").write_text(SAMPLE_TS_API_MODULE)

    # Write config files
    (frontend / "packages" / "app" / "tsconfig.json").write_text(SAMPLE_TSCONFIG)
    (frontend / "pnpm-workspace.yaml").write_text(SAMPLE_PNPM_WORKSPACE)
    (frontend / "packages" / "app" / "package.json").write_text(SAMPLE_PACKAGE_JSON)

    # Initialize git repo (walk_ts_repo uses `git ls-files` to discover tracked files)
    os.system(f"cd {frontend} && git init -q && git add -A && git commit -q -m 'init'")

    # Stage 1: Walk TS repo to discover files
    graph = walk_ts_repo(frontend)

    # Stage 2: Parse TS/TSX to extract symbols
    graph, symbol_table = parse_ts_repo(graph, frontend)

    # Stage 3: Resolve imports and link the calls, tags and hooks
    graph = resolve_ts_imports(graph, symbol_table, frontend)
    trace_ts_calls(graph, frontend)

    # Stage 4: Manually add Endpoint node, then match the requests with it
    graph.add_node(
        Node(
            id="endpoint:GET:/v1/pipeline-test",
            name="GET /v1/pipeline-test",
            kind=NodeKind.ENDPOINT,
            file_path="example/some_handler.py",
            metadata={"http_method": "GET", "route_path": "/v1/pipeline-test"},
        )
    )
    match_api_calls(graph)

    # Stage 5: Prune unresolved edges before the store is loaded
    # In production, additional pipeline stages resolve most targets.
    # In the minimal synthetic tree, some remain dangling. The store requires
    # referential integrity, so we drop edges whose targets have no matching node.
    valid_node_ids = {n.id for n in graph.nodes()}
    graph._edges = [
        e for e in graph._edges
        if e.source_id in valid_node_ids and e.target_id in valid_node_ids
    ]

    # Stage 6: Load into the store
    db_path = base / "test_pipeline.db"
    adapter = GraphStore(db_path)
    adapter.init_db()
    adapter.bulk_load(graph)

    return adapter, graph


# ---------------------------------------------------------------------------
# Tests: Component nodes from parsed TSX
# ---------------------------------------------------------------------------


def test_pipeline_produces_component_nodes(
    pipeline_result: tuple[GraphStore, KnowledgeGraph],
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
    pipeline_result: tuple[GraphStore, KnowledgeGraph],
) -> None:
    """RENDERS edges connect TestPage -> ChildComponent."""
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
# Tests: API call mapping
# ---------------------------------------------------------------------------


def test_pipeline_api_call_mapping(
    pipeline_result: tuple[GraphStore, KnowledgeGraph],
) -> None:
    """With a manually-added Endpoint, CALLS_ENDPOINT edge connects APICall to Endpoint."""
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
# Tests: loading into the store, and queries
# ---------------------------------------------------------------------------


def test_pipeline_loads_into_the_store(
    pipeline_result: tuple[GraphStore, KnowledgeGraph],
) -> None:
    """After bulk_load into the store, queries return consistent results matching the in-memory graph."""
    adapter, graph = pipeline_result

    # Query all nodes from the store
    stored_nodes = adapter.query("SELECT n.id, n.kind FROM CodeNode n")
    stored_node_ids = {row[0] for row in stored_nodes}

    # Verify in-memory graph nodes are present in the store
    memory_node_ids = {n.id for n in graph.nodes()}
    assert memory_node_ids.issubset(stored_node_ids), (
        f"Missing nodes in the store: {memory_node_ids - stored_node_ids}"
    )

    # Query Component nodes from the store
    stored_components = adapter.query(
        "SELECT n.name FROM CodeNode n WHERE n.kind = :kind",
        {"kind": NodeKind.COMPONENT.value},
    )
    stored_comp_names = {row[0] for row in stored_components}
    assert "TestPage" in stored_comp_names
    assert "ChildComponent" in stored_comp_names

    # Query RENDERS edges from the store
    stored_renders = adapter.query(
        "SELECT a.id, b.id FROM Link r JOIN CodeNode a ON a.num = r.source JOIN CodeNode b ON b.num = r.target WHERE "
        "r.type = :edge_type",
        {"edge_type": EdgeType.RENDERS.value},
    )
    assert len(stored_renders) >= 1, "No RENDERS edges found in the store"

    # Query CALLS_ENDPOINT edges from the store
    stored_ce = adapter.query(
        "SELECT a.id, b.id FROM Link r JOIN CodeNode a ON a.num = r.source JOIN CodeNode b ON b.num = r.target WHERE "
        "r.type = :edge_type",
        {"edge_type": EdgeType.CALLS_ENDPOINT.value},
    )
    assert len(stored_ce) >= 1, "No CALLS_ENDPOINT edges found in the store"
