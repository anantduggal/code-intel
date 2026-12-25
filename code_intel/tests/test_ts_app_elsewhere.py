"""An app that comes from elsewhere: a route is set on what an expression stands for, and that is followed to the place that makes the app."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.tests.differential import Repo, build, load, stored_db_diff
from code_intel.tests.graph_fixture import build_graph
from code_intel.tests.test_ts_chained_apps import _routes

PACKAGE = {"package.json": '{"dependencies": {"express": "5", "fastify": "5", "hono": "4"}}'}
APP = "import express from 'express'\nexport const app = express()\nexport default app\n"
HONO = "import { Hono } from 'hono'\nexport const app = new Hono()\nexport default app\n"
MAKE = "import express from 'express'\nexport function createApp() { const app = express()\n  app.get('/health', x)\n  return app }\nfunction x() {}\n"
SERVER = "import express from 'express'\nexport class Base { app = express() }\n"
X = "function x() {}\nfunction y() {}\n"
ONE = {"GET /x"}
GETTER = """import express, { Router } from 'express'
class Part { router() { const own = Router()
  own.get('/x', x)
  return own } }
class Server { get app() { if (!this._app) { this._app = Server.app(this.config) }
    return this._app }
  static app(config) { const api = express()
    api.use('/', new Part().router())
    return api }
  start(options) { express().use(PATH, this.app) } }"""  # as parse-server has it


@pytest.mark.parametrize("app", [APP, HONO])
@pytest.mark.parametrize(
    "taken",
    [
        "import { app } from './app'\napp",
        "import server from './app'\nserver",
        "import * as all from './app'\nall.app",
        "import { app as server } from './index'\nserver",
        "const { app } = require('./app')\napp",
    ],
)
def test_an_app_of_another_file(tmp_path: Path, app: str, taken: str) -> None:
    files = {"app.ts": app, "index.ts": "export * from './app'\n", "routes.ts": f"{X}{taken}.get('/x', x)\n"}
    assert _routes(build_graph(tmp_path, {**PACKAGE, **files})) == ONE


@pytest.mark.parametrize(
    ("code", "routes"),
    [
        # a field, of the class, of the one it extends, of an instance, or handed in
        ("import express from 'express'\nexport class Server { app\n  constructor() { this.app = express() }\n  routes() { this.app.get('/x', x) }\n  start() { this.app.listen(80) } }", ONE),
        ("import { Base } from './server'\nexport class Server extends Base { routes() { this.app.get('/x', x).listen(80) } }", ONE),
        ("import { Base } from './server'\nconst server = new Base()\nserver.app.get('/x', x)\nserver.app.listen(80)", ONE),
        ("import { app } from './app'\nclass Routes { constructor(app) { this.app = app }\n  add() { this.app.get('/x', x) } }\nnew Routes(app).add()", ONE),
        ("import express from 'express'\nclass A { app = express.Router()\n  add() { this.app.get('/x', x) } }\nclass B { app = express()\n  add() { this.app.get('/y', y).listen(80) } }", {"GET /x?", "GET /y"}),
        # what a function gives back, at each call one of its own
        ("import { createApp } from './make'\nconst app = createApp()\napp.get('/x', x)\napp.listen(80)", {*ONE, "GET /health"}),
        ("import { createApp } from './make'\nconst a = createApp()\nconst b = createApp()\na.get('/x', x)\nb.use('/a', a)\nb.get('/y', y)\nb.listen(80)", {"GET /a/x", "GET /y", "GET /health", "GET /a/health"}),
        ("import { app } from './app'\nconst getApp = () => app\ngetApp().get('/x', x)", ONE),
        ("import { Base } from './server'\nclass Server extends Base { get() { return this.app } }\nconst server = new Server()\nserver.get().get('/x', x)\nserver.app.listen(80)", ONE),
        # a method of the class itself, which may have the name of one of its objects', and what is read like a field
        ("import express, { Router } from 'express'\nclass Shop { make() { return Router() }\n  static make() { return express() }\n  static start() { this.make().get('/x', x).listen(80) } }\nclass Admin extends Shop {}\nAdmin.make().get('/y', y).listen(81)\nnew Shop().make().get('/z', y)", {"GET /x", "GET /y", "GET /z?"}),
        (GETTER.replace("PATH", "'/api'"), {"GET /api/x"}),
        (GETTER.replace("PATH", "options.path"), {"GET /x?"}),
        # one of several that the same code makes is no server because nobody is seen to mount it; nor is one that a function is given to mount
        ("import express from 'express'\nexport class Server { app = express()\n  constructor() { this.app.get('/x', x) } }", {"GET /x?"}),
        ("import { createApp } from './make'\ncreateApp().get('/x', x)", {"GET /x?", "GET /health"}),
        ("import express from 'express'\nconst add = (to, path, part) => to.use(path, part)\nconst api = express()\napi.get('/x', x)\nadd(express(), '/api', api)", {"GET /x?"}),
        ("import express from 'express'\nexport class Server { start() { const app = express()\n    app.get('/x', x) } }", ONE),
        # nobody can say which of two, and what is no app
        ("import express, { Router } from 'express'\nconst app = process.env.V2 ? Router() : express()\napp.get('/x', x)", {"GET /x?"}),
        ("import express from 'express'\nimport { app as other } from './app'\nconst pick = (v2) => { if (v2) return other\n  return express() }\npick(1).get('/x', x)", {"GET /x?"}),
        ("import express, { Router } from 'express'\nclass Shop { app = express()\n  add() { this.app.get('/x', x) } }\nclass Admin extends Shop { app = Router() }\nexpress().use('/a', new Admin().app)", {"GET /x?"}),
        ("import { cache } from './cache'\ncache.get('/key', x)", set()),
        # nor beside a way that cannot be read, or that sets a path before the same app; one that gives it back unchanged says nothing new
        ("import { Hono } from 'hono'\nlet app = new Hono()\nif (process.env.V1) app = app.basePath('/v1')\napp.get('/x', x)", {"GET /x?"}),
        ("import express from 'express'\nconst start = (options) => { const app = options.app ?? express()\n  app.get('/x', x) }", {"GET /x?"}),
        ("import express from 'express'\nclass Part { app = express()\n  attach(app) { this.app = app\n    this.app.get('/x', x) } }", {"GET /x?"}),
        ("import express from 'express'\nconst guard = (app) => app.use(y)\nlet app = express()\napp = guard(app)\napp.get('/x', x)", ONE),
        ("import express from 'express'\nlet app = null\nconst start = () => { app = express()\n  app.get('/x', x) }\nconst stop = () => { app = undefined }", ONE),
        # one that a function keeps is the same at each call
        ("import express from 'express'\nlet app\nfunction getApp() { if (!app) app = express()\n  return app }\ngetApp().get('/x', x)\nexpress().use('/api', getApp())", {"GET /api/x"}),
        ("import express from 'express'\nclass Shop { get() { if (!this.app) this.app = express()\n    return this.app } }\nconst shop = new Shop()\nshop.get().get('/x', x)\nexpress().use('/api', shop.get())", {"GET /api/x"}),
        ("import express from 'express'\nlet app\nconst getApp = () => { if (app !== undefined) return app\n  app = express()\n  return app }\ngetApp().get('/x', x)\nexpress().use('/api', getApp())", {"GET /api/x"}),
        ("import express from 'express'\nlet app\nconst getApp = () => { app = app || express()\n  return app }\ngetApp().get('/x', x)\nexpress().use('/api', getApp())", {"GET /x?"}),
    ],
)  # fmt: skip
def test_what_gives_the_app(tmp_path: Path, code: str, routes: set[str]) -> None:
    beside = {"app.ts": APP, "make.ts": MAKE, "server.ts": SERVER, "cache.ts": "export const cache = new Map()\n"}
    files = {name: text for name, text in beside.items() if f"'./{name[:-3]}'" in code}
    assert _routes(build_graph(tmp_path, {**PACKAGE, **files, "routes.ts": X + code + "\n"})) == routes


ROUTES = "import { Router } from 'express'\nexport abstract class Routes { router = Router()\n  constructor() { this.router.get('/health', x) } }\nfunction x() {}\n"
PART = "import { Routes } from './base'\nexport class %s extends Routes { constructor() { super(); this.router.get('/%s', list) } }\nfunction list() {}\n"
HELPER = "export const secured = (router) => router.use((req, res, next) => next())\n"
TWO = {"GET /a/x", "GET /b/y"}
KEEPS = """class Part { %s
    return this.own } }
const get = () => new Part()
const one = %s
const two = %s
one.%s.get('/x', x)
two.%s.get('/y', y)
app.use('/a', one.%s).use('/b', two.%s)"""  # each object has a router of its own
ONCE = "if (!this.own) this.own = Router()"


def _keeps(how: str, made: str = "new Part()") -> str:
    head = f"get r() {{ {ONCE}" if how == "r" else f"r() {{ {ONCE}"
    return KEEPS % (head, made, made, how, how, how, how)


@pytest.mark.parametrize(
    ("code", "beside", "routes"),
    [
        # each class that inherits a router has one of its own, and so has each instance
        (
            "import { Orders } from './orders'\nimport { Bills } from './bills'\napp.use('/a', new Orders().router).use('/b', new Bills().router)",
            {"base.ts": ROUTES, "orders.ts": PART % ("Orders", "orders"), "bills.ts": PART % ("Bills", "bills")},
            {"GET /a/orders", "GET /b/bills", "GET /a/health", "GET /b/health"},
        ),
        (
            "class Part { router = Router() }\nconst a = new Part()\nconst b = new Part()\na.router.get('/x', x)\nb.router.get('/y', y)\napp.use('/a', a.router).use('/b', b.router)",
            {},
            TWO,
        ),
        # one that a method puts into a field is of the object, made at each call or once
        (
            "class Part { make() { this.r = Router()\n    return this.r } }\nconst a = new Part().make()\nconst b = new Part().make()\na.get('/x', x)\nb.get('/y', y)\napp.use('/a', a).use('/b', b)",
            {},
            TWO,
        ),
        (_keeps("r()"), {}, TWO),
        (_keeps("r"), {}, TWO),
        (
            "class Part { constructor() { this.own = Router() }\n  get r() { return this.own } }\nconst one = new Part()\nconst two = new Part()\none.r.get('/x', x)\ntwo.r.get('/y', y)\napp.use('/a', one.r).use('/b', two.r)",
            {},
            TWO,
        ),
        # of an object that a function gives nobody knows which it is
        (_keeps("r()", "get()"), {}, {"GET /x?", "GET /y?"}),
        (_keeps("r", "get()"), {}, {"GET /x?", "GET /y?"}),
        (
            "class Part { app = express()\n  constructor() { this.app.get('/x', x) } }\nconst get = () => new Part()\napp.use('/a', get().app)",
            {},
            {"GET /x?"},
        ),
        (
            "class Part { make() { this.app = express()\n    return this.app } }\nconst part = new Part()\napp.use('/a', part.make())\npart.app.get('/x', x)\nconst b = Router().get('/y', y)\napp.use('/b', b)",
            {},
            {"GET /x?", "GET /b/y"},
        ),
        # and one that is only noted outside is of the call
        (
            "let last\nconst make = () => { last = Router()\n  return last }\nconst a = make()\nconst b = make()\na.get('/x', x)\nb.get('/y', y)\napp.use('/a', a).use('/b', b)",
            {},
            TWO,
        ),
        # what a function gives back of its own arguments is what this call gives it
        (
            "import { secured } from './helper'\nconst a = secured(Router()).get('/x', x)\nconst b = secured(Router()).get('/y', y)\napp.use('/a', a).use('/b', b)",
            {"helper.ts": HELPER},
            TWO,
        ),
        (
            "const made = () => Router()\nconst part = () => made()\nconst a = part()\nconst b = part()\na.get('/x', x)\nb.get('/y', y)\napp.use('/a', a).use('/b', b)",
            {},
            TWO,
        ),
    ],
)
def test_two_that_the_same_code_makes(tmp_path: Path, code: str, beside: dict[str, str], routes: set[str]) -> None:
    """Neither has the routes of the other."""
    head = "import express, { Router } from 'express'\nconst app = express()\n"
    assert _routes(build_graph(tmp_path, {**PACKAGE, **beside, "main.ts": head + X + code + "\n"})) == routes


def test_a_way_through_very_many_functions(tmp_path: Path) -> None:
    """More of them than Python calls into each other: the plug-in would lose every route of the project."""
    chain = "".join(f"function f{n}() {{ return f{n + 1}() }}\n" for n in range(1500))
    code = f"import express from 'express'\n{X}{chain}const app = express()\nfunction f1500() {{ return app }}\nf0().get('/x', x)\n"
    assert _routes(build_graph(tmp_path, {**PACKAGE, "routes.ts": code})) == ONE


def test_an_edit_of_the_file_that_makes_the_app(tmp_path: Path) -> None:
    """After each update the routes are those of a build from nothing, in a file that is not edited itself."""
    repo, db = Repo(tmp_path / "repo"), tmp_path / "graph.db"
    main = "import express from 'express'\nimport { orders } from './orders'\nimport './routes'\nexpress().use('/v1', orders)\n"
    orders = "import { Router } from 'express'\nexport const orders = Router()\n"
    for path, text in {**PACKAGE, "orders.ts": orders, "main.ts": main, "routes.ts": f"{X}import {{ orders }} from './orders'\norders.get('/x', x)\n"}.items():  # fmt: skip
        repo.write(path, text)
    repo.commit("shop")
    build(repo.path, db, incremental=False)
    steps = [
        ("main.ts", main.replace("/v1", "/v2"), {"GET /v2/x"}),
        ("orders.ts", "export const orders = new Map()\n", set()),
        ("orders.ts", orders.replace("Router()\n", "Router().use((req, res, next) => next())\n"), {"GET /v2/x"}),
    ]
    for n, (path, text, routes) in enumerate(steps):
        repo.write(path, text)
        repo.commit(str(n))
        build(repo.path, db, incremental=True)
        build(repo.path, tmp_path / f"{n}.db", incremental=False)
        assert not stored_db_diff(db, tmp_path / f"{n}.db"), n
        assert _routes(load(db)) == routes, n


@pytest.mark.parametrize(
    ("routes", "main"),
    [
        ("export default (app) => { app.get('/x', x) }", "import * as routes from './routes'\nroutes.default(app)"),
        ("exports.attach = (app) => { app.get('/x', x) }", "const routes = require('./routes')\nroutes.attach(app)"),
        ("module.exports.attach = function (app) { app.get('/x', x) }", "const routes = require('./routes')\nroutes.attach(app)"),
        ("export const attach = (app) => { app.get('/x', x) }", "import { attach as add } from './routes'\nadd(app)"),
    ],
)
def test_a_function_without_a_name_that_is_given_the_app(tmp_path: Path, routes: str, main: str) -> None:
    files = {
        "routes.js": f"{X}{routes}\n",
        "main.js": f"const express = require('express')\nconst app = express()\n{main}\napp.listen(1)\n",
    }
    assert _routes(build_graph(tmp_path, {**PACKAGE, **files})) == ONE
