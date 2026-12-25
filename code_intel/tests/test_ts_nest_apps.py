"""Which app of Nest serves a controller, and so what stands before its path: an app is what ``NestFactory.create`` is given, with all that this imports."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.differential import Repo, build, load, stored_db_diff
from code_intel.tests.graph_fixture import build_graph
from code_intel.tests.test_ts_chained_apps import _routes

FROM = (
    "import { Controller, Get, Module, RequestMethod, VersioningType, forwardRef } from '@nestjs/common'\n"
    "import { NestFactory, RouterModule } from '@nestjs/core'\n"
)
VERSION = "app.enableVersioning({ type: VersioningType.URI, defaultVersion: '1' })"
API = "app.setGlobalPrefix('api')"
BOTH = {"GET /api/guests/me", "GET /api/orders/me"}


def _package(name: str) -> str:
    return f'{{"name": "{name}", "dependencies": {{"@nestjs/common": "11", "@nestjs/core": "11"}}}}'


def _start(module: str, more: str) -> str:
    return f"async function main() {{\n  const app = await NestFactory.create({module})\n  {more}\n  await app.listen(80)\n}}\nmain()\n"


# -- a repository of several packages, as `nest new` and Nx make it ------------------------------------------------------

LIB = {
    "package.json": '{"name": "shop", "workspaces": ["apps/*", "libs/*"]}',
    "libs/guests/package.json": _package("@shop/guests"),
    "libs/guests/src/guests.controller.ts": f"{FROM}@Controller('guests')\nexport class GuestsController {{ @Get('me') me() {{ return 1 }} }}\n",
    "libs/guests/src/index.ts": f"{FROM}import {{ GuestsController }} from './guests.controller'\n@Module({{ controllers: [GuestsController] }})\n"
    "export class GuestsModule { static forRoot() { return { module: GuestsModule } } }\n",
}


def _server(name: str, more: str, imports: str = "GuestsModule") -> dict[str, str]:
    module = (
        f"import {{ GuestsModule }} from '../../../libs/guests/src'\n@Module({{ imports: [{imports}] }})\nexport class AppModule {{}}\n"
    )
    return {
        f"apps/{name}/package.json": _package(name),
        f"apps/{name}/src/main.ts": f"{FROM}import {{ AppModule }} from './app.module'\n{_start('AppModule', more)}",
        f"apps/{name}/src/app.module.ts": f"{FROM}{module}",
    }


@pytest.mark.parametrize("is_one_package", [False, True])
@pytest.mark.parametrize(
    ("apps", "routes"),
    [
        (_server("api", API), {"/api/guests/me"}),
        (_server("api", VERSION), {"/v1/guests/me"}),
        (_server("api", f"{API}\n  {VERSION}", "GuestsModule.forRoot()"), {"/api/v1/guests/me"}),
        ({**_server("api", API), **_server("admin", "app.setGlobalPrefix('admin')")}, {"/api/guests/me", "/admin/guests/me"}),
        ({**_server("api", API), **_server("admin", "")}, {"/api/guests/me", "/guests/me"}),
    ],
)
def test_a_controller_has_a_route_in_each_app_that_takes_it(
    tmp_path: Path, apps: dict[str, str], routes: set[str], is_one_package: bool
) -> None:
    page = {"web/page.ts": "".join(f"export const load{n} = () => fetch('{path}')\n" for n, path in enumerate(sorted(routes)))}
    files = {path: text for path, text in {**LIB, **apps, **page}.items() if not (is_one_package and path.endswith("/package.json"))}
    graph = build_graph(tmp_path, files)
    assert _routes(graph) == {f"GET {path}" for path in routes}
    asked = {e.target_id: e.confidence for e in graph.iter_edges() if e.type == EdgeType.CALLS_ENDPOINT}
    assert asked == {f"endpoint:GET:{path}": 0.95 for path in routes}


# -- the ways to an app and to its modules, in one package ---------------------------------------------------------------


def _feature(name: str, path: str) -> dict[str, str]:
    controller = f"@Controller('{path}')\nexport class {name}Controller {{ @Get('me') me() {{ return 1 }} }}\n"
    return {f"src/{path}.ts": f"{FROM}{controller}@Module({{ controllers: [{name}Controller] }})\nexport class {name} {{}}\n"}


def _module(imports: str, more: str = "", name: str = "App") -> dict[str, str]:
    known = "import { Guests } from './guests'\nimport { Orders } from './orders'\n"
    return {f"src/{name.lower()}.ts": f"{FROM}{known}{more}\n@Module({{ imports: {imports} }})\nexport class {name} {{}}\n"}


def _main(code: str, name: str = "main") -> dict[str, str]:
    known = "import { App } from './app'\nimport { Admin } from './admin'\nimport { bootstrap, made, setup, Setup } from './start'\n"
    return {f"src/{name}.ts": f"{FROM}{known}{code}\n"}


SHOP = {"package.json": _package("shop"), **_feature("Guests", "guests"), **_feature("Orders", "orders")}
APART = {**_module("[Guests]"), **_module("[Orders]", name="Admin")}  # an app for each
START = {
    "src/start.ts": f"{FROM}export async function bootstrap(module, more) {{\n  const app = await NestFactory.create(module)\n  more?.(app)\n"
    "  await app.listen(80)\n}\n"
    "export const made = async (module) => {\n  const app = await NestFactory.create({ module: class Root {}, imports: [module] })\n"
    "  app.enableCors()\n  return app\n}\n"
    f"export function setup(app) {{ {API} }}\n"
}


def _told(what: str) -> dict[str, str]:
    """By a class that holds the app."""
    return {"src/start.ts": f"{FROM}export class Setup {{\n  constructor(private app) {{}}\n  run() {{ this.{what} }}\n}}\n"}


@pytest.mark.parametrize(
    ("files", "routes"),
    [
        # a function of the project makes the app
        ({**APART, **_main("bootstrap(App, (app) => { app.setGlobalPrefix('api') })\nbootstrap(Admin)")}, {"/api/guests/me", "/orders/me"}),
        (
            {
                **APART,
                **_main(f"async function main() {{ const app = await made(App); {API} }}\nmain()"),
                **_main("made(Admin).then((app) => app.listen(81))", "main.admin"),
            },
            {"/api/guests/me", "/orders/me"},
        ),
        ({**APART, **_main(f"async function main(name) {{ const app = await NestFactory.create(require(name)); {API} }}")}, {"/api/guests/me", "/api/orders/me"}),
        # another one says what is before its paths: for each app that is given to it
        ({**APART, **_main(_start("App", "setup(app)")), **_main(_start("Admin", "setup(app)"), "main.admin")}, {"/api/guests/me", "/api/orders/me"}),
        ({**APART, **_main(_start("App", "setup(app)")), **_main(_start("Admin", ""), "main.admin")}, {"/api/guests/me", "/orders/me"}),
        ({**APART, **_main(_start("App", "setup(app)")), "src/start.ts": "export const setup = (app) => app.setGlobalPrefix('api')\n"}, {"/api/guests/me", "/api/orders/me"}),
        ({**APART, "src/main.ts": f"import {{ NestFactory as Nest }} from '@nestjs/core'\nimport {{ App }} from './app'\n{_start('App', API)}".replace("NestFactory.create", "Nest.create")}, {"/api/guests/me", "/api/orders/me"}),
        # two apps that one function makes, and one that is made in a try or held by a class
        ({**APART, **_main(_start("App", f"{API}\n  const admin = await NestFactory.create(Admin)"))}, {"/api/guests/me", "/orders/me"}),
        (
            {
                **_module("[Guests, Orders]"),
                **_main(f"async function main() {{ let app\n  try {{ app = await NestFactory.create(App) }} catch {{ process.exit(1) }}\n  {API} }}\nmain()"),
            },
            {"/api/guests/me", "/api/orders/me"},
        ),
        (
            {
                **_module("[Guests, Orders]"),
                **_main("class Server {\n  async start() { this.app = await NestFactory.create(App); this.app.setGlobalPrefix('api') }\n}\nnew Server().start()"),
            },
            {"/api/guests/me", "/api/orders/me"},
        ),
        # a script makes the same app to write its documentation, and nobody else does
        ({**_module("[Guests, Orders]"), **_main(_start("App", API)), **_main("import * as Sentry from '@sentry/node'\nSentry.init()\n" + _start("App", "write(document(app))").replace("await app.listen(80)", ""), "docs")}, {"/api/guests/me", "/api/orders/me"}),
        ({**_module("[Guests, Orders]"), **_main(_start("App", f"{API}\n  serve(app)").replace("await app.listen(80)", ""))}, {"/api/guests/me", "/api/orders/me"}),
        ({**_module("[Guests]"), **_main(_start("App", API)), **_main(_start("App", "").replace("listen(80)", "init()"), "second")}, {"/api/guests/me", "/guests/me", "/orders/me?"}),
        ({**_module("[Guests]"), **_main("async function main() {\n  const apps = [await NestFactory.create(App), (await NestFactory.create(App)).setGlobalPrefix('v2')]\n  await Promise.all(apps.map((app) => app.listen(80)))\n}\nmain()")}, {"/guests/me", "/v2/guests/me", "/orders/me?"}),
        # ``await create<Express>(App)``, which the grammar reads as ``(await create)<Express>(App)``, and what is told in a row, or then
        ({**_module("[Guests]"), **_main(_start("App", API).replace("create(", "create<NestExpressApplication>("))}, {"/api/guests/me", "/api/orders/me"}),
        ({**APART, **_main("async function main() { const app = await made<Express>(App); app.setGlobalPrefix('api'); await app.listen<any>(80) }\nmain()")}, {"/api/guests/me", "/api/orders/me"}),
        ({**_module("[Guests]"), **_main(_start("App", f"app.setGlobalPrefix('api').enableCors().{VERSION[4:]}"))}, {"/api/v1/guests/me", "/api/v1/orders/me"}),
        ({**_module("[Guests]"), **_main(_start("App", "app.enableShutdownHooks().setGlobalPrefix('api')"))}, {"/api/guests/me", "/api/orders/me"}),
        ({**_module("[Guests]"), **_main("NestFactory.create(App).then((app) => {\n  app.setGlobalPrefix('api')\n  return app.listen(80)\n})")}, {"/api/guests/me", "/api/orders/me"}),
        # one that is made to read the settings, and one that a package starts
        ({**_module("[Guests]"), **_main("async function main() {\n  const settings = await NestFactory.create(App)\n  const port = settings.get(Config).port\n"
          "  await settings.close()\n  const app = await NestFactory.create<NestExpressApplication>(App, { cors: true })\n  app.setGlobalPrefix('api')\n  await app.listen(port, () => log(port))\n}\nmain()")}, {"/api/guests/me", "/api/orders/me"}),
        ({**_module("[Guests]"), **_main(_start("App", API)), **_main(_start("App", "app.setGlobalPrefix('v2')\n  serve(app)").replace("await app.listen(80)", ""), "cloud")}, {"/api/guests/me", "/v2/guests/me", "/orders/me?"}),
        # under a condition: with it or without
        ({**_module("[Guests]"), **_main(_start("App", f"if (process.env.API) {API}"))}, {"/guests/me?", "/orders/me?"}),
        ({**_module("[Guests]"), **_main(_start("App", f"{API}\n  if (process.env.V) {VERSION}"))}, {"/guests/me?", "/orders/me?"}),
        # one part that is known says nothing of the other
        ({**_module("[Guests]"), **_main(_start("App", f"{API}\n  new Setup(app).run()")), **_told(VERSION)}, {"/guests/me?", "/orders/me?"}),
        ({**_module("[Guests]"), **_main(_start("App", f"{VERSION}\n  new Setup(app).run()")), **_told(API)}, {"/v1/guests/me?", "/v1/orders/me?"}),
        # no app, so what it is told is nobody's
        ({**APART, **_main(_start("App", API)), **_main(_start("Admin", "").replace("create(", "createMicroservice("), "worker")}, {"/api/guests/me", "/api/orders/me"}),
        # two that serve put another part before what neither is seen to import
        ({**_module("[Guests]"), **_module("[]", name="Admin"), **_main(_start("App", API)), **_main(_start("Admin", "app.setGlobalPrefix('admin')"), "main.admin")}, {"/api/guests/me", "/orders/me?"}),
        ({**_module("[Guests, Orders]"), **_main(_start("App", API).replace("create(", "createApplicationContext("))}, {"/guests/me", "/orders/me"}),
        # what something else is told that has such a method, too
        ({**APART, **_main(_start("App", "")), "src/config.ts": f"{FROM}export class Config {{ set(config) {{ config.setGlobalPrefix('other') }} }}\n"}, {"/guests/me", "/orders/me?"}),
        ({**_module("[Guests]"), **_main(_start("App", "new Setup(app).run()")), **_told(API)}, {"/guests/me?", "/orders/me?"}),
        # a tree of paths is that of the app that imports it
        (
            {
                **_module("[Guests, RouterModule.register([{ path: 'v2', module: Guests }])]"),
                **_module("[Guests, Orders]", name="Admin"),
                **_main(_start("App", "") + _start("Admin", "").replace("main", "admin")),
            },
            {"/v2/guests/me", "/guests/me", "/orders/me"},
        ),
        # it may be started already, and Nest puts the addresses together then; what it gives may be, too, and that says nothing
        ({**_module("[Guests]"), **_main(_start("App", f"if (process.env.X) {{ await app.listen(1); return }}\n  {API}"))}, {"/guests/me?", "/orders/me?"}),
        ({**_module("[Guests, Orders]"), **_main(_start("App", f"await app.get(Cache).init()\n  {API}"))}, {"/api/guests/me", "/api/orders/me"}),
    ],
)  # fmt: skip
def test_the_app_that_a_prefix_is_of(tmp_path: Path, files: dict[str, str], routes: set[str]) -> None:
    assert _routes(build_graph(tmp_path, {**SHOP, **START, **files})) == {f"GET {path}" for path in routes}


@pytest.mark.parametrize(
    ("imports", "more", "routes"),
    [
        ("[Between]", "@Module({ imports: [forwardRef(() => Guests), Orders] })\nexport class Between {}", BOTH),
        (
            "[Between.on()]",
            "@Module({ imports: [Guests] })\nexport class Between { static on() { return { module: Between, imports: [Orders] } } }",
            BOTH,
        ),
        ("[Guests, Jwt.registerAsync({ imports: [Orders] })]", "import { Jwt } from '@nestjs/jwt'", BOTH),
        # under a condition: at this address, or nowhere
        ("[Guests, ...(process.env.X ? [Orders] : [])]", "", BOTH),
        ("[Guests, process.env.X && Orders].filter(Boolean)", "", BOTH),
        ("[Guests, ConditionalModule.registerWhen(Orders, 'X')]", "import { ConditionalModule } from '@nestjs/config'", BOTH),
        # what cannot be read: the only app there is gives it this address, or it has none
        ("all", "const all = [Guests]\nif (process.env.X) all.push(Orders)", BOTH),
        ("[Guests, ...loaded()]", "import { loaded } from 'some-package'", BOTH),
        ("all", "const all = [Guests, ...all]", BOTH),
    ],
)
def test_the_modules_that_an_app_imports(tmp_path: Path, imports: str, more: str, routes: set[str]) -> None:
    assert _routes(build_graph(tmp_path, {**SHOP, **_module(imports, more), **_main(_start("App", API))})) == routes


@pytest.mark.parametrize(
    ("exclude", "routes"),
    [
        ("['guests{/*rest}']", {"/guests/me", "/api/orders/me"}),
        ("['guests/(.*)']", {"/guests/me", "/api/orders/me"}),
        ("['guests/*']", {"/guests/me", "/api/orders/me"}),
        ("['Guests/:what/']", {"/guests/me", "/api/orders/me"}),
        ("['guests', 'guests/me/*']", {"/api/guests/me", "/api/orders/me"}),
        ("[{ path: ':any/me', method: RequestMethod.GET }]", {"/guests/me", "/orders/me"}),
        ("[{ path: ':any/me', method: RequestMethod.POST }]", {"/api/guests/me", "/api/orders/me"}),
        # worked out of what is known: the routes of ghostfolio
        (
            "[`${ROUTE.substring(1)}{/*rest}`, ...LANGUAGES.map((language) => { return `/${language}{/*rest}` })]",
            {"/guests/me", "/api/orders/me"},
        ),
        ("LANGUAGES.map((path) => ({ path, method: RequestMethod.ALL }))", {"/api/guests/me", "/api/orders/me"}),
        ("[...loaded().map((language) => `/${language}{/*rest}`)]", {"/guests/me?", "/orders/me?"}),
        ("[ROUTE.substring(START)]", {"/guests/me?", "/orders/me?"}),
        ("[`${ROUTE.substring(7, 1)}{/*rest}`]", {"/guests/me", "/api/orders/me"}),
        # one that cannot be read may be any path
        ("['guests/me', process.env.OUT]", {"/guests/me", "/orders/me?"}),
        ("['guests/:id(\\\\d+)']", {"/guests/me?", "/orders/me?"}),
    ],
)
def test_the_paths_that_a_prefix_leaves_out(tmp_path: Path, exclude: str, routes: set[str]) -> None:
    known = "const ROUTE = '/guests'\nconst LANGUAGES = ['de', 'en'] as const\n"
    main = _main(known + _start("App", f"app.setGlobalPrefix('api', {{ exclude: {exclude} }})"))
    assert _routes(build_graph(tmp_path, {**SHOP, **_module("[Guests, Orders]"), **main})) == {f"GET {path}" for path in routes}


def test_the_app_of_a_test(tmp_path: Path) -> None:
    """It says nothing of the application's controllers, nor the application of a test's own. Each call of the function that makes it makes another."""
    own = "@Controller('own')\nclass Own { @Get('it') it() { return 1 } }\n@Module({ controllers: [Own] })\nclass OwnModule {}\n"
    other = own.replace("own'", "other'").replace("Own", "Other")
    tests = {
        "test/create.ts": f"{FROM}import {{ Test }} from '@nestjs/testing'\nexport async function create(module, more) {{\n"
        "  const made = await Test.createTestingModule({ imports: [module] }).compile()\n  const app = made.createNestApplication()\n"
        "  more?.(app)\n  return app\n}\n",
        "test/app.test.ts": f"{FROM}import {{ App }} from '../src/app'\nimport {{ create }} from './create'\n{own}{other}"
        "let app\nbeforeEach(async () => { app = await create(App) })\n"
        "test('own', () => create(OwnModule, (app) => app.setGlobalPrefix('test')))\ntest('other', () => create(OtherModule))\n",
    }
    files = {**SHOP, **_module("[Guests, Orders]"), **_main(_start("App", API)), **tests}
    assert _routes(build_graph(tmp_path, files)) == {*BOTH, "GET /test/own/it", "GET /other/it"}


def test_an_edit_of_an_app_and_of_what_it_imports(tmp_path: Path) -> None:
    """The controller stays as it is."""
    repo, db = Repo(tmp_path / "repo"), tmp_path / "graph.db"
    files = {**LIB, **_server("api", API), **_server("admin", "")}
    for path, text in files.items():
        repo.write(path, text)
    repo.commit("shop")
    build(repo.path, db, incremental=False)
    main, admin = "apps/api/src/main.ts", "apps/admin/src/app.module.ts"
    steps = [
        (main, files[main].replace("'api'", "'v2'"), {"/v2/guests/me", "/guests/me"}),
        (admin, files[admin].replace("imports: [GuestsModule]", ""), {"/v2/guests/me"}),
        (admin, files[admin], {"/v2/guests/me", "/guests/me"}),
        (main, None, {"/guests/me"}),
    ]
    for n, (path, text, routes) in enumerate(steps):
        repo.write(path, text) if text is not None else (repo.path / path).unlink()
        repo.commit(str(n))
        build(repo.path, db, incremental=True)
        build(repo.path, tmp_path / f"{n}.db", incremental=False)
        assert not stored_db_diff(db, tmp_path / f"{n}.db"), n
        assert _routes(load(db)) == {f"GET {path}" for path in routes}, n
