"""A call that gives its app back stands for the app, as in Hono's ``app.route("/orders", orders).route("/bills", bills)``."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import Repo, build, load, stored_db_diff
from code_intel.tests.graph_fixture import build_graph

PACKAGES = '{"dependencies": {"hono": "4", "express": "5"}}'
SHOP = "export function list() {}\nexport function guard() {}\n"
#: Two apps of files of their own, each with a route at its "/".
PARTS = {
    f"src/{name}.ts": f'import {{ Hono }} from "hono"\nimport {{ list }} from "./shop"\nconst {name} = new Hono()\n{name}.get("/", list)\nexport default {name}\n'
    for name in ("orders", "bills")
}
TAKEN = 'import orders from "./orders"\nimport bills from "./bills"\nimport { guard, list } from "./shop"\n'
HONO = 'import { Hono } from "hono"\n' + TAKEN
BOTH = {"GET /orders", "GET /bills"}


def _routes(graph: KnowledgeGraph) -> set[str]:
    """The routes with a handler, each with a "?" where something unknown may stand before it."""
    nodes = [n for n in graph.iter_nodes() if n.kind == NodeKind.ENDPOINT]
    led = {e.source_id for e in graph.iter_edges() if e.type == EdgeType.ROUTES_TO}
    return {n.name + ("?" if (n.metadata or {}).get("prefix_dynamic") else "") for n in nodes if n.id in led}


def _built(folder: Path, code: str, parts: dict[str, str] = PARTS, **more: str) -> set[str]:
    """Without the files of the apps that the code does not name: one that nobody mounts is served at "/"."""
    named = {path: text for path, text in parts.items() if re.search(rf"[ (]{Path(path).stem}\b", code.partition(TAKEN)[2])}
    files = {f"src/{name}.ts": text for name, text in more.items()}
    return _routes(build_graph(folder, {"package.json": PACKAGES, "src/shop.ts": SHOP, "src/app.ts": code, **named, **files}))


@pytest.mark.parametrize(
    "between",
    [
        *(
            "use(guard)",
            "use('/admin/*', guard)",
            "on('PURGE', '/cache', guard)",
            "onError(guard)",
            "notFound(guard)",
            "mount('/old', guard)",
        ),
        *("get(() => 1)", "post(guard)", "route('/orders', orders)"),
    ],
)
def test_what_gives_the_app_back(tmp_path: Path, between: str) -> None:
    """https://github.com/honojs/hono/blob/main/src/hono-base.ts"""
    code = f"{HONO}const app = new Hono()\napp.route('/orders', orders).{between}.route('/bills', bills)\n"
    assert _built(tmp_path, code) == BOTH


@pytest.mark.parametrize(
    ("code", "routes"),
    [
        ("const app = new Hono().route('/orders', orders).route('/bills', bills)", BOTH),
        ("const app = new Hono()\nconst routes = app.route('/orders', orders)\nroutes.route('/bills', bills)\nexport type AppType = typeof routes", BOTH),
        ("const app = new Hono().use(guard).get('/orders', list).route('/bills', bills)", BOTH),
        ("new Hono().route('/orders', orders).get('/bills', list).request('/bills')", BOTH),
        # https://hono.dev/docs/api/routing#base-path
        ("const app = new Hono().basePath('/api')\napp.route('/orders', orders).get('/bills', list)", {"GET /api/orders", "GET /api/bills"}),
        ("const app = new Hono()\nconst api = app.basePath('/api')\napi.get('/', list)\napp.route('/bills', bills)", {"GET /api", "GET /bills"}),
        ("new Hono().basePath('/api').basePath('/v1').get('/orders', list)", {"GET /api/v1/orders"}),
        ("const api = new Hono().basePath('/api').get('/orders', list)\nconst app = new Hono().route('/v1', api)", {"GET /v1/api/orders"}),
        ("const app = new Hono()\napp.route('/v1', orders.use(guard)).route('/v2', bills)", {"GET /v1", "GET /v2"}),
        # what cannot be read stands open, and is nowhere certain
        ("const app = new Hono()\napp.basePath(process.env.BASE).get('/orders', list).route('/bills', bills)", {"GET /orders?", "GET /bills?"}),
        ("const app = new Hono()\napp.route(process.env.BASE, orders)", {"GET /?"}),
        # each function has an ``app`` or an ``api`` of its own
        ("function a() { const app = new Hono().basePath('/a')\napp.get('/x', list) }\nfunction b() { const app = new Hono()\napp.get('/y', list) }", {"GET /a/x", "GET /y"}),
        ("function a(app: Hono) { const api = app.basePath('/a')\napi.get('/x', list) }\nfunction b() { const api = new Hono()\napi.get('/y', list) }", {"GET /a/x?", "GET /y"}),
        ("function a() { const app = new Hono()\napp.get('/x', list)\nother().route('/a', app) }\nfunction b() { const app = new Hono()\napp.get('/y', list) }", {"GET /a/x?", "GET /y"}),
        ("function a() { const app = new Hono()\nnew Hono().route('/a', app)\napp.get('/x', list) }\nfunction b() { const app = new Hono()\napp.get('/y', list) }", {"GET /a/x", "GET /y"}),
        ("const app = new Hono()\nfunction b() { const app = new Hono().basePath('/b')\napp.get('/x', list) }\napp.get('/y', list)", {"GET /b/x", "GET /y"}),
    ],
)  # fmt: skip
def test_an_app_in_a_chain(tmp_path: Path, code: str, routes: set[str]) -> None:
    assert _built(tmp_path, HONO + code + "\n") == routes


@pytest.mark.parametrize("head", ["", 'import type { Env } from "hono"\n'])
def test_an_app_on_something_that_nobody_can_read(tmp_path: Path, head: str) -> None:
    """It is not served at "/": what stands before its path is not known."""
    code = f"{head}{TAKEN}import {{ createApp }} from './create'\ncreateApp().route('/orders', orders)\nconst app = createApp()\napp.use('/bills', bills)\n"
    assert _built(tmp_path, code, create="export const createApp = () => globalThis.app\n") == {f"{route}?" for route in BOTH}


@pytest.mark.parametrize(
    ("code", "routes"),
    [
        ("app.use(guard).get('/orders', list).get('/bills', list)", BOTH),
        ("app.use('/orders', orders).use('/bills', bills)", BOTH),
        ("app.route('/orders').get(list).post(list)\napp.get('/bills', list)", {*BOTH, "POST /orders"}),
        ("app.get('view').get('/bills', list)", set()),  # a setting
    ],
)
def test_express(tmp_path: Path, code: str, routes: set[str]) -> None:
    parts = {
        path: text.replace("{ Hono }", "{ Router }").replace("new Hono()", "Router()").replace('"hono"', '"express"')
        for path, text in PARTS.items()
    }
    assert _built(tmp_path, f'import express from "express"\n{TAKEN}const app = express()\n{code}\n', parts) == routes


def test_an_edit_of_a_chain(tmp_path: Path) -> None:
    """After each update the routes are those of a build from nothing, also where a link of the chain, or the app in another file, comes and goes."""
    repo, db = Repo(tmp_path / "repo"), tmp_path / "graph.db"
    chain = "const app = new Hono().route('/orders', orders)"
    for path, text in {
        "package.json": PACKAGES,
        "src/shop.ts": SHOP,
        **PARTS,
        "src/app.ts": f"{HONO}{chain}.route('/bills', bills)\n",
    }.items():
        repo.write(path, text)
    repo.commit("shop")
    build(repo.path, db, incremental=False)
    made = {"src/create.ts": "export const createApp = () => globalThis.app\n"}
    steps: list[tuple[dict[str, str], set[str]]] = [
        ({"src/app.ts": f"{HONO}{chain}\n"}, {"GET /orders", "GET /"}),
        ({"src/app.ts": f"{HONO}{chain}.use(guard).route('/bills', bills)\n"}, BOTH),
        ({"src/app.ts": f"{HONO}{chain}.basePath('/api').route('/bills', bills)\n"}, {"GET /orders", "GET /api/bills"}),
        ({**made, "src/app.ts": f"{TAKEN}import {{ createApp }} from './create'\ncreateApp().route('/orders', orders).route('/bills', bills)\n"}, {"GET /orders?", "GET /bills?"}),
        ({"src/bills.ts": PARTS["src/bills.ts"].replace('get("/"', 'get("/all"')}, {"GET /orders?", "GET /bills/all?"}),
        ({"src/app.ts": f"{HONO}{chain}.route('/bills', bills)\n"}, {"GET /orders", "GET /bills/all"}),
    ]  # fmt: skip
    for n, (files, routes) in enumerate(steps):
        for path, text in files.items():
            repo.write(path, text)
        repo.commit(str(n))
        build(repo.path, db, incremental=True)
        build(repo.path, tmp_path / f"{n}.db", incremental=False)
        assert not stored_db_diff(db, tmp_path / f"{n}.db"), n
        assert _routes(load(db)) == routes, n
