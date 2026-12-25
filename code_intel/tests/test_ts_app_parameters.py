"""A parameter that is an app is known by its place, as a declared app is: a plugin of Fastify, ``async (app) => { app.get("/orders", list) }``, has a
prefix of its own, whatever its parameter is called."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.tests.differential import Repo, build, load, stored_db_diff
from code_intel.tests.graph_fixture import build_graph
from code_intel.tests.test_ts_chained_apps import _routes

FILES = {"package.json": '{"dependencies": {"fastify": "5", "express": "5"}}'}
FASTIFY = "import Fastify, { FastifyInstance, FastifyPluginAsync } from 'fastify'\nconst x = async () => 1\nconst y = async () => 2\n"
TWO = "const server = Fastify()\nserver.register(a, { prefix: '/a' })\nserver.register(b, { prefix: '/b' })\n"
BOTH = {"GET /a/x", "GET /b/y"}
DEEP = "".join(f"app{n}.register(async (app{n + 1}) => {{\n" for n in range(5)) + "app5.get('/x', x)\n" + "".join(f"}}, {{ prefix: '/p{n}' }})\n" for n in reversed(range(5)))  # fmt: skip


@pytest.mark.parametrize(
    ("code", "routes"),
    [
        # an app by who calls the function, by its type, by the type of the variable
        ("async function a(app) { app.get('/x', x) }\nasync function b(app) { app.get('/y', y) }\n" + TWO, BOTH),
        ("async function a(app: FastifyInstance) { app.get('/x', x) }\nasync function b(app: FastifyInstance) { app.get('/y', y) }\n" + TWO, BOTH),
        ("const a: FastifyPluginAsync = async (app) => { app.get('/x', x) }\nconst b: FastifyPluginAsync = async (app) => { app.get('/y', y) }\n" + TWO, BOTH),
        # the name of the app itself
        ("async function shop(app) { app.get('/x', x) }\nconst app = Fastify()\napp.register(shop, { prefix: '/a' })\napp.register(shop, { prefix: '/b' })", {"GET /a/x", "GET /b/x"}),
        # written in the call, and one in the other
        ("const app = Fastify()\napp.register(async (api) => { api.get('/x', x) }, { prefix: '/a' })\napp.register(async (api) => { api.get('/y', y) }, { prefix: '/b' })", BOTH),
        ("const app = Fastify()\napp.register(function (app, opts, done) { app.get('/x', x); done() }, { prefix: '/a' })", {"GET /a/x"}),
        ("const app0 = Fastify()\n" + DEEP, {"GET /p0/p1/p2/p3/p4/x"}),
        # declared beside the call, in a function
        ("export function build() {\n  const app = Fastify()\n  async function shop(api) { api.get('/x', x) }\n  app.register(shop, { prefix: '/a' })\n  return app\n}", {"GET /a/x"}),
        # set behind its declaration; one that is set twice is either
        ("const app = Fastify()\napp.register(shop)\nexport function start() {\n  let app\n  before(() => { app = Fastify() })\n  app.get('/x', x)\n}", {"GET /x"}),
        ("let app = Fastify()\napp = Fastify()\napp.get('/x', x)", {"GET /x?"}),
        # another function has a parameter of that name, and it is no app
        ("async function shop(app) { app.get('/x', x) }\nfunction read(app) { return app.get('/key', y) }\nconst server = Fastify()\nserver.register(shop, { prefix: '/a' })\nread(new Map())", {"GET /a/x"}),
    ],
)  # fmt: skip
def test_plugins_of_one_file(tmp_path: Path, code: str, routes: set[str]) -> None:
    assert _routes(build_graph(tmp_path, {**FILES, "server.ts": FASTIFY + code + "\n"})) == routes


def test_an_installer_of_express_in_another_file(tmp_path: Path) -> None:
    """``require("./routes")(app)``, and in that file another function whose parameter has the same name."""
    files = {
        "server.js": "const express = require('express')\nconst app = express()\nrequire('./orders')(app)\n",
        "orders.js": "const list = (req, res) => res.json([])\nmodule.exports = (app) => { app.get('/orders', list) }\nexports.read = (app) => app.get('/key', list)\n",
    }
    assert _routes(build_graph(tmp_path, {**FILES, **files})) == {"GET /orders"}


def test_an_edit_of_a_plugin(tmp_path: Path) -> None:
    """After each update the routes are those of a build from nothing."""
    repo, db = Repo(tmp_path / "repo"), tmp_path / "graph.db"
    plugin = "import type { FastifyInstance } from 'fastify'\nconst x = async () => 1\nexport async function shop(app: FastifyInstance) { app.get('/x', x) }\n"
    server = (
        FASTIFY
        + "import { shop } from './shop'\nconst app = Fastify()\napp.register(async (app) => { app.register(shop, { prefix: '/shop' }) }, { prefix: '/v1' })\n"
    )
    for path, text in {**FILES, "shop.ts": plugin, "server.ts": server}.items():
        repo.write(path, text)
    repo.commit("shop")
    build(repo.path, db, incremental=False)
    steps = [
        ("shop.ts", plugin.replace("'/x'", "'/z'"), {"GET /v1/shop/z"}),
        ("server.ts", server.replace("'/v1'", "'/v2'"), {"GET /v2/shop/z"}),
        ("server.ts", server.replace("app.register(shop, { prefix: '/shop' })", "app.get('/y', y)"), {"GET /v1/y", "GET /z?"}),
    ]
    for n, (path, text, routes) in enumerate(steps):
        repo.write(path, text)
        repo.commit(str(n))
        build(repo.path, db, incremental=True)
        build(repo.path, tmp_path / f"{n}.db", incremental=False)
        assert not stored_db_diff(db, tmp_path / f"{n}.db"), n
        assert _routes(load(db)) == routes, n
