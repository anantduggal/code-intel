"""Which routes a request reaches: what is read of its address, the matching, and the links and marks it leaves.

Which calls are requests is test_ts_requests.py.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from code_intel.constants import UNLISTED_CLIENTS, EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline.api_client_mapper import Address, Request, match_api_calls, place_requests
from pipeline.frameworks import route_match
from pipeline.frameworks.route_match import ANY, Route, RouteTable

FILE = "frontend/src/shop.ts"
SENDER = f"{FILE}:send:Function"


def _make_endpoint_node(node_id: str, method: str, route_path: str) -> Node:
    """Create an Endpoint node matching the format from pipeline/entry_points.py."""
    return Node(
        id=node_id,
        name=f"{method} {route_path}",
        kind=NodeKind.ENDPOINT,
        file_path="example/some_handler.py",
        metadata={"http_method": method, "route_path": route_path},
    )


@pytest.mark.parametrize(
    ("text", "address"),
    [
        ("/items/?page=1#top", Address("/items/")),
        ("items", Address("/items")),
        (f"/items/{ANY}/tags.{ANY}", Address("/items/:param/tags.:param", computed=True)),
        (f"/items?q={ANY}", Address("/items")),
        (f"{ANY}/items", Address("/items", open_start=True)),
        (f"{ANY}{ANY}items", Address("/items", open_start=True)),
        (f"https://{ANY}/items", Address("/items", open_start=True)),
        (f"http://{ANY}:{ANY}/items", Address("/items", open_start=True)),
        (f"http://{ANY}:8080/items", Address("/items", open_start=True)),
        ("http://localhost:8000/items", Address("/items", open_start=True)),
        ("http://[::1]:8000/items", Address("/items", open_start=True)),
        ("https://shop.example/items", Address("/items", host="shop.example")),
        ("https://shop.example:8443/items", Address("/items", host="shop.example:8443")),
        (f"https://{ANY}.shop.example/items", Address("/items", host=":param.shop.example")),
        ("//shop.example", Address("/", host="shop.example")),
    ],
)
def test_what_is_read_of_an_address(text: str, address: Address) -> None:
    assert Address.read(text) == address


def _graph(*requests: tuple[str, str], routes: list[str]) -> KnowledgeGraph:
    """A graph with these routes, each with a handler of its name, and one function that sends the requests."""
    graph = KnowledgeGraph()
    graph.add_node(Node(id=f"{FILE}:shop.ts:File", name="shop.ts", kind=NodeKind.FILE, file_path=FILE))
    graph.add_node(Node(id=SENDER, name="send", kind=NodeKind.FUNCTION, file_path=FILE, start_line=1))
    for route in routes:
        graph.add_node(_make_endpoint_node(route, *route.split()))
        graph.add_node(Node(id=f"api.py:{route}:Function", name=route, kind=NodeKind.FUNCTION, file_path="api.py"))
        graph.add_edge(Edge(source_id=route, target_id=f"api.py:{route}:Function", type=EdgeType.ROUTES_TO))
    place_requests(graph, None, [Request(m, Address.read(text), FILE, n + 1, 1, SENDER) for n, (m, text) in enumerate(requests)])
    match_api_calls(graph)
    return graph


ROUTES = ["GET /items", "POST /items/", "GET /items/{id}", "GET /items/recent", "ANY /health", "GET /api/users", "GET /admin/users",
          "GET /a/{x}", "GET /b/{x}/end", "GET /files.{kind}", "DELETE /jobs/stop", "DELETE /jobs/start", "PATCH /{name}",
          "PATCH /c/{name}", "PATCH /d/{x}", "PATCH /d/{y}"]


@pytest.mark.parametrize(
    ("method", "text", "reached"),
    [
        ("GET", "/items/", {"GET /items": 0.95}),  # the last slash does not matter, on either side
        ("POST", "/items", {"POST /items/": 0.95}),
        ("GET", "/items/recent", {"GET /items/recent": 0.95}),  # not the parameter's route
        ("GET", "/items/7", {"GET /items/{id}": 0.95}),
        ("GET", f"/items/{ANY}", {"GET /items/{id}": 0.85}),
        ("GET", f"/files.{ANY}", {"GET /files.{kind}": 0.85}),
        ("PUT", "/health", {"ANY /health": 0.95}),  # a route that serves every method
        ("PUT", "/items", {}),
        ("DELETE", f"/jobs/{ANY}", {"DELETE /jobs/stop": 0.6, "DELETE /jobs/start": 0.6}),  # it may be either
        ("GET", f"{ANY}/users", {"GET /api/users": 0.6, "GET /admin/users": 0.6}),  # the base is not read
        ("GET", f"{ANY}/{ANY}", {}),  # nothing of a route's own text is in it
        ("GET", f"/{ANY}/users", {"GET /api/users": 0.6, "GET /admin/users": 0.6}),
        ("GET", "https://other.example/items", {}),
        ("PATCH", f"/items{ANY}", {}),  # the computed part may be a query, not the rest of a name
        ("PATCH", f"/c/items{ANY}", {"PATCH /c/{name}": 0.6}),
        ("PATCH", "/d/7", {"PATCH /d/{x}": 0.6, "PATCH /d/{y}": 0.6}),  # two routes serve it: which is not known here
        ("ANY", "/items", {"GET /items": 0.6, "POST /items/": 0.6}),  # the code does not say the method
        ("ANY", "/live", {}),  # a websocket is no request
    ],
)
def test_which_routes_a_request_reaches(method: str, text: str, reached: dict[str, float]) -> None:
    graph = _graph((method, text), routes=[*ROUTES, "WS /live"])
    assert {e.target_id: e.confidence for e in graph.get_edges(EdgeType.CALLS_ENDPOINT)} == reached
    runs = {e.target_id: e.confidence for e in graph.get_edges(EdgeType.CALLS) if e.source_id == SENDER}
    assert runs == {f"api.py:{route}:Function": sure for route, sure in reached.items()}
    (node,) = [n for n in graph.iter_nodes() if n.kind == NodeKind.API_CALL]
    assert (node.metadata or {}).get("matched") is (None if "https:" in text else bool(reached))


def test_too_many_possible_routes_say_nothing() -> None:
    assert not _graph(("GET", f"{ANY}/list"), routes=[f"GET /{n}/list" for n in range(4)]).get_edges(EdgeType.CALLS_ENDPOINT)


def test_a_table_does_not_score_the_same_request_again() -> None:
    route = Route("GET", ("api", "items"))
    longer = Route("GET", ("v1", "api", "items"))
    asked = (ANY, "items")
    with patch.object(route_match, "segment_score", wraps=route_match.segment_score) as score:
        table = RouteTable([route, longer])
        result = table.best("GET", asked)
        assert result == [route]
        result.clear()
        score.reset_mock()
        assert table.best("GET", list(asked)) == [route]
        score.assert_not_called()
        assert table.best_ends("GET", asked) == [route, longer]
        assert table.best("DELETE", asked) == []


def test_twice_the_routes_with_the_same_segments_score_no_more() -> None:
    route = Route("GET", ("assets", "{kind}.json"), open_prefix=True)
    asked = ("v1", ANY, "draft.json")
    with patch.object(route_match, "segment_score", wraps=route_match.segment_score) as score:
        assert RouteTable([route]).best("GET", asked) == [route]
        once = score.call_count
        assert once > 0
        score.reset_mock()
        assert RouteTable([route, route]).best("GET", asked) == [route, route]
        assert score.call_count == once


def test_a_route_whose_prefix_was_not_read_is_possible() -> None:
    graph = _graph(("GET", "/v1/orders"), routes=["GET /orders"])
    assert not graph.get_edges(EdgeType.CALLS_ENDPOINT)
    late = graph.get_node("GET /orders")
    assert late is not None
    late.metadata = {**(late.metadata or {}), "prefix_dynamic": True}  # a router that nothing visible mounts
    match_api_calls(graph)
    assert [(e.target_id, e.confidence) for e in graph.get_edges(EdgeType.CALLS_ENDPOINT)] == [("GET /orders", 0.6)]


def test_the_surest_of_two_requests_makes_the_link_and_matching_again_adds_none() -> None:
    graph = _graph(("GET", f"{ANY}/items"), ("GET", "/items"), routes=["GET /items"])
    for _ in range(2):
        match_api_calls(graph)
        assert [(e.confidence, (e.metadata or {})["call_line"]) for e in graph.get_edges(EdgeType.CALLS)] == [(0.95, 2)]
        assert len(graph.get_edges(EdgeType.CALLS_ENDPOINT)) == 2


def test_a_file_that_is_read_again_loses_what_it_sent_before() -> None:
    graph = _graph(("GET", "/items"), routes=["GET /items"])
    place_requests(graph, {FILE}, [], {UNLISTED_CLIENTS: {FILE: {"some-client": 2}}})
    match_api_calls(graph)
    assert not [n for n in graph.iter_nodes() if n.kind == NodeKind.API_CALL] and not graph.get_edges(EdgeType.CALLS)
    file = graph.get_node(f"{FILE}:shop.ts:File")
    assert file is not None and file.metadata == {UNLISTED_CLIENTS: {"some-client": 2}}
    place_requests(graph, {FILE}, [])
    assert not file.metadata
