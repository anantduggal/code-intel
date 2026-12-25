"""Framework plug-ins for Python (pipeline/frameworks): routes as Endpoint nodes, and framework-called code alive.

Each test builds a small shop-domain repo through the real pipeline (graph_fixture.build_python_graph).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.tests.graph_fixture import build_python_graph, dead_status
from pipeline.frameworks import load_frameworks, routes
from pipeline.frameworks.python_more import CliPlugin
from pipeline.frameworks.stage import framework_alive_roots


def _routes(graph) -> dict[tuple[str, str], set[str]]:
    """(METHOD, path) -> handler ids, for every framework Endpoint."""
    out: dict[tuple[str, str], set[str]] = {}
    handlers: dict[str, set[str]] = {}
    for e in graph.iter_edges():
        if e.type == EdgeType.ROUTES_TO:
            handlers.setdefault(e.source_id, set()).add(e.target_id)
    for n in graph.iter_nodes():
        if n.kind == NodeKind.ENDPOINT:
            method, _, path = n.name.partition(" ")
            out[(method, path)] = handlers.get(n.id, set())
    return out


# ---------------------------------------------------------------------------------------------------------------
# FastAPI
# ---------------------------------------------------------------------------------------------------------------

FASTAPI = {
    "shop/__init__.py": "",
    "shop/api/__init__.py": "",
    "shop/api/orders.py": (
        "from fastapi import APIRouter\n\n"
        'orders_router = APIRouter(prefix="/orders")\n\n\n'
        '@orders_router.get("/{order_id}")\n'
        "def get_order(order_id: int):\n    return order_id\n\n\n"
        '@orders_router.post("")\n'
        "def create_order():\n    return 1\n\n\n"
        '@orders_router.api_route("/bulk", methods=["PUT", "PATCH"])\n'
        "def bulk_update():\n    return 2\n\n\n"
        '@orders_router.websocket("/live")\n'
        "async def live(ws):\n    return ws\n\n\n"
        "def unused_helper():\n    return 3\n"
    ),
    "shop/api/cart.py": (
        "from fastapi import APIRouter\n\n"
        "router = APIRouter()\n\n\n"
        '@router.delete("/cart/{item_id}")\n'
        "def remove_item(item_id: int):\n    return item_id\n"
    ),
    "shop/api/main.py": (
        "from fastapi import FastAPI\n"
        "from shop.api import orders\n"
        "from shop.api.cart import router as cart_router\n"
        "from shop import settings\n\n"
        "app = FastAPI()\n"
        'app.include_router(orders.orders_router, prefix="/api")\n'
        "app.include_router(cart_router, prefix=settings.API_PREFIX)\n"
        "app.include_router(orders.orders_router, prefix=settings.prefix_for('admin'))\n\n\n"
        "@app.exception_handler(ValueError)\n"
        "def on_value_error(request, exc):\n    return exc\n"
    ),
    "shop/settings.py": 'API_PREFIX = "/v1"\n\n\ndef prefix_for(area):\n    return "/" + area\n',
}


def test_fastapi_routes_compose_router_and_mount_prefixes(tmp_path: Path) -> None:
    graph = build_python_graph(tmp_path, FASTAPI)
    got = _routes(graph)
    o = "shop/api/orders.py"
    assert got[("GET", "/api/orders/{order_id}")] == {f"{o}:get_order:Function"}
    assert got[("POST", "/api/orders")] == {f"{o}:create_order:Function"}
    assert got[("PUT", "/api/orders/bulk")] == got[("PATCH", "/api/orders/bulk")] == {f"{o}:bulk_update:Function"}
    assert got[("WS", "/api/orders/live")] == {f"{o}:live:Function"}
    # a prefix read from a module constant resolves
    assert got[("DELETE", "/v1/cart/{item_id}")] == {"shop/api/cart.py:remove_item:Function"}
    assert graph.get_node("endpoint:DELETE:/v1/cart/{item_id}").metadata["framework"] == "fastapi"
    # one that cannot be known is left out and flagged (the router is mounted twice: both routes exist)
    assert got[("GET", "/orders/{order_id}")] == {f"{o}:get_order:Function"}
    assert graph.get_node("endpoint:GET:/orders/{order_id}").metadata["prefix_dynamic"] is True
    assert graph.get_node("endpoint:GET:/api/orders/{order_id}").metadata["http_method"] == "get"


def test_fastapi_handlers_on_any_router_name_are_alive(tmp_path: Path) -> None:
    graph = build_python_graph(tmp_path, FASTAPI)
    o = "shop/api/orders.py"
    for name in ("get_order", "create_order", "bulk_update", "live"):
        assert dead_status(graph, f"{o}:{name}:Function") == "alive", name
    assert dead_status(graph, "shop/api/main.py:on_value_error:Function") == "alive"
    assert dead_status(graph, f"{o}:unused_helper:Function") == "dead"


def test_fastapi_prefix_from_a_settings_class_default(tmp_path: Path) -> None:
    files = {
        "svc/__init__.py": "",
        "svc/config.py": (
            "class Settings:\n"
            '    API_V1_STR: str = "/api/v1"\n\n\n'
            "settings = Settings()\n"
        ),
        "svc/items.py": (
            "from fastapi import APIRouter\n\n"
            'router = APIRouter(prefix="/items")\n\n\n'
            '@router.get("/{id}")\n'
            "def read_item(id: int):\n    return id\n"
        ),
        "svc/main.py": (
            "from fastapi import FastAPI\n"
            "from svc.config import settings\n"
            "from svc import items\n\n"
            "app = FastAPI()\n"
            'app.include_router(items.router, prefix=f"{settings.API_V1_STR}")\n'
        ),
    }
    graph = build_python_graph(tmp_path, files)
    assert _routes(graph)[("GET", "/api/v1/items/{id}")] == {"svc/items.py:read_item:Function"}


def test_flask_routes_inside_an_app_factory(tmp_path: Path) -> None:
    files = {
        "shop/__init__.py": (
            "from flask import Flask\n\n\n"
            "def create_app():\n"
            "    app = Flask(__name__)\n\n"
            '    @app.route("/hello")\n'
            "    def hello():\n        return 'hi'\n\n"
            "    return app\n"
        ),
    }
    graph = build_python_graph(tmp_path, files)
    assert ("GET", "/hello") in _routes(graph)


def test_legacy_router_name_without_constructor_still_routes(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {"svc/routes.py": '@router.get("/health")\ndef health():\n    return "ok"\n'},
    )
    assert _routes(graph)[("GET", "/health")] == {"svc/routes.py:health:Function"}


# ---------------------------------------------------------------------------------------------------------------
# Flask
# ---------------------------------------------------------------------------------------------------------------

FLASK = {
    "shop/__init__.py": "",
    "shop/web/__init__.py": (
        "from flask import Flask\n"
        "from shop.web.products import bp as products_bp\n\n\n"
        "def create_app():\n"
        "    app = Flask(__name__)\n"
        '    app.register_blueprint(products_bp, url_prefix="/shop")\n'
        "    return app\n"
    ),
    "shop/web/products.py": (
        "from flask import Blueprint\n"
        "from flask.views import MethodView\n\n"
        'bp = Blueprint("products", __name__, url_prefix="/products")\n\n\n'
        '@bp.route("/<int:product_id>", methods=["GET", "POST"])\n'
        "def product(product_id):\n    return product_id\n\n\n"
        '@bp.get("/")\n'
        "def product_list():\n    return []\n\n\n"
        "@bp.before_request\n"
        "def load_customer():\n    return None\n\n\n"
        "class CartView(MethodView):\n"
        "    def get(self):\n        return []\n\n"
        "    def post(self):\n        return 1\n\n"
        "    def _unused(self):\n        return 2\n\n\n"
        'bp.add_url_rule("/cart", view_func=CartView.as_view("cart"))\n'
    ),
    "shop/web/standalone.py": (
        "from flask import Flask\n\n"
        "app = Flask(__name__)\n\n\n"
        '@app.get("/status")\n'
        "def status():\n    return 'ok'\n"
    ),
}


def test_flask_routes_blueprints_and_url_rules(tmp_path: Path) -> None:
    graph = build_python_graph(tmp_path, FLASK)
    got = _routes(graph)
    p = "shop/web/products.py"
    # register_blueprint(url_prefix=) replaces the blueprint's own prefix
    assert got[("GET", "/shop/{product_id}")] == got[("POST", "/shop/{product_id}")] == {f"{p}:product:Function"}
    assert got[("GET", "/shop/")] == {f"{p}:product_list:Function"}
    assert got[("GET", "/shop/cart")] == got[("POST", "/shop/cart")] == {f"{p}:CartView:Class"}
    # @app.get on a Flask app is Flask's, not FastAPI's
    assert got[("GET", "/status")] == {"shop/web/standalone.py:status:Function"}
    assert graph.get_node("endpoint:GET:/status").metadata["framework"] == "flask"
    assert graph.get_node("endpoint:GET:/shop/{product_id}").metadata["raw_path"] == "/shop/<int:product_id>"


def test_flask_hooks_views_and_factory_are_alive(tmp_path: Path) -> None:
    graph = build_python_graph(tmp_path, FLASK)
    p = "shop/web/products.py"
    assert dead_status(graph, f"{p}:load_customer:Function") == "alive"
    assert dead_status(graph, f"{p}:product_list:Function") == "alive"
    assert dead_status(graph, f"{p}:CartView.get:Method") == "alive"
    assert dead_status(graph, f"{p}:CartView.post:Method") == "alive"
    assert dead_status(graph, f"{p}:CartView._unused:Method") == "dead"
    assert dead_status(graph, "shop/web/__init__.py:create_app:Function") == "alive"


# ---------------------------------------------------------------------------------------------------------------
# Django + DRF
# ---------------------------------------------------------------------------------------------------------------

DJANGO = {
    "shop/__init__.py": "",
    "shop/urls.py": (
        "from django.urls import include, path, re_path\n"
        "from shop.orders import views\n"
        "from shop.api import router\n\n"
        "urlpatterns = [\n"
        '    path("orders/", include("shop.orders.urls")),\n'
        '    re_path(r"^legacy/(?P<slug>[\\w-]+)/$", views.legacy),\n'
        '    path("api/", include(router.urls)),\n'
        "]\n"
    ),
    "shop/orders/__init__.py": "",
    "shop/orders/urls.py": (
        "from django.urls import path\n"
        "from . import views\n"
        "from .views import OrderDetail\n\n"
        "urlpatterns = [\n"
        '    path("", views.order_list, name="list"),\n'
        '    path("<int:pk>/", OrderDetail.as_view()),\n'
        "]\n"
    ),
    "shop/orders/views.py": (
        "from django.views import View\n"
        "from django.views.decorators.http import require_http_methods\n\n\n"
        '@require_http_methods(["GET", "POST"])\n'
        "def order_list(request):\n    return request\n\n\n"
        "def legacy(request, slug):\n    return slug\n\n\n"
        "class OrderDetail(View):\n"
        "    def get(self, request, pk):\n        return pk\n\n"
        "    def delete(self, request, pk):\n        return pk\n\n\n"
        "def unused_view(request):\n    return request\n"
    ),
    "shop/orders/models.py": (
        "from django.db import models\n\n\n"
        "class Order(models.Model):\n"
        "    class Meta:\n        ordering = ['id']\n\n"
        "    def __str__(self):\n        return 'order'\n\n"
        "    def get_absolute_url(self):\n        return '/orders/'\n\n"
        "    def _never_used(self):\n        return 1\n"
    ),
    "shop/api.py": (
        "from rest_framework import routers, viewsets\n"
        "from rest_framework.decorators import action\n\n\n"
        "class ProductViewSet(viewsets.ModelViewSet):\n"
        '    @action(detail=True, methods=["post"])\n'
        "    def restock(self, request, pk=None):\n        return pk\n\n\n"
        "router = routers.DefaultRouter()\n"
        'router.register(r"products", ProductViewSet)\n'
    ),
    "shop/settings.py": 'MIDDLEWARE = ["shop.middleware.TimingMiddleware"]\nROOT_URLCONF = "shop.urls"\n',
    "shop/middleware.py": (
        "class TimingMiddleware:\n"
        "    def __init__(self, get_response):\n        self.get_response = get_response\n\n"
        "    def __call__(self, request):\n        return self.get_response(request)\n\n"
        "    def process_view(self, request, view, args, kwargs):\n        return None\n"
    ),
    "shop/management/__init__.py": "",
    "shop/management/commands/__init__.py": "",
    "shop/management/commands/close_orders.py": (
        "from django.core.management.base import BaseCommand\n\n\n"
        "class Command(BaseCommand):\n"
        "    def handle(self, *args, **options):\n        return None\n"
    ),
}


def test_django_urlconfs_includes_views_and_drf_router(tmp_path: Path) -> None:
    graph = build_python_graph(tmp_path, DJANGO)
    got = _routes(graph)
    v = "shop/orders/views.py"
    assert got[("GET", "/orders/")] == got[("POST", "/orders/")] == {f"{v}:order_list:Function"}
    assert got[("GET", "/orders/{pk}/")] == {f"{v}:OrderDetail.get:Method"}
    assert got[("DELETE", "/orders/{pk}/")] == {f"{v}:OrderDetail.delete:Method"}
    assert got[("ANY", "/legacy/{slug}/")] == {f"{v}:legacy:Function"}
    vs = "shop/api.py:ProductViewSet:Class"
    for method, path in [("GET", "/api/products/"), ("POST", "/api/products/"), ("GET", "/api/products/{pk}/"),
                         ("PUT", "/api/products/{pk}/"), ("PATCH", "/api/products/{pk}/"),
                         ("DELETE", "/api/products/{pk}/")]:
        assert got[(method, path)] == {vs}, (method, path)
    assert got[("POST", "/api/products/{pk}/restock/")] == {"shop/api.py:ProductViewSet.restock:Method"}
    assert graph.get_node("endpoint:ANY:/legacy/{slug}/").metadata["raw_path"] == "/legacy/(?P<slug>[\\w-]+)/$"


def test_django_regex_routes_compose_piece_by_piece(tmp_path: Path) -> None:
    # Django concatenates an include prefix and a route as strings, each in its own syntax. One regex style for the
    # joined string read "(?:edit|update)" as "/(:edit|update)" and an alternation as spanning the prefix.
    files = {
        "shop/__init__.py": "",
        "shop/views.py": (
            "def edit(request, shop, pk):\n    return pk\n\n\n"
            "def page(request, page=None):\n    return page\n\n\n"
            "def code(request, pk):\n    return pk\n\n\n"
            "def broken(request):\n    return request\n"
        ),
        "shop/urls.py": (
            "from django.urls import include, path, re_path\n\n"
            "urlpatterns = [\n"
            '    path("shops/<int:shop>/", include("shop.order_urls")),\n'
            '    re_path(r"^inc", include("shop.code_urls")),\n'
            "]\n"
        ),
        "shop/order_urls.py": (
            "from django.urls import re_path\nfrom shop import views\n\n"
            "urlpatterns = [\n"
            '    re_path(r"^(?P<pk>[0-9]+)/(?:edit|update)/$", views.edit),\n'
            '    re_path(r"^list/(?:(?P<page>\\d+)/)?$", views.page),\n'
            '    re_path(r"^(broken/$", views.broken),\n'
            "]\n"
        ),
        "shop/code_urls.py": (
            "from django.urls import re_path\nfrom shop import views\n\n"
            'urlpatterns = [re_path(r"(?P<pk>[A-Z]{3})/$", views.code)]\n'
        ),
        "shop/settings.py": 'ROOT_URLCONF = "shop.urls"\n',
    }
    graph = build_python_graph(tmp_path, files)
    got = _routes(graph)
    v = "shop/views.py"
    edit = {f"{v}:edit:Function"}
    assert got[("ANY", "/shops/{shop}/{pk}/edit/")] == got[("ANY", "/shops/{shop}/{pk}/update/")] == edit
    assert got[("ANY", "/shops/{shop}/list/{page}/")] == got[("ANY", "/shops/{shop}/list/")] == {f"{v}:page:Function"}
    assert got[("ANY", "/inc{pk}/")] == {f"{v}:code:Function"}  # no "/" between "^inc" and its route
    node = graph.get_node("endpoint:ANY:/shops/{shop}/{pk}/edit/")
    assert node is not None
    meta = node.metadata or {}
    assert meta["raw_path"] == "/shops/<int:shop>/(?P<pk>[0-9]+)/(?:edit|update)/$"
    assert "regex" not in meta
    unread = [n for n in graph.iter_nodes() if n.kind == NodeKind.ENDPOINT and "broken" in n.name]
    assert [(n.metadata or {}).get("regex") for n in unread] == ["unparsed"]  # an invalid regex: kept, and marked


def test_class_views_serve_the_verbs_their_in_repo_bases_define(tmp_path: Path) -> None:
    # A view deriving from the repo's own base view served "ANY": only the verbs it defined itself were read.
    files = {
        "shop/__init__.py": "",
        "shop/base.py": (
            "from django.views import View\n\n\n"
            "class ShopView(View):\n"
            "    def get(self, request, pk):\n        return pk\n\n"
            "    def options(self, request, pk):\n        return pk\n"
        ),
        "shop/legacy.py": "class ShopView:\n    def delete(self, request, pk):\n        return pk\n",  # same name
        "shop/views.py": (
            "from shop.base import ShopView\n\n\n"
            "class OrderView(ShopView):\n"
            "    def post(self, request, pk):\n        return pk\n"
        ),
        "shop/urls.py": (
            "from django.urls import path\nfrom shop.views import OrderView\n\n"
            'urlpatterns = [path("orders/<int:pk>/", OrderView.as_view())]\n'
        ),
        "shop/settings.py": 'ROOT_URLCONF = "shop.urls"\n',
    }
    graph = build_python_graph(tmp_path, files)
    got = {k: v for k, v in _routes(graph).items() if k[1] == "/orders/{pk}/"}
    assert got == {
        ("GET", "/orders/{pk}/"): {"shop/base.py:ShopView.get:Method"},  # inherited: routed to the base's method
        ("POST", "/orders/{pk}/"): {"shop/views.py:OrderView.post:Method"},
    }  # no DELETE from the unrelated shop/legacy.py ShopView; no inherited OPTIONS


@pytest.mark.parametrize(
    ("pattern", "want"),
    [
        (r"^orders/(?P<pk>[0-9]+)/$", ["orders/{pk}/"]),
        (r"^items/(?:(?P<page>\d+)/)?$", ["items/{page}/", "items/"]),
        (r"^(?:new|edit)/(\w+)/$", ["new/{param}/", "edit/{param}/"]),
        (r"^(?P<fmt>json|xml)/?$", ["{fmt}/", "{fmt}"]),
        (r"^price/[$](?P<amount>\d+)/$", ["price/${amount}/"]),  # [$]: an escaped literal, not a class
        (r"^[eé]dit/$", ["{param}dit/"]),  # a real class is one varying character
        (r"^city/(?!new)(?P<name>[^/]+)/$", ["city/{name}/"]),  # lookarounds match no characters
        (r"^people/(?P<name>\w+)-(?P=name)/$", ["people/{name}-{name}/"]),
        (r"^files/(?P<rest>.*)$", ["files/{rest}"]),
        (r"^robots.txt$", ["robots.txt"]),  # a lone "." is a sloppy literal dot
        (r"^\+\\\$\*/$", ["+\\$*/"]),  # escaped characters are the URL's own
        (r"^(unbalanced/$", None),
    ],
)
def test_regex_forms(pattern: str, want: list[str] | None) -> None:
    assert routes.regex_forms(pattern) == want


def test_django_include_cycle_is_bounded(tmp_path: Path) -> None:
    # Django's own tests/urlpatterns_reverse URLconfs include each other; unbounded expansion gave 43,526 routes
    files = {
        "shop/__init__.py": "",
        "shop/views.py": "def cart(request):\n    return request\n",
        "shop/urls.py": (
            "from django.urls import include, path\nfrom shop import views\n\n"
            'urlpatterns = [path("cart/", views.cart), path("shop/", include("shop.more_urls"))]\n'
        ),
        "shop/more_urls.py": (
            "from django.urls import include, path\n\n"
            'urlpatterns = [path("again/", include("shop.urls"))]\n'
        ),
    }
    graph = build_python_graph(tmp_path / "plain", files)
    paths = sorted(p for (m, p) in _routes(graph) if m == "ANY")
    assert paths[0] == "/cart/"  # no settings: the cycle is entered at urls.py
    assert "/shop/again/cart/" in paths
    assert len(paths) <= 8
    # ROOT_URLCONF decides the entry when settings name one
    files["shop/settings.py"] = 'ROOT_URLCONF = "shop.more_urls"\n'
    graph = build_python_graph(tmp_path / "named", files)
    paths = sorted(p for (m, p) in _routes(graph) if m == "ANY")
    assert paths[0] == "/again/cart/"
    assert len(paths) <= 8


def test_django_conventions_keep_framework_code_alive(tmp_path: Path) -> None:
    graph = build_python_graph(tmp_path, DJANGO)
    v = "shop/orders/views.py"
    assert dead_status(graph, f"{v}:order_list:Function") == "alive"
    assert dead_status(graph, f"{v}:legacy:Function") == "alive"
    assert dead_status(graph, f"{v}:OrderDetail.get:Method") == "alive"
    assert dead_status(graph, f"{v}:unused_view:Function") == "dead"
    m = "shop/orders/models.py"
    assert dead_status(graph, f"{m}:Order:Class") == "alive"
    assert dead_status(graph, f"{m}:Order.__str__:Method") == "alive"
    assert dead_status(graph, f"{m}:Order.get_absolute_url:Method") == "alive"
    assert dead_status(graph, f"{m}:Order._never_used:Method") == "dead"
    mw = "shop/middleware.py"
    assert dead_status(graph, f"{mw}:TimingMiddleware:Class") == "alive"
    assert dead_status(graph, f"{mw}:TimingMiddleware.process_view:Method") == "alive"
    cmd = "shop/management/commands/close_orders.py"
    assert dead_status(graph, f"{cmd}:Command.handle:Method") == "alive"
    assert dead_status(graph, "shop/api.py:ProductViewSet.restock:Method") == "alive"


# ---------------------------------------------------------------------------------------------------------------
# Task queues, CLIs, test runners
# ---------------------------------------------------------------------------------------------------------------

MISC = {
    "shop/__init__.py": "",
    "shop/tasks.py": (
        "from celery import Celery, shared_task\n\n"
        'worker = Celery("shop")\n\n\n'
        "@worker.task(bind=True)\n"
        "def send_receipt(self, order_id):\n    return order_id\n\n\n"
        "@shared_task\n"
        "def nightly_cleanup():\n    return None\n"
    ),
    "shop/cli.py": (
        "import argparse\n\nimport typer\n\n"
        "app = typer.Typer()\n\n\n"
        "@app.command()\n"
        "def export():\n    return None\n\n\n"
        "@app.callback()\n"
        "def main_callback():\n    return None\n\n\n"
        "def report(args):\n    return args\n\n\n"
        "def never_wired(args):\n    return args\n\n\n"
        "def build_parser():\n"
        "    parser = argparse.ArgumentParser()\n"
        "    sub = parser.add_subparsers()\n"
        '    sub.add_parser("report").set_defaults(func=report)\n'
        "    return parser\n"
    ),
    "tests/__init__.py": "",
    "tests/conftest.py": "def pytest_configure(config):\n    return None\n",
    "tests/test_orders.py": (
        "import unittest\n\n\n"
        "class OrderTests(unittest.TestCase):\n"
        "    def setUp(self):\n        self.total = 1\n\n"
        "    def test_total(self):\n        assert self.total == 1\n"
    ),
}


def test_a_base_class_named_like_djangos_counts_only_when_it_is_djangos(tmp_path: Path) -> None:
    # A CLI library of its own (click is one) defines BaseCommand and subclasses it; the repository also uses Django,
    # so the Django rules run. Only a class whose base resolves to Django's BaseCommand is a management command.
    files = {
        "shop/cli.py": (
            "class BaseCommand:\n    def handle(self):\n        return None\n\n\n"
            "class Command(BaseCommand):\n    def handle(self):\n        return 1\n"
        ),
        "shop/management/commands/close_orders.py": DJANGO["shop/management/commands/close_orders.py"],
    }
    graph = build_python_graph(tmp_path, files)
    assert dead_status(graph, "shop/cli.py:Command.handle:Method") == "dead"
    assert dead_status(graph, "shop/cli.py:BaseCommand.handle:Method") == "dead"
    assert dead_status(graph, "shop/management/commands/close_orders.py:Command.handle:Method") == "alive"


def test_tasks_cli_commands_and_test_hooks_are_alive(tmp_path: Path) -> None:
    graph = build_python_graph(tmp_path, MISC)
    assert dead_status(graph, "shop/tasks.py:send_receipt:Function") == "alive"
    assert dead_status(graph, "shop/tasks.py:nightly_cleanup:Function") == "alive"
    assert dead_status(graph, "shop/cli.py:export:Function") == "alive"
    assert dead_status(graph, "shop/cli.py:main_callback:Function") == "alive"
    assert dead_status(graph, "shop/cli.py:report:Function") == "alive"
    assert dead_status(graph, "shop/cli.py:never_wired:Function") == "dead"
    assert dead_status(graph, "tests/conftest.py:pytest_configure:Function") == "alive"
    assert dead_status(graph, "tests/test_orders.py:OrderTests.setUp:Method") == "alive"
    assert dead_status(graph, "tests/test_orders.py:OrderTests.test_total:Method") == "alive"


def test_migrations_and_model_library_hooks_are_alive(tmp_path: Path) -> None:
    files = {
        "db/__init__.py": "",
        "db/env.py": "from alembic import context\n\n\ndef run_migrations_online():\n    return context\n",
        "db/versions/0001_create_orders.py": (
            "from alembic import op\n\n"
            'revision = "0001"\n\n\n'
            "def upgrade():\n    op.create_table('orders')\n\n\n"
            "def downgrade():\n    op.drop_table('orders')\n\n\n"
            "def _unused():\n    return op\n"
        ),
        "shop/__init__.py": "",
        "shop/schemas.py": (
            "from pydantic import BaseModel, field_validator\n\n\n"
            "class Checkout(BaseModel):\n"
            "    total: int\n\n"
            "    @field_validator('total')\n"
            "    @classmethod\n"
            "    def positive(cls, v):\n        return v\n"
        ),
    }
    graph = build_python_graph(tmp_path, files)
    v = "db/versions/0001_create_orders.py"
    assert dead_status(graph, f"{v}:upgrade:Function") == "alive"
    assert dead_status(graph, f"{v}:downgrade:Function") == "alive"
    assert dead_status(graph, f"{v}:_unused:Function") == "dead"
    assert dead_status(graph, "db/env.py:run_migrations_online:Function") == "alive"
    assert dead_status(graph, "shop/schemas.py:Checkout.positive:Method") == "alive"


# ---------------------------------------------------------------------------------------------------------------
# Config-defined conventions and plug-in selection
# ---------------------------------------------------------------------------------------------------------------


def test_config_plugin_adds_team_conventions(tmp_path: Path) -> None:
    files = {
        ".code-intel.toml": (
            "[dead_code]\n"
            'alive_decorators = ["@jobs.on_*"]\n'
            'alive_patterns = ["handle_*"]\n\n'
            "[[entry_points.decorators]]\n"
            'decorator = "@api_endpoint"\n'
            'method_kw = "method"\n'
        ),
        "shop/__init__.py": "",
        "shop/hooks.py": (
            "from shop import jobs\n\n\n"
            "@jobs.on_order_paid\n"
            "def notify(order):\n    return order\n\n\n"
            "def handle_refund(order):\n    return order\n\n\n"
            "def stale(order):\n    return order\n\n\n"
            '@api_endpoint("/checkout", method="post")\n'
            "def checkout(cart):\n    return cart\n"
        ),
        "shop/jobs.py": "def on_order_paid(fn):\n    return fn\n\n\ndef api_endpoint(path, method='GET'):\n    return lambda f: f\n",
    }
    graph = build_python_graph(tmp_path, files)
    assert dead_status(graph, "shop/hooks.py:notify:Function") == "alive"
    assert dead_status(graph, "shop/hooks.py:handle_refund:Function") == "alive"
    assert dead_status(graph, "shop/hooks.py:stale:Function") == "dead"
    assert _routes(graph)[("POST", "/checkout")] == {"shop/hooks.py:checkout:Function"}


def test_frameworks_enabled_and_disabled() -> None:
    ids = [p.id for p in load_frameworks({"frameworks": {"disabled": ["celery", "flask"]}})]
    assert "celery" not in ids and "flask" not in ids and "django" in ids and ids[-1] == "config"
    ids = [p.id for p in load_frameworks({"frameworks": {"enabled": ["django"]}})]
    assert ids == ["django", "config"]


def test_disabled_framework_adds_no_routes(tmp_path: Path) -> None:
    files = {**FLASK, ".code-intel.toml": '[frameworks]\ndisabled = ["flask"]\n'}
    graph = build_python_graph(tmp_path, files)
    assert not [n for n in graph.iter_nodes() if n.kind == NodeKind.ENDPOINT]


def test_a_failing_plugin_never_breaks_the_stage(tmp_path: Path) -> None:
    from code_intel.graph import KnowledgeGraph
    from pipeline.frameworks.stage import detect_framework_endpoints, framework_alive_roots

    class Broken:
        id = "broken"
        languages = frozenset({"python"})

        def applies(self, ctx):
            return True

        def endpoints(self, ctx):
            raise RuntimeError("boom")

        def alive(self, ctx):
            raise RuntimeError("boom")

        def decorator_rules(self):
            return []

    g = KnowledgeGraph()
    assert detect_framework_endpoints(g, [("", tmp_path)], plugins=[Broken()]) == 0
    assert framework_alive_roots(g, tmp_path, plugins=[Broken()]) == {}


# ---------------------------------------------------------------------------------------------------------------
# Canonical route paths
# ---------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "style", "want"),
    [
        ("/orders/{order_id}", "brace", "/orders/{order_id}"),
        ("/files/{path:path}", "brace", "/files/{path}"),
        ("/orders/<int:pk>/", "angle", "/orders/{pk}/"),
        ("orders/<slug>", "angle", "/orders/{slug}"),
        (r"^orders/(?P<pk>[0-9]+)/$", "regex", "/orders/{pk}/"),
        (r"^archive/(\d{4})/$", "regex", "/archive/{param}/"),
        ("/orders/:id", "colon", "/orders/{id}"),
        ("/orders/[id]", "bracket", "/orders/{id}"),
        ("/docs/[...slug]", "bracket", "/docs/{slug}"),
    ],
)
def test_canonical_paths(raw: str, style: str, want: str) -> None:
    assert routes.canonical(raw, style) == want


def test_join_and_match_key() -> None:
    assert routes.join("/api", "/orders", "") == "/api/orders"
    assert routes.join("/shop", "/") == "/shop/"
    assert routes.join("", "") == "/"
    assert routes.match_key("/orders/{pk}/") == routes.match_key("/orders/{order_id}") == "/orders/{}"


@pytest.mark.parametrize(
    ("line", "kept"),
    [
        ("typer.run(job)", True),
        ("fire.Fire(job)", True),
        ("cli.add_command(job)", True),
        ("cli.add_typer(job)", True),
        ("parser.set_defaults(verbose=1, func=job)", True),
        ("app = typer.Typer()\napp.command(name='job')(job)", True),
        ("app = App()\napp.command(name='job')(job)", False),  # an App of anything: Typer is not named in the file
    ],
)
def test_a_command_that_a_line_hands_to_the_cli_is_kept_by_it(tmp_path: Path, line: str, kept: bool) -> None:
    files = {"shop/__init__.py": "import typer\n", "shop/cli.py": f"def job():\n    return 1\n\n\n{line}\n"}
    graph = build_python_graph(tmp_path, files, dead_code=False)
    roots = framework_alive_roots(graph, tmp_path)
    assert roots == ({"shop/cli.py:job:Function": "alive_framework: cli: dispatched by the CLI (job)"} if kept else {})


def test_a_file_without_the_words_of_a_command_is_searched_for_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each pattern goes through every place of a file, and "fire" is in "firefox": 2 of 22 seconds in a project with large files."""
    asked: list[bytes] = []

    class Asked:
        def __init__(self, words: bytes) -> None:
            self.words = words

        def finditer(self, source: bytes) -> list[object]:
            asked.append(self.words)
            return []

    monkeypatch.setattr(CliPlugin, "_REFS", tuple((words, Asked(words)) for words, _ in CliPlugin._REFS))
    build_python_graph(tmp_path, {"a.py": "BROWSER = 'firefox'\ndef open_it():\n    return BROWSER\n", "b.py": "import typer\ntyper.run(max)\n"})
    assert asked == [b"typer.run("]
