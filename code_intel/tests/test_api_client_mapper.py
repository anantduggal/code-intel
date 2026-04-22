"""Tests for API client mapper (Phase 40 - APIM-01, APIM-02, APIM-03).

Tests cover:
- request.get/post/put/delete/patch detection with static and template literal URLs
- fetchEventSource detection with variable URL and concatenation URL
- URL normalization: query stripping, leading slash, template param replacement
- Target classification: internal, s3, external
- Per-call-site node creation (no dedup)
- Skip of non-request calls (fetch, axios)
- Endpoint matching: _build_endpoint_index, CALLS_ENDPOINT edges, orphan nodes
- Bidirectional queries: BE endpoint -> FE callers, FE module -> BE handlers
- E2E integration: map_api_clients with mock frontend_root + pre-populated Endpoint nodes
"""

from __future__ import annotations

import textwrap
from pathlib import Path

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline.api_client_mapper import (
    _build_endpoint_index,
    _classify_target,
    _extract_api_calls,
    _normalize_path,
    map_api_clients,
)

# ---------------------------------------------------------------------------
# Sample TS sources
# ---------------------------------------------------------------------------

# Module with static URL request calls
SAMPLE_REQUEST_CALLS = textwrap.dedent("""\
    import request from '../request';

    export function getInvoiceList() {
        return request.get<InvoiceListResponse>('/v1/invoice/list', { params: {} });
    }

    export function generateInvoice(body: any) {
        return request.post('/v1/invoice.generate', body);
    }

    export function updateProject(id: string, data: any) {
        return request.put('/v1/project/update', data);
    }

    export function deleteInvoice(id: string) {
        return request.delete('/v1/invoice/delete', { data: { id } });
    }

    export function patchSettings(data: any) {
        return request.patch('/v1/settings', data);
    }
""")

# Module with template literal URLs
SAMPLE_TEMPLATE_URLS = textwrap.dedent("""\
    import request from '../request';

    export function getProject(id: string) {
        return request.get(`/v1/project/${id}`);
    }

    export function updateMessage(sid: string, mid: string) {
        return request.put(`/v1/sessions/${sid}/messages/${mid}`, {});
    }

    export function updateWidgetStyle(action: string) {
        return request.post(`/v1/widget_style.${action}`);
    }
""")

# Module with fetchEventSource calls
SAMPLE_FETCH_EVENT_SOURCE = textwrap.dedent("""\
    import { fetchEventSource } from '@microsoft/fetch-event-source';

    export function chatStream(body: any) {
        const url = `${GlobalConfig.API_PREFIX}/v1/support/agent/chat`;
        fetchEventSource(url, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
        });
    }

    export function sendStream(body: any) {
        fetchEventSource(GlobalConfig.API_PREFIX + '/v1/assistant/messages/stream', {
            method: 'POST',
            body: JSON.stringify(body),
        });
    }
""")

# Module with various URL edge cases
SAMPLE_EDGE_CASES = textwrap.dedent("""\
    import request from '../request';

    export function listWithQuery() {
        return request.get('/v1/invoice/list?page=1&size=10');
    }

    export function noLeadingSlash() {
        return request.get('v1/widget_style.create');
    }
""")

# Module with non-request calls (should be skipped)
SAMPLE_NON_REQUEST = textwrap.dedent("""\
    import axios from 'axios';

    export function rawFetch() {
        return fetch('/v1/something');
    }

    export function axiosGet() {
        return axios.get('/v1/other');
    }
""")

# Module with S3 and external URLs
SAMPLE_EXTERNAL_URLS = textwrap.dedent("""\
    import request from '../request';

    export function uploadToS3(url: string, data: any) {
        return request.put('https://my-bucket.s3.amazonaws.com/uploads/file.mp4', data);
    }

    export function callExternal(origin: string) {
        return request.post(`${targetOrigin}/api/callback`, {});
    }
""")

# Module with duplicate call sites (same URL, different functions)
SAMPLE_DUPLICATE_CALLS = textwrap.dedent("""\
    import request from '../request';

    export function listInvoicesA() {
        return request.get('/v1/same');
    }

    export function listInvoicesB() {
        return request.get('/v1/same');
    }
""")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _write_api_module(tmp_path: Path, filename: str, source: str) -> Path:
    """Write a TS source file to the api/modules/ directory under tmp_path."""
    modules_dir = tmp_path / "packages" / "app" / "src" / "api" / "modules"
    modules_dir.mkdir(parents=True, exist_ok=True)
    filepath = modules_dir / filename
    filepath.write_text(source)
    return filepath


def _write_api_toplevel(tmp_path: Path, filename: str, source: str) -> Path:
    """Write a TS source file to the api/ directory (top-level, not modules/)."""
    api_dir = tmp_path / "packages" / "app" / "src" / "api"
    api_dir.mkdir(parents=True, exist_ok=True)
    filepath = api_dir / filename
    filepath.write_text(source)
    return filepath


# ---------------------------------------------------------------------------
# Tests: request.get detection
# ---------------------------------------------------------------------------


def test_detect_request_get(tmp_path: Path) -> None:
    """request.get<T>('/v1/invoice/list', params) -> APICall with GET, /v1/invoice/list, internal, static."""
    _write_api_module(tmp_path, "invoice.ts", SAMPLE_REQUEST_CALLS)
    calls = _extract_api_calls(tmp_path)

    get_calls = [c for c in calls if c["method"] == "GET"]
    assert len(get_calls) >= 1
    call = get_calls[0]
    assert call["url_path"] == "/v1/invoice/list"
    assert call["target"] == "internal"
    assert call["url_type"] == "static"


# ---------------------------------------------------------------------------
# Tests: request.post detection
# ---------------------------------------------------------------------------


def test_detect_request_post(tmp_path: Path) -> None:
    """request.post('/v1/invoice.generate', body) -> POST, /v1/invoice.generate."""
    _write_api_module(tmp_path, "invoice.ts", SAMPLE_REQUEST_CALLS)
    calls = _extract_api_calls(tmp_path)

    post_calls = [c for c in calls if c["method"] == "POST"]
    assert len(post_calls) >= 1
    call = post_calls[0]
    assert call["url_path"] == "/v1/invoice.generate"
    assert call["method"] == "POST"


# ---------------------------------------------------------------------------
# Tests: request.put/delete/patch detection
# ---------------------------------------------------------------------------


def test_detect_request_put_delete_patch(tmp_path: Path) -> None:
    """request.put, request.delete, request.patch each produce correct APICall."""
    _write_api_module(tmp_path, "invoice.ts", SAMPLE_REQUEST_CALLS)
    calls = _extract_api_calls(tmp_path)

    methods = {c["method"] for c in calls}
    assert "PUT" in methods
    assert "DELETE" in methods
    assert "PATCH" in methods

    put_calls = [c for c in calls if c["method"] == "PUT"]
    assert put_calls[0]["url_path"] == "/v1/project/update"

    delete_calls = [c for c in calls if c["method"] == "DELETE"]
    assert delete_calls[0]["url_path"] == "/v1/invoice/delete"

    patch_calls = [c for c in calls if c["method"] == "PATCH"]
    assert patch_calls[0]["url_path"] == "/v1/settings"


# ---------------------------------------------------------------------------
# Tests: template literal URL detection
# ---------------------------------------------------------------------------


def test_detect_template_literal(tmp_path: Path) -> None:
    """request.get(`/v1/project/${id}`) -> /v1/project/:param, url_type=template."""
    _write_api_module(tmp_path, "project.ts", SAMPLE_TEMPLATE_URLS)
    calls = _extract_api_calls(tmp_path)

    get_calls = [c for c in calls if c["method"] == "GET"]
    assert len(get_calls) >= 1
    call = get_calls[0]
    assert call["url_path"] == "/v1/project/:param"
    assert call["url_type"] == "template"


def test_detect_multiple_params(tmp_path: Path) -> None:
    """request.put(`/v1/sessions/${sid}/messages/${mid}`) -> /v1/sessions/:param/messages/:param."""
    _write_api_module(tmp_path, "project.ts", SAMPLE_TEMPLATE_URLS)
    calls = _extract_api_calls(tmp_path)

    put_calls = [c for c in calls if c["method"] == "PUT"]
    assert len(put_calls) >= 1
    call = put_calls[0]
    assert call["url_path"] == "/v1/sessions/:param/messages/:param"


# ---------------------------------------------------------------------------
# Tests: fetchEventSource detection
# ---------------------------------------------------------------------------


def test_detect_fetch_event_source(tmp_path: Path) -> None:
    """fetchEventSource with variable URL using GlobalConfig.API_PREFIX -> /v1/support/agent/chat."""
    _write_api_module(tmp_path, "oracle.ts", SAMPLE_FETCH_EVENT_SOURCE)
    calls = _extract_api_calls(tmp_path)

    chat_calls = [c for c in calls if "/v1/support/agent/chat" in c.get("url_path", "")]
    assert len(chat_calls) == 1
    call = chat_calls[0]
    assert call["url_path"] == "/v1/support/agent/chat"
    assert call["target"] == "internal"


def test_detect_fetch_event_source_concat(tmp_path: Path) -> None:
    """fetchEventSource with concatenated URL: GlobalConfig.API_PREFIX + '/v1/assistant/messages/stream'."""
    _write_api_module(tmp_path, "oracle.ts", SAMPLE_FETCH_EVENT_SOURCE)
    calls = _extract_api_calls(tmp_path)

    stream_calls = [c for c in calls if "/v1/assistant/messages/stream" in c.get("url_path", "")]
    assert len(stream_calls) == 1
    call = stream_calls[0]
    assert call["url_path"] == "/v1/assistant/messages/stream"


# ---------------------------------------------------------------------------
# Tests: URL normalization
# ---------------------------------------------------------------------------


def test_url_normalization_query_strip() -> None:
    """/v1/invoice/list?page=1 -> /v1/invoice/list."""
    assert _normalize_path("/v1/invoice/list?page=1&size=10") == "/v1/invoice/list"


def test_url_normalization_leading_slash() -> None:
    """v1/widget_style.:param -> /v1/widget_style.:param."""
    assert _normalize_path("v1/widget_style.:param") == "/v1/widget_style.:param"


def test_url_normalization_action_pattern(tmp_path: Path) -> None:
    """request.post(`/v1/widget_style.${action}`) -> /v1/widget_style.:param."""
    _write_api_module(tmp_path, "widget.ts", SAMPLE_TEMPLATE_URLS)
    calls = _extract_api_calls(tmp_path)

    post_calls = [c for c in calls if c["method"] == "POST"]
    widget_calls = [c for c in post_calls if "widget_style" in c.get("url_path", "")]
    assert len(widget_calls) == 1
    assert widget_calls[0]["url_path"] == "/v1/widget_style.:param"


def test_url_normalization_be_param() -> None:
    """{param_name} -> :param in BE-style paths."""
    assert _normalize_path("/v1/sessions/{session_id}/messages/{msg_id}") == "/v1/sessions/:param/messages/:param"


# ---------------------------------------------------------------------------
# Tests: target classification
# ---------------------------------------------------------------------------


def test_target_classification_internal() -> None:
    """URL starting with /v1/ or /v2/ -> target=internal."""
    assert _classify_target("/v1/invoice/list") == "internal"
    assert _classify_target("/v2/widget/create") == "internal"


def test_target_classification_s3() -> None:
    """URL containing amazonaws -> target=s3."""
    assert _classify_target("https://my-bucket.s3.amazonaws.com/uploads/file.mp4") == "s3"


def test_target_classification_external() -> None:
    """URL with non-/v1/ prefix or containing external markers -> target=external."""
    assert _classify_target(":param/api/callback") == "external"
    assert _classify_target("https://third-party.com/api") == "external"
    assert _classify_target("/api/other") == "external"


# ---------------------------------------------------------------------------
# Tests: skip non-request calls
# ---------------------------------------------------------------------------


def test_skip_non_request_calls(tmp_path: Path) -> None:
    """fetch(...) and axios.get(...) produce no APICall nodes."""
    _write_api_module(tmp_path, "misc.ts", SAMPLE_NON_REQUEST)
    calls = _extract_api_calls(tmp_path)
    assert len(calls) == 0


# ---------------------------------------------------------------------------
# Tests: per-call-site uniqueness
# ---------------------------------------------------------------------------


def test_one_node_per_call_site(tmp_path: Path) -> None:
    """Two request.get('/v1/same') in different functions -> two distinct APICall dicts."""
    _write_api_module(tmp_path, "dup.ts", SAMPLE_DUPLICATE_CALLS)
    calls = _extract_api_calls(tmp_path)

    same_calls = [c for c in calls if c["url_path"] == "/v1/same"]
    assert len(same_calls) == 2
    # They should have different source lines
    lines = {c["source_line"] for c in same_calls}
    assert len(lines) == 2


# ---------------------------------------------------------------------------
# Tests: external URL detection via file scan
# ---------------------------------------------------------------------------


def test_detect_s3_url(tmp_path: Path) -> None:
    """S3 URL produces APICall with target=s3."""
    _write_api_module(tmp_path, "upload.ts", SAMPLE_EXTERNAL_URLS)
    calls = _extract_api_calls(tmp_path)

    s3_calls = [c for c in calls if c["target"] == "s3"]
    assert len(s3_calls) == 1
    assert "amazonaws" in s3_calls[0]["url_path"]


def test_detect_external_url(tmp_path: Path) -> None:
    """External URL with ${targetOrigin} produces APICall with target=external."""
    _write_api_module(tmp_path, "upload.ts", SAMPLE_EXTERNAL_URLS)
    calls = _extract_api_calls(tmp_path)

    ext_calls = [c for c in calls if c["target"] == "external"]
    assert len(ext_calls) == 1


# ---------------------------------------------------------------------------
# Tests: edge case - query params stripped in extraction
# ---------------------------------------------------------------------------


def test_query_params_stripped_in_extraction(tmp_path: Path) -> None:
    """Request with query params in URL: query stripped, path preserved."""
    _write_api_module(tmp_path, "edge.ts", SAMPLE_EDGE_CASES)
    calls = _extract_api_calls(tmp_path)

    list_calls = [c for c in calls if c["url_path"] == "/v1/invoice/list"]
    assert len(list_calls) >= 1


def test_no_leading_slash_fixed_in_extraction(tmp_path: Path) -> None:
    """Request without leading slash gets normalized."""
    _write_api_module(tmp_path, "edge.ts", SAMPLE_EDGE_CASES)
    calls = _extract_api_calls(tmp_path)

    widget_calls = [c for c in calls if "widget_style" in c.get("url_path", "")]
    assert len(widget_calls) >= 1
    assert widget_calls[0]["url_path"].startswith("/")


# ---------------------------------------------------------------------------
# Tests: endpoint matching -- _build_endpoint_index (APIM-02)
# ---------------------------------------------------------------------------


def _make_endpoint_node(node_id: str, method: str, route_path: str) -> Node:
    """Create an Endpoint node matching the format from pipeline/entry_points.py."""
    return Node(
        id=node_id,
        name=f"{method} {route_path}",
        kind=NodeKind.ENDPOINT,
        file_path="example/some_handler.py",
        metadata={"http_method": method, "route_path": route_path},
    )


def test_build_endpoint_index() -> None:
    """Graph with Endpoint nodes -> index maps METHOD:normalized_path to node IDs."""
    graph = KnowledgeGraph()
    graph.add_node(_make_endpoint_node("endpoint:GET:/v1/invoice/list", "GET", "/v1/invoice/list"))
    graph.add_node(
        _make_endpoint_node("endpoint:POST:/v1/project/{project_id}", "POST", "/v1/project/{project_id}")
    )

    index = _build_endpoint_index(graph)

    # Static path
    assert "GET:/v1/invoice/list" in index
    assert "endpoint:GET:/v1/invoice/list" in index["GET:/v1/invoice/list"]

    # Parameterized path: {project_id} -> :param
    assert "POST:/v1/project/:param" in index
    assert "endpoint:POST:/v1/project/{project_id}" in index["POST:/v1/project/:param"]


# ---------------------------------------------------------------------------
# Tests: CALLS_ENDPOINT edge creation (APIM-02)
# ---------------------------------------------------------------------------


def test_calls_endpoint_edge_static(tmp_path: Path) -> None:
    """APICall GET /v1/invoice/list + Endpoint GET /v1/invoice/list -> CALLS_ENDPOINT edge, matched=true."""
    graph = KnowledgeGraph()
    graph.add_node(_make_endpoint_node("endpoint:GET:/v1/invoice/list", "GET", "/v1/invoice/list"))

    _write_api_module(tmp_path, "invoice.ts", SAMPLE_REQUEST_CALLS)
    graph = map_api_clients(graph, tmp_path)

    # Find the APICall node for GET /v1/invoice/list
    api_nodes = [n for n in graph.nodes() if n.kind == NodeKind.API_CALL and "invoice/list" in n.id]
    assert len(api_nodes) >= 1
    api_node = api_nodes[0]
    assert api_node.metadata is not None
    assert api_node.metadata["matched"] is True

    # Check CALLS_ENDPOINT edge exists
    edges = [
        e
        for e in graph.edges()
        if e.type == EdgeType.CALLS_ENDPOINT and e.source_id == api_node.id
    ]
    assert len(edges) == 1
    assert edges[0].target_id == "endpoint:GET:/v1/invoice/list"
    assert edges[0].confidence == 0.95  # static URL


def test_calls_endpoint_edge_parameterized(tmp_path: Path) -> None:
    """APICall GET /v1/project/:param + Endpoint GET /v1/project/:param -> CALLS_ENDPOINT edge."""
    graph = KnowledgeGraph()
    graph.add_node(
        _make_endpoint_node("endpoint:GET:/v1/project/{project_id}", "GET", "/v1/project/{project_id}")
    )

    _write_api_module(tmp_path, "project.ts", SAMPLE_TEMPLATE_URLS)
    graph = map_api_clients(graph, tmp_path)

    # Find the APICall node for GET /v1/project/:param
    api_nodes = [n for n in graph.nodes() if n.kind == NodeKind.API_CALL and "project/:param" in n.id]
    assert len(api_nodes) >= 1
    api_node = api_nodes[0]
    assert api_node.metadata is not None
    assert api_node.metadata["matched"] is True

    # Check CALLS_ENDPOINT edge
    edges = [
        e
        for e in graph.edges()
        if e.type == EdgeType.CALLS_ENDPOINT and e.source_id == api_node.id
    ]
    assert len(edges) == 1
    assert edges[0].confidence == 0.85  # template URL


def test_unmatched_orphan(tmp_path: Path) -> None:
    """APICall for /v1/nonexistent with no matching Endpoint -> matched=false, no CALLS_ENDPOINT edge."""
    graph = KnowledgeGraph()
    # Add an Endpoint that does NOT match any call in SAMPLE_REQUEST_CALLS
    graph.add_node(_make_endpoint_node("endpoint:GET:/v1/totally/different", "GET", "/v1/totally/different"))

    _write_api_module(tmp_path, "invoice.ts", SAMPLE_REQUEST_CALLS)
    graph = map_api_clients(graph, tmp_path)

    # All internal APICall nodes should be orphans (matched=false)
    api_nodes = [n for n in graph.nodes() if n.kind == NodeKind.API_CALL and n.metadata and n.metadata.get("target") == "internal"]
    assert len(api_nodes) >= 1
    for node in api_nodes:
        assert node.metadata is not None
        assert node.metadata.get("matched") is False

    # No CALLS_ENDPOINT edges should exist for any of these
    ce_edges = [e for e in graph.edges() if e.type == EdgeType.CALLS_ENDPOINT]
    assert len(ce_edges) == 0


def test_external_no_edge(tmp_path: Path) -> None:
    """APICall with target=s3 or target=external -> node created, no CALLS_ENDPOINT edge."""
    graph = KnowledgeGraph()
    # Add an Endpoint that could theoretically match (but shouldn't for external URLs)
    graph.add_node(_make_endpoint_node("endpoint:PUT:/uploads/file.mp4", "PUT", "/uploads/file.mp4"))

    _write_api_module(tmp_path, "upload.ts", SAMPLE_EXTERNAL_URLS)
    graph = map_api_clients(graph, tmp_path)

    # External and S3 nodes should exist
    api_nodes = [n for n in graph.nodes() if n.kind == NodeKind.API_CALL]
    assert len(api_nodes) >= 1

    # Check external/s3 nodes don't have matched field set and have no CALLS_ENDPOINT edges
    for node in api_nodes:
        assert node.metadata is not None
        target = node.metadata.get("target", "")
        assert target in ("s3", "external")
        # External calls should not have "matched" set at all
        assert "matched" not in node.metadata

    # No CALLS_ENDPOINT edges
    ce_edges = [e for e in graph.edges() if e.type == EdgeType.CALLS_ENDPOINT]
    assert len(ce_edges) == 0


# ---------------------------------------------------------------------------
# Tests: e2e integration (APIM-02)
# ---------------------------------------------------------------------------


def test_e2e_integration(tmp_path: Path) -> None:
    """map_api_clients with mock frontend_root + pre-populated BE Endpoints -> correct nodes + edges."""
    graph = KnowledgeGraph()

    # Pre-populate BE Endpoint nodes
    graph.add_node(_make_endpoint_node("endpoint:GET:/v1/invoice/list", "GET", "/v1/invoice/list"))
    graph.add_node(
        _make_endpoint_node("endpoint:POST:/v1/invoice.generate", "POST", "/v1/invoice.generate")
    )
    graph.add_node(
        _make_endpoint_node("endpoint:DELETE:/v1/session/{session_id}", "DELETE", "/v1/session/{session_id}")
    )

    # Write FE modules with mixed calls: matching + unmatched + external
    _write_api_module(tmp_path, "invoice.ts", SAMPLE_REQUEST_CALLS)
    _write_api_module(tmp_path, "upload.ts", SAMPLE_EXTERNAL_URLS)

    graph = map_api_clients(graph, tmp_path)

    # Count node types
    api_nodes = [n for n in graph.nodes() if n.kind == NodeKind.API_CALL]
    endpoint_nodes = [n for n in graph.nodes() if n.kind == NodeKind.ENDPOINT]
    assert len(endpoint_nodes) == 3
    assert len(api_nodes) >= 5  # 5 from SAMPLE_REQUEST_CALLS + 2 from SAMPLE_EXTERNAL_URLS

    # Check matched internal calls
    matched = [n for n in api_nodes if n.metadata and n.metadata.get("matched") is True]
    assert len(matched) >= 2  # GET /v1/invoice/list and POST /v1/invoice.generate

    # Check unmatched internal calls (orphans)
    unmatched = [n for n in api_nodes if n.metadata and n.metadata.get("matched") is False]
    assert len(unmatched) >= 1  # PUT /v1/project/update, DELETE /v1/invoice/delete, PATCH /v1/settings

    # Check external/s3 calls (no matched field)
    externals = [n for n in api_nodes if n.metadata and n.metadata.get("target") in ("s3", "external")]
    assert len(externals) >= 1

    # CALLS_ENDPOINT edges count matches matched internal count
    ce_edges = [e for e in graph.edges() if e.type == EdgeType.CALLS_ENDPOINT]
    assert len(ce_edges) == len(matched)


# ---------------------------------------------------------------------------
# Tests: bidirectional traversal (APIM-03)
# ---------------------------------------------------------------------------


def test_bidirectional_be_to_fe(tmp_path: Path) -> None:
    """Given endpoint ID, following CALLS_ENDPOINT edges backward finds all FE callers."""
    graph = KnowledgeGraph()
    graph.add_node(_make_endpoint_node("endpoint:GET:/v1/invoice/list", "GET", "/v1/invoice/list"))

    # Two different FE modules both calling GET /v1/invoice/list
    _write_api_module(tmp_path, "invoice.ts", SAMPLE_REQUEST_CALLS)
    _write_api_module(tmp_path, "dup.ts", textwrap.dedent("""\
        import request from '../request';

        export function fetchList() {
            return request.get('/v1/invoice/list');
        }
    """))

    graph = map_api_clients(graph, tmp_path)

    # Query: given endpoint, find all FE callers
    target_id = "endpoint:GET:/v1/invoice/list"
    caller_edges = [
        e for e in graph.edges()
        if e.type == EdgeType.CALLS_ENDPOINT and e.target_id == target_id
    ]
    assert len(caller_edges) >= 2  # One from invoice.ts, one from dup.ts

    # Each caller edge points from an APICall node
    for edge in caller_edges:
        caller_node = graph.get_node(edge.source_id)
        assert caller_node is not None
        assert caller_node.kind == NodeKind.API_CALL


def test_bidirectional_fe_to_be(tmp_path: Path) -> None:
    """Given FE file_path, find all BE Endpoint targets via CALLS_ENDPOINT edges."""
    graph = KnowledgeGraph()
    graph.add_node(_make_endpoint_node("endpoint:GET:/v1/invoice/list", "GET", "/v1/invoice/list"))
    graph.add_node(
        _make_endpoint_node("endpoint:POST:/v1/invoice.generate", "POST", "/v1/invoice.generate")
    )

    _write_api_module(tmp_path, "invoice.ts", SAMPLE_REQUEST_CALLS)
    graph = map_api_clients(graph, tmp_path)

    # FE->BE query: find all APICall nodes from a specific file, follow their CALLS_ENDPOINT edges
    fe_file = "frontend/packages/app/src/api/modules/invoice.ts"
    fe_api_nodes = [
        n for n in graph.nodes()
        if n.kind == NodeKind.API_CALL and n.file_path == fe_file
    ]
    assert len(fe_api_nodes) >= 2  # GET /v1/invoice/list and POST /v1/invoice.generate match

    # Follow CALLS_ENDPOINT edges from these nodes
    be_targets: set[str] = set()
    for node in fe_api_nodes:
        edges = [
            e for e in graph.edges()
            if e.type == EdgeType.CALLS_ENDPOINT and e.source_id == node.id
        ]
        for edge in edges:
            be_targets.add(edge.target_id)

    assert "endpoint:GET:/v1/invoice/list" in be_targets
    assert "endpoint:POST:/v1/invoice.generate" in be_targets
