"""End-to-end integration tests for cross-repo code intelligence graph.

Tests use a synthetic fixture graph (~15 nodes) covering all cross-repo
intelligence scenarios: API surface bidirectional mapping, TS dead code
detection, orphan API calls, and scope filtering. Each test queries KuzuDB directly using the same Cypher
patterns the MCP tools use.
"""

from __future__ import annotations

import asyncio

import pytest
from mcp.server.fastmcp import FastMCP

from code_intel.constants import EdgeType, NodeKind
from code_intel.db import KuzuAdapter
from code_intel.graph import KnowledgeGraph
from code_intel.mcp.scope import build_scope_clause
from code_intel.mcp.tools.api_surface import register_api_surface_tool
from code_intel.models import Edge, Node


def _build_fixture_graph(db_path) -> KuzuAdapter:
    """Build a synthetic cross-repo fixture graph with ~15 nodes.

    Graph covers:
    - 3 FE Component nodes (page, rendered child, dead)
    - 1 FE Hook node (dead)
    - 2 FE APICall nodes (matched and orphan)
    - 1 BE Endpoint node
    - 2 BE Function nodes (a function, endpoint handler)
    - 4 File nodes (FE + BE)
    - Edges: RENDERS, CALLS_ENDPOINT, DEFINES
    """
    graph = KnowledgeGraph()

    # -- FE Component nodes (3) --
    graph.add_node(Node(
        id="frontend/packages/app/src/TestPage.tsx:TestPage:Component",
        name="TestPage",
        kind=NodeKind.COMPONENT,
        file_path="frontend/packages/app/src/TestPage.tsx",
        start_line=10,
    ))
    graph.add_node(Node(
        id="frontend/packages/app/src/TestChild.tsx:TestChild:Component",
        name="TestChild",
        kind=NodeKind.COMPONENT,
        file_path="frontend/packages/app/src/TestChild.tsx",
        start_line=5,
    ))
    graph.add_node(Node(
        id="frontend/packages/app/src/OldWidget.tsx:OldWidget:Component",
        name="OldWidget",
        kind=NodeKind.COMPONENT,
        file_path="frontend/packages/app/src/OldWidget.tsx",
        start_line=1,
        metadata={"dead_status": "dead", "dead_reason": "no callers", "dead_detail": "confirmed"},
    ))

    # -- FE Hook node (1) --
    graph.add_node(Node(
        id="frontend/packages/app/src/hooks/useOld.ts:useOld:Hook",
        name="useOld",
        kind=NodeKind.HOOK,
        file_path="frontend/packages/app/src/hooks/useOld.ts",
        start_line=1,
        metadata={"dead_status": "dead", "dead_reason": "no callers", "dead_detail": "confirmed"},
    ))

    # -- FE APICall nodes (2) --
    graph.add_node(Node(
        id="frontend/packages/app/src/api/modules/test.ts:GET:/v1/test:APICall",
        name="GET /v1/test",
        kind=NodeKind.API_CALL,
        file_path="frontend/packages/app/src/api/modules/test.ts",
        start_line=15,
        metadata={"matched": True, "http_method": "GET", "url_path": "/v1/test"},
    ))
    graph.add_node(Node(
        id="frontend/packages/app/src/api/modules/test.ts:POST:/v1/orphan:APICall",
        name="POST /v1/orphan",
        kind=NodeKind.API_CALL,
        file_path="frontend/packages/app/src/api/modules/test.ts",
        start_line=25,
        metadata={"matched": False, "http_method": "POST", "url_path": "/v1/orphan"},
    ))

    # -- BE Endpoint node (1) --
    graph.add_node(Node(
        id="endpoint:GET:/v1/test",
        name="GET /v1/test",
        kind=NodeKind.ENDPOINT,
        file_path="example/services/test/handler.py",
        start_line=20,
    ))

    # -- BE Function nodes (2) --
    graph.add_node(Node(
        id="example/services/test/handler.py:handle_test:Function",
        name="handle_test",
        kind=NodeKind.FUNCTION,
        file_path="example/services/test/handler.py",
        start_line=30,
    ))
    graph.add_node(Node(
        id="example/services/test/handler.py:get_test:Function",
        name="get_test",
        kind=NodeKind.FUNCTION,
        file_path="example/services/test/handler.py",
        start_line=50,
    ))

    # -- File nodes (4) --
    graph.add_node(Node(
        id="frontend/packages/app/src/TestPage.tsx:::File",
        name="TestPage.tsx",
        kind=NodeKind.FILE,
        file_path="frontend/packages/app/src/TestPage.tsx",
    ))
    graph.add_node(Node(
        id="frontend/packages/app/src/TestChild.tsx:::File",
        name="TestChild.tsx",
        kind=NodeKind.FILE,
        file_path="frontend/packages/app/src/TestChild.tsx",
    ))
    graph.add_node(Node(
        id="example/services/test/handler.py:::File",
        name="handler.py",
        kind=NodeKind.FILE,
        file_path="example/services/test/handler.py",
    ))
    graph.add_node(Node(
        id="frontend/packages/app/src/api/modules/test.ts:::File",
        name="test.ts",
        kind=NodeKind.FILE,
        file_path="frontend/packages/app/src/api/modules/test.ts",
    ))

    # -- Edges --
    # RENDERS: TestPage -> TestChild
    graph.add_edge(Edge(
        source_id="frontend/packages/app/src/TestPage.tsx:TestPage:Component",
        target_id="frontend/packages/app/src/TestChild.tsx:TestChild:Component",
        type=EdgeType.RENDERS,
    ))
    # CALLS_ENDPOINT: GET:/v1/test APICall -> endpoint:GET:/v1/test
    graph.add_edge(Edge(
        source_id="frontend/packages/app/src/api/modules/test.ts:GET:/v1/test:APICall",
        target_id="endpoint:GET:/v1/test",
        type=EdgeType.CALLS_ENDPOINT,
        confidence=0.95,
    ))
    # DEFINES: File -> symbols
    graph.add_edge(Edge(
        source_id="frontend/packages/app/src/TestPage.tsx:::File",
        target_id="frontend/packages/app/src/TestPage.tsx:TestPage:Component",
        type=EdgeType.DEFINES,
    ))
    graph.add_edge(Edge(
        source_id="frontend/packages/app/src/TestChild.tsx:::File",
        target_id="frontend/packages/app/src/TestChild.tsx:TestChild:Component",
        type=EdgeType.DEFINES,
    ))
    graph.add_edge(Edge(
        source_id="example/services/test/handler.py:::File",
        target_id="example/services/test/handler.py:handle_test:Function",
        type=EdgeType.DEFINES,
    ))
    graph.add_edge(Edge(
        source_id="example/services/test/handler.py:::File",
        target_id="example/services/test/handler.py:get_test:Function",
        type=EdgeType.DEFINES,
    ))
    graph.add_edge(Edge(
        source_id="frontend/packages/app/src/api/modules/test.ts:::File",
        target_id="frontend/packages/app/src/api/modules/test.ts:GET:/v1/test:APICall",
        type=EdgeType.DEFINES,
    ))
    graph.add_edge(Edge(
        source_id="frontend/packages/app/src/api/modules/test.ts:::File",
        target_id="frontend/packages/app/src/api/modules/test.ts:POST:/v1/orphan:APICall",
        type=EdgeType.DEFINES,
    ))

    adapter = KuzuAdapter(db_path)
    adapter.init_db()
    adapter.bulk_load(graph)
    return adapter


@pytest.fixture(scope="module")
def adapter(tmp_path_factory):
    """Module-scoped KuzuDB adapter loaded with the cross-repo fixture graph."""
    db_path = tmp_path_factory.mktemp("e2e") / "db"
    return _build_fixture_graph(db_path)


class TestIntegrationE2E:
    """End-to-end integration tests for cross-repo code intelligence features."""

    def test_api_surface_bidirectional(self, adapter: KuzuAdapter):
        """Query CALLS_ENDPOINT edges FE->BE and reverse BE->FE.

        Both directions return correct results.
        """
        # Forward: FE APICall -> BE Endpoint
        forward_rows = adapter.query(
            "MATCH (api:CodeNode)-[r:CodeRelation]->(ep:CodeNode) "
            "WHERE r.type = $etype AND ep.kind = $ep_kind "
            "RETURN api.name, ep.name, r.confidence",
            {"etype": EdgeType.CALLS_ENDPOINT.value, "ep_kind": NodeKind.ENDPOINT.value},
        )
        assert len(forward_rows) == 1
        assert forward_rows[0][0] == "GET /v1/test"  # FE APICall
        assert forward_rows[0][1] == "GET /v1/test"  # BE Endpoint
        assert forward_rows[0][2] == 0.95

        # Reverse: Given BE endpoint, find FE callers
        reverse_rows = adapter.query(
            "MATCH (api:CodeNode)-[r:CodeRelation]->(ep:CodeNode) "
            "WHERE ep.id = $ep_id AND r.type = $etype "
            "RETURN api.id, api.name, api.kind",
            {"ep_id": "endpoint:GET:/v1/test", "etype": EdgeType.CALLS_ENDPOINT.value},
        )
        assert len(reverse_rows) == 1
        assert reverse_rows[0][1] == "GET /v1/test"
        assert reverse_rows[0][2] == NodeKind.API_CALL.value

    def test_api_surface_finds_the_endpoint_without_a_scope(self, adapter: KuzuAdapter):
        """The tool's default scope was "cross", which no endpoint has, so it always answered that there is none."""
        mcp = FastMCP("test")
        register_api_surface_tool(mcp, adapter, "")
        for question in ({"path": "/v1/test"}, {"module": "test"}):
            result = asyncio.run(mcp.call_tool("api_surface", question))
            assert "### Matched endpoints (1)" in str(result), question
            assert "(no FE callers)" not in str(result), question

    def test_ts_dead_code(self, adapter: KuzuAdapter):
        """Query nodes with dead_status='dead' where kind is Component or Hook.

        Finds the unreachable OldWidget component and unused useOld hook.
        """
        dead_rows = adapter.query(
            "MATCH (n:CodeNode) "
            "WHERE n.metadata CONTAINS '\"dead_status\"' "
            "AND (n.kind = $comp_kind OR n.kind = $hook_kind) "
            "AND n.metadata CONTAINS '\"dead\"' "
            "RETURN n.id, n.name, n.kind",
            {"comp_kind": NodeKind.COMPONENT.value, "hook_kind": NodeKind.HOOK.value},
        )
        assert len(dead_rows) == 2

        dead_names = {row[1] for row in dead_rows}
        assert dead_names == {"OldWidget", "useOld"}

        dead_kinds = {row[2] for row in dead_rows}
        assert NodeKind.COMPONENT.value in dead_kinds
        assert NodeKind.HOOK.value in dead_kinds

    def test_orphan_api_call(self, adapter: KuzuAdapter):
        """Query APICall node with matched=false metadata.

        Confirms unmatched FE call exists and has no CALLS_ENDPOINT edge.
        """
        # Find the orphan API call by metadata
        orphan_rows = adapter.query(
            "MATCH (api:CodeNode) WHERE api.kind = $kind "
            "AND api.metadata CONTAINS '\"matched\": false' "
            "RETURN api.id, api.name, api.metadata",
            {"kind": NodeKind.API_CALL.value},
        )
        assert len(orphan_rows) == 1
        assert orphan_rows[0][1] == "POST /v1/orphan"

        orphan_id = orphan_rows[0][0]

        # Verify no CALLS_ENDPOINT edges from the orphan
        edge_rows = adapter.query(
            "MATCH (api:CodeNode)-[r:CodeRelation]->(ep:CodeNode) "
            "WHERE api.id = $api_id AND r.type = $etype "
            "RETURN ep.id",
            {"api_id": orphan_id, "etype": EdgeType.CALLS_ENDPOINT.value},
        )
        assert len(edge_rows) == 0

    def test_scope_filtering(self, adapter: KuzuAdapter):
        """Scope filtering: fe returns only frontend/ nodes, be returns only non-frontend nodes.

        Uses build_scope_clause from code_intel.mcp.scope, same as production code.
        """
        # scope=fe -> only nodes with repo="fe" (frontend/ nodes)
        fe_clause, fe_params = build_scope_clause("n", "fe")
        fe_rows = adapter.query(
            f"MATCH (n:CodeNode) WHERE n.kind <> 'File'{fe_clause} RETURN n.id, n.repo",
            fe_params,
        )
        assert len(fe_rows) > 0
        for row in fe_rows:
            assert row[1] == "fe", f"FE scope returned non-fe repo: {row[0]} (repo={row[1]})"
        # All frontend/ prefixed non-File nodes should appear in FE scope
        fe_ids = {row[0] for row in fe_rows}
        assert any(nid.startswith("frontend/") for nid in fe_ids), "No frontend/ nodes in FE scope"

        # scope=be -> only nodes with repo="be"
        be_clause, be_params = build_scope_clause("n", "be")
        be_rows = adapter.query(
            f"MATCH (n:CodeNode) WHERE n.kind <> 'File'{be_clause} RETURN n.id, n.repo",
            be_params,
        )
        assert len(be_rows) > 0
        for row in be_rows:
            assert row[1] == "be", f"BE scope returned non-be repo: {row[0]} (repo={row[1]})"
            assert not row[0].startswith("frontend/"), f"BE scope returned frontend node: {row[0]}"

        # scope=null -> returns both FE and BE nodes
        null_clause, null_params = build_scope_clause("n", None)
        all_rows = adapter.query(
            f"MATCH (n:CodeNode) WHERE n.kind <> 'File'{null_clause} RETURN n.id, n.repo",
            null_params,
        )
        repos_found = {row[1] for row in all_rows}
        assert "fe" in repos_found, "No FE nodes in unscoped query"
        assert "be" in repos_found, "No BE nodes in unscoped query"
