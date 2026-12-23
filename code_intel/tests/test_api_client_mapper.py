"""Tests for API client mapper (Phase 40 - APIM-01, APIM-02, APIM-03).

Tests cover:
- request.get/post/put/delete/patch detection with static and template literal URLs
- fetchEventSource detection with variable URL and concatenation URL
- URL normalization: query stripping, leading slash, template param replacement
- Addresses: another host, a beginning that is computed
- Per-call-site node creation (no dedup)
- Skip of non-request calls (fetch, axios)
- Endpoint matching: which routes an address reaches and how surely, CALLS_ENDPOINT edges, orphan nodes
- Bidirectional queries: BE endpoint -> FE callers, FE module -> BE handlers
- E2E integration: map_api_clients with mock frontend_root + pre-populated Endpoint nodes
"""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.mcp.tools.impact import DEPENDENT_EDGE_WEIGHTS
from code_intel.models import Node
from pipeline.api_client_mapper import (
    _Address,
    _extract_api_calls,
    map_api_clients,
)
from pipeline.frameworks.route_match import ANY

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
    assert call["address"].path == "/v1/invoice/list"
    assert call["address"] == _Address("/v1/invoice/list")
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
    assert call["address"].path == "/v1/invoice.generate"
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
    assert put_calls[0]["address"].path == "/v1/project/update"

    delete_calls = [c for c in calls if c["method"] == "DELETE"]
    assert delete_calls[0]["address"].path == "/v1/invoice/delete"

    patch_calls = [c for c in calls if c["method"] == "PATCH"]
    assert patch_calls[0]["address"].path == "/v1/settings"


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
    assert call["address"].path == "/v1/project/:param"
    assert call["url_type"] == "template"


def test_detect_multiple_params(tmp_path: Path) -> None:
    """request.put(`/v1/sessions/${sid}/messages/${mid}`) -> /v1/sessions/:param/messages/:param."""
    _write_api_module(tmp_path, "project.ts", SAMPLE_TEMPLATE_URLS)
    calls = _extract_api_calls(tmp_path)

    put_calls = [c for c in calls if c["method"] == "PUT"]
    assert len(put_calls) >= 1
    call = put_calls[0]
    assert call["address"].path == "/v1/sessions/:param/messages/:param"


# ---------------------------------------------------------------------------
# Tests: fetchEventSource detection
# ---------------------------------------------------------------------------


def test_detect_fetch_event_source(tmp_path: Path) -> None:
    """fetchEventSource with variable URL using GlobalConfig.API_PREFIX -> /v1/support/agent/chat."""
    _write_api_module(tmp_path, "oracle.ts", SAMPLE_FETCH_EVENT_SOURCE)
    calls = _extract_api_calls(tmp_path)

    chat_calls = [c for c in calls if "/v1/support/agent/chat" in c["address"].path]
    assert len(chat_calls) == 1
    call = chat_calls[0]
    assert call["address"].path == "/v1/support/agent/chat"
    assert call["address"].open_start  # the base address is not read


def test_detect_fetch_event_source_concat(tmp_path: Path) -> None:
    """fetchEventSource with concatenated URL: GlobalConfig.API_PREFIX + '/v1/assistant/messages/stream'."""
    _write_api_module(tmp_path, "oracle.ts", SAMPLE_FETCH_EVENT_SOURCE)
    calls = _extract_api_calls(tmp_path)

    stream_calls = [c for c in calls if "/v1/assistant/messages/stream" in c["address"].path]
    assert len(stream_calls) == 1
    call = stream_calls[0]
    assert call["address"].path == "/v1/assistant/messages/stream"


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

    same_calls = [c for c in calls if c["address"].path == "/v1/same"]
    assert len(same_calls) == 2
    # They should have different source lines
    lines = {c["source_line"] for c in same_calls}
    assert len(lines) == 2


# ---------------------------------------------------------------------------
# Tests: external URL detection via file scan
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("order", [1, -1])
def test_two_calls_on_one_line_that_differ_in_the_host_only(tmp_path: Path, order: int) -> None:
    calls = ["request.get('/items')", "request.get('https://other.example/items')"][::order]
    _write_api_module(tmp_path, "both.ts", f"export const both = () => Promise.all([{', '.join(calls)}])\n")
    graph = KnowledgeGraph()
    graph.add_node(_make_endpoint_node("endpoint:GET:/items", "GET", "/items"))
    map_api_clients(graph, tmp_path)
    assert {n.name for n in graph.iter_nodes() if n.kind == NodeKind.API_CALL} == {"GET /items", "GET other.example/items"}
    assert [e.target_id for e in graph.get_edges(EdgeType.CALLS_ENDPOINT)] == ["endpoint:GET:/items"]


def test_another_host_and_a_computed_beginning(tmp_path: Path) -> None:
    _write_api_module(tmp_path, "upload.ts", SAMPLE_EXTERNAL_URLS)
    assert [c["address"] for c in _extract_api_calls(tmp_path)] == [
        _Address("/uploads/file.mp4", host="my-bucket.s3.amazonaws.com"),
        _Address("/api/callback", open_start=True),
    ]


@pytest.mark.parametrize(
    ("text", "address"),
    [
        ("/items/?page=1#top", _Address("/items/")),
        ("items", _Address("/items")),
        (f"/items/{ANY}/tags.{ANY}", _Address("/items/:param/tags.:param")),
        (f"{ANY}/items", _Address("/items", open_start=True)),
        (f"{ANY}{ANY}items", _Address("/items", open_start=True)),
        (f"https://{ANY}/items", _Address("/items", open_start=True)),
        (f"http://{ANY}:{ANY}/items", _Address("/items", open_start=True)),
        (f"http://{ANY}:8080/items", _Address("/items", open_start=True)),
        ("https://shop.example/items", _Address("/items", host="shop.example")),
        (f"https://{ANY}.shop.example/items", _Address("/items", host=":param.shop.example")),
        ("//shop.example", _Address("/", host="shop.example")),
        (ANY, _Address("/:param", open_start=True)),
    ],
)
def test_what_is_read_of_an_address(text: str, address: _Address) -> None:
    assert _Address.read(text) == address


# ---------------------------------------------------------------------------
# Tests: edge case - query params stripped in extraction
# ---------------------------------------------------------------------------


def test_query_params_stripped_in_extraction(tmp_path: Path) -> None:
    """Request with query params in URL: query stripped, path preserved."""
    _write_api_module(tmp_path, "edge.ts", SAMPLE_EDGE_CASES)
    calls = _extract_api_calls(tmp_path)

    list_calls = [c for c in calls if c["address"].path == "/v1/invoice/list"]
    assert len(list_calls) >= 1


def test_no_leading_slash_fixed_in_extraction(tmp_path: Path) -> None:
    """Request without leading slash gets normalized."""
    _write_api_module(tmp_path, "edge.ts", SAMPLE_EDGE_CASES)
    calls = _extract_api_calls(tmp_path)

    widget_calls = [c for c in calls if "widget_style" in c["address"].path]
    assert len(widget_calls) >= 1
    assert widget_calls[0]["address"].path.startswith("/")


# ---------------------------------------------------------------------------
# Tests: endpoint matching (APIM-02)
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


def test_what_the_docs_say_is_read(tmp_path: Path) -> None:
    """docs/frameworks.md, "API calls across the stack": change that paragraph together with this test."""
    call = "export const f = () => request.get('/v1/cart')\n"
    _write_api_toplevel(tmp_path, "top.ts", call)
    _write_api_module(tmp_path, "module.ts", call)
    _write_api_module(tmp_path, "view.tsx", call)
    for unread in ("src/api/elsewhere.ts", "packages/app/src/api/deeper/one.ts", "packages/app/src/api/modules/deeper/two.ts"):
        (tmp_path / unread).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / unread).write_text(call)
    _write_api_module(
        tmp_path,
        "clients.ts",
        """
        import axios from 'axios'
        export const known = () => request.get('/v2/cart')
        export const stream = () => fetchEventSource('/v1/cart')
        export const wrong = () => request.delete('/v1/cart')
        export const other = () => request.get('/api/cart')
        export const missed = () => [fetch('/v1/cart'), axios.get('/v1/cart'), client.get('/v1/cart')]
        """,
    )
    graph = KnowledgeGraph()
    for method, path in (("GET", "/v1/cart"), ("GET", "/v2/cart"), ("POST", "/v1/cart"), ("GET", "/api/cart")):
        graph.add_node(_make_endpoint_node(f"endpoint:{method}:{path}", method, path))
    map_api_clients(graph, tmp_path)

    found = {n.id: (n.metadata or {}).get("matched") for n in graph.iter_nodes() if n.kind == NodeKind.API_CALL}
    folder = "packages/app/src/api"
    linked = {
        f"apicall:GET:/v1/cart:{folder}/top.ts:1:24": "endpoint:GET:/v1/cart",
        f"apicall:GET:/v1/cart:{folder}/modules/module.ts:1:24": "endpoint:GET:/v1/cart",
        f"apicall:GET:/v2/cart:{folder}/modules/clients.ts:3:36": "endpoint:GET:/v2/cart",
        f"apicall:GET:/api/cart:{folder}/modules/clients.ts:6:36": "endpoint:GET:/api/cart",
        f"apicall:POST:/v1/cart:{folder}/modules/clients.ts:4:37": "endpoint:POST:/v1/cart",
    }
    assert {e.source_id: e.target_id for e in graph.get_edges(EdgeType.CALLS_ENDPOINT)} == linked
    assert found == {
        **dict.fromkeys(linked, True),
        f"apicall:DELETE:/v1/cart:{folder}/modules/clients.ts:5:36": False,
    }
    assert "CALLS_ENDPOINT" not in DEPENDENT_EDGE_WEIGHTS  # impact does not follow them


def test_unmatched_orphan(tmp_path: Path) -> None:
    """APICall for /v1/nonexistent with no matching Endpoint -> matched=false, no CALLS_ENDPOINT edge."""
    graph = KnowledgeGraph()
    # Add an Endpoint that does NOT match any call in SAMPLE_REQUEST_CALLS
    graph.add_node(_make_endpoint_node("endpoint:GET:/v1/totally/different", "GET", "/v1/totally/different"))

    _write_api_module(tmp_path, "invoice.ts", SAMPLE_REQUEST_CALLS)
    graph = map_api_clients(graph, tmp_path)

    # All APICall nodes should be orphans (matched=false)
    api_nodes = [n for n in graph.nodes() if n.kind == NodeKind.API_CALL]
    assert len(api_nodes) >= 1
    for node in api_nodes:
        assert node.metadata is not None
        assert node.metadata.get("matched") is False

    # No CALLS_ENDPOINT edges should exist for any of these
    ce_edges = [e for e in graph.edges() if e.type == EdgeType.CALLS_ENDPOINT]
    assert len(ce_edges) == 0


def test_another_host_is_neither_linked_nor_missed(tmp_path: Path) -> None:
    """The route has the same path, but the call names a host: another server's route."""
    graph = KnowledgeGraph()
    graph.add_node(_make_endpoint_node("endpoint:PUT:/uploads/file.mp4", "PUT", "/uploads/file.mp4"))
    _write_api_module(tmp_path, "upload.ts", SAMPLE_EXTERNAL_URLS)
    map_api_clients(graph, tmp_path)

    calls = {n.name: n.metadata or {} for n in graph.nodes() if n.kind == NodeKind.API_CALL}
    assert calls["PUT my-bucket.s3.amazonaws.com/uploads/file.mp4"].get("matched") is None
    assert calls["POST /api/callback"]["matched"] is False
    assert not graph.get_edges(EdgeType.CALLS_ENDPOINT)


ROUTES = ["GET /items", "POST /items/", "GET /items/{id}", "GET /items/recent", "ANY /health", "GET /api/users", "GET /admin/users",
          "GET /a/{x}", "GET /b/{x}/end", "GET /files.{kind}", "DELETE /jobs/stop", "DELETE /jobs/start", "PATCH /{name}",
          "PATCH /c/{name}", "PATCH /d/{x}", "PATCH /d/{y}"]


@pytest.mark.parametrize(
    ("call", "reached"),
    [
        ("get('/items/')", {"GET /items": 0.95}),  # the last slash does not matter, on either side
        ("post('/items')", {"POST /items/": 0.95}),
        ("get('/items/recent')", {"GET /items/recent": 0.95}),  # not the parameter's route
        ("get('/items/7')", {"GET /items/{id}": 0.95}),
        ("get(`/items/${id}`)", {"GET /items/{id}": 0.85}),
        ("get(`/files.${kind}`)", {"GET /files.{kind}": 0.85}),
        ("put('/health')", {"ANY /health": 0.95}),  # a route that serves every method
        ("put('/items')", {}),
        ("delete(`/jobs/${what}`)", {"DELETE /jobs/stop": 0.6, "DELETE /jobs/start": 0.6}),  # it may be either
        ("get(`${base}/users`)", {"GET /api/users": 0.6, "GET /admin/users": 0.6}),  # the base is not read
        ("get(BASE + '/items')", {"GET /items": 0.6}),
        ("get('/api' + '/users')", {"GET /api/users": 0.95}),
        ("get(`${base}/${id}`)", {}),  # nothing of a route's own text is in it
        ("get(`/${area}/users`)", {"GET /api/users": 0.6, "GET /admin/users": 0.6}),
        ("get('https://other.example/items')", {}),
        ("get(`https://${tenant}.other.example/items`)", {}),
        ("get('it' + `ems`)", {"GET /items": 0.95}),
        ("patch(`/items${query}`)", {}),  # the computed part may be a query, not the rest of a name
        ("patch(`/c/items${query}`)", {"PATCH /c/{name}": 0.6}),
        ("patch('/d/7')", {"PATCH /d/{x}": 0.6, "PATCH /d/{y}": 0.6}),  # two routes serve it: which is not known here
        ("get()", None),
        ("get(path)", None),  # `const path = '/items'` stands beside it, but the parameter is meant
    ],
)
def test_which_routes_a_call_reaches(tmp_path: Path, call: str, reached: dict[str, float] | None) -> None:
    graph = KnowledgeGraph()
    for route in ROUTES:
        graph.add_node(_make_endpoint_node(route, *route.split()))
    _write_api_module(tmp_path, "calls.ts", f"const path = '/items'\nexport const call = (path: string) => request.{call}\n")
    map_api_clients(graph, tmp_path)
    assert {e.target_id: e.confidence for e in graph.get_edges(EdgeType.CALLS_ENDPOINT)} == (reached or {})
    matched = [(n.metadata or {}).get("matched") for n in graph.iter_nodes() if n.kind == NodeKind.API_CALL]
    assert matched == ([] if reached is None else [None if "https:" in call else bool(reached)])


def test_an_address_from_a_variable_is_possible_not_certain(tmp_path: Path) -> None:
    """The variable is looked up by its name alone, so it may be another one."""
    graph = KnowledgeGraph()
    graph.add_node(_make_endpoint_node("stream", "POST", "/v1/stream"))
    _write_api_module(tmp_path, "a.ts", "export function a() {\n  const url = '/v1/stream'\n  fetchEventSource(url)\n}\n")
    map_api_clients(graph, tmp_path)
    assert [(e.target_id, e.confidence) for e in graph.get_edges(EdgeType.CALLS_ENDPOINT)] == [("stream", 0.6)]


def test_a_route_with_an_unread_prefix_and_too_many_routes(tmp_path: Path) -> None:
    _write_api_module(tmp_path, "calls.ts", "export const a = () => [request.get('/v1/orders'), request.get(`${base}/list`)]\n")
    graph = KnowledgeGraph()
    late = _make_endpoint_node("late", "GET", "/orders")
    late.metadata = {**(late.metadata or {}), "prefix_dynamic": True}  # a router that nothing visible mounts
    for node in (late, *(_make_endpoint_node(f"list{n}", "GET", f"/{n}/list") for n in range(4))):
        graph.add_node(node)
    map_api_clients(graph, tmp_path)
    assert [(e.target_id, e.confidence) for e in graph.get_edges(EdgeType.CALLS_ENDPOINT)] == [("late", 0.6)]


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

    # A call to another host has no matched field
    assert [n.metadata["host"] for n in api_nodes if n.metadata and "matched" not in n.metadata] == ["my-bucket.s3.amazonaws.com"]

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
