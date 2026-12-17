"""Starlette routes declared as objects (pipeline/frameworks/python_starlette.py): ``Route`` / ``WebSocketRoute``
in route lists, under the paths of the ``Mount`` calls around them or naming their list.

Each test builds a small repo through the real pipeline (graph_fixture.build_python_graph).
"""

from __future__ import annotations

from pathlib import Path

from code_intel.constants import EdgeType, NodeKind
from code_intel.tests.graph_fixture import alive_reason, build_python_graph, dead_status

WEB = {
    "web/__init__.py": "",
    "web/views.py": (
        "from starlette.endpoints import HTTPEndpoint\n"
        "from starlette.responses import JSONResponse\n\n\n"
        "async def homepage(request):\n    return JSONResponse({})\n\n\n"
        "async def list_items(request):\n    return JSONResponse([])\n\n\n"
        "async def feed(websocket):\n    await websocket.accept()\n\n\n"
        "class UserEndpoint(HTTPEndpoint):\n"
        "    async def get(self, request):\n        return JSONResponse({})\n\n"
        "    async def delete(self, request):\n        return JSONResponse({})\n"
    ),
    "web/api.py": (
        "from starlette.routing import Route\n"
        "from web import views\n\n"
        'API_ROUTES = [Route("/items", views.list_items, methods=["GET", "POST"])]\n'
    ),
    "web/app.py": (
        "from starlette.applications import Starlette\n"
        "from starlette.routing import Mount, Route, WebSocketRoute\n"
        "from web.api import API_ROUTES\n"
        "from web.views import UserEndpoint, feed, homepage\n\n"
        "app = Starlette(\n"
        "    routes=[\n"
        '        Route("/", homepage),\n'
        '        Route("/users/{user_id:int}", UserEndpoint),\n'
        '        Mount("/api", routes=API_ROUTES),\n'
        '        Mount("/v2", routes=[Mount("/admin", routes=[Route("/stats", homepage)])]),\n'
        '        WebSocketRoute("/ws", feed),\n'
        "    ]\n"
        ")\n"
    ),
    "tests/__init__.py": "",
    "tests/test_app.py": (
        "from starlette.testclient import TestClient\n"
        "from web.app import app\n\n"
        "client = TestClient(app)\n\n\n"
        "def test_create_item():\n"
        '    assert client.post("/api/items").status_code == 200\n'
    ),
}


def _routes(graph) -> dict[tuple[str, str], set[str]]:
    """(METHOD, path) -> handler local names, for every Starlette Endpoint."""
    handlers: dict[str, set[str]] = {}
    for e in graph.get_edges(EdgeType.ROUTES_TO):
        handlers.setdefault(e.source_id, set()).add(e.target_id.split(":")[1])
    return {
        tuple(n.name.split(" ", 1)): handlers.get(n.id, set())
        for n in graph.iter_nodes()
        if n.kind == NodeKind.ENDPOINT and (n.metadata or {}).get("framework") == "starlette"
    }


def test_route_objects_are_endpoints_under_the_mounts_that_serve_them(tmp_path: Path) -> None:
    graph = build_python_graph(tmp_path, WEB)
    assert _routes(graph) == {
        ("GET", "/"): {"homepage"},
        # a class endpoint serves each HTTP method it defines
        ("GET", "/users/{user_id}"): {"UserEndpoint.get"},
        ("DELETE", "/users/{user_id}"): {"UserEndpoint.delete"},
        # a list in a module-level name, under the Mount in another file that names it
        ("GET", "/api/items"): {"list_items"},
        ("POST", "/api/items"): {"list_items"},
        # nested Mounts
        ("GET", "/v2/admin/stats"): {"homepage"},
        ("WS", "/ws"): {"feed"},
    }


def test_starlette_handlers_are_alive_and_reached_by_their_tests(tmp_path: Path) -> None:
    graph = build_python_graph(tmp_path, WEB)
    assert alive_reason(graph, "web/views.py:list_items:Function").startswith("alive_framework: route")
    assert alive_reason(graph, "web/views.py:feed:Function").startswith("alive_framework: route")
    # a class endpoint's methods are alive (here first by the rule for methods of a base outside the repo)
    assert dead_status(graph, "web/views.py:UserEndpoint.delete:Method") == "alive"
    links = {
        (e.source_id.split(":")[1], e.target_id.split(":")[1])
        for e in graph.get_edges(EdgeType.CALLS)
        if (e.metadata or {}).get("resolution_tier") == "test_client"
    }
    assert links == {("test_create_item", "list_items")}
