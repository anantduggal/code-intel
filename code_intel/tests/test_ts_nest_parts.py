"""The two parts of a Nest route's address that stand between the global prefix and the controller: the version, and the path of the module."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.differential import Repo, build, load, stored_db_diff
from code_intel.tests.graph_fixture import build_graph
from code_intel.tests.test_ts_chained_apps import _routes

PACKAGE = {"package.json": '{"dependencies": {"@nestjs/common": "11", "@nestjs/core": "11"}}'}
FROM = "import { Controller, Get, Module, Version, VersioningType, VERSION_NEUTRAL } from '@nestjs/common'\nimport { NestFactory, RouterModule } from '@nestjs/core'\n"
V1 = "{ path: 'orders', version: '1' }"
URI = "app.enableVersioning()"
SHOP = "import { Shop } from './shop'\n"


def _controller(path: str = "'orders'", method: str = "") -> str:
    return f"{FROM}@Controller({path})\nexport class Orders {{ {method} @Get('latest') latest() {{ return [] }} }}\n"


def _module(name: str, inside: str, more: str = "") -> str:
    return f"{FROM}import {{ Orders }} from './orders'\n{more}@Module({{ {inside} }})\nexport class {name} {{}}\n"


def _files(controller: str, app: str = "", tree: str = "", more: str = "") -> dict[str, str]:
    main = f"{FROM}import {{ App }} from './app'\nasync function main() {{ const app = await NestFactory.create(App)\n{app}\nawait app.listen(80) }}\nmain()\n"
    imports = f"imports: [Shop, RouterModule.register({tree})]" if tree else "imports: [Shop]"
    shop = {"shop.ts": _module("Shop", "controllers: [Orders]"), "app.ts": _module("App", imports, SHOP + more)}
    return {**PACKAGE, "orders.ts": controller, "main.ts": main, **shop}


@pytest.mark.parametrize(
    ("controller", "app", "routes"),
    [
        (_controller(V1), URI, {"/v1/orders/latest"}),
        (_controller(V1), f"app.setGlobalPrefix('api')\n{URI}", {"/api/v1/orders/latest"}),
        (_controller("{ path: 'orders', version: ['1', '2'] }"), URI, {"/v1/orders/latest", "/v2/orders/latest"}),
        (_controller("{ path: 'orders', version: ['1', VERSION_NEUTRAL] }"), URI, {"/v1/orders/latest", "/orders/latest"}),
        (_controller(V1, "@Version('2')"), URI, {"/v2/orders/latest"}),
        (_controller(), "app.enableVersioning({ type: VersioningType.URI, defaultVersion: '1' })", {"/v1/orders/latest"}),
        (_controller(V1), "app.enableVersioning({ type: VersioningType.URI, prefix: 'ver' })", {"/ver1/orders/latest"}),
        (_controller(V1), "app.enableVersioning({ type: VersioningType.URI, prefix: false })", {"/1/orders/latest"}),
        (_controller(V1), "app.enableVersioning({ type: VersioningType.URI, prefix: '' })", {"/1/orders/latest"}),
        # exclude is asked without the version, for each apart
        (_controller(V1), f"app.setGlobalPrefix('api', {{ exclude: ['orders/latest'] }})\n{URI}", {"/v1/orders/latest"}),
        # no version in the address
        (_controller(V1), "", {"/orders/latest"}),
        (_controller(V1), "app.enableVersioning({ type: VersioningType.HEADER, header: 'v' })", {"/orders/latest"}),
        (_controller("{ path: 'orders', version: VERSION_NEUTRAL }"), URI, {"/orders/latest"}),
        # what the run alone knows
        (_controller("{ path: 'orders', version: process.env.V }"), URI, {"/orders/latest?"}),
        (_controller(V1), "app.enableVersioning(options())", {"/orders/latest?"}),
    ],
)
def test_the_version(tmp_path: Path, controller: str, app: str, routes: set[str]) -> None:
    assert _routes(build_graph(tmp_path, _files(controller, app))) == {f"GET {path}" for path in routes}


@pytest.mark.parametrize(
    ("tree", "more", "routes"),
    [
        ("[{ path: 'admin', module: Shop }]", "", "/admin/orders/latest"),
        ("[{ path: 'admin', children: [{ path: 'shop', module: Shop }] }]", "", "/admin/shop/orders/latest"),
        ("[{ path: 'admin', children: [Shop] }]", "", "/admin/orders/latest"),
        ("[{ path: 'a', module: Shop }, { path: 'b', module: Shop }]", "", "/b/orders/latest"),  # it has one path, the last
        ("[{ path: 'a', children: [{ path: 'x', module: Shop }] }, { path: 'b', module: Shop }]", "", "/b/orders/latest"),
        ("[...tree]", "const tree = [{ path: 'admin', module: Shop }]\n", "/admin/orders/latest"),
        ("tree", "const tree = [{ path: 'admin', module: Shop }]\n", "/admin/orders/latest"),
        ("makeTree()", "", "/orders/latest?"),
        ("[{ path: '{/:lang}', module: Shop }]", "", "/orders/latest /{lang}/orders/latest"),  # an optional part
    ],
)
def test_the_path_of_the_module(tmp_path: Path, tree: str, more: str, routes: str) -> None:
    assert _routes(build_graph(tmp_path, _files(_controller(), "", tree, more))) == {f"GET {route}" for route in routes.split()}


@pytest.mark.parametrize(
    ("shop", "route"),
    [
        ("const options = { controllers: [Orders] }\n@Module(options)\nexport class Shop {}", "/admin/orders/latest"),
        # nobody can say which controllers these list, so this one may be under the path of the module, too
        ("@Module({})\nexport class Shop { static forRoot() { return { module: Shop, controllers: [Orders] } } }", "/orders/latest?"),
        ("@Module(options())\nexport class Shop {}", "/orders/latest?"),
        ("const list = made()\n@Module({ controllers: list })\nexport class Shop {}", "/orders/latest?"),
        ("@Module({ controllers: [...made()] })\nexport class Shop {}", "/orders/latest?"),
        ("@Module({ ...made() })\nexport class Shop {}", "/orders/latest?"),
    ],
)
def test_a_module_that_says_its_controllers_in_another_way(tmp_path: Path, shop: str, route: str) -> None:
    files = _files(_controller(), "", "[{ path: 'admin', module: Shop }]")
    head = f"{FROM}import {{ Orders }} from './orders'\n"
    assert _routes(build_graph(tmp_path, {**files, "shop.ts": f"{head}{shop}\n"})) == {f"GET {route}"}


def test_a_module_in_a_package_of_its_own(tmp_path: Path) -> None:
    files = _files(_controller(), "", "[{ path: 'admin', module: Shop }]")
    lib = {f"libs/shop/{name}": files.pop(name) for name in ("shop.ts", "orders.ts")} | {"libs/shop/package.json": '{"name": "shop"}'}
    files["app.ts"] = files["app.ts"].replace("'./shop'", "'./libs/shop/shop'").replace("'./orders'", "'./libs/shop/orders'")
    named = {"package.json": PACKAGE["package.json"].replace("{", '{"name": "server", ', 1)}
    assert _routes(build_graph(tmp_path, {**files, **lib, **named})) == {"GET /admin/orders/latest"}


def test_the_request_of_a_page_reaches_the_route_with_all_five_parts(tmp_path: Path) -> None:
    files = _files(_controller(V1), f"app.setGlobalPrefix('api')\n{URI}", "[{ path: 'admin', module: Shop }]")
    page = {"page.ts": "export const load = () => fetch('/api/v1/admin/orders/latest')\n"}
    asked = [e.confidence for e in build_graph(tmp_path, {**files, **page}).iter_edges() if e.type == EdgeType.CALLS_ENDPOINT]
    assert asked == [0.95]


def test_each_app_has_its_own(tmp_path: Path) -> None:
    """Of two in one repository each, and the app of a test says nothing of the application."""
    test = f"{FROM}import {{ App }} from './app'\ntest('it', async () => {{ const app = await NestFactory.create(App)\n{URI} }})\n"
    one = {f"one/{path}": text for path, text in _files(_controller(V1), URI).items()}
    two = {f"two/{path}": text.replace("latest", "last") for path, text in (_files(_controller(V1)) | {"app.test.ts": test}).items()}
    own = f"{FROM}@Controller({V1.replace('orders', 'own')})\nexport class Own {{ @Get('it') it() {{ return [] }} }}\n"  # brought in by no app that is seen, and there is one test's
    one["one/own.test.ts"] = own
    names = {f"{app}/package.json": PACKAGE["package.json"].replace("{", f'{{"name": "{app}", ', 1) for app in ("one", "two")}
    assert _routes(build_graph(tmp_path, one | two | names)) == {"GET /v1/orders/latest", "GET /orders/last", "GET /v1/own/it"}


def test_an_edit_of_what_stands_in_another_file(tmp_path: Path) -> None:
    repo, db = Repo(tmp_path / "repo"), tmp_path / "graph.db"
    files = _files(_controller(V1), "", "[{ path: 'admin', module: Shop }]")
    for path, text in files.items():
        repo.write(path, text)
    repo.commit("shop")
    build(repo.path, db, incremental=False)
    steps = [
        ("main.ts", files["main.ts"].replace("await app.listen", f"{URI}\nawait app.listen"), "GET /v1/admin/orders/latest"),
        ("app.ts", files["app.ts"].replace("'admin'", "'back'"), "GET /v1/back/orders/latest"),
        ("shop.ts", files["shop.ts"].replace("controllers: [Orders]", ""), "GET /orders/latest?"),
    ]
    for n, (path, text, route) in enumerate(steps):
        repo.write(path, text)
        repo.commit(str(n))
        build(repo.path, db, incremental=True)
        build(repo.path, tmp_path / f"{n}.db", incremental=False)
        assert not stored_db_diff(db, tmp_path / f"{n}.db"), n
        assert _routes(load(db)) == {route}, n
