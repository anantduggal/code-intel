"""Tests reach the code they run past the graph's plain calls: a route through a test client
(pipeline/frameworks/test_clients.py), a decorated function through ``__wrapped__`` (pipeline/frameworks/wrapped_calls.py).

The test gets a CALLS edge to the function, so callers and ``tests-for`` of it name the tests that run it.
Each test builds a small shop repo through the real pipeline (graph_fixture.build_python_graph).
"""

from __future__ import annotations

import json
from pathlib import Path
from textwrap import indent

import pytest
from click.testing import CliRunner

from code_intel.advanced.graphview import MemoryView
from code_intel.advanced.tests_for import select_tests
from code_intel.cli import cli
from code_intel.constants import MAY_RUN, EdgeType
from code_intel.tests.differential import Repo, build, load, stored_db_diff
from code_intel.tests.graph_fixture import build_graph, build_python_graph
from pipeline.frameworks.context import FrameworkCtx
from pipeline.frameworks.pynotes import PyFile, flask_link_names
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


FLASK_LINKS = {
    "requirements.txt": "flask\n",
    "shop.py": """from flask import Blueprint, Flask, url_for as build_url

app = Flask(__name__)
public = Blueprint("public", __name__)

@public.get("/open", endpoint="manual")
def get_manual():
    return "manual"

@public.get("/copy")
def landing():
    return "main"

@public.get("/relative")
def relative_view():
    return build_url(".manual")

app.register_blueprint(public)

@app.get("/links")
def links():
    return build_url("public.manual"), build_url("public.landing")

def shadow(build_url):
    return build_url("public.manual")

def dynamic(name):
    return build_url(name)

def relative():
    return build_url(".manual")
""",
    "other.py": """from flask import Blueprint, Flask, url_for

other = Flask(__name__)
same_name = Blueprint("public", __name__)

@same_name.get("/copy")
def landing():
    return "other"

other.register_blueprint(same_name)

@other.get("/foreign")
def foreign():
    return url_for("public.manual")
""",
    "lookalike.py": """def url_for(name):
    return name

def link():
    return url_for("public.manual")
""",
    "tests/test_shop.py": """from shop import app

def test_manual():
    return app.test_client().get("/open")
""",
}


def test_a_flask_url_reference_resolves_a_registered_name_without_calling_it(tmp_path: Path) -> None:
    graph = build_graph(tmp_path, FLASK_LINKS)
    found = {
        (edge.source_id, edge.target_id, edge.type)
        for edge in graph.iter_edges()
        if edge.target_id in {"shop.py:get_manual:Function", "shop.py:landing:Function", "other.py:landing:Function"}
        and edge.type in {EdgeType.CALLS, EdgeType.REFERENCES}
    }
    assert found == {
        ("shop.py:links:Function", "shop.py:get_manual:Function", EdgeType.REFERENCES),
        ("shop.py:links:Function", "shop.py:landing:Function", EdgeType.REFERENCES),
        ("shop.py:relative_view:Function", "shop.py:get_manual:Function", EdgeType.REFERENCES),
        ("tests/test_shop.py:test_manual:Function", "shop.py:get_manual:Function", EdgeType.CALLS),
    }
    result = CliRunner().invoke(
        cli,
        ["callers", "shop.py:get_manual:Function", "--repo", str(tmp_path / "repo"), "--db", str(tmp_path / "out" / "graph.db"), "--json"],
    )
    assert result.exit_code == 0, result.output
    stated = json.loads(result.output)
    assert {row["id"] for row in stated["references"]} == {"shop.py:links:Function", "shop.py:relative_view:Function"}
    assert {row["id"] for row in stated["callers"]} == {"tests/test_shop.py:test_manual:Function"}


def test_a_flask_view_can_use_its_app_name_even_when_a_test_app_uses_it(tmp_path: Path) -> None:
    graph = build_graph(
        tmp_path,
        {
            "app.py": """from flask import Flask, url_for

app = Flask(__name__)

@app.get("/")
def index():
    return "production"

@app.get("/link")
def link():
    return url_for("index")
""",
            "tests/test_app.py": """from flask import Flask

app = Flask(__name__)

@app.get("/")
def index():
    return "test"
""",
        },
    )
    assert {
        (edge.source_id, edge.target_id)
        for edge in graph.get_edges(EdgeType.REFERENCES)
        if (edge.metadata or {}).get("reference_kind") == "flask_url_for"
    } == {("app.py:link:Function", "app.py:index:Function")}


def test_an_update_drops_a_flask_reference_when_the_registered_name_changes(tmp_path: Path) -> None:
    repo = Repo(tmp_path / "repo")
    for path, text in FLASK_LINKS.items():
        repo.write(path, text)
    repo.commit("start")
    kept, fresh = (tmp_path / name / "graph.db" for name in ("kept", "fresh"))
    build(repo.path, kept, incremental=False)

    def references() -> set[str]:
        return {
            edge.target_id
            for edge in load(kept).get_edges(EdgeType.REFERENCES, source_id="shop.py:links:Function")
            if (edge.metadata or {}).get("reference_kind") == "flask_url_for"
        }

    assert references() == {"shop.py:get_manual:Function", "shop.py:landing:Function"}
    repo.write("shop.py", FLASK_LINKS["shop.py"].replace('endpoint="manual"', 'endpoint="guide"'))
    repo.commit("rename the registered endpoint")
    assert "Incremental:" in build(repo.path, kept, incremental=True)
    build(repo.path, fresh, incremental=False)
    assert references() == {"shop.py:landing:Function"}
    assert not stored_db_diff(kept, fresh)


def test_a_flask_factory_passes_its_app_to_a_blueprint_with_a_computed_path(tmp_path: Path) -> None:
    graph = build_graph(
        tmp_path,
        {
            "requirements.txt": "flask\n",
            "registry.py": 'from flask import Blueprint\nbp = Blueprint("shop", __name__)\n',
            "bridge.py": "from registry import bp\n",
            "shadowed.py": "from registry import bp\n\nclass Local:\n    def get(self, rule):\n        return lambda f: f\n\nbp = Local()\n",
            "local_views.py": 'from shadowed import bp\n\n@bp.get("/forged")\ndef forged():\n    return "local"\n',
            "views.py": """from flask import url_for
from bridge import bp

def scoped(rule):
    return "/org/<org>" + rule

@bp.get(scoped("/cart"))
def cart(org):
    return org

@bp.get(scoped("/link"))
def link(org):
    url_for("shop.forged")
    return url_for("shop.cart", org=org)

def install(app):
    app.register_blueprint(bp)
""",
            "factory.py": """from flask import Flask
import views

class Shop(Flask):
    pass

def create_app():
    app = Shop(__name__)
    views.install(app)
    return app
""",
        },
    )
    assert {
        (edge.source_id, edge.target_id)
        for edge in graph.get_edges(EdgeType.REFERENCES)
        if (edge.metadata or {}).get("reference_kind") == "flask_url_for"
    } == {("views.py:link:Function", "views.py:cart:Function")}


def test_flask_factory_local_imports_name_the_blueprints_used_to_build_urls(tmp_path: Path) -> None:
    graph = build_graph(
        tmp_path,
        {
            "app/__init__.py": """
def create_app():
    from flask import Flask
    from . import auth as auth_views, blog
    app = Flask(__name__)
    app.register_blueprint(auth_views.bp)
    app.register_blueprint(blog.bp)
    return app

def other_app():
    from flask import Flask
    from . import auth as views
    views = object()
    app = Flask(__name__)
    app.register_blueprint(views.bp, name="shadowed")
    return app
""",
            "app/auth.py": """
from flask import Blueprint

bp = Blueprint("auth", __name__)

@bp.route("/login")
def login():
    return "login"

@bp.route("/register")
def register():
    from flask import url_for as make_url
    return make_url("auth.login")

@bp.route("/switch")
def switch():
    from flask import url_for
    url_for = lambda endpoint: endpoint
    return url_for("auth.login")

@bp.route("/pick")
def pick(use_custom):
    from flask import url_for
    if use_custom:
        from custom import url_for
    return url_for("auth.login")
""",
            "app/blog.py": """
from flask import Blueprint, url_for

bp = Blueprint("blog", __name__)

@bp.route("/")
def index():
    return "index"

@bp.route("/write")
def write():
    return url_for("blog.index")

@bp.route("/edit")
def edit():
    return url_for("blog.index")

@bp.route("/signin")
def signin():
    return url_for("auth.login")

@bp.route("/join")
def join():
    return url_for("auth.register")

def fake():
    return url_for("shadowed.login")
""",
        },
    )
    assert {
        (edge.source_id, edge.target_id)
        for edge in graph.get_edges(EdgeType.REFERENCES)
        if (edge.metadata or {}).get("reference_kind") == "flask_url_for"
    } == {
        ("app/auth.py:register:Function", "app/auth.py:login:Function"),
        ("app/blog.py:write:Function", "app/blog.py:index:Function"),
        ("app/blog.py:edit:Function", "app/blog.py:index:Function"),
        ("app/blog.py:signin:Function", "app/auth.py:login:Function"),
        ("app/blog.py:join:Function", "app/auth.py:register:Function"),
    }


@pytest.mark.parametrize(
    ("module", "factory", "registers_auth"),
    [
        (
            "from . import auth\ndef reg(app, auth):\n    app.register_blueprint(auth.bp)",
            "from . import blog\nreg(app, blog)",
            False,
        ),
        ("from . import auth", "from . import blog\ndef reg(auth):\n    app.register_blueprint(auth.bp)\nreg(blog)", False),
        ("", "def reg():\n    from . import auth\n    app.register_blueprint(auth.bp)\nreg()", True),
        ("", "from . import auth\ndef reg():\n    from . import blog as auth\n    app.register_blueprint(auth.bp)\nreg()", False),
        ("", "from . import auth, blog\ndef reg():\n    auth = blog\n    app.register_blueprint(auth.bp)\nreg()", False),
        ("", "from . import auth\ndef reg():\n    app.register_blueprint(auth.bp)\nreg()", True),
    ],
    ids=("module-helper", "nested-param", "nested-import", "nested-import-shadows", "nested-local-shadows", "closure"),
)
def test_flask_blueprint_registration_uses_its_lexical_scope(tmp_path: Path, module: str, factory: str, registers_auth: bool) -> None:
    blueprint = """
from flask import Blueprint

bp = Blueprint({name!r}, __name__)

@bp.route("/login")
def login():
    return "login"
"""
    graph = build_graph(
        tmp_path,
        {
            "shop/__init__.py": (
                f"from flask import Flask\n{module}\n\ndef create_app():\n    app = Flask(__name__)\n"
                f"{indent(factory, '    ')}\n    return app\n"
            ),
            "shop/auth.py": blueprint.format(name="auth"),
            "shop/blog.py": blueprint.format(name="blog"),
            "shop/site.py": """
from flask import url_for
from .auth import bp

@bp.route("/go")
def go():
    return url_for("auth.login")
""",
        },
    )
    edges = {
        (edge.source_id, edge.target_id)
        for edge in graph.get_edges(EdgeType.REFERENCES)
        if (edge.metadata or {}).get("reference_kind") == "flask_url_for"
    }
    assert edges == ({("shop/site.py:go:Function", "shop/auth.py:login:Function")} if registers_auth else set())


def test_a_nested_url_builder_uses_its_own_binding_and_keeps_the_enclosing_symbol(tmp_path: Path) -> None:
    graph = build_graph(
        tmp_path,
        {
            "app.py": """
from flask import Flask
app = Flask(__name__)

@app.route("/login")
def login():
    return "login"
""",
            "views.py": """
from flask import url_for
from app import app

@app.get("/assigned")
def assigned():
    def inner():
        url_for = str
        return url_for("login")
    return inner()

@app.get("/parameter")
def parameter():
    def inner(url_for):
        return url_for("login")
    return inner(str)

@app.get("/closure")
def closure():
    def inner():
        return url_for("login")
    return inner()

@app.get("/shadow_lambda")
def shadow_lambda():
    return (lambda url_for: url_for("login"))(str)

@app.get("/plain_lambda")
def plain_lambda():
    return (lambda: url_for("login"))()

@app.get("/lambda_default")
def lambda_default():
    return (lambda url_for=url_for("login"): url_for)()

@app.get("/nested_default")
def nested_default():
    def inner(url_for=url_for("login")):
        return url_for
    return inner()

@app.get("/default")
def direct_default(url_for=url_for("login")):
    return url_for

@app.get("/local_import")
def local_import():
    def inner():
        from flask import url_for as build_url
        return build_url("login")
    return inner()
""",
        },
    )
    edges = {
        (edge.source_id, edge.target_id)
        for edge in graph.get_edges(EdgeType.REFERENCES)
        if (edge.metadata or {}).get("reference_kind") == "flask_url_for"
    }
    assert edges == {
        ("views.py:plain_lambda:Function", "app.py:login:Function"),
        ("views.py:lambda_default:Function", "app.py:login:Function"),
        ("views.py:nested_default:Function", "app.py:login:Function"),
    }


@pytest.mark.parametrize(("distribution", "expected"), [("Flask", True), ("shop-tools", False)])
def test_a_local_flask_package_must_belong_to_the_flask_distribution(tmp_path: Path, distribution: str, expected: bool) -> None:
    graph = build_graph(
        tmp_path,
        {
            "pyproject.toml": f'[project]\nname = "{distribution}"\nversion = "1"\n',
            "src/flask/__init__.py": """
class Flask:
    def register_blueprint(self, blueprint):
        pass

class Blueprint:
    def route(self, path):
        return lambda fn: fn

def url_for(endpoint):
    return endpoint
""",
            "examples/shop/__init__.py": """
from flask import Flask

def create_app():
    from . import auth
    app = Flask(__name__)
    app.register_blueprint(auth.bp)
    return app
""",
            "examples/shop/auth.py": """
from flask import Blueprint, url_for

bp = Blueprint("auth", __name__)

@bp.route("/login")
def login():
    return "login"

@bp.route("/next")
def next_page():
    return url_for("auth.login")
""",
        },
    )
    edges = {
        (e.source_id, e.target_id)
        for e in graph.get_edges(EdgeType.REFERENCES)
        if (e.metadata or {}).get("reference_kind") == "flask_url_for"
    }
    assert edges == ({("examples/shop/auth.py:next_page:Function", "examples/shop/auth.py:login:Function")} if expected else set())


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


@pytest.mark.parametrize(
    ("second", "option"),
    [("second.py", ""), ("tests/test_app.py", ""), ("second.py", ', name="store"')],
)
def test_a_view_on_two_apps_links_only_the_shared_target(tmp_path: Path, second: str, option: str) -> None:
    app = "from flask import Flask\nfrom views import bp\napp = Flask(__name__)\napp.register_blueprint(bp{})\n"
    graph = build_graph(
        tmp_path,
        {
            "factory.py": app.format(""),
            second: app.format(option),
            "views.py": """from flask import Blueprint, url_for
bp = Blueprint("shop", __name__)

@bp.route("/cart")
def cart():
    return url_for(".done")

@bp.route("/done")
def done():
    return "ok"

def letter():
    return url_for("shop.cart")
""",
        },
    )
    assert [
        (e.source_id, e.target_id, e.confidence)
        for e in graph.get_edges(EdgeType.REFERENCES)
        if (e.metadata or {}).get("reference_kind") == "flask_url_for"
    ] == [("views.py:cart:Function", "views.py:done:Function", 1.0)]


@pytest.mark.parametrize("other", ["", '@b.route("/done", endpoint="done")\ndef another(): return "other"'])
def test_each_flask_mount_must_resolve_the_relative_name_to_the_same_view(tmp_path: Path, other: str) -> None:
    graph = build_graph(
        tmp_path,
        {
            "site.py": f"""from flask import Blueprint, Flask, url_for
a = Blueprint("a", __name__)
b = Blueprint("b", __name__)

@a.route("/cart")
@b.route("/cart")
def cart():
    return url_for(".done")

@a.route("/done")
def done():
    return "ok"

{other}

app = Flask(__name__)
app.register_blueprint(a)
app.register_blueprint(b)
""",
        },
    )
    assert not any(
        edge.metadata and edge.metadata.get("reference_kind") == "flask_url_for" for edge in graph.get_edges(EdgeType.REFERENCES)
    )


def test_flask_ignores_unrelated_literal_calls_and_assignments_before_reading_scopes(tmp_path: Path) -> None:
    graph = build_graph(
        tmp_path,
        {
            "app.py": """from flask import Flask, url_for as link
app = Flask(__name__)

@app.get("/")
def index():
    return link("index")

def unrelated():
    value = str("index")
    return value
""",
        },
    )
    file = graph.get_node("app.py:app.py:File")
    assert file and file.metadata
    notes = file.metadata["framework_notes"]
    for key, note in notes.items():
        if "flask" in key:
            assert "unrelated" not in [row[0] for row in note.get("scopes", ())]
    assert any(e.metadata and e.metadata.get("reference_kind") == "flask_url_for" for e in graph.get_edges(EdgeType.REFERENCES))


def test_a_flask_reexport_is_resolved_again_when_only_the_bridge_changes(tmp_path: Path) -> None:
    repo = Repo(tmp_path / "shop")
    repo.write("registry.py", 'from flask import Blueprint\nbp = Blueprint("shop", __name__)\n')
    repo.write("app.py", "from flask import Flask\nfrom registry import bp\napp = Flask(__name__)\napp.register_blueprint(bp)\n")
    repo.write(
        "consumer.py",
        """from bridge import bp, indirect
from flask import url_for as direct

@bp.route("/")
def cart():
    return "cart"

@bp.get("/good")
def good():
    return direct("shop.cart")

@bp.get("/unknown")
def unknown():
    return indirect("shop.cart")
""",
    )
    first = "from registry import bp\nfrom flask import url_for as indirect\n"
    kept = tmp_path / "kept" / "graph.db"
    for step, bridge in enumerate((first, "bp = object()\ndef indirect(name): return name\n", first)):
        repo.write("bridge.py", bridge)
        repo.commit(f"bridge {step}")
        result = build(repo.path, kept, incremental=bool(step))
        if step:
            assert "Incremental:" in result
        fresh = tmp_path / str(step) / "graph.db"
        build(repo.path, fresh, incremental=False)
        assert not stored_db_diff(kept, fresh)
        assert {
            edge.source_id
            for edge in load(kept).get_edges(EdgeType.REFERENCES)
            if edge.metadata and edge.metadata.get("reference_kind") == "flask_url_for"
        } == ({"consumer.py:good:Function"} if step != 1 else set())


@pytest.mark.parametrize(
    ("registration", "expected"),
    [
        ("app.register_blueprint(views.bp)", {"item"}),
        ("views.install(app)", {"item"}),
        ("app = object()\napp.register_blueprint(views.bp)", set()),
    ],
)
def test_an_inner_flask_factory_owns_its_app(tmp_path: Path, registration: str, expected: set[str]) -> None:
    graph = build_graph(
        tmp_path,
        {
            "views.py": """from flask import Blueprint, url_for
bp = Blueprint("shop", __name__)

@bp.get("/")
def item():
    return "item"

@bp.get("/home")
def home():
    return url_for("shop.item")

"""
            + ("def install(app):\n    app.register_blueprint(bp)\n" if "install" in registration else ""),
            "factory.py": f"""from flask import Flask
import views

def outer():
    def create():
        app = Flask(__name__)
{indent(registration, "        ")}
        return app
    return create()
""",
        },
    )
    assert {
        (edge.source_id, edge.target_id)
        for edge in graph.get_edges(EdgeType.REFERENCES)
        if edge.metadata and edge.metadata.get("reference_kind") == "flask_url_for"
    } == {("views.py:home:Function", f"views.py:{name}:Function") for name in expected}


def test_sibling_flask_factories_do_not_share_their_local_app(tmp_path: Path) -> None:
    graph = build_graph(
        tmp_path,
        {
            "shop.py": """from flask import Blueprint, Flask, url_for
a = Blueprint("first", __name__)
b = Blueprint("second", __name__)

@a.get("/")
def first():
    return url_for("first.first"), url_for("second.second")

@b.get("/")
def second():
    return url_for("second.second"), url_for("first.first")

def outer():
    def create_a():
        app = Flask(__name__)
        app.register_blueprint(a)
        return app
    def create_b():
        app = Flask(__name__)
        app.register_blueprint(b)
        return app
    return create_a(), create_b()
""",
        },
    )
    assert {
        (edge.source_id, edge.target_id)
        for edge in graph.get_edges(EdgeType.REFERENCES)
        if edge.metadata and edge.metadata.get("reference_kind") == "flask_url_for"
    } == {(f"shop.py:{name}:Function", f"shop.py:{name}:Function") for name in ("first", "second")}


@pytest.mark.parametrize("depth", [0, 1, 2])
def test_a_nested_app_rule_uses_the_same_owner_as_a_blueprint(tmp_path: Path, depth: int) -> None:
    factory = """def create():
    app = Flask(__name__)
    app.register_blueprint(bp)
    app.add_url_rule("/page", endpoint="page", view_func=page)
    return app
"""
    for wrapper, inner in (("middle", "create"), ("outer", "middle"))[:depth]:
        factory = f"def {wrapper}():\n{indent(factory, '    ')}    return {inner}()\n"
    graph = build_graph(
        tmp_path,
        {
            "app.py": """from flask import Blueprint, Flask, url_for
bp = Blueprint("shop", __name__)

@bp.get("/bp")
def item():
    return "item"

def page():
    return "page"

@bp.get("/home")
def home():
    return url_for("shop.item"), url_for("page")

"""
            + factory,
        },
    )
    assert {
        edge.target_id
        for edge in graph.get_edges(EdgeType.REFERENCES, source_id="app.py:home:Function")
        if edge.metadata and edge.metadata.get("reference_kind") == "flask_url_for"
    } == {"app.py:item:Function", "app.py:page:Function"}


def test_flask_decoration_read_skips_unrelated_get_calls() -> None:
    source = b"@cache\ndef name(row):\n    return row.get('name')\n"
    assert flask_link_names(PyFile("users.py", source, lambda: pytest.fail("unrelated file parsed"))) == {}


@pytest.mark.parametrize("head", ["café . get", "café.\\\n    get"])
def test_flask_decoration_read_keeps_dotted_verbs(tmp_path: Path, head: str) -> None:
    graph = build_graph(
        tmp_path,
        {
            "app.py": f"""from flask import Flask, url_for
café = Flask(__name__)

@{head}("/", endpoint="front")
def home():
    return url_for("front")
"""
        },
    )
    assert any(
        e.metadata and e.metadata.get("reference_kind") == "flask_url_for" and e.target_id == "app.py:home:Function"
        for e in graph.get_edges(EdgeType.REFERENCES)
    )


@pytest.mark.parametrize(
    ("setup", "receiver", "expected"),
    [
        ("from flask import Flask\napp = Flask(__name__)", "app", "admin/app.py:index:Function"),
        ("from admin.base import Site\napp = Site(__name__)", "app", None),
        ("from admin.base import Site\napp = Site(__name__)  # Flask", "app", "admin/app.py:index:Function"),
        ("from admin.base import create_app\napp = create_app()", "app", None),
        ("import connexion\napp = connexion.FlaskApp(__name__).app", "app", None),
        ("from apiflask import APIFlask\napp = APIFlask(__name__)", "app", None),
        ('from flask_smorest import Blueprint\napp = Blueprint("admin", __name__)', "app", None),
        ("def add(app):", "app", None),
        ("from admin.base import external as app", "app", None),
        ("from admin.base import Site", "Site.app", None),
        ("from admin.base import extension", "extension.app", None),
    ],
)
@pytest.mark.parametrize("helper", [False, True])
def test_only_a_proven_active_app_can_send_a_link_to_a_view(
    tmp_path: Path, setup: str, receiver: str, expected: str | None, helper: bool
) -> None:
    views = f"""@{receiver}.route("/")
def index():
    return "admin"

@{receiver}.route("/home")
def home():
    return url_for("index")
"""
    if helper:
        views = views.replace(f'@{receiver}.route("/home")\n', "")
        expected = None
    if setup.endswith(":"):
        views = indent(views, "    ")
    graph = build_graph(
        tmp_path,
        {
            "shop/app.py": 'from flask import Flask\napp = Flask(__name__)\n@app.route("/")\ndef index(): return "shop"\n',
            "admin/__init__.py": "",
            "admin/base.py": """from flask import Flask
from apiflask import APIFlask
class Site(Flask):
    app = APIFlask(__name__)
def create_app():
    return Flask(__name__)
external = APIFlask(__name__)
extension = Site
""",
            "admin/app.py": f"from flask import url_for\n{setup}\n{views}",
        },
    )
    targets = {e.target_id for e in graph.get_edges(EdgeType.REFERENCES) if (e.metadata or {}).get("reference_kind") == "flask_url_for"}
    assert targets == ({expected} if expected else set())


@pytest.mark.parametrize(
    "extra",
    [
        'KEY = "index"\n@app.route("/", endpoint=KEY)\ndef index(): return "admin"',
        'from external import index\napp.add_url_rule("/", view_func=index)',
    ],
)
def test_an_unplaced_helper_does_not_inherit_another_app(tmp_path: Path, extra: str) -> None:
    graph = build_graph(
        tmp_path,
        {
            "shop.py": 'from flask import Flask\napp = Flask(__name__)\n@app.route("/")\ndef index(): return "shop"\n',
            "make.py": "from flask import Flask\ndef create_app(): return Flask(__name__)\n",
            "admin.py": f'from flask import url_for\nfrom make import create_app\napp = create_app()\n{extra}\ndef home(): return url_for("index")\n',
        },
    )
    assert not any((e.metadata or {}).get("reference_kind") == "flask_url_for" for e in graph.get_edges(EdgeType.REFERENCES))


@pytest.mark.parametrize(
    "change",
    [
        "with b.app_context():",
        'with b.test_request_context("/"):',
        "with b.test_client() as client:",
        "called",
        "conditional",
        "unknown mount",
        "missing target",
    ],
)
def test_active_app_must_be_proven_for_every_registration(tmp_path: Path, change: str) -> None:
    target = '@a.route("/shop")\ndef index(): return "shop"'
    if change == "conditional":
        target = """def one(): return "shop"
def two(): return "other"
if flag:
    a.add_url_rule("/first", "index", one)
else:
    a.add_url_rule("/second", "".join(["in","dex"]), two)"""
    body = 'return url_for("index")'
    if change.startswith("with"):
        body = change + "\n    " + body
    other = {
        "called": '@b.route("/admin", endpoint="index")\ndef admin(): return "admin"\n@b.route("/other")\ndef other(): return first()',
        "unknown mount": "external.register_blueprint(bp)",
        "missing target": "b.register_blueprint(bp)",
    }.get(change, "")
    graph = build_graph(
        tmp_path,
        {
            "app.py": f"""from flask import Flask, Blueprint, url_for
a = Flask(__name__)
b = Flask(__name__)
bp = Blueprint("source", __name__)
{target}

@bp.route("/first")
def first():
{indent(body, "    ")}

a.register_blueprint(bp)
{other}
"""
        },
    )
    assert [e.confidence for e in graph.get_edges(EdgeType.REFERENCES) if (e.metadata or {}).get("reference_kind") == "flask_url_for"] == (
        [MAY_RUN] if change == "unknown mount" else []
    )


def test_hooks_and_decorators_are_not_views(tmp_path: Path) -> None:
    graph = build_graph(
        tmp_path,
        {
            "app.py": """from flask import Flask, url_for
from functools import wraps
app = Flask(__name__)

def require_user(view):
    @wraps(view)
    def wrapped():
        return url_for("index")
    return wrapped

@app.get("/")
@require_user
def index(): pass

@app.before_request
def prepare(): return url_for("index")

@app.errorhandler(404)
def missing(error): return url_for("index")

def helper(): return url_for("index")
"""
        },
    )
    assert not any((e.metadata or {}).get("reference_kind") == "flask_url_for" for e in graph.get_edges(EdgeType.REFERENCES))


@pytest.mark.parametrize(
    "action", ['ctx = b.test_request_context("/admin")', "ctx = b.app_context()", "ctx = b.request_context(env)", "ctx.push()"]
)
def test_explicit_context_changes_rule_out_the_whole_view(tmp_path: Path, action: str) -> None:
    graph = build_graph(
        tmp_path,
        {
            "app.py": f"""from flask import Flask, url_for
a = Flask("shop")
b = Flask("admin")
@a.get("/shop")
def index(): pass
@b.get("/admin", endpoint="index")
def other(): pass
@a.get("/home")
def home(ctx, env):
    {action}
    try:
        return url_for("index")
    finally:
        ctx.pop()
"""
        },
    )
    assert not any((e.metadata or {}).get("reference_kind") == "flask_url_for" for e in graph.get_edges(EdgeType.REFERENCES))


@pytest.mark.parametrize(
    ("mount", "confidence"),
    [
        ("", 1.0),
        ("admin.register_blueprint(bp)", None),
        ("shared = bp\nadmin.register_blueprint(shared)", MAY_RUN),
        ("admin.register_blueprint(load())", MAY_RUN),
        ("separate", MAY_RUN),
        ("create_app().register_blueprint(bp)", MAY_RUN),
        ("for item in routes:\n    admin.register_blueprint(item)", MAY_RUN),
    ],
)
def test_an_unread_mount_is_possible_in_callers(tmp_path: Path, mount: str, confidence: float | None) -> None:
    separate = {"other.py": "get_app().register_blueprint(make())"} if mount == "separate" else {}
    build_graph(
        tmp_path,
        {
            **separate,
            "app.py": f"""from flask import Blueprint, Flask, url_for
app = Flask("shop")
admin = Flask("admin")
@app.get("/shop")
def index(): return "shop"
@admin.get("/admin", endpoint="index")
def dashboard(): return "admin"
bp = Blueprint("common", __name__)
@bp.get("/home")
def home(): return url_for("index")
app.register_blueprint(bp)
{"" if separate else mount}
""",
        },
    )
    result = CliRunner().invoke(
        cli, ["callers", "app.py:index:Function", "--repo", str(tmp_path / "repo"), "--db", str(tmp_path / "out" / "graph.db"), "--json"]
    )
    assert result.exit_code == 0, result.output
    assert [row["confidence"] for row in json.loads(result.output)["references"] if row["id"] == "app.py:home:Function"] == (
        [] if confidence is None else [confidence]
    )


@pytest.mark.parametrize("direct", [False, True])
def test_client_dispatch_is_not_a_direct_call_to_the_view(tmp_path: Path, direct: bool) -> None:
    graph = build_graph(
        tmp_path,
        {
            "views.py": """from flask import Blueprint, Flask, url_for
bp = Blueprint("shop", __name__)
@bp.get("/")
def index(): return "shop"
@bp.get("/home")
def home(): return url_for("shop.index")
app = Flask(__name__)
app.register_blueprint(bp)
""",
            "tests/test_shop.py": """from flask import Flask
from views import bp, home
def test_home():
    app = Flask(__name__)
    app.register_blueprint(bp)
    assert app.test_client().get("/home").status_code == 200
"""
            + ("    home()\n" if direct else ""),
        },
    )
    assert any(e.target_id == "views.py:home:Function" for e in graph.get_edges(EdgeType.CALLS))
    assert [e.confidence for e in graph.get_edges(EdgeType.REFERENCES) if (e.metadata or {}).get("reference_kind") == "flask_url_for"] == (
        [] if direct else [1.0]
    )
