"""What a Python file says of routes and requests is noted with it: an update reads the changed files alone (pipeline/frameworks/pynotes.py)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from code_intel.tests.differential import Repo, build, stored_db_diff
from pipeline.frameworks import context, pynotes
from pipeline.frameworks.context import FrameworkCtx

SHOP = {
    "shop/__init__.py": "",
    "shop/settings.py": 'API = "/api"\nBASE = f"{API}/v1"\n\n\nclass Settings:\n    prefix: str = "/set"\n\n\nsettings = Settings()\n',
    "shop/orders.py": (
        "from fastapi import APIRouter\n\nfrom shop.settings import settings\n\nrouter = APIRouter(prefix=settings.prefix)\n\n\n"
        '@router.get("/orders/{order}", response_model=dict)\ndef get_order(order: int):\n    return {}\n\n\n'
        '@router.post("/orders")\ndef add_order():\n    return {}\n'
    ),
    "shop/app.py": (
        "from fastapi import FastAPI\n\nfrom shop import orders\nfrom shop.settings import BASE\n\napp = FastAPI()\n"
        "app.include_router(orders.router, prefix=BASE)\n"
    ),
    "shop/admin.py": (
        "from fastapi import APIRouter, FastAPI\n\n\nclass Admin(APIRouter):\n    def __init__(self, prefix: str = \"/admin\", **more):\n"
        '        super().__init__(prefix=prefix, **more)\n        self.owner = more\n\n\nadmin = Admin(prefix="/staff")\n\n\n'
        "def add(app: FastAPI, first=admin):\n    app.include_router(router=first)\n\n\nshown = admin\n"
    ),
    "shop/pages.py": (
        "import functools\n\nfrom flask import Blueprint, Flask\nfrom flask.views import MethodView\n\n"
        'pages = Blueprint("pages", __name__, url_prefix="/pages")\n\n\ndef signed(view):\n    @functools.wraps(view)\n'
        "    def run(*args):\n        return view(*args)\n\n    return run\n\n\n"
        '@pages.route("/home", methods=["GET", "POST"])\n@signed\ndef home():\n    return ""\n\n\n'
        'class Cart(MethodView):\n    def get(self):\n        return ""\n\n\n'
        'def create_app():\n    app = Flask(__name__)\n    app.register_blueprint(pages)\n    app.add_url_rule("/cart", view_func=Cart.as_view("cart"))\n'
        "    return app\n"
    ),
    "shop/feed.py": (
        "from starlette.routing import Mount, Route, WebSocketRoute\n\n\ndef feed(request):\n    return None\n\n\n"
        'inner = [Route("/feed", feed, methods=["GET"]), WebSocketRoute("/live", feed)]\nroutes = [Mount("/news", routes=inner)]\n'
    ),
    "site/__init__.py": "",
    "site/urls.py": (
        "from django.urls import include, path, re_path\nfrom rest_framework.routers import DefaultRouter\n\nfrom site import views\n\n"
        'app_name = "site"\nrouter = DefaultRouter()\nrouter.register("bills", views.BillSet)\n\nurlpatterns = [\n'
        '    path("bill/<int:bill>/", views.bill, name="bill"),\n    re_path(r"^old/$", views.Old.as_view()),\n'
        '    path("in/", include([path("deep/", views.bill)])),\n    path("sub/", include("site.sub")),\n    path("rest/", include(router.urls)),\n]\n'
    ),
    "site/sub.py": 'from django.urls import path\n\nfrom site import views\n\nurlpatterns = [path("leaf/", views.bill)]\n',
    "site/views.py": (
        "from django.views import View\nfrom rest_framework.decorators import action\nfrom rest_framework.viewsets import ModelViewSet\n\n\n"
        "def bill(request, bill=0):\n    return None\n\n\nclass Old(View):\n    def get(self, request):\n        return None\n\n\n"
        'class BillSet(ModelViewSet):\n    @action(detail=True, methods=["post"], url_path="pay")\n    def pay(self, request):\n        return None\n'
    ),
    "site/settings.py": 'ROOT_URLCONF = "site.urls"\nMIDDLEWARE = ["site.views.bill"]\n',
    "tests/test_shop.py": (
        "from fastapi.testclient import TestClient\n\nfrom shop.app import app\nfrom shop.pages import home\nfrom shop.settings import BASE\n\n"
        "client = TestClient(app)\nraw_home = home.__wrapped__\n\n\ndef plain(view):\n    return view.__wrapped__\n\n\n"
        'def test_order():\n    order = 7\n    client.get(f"{BASE}/set/orders/{order}")\n\n\n'
        'def test_added():\n    path = BASE + "/set/orders"\n    with TestClient(app) as shop:\n        shop.post(path)\n\n\n'
        'def test_home():\n    raw_home()\n\n\ndef test_home_again():\n    plain(home)()\n\n\ndef test_bill(client):\n    client.get(reverse("site:bill"))\n'
    ),
}  # fmt: skip
READERS = (
    pynotes.web, pynotes.values, pynotes.class_values, pynotes.view_actions, pynotes.decorated,
    pynotes.inits, pynotes.parameters, pynotes.same_as, pynotes.handed, pynotes.returns,
)  # fmt: skip


def _context(root: Path, files: dict[str, str]) -> FrameworkCtx:
    graph = KnowledgeGraph()
    for path, text in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)
        graph.add_node(Node(f"{path}:{Path(path).name}:File", Path(path).name, NodeKind.FILE, path))
    return FrameworkCtx(graph, [("", root)])


@pytest.mark.parametrize("path", SHOP)
def test_a_file_alone_gives_the_note_that_it_gives_in_its_project(tmp_path: Path, path: str) -> None:
    """So a note never holds an answer that another file, a setting or the graph gave, and nothing makes it old but the file."""
    alone, among = _context(tmp_path / "alone", {path: SHOP[path]}), _context(tmp_path / "shop", SHOP)
    for read in READERS:
        note = among.note(path, read)
        assert note == alone.note(path, read)
        assert json.loads(json.dumps(note)) == note  # what the database gives back


def test_every_finder_reads_something_of_the_project(tmp_path: Path) -> None:
    ctx = _context(tmp_path, SHOP)
    found = [ctx.note(path, pynotes.web) for path in SHOP]
    assert {
        finder: set().union(*(note.get(finder, {}) if finder != "requests" else set() for note in found)) for finder in pynotes._FINDERS
    } == {
        "fastapi": {"objects", "mounts", "routes", "made"},
        "flask": {"objects", "mounts", "routes", "rules"},
        "starlette": {"routes", "mounts"},
        "django": {"urls", "app_name", "roots", "named", "routers", "registered"},
        "requests": set(),
        "unwraps": {"lines", "names", "calls"},
    }
    assert len(ctx.note("tests/test_shop.py", pynotes.web)["requests"]) == 3
    assert ctx.note("site/views.py", pynotes.view_actions) and ctx.note("shop/orders.py", pynotes.decorated)


def test_a_reader_from_outside_with_a_name_of_ours_has_notes_of_its_own(tmp_path: Path) -> None:
    def web(file: pynotes.PyFile) -> int:
        return len(file.source)

    ctx = _context(tmp_path, SHOP)
    ours = ctx.note("shop/orders.py", pynotes.web)
    assert ctx.note("shop/orders.py", web) == len(SHOP["shop/orders.py"])
    ctx.keep_notes()
    later = FrameworkCtx(ctx.graph, [("", tmp_path)])
    assert (later.note("shop/orders.py", pynotes.web), later.note("shop/orders.py", web)) == (ours, len(SHOP["shop/orders.py"]))


@pytest.fixture
def parsed(monkeypatch: pytest.MonkeyPatch) -> list[bytes]:
    """The Python texts that the framework stage parses."""
    out: list[bytes] = []
    real = context._parser

    class Counting:
        def parse(self, source: bytes):
            out.append(source)
            parser = real("python")
            assert parser is not None
            return parser.parse(source)

    monkeypatch.setattr(context, "_parser", lambda language: Counting() if language == "python" else real(language))
    return out


def _told(db: Path) -> set[tuple[str, str]]:
    """The routes with their handlers, and the tests with the handlers that they reach."""
    from code_intel.db import GraphStore

    store = GraphStore(db)
    store.init_db(read_only=True)
    try:
        links = store.query(f"SELECT source_id, target_id FROM CodeRelation WHERE type IN ('{EdgeType.ROUTES_TO}', '{EdgeType.CALLS}')")
    finally:
        store.close()
    return {
        (source.replace("endpoint:", ""), target.split(":")[1]) for source, target in links if "endpoint:" in source or "test_" in source
    }


EDITS = {
    "a comment": {"shop/feed.py": SHOP["shop/feed.py"] + "\n# more\n"},
    "a prefix that a constant gives": {"shop/settings.py": SHOP["shop/settings.py"].replace('"/api"', '"/next"')},
    "a prefix that a class gives": {"shop/settings.py": SHOP["shop/settings.py"].replace('"/set"', '"/gone"')},
    "a prefix where it is mounted": {"shop/app.py": SHOP["shop/app.py"].replace("prefix=BASE", 'prefix="/api/v2"')},
    "a route that goes": {"shop/orders.py": SHOP["shop/orders.py"].partition("@router.post")[0]},
    "a handler with another name": {"shop/orders.py": SHOP["shop/orders.py"].replace("get_order", "read_order")},
    "a test that goes": {"tests/test_shop.py": SHOP["tests/test_shop.py"].partition("def test_added")[0]},
    "a mount that no longer names the list": {"shop/feed.py": SHOP["shop/feed.py"].replace("routes=inner", "routes=[]")},
    "an include elsewhere": {"site/urls.py": SHOP["site/urls.py"].replace('"sub/"', '"below/"')},
    "an action with another path": {"site/views.py": SHOP["site/views.py"].replace('"pay"', '"settle"')},
    "a helper that no longer unwraps": {"tests/test_shop.py": SHOP["tests/test_shop.py"].replace("return view.__wrapped__", "return view")},
}


@pytest.mark.parametrize("edit", EDITS)
def test_an_update_reads_the_changed_file_alone_and_gives_what_a_build_gives(tmp_path: Path, parsed: list[bytes], edit: str) -> None:
    repo = Repo(tmp_path / "repo")
    for path, text in SHOP.items():
        repo.write(path, text)
    repo.commit("before")
    db, fresh = tmp_path / "db" / "graph.db", tmp_path / "fresh" / "graph.db"
    build(repo.path, db, incremental=False)
    before = _told(db)
    assert {("GET:/api/v1/set/orders/{order}", "get_order"), ("tests/test_shop.py:test_order:Function", "get_order")} <= before
    parsed.clear()
    for path, text in EDITS[edit].items():
        repo.write(path, text)
    repo.commit("after")
    build(repo.path, db, incremental=True)
    assert set(parsed) <= {text.encode() for text in EDITS[edit].values()}
    build(repo.path, fresh, incremental=False)
    assert stored_db_diff(db, fresh) == ""
    assert (_told(db) == before) == (edit == "a comment")
