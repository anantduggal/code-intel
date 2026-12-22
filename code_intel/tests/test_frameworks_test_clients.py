"""Tests reach the code they run past the graph's plain calls: a route through a test client
(pipeline/frameworks/test_clients.py), a decorated function through ``__wrapped__`` (pipeline/frameworks/wrapped_calls.py).

The test gets a CALLS edge to the function, so callers and ``tests-for`` of it name the tests that run it.
Each test builds a small shop repo through the real pipeline (graph_fixture.build_python_graph).
"""

from __future__ import annotations

from pathlib import Path

from code_intel.advanced.graphview import MemoryView
from code_intel.advanced.tests_for import select_tests
from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_python_graph
from pipeline.frameworks.context import FrameworkCtx
from pipeline.frameworks.test_clients import TIER, link_test_clients
from pipeline.frameworks.wrapped_calls import TIER as UNWRAP
from pipeline.invariants import check_invariants

SHOP = {
    "shop/__init__.py": "",
    "shop/config.py": 'API = "/api/v1"\n',
    "shop/orders.py": (
        "from fastapi import APIRouter\n\n"
        'router = APIRouter(prefix="/orders")\n\n\n'
        '@router.get("/recent")\n'
        "def recent_orders():\n    return []\n\n\n"
        '@router.get("/{order_id}")\n'
        "def get_order(order_id: int):\n    return order_id\n\n\n"
        '@router.post("/")\n'
        "def create_order():\n    return 1\n"
    ),
    "shop/main.py": (
        "from fastapi import FastAPI\n"
        "from shop import orders\n"
        "from shop.config import API\n\n"
        "app = FastAPI()\n"
        "app.include_router(orders.router, prefix=API)\n"
    ),
    "shop/sync.py": (
        "import httpx\n\n"
        'client = httpx.Client(base_url="https://partner.example")\n\n\n'
        "def push():\n"
        '    return client.get("/api/v1/orders/recent")\n'
    ),
    "tests/__init__.py": "",
    "tests/conftest.py": (
        "import pytest\n"
        "from fastapi.testclient import TestClient\n"
        "from shop.main import app\n\n\n"
        "@pytest.fixture\n"
        "def client():\n"
        "    with TestClient(app) as c:\n"
        "        yield c\n"
    ),
    "tests/test_orders.py": (
        "from fastapi.testclient import TestClient\n"
        "from shop.config import API\n"
        "from shop.main import app\n\n\n"
        "def test_get_order(client):\n"
        '    assert client.get("/api/v1/orders/7").status_code == 200\n\n\n'
        "def test_recent(client):\n"
        '    assert client.get(f"{API}/orders/recent?limit=5").json() == []\n\n\n'
        "def test_get_made_order(client, made):\n"
        '    url = f"{API}/orders/{made.id}"\n'
        "    assert client.get(url).status_code == 200\n\n\n"
        "def test_create(client):\n"
        '    assert client.post("/api/v1/orders/", json={}).status_code == 200\n\n\n'
        "class TestOrders:\n"
        "    def test_with_own_client(self):\n"
        "        with TestClient(app) as tc:\n"
        '            tc.get("http://testserver/api/v1/orders/9")\n\n\n'
        "def test_unknown_path(client):\n"
        '    assert client.get("/nowhere").status_code == 404\n\n\n'
        "def test_other_host(client):\n"
        '    client.get("https://partner.example/api/v1/orders/7")\n'
    ),
}

STORE = {
    "store/__init__.py": "",
    "store/views.py": (
        "from flask import Blueprint\n\n"
        'bp = Blueprint("cart", __name__, url_prefix="/shop")\n\n\n'
        '@bp.route("/cart/<int:item_id>", methods=["DELETE"])\n'
        "def remove(item_id):\n    return ''\n"
    ),
    "store/app.py": ("from flask import Flask\nfrom store.views import bp\n\napp = Flask(__name__)\napp.register_blueprint(bp)\n"),
    "tests/__init__.py": "",
    "tests/test_cart.py": (
        'from store.app import app\n\n\ndef test_remove():\n    item = 3\n    app.test_client().delete("/shop/cart/" + str(item))\n'
    ),
}


def _links(graph) -> set[tuple[str, str]]:
    """(test, handler) by local name, for every test-client edge."""
    return {
        (e.source_id.split(":")[1], e.target_id.split(":")[1])
        for e in graph.get_edges(EdgeType.CALLS)
        if (e.metadata or {}).get("resolution_tier") == TIER
    }


def test_a_request_reaches_the_handler_of_the_route_it_names(tmp_path: Path) -> None:
    graph = build_python_graph(tmp_path, SHOP)
    assert _links(graph) == {
        ("test_get_order", "get_order"),
        # the written segment beats the parameter; the query string does not count
        ("test_recent", "recent_orders"),
        # a part the test computes (made.id) stands for one segment: the parameter's place
        ("test_get_made_order", "get_order"),
        # a trailing slash does not count; the method does
        ("test_create", "create_order"),
        # a client made in the test, a full URL on the test host
        ("TestOrders.test_with_own_client", "get_order"),
    }  # no route at /nowhere, another host, and production code's client.get add nothing


def test_tests_for_a_route_handler_names_the_tests_that_request_it(tmp_path: Path) -> None:
    graph = build_python_graph(tmp_path, SHOP)
    view = MemoryView(graph)
    handler = next(n.id for n in graph.iter_nodes() if n.id.endswith(":get_order:Function"))
    picked = {t.node.name for t in select_tests(view, [view.infos([handler])[handler]])}
    assert {"test_get_order", "test_get_made_order", "test_with_own_client"} <= picked


def test_a_flask_blueprint_route_and_a_concatenated_path(tmp_path: Path) -> None:
    graph = build_python_graph(tmp_path, STORE)
    assert _links(graph) == {("test_remove", "remove")}


def test_one_path_in_two_apps_reaches_the_app_the_test_imports(tmp_path: Path) -> None:
    app = 'from flask import Flask\n\napp = Flask(__name__)\n\n\n@app.route("/ping")\ndef ping():\n    return "{}"\n'
    files = {
        "examples/__init__.py": "",
        "examples/first.py": app.format("first"),
        "examples/second.py": app.format("second"),
        "tests/__init__.py": "",
        "tests/test_first.py": ('from examples.first import app\n\n\ndef test_ping():\n    assert app.test_client().get("/ping").data\n'),
    }
    graph = build_python_graph(tmp_path, files)
    links = {(e.source_id, e.target_id) for e in graph.get_edges(EdgeType.CALLS) if (e.metadata or {}).get("resolution_tier") == TIER}
    assert links == {("tests/test_first.py:test_ping:Function", "examples/first.py:ping:Function")}


def test_linking_again_replaces_the_links_it_made(tmp_path: Path) -> None:
    graph = build_python_graph(tmp_path, SHOP)
    before = len(graph.get_edges(EdgeType.CALLS))
    assert link_test_clients(graph, FrameworkCtx(graph, [("", tmp_path)])) == 5
    assert len(graph.get_edges(EdgeType.CALLS)) == before


WRAPPED = {
    "shop/__init__.py": "",
    "shop/auth.py": (
        "import functools\n\n\n"
        "def require_user(f):\n"
        "    @functools.wraps(f)\n"
        "    def wrapper(*args, **kwargs):\n"
        "        return f(*args, **kwargs)\n\n"
        "    return wrapper\n"
    ),
    "shop/views.py": (
        "from shop.auth import require_user\n\n\n"
        "@require_user\n"
        "def checkout(cart):\n    return cart\n\n\n"
        "@require_user\n"
        "def refund(order):\n    return order\n\n\n"
        "class OrderView:\n"
        "    @require_user\n"
        "    def get(self, pk):\n        return pk\n"
    ),
    "tests/__init__.py": "",
    "tests/helpers.py": ('def strip_decorators(f):\n    while hasattr(f, "__wrapped__"):\n        f = f.__wrapped__\n    return f\n'),
    "tests/test_views.py": (
        "import inspect\n\n"
        "from shop import views\n"
        "from shop.views import checkout, refund\n"
        "from tests.helpers import strip_decorators\n\n"
        "raw_refund = strip_decorators(refund)\n\n\n"
        "def test_checkout():\n"
        "    assert checkout.__wrapped__([]) == []\n\n\n"
        "def test_refund():\n"
        "    assert raw_refund(1) == 1\n\n\n"
        "def test_order_view():\n"
        "    assert strip_decorators(views.OrderView.get)(None, 3) == 3\n\n\n"
        "def test_inspect():\n"
        "    assert inspect.unwrap(checkout)([]) == []\n"
    ),
}


def test_a_call_past_the_decorators_reaches_the_decorated_function(tmp_path: Path) -> None:
    graph = build_python_graph(tmp_path, WRAPPED)
    links = {
        (e.source_id.split(":")[1], e.target_id.split(":")[1])
        for e in graph.get_edges(EdgeType.CALLS)
        if (e.metadata or {}).get("resolution_tier") == UNWRAP
    }
    assert links == {
        ("test_checkout", "checkout"),  # X.__wrapped__
        ("test_refund", "refund"),  # a module-level name bound to a helper whose body reads __wrapped__
        ("test_order_view", "OrderView.get"),  # a dotted path to a method
        ("test_inspect", "checkout"),  # inspect.unwrap
    }  # the helper's own f.__wrapped__ reaches nothing: f is a parameter


ORDERS_DJANGO = {
    "orders/__init__.py": "",
    "orders/views.py": "def order_detail(request, pk):\n    return pk\n\n\ndef order_list(request):\n    return []\n",
    "orders/urls.py": (
        "from django.urls import path\n\n"
        "from orders import views\n\n"
        'app_name = "orders"\n\n'
        "urlpatterns = [\n"
        '    path("<int:pk>/", views.order_detail, name="detail"),\n'
        '    path("", views.order_list, name="list"),\n'
        "]\n"
    ),
    "shop/__init__.py": "",
    "shop/urls.py": 'from django.urls import include, path\n\nurlpatterns = [path("orders/", include("orders.urls"))]\n',
    "tests/__init__.py": "",
    "tests/test_orders.py": (
        "from django.test import TestCase\n"
        "from django.urls import reverse\n\n\n"
        "class OrderTests(TestCase):\n"
        "    def test_detail(self):\n"
        '        self.client.get(reverse("orders:detail", args=[1]))\n\n'
        "    def test_list(self):\n"
        '        url = reverse("orders:list")\n'
        "        self.client.get(url)\n"
    ),
}


def test_a_path_built_from_a_django_route_name_reaches_its_view(tmp_path: Path) -> None:
    graph = build_python_graph(tmp_path, ORDERS_DJANGO)
    assert _links(graph) == {("OrderTests.test_detail", "order_detail"), ("OrderTests.test_list", "order_list")}


def test_a_path_built_by_url_for_or_url_path_for_reaches_its_handler(tmp_path: Path) -> None:
    files = {
        **STORE,
        "tests/test_cart.py": (
            "from flask import url_for\n\n"
            "from store.app import app\n\n\n"
            "def test_remove_by_name():\n"
            "    with app.test_request_context():\n"
            '        url = url_for("cart.remove", item_id=3)\n'
            "    app.test_client().delete(url)\n"
        ),
        "api/__init__.py": "",
        "api/main.py": (
            "from fastapi import FastAPI\n\n"
            "app = FastAPI()\n\n\n"
            '@app.get("/items/{item_id}")\n'
            "def read_item(item_id: int):\n    return item_id\n"
        ),
        "tests/test_api.py": (
            "from fastapi.testclient import TestClient\n\n"
            "from api.main import app\n\n\n"
            "def test_read_by_name():\n"
            '    TestClient(app).get(app.url_path_for("read_item", item_id=1))\n'
        ),
    }
    graph = build_python_graph(tmp_path, files)
    # url_for's "cart.remove" is found by its last part, the handler's function name
    assert _links(graph) == {("test_remove_by_name", "remove"), ("test_read_by_name", "read_item")}


def test_a_route_whose_prefix_is_not_readable_is_reached_by_the_end_of_the_path(tmp_path: Path) -> None:
    files = {
        "svc/__init__.py": "",
        "svc/main.py": (
            "import os\n\n"
            "from fastapi import APIRouter, FastAPI\n\n"
            "router = APIRouter()\n\n\n"
            '@router.get("/items/{item_id}")\n'
            "def read_item(item_id: int):\n    return item_id\n\n\n"
            '@router.get("/health")\n'
            "def health():\n    return 1\n\n\n"
            "app = FastAPI()\n"
            'app.include_router(router, prefix=os.environ["API_PREFIX"])\n'
        ),
        "tests/__init__.py": "",
        "tests/test_svc.py": (
            "from fastapi.testclient import TestClient\n\n"
            "from svc.main import app\n\n"
            "client = TestClient(app)\n\n\n"
            "def test_read():\n"
            '    client.get("/api/v2/items/3")\n\n\n'
            "def test_wrong_tail():\n"
            '    client.get("/api/v2/items/3/notes")\n'
        ),
    }
    graph = build_python_graph(tmp_path, files)
    assert _links(graph) == {("test_read", "read_item")}  # /items/3/notes ends in no route the router declares


def test_a_request_is_compared_with_every_route_it_could_fit(tmp_path: Path) -> None:
    """Routes of the request's length and routes with an unread prefix are both candidates, whichever fits better."""
    files = {
        "svc/__init__.py": "",
        "svc/main.py": (
            "import os\n\n"
            "from fastapi import APIRouter, FastAPI\n\n"
            "router = APIRouter()\n"
            "app = FastAPI()\n\n\n"
            '@router.get("/items/{item_id}")\n'
            "def read_mounted(item_id: int):\n    return item_id\n\n\n"
            '@app.get("/api/items/{item_id}")\n'
            "def read_api(item_id: int):\n    return item_id\n\n\n"
            '@app.get("/")\n'
            "def home():\n    return 1\n\n\n"
            'app.include_router(router, prefix=os.environ["API_PREFIX"])\n'
        ),
        "tests/__init__.py": "",
        "tests/test_svc.py": (
            "from fastapi.testclient import TestClient\n\n"
            "from svc.main import app\n\n"
            "client = TestClient(app)\n\n\n"
            "def test_api():\n"
            '    client.get("/api/items/3")\n\n\n'
            "def test_mounted():\n"
            '    client.get("/v2/items/3")\n\n\n'
            "def test_home():\n"
            '    client.get("/")\n'
        ),
    }
    graph = build_python_graph(tmp_path, files)
    assert _links(graph) == {("test_api", "read_api"), ("test_mounted", "read_mounted"), ("test_home", "home")}


def test_graphs_with_test_client_and_unwrap_links_pass_code_intel_check(tmp_path: Path) -> None:
    """A graph built with these links passes the invariant `code-intel check` runs (CI's dogfood job failed on it)."""
    for name, files, tier in (("shop", SHOP, TIER), ("wrapped", WRAPPED, UNWRAP)):
        graph = build_python_graph(tmp_path / name, files)
        assert any((e.metadata or {}).get("resolution_tier") == tier for e in graph.get_edges(EdgeType.CALLS)), name
        assert "calls_have_known_tier" not in {v.check for v in check_invariants(graph)}, name
