"""Incremental Nest builds must see the same apps, handlers and source lines as a fresh build."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from code_intel.tests.differential import Repo, build, load
from code_intel.tests.test_frameworks_ts import _same_store
from code_intel.tests.test_ts_chained_apps import _routes
from code_intel.tests.test_ts_nest_apps import API, BOTH, FROM, LIB, SHOP, VERSION, _main, _module, _server, _start
from pipeline import file_state
from pipeline.frameworks.ts_nest import NestPlugin


def _updates(tmp_path: Path, files: dict[str, str], path: str, before: set[str], edits: list[tuple[str, set[str]]]) -> list[int]:
    """Count whole resolutions only during the updates. Compare each published graph, including its notes."""
    repo = Repo(tmp_path / "repo")
    db = tmp_path / "incremental" / "graph.db"
    for name, text in files.items():
        repo.write(name, text)
    for n in range(8):  # Keep a one-file change below the full-build threshold.
        repo.write(f"src/item{n}.ts", f"export const item{n} = {n};\n")
    repo.commit("before")
    counts = []
    with patch.object(file_state, "CLOCK_TICK_NS", 0):  # Trust the same file stamps in both builds.
        build(repo.path, db, incremental=False)
        assert _routes(load(db)) == before
        for n, (source, routes) in enumerate(edits):
            repo.write(path, source)
            repo.commit(f"edit {n}")
            with patch.object(NestPlugin, "_resolve", autospec=True, side_effect=NestPlugin._resolve) as resolve:
                assert "Incremental build complete" in build(repo.path, db, incremental=True)
                counts.append(resolve.call_count)
            fresh = tmp_path / f"fresh{n}" / "graph.db"
            build(repo.path, fresh, incremental=False)
            assert _routes(load(db)) == routes
            _same_store(db, fresh)
    return counts


def test_controller_body_keeps_both_apps_and_moves_the_next_handler(tmp_path: Path) -> None:
    path = "libs/guests/src/guests.controller.ts"
    controller = (
        "import { Controller, Get } from '@nestjs/common'\n@Controller('guests')\nexport class GuestsController {\n"
        "  @Get('me') me() { return 1 }\n  @Get('next') next() { return 2 }\n}\n"
    )
    api = "app.setGlobalPrefix('api', { exclude: [{ path: 'Guests/me', method: RequestMethod.GET }] })\n" + VERSION
    files = {**LIB, **_server("api", api), **_server("admin", "app.setGlobalPrefix('admin')"), path: controller}
    routes = {"GET /v1/guests/me", "GET /api/v1/guests/next", "GET /admin/guests/me", "GET /admin/guests/next"}
    first = controller.replace("return 1", "return 3")
    second = first.replace("return 3", "\n    return 4\n  ")
    assert _updates(tmp_path, files, path, routes, [(first, routes), (second, routes)]) == [0, 0]


@pytest.mark.parametrize("starts_app", [False, True], ids=["ordinary-method", "changes-both-prefixes"])
def test_controller_method_can_configure_another_controller(tmp_path: Path, starts_app: bool) -> None:
    path = "src/guests.controller.ts"
    guests = (
        FROM
        + "import { GuestsController } from './guests.controller'\n@Module({ controllers: [GuestsController] })\nexport class Guests {}\n"
    )
    files = {**SHOP, **_module("[Guests, Orders]"), "src/guests.ts": guests}
    source = "import { Controller, Get } from '@nestjs/common'\n"
    if starts_app:
        source += "import { NestFactory } from '@nestjs/core'\nimport { App } from './app'\n"
        body = "const app = await NestFactory.create(App); app.setGlobalPrefix('old'); await app.listen(80)"
        after = {"GET /new/guests/me", "GET /new/orders/me"}
    else:
        files.update(_main(_start("App", "app.setGlobalPrefix('old')")))
        body = "return 'old'"
        after = {"GET /old/guests/me", "GET /old/orders/me"}
    files[path] = source + f"@Controller('guests')\nexport class GuestsController {{ @Get('me') async me() {{ {body} }} }}\n"
    before = {"GET /old/guests/me", "GET /old/orders/me"}
    changed = files[path].replace("'old'", "'new'")
    assert _updates(tmp_path, files, path, before, [(changed, after)]) == [1 if starts_app else 0]


@pytest.mark.parametrize("binding", ["{ name: alias } = require('./options')", "alias = require('./options').default"])
def test_nested_require_in_a_controller(tmp_path: Path, binding: str) -> None:
    path = "libs/guests/src/guests.controller.ts"
    source = (
        LIB[path].replace(FROM, "import { Controller, Get } from '@nestjs/common'\n").replace("return 1", f"const {binding}; return alias")
    )
    files = {**LIB, **_server("api", API), path: source}
    routes = {"GET /api/guests/me"}
    assert _updates(tmp_path, files, path, routes, [(source.replace("alias", "other"), routes)]) == [1]


def test_an_imported_prefix_and_a_new_writer(tmp_path: Path) -> None:
    main = _main("import { CFG } from './options'\n" + _start("App", "app.setGlobalPrefix(CFG.root)"))
    options = "export const CFG = { root: 'shop' }\n"
    files = {**SHOP, **_module("[Guests, Orders]"), **main, "src/options.ts": options, "src/helper.ts": "export function set() {}\n"}
    before = {"GET /shop/guests/me", "GET /shop/orders/me"}
    prefix = options.replace("'shop'", "'api'")
    assert _updates(tmp_path / "prefix", files, "src/options.ts", before, [(prefix, BOTH)]) == [1]
    writer = "import { CFG } from './options'\nCFG.root = 'api'\n"
    assert _updates(tmp_path / "writer", files, "src/helper.ts", before, [(writer, {"GET /guests/me?", "GET /orders/me?"})]) == [1]


@pytest.mark.parametrize("factory", [True, False], ids=["dynamic-module", "forward-ref"])
def test_only_one_app_stops_serving_orders(tmp_path: Path, factory: bool) -> None:
    if factory:
        module = _module(
            "[Between.on()]",
            "@Module({ imports: [Guests] })\nexport class Between { static on() { return { module: Between, imports: [Orders] } } }",
        )
        changed = module["src/app.ts"].replace("[Orders]", "[]")
    else:
        module = _module("[Guests, forwardRef(() => Orders)]")
        changed = module["src/app.ts"].replace("() => Orders", "() => Guests")
    admin = _main(_start("Admin", "app.setGlobalPrefix('admin')"), "admin-main")
    files = {**SHOP, **module, **_module("[Orders]", name="Admin"), **_main(_start("App", API)), **admin}
    before = {*BOTH, "GET /admin/orders/me"}
    assert _updates(tmp_path, files, "src/app.ts", before, [(changed, before - {"GET /api/orders/me"})]) == [1]


def test_another_package_drops_a_module(tmp_path: Path) -> None:
    files = {**LIB, **_server("api", API), **_server("admin", "app.setGlobalPrefix('admin')")}
    path = "apps/admin/src/app.module.ts"
    changed = files[path].replace("imports: [GuestsModule]", "imports: []")
    before = {"GET /api/guests/me", "GET /admin/guests/me"}
    assert _updates(tmp_path, files, path, before, [(changed, {"GET /api/guests/me"})]) == [1]


@pytest.mark.parametrize("bridge", [False, True], ids=["direct", "transitive"])
def test_type_import_can_make_a_test_app_visible(tmp_path: Path, bridge: bool) -> None:
    path = "src/helper.ts"
    app = (
        FROM
        + "import { App } from '../src/app'\nexport interface Options { value: string }\n"
        + _start("App", "app.setGlobalPrefix('test')")
    )
    files = {**SHOP, **_module("[Guests, Orders]"), **_main(_start("App", API)), "test/second.test.ts": app, path: "export const v = 1\n"}
    if bridge:
        files["test/bridge.test.ts"] = "import type { Options } from './second.test'\nexport type Wrapped = Options\n"
        added = "import type { Wrapped } from '../test/bridge.test'\n"
    else:
        added = "import type { Options } from '../test/second.test'\n"
    after = {*BOTH, "GET /test/guests/me", "GET /test/orders/me"}
    assert _updates(tmp_path, files, path, BOTH, [(added + files[path], after)]) == [1]
