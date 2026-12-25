"""Who answers a request: the application, or a server that a test starts for itself.

A test mounts a router alone to try it (``app.use("/", users)`` with supertest, ``app.include_router(router)`` with TestClient), or
starts a server of its own. Who loads that one asks it first. Everybody else asks the application, however exact the other's path is.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import Repo, load, stored_db_diff
from code_intel.tests.test_ts_requests import _build

CLIENT = """export const status = () => fetch("/status")
export const user = () => fetch("/members/7")
"""
EXPRESS = {
    "server/users.ts": 'import { Router } from "express"\nexport function one(req: any, res: any) {}\nconst users = Router()\nusers.get("/:id", one)\n'
    "export default users\n",
    "server/app.ts": 'import express from "express"\nimport users from "./users"\nconst app = express()\napp.use("/members", users)\napp.listen(1)\n',
}
FASTAPI = {
    "server/users.py": 'from fastapi import APIRouter\nrouter = APIRouter()\n@router.get("/{id}")\ndef one(id: int):\n    return {}\n',
    "server/main.py": 'from fastapi import FastAPI\nfrom server.users import router\napp = FastAPI()\napp.include_router(router, prefix="/members")\n',
}
FLASK = {
    "server/users.py": 'from flask import Blueprint\nbp = Blueprint("users", __name__)\n@bp.route("/<id>")\ndef one(id):\n    return {}\n',
    "server/main.py": 'from flask import Flask\nfrom server.users import bp\napp = Flask(__name__)\napp.register_blueprint(bp, url_prefix="/members")\n',
}
STARLETTE = {
    "server/users.py": 'from starlette.routing import Route\ndef one(request):\n    return None\nroutes = [Route("/{id}", one)]\n',
    "server/main.py": "from starlette.applications import Starlette\nfrom starlette.routing import Mount\nfrom server.users import routes\n"
    'app = Starlette(routes=[Mount("/members", routes=routes)])\n',
}
ALONE = 'import express from "express"\nimport users from "./users"\nconst app = express()\napp.use("/", users)\n'

#: files -> who of ``status``, ``user`` and the test is linked to the handler ``one``, how sure, and the routes whose server tests alone load
ROWS: dict[str, tuple[dict[str, str], dict[str, float], set[str]]] = {
    "express": (
        EXPRESS | {"server/users.test.ts": ALONE + 'export const asks = () => fetch("/7")\n'},
        {"user": 0.95, "asks": 0.95},
        {"GET /{id}"},
    ),
    "express_in_a_function_of_a_test": (
        EXPRESS
        | {
            "server/users.test.ts": 'import express from "express"\nimport users from "./users"\nfunction site() {\n  const app = express()\n  app.use(users)\n  return app\n}\n'
        },
        {"user": 0.95},
        {"GET /{id}"},
    ),
    "fastapi": (
        FASTAPI
        | {
            "tests/test_users.py": "from fastapi import FastAPI\nfrom fastapi.testclient import TestClient\nfrom server.users import router\napp = FastAPI()\n"
            'app.include_router(router)\nclient = TestClient(app)\ndef test_one():\n    assert client.get("/7").status_code == 200\n'
        },
        {"user": 0.95, "test_one": 0.9},
        {"GET /{id}"},
    ),
    "flask": (
        FLASK
        | {
            "tests/test_users.py": "from flask import Flask\nfrom server.users import bp\napp = Flask(__name__)\napp.register_blueprint(bp)\n"
            'def test_one():\n    client = app.test_client()\n    assert client.get("/7").status_code == 200\n'
        },
        {"user": 0.95, "test_one": 0.9},
        {"GET /{id}"},
    ),
    "a_server_of_a_test": (
        {
            "test/server.ts": 'import express from "express"\nexport function one(req: any, res: any) {}\nconst fake = express()\nfake.get("/:id", one)\nfake.listen(2)\n'
        },
        {},
        {"GET /{id}"},
    ),
    "a_server_of_a_python_test": (
        {"tests/fake.py": 'from fastapi import FastAPI\nfake = FastAPI()\n@fake.get("/{id}")\ndef one(id: int):\n    return {}\n'},
        {},
        {"GET /{id}"},
    ),
    # what the application serves stays so, whatever a test does with it
    "the_test_mounts_it_at_the_same_place": (EXPRESS | {"server/users.test.ts": ALONE.replace('"/"', '"/members"')}, {"user": 0.95}, set()),
    "the_test_starts_the_application": (
        EXPRESS | {"server/app.test.ts": 'import request from "supertest"\nimport app from "./app"\nrequest(app).get("/members/7")\n'},
        {"user": 0.95},
        {"GET /members/{id}"},  # nobody else is seen to load app.ts, and nobody else answers
    ),
    # the application's own mount is not read: where a test mounts the router is the best that is known, and possible
    "only_a_test_mounts_it": (
        {"server/users.ts": EXPRESS["server/users.ts"], "server/users.test.ts": ALONE.replace('"/"', '"/members"')},
        {"user": 0.6},
        {"GET /members/{id}"},
    ),
    "the_application_mounts_it_on_a_field": (
        {
            "server/users.ts": EXPRESS["server/users.ts"],
            "server/app.ts": 'import users from "./users"\nexport class Server {\n  start() { this.app.use("/members", users) }\n}\n',
            "server/users.test.ts": ALONE.replace('"/"', '"/members"'),
        },
        {"user": 0.6},
        set(),  # it serves that path, too, behind what cannot be read
    ),
    "the_application_mounts_it_in_a_loop": (
        {
            "server/users.py": FASTAPI["server/users.py"],
            "server/main.py": "from fastapi import FastAPI\nfrom server import users\napp = FastAPI()\nfor module in vars(users).values():\n"
            '    app.include_router(module.router, prefix="/members")\n',
            "tests/test_users.py": 'from fastapi import FastAPI\nfrom server.users import router\napp = FastAPI()\napp.include_router(router, prefix="/members")\n',
        },
        {"user": 0.6},
        {"GET /members/{id}"},
    ),
    "the_application_mounts_it_in_a_loop_over_names": (
        {
            "server/users.py": FASTAPI["server/users.py"],
            "server/main.py": "from fastapi import FastAPI\nfrom server import users\napp = FastAPI()\nfor module in (users,):\n"
            '    app.include_router(module.router, prefix="/members")\n',
            "tests/test_users.py": 'from fastapi import FastAPI\nfrom server.users import router\napp = FastAPI()\napp.include_router(router, prefix="/members")\n',
        },
        {"user": 0.95},
        set(),
    ),
    "the_application_mounts_it_under_a_setting": (
        {
            "server/users.py": FASTAPI["server/users.py"],
            "server/main.py": FASTAPI["server/main.py"].replace('"/members"', "settings.PREFIX"),
            "tests/test_users.py": 'from fastapi import FastAPI\nfrom server.users import router\napp = FastAPI()\napp.include_router(router, prefix="/members")\n',
        },
        {"user": 0.6},
        {"GET /members/{id}"},
    ),
    "the_application_mounts_a_list_of_routes_in_a_router": (
        STARLETTE
        | {
            "server/main.py": STARLETTE["server/main.py"]
            .replace("routes=routes", "app=Router(routes)")
            .replace("import Mount", "import Mount, Router"),
            "tests/test_users.py": STARLETTE["server/main.py"],
        },
        {"user": 0.6},
        {"GET /members/{id}"},
    ),
    "a_fake_of_a_test": (
        {"tests/fake.py": 'from fastapi import FastAPI\nfake = FastAPI()\n@fake.get("/status")\ndef one():\n    return {}\n'},
        {"status": 0.6},
        {"GET /status"},
    ),
    "a_router_of_a_test_that_nothing_mounts": (
        {"tests/helpers.py": 'from fastapi import APIRouter\nrouter = APIRouter()\n@router.get("/status")\ndef one():\n    return {}\n'},
        {"status": 0.6},
        {"GET /status"},
    ),
    "a_service_in_a_folder_called_tests": (
        {
            "services/tests/main.py": 'from fastapi import FastAPI\napp = FastAPI()\n@app.get("/members/{id}")\ndef one(id: int):\n    return {}\n'
        },
        {"user": 0.6},
        {"GET /members/{id}"},
    ),
    # a folder or a file that is only called like a test
    "express_in_a_folder_called_test": (
        {
            "src/modules/test/users.ts": EXPRESS["server/users.ts"],
            "src/app.ts": EXPRESS["server/app.ts"].replace("./users", "./modules/test/users"),
        },
        {"user": 0.95},
        set(),
    ),
    "fastapi_in_a_folder_called_tests": (
        {
            "server/tests/__init__.py": "",
            "server/tests/users.py": FASTAPI["server/users.py"],
            "server/main.py": FASTAPI["server/main.py"].replace("server.users", "server.tests.users"),
        },
        {"user": 0.95},
        set(),
    ),
    "django_with_an_app_called_tests": (
        {
            "project/settings.py": 'ROOT_URLCONF = "project.urls"\n',
            "project/urls.py": 'from django.urls import include, path\nurlpatterns = [path("members/", include("tests.urls"))]\n',
            "tests/urls.py": 'from django.urls import path\nfrom tests.views import one\nurlpatterns = [path("<int:id>", one)]\n',
            "tests/views.py": "def one(request, id):\n    return None\n",
        },
        {"user": 0.95},
        set(),
    ),
    "a_router_in_a_router_in_a_folder_called_tests": (
        {
            "server/tests/users.ts": EXPRESS["server/users.ts"],
            "server/tests/index.ts": 'import { Router } from "express"\nimport users from "./users"\nconst tests = Router()\ntests.use("/members", users)\nexport default tests\n',
            "server/app.ts": 'import express from "express"\nimport tests from "./tests"\nconst app = express()\napp.use(tests)\napp.listen(1)\n',
        },
        {"user": 0.95},
        set(),
    ),
    # Django and Starlette, and pytest's own file
    "django_urls_of_a_test": (
        {
            "project/settings.py": 'ROOT_URLCONF = "project.urls"\n',
            "project/urls.py": 'from django.urls import include, path\nurlpatterns = [path("members/", include("shop.urls"))]\n',
            "shop/urls.py": 'from django.urls import path\nfrom shop.views import one\nurlpatterns = [path("<int:id>", one)]\n',
            "shop/views.py": "def one(request, id):\n    return None\n",
            "tests/urls.py": 'from django.urls import include, path\nurlpatterns = [path("", include("shop.urls"))]\n',
        },
        {"user": 0.95},
        {"ANY /{id}"},
    ),
    "starlette_mounts_of_a_test": (
        STARLETTE | {"tests/test_users.py": STARLETTE["server/main.py"].replace('"/members"', '"/"')},
        {"user": 0.95},
        {"GET /{id}"},
    ),
    "an_app_in_conftest": (
        FASTAPI
        | {"conftest.py": "from fastapi import FastAPI\nfrom server.users import router\napp = FastAPI()\napp.include_router(router)\n"},
        {"user": 0.95},
        {"GET /{id}"},
    ),
}


def _built(tmp_path: Path, files: dict[str, str], *mode: str) -> KnowledgeGraph:
    repo = Repo(tmp_path / "repo")
    if not mode:
        repo.write("package.json", '{"dependencies": {"express": "5"}}')
        repo.write("web/client.ts", CLIENT)
        repo.write("server/__init__.py", "")
        repo.write("tests/__init__.py", "")
    for path, text in files.items():
        repo.write(path, text)
    repo.commit("state")
    return _build(repo, tmp_path / "graph.db", *mode)


def _found(graph: KnowledgeGraph) -> tuple[dict[str, float], set[str]]:
    asks = {e.source_id.split(":")[1]: e.confidence for e in graph.get_edges(EdgeType.CALLS) if ":one:" in e.target_id}
    tests = {n.name for n in graph.iter_nodes() if n.kind == NodeKind.ENDPOINT and (n.metadata or {}).get("loaded_by_tests")}
    return asks, tests


@pytest.mark.parametrize("name", ROWS)
def test_a_route_of_a_test_is_not_certain_for_the_application(tmp_path: Path, name: str) -> None:
    files, asks, tests = ROWS[name]
    assert _found(_built(tmp_path, files)) == (asks, tests)


#: a mount that is not read, and a route of the application for all that is left -> who answers ``/members/7`` and ``/status``
TABLE = (
    'import express from "express"\nimport table from "./table"\nexport function missing(req: any, res: any) {}\nconst app = express()\n'
)
TABLE += "table.forEach((row: any) => app.use(row.path, row.router))\napp.ROUTE, missing)\napp.listen(1)\n"
TRIED = {"server/users.test.ts": ALONE.replace('app.use("/", users)', 'app.use("/members", users)')}


@pytest.mark.parametrize(
    ("route", "of_user"),
    [
        ('get("/:section/:id"', {"one": 0.6, "missing": 0.6}),
        ('all("/members/*"', {"one": 0.6, "missing": 0.6}),
        ('get("/members/:name"', {"missing": 0.95}),  # as exact as the one of the test: the application's own answers
        ('get("/members/7"', {"missing": 0.95}),
    ],
)
def test_a_route_for_the_rest_does_not_hide_what_a_test_shows(tmp_path: Path, route: str, of_user: dict[str, float]) -> None:
    files = {"server/users.ts": EXPRESS["server/users.ts"], "server/app.ts": TABLE.replace("ROUTE", route), "web/api.ts": CLIENT}
    files["server/table.ts"] = 'import users from "./users"\nexport default [{ path: "/members", router: users }]\n'
    graph = _built(tmp_path, files | TRIED)
    runs = [edge for edge in graph.get_edges(EdgeType.CALLS) if edge.source_id.startswith("web/api.ts:user:")]
    assert {edge.target_id.split(":")[1]: edge.confidence for edge in runs} == of_user


def test_a_path_that_one_mount_shows_is_certain_whatever_another_hides(tmp_path: Path) -> None:
    app = 'import express from "express"\nimport users from "./users"\nconst app = express()\napp.use(process.env.BASE!, users)\napp.use(users)\napp.listen(1)\n'
    graph = _built(tmp_path, {"server/users.ts": EXPRESS["server/users.ts"], "server/app.ts": app})
    assert [(n.metadata or {}).get("prefix_dynamic") for n in graph.iter_nodes() if n.name == "GET /{id}"] == [None]


def test_an_app_that_a_test_makes_and_mounts_is_served_there_only(tmp_path: Path) -> None:
    test = 'import { Hono } from "hono"\nfunction one(c: any) {}\nconst users = new Hono()\nusers.get("/:id", one)\nconst app = new Hono()\napp.route("/members", users)\n'
    graph = _built(
        tmp_path,
        {"server/users.test.ts": test + 'export const other = () => fetch("/status")\nexport const asks = () => fetch("/members/7")\n'},
    )
    assert _found(graph) == ({"user": 0.6, "asks": 0.95}, {"GET /members/{id}"})


def test_the_handler_of_a_test_beside_that_of_the_application(tmp_path: Path) -> None:
    """One route that both serve: a request of the application runs the application's handler, and that is certain."""
    fake = (
        'import express from "express"\nexport function fake(req: any, res: any) {}\nconst app = express()\napp.get("/members/:id", fake)\n'
    )
    graph = _built(tmp_path, EXPRESS | {"a.test.ts": fake})
    runs = {
        (e.source_id.split(":")[1], e.target_id.split(":")[1]): e.confidence
        for e in graph.get_edges(EdgeType.CALLS)
        if e.source_id.startswith("web/")
    }
    assert runs == {("user", "one"): 0.95}
    (route,) = (n for n in graph.iter_nodes() if n.kind == NodeKind.ENDPOINT)
    assert route.file_path == "server/users.ts" and "loaded_by_tests" not in (route.metadata or {})


def test_an_update_moves_a_route_to_the_application_and_back(tmp_path: Path) -> None:
    alone = {"server/users.test.ts": ALONE}
    assert _found(_built(tmp_path, EXPRESS | alone)) == ({"user": 0.95}, {"GET /{id}"})
    everywhere = EXPRESS["server/app.ts"].replace("app.listen(1)", 'app.use("/", users)')
    assert _found(_built(tmp_path, {"server/app.ts": everywhere}, "--incremental")) == ({"user": 0.95, "status": 0.95}, set())
    assert _found(_built(tmp_path, {"server/app.ts": EXPRESS["server/app.ts"]}, "--incremental")) == ({"user": 0.95}, {"GET /{id}"})


def test_a_folder_called_test_that_nextjs_serves(tmp_path: Path) -> None:
    files = {
        "package.json": '{"dependencies": {"next": "15"}}',
        "app/api/test/route.ts": "export async function GET() {\n  return Response.json({})\n}\n",
        "components/ping.tsx": 'export const ping = () => fetch("/api/test")\n',
    }
    graph = _built(tmp_path, files)
    found = {(e.source_id, e.target_id): e.confidence for e in graph.get_edges(EdgeType.CALLS) if e.source_id.startswith("components/")}
    assert found == {("components/ping.tsx:ping:Function", "app/api/test/route.ts:GET:Function"): 0.95}
    assert _found(graph)[1] == set()


@pytest.mark.parametrize("order", [("api", "pay", "orders"), ("api", "orders", "pay"), ("orders", "api", "pay")])
def test_a_route_that_one_repository_serves_and_a_test_of_others(tmp_path: Path, order: tuple[str, ...]) -> None:
    sources = {
        "api": {
            "api/main.py": "def nothing():\n    return 1\n",
            "tests/fake.py": 'from fastapi import FastAPI\napp = FastAPI()\n@app.get("/status")\ndef fake():\n    return {}\n',
        },
        "pay": {
            "pay/main.py": "def nothing_to_pay():\n    return 1\n",
            "tests/fake.py": 'from fastapi import FastAPI\napp = FastAPI()\n@app.get("/status")\ndef fake():\n    return {}\n',
        },
        "orders": {"orders/main.py": 'from fastapi import FastAPI\napp = FastAPI()\n@app.get("/status")\ndef one():\n    return {}\n'},
        "web": {"web/client.ts": CLIENT},
    }
    for name, files in sources.items():
        repo = Repo(tmp_path / name)
        for path, text in files.items():
            repo.write(path, text)
        repo.commit("base")
    names = (*order, "web")
    (tmp_path / ".code-intel.toml").write_text("".join(f'[[repos]]\nname = "{name}"\npath = "{name}"\n\n' for name in names))
    done = CliRunner().invoke(cli, ["build", "--repo", str(tmp_path), "--db", str(tmp_path / "out" / "graph.db")])
    assert done.exit_code == 0, done.output
    graph = load(tmp_path / "out" / "graph.db")
    assert {
        (e.source_id.rsplit(":", 2)[1], e.target_id.rsplit(":", 2)[1]): e.confidence
        for e in graph.get_edges(EdgeType.CALLS)
        if "client.ts" in e.source_id
    } == {("status", "one"): 0.95}
    assert _found(graph)[1] == set()


REAL = 'import express from "express"\nexport const app = express()\napp.get("PATH", real)\nexport function real(req: any, res: any) {}\n'
FAKE = 'import express from "express"\nexport const fake = express()\nfake.get("PATH", stand)\nfunction stand(req: any, res: any) {}\n'
SENDS = 'export async function NAME() { return fetch("/members/7") }\n'
LOADS = 'import { fake } from "PATH"\nfake.listen(1)\n'
EXACT, ANY_ONE = "/members/7", "/members/:id"
PAGE = {"src/page.ts": SENDS.replace("NAME", "page")}
APP = {"src/app.ts": REAL.replace("PATH", ANY_ONE)}
OTHER = {"test/b.test.ts": SENDS.replace("NAME", "other")}
A, B = "test/a.test.ts", "test/b.test.ts"


def _loads(path: str, name: str) -> str:
    return LOADS.replace("PATH", path) + SENDS.replace("NAME", name)


def _server(tmp_path: Path, files: dict[str, str]) -> Repo:
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"dependencies": {"express": "5"}}')
    for path, text in files.items():
        repo.write(path, text)
    repo.commit("state")
    return repo


def _who_answers(graph: KnowledgeGraph) -> dict[str, dict[str, float]]:
    """By the function that asks: the handlers, and how sure each is."""
    out: dict[str, dict[str, float]] = {}
    for edge in graph.get_edges(EdgeType.CALLS):
        if (edge.metadata or {}).get("resolution_tier") == "request":
            out.setdefault(edge.source_id.split(":")[1], {})[edge.target_id.split(":")[1]] = edge.confidence
    return out


@pytest.mark.parametrize("stand_in", [EXACT, ANY_ONE])
@pytest.mark.parametrize("real", [EXACT, ANY_ONE])
def test_each_side_asks_its_own_server(tmp_path: Path, real: str, stand_in: str) -> None:
    """However exact the path of the other one is; and a test that has none of its own asks the application."""
    own = FAKE.replace("PATH", stand_in) + SENDS.replace("NAME", "own")
    repo = _server(tmp_path, {"src/app.ts": REAL.replace("PATH", real), A: own, **PAGE, **OTHER})
    found = _who_answers(_build(repo, tmp_path / "graph.db"))
    assert found == {"page": {"real": 0.95}, "other": {"real": 0.95}, "own": {"stand": 0.95}}


FAKED = FAKE.replace("PATH", EXACT)
MAIN = "from fastapi import FastAPI\napp = FastAPI()\n@app.get('/members/{id}')\ndef real(id: int):\n    return {}\n"
FROM = "from app.main import app\ndef test_it():\n    assert app\n"
#: files -> who answers whom
LOADED: dict[str, tuple[dict[str, str], dict[str, dict[str, float]]]] = {
    "by the name of its folder no test": (
        {**APP, **PAGE, "src/mocks/server.ts": FAKED, A: _loads("../src/mocks/server", "own"), **OTHER},
        {"page": {"real": 0.95}, "other": {"real": 0.95}, "own": {"stand": 0.95}},
    ),
    "by no name at all, over a file between": (
        {
            **APP,
            **PAGE,
            "src/testing/server.ts": FAKED,
            "src/testing/index.ts": 'export { fake } from "./server"\n',
            A: _loads("../src/testing", "own"),
        },
        {"page": {"real": 0.95}, "own": {"stand": 0.95}},
    ),
    "by two tests and not by a third": (
        {
            **APP,
            "test/helpers/server.ts": FAKED,
            A: _loads("./helpers/server", "own"),
            "test/c.test.ts": _loads("./helpers/server", "too"),
            **OTHER,
        },
        {"own": {"stand": 0.95}, "too": {"stand": 0.95}, "other": {"real": 0.95}},
    ),
    "by the application as well": (
        {**APP, **PAGE, "src/mocks/server.ts": FAKED, A: _loads("../src/mocks/server", "own")}
        | {
            "src/main.ts": 'import { app } from "./app"\nimport { fake } from "./mocks/server"\n(process.env.MOCKED ? fake : app).listen(1)\n'
        },
        {"page": {"stand": 0.95}, "own": {"stand": 0.95}},
    ),
    "the real one, by its tests alone": (  # as FastAPI's guide has it: it is started by hand
        {**PAGE, "app/__init__.py": "", "app/main.py": MAIN, "tests/test_main.py": FROM},
        {"page": {"real": 0.95}},
    ),
    "the real one, beside one in a test": (
        {**PAGE, "app/__init__.py": "", "app/main.py": MAIN, "tests/test_main.py": FROM}
        | {"tests/fake.py": MAIN.replace("{id}", "7").replace("real(id: int)", "stand()")},
        {"page": {"real": 0.95}},
    ),
    "a page of Next.js, which finds it by its place": (
        {
            **PAGE,
            "package.json": '{"dependencies": {"next": "15"}}',
            "app/members/7/route.ts": "export async function GET() {}\n",
            "app/members/7/route.test.ts": 'import { GET } from "./route"\nGET()\n',
            "app/members/[id]/route.ts": "export async function GET() {}\n",
        },
        {"page": {"GET": 0.95}},
    ),
    "beside a route for all that is left": (
        {"src/app.ts": REAL.replace("PATH", "/:page/:id"), **PAGE, "app/__init__.py": "", "app/main.py": MAIN.replace("real", "main")}
        | {"tests/test_main.py": FROM},
        {"page": {"real": 0.6, "main": 0.6}},
    ),
}


@pytest.mark.parametrize("name", LOADED)
def test_a_server_that_tests_load(tmp_path: Path, name: str) -> None:
    files, answers = LOADED[name]
    assert _who_answers(_build(_server(tmp_path, files), tmp_path / "graph.db")) == answers


def test_a_file_that_a_framework_finds_by_its_place_is_in_use_without_an_import(tmp_path: Path) -> None:
    """The more exact one answers, also when its test is all that loads it."""
    graph = _build(_server(tmp_path, LOADED["a page of Next.js, which finds it by its place"][0]), tmp_path / "graph.db")
    assert [e.target_id for e in graph.get_edges(EdgeType.CALLS_ENDPOINT)] == ["endpoint:GET:/members/7"]


def test_a_stand_in_and_an_import_of_it_that_come_and_go(tmp_path: Path) -> None:
    """Each time an update has what a build from nothing has."""
    alone = {**APP, **PAGE, **OTHER, "src/main.ts": 'import { app } from "./app"\napp.listen(1)\n'}
    mocks, loads = {"src/mocks/server.ts": FAKED}, {A: _loads("../src/mocks/server", "own")}
    main = {"src/main.ts": alone["src/main.ts"] + 'import { fake } from "./mocks/server"\nfake.listen(2)\n'}
    real, stand = {"real": 0.95}, {"stand": 0.95}
    repo, db = _server(tmp_path, alone), tmp_path / "graph.db"
    assert _who_answers(_build(repo, db)) == {"page": real, "other": real}
    states: list[tuple[dict[str, str | None], dict[str, dict[str, float]]]] = [
        ({**mocks, **loads}, {"page": real, "other": real, "own": stand}),
        ({**main}, {"page": stand, "other": stand, "own": stand}),
        ({"src/main.ts": alone["src/main.ts"]}, {"page": real, "other": real, "own": stand}),
        ({A: None, "src/mocks/server.ts": None}, {"page": real, "other": real}),
    ]
    for n, (files, answers) in enumerate(states):
        for path, text in files.items():
            if text is None:
                (repo.path / path).unlink()
            else:
                repo.write(path, text)
        repo.commit(str(n))
        assert _who_answers(_build(repo, db, "--incremental")) == answers
        _build(repo, tmp_path / f"{n}.db")
        assert not stored_db_diff(db, tmp_path / f"{n}.db")
