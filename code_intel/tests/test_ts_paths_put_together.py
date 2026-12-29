"""The path of a route or of a mount that is put together of constants, as the address of a request is, with one reader for both (``pipeline/ts_texts.py``)."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.differential import Repo, build, load, stored_db_diff
from code_intel.tests.graph_fixture import build_graph
from code_intel.tests.test_ts_chained_apps import _routes
from pipeline.frameworks.tsindex import TsIndex

EXPRESS = "import express, { Router } from 'express'\nconst list = (req, res) => res.json([])\nconst guard = (req, res, next) => next()\nconst app = express()\n"
ORDERS = "const orders = Router()\norders.get('/latest', list)\n"
FASTIFY = "import Fastify from 'fastify'\nconst list = async () => []\nasync function shop(server) { server.get('/orders', list) }\nconst app = Fastify()\n"
HONO = (
    "import { Hono } from 'hono'\nconst list = (c) => c.json([])\nconst orders = new Hono().get('/latest', list)\nconst app = new Hono()\n"
)
NEST = "import { Controller, Get } from '@nestjs/common'\nimport { NestFactory } from '@nestjs/core'\nimport { API, Area } from './paths'\n"
PATHS = "export const API = '/api'\nexport const SHOP = { orders: `${API}/orders`, old: { orders: '/v1/orders' } } as const\nexport enum Area { Orders = 'orders' }\nexport default { api: { prefix: '/api' } }\n"
FILES = {"package.json": '{"dependencies": {"express": "5", "fastify": "5", "hono": "4", "@nestjs/common": "11"}}', "paths.ts": PATHS}
ROUTE, LATEST = {"GET /api/orders"}, {"GET /api/orders/latest"}


def _of(folder: Path, code: str, **more: str) -> set[str]:
    return _routes(build_graph(folder, {**FILES, "a.ts": code + "\n", **{name.replace("_", "."): text for name, text in more.items()}}))


@pytest.mark.parametrize(
    ("code", "routes"),
    [
        ("const API = '/api'\napp.get(API + '/orders', list)", ROUTE),
        ("const API = '/api'\nconst ORDERS = `${API}/orders`\napp.route(ORDERS).get(list)", ROUTE),
        (
            "const V = 2\napp.get(`/v${V}/orders`, list)\napp.get('/w' + V + 1, list)\napp.get(`/x${V + 1}/orders`, list)",
            {"GET /v2/orders", "GET /w21", "GET /orders?"},
        ),
        ("import { API, SHOP } from './paths'\napp.get(`${API}/orders`, list)\napp.get(SHOP.old.orders, list)", {*ROUTE, "GET /v1/orders"}),
        ("import * as paths from './paths'\napp.get(paths.SHOP.orders, list)", ROUTE),
        ("import config from './paths'\napp.use(config.api.prefix, orders)", {"GET /api/latest"}),
        ("const API = '/api'\napp.use(API + '/orders', guard, orders)", LATEST),
        # a list is each of its paths
        ("const OLD = '/v1'\napp.get(['/orders', `${OLD}/orders`], list)", {"GET /orders", "GET /v1/orders"}),
        ("const PATHS = ['/api/orders', '/v2/orders']\napp.use(PATHS, orders)", {*LATEST, "GET /v2/orders/latest"}),
        # what the run alone knows: the end behind it is known, and nothing is certain
        ("app.get(`${process.env.BASE}/orders`, list)", {"GET /orders?"}),
        ("app.get(`/api/${process.env.VERSION}/orders`, list)", {"GET /orders?"}),
        ("app.get(`/orders/${process.env.LAST}`, list)", set()),
        ("app.use(process.env.BASE, orders)", {"GET /latest?"}),
        ("const API = process.env.API ?? '/api'\napp.use(API, orders)", {"GET /latest?"}),
        # a function is no path, and a name of which nothing is known may be one
        ("import { limit } from 'limits'\napp.use(guard, orders)\napp.use(limit, orders)", {"GET /latest"}),
        ("export function shop(config) { app.use(config.prefix, orders) }", {"GET /latest?"}),
    ],
)
def test_express(tmp_path: Path, code: str, routes: set[str]) -> None:
    assert _of(tmp_path, EXPRESS + (ORDERS if "orders)" in code else "") + code) == routes


@pytest.mark.parametrize(
    ("code", "routes"),
    [
        (FASTIFY + "const V = 'v1'\napp.register(shop, { prefix: `/${V}` })", {"GET /v1/orders"}),
        (FASTIFY + "const options = { prefix: '/v1' }\napp.register(shop, options)", {"GET /v1/orders"}),
        (FASTIFY + "app.register(shop, { ...settings() })", {"GET /orders?"}),
        (HONO + "const API = '/api'\napp.route(`${API}/orders`, orders)", LATEST),
        (HONO + "const API = '/api'\napp.basePath(API + '/v1').route('/orders', orders)", {"GET /api/v1/orders/latest"}),
        # behind ``await``, with a type: the grammar puts the operator into the call
        ("import Fastify from 'fastify'\nconst app = Fastify()\nasync function orders(shop) { shop.get('/latest', async () => []) }\nawait app.register<Options>(orders, { prefix: '/api/orders' })", LATEST),
        ("import Fastify from 'fastify'\nconst app = Fastify()\nawait app.get<{ Reply: Order[] }>('/api/orders/latest', async () => [])", LATEST),
        (NEST + "@Controller(`${API}/${Area.Orders}`)\nexport class Orders { @Get('latest') latest() { return 1 } }", LATEST),
        (NEST + "@Controller(`${process.env.API}/orders`)\nexport class Orders { @Get('latest') latest() { return 1 } }", {"GET /orders/latest?"}),
        (NEST + "@Controller('orders')\nexport class Orders { @Get() all() { return 1 } }\nconst made = NestFactory.create({ module: class App {}, controllers: [Orders] })\n(await made).setGlobalPrefix(process.env.API)", {"GET /orders?"}),
    ],
)  # fmt: skip
def test_the_others(tmp_path: Path, code: str, routes: set[str]) -> None:
    assert _of(tmp_path, code) == routes


@pytest.mark.parametrize(
    ("code", "routes"),
    [
        ("let API = '/api'\nif (process.env.OLD) API = '/v1'\napp.get(`${API}/orders`, list)", {"GET /orders?"}),
        ("var API = '/api'\nvar API = '/v1'\napp.get(`${API}/orders`, list)", {"GET /orders?"}),
        ("const SHOP = { api: '/api' }\nSHOP.api = process.env.API\napp.get(`${SHOP.api}/orders`, list)", {"GET /orders?"}),
        ("const API = '/v1'\nexport function shop() { const API = '/api'\napp.get(`${API}/orders`, list) }", ROUTE),
        ("const API = '/v1'\nexport function shop(API) { app.get(`${API}/orders`, list) }", {"GET /orders?"}),
    ],
)
def test_a_name_that_means_more_than_one_thing(tmp_path: Path, code: str, routes: set[str]) -> None:
    assert _of(tmp_path, EXPRESS + code) == routes


@pytest.mark.parametrize(
    "paths", ["const API = '/api'\nmodule.exports = { API }", "module.exports = { API: '/api' }", "exports.API = '/api'"]
)
@pytest.mark.parametrize("taken", ["const { API } = require('./shop')", "const { API } = { API: require('./shop').API }", "const shop = require('./shop')\nconst API = shop.API"])  # fmt: skip
def test_constants_of_a_commonjs_module(tmp_path: Path, paths: str, taken: str) -> None:
    code = f"const express = require('express')\n{taken}\nconst app = express()\napp.get(`${{API}}/orders`, (req, res) => res.json([]))\n"
    known = "= {" not in taken
    assert _routes(build_graph(tmp_path, {"package.json": FILES["package.json"], "a.js": code, "shop.js": paths + "\n"})) == (ROUTE if known else {"GET /orders?"})  # fmt: skip


SHOP = "export const SHOP = { api: '/api', old: { api: '/v1' }, port: 80 }\nexport const list = (req, res) => res.json([])\n"
OF_SHOP = "import { SHOP } from './shop'\n"
GET = "\napp.get(`${SHOP.api}/orders`, list)"


@pytest.mark.parametrize(
    ("code", "late", "routes"),
    [
        # a key that some place writes may be anything
        (OF_SHOP + "SHOP.api = process.env.API" + GET, "", {"GET /orders?"}),
        (OF_SHOP + "import './late'" + GET, OF_SHOP + "SHOP.api = '/late'", {"GET /orders?"}),
        (OF_SHOP + "import './late'" + GET, "import * as all from './index'\nObject.assign(all.SHOP, process.env)", {"GET /orders?"}),
        (OF_SHOP + "import './late'" + GET, "const shop = require('./shop')\nshop.SHOP['api'] = '/late'", {"GET /orders?"}),
        (OF_SHOP + "import './late'" + GET, "import { all } from './index'\nall.SHOP.api += '/late'", {"GET /orders?"}),
        ("const SHOP = { api: '/v1', ['api']: '/api' }" + GET, "", ROUTE),
        # one that goes on to who may write it is read, and not certain
        ("import { start } from 'start'\n" + OF_SHOP + "start(SHOP)" + GET, "", {"GET /api/orders?"}),
        # what is only read, written beside it, or written by a test stays certain
        (OF_SHOP + "import './late'" + GET, OF_SHOP + "const { port, old } = SHOP\nSHOP.port = 81\nconsole.log(SHOP, old)", ROUTE),
        (
            OF_SHOP + "import './late'" + GET,
            OF_SHOP + "import more, { PORT } from './more'\nstart(more)\nconsole.log(SHOP, PORT)",
            ROUTE,
        ),
        (OF_SHOP + GET, "import { SHOP } from './shop'\ntest('v2', () => { SHOP.api = '/v2' })", ROUTE),
    ],
)
def test_an_object_that_is_written_into(tmp_path: Path, code: str, late: str, routes: set[str]) -> None:
    more = {
        "more_js": "module.exports = { PORT: 80 }\n",
        "shop_ts": SHOP,
        "index_ts": "export * from './shop'\nexport * as all from './shop'\n",
        ("late_ts" if "late" in code else "late_test_ts"): late + "\n",
    }
    assert _of(tmp_path, EXPRESS + code, **more) == routes


@pytest.mark.parametrize(
    "code",
    [
        "import { SHOP as S } from './index'\napp.get(`${S.api}/orders`, list)",
        "import { BASE } from './index'\napp.get(`${BASE.api}/orders`, list)",
        "import { all } from './index'\napp.get(`${all.SHOP.api}/orders`, list)",
        "import { list as latest } from './index'\napp.get('/api/orders', latest)",
        "import { orders } from './index'\napp.use('/api/orders', orders)",
        "app.get('/a' + 'p' + 'i' + '/' + 'o' + 'r' + 'd' + 'e' + 'r' + 's', list)",
    ],
)
def test_a_file_that_hands_on_what_others_export(tmp_path: Path, code: str) -> None:
    index = "export * from './shop'\nexport * from './routes'\nexport { SHOP as BASE } from './shop'\nexport * as all from './shop'\n"
    routes = "import { Router } from 'express'\nimport { list } from './shop'\nexport const orders = Router()\norders.get('/', list)\n"
    found = _of(tmp_path, EXPRESS + code, shop_ts=SHOP, index_ts=index, routes_ts=routes)
    assert found - {"GET /?"} == ROUTE  # a router that nobody mounts


def test_files_that_hand_on_to_each_other_are_each_asked_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    asked, module = list[str](), TsIndex.module
    monkeypatch.setattr(TsIndex, "module", lambda self, path, **kw: asked.append(path) or module(self, path, **kw))
    circle = {f"b{n}_ts": "".join(f"export * from './b{other}'\n" for other in range(8) if other != n) for n in range(8)}
    code = "import { API, GONE } from './b7'\napp.get(`${API}/orders`, list)\napp.get(`${GONE}/x`, list)"
    assert _of(tmp_path, EXPRESS + code, **circle | {"b0_ts": circle["b0_ts"] + "export const API = '/api'\n"}) == {*ROUTE, "GET /x?"}
    assert len(asked) < 1000  # by every way there is, it were millions


def test_a_route_of_fastify_that_another_file_writes_whole(tmp_path: Path) -> None:
    """Its path is put together there, of a constant that a third file has, and its handler stands there."""
    route = "import { API } from './paths'\nexport const route = { method: 'GET', url: `${API}/orders`, handler: async () => [] }\n"
    code = "import Fastify from 'fastify'\nimport { route } from './route'\nconst app = Fastify()\napp.route(route)"
    assert _of(tmp_path, code, route_ts=route) == ROUTE


def test_an_edit_of_a_constant_in_another_file(tmp_path: Path) -> None:
    """The route, and the request that asks for it by the same constant, are those of a build from nothing."""
    repo, db = Repo(tmp_path / "repo"), tmp_path / "graph.db"
    server = EXPRESS.replace("\n", "\nimport { API } from './paths'\n", 1) + ORDERS + "app.use(`${API}/orders`, orders)\n"
    page = "import { API } from './paths'\nexport const latest = () => fetch(`${API}/orders/latest`)\n"
    for path, text in {**FILES, "server.ts": server, "page.ts": page}.items():
        repo.write(path, text)
    repo.commit("shop")
    build(repo.path, db, incremental=False)
    steps = [
        ("paths.ts", PATHS.replace("'/api'", "'/v2'", 1), {"GET /v2/orders/latest"}),
        ("paths.ts", PATHS.replace("'/api'", "process.env.API", 1), {"GET /orders/latest?"}),
    ]
    for n, (path, text, routes) in enumerate(steps):
        repo.write(path, text)
        repo.commit(str(n))
        build(repo.path, db, incremental=True)
        build(repo.path, tmp_path / f"{n}.db", incremental=False)
        assert not stored_db_diff(db, tmp_path / f"{n}.db"), n
        assert _routes(load(db)) == routes
        assert sum(e.type == EdgeType.CALLS_ENDPOINT for e in load(db).iter_edges()) == 1


def test_an_edit_of_a_file_that_writes_into_a_constant(tmp_path: Path) -> None:
    repo, db = Repo(tmp_path / "repo"), tmp_path / "graph.db"
    server = EXPRESS.replace("\n", "\n" + OF_SHOP, 1) + "app.get(`${SHOP.api}/orders`, list)\n"
    reads = OF_SHOP + "export const port = SHOP.port\n"
    for path, text in {**FILES, "server.ts": server, "shop.ts": SHOP, "late.ts": reads}.items():
        repo.write(path, text)
    repo.commit("shop")
    build(repo.path, db, incremental=False)
    for n, (late, routes) in enumerate([(reads + "SHOP.api = process.env.API\n", {"GET /orders?"}), (reads, ROUTE)]):
        repo.write("late.ts", late)
        repo.commit(str(n))
        build(repo.path, db, incremental=True)
        build(repo.path, tmp_path / f"{n}.db", incremental=False)
        assert not stored_db_diff(db, tmp_path / f"{n}.db"), n
        assert _routes(load(db)) == routes
