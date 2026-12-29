"""Framework plug-ins for TypeScript / JavaScript (pipeline/frameworks: Express, NestJS, Next.js).

Each test builds a small shop-domain site through ``code-intel build --repo SITE --frontend SITE`` (the real CLI,
so the frontend root reaches the framework stage the way a user's build passes it) and reads the graph back.
"""

from __future__ import annotations

import gc
import subprocess
import textwrap
import weakref
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("tree_sitter_typescript")

from click.testing import CliRunner
from tree_sitter import Language, Parser

import pipeline
from code_intel.cli import cli
from code_intel.constants import EdgeType, NodeKind
from code_intel.db import GraphStore
from code_intel.graph import KnowledgeGraph
from code_intel.graph_diff import load_graph
from code_intel.tests.differential import Repo, build, load, stored_db_diff
from pipeline import file_state, ts_parser
from pipeline.frameworks import context, routes, ts_nest_apps, ts_next, tsast
from pipeline.frameworks.context import FrameworkCtx
from pipeline.frameworks.ts_express import ExpressPlugin, _FileScan
from pipeline.frameworks.ts_next import NextPlugin
from pipeline.frameworks.tsindex import TsIndex
from pipeline.parse_cache import parse_session
from pipeline.ts_parser import parse_file

_GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]


def _build(tmp_path: Path, files: dict[str, str]):
    site = tmp_path / "site"
    for rel, text in files.items():
        p = site / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(text).lstrip(), encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=site, check=True)
    subprocess.run([*_GIT, "add", "-A"], cwd=site, check=True)
    subprocess.run([*_GIT, "commit", "-q", "-m", "init"], cwd=site, check=True)
    db = tmp_path / "out" / "graph.db"
    res = CliRunner().invoke(cli, ["build", "--repo", str(site), "--frontend", str(site), "--db", str(db)])
    assert res.exit_code == 0, res.output
    return load_graph(db.parent)


def _routes(graph) -> dict[tuple[str, str], set[str]]:
    handlers: dict[str, set[str]] = {}
    for e in graph.iter_edges():
        if e.type == EdgeType.ROUTES_TO:
            handlers.setdefault(e.source_id, set()).add(e.target_id)
    return {tuple(n.name.split(" ", 1)): handlers.get(n.id, set()) for n in graph.iter_nodes() if n.kind == NodeKind.ENDPOINT}


def _meta(graph, node_id: str) -> dict:
    node = graph.get_node(node_id)
    assert node is not None, node_id
    return node.metadata or {}


def _status(graph, node_id: str) -> tuple[str | None, str]:
    m = _meta(graph, node_id)
    return m.get("dead_status"), m.get("alive_reason") or ""


F = "frontend/"


def _native_parses(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Language | None, bytes]]:
    parsed: list[tuple[Language | None, bytes]] = []
    parse = Parser.parse

    def count(parser, source, *args, **kwargs):
        parsed.append((parser.language, source))
        return parse(parser, source, *args, **kwargs)

    monkeypatch.setattr(Parser, "parse", count)
    return parsed


def test_routes_use_the_first_parse_even_when_the_file_is_edited(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"dependencies":{"express":"5"}}')
    first = 'import express from "express"; const app = express(); app.get("/cart", cart); function cart() {}\n'
    second = first.replace("/cart", "/basket")
    repo.write("shop.js", first)
    repo.commit("shop")
    db = tmp_path / "state" / "graph.db"
    parsed = _native_parses(monkeypatch)
    tree = FrameworkCtx.tree

    def edit(ctx, graph_path, language="python"):
        if graph_path == "shop.js" and language == "typescript":
            repo.write(graph_path, second)
        return tree(ctx, graph_path, language)

    with monkeypatch.context() as changes:
        changes.setattr(FrameworkCtx, "tree", edit)
        build(repo.path, db, incremental=False)
    assert _routes(load(db)) == {("GET", "/cart"): {"shop.js:cart:Function"}}
    build(repo.path, db, incremental=False)
    assert _routes(load(db)) == {("GET", "/basket"): {"shop.js:cart:Function"}}
    versions = [first.encode(), second.encode()]
    assert [source for _, source in parsed if source in versions] == versions


def test_identical_routers_resolve_their_own_handlers(tmp_path: Path) -> None:
    files = {
        "package.json": '{"dependencies":{"express":"5"}}',
        "app.ts": """
            import express from "express";
            import cart from "./cart/routes";
            import orders from "./orders/routes";
            const app = express();
            app.use("/cart", cart);
            app.use("/orders", orders);
        """,
    }
    for folder in ("cart", "orders"):
        files[f"{folder}/routes.ts"] = """
            import { Router } from "express";
            import { handle } from "./service";
            const router = Router();
            router.get("/", handle);
            export function run() { return handle(); }
            export default router;
        """
        files[f"{folder}/service.ts"] = f'export function handle() {{ return "{folder}"; }}'
    graph = _build(tmp_path, files)
    routes = _routes(graph)
    for folder in ("cart", "orders"):
        handler = f"{F}{folder}/service.ts:handle:Function"
        caller = f"{F}{folder}/routes.ts:run:Function"
        assert routes["GET", f"/{folder}"] == {handler}
        assert {e.target_id for e in graph.iter_edges() if e.type == EdgeType.CALLS and e.source_id == caller} == {handler}


def test_frameworks_see_original_typescript_and_component_syntax(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = FrameworkCtx(KnowledgeGraph(), [("", tmp_path)])
    raw = b'export type Order = import("./orders").Order[];'
    assertion = b"const item = <Order>value"
    files = {"order.ts": raw, "cart.ts": assertion, "cart.tsx": assertion, "shop.vue": b'<script lang="ts">const cart = 1</script>'}
    parsed = _native_parses(monkeypatch)
    with parse_session():
        for path, source in files.items():
            (tmp_path / path).write_bytes(source)
            result = parse_file(path, source)
            tree = ctx.tree(path, "typescript")
            assert tree.language == result.tree.language
            assert tree.root_node.text == result.source
            if path == "order.ts":
                assert result.tree.root_node.text != raw
            assert parsed.count((tree.language, result.source)) == 1
        assert ctx.tree("cart.ts", "typescript").language != ctx.tree("cart.tsx", "typescript").language


EXPRESS = {
    "package.json": '{"dependencies": {"express": "5.1.0"}}',
    "src/server.ts": """
        import express from "express";
        import orders from "./routes/orders";
        import { requireUser } from "./auth";
        const app = express();
        app.use(requireUser);
        app.use("/api/orders", orders);
        app.get("/health", health);
        if (app.get("env") === "dev") { app.set("trust proxy", 1); }
        require("./routes/cart")(app);
        function health(req, res) { res.send("ok"); }
        export default app;
    """,
    "src/auth.ts": "export function requireUser(req, res, next) { next(); }\n",
    "src/routes/orders.ts": """
        import { Router } from "express";
        import * as handlers from "../handlers";
        const router = Router();
        router.get("/", handlers.listOrders);
        router.get("/:orderId(\\\\d+)", handlers.getOrder);
        router.route("/:orderId/items").get(handlers.listItems).post(handlers.addItem);
        export default router;
    """,
    "src/handlers.ts": """
        export function listOrders(req, res) {}
        export function getOrder(req, res) {}
        export function listItems(req, res) {}
        export function addItem(req, res) {}
        export function neverRouted() {}
    """,
    "src/routes/cart.js": """
        module.exports = function (app) {
          app.delete("/cart/:itemId", removeItem);
        };
        function removeItem(req, res) {}
    """,
    "src/routes/stray.ts": """
        import express from "express";
        export const stray = express.Router();
        stray.post("/refunds", (req, res) => {});
    """,
}


def test_express_routes_compose_mounts_across_files(tmp_path: Path) -> None:
    graph = _build(tmp_path, EXPRESS)
    got = _routes(graph)
    h = f"{F}src/handlers.ts"
    assert got[("GET", "/api/orders")] == {f"{h}:listOrders:Function"}  # router.get("/") under "/api/orders"
    assert got[("GET", "/api/orders/{orderId}")] == {f"{h}:getOrder:Function"}  # ":orderId(\\d+)"
    assert got[("GET", "/api/orders/{orderId}/items")] == {f"{h}:listItems:Function"}
    assert got[("POST", "/api/orders/{orderId}/items")] == {f"{h}:addItem:Function"}
    assert got[("GET", "/health")] == {f"{F}src/server.ts:health:Function"}
    assert got[("DELETE", "/cart/{itemId}")] == {f"{F}src/routes/cart.js:removeItem:Function"}  # installer
    assert ("GET", "/env") not in got  # app.get("env") reads a setting
    stray = _meta(graph, "endpoint:POST:/refunds")  # a Router() nothing visibly mounts
    assert stray["prefix_dynamic"] is True and stray["framework"] == "express"
    assert _meta(graph, "endpoint:GET:/health").get("prefix_dynamic") is None
    # handlers and middleware are alive; an unrouted export is not kept alive by the framework
    assert _status(graph, f"{h}:getOrder:Function")[0] == "alive"
    assert "middleware" in _status(graph, f"{F}src/auth.ts:requireUser:Function")[1]
    assert "alive_framework" not in _status(graph, f"{h}:neverRouted:Function")[1]


NEST = {
    "package.json": '{"dependencies": {"@nestjs/core": "11.0.0", "@nestjs/common": "11.0.0"}}',
    "src/main.ts": """
        import { NestFactory } from "@nestjs/core";
        import { AppModule } from "./app.module";
        async function bootstrap() {
          const app = await NestFactory.create(AppModule);
          app.setGlobalPrefix("api");
          await app.listen(3000);
        }
        bootstrap();
    """,
    "src/app.module.ts": """
        import { Module } from "@nestjs/common";
        import { OrdersController } from "./orders.controller";
        import { OrdersService } from "./orders.service";
        @Module({ controllers: [OrdersController], providers: [OrdersService] })
        export class AppModule {}
    """,
    "src/orders.controller.ts": """
        import { Body, Controller, Delete, Get, Param, Post } from "@nestjs/common";
        import { OrdersService } from "./orders.service";
        @Controller({ path: "orders" })
        export class OrdersController {
          constructor(private readonly orders: OrdersService) {}
          @Get()
          list() { return this.orders.all(); }
          @Get(":id")
          get(@Param("id") id: string) { return this.orders.one(id); }
          @Post()
          create(@Body() body: unknown) { return body; }
          @Delete([":id", ":id/cancel"])
          cancel(@Param("id") id: string) { return id; }
          private helper() { return 1; }
        }
    """,
    "src/orders.service.ts": """
        import { Injectable, OnModuleInit } from "@nestjs/common";
        @Injectable()
        export class OrdersService implements OnModuleInit {
          onModuleInit() {}
          all() { return []; }
          one(id: string) { return id; }
        }
    """,
}


def test_nest_releases_its_route_reader_after_resolution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    readers: list[weakref.ref[FrameworkCtx]] = []
    fronts = ts_nest_apps.NestApps.fronts

    def watched(apps: ts_nest_apps.NestApps, controller: ts_nest_apps.ClassAt):
        readers.append(weakref.ref(apps.ctx))
        return fronts(apps, controller)

    monkeypatch.setattr(ts_nest_apps.NestApps, "fronts", watched)
    enabled = gc.isenabled()
    gc.disable()
    try:
        files = dict(NEST)
        files["src/main.ts"] = files["src/main.ts"].replace(
            'setGlobalPrefix("api")', 'setGlobalPrefix("api", { exclude: ["//orders".slice(1).substring(1)] })'
        )
        assert _routes(_build(tmp_path, files))["GET", "/orders"]
        assert readers and all(reader() is None for reader in readers)
    finally:
        if enabled:
            gc.enable()


def _same_store(db: Path, fresh: Path) -> None:
    assert stored_db_diff(db, fresh) == ""
    stores = [GraphStore(path) for path in (db, fresh)]
    try:
        for store in stores:
            store.init_db(read_only=True)
        for sql in ("SELECT * FROM FileWords ORDER BY path", "SELECT * FROM Kept ORDER BY name"):
            assert stores[0].query(sql) == stores[1].query(sql)
    finally:
        for store in stores:
            store.close()


def _nest_with_setup() -> dict[str, str]:
    files = dict(NEST)
    files[".code-intel.toml"] = '[frameworks]\nenabled = ["nestjs"]\n'
    files["src/setup.ts"] = 'export function setup(app) { app.setGlobalPrefix("api"); }\n'
    files["src/main.ts"] = 'import { setup } from "./setup";\n' + files["src/main.ts"].replace('app.setGlobalPrefix("api")', "setup(app)")
    files.update({f"src/item{n}.ts": f"export const item{n} = {n};\n" for n in range(8)})
    return files


@pytest.mark.parametrize("during_update", [False, True])
def test_nest_rechecks_unreadable_setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, during_update: bool) -> None:
    monkeypatch.setattr(file_state, "CLOCK_TICK_NS", 0)
    repo = Repo(tmp_path / "repo")
    files = _nest_with_setup()
    files["src/empty.ts"] = ""
    for path, text in files.items():
        repo.write(path, text)
    repo.commit("before")
    db, fresh = tmp_path / "db" / "graph.db", tmp_path / "fresh" / "graph.db"
    if during_update:
        build(repo.path, db, incremental=False)
        assert _routes(load(db))["GET", "/api/orders"]
        repo.write("src/new.ts", "export const added = true;\n")
        repo.commit("force route resolution")

    read = context.read_source
    failed = False

    def fail_once(path: Path) -> bytes:
        nonlocal failed
        if path.name == "setup.ts" and not failed:
            failed = True
            raise OSError("transient read failure")
        return read(path)

    with monkeypatch.context() as fault:
        fault.setattr(context, "read_source", fail_once)
        output = build(repo.path, db, incremental=during_update)
    if during_update:
        assert "Incremental build complete" in output
    incomplete = load(db)
    assert failed and _routes(incomplete)["GET", "/orders"]
    service = "src/orders.service.ts"
    repo.write(service, files[service].replace("return []", "return [1]"))
    repo.commit("edit service")
    assert "Incremental build complete" in build(repo.path, db, incremental=True)
    build(repo.path, fresh, incremental=False)
    assert _routes(load(fresh))["GET", "/api/orders"]
    assert _routes(load(db)) == _routes(load(fresh))
    _same_store(db, fresh)

    def notes(name: str) -> dict:
        return _meta(incomplete, f"src/{name}:{name}:File").get(context.FRAMEWORK_NOTES, {})

    assert not notes("setup.ts")
    assert next(iter(notes("empty.ts").values())) == {"nest": False, "app_words": []}
    assert "inputs" not in next(iter(notes("orders.controller.ts").values()))


@pytest.mark.parametrize("edit", ["body", "prefix", "missing", "shadow", "rename", "delete", "writer", "upgrade", "middleware", "start"])
def test_nest_update_reuses_unchanged_controller_declarations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, edit: str) -> None:
    monkeypatch.setattr(file_state, "CLOCK_TICK_NS", 0)  # FileWords trusts the same stamps in both builds
    repo = Repo(tmp_path / "repo")
    controller = "src/orders.controller.ts"
    helper, service = "src/setup.ts", "src/orders.service.ts"
    files = _nest_with_setup()
    if edit == "middleware":
        files["src/app.module.ts"] = files["src/app.module.ts"].replace(
            "AppModule {}", "AppModule { init() {} initialize() {} configure(res) { this.init(); this.initialize(); res.status(201); } }"
        )
    if edit == "start":
        files["src/extra.ts"] = (
            'import { NestFactory as Make } from "@nestjs/core";\nimport { AppModule } from "./app.module";\n'
            'import { start } from "./start";\nasync function more() { const app = await Make.create(AppModule); start(app); }\nmore();\n'
        )
        files["src/start.ts"] = "export function start(app) { const alias = app; }\n"
        files["src/router.ts"] = 'import { RouterModule as Routes } from "@nestjs/core";\nexport const routing = Routes.register([]);\n'
    if edit == "writer":
        files[controller] = 'import { API } from "./paths";\n' + files[controller].replace('@Get(":id")', "@Get(API.order)")
        files["src/paths.ts"] = 'export const API = { order: ":id" };\n'
    if edit in {"missing", "shadow", "rename", "delete"}:
        files[controller] = 'import { ORDER_ID } from "./paths";\n' + files[controller].replace('@Get(":id")', "@Get(ORDER_ID)")
        if edit != "missing":
            files["src/paths/index.ts"] = 'export const ORDER_ID = "older";\n'
    for path, text in files.items():
        repo.write(path, text)
    repo.commit("before")
    db, fresh = tmp_path / "db" / "graph.db", tmp_path / "fresh" / "graph.db"
    reads: list[str] = []
    walks: list[str] = []
    trees: set[str] = set()
    find = TsIndex.find
    source = FrameworkCtx.source
    tree = FrameworkCtx.tree
    places = ts_nest_apps._Origins.places
    probes: dict[str, list[set[str]]] = {}

    def searched(origins: ts_nest_apps._Origins, file: str, names: set[str]):
        if file in {"src/extra.ts", "src/start.ts", "src/router.ts"}:
            probes.setdefault(file, []).append(names)
        return places(origins, file, names)

    def opened(ctx: FrameworkCtx, graph_path: str, language: str = "python"):
        if language == "typescript":
            trees.add(graph_path)
        return tree(ctx, graph_path, language)

    def cold(ctx: FrameworkCtx, graph_path: str) -> bytes | None:
        if graph_path not in ctx.file_cache.sources and graph_path.endswith(".ts"):
            reads.append(graph_path)
        return source(ctx, graph_path)

    def count(index: TsIndex, file_path: str, types: set[str] | frozenset[str]) -> list[object]:
        if "class_declaration" in types:
            walks.append(file_path)
        return find(index, file_path, types)

    monkeypatch.setattr(TsIndex, "find", count)
    monkeypatch.setattr(FrameworkCtx, "source", cold)
    monkeypatch.setattr(FrameworkCtx, "tree", opened)
    monkeypatch.setattr(ts_nest_apps._Origins, "places", searched)
    if edit == "upgrade":
        with monkeypatch.context() as old:
            old.setattr(pipeline, "GRAPH_FORMAT", pipeline.GRAPH_FORMAT - 1)
            old.setattr(FrameworkCtx, "keep_notes", lambda ctx: None)
            build(repo.path, db, incremental=False)
        assert "different format" in build(repo.path, db, incremental=True)
    else:
        build(repo.path, db, incremental=False)
    before = _routes(load(db))
    assert controller in walks and controller in reads and before["GET", "/api/orders"]
    assert helper in reads
    if edit == "missing":
        assert ("GET", "/api/orders/{id}") not in before
    if edit == "writer":
        assert before["GET", "/api/orders/{id}"]
    if edit in {"shadow", "rename", "delete"}:
        assert before["GET", "/api/orders/older"]
    walks.clear()
    reads.clear()
    trees.clear()
    probes.clear()
    if edit in {"body", "upgrade"}:
        repo.write(service, files[service].replace("return []", "return [1]"))
    elif edit == "middleware":
        repo.write("src/app.module.ts", files["src/app.module.ts"].replace("status(201)", "status(202)"))
    elif edit == "start":
        assert ("GET", "/orders") not in before
        repo.write("src/start.ts", files["src/start.ts"].replace(" = app;", " = app; alias.init();"))
    elif edit == "writer":
        repo.write("src/item0.ts", 'import { API } from "./paths";\nAPI.order = "new";\n')
    elif edit == "prefix":
        repo.write(helper, files[helper].replace('"api"', '"shop"'))
    elif edit == "rename":
        repo.git("mv", "src/paths/index.ts", "src/moved.ts")
    elif edit == "delete":
        repo.git("rm", "src/paths/index.ts")
    else:
        repo.write("src/paths.ts", 'export const ORDER_ID = ":id";\n')
    repo.commit("after")
    assert "Incremental build complete" in build(repo.path, db, incremental=True)
    updated = {"source": reads.copy(), "classes": walks.copy(), "trees": sorted(trees)}
    looked_for = {file: set.union(*groups) for file, groups in probes.items()}
    build(repo.path, fresh, incremental=False)
    after = _routes(load(db))
    prefix = "shop" if edit == "prefix" else "api"
    assert after == _routes(load(fresh))
    assert after["GET", f"/{prefix}/orders"] == before["GET", "/api/orders"]
    assert ("GET", "/api/orders/older") not in after
    assert (("GET", f"/{prefix}/orders/{{id}}") in after) == (edit not in {"rename", "delete", "writer"})
    assert (("GET", "/api/orders") in after) == (prefix == "api")
    _same_store(db, fresh)
    if edit == "start":
        assert after["GET", "/orders"] == before["GET", "/api/orders"]
        assert looked_for["src/router.ts"] == {"RouterModule"}
        assert "init" in looked_for["src/start.ts"] and "NestFactory" not in looked_for["src/start.ts"]
        assert "NestFactory" in looked_for["src/extra.ts"] and "setGlobalPrefix" not in looked_for["src/extra.ts"]
    if edit in {"body", "upgrade", "middleware"}:
        changed = "src/app.module.ts" if edit == "middleware" else service
        assert all(set(paths) <= {changed} and len(paths) <= 1 for paths in updated.values()), updated


def test_nest_controllers_global_prefix_and_container_roots(tmp_path: Path) -> None:
    graph = _build(tmp_path, NEST)
    got = _routes(graph)
    c = f"{F}src/orders.controller.ts:OrdersController"
    assert got[("GET", "/api/orders")] == {f"{c}.list:Method"}
    assert got[("GET", "/api/orders/{id}")] == {f"{c}.get:Method"}
    assert got[("POST", "/api/orders")] == {f"{c}.create:Method"}
    assert got[("DELETE", "/api/orders/{id}")] == got[("DELETE", "/api/orders/{id}/cancel")] == {f"{c}.cancel:Method"}
    assert "injector constructs @Controller" in _status(graph, f"{c}.constructor:Method")[1]
    assert "alive_framework" not in _status(graph, f"{c}.helper:Method")[1]
    s = f"{F}src/orders.service.ts:OrdersService"
    assert "@Injectable class" in _status(graph, f"{s}:Class")[1]
    assert "onModuleInit" in _status(graph, f"{s}.onModuleInit:Method")[1]
    assert "@Module class" in _status(graph, f"{F}src/app.module.ts:AppModule:Class")[1]


NEXT = {
    "package.json": '{"dependencies": {"next": "15.3.0", "react": "19.0.0"}}',
    "pages/index.tsx": "export default function Home() { return <main />; }\n",
    "pages/products/[slug].tsx": """
        export async function getServerSideProps() { return { props: {} }; }
        export default function Product() { return <main />; }
    """,
    "pages/api/stock/[...sku].ts": "export default function stock(req, res) { res.json({}); }\n",
    "pages/_app.tsx": "export default function ShopApp({ Component }) { return <Component />; }\n",
    "app/(shop)/cart/page.tsx": """
        export async function generateMetadata() { return {}; }
        export default function CartPage() { return <div />; }
    """,
    "app/@modal/(.)cart/page.tsx": "export default function CartModal() { return <div />; }\n",
    "app/_lib/format.ts": "export function money(n: number) { return String(n); }\n",
    "app/api/orders/[orderId]/route.ts": """
        export async function GET(req: Request) { return Response.json({}); }
        export const DELETE = async (req: Request) => new Response(null);
        export function helper() { return 1; }
    """,
    "app/actions.ts": """
        "use server";
        export async function placeOrder(form: FormData) { return form; }
    """,
}


def test_next_pages_and_app_router(tmp_path: Path) -> None:
    graph = _build(tmp_path, NEXT)
    got = _routes(graph)
    assert got[("GET", "/")] == {f"{F}pages/index.tsx:Home:Component"}
    assert got[("GET", "/products/{slug}")] == {f"{F}pages/products/[slug].tsx:Product:Component"}
    assert got[("ANY", "/api/stock/{sku}")] == {f"{F}pages/api/stock/[...sku].ts:stock:Function"}
    assert got[("GET", "/cart")] == {f"{F}app/(shop)/cart/page.tsx:CartPage:Component"}  # group: no segment
    r = f"{F}app/api/orders/[orderId]/route.ts"
    assert got[("GET", "/api/orders/{orderId}")] == {f"{r}:GET:Function"}
    assert got[("DELETE", "/api/orders/{orderId}")] == {f"{r}:DELETE:Function"}
    paths = {p for _m, p in got}
    assert not any("_app" in p or "_lib" in p or "modal" in p or "(" in p for p in paths)  # special, private, @slot
    assert len([k for k in got if k[1] == "/cart"]) == 1  # the intercepting (.)cart page is not a second route
    assert "getServerSideProps" in _status(graph, f"{F}pages/products/[slug].tsx:getServerSideProps:Function")[1]
    assert "generateMetadata" in _status(graph, f"{F}app/(shop)/cart/page.tsx:generateMetadata:Function")[1]
    assert "server action" in _status(graph, f"{F}app/actions.ts:placeOrder:Function")[1]
    assert "alive_framework" not in _status(graph, f"{r}:helper:Function")[1]


def test_next_reads_the_exports_of_its_own_files_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A page, a route, a module of server actions; not the other files, however many the project has."""
    read: list[str] = []
    real = TsIndex.module

    def module(self: TsIndex, file_path: str) -> tsast.ModuleInfo:
        read.append(file_path)
        return real(self, file_path)

    monkeypatch.setattr(TsIndex, "module", module)
    files = {f"components/part{n}.tsx": f"export function Part{n}() {{ return <i />; }}\n" for n in range(20)}
    _build(tmp_path, NEXT | files)
    assert f"{F}app/actions.ts" in read and f"{F}pages/index.tsx" in read
    assert not [f for f in read if "components/" in f or "_lib/" in f]


def test_without_a_next_config_or_dependency_pages_are_just_folders(tmp_path: Path) -> None:
    files = {k: v for k, v in NEXT.items() if k != "package.json"}
    graph = _build(tmp_path, files)
    assert not [n for n in graph.iter_nodes() if n.kind == NodeKind.ENDPOINT]


def test_nest_global_prefix_belongs_to_the_app_that_sets_it(tmp_path: Path) -> None:
    files = {
        "package.json": '{"name": "samples"}',
        "shop/package.json": '{"name": "shop", "dependencies": {"@nestjs/core": "11.0.0"}}',
        "shop/src/main.ts": NEST["src/main.ts"],
        "shop/src/app.module.ts": """
            import { Module } from "@nestjs/common";
            import { OrdersController, RootController } from "./orders.controller";
            @Module({ controllers: [OrdersController, RootController] })
            export class AppModule {}
        """,
        "shop/src/orders.controller.ts": """
            import { Controller, Get, Sse } from "@nestjs/common";
            @Controller("orders")
            export class OrdersController {
              @Get() list() { return []; }
              @Sse("events") events() { return null; }
            }
            @Controller()
            export class RootController { @Get() index() { return "shop"; } }
        """,
        "admin/package.json": '{"name": "admin", "dependencies": {"@nestjs/core": "11.0.0"}}',
        "admin/src/main.ts": NEST["src/main.ts"].replace('app.setGlobalPrefix("api");', ""),
        "admin/src/app.module.ts": """
            import { Module } from "@nestjs/common";
            import { UsersController } from "./users.controller";
            @Module({ controllers: [UsersController] })
            export class AppModule {}
        """,
        "admin/src/users.controller.ts": """
            import { Controller, Get } from "@nestjs/common";
            @Controller("users")
            export class UsersController { @Get() list() { return []; } }
        """,
    }
    got = _routes(_build(tmp_path, files))
    assert set(got) == {("GET", "/api/orders"), ("GET", "/api/orders/events"), ("GET", "/api"), ("GET", "/users")}


def test_nest_enum_paths_prefix_exclusions_and_unreadable_paths(tmp_path: Path) -> None:
    files = {
        "package.json": '{"name": "shop", "dependencies": {"@nestjs/core": "11.0.0"}}',
        "src/constants.ts": """
            export enum RouteKey { Orders = "orders", Users = "users" }
            export const excludePaths = ["/.well-known/shop", "/favicon.ico"] as const;
        """,
        "src/main.ts": """
            import { NestFactory } from "@nestjs/core";
            import { RequestMethod } from "@nestjs/common";
            import { AppModule } from "./app.module";
            import { excludePaths } from "./constants";
            async function bootstrap() {
              const app = await NestFactory.create(AppModule);
              app.setGlobalPrefix("api", { exclude: [...excludePaths, { path: "health", method: RequestMethod.GET }] });
            }
        """,
        "src/orders.controller.ts": """
            import { Controller, Get, Post } from "@nestjs/common";
            import { RouteKey } from "./constants";
            import * as paths from "./paths";
            @Controller(RouteKey.Orders)
            export class OrdersController {
              @Get(paths.RECENT) recent() { return []; }
              @Post() create() { return {}; }
            }
        """,
        "src/app.module.ts": """
            import { Module } from "@nestjs/common";
            import { DynamicController } from "./dynamic.controller";
            import { MiscController } from "./misc.controller";
            import { OrdersController } from "./orders.controller";
            @Module({ controllers: [OrdersController, MiscController, DynamicController] })
            export class AppModule {}
        """,
        "src/paths.ts": 'export const RECENT = "recent";\n',
        "src/misc.controller.ts": """
            import { Controller, Get, Post } from "@nestjs/common";
            @Controller()
            export class MiscController {
              @Get(".well-known/shop") wellKnown() { return {}; }
              @Get("health") health() { return "ok"; }
              @Post("health") ping() { return "ok"; }
              @Get(computedPath()) unreadable() { return 1; }
            }
            function computedPath() { return "x"; }
        """,
        "src/dynamic.controller.ts": """
            import { Controller, Get } from "@nestjs/common";
            @Controller(process.env.PREFIX)
            export class DynamicController { @Get("status") status() { return 1; } }
        """,
    }
    graph = _build(tmp_path, files)
    got = set(_routes(graph))
    assert got == {
        ("GET", "/api/orders/recent"),
        ("POST", "/api/orders"),  # enum member + namespace-imported constant
        ("GET", "/.well-known/shop"),  # excluded from the prefix by the spread constant
        ("GET", "/health"),
        ("POST", "/api/health"),  # { path, method } excludes only that method
        ("GET", "/status"),  # controller path unreadable: method path only, flagged
    }  # @Get(computedPath()) has no readable path: no route
    assert _meta(graph, "endpoint:GET:/status")["prefix_dynamic"] is True


@pytest.mark.parametrize("check", ["queries", "calls", "missing_kind"])
def test_one_search_and_one_read_of_each_call_per_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, check: str) -> None:
    path = "routes.ts"
    (tmp_path / path).write_text(
        'const express = require("express"); const app = express();\n'
        'app.use(guard).get("/orders", /* first */ list);\n'
        'function add(x: Router, y?: Router) { y.post("/next", send); }\n'
    )
    ctx = FrameworkCtx(KnowledgeGraph(), [("", tmp_path)])
    find, decode = TsIndex.find, tsast.as_call
    queries = []
    calls = []

    def searched(self: TsIndex, fp: str, types: set[str] | frozenset[str]) -> list[tsast.Node]:
        if types != {"call_expression"}:
            queries.append(types)
        return find(self, fp, types)

    def decoded(node: tsast.Node | None) -> tsast.Call | None:
        if node is not None and node.type == "call_expression":
            calls.append(node)
        return decode(node)

    monkeypatch.setattr(TsIndex, "find", searched)
    monkeypatch.setattr(tsast, "as_call", decoded)
    if check == "missing_kind":
        # A grammar without one of the requested kinds must still yield the others.
        query = tsast._type_query
        monkeypatch.setattr(tsast, "_type_query", lambda lang, kinds: query(lang, kinds | {"no_such_kind"}))
    for _ in range(2):
        scan = ExpressPlugin()._scan(ctx, path)
        assert not scan.calls
        assert {r.path for routes_of_app in scan.routes.values() for r in routes_of_app} == {"/orders", "/next"}
        if check == "queries":
            assert queries == [
                {"variable_declarator", "required_parameter", "optional_parameter", "assignment_expression", "expression_statement"}
            ]
        else:
            assert len(calls) == len(set(calls)) == 5
        queries.clear()
        calls.clear()


def test_a_scan_keeps_misses_and_distinguishes_nodes_at_the_same_position(monkeypatch: pytest.MonkeyPatch) -> None:
    first, second, miss = [
        ts_parser.parse_file("app.ts", source).tree.root_node.named_children[0].named_children[0] for source in (b"f(a)", b"g(b)", b"text")
    ]
    calls = tsast.Calls()
    a, b = calls[first], calls[second]
    assert a and b and a.name == "f" and b.name == "g"
    assert [tsast.txt(arg) for arg in a.args] == ["a"]
    assert calls[miss] is None
    monkeypatch.setattr(tsast, "as_call", lambda _: pytest.fail("read again"))
    assert calls[first] is a and calls[second] is b and calls[miss] is None


def test_a_scan_frees_calls_on_early_return_and_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = "routes.ts"
    (tmp_path / path).write_text("const other = factory();")
    ctx = FrameworkCtx(KnowledgeGraph(), [("", tmp_path)])
    plugin = ExpressPlugin()
    before = plugin._scan(ctx, path)
    assert not before.objects and not before.calls
    retained: list[tsast.Calls] = []

    def stop(_ctx: FrameworkCtx, _fp: str, scan: _FileScan, _call: tsast.Call) -> None:
        assert scan.calls
        retained.append(scan.calls)
        raise RuntimeError("stop inside scan")

    monkeypatch.setattr(plugin, "_read_call", stop)
    with pytest.raises(RuntimeError, match="stop inside scan"):
        plugin._scan(ctx, path, may_mount=True)
    assert retained == [{}] and retained[0] is not before.calls


def test_a_late_installer_rescans_the_same_file_with_its_parameter(tmp_path: Path) -> None:
    path = "install.js"
    (tmp_path / path).write_text('function install(app) { app.get("/orders", list); }')
    ctx = FrameworkCtx(KnowledgeGraph(), [("", tmp_path)])
    plugin = ExpressPlugin()
    first = plugin._scan(ctx, path)
    tree = ctx.tree(path, "typescript")
    assert tree is not None
    param = next(tsast.walk(tree.root_node, {"required_parameter"})).child_by_field_name("pattern")
    assert param is not None
    second = plugin._scan(ctx, path, {param.start_byte: param})
    assert not first.objects and not first.calls and not second.calls and first.calls is not second.calls
    assert [r.path for r in second.routes["app"]] == ["/orders"]


@pytest.mark.parametrize(
    "factory",
    ['const app = require("express")()', 'const app = require("fastify")()', 'import { Hono } from "hono"; const app = new Hono()'],
)
def test_a_route_edit_agrees_with_a_whole_build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, factory: str) -> None:
    monkeypatch.setattr(file_state, "CLOCK_TICK_NS", 0)
    repo = Repo(tmp_path / "repo")
    db, fresh = tmp_path / "db" / "graph.db", tmp_path / "fresh" / "graph.db"
    for n in range(8):
        repo.write(f"src/other{n}.ts", f"export const n = {n};\n")
    for i, path in enumerate(("/orders", "/invoices")):
        repo.write("src/app.ts", f'{factory};\nfunction list() {{}}\napp.get("{path}", list);\n')
        repo.commit(path)
        message = build(repo.path, db, incremental=bool(i))
        if i:
            assert "Incremental build complete" in message
        assert set(_routes(load(db))) == {("GET", path)}
    build(repo.path, fresh, incremental=False)
    _same_store(db, fresh)


def test_a_build_looks_for_express_routes_in_a_file_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    looked: list[str] = []
    scan = ExpressPlugin._scan

    def noted(self: ExpressPlugin, ctx: FrameworkCtx, fp: str, *args: Any, **more: Any) -> object:
        looked.append(fp)
        return scan(self, ctx, fp, *args, **more)

    monkeypatch.setattr(ExpressPlugin, "_scan", noted)
    app = """
        import express from "express";
        function guard(req, res, next) { next(); }
        function list(req, res) { res.end(); }
        const app = express();
        app.use(guard);
        app.get("/orders", list);
    """
    graph = _build(tmp_path, {"src/app.ts": app, "src/other.ts": 'import express from "express";\nexport const text = "none";\n'})
    assert ("GET", "/orders") in _routes(graph)
    assert "middleware" in _status(graph, f"{F}src/app.ts:guard:Function")[1]
    assert sorted(looked) == [f"{F}src/app.ts", f"{F}src/other.ts"]


APACHE = """/*
 * Licensed under the Apache License, Version 2.0 ... on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 */
"""


def test_only_files_that_can_have_a_router_are_parsed_for_routes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each file here says "express" somewhere, most in the licence. Counted are the trees that the whole framework stage asks for."""
    parsed: list[str] = []
    tree = FrameworkCtx.tree

    def counted(self: FrameworkCtx, path: str, language: str = "python"):
        parsed.append(Path(path).name)
        return tree(self, path, language)

    monkeypatch.setattr(FrameworkCtx, "tree", counted)
    app = 'import express from "express";\nconst app = express();\napp.get("/orders", (req, res) => res.json([]));\n'
    files = {
        "src/price.ts": APACHE + "export const price = (n: number) => n * 2;\n",
        "src/second.ts": "/* eslint-disable */\n" + APACHE + "export const second = 2;\n",
        "src/strict.js": "'use strict';\n" + APACHE + "module.exports = 3;\n",
        "src/below.ts": 'import { price } from "./price";\n' + APACHE + "export const below = price(4);\n",
        "src/words.ts": 'export const expression = "express, hono and fastify";\n',
        "src/app.ts": APACHE + app,
    }
    graph = _build(tmp_path, files)
    assert ("GET", "/orders") in _routes(graph)
    assert set(parsed) == {"app.ts"}


@pytest.mark.parametrize(
    "files",
    [
        {"a.js": 'const x = require("express");\nconst app = x();\napp.get("/orders", list);\nfunction list() {}\n'},
        {
            "a.ts": 'import type { Router } from "express";\nexport function add(r: Router) {\n  r.get("/orders", list);\n}\nfunction list() {}\n'
        },
        {"a.ts": 'import { Hono } from "hono/tiny";\nconst app = new Hono();\napp.get("/orders", list);\nfunction list() {}\n'},
        {
            "web.ts": 'export { Router } from "express";\n',
            "a.ts": 'import type { Router } from "./web";\nexport function add(r: Router) {\n  r.get("/orders", list);\n}\nfunction list() {}\n',
        },
        {
            "a.ts": 'const { Hono } = await import("hono");\n'
            'export function add(app: Hono) {\n  app.get("/orders", list);\n}\nfunction list() {}\n'
        },
        {"a.ts": 'import Router from "@koa/router";\nconst r = new Router();\nr.get("/orders", list);\nfunction list() {}\n'},
        {
            "app.js": 'const app = require("fastify")();\napp.register(require("./routes"));\n',
            "routes.js": 'module.exports = async function (app) {\n  app.get("/orders", list);\n};\nfunction list() {}\n',
        },
    ],
    ids=["require", "a type", "a part of a package", "a type through another file", "import()", "koa", "a plugin that names nothing"],
)
def test_each_way_to_name_a_package_keeps_its_routes(tmp_path: Path, files: dict[str, str]) -> None:
    assert ("GET", "/orders") in _routes(_build(tmp_path, {path: APACHE + text for path, text in files.items()}))


@pytest.mark.parametrize(
    ("before", "written"),
    [
        ('import { Router } from "express-serve-static-core";', "Router"),
        ('import type { Application } from "@feathersjs/express";', "Application"),
        ('import { Hono } from "npm:hono@4";', "Hono"),
        ('import type { FastifyInstance } from "./types";', "FastifyInstance"),
        ('import type { Router } from "./declared";', "Router"),
        ('import type * as web from "./types";', "web.Router"),
        ('/// <reference types="express" />\nexport {};', "Express.Application"),
        ("interface Router {\n  get(path: string, handler: () => void): void;\n}", "Router"),
    ],
    ids=["its types' package", "a package on top", "Deno", "two files away", "a .d.ts", "behind a dot", "global", "of this file"],
)
def test_a_parameter_is_a_router_by_the_name_of_its_type(tmp_path: Path, before: str, written: str) -> None:
    """Wherever the type comes from. Nobody visible calls the method, so its type is all that is known of the parameter."""
    files = {
        "types/index.ts": 'export * from "./http";\n',
        "types/http.ts": 'export type { FastifyInstance } from "fastify";\nexport type { Router } from "express";\n',
        "declared.d.ts": 'export type { Router } from "express";\n',
        "orders.ts": f"{APACHE}{before}\n"
        f'export class Orders {{\n  mount(on: {written}) {{\n    on.get("/orders", list);\n  }}\n}}\nfunction list() {{}}\n',
    }
    assert ("GET", "/orders") in _routes(_build(tmp_path, files))


@pytest.mark.parametrize(
    "code",
    [
        "const app = Fastify();\napp.withTypeProvider<Zod>().get('/orders', list);",
        "const app = Fastify().withTypeProvider<Zod>();\napp.get('/orders', list);",
        "const app = Fastify();\nconst server = app.withTypeProvider<Zod>();\nserver.get('/orders', list);",
        "const app = Fastify();\napp.withTypeProvider<Zod>().route({ method: 'GET', url: '/orders', handler: list });",
        "const app = Fastify();\napp.register(cors, { prefix: '/v1' }).after(ended).get('/orders', list);",
        "const app = Fastify();\napp.get('/goods', goods).get('/orders', list);",
        "const app = Fastify({ logger: true }).get('/goods', goods).get('/orders', list);",
        "export async function orders(app: FastifyInstance, opts: Options) {\n  app.withTypeProvider<Zod>().get('/orders', list);\n}",
        "export async function orders(app: FastifyInstance) {\n  const server = app.withTypeProvider<Zod>();\n  server.get('/orders', list);\n}",
        "export const orders: FastifyPluginAsyncZod = async (app) => {\n  app.get('/orders', list);\n};",
        "export const orders: FastifyPluginAsync = async app => app.get('/orders', list);",
    ],
    ids=[
        *("a type provider", "at creation", "a const of it", "the object form", "behind register", "a chain", "a chain at creation"),
        *("in a plugin", "a const in a plugin", "a plugin by a provider's type", "a plugin by its type"),
    ],
)
def test_a_fastify_app_that_a_call_gives_back_keeps_its_routes(tmp_path: Path, code: str) -> None:
    before = 'import Fastify, { type FastifyInstance, type FastifyPluginAsync } from "fastify";\n'
    zod = 'import type { FastifyPluginAsyncZod } from "fastify-type-provider-zod";\n'
    graph = _build(tmp_path, {"app.ts": f"{before}{zod}{code}\nfunction list() {{}}\nfunction goods() {{}}\n"})
    found = _routes(graph)
    assert found.pop(("GET", "/orders"), None) == {"frontend/app.ts:list:Function"}
    assert set(found) == ({("GET", "/goods")} if "/goods" in code else set())


@pytest.mark.parametrize("handed", ["app", "app.withTypeProvider<Zod>()", "server"])
def test_a_plugin_that_hands_its_app_on_keeps_the_prefix(tmp_path: Path, handed: str) -> None:
    files = {
        "app.ts": 'import Fastify from "fastify";\nimport { shop } from "./shop";\nconst app = Fastify();\napp.register(shop, { prefix: "/v1" });\n',
        "shop.ts": 'import type { FastifyInstance } from "fastify";\nimport { orders } from "./orders";\n'
        f"export async function shop(app: FastifyInstance) {{\n  const server = app.withTypeProvider<Zod>();\n  orders({handed});\n}}\n",
        "orders.ts": 'import type { FastifyInstance } from "fastify";\n'
        "export function orders(on: FastifyInstance) {\n  on.get('/orders', list);\n}\nfunction list() {}\n",
    }
    assert set(_routes(_build(tmp_path, files))) == {("GET", "/v1/orders")}


def test_what_gives_no_server_back_has_no_routes(tmp_path: Path) -> None:
    """An object of the project's own with a method of that name, a value that is read from the app, and one that only has the name of a server."""
    code = """
        import Fastify from "fastify";
        class Shop { withTypeProvider() { return new Map(); } }
        const shop = new Shop();
        shop.withTypeProvider().get("/orders", list);
        const app = Fastify();
        const schemas = app.getSchemas();
        schemas.get("/goods", list);
        function start() { const server = app.withTypeProvider(); return server; }
        function kept() { const server = new Map(); return server.get("/kept", list); }
        function list() {}
    """
    assert not _routes(_build(tmp_path, {"app.ts": code}))


def test_express_imported_by_path_from_its_own_package(tmp_path: Path) -> None:
    files = {  # a package's own examples import it by path, as Express's examples do
        "package.json": '{"name": "express", "main": "index.js"}',
        "index.js": "module.exports = require('./lib/express');\n",
        "lib/express.js": "module.exports = function createApplication() {};\n",
        "examples/shop/index.js": """
            var express = require('../..');
            var app = module.exports = express();
            var orders = express.Router();
            orders.get('/:id{.:format}', function (req, res) {});
            app.use('/orders', orders);
            app.get('/search/:query?', function (req, res) {});
        """,
    }
    got = _routes(_build(tmp_path, files))
    assert set(got) == {
        ("GET", "/orders/{id}.{format}"),
        ("GET", "/orders/{id}"),
        ("GET", "/search/{query}"),
        ("GET", "/search"),
    }  # each optional part: with and without


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        ("/user/:id{/:op}", ["/user/:id/:op", "/user/:id"]),  # Express 5 optional group
        ("/a{/b{/c}}", ["/a/b/c", "/a/b", "/a"]),  # nested
        ("/search/:query?", ["/search/:query", "/search"]),  # Express 4 / Koa optional parameter
        ("/u/:id{[0-9]+}", ["/u/:id{[0-9]+}"]),  # Hono parameter pattern: not optional
        ("/plain/:id", ["/plain/:id"]),
    ],
)
def test_colon_forms(raw: str, want: list[str]) -> None:
    assert routes.colon_forms(raw) == want


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        ("/orders/:id", "/orders/{id}"),
        ("/orders/:id?", "/orders/{id}"),
        ("/orders/:id(\\d+)/items", "/orders/{id}/items"),  # Express parameter pattern
        ("/users/:id{[0-9]+}", "/users/{id}"),  # Hono parameter pattern
        ("/orders{/:id}", "/orders/{id}"),  # Express 5 optional segment
        ("/files/*path", "/files/{path}"),  # Express 5 named splat
        ("*", "/{param}"),
    ],
)
def test_colon_style_paths(raw: str, want: str) -> None:
    assert routes.canonical(raw, "colon") == want


@pytest.mark.parametrize("method", ["alive", "endpoints"])
@pytest.mark.parametrize("count", [2, 4])
def test_next_looks_at_the_file_list_once_for_all_apps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str, count: int) -> None:
    class Files(list[str]):
        visited = 0

        def __iter__(self) -> Iterator[str]:
            for file in super().__iter__():
                self.visited += 1
                yield file

    ctx = FrameworkCtx(KnowledgeGraph(), [("", tmp_path)])
    files = Files(sorted(f"app{i}/pages/index.tsx" for i in range(12)))
    monkeypatch.setattr(ctx, "files", lambda _language: files)
    apps = {f"app{i}": {"pages": f"app{i}/pages"} for i in range(count)}
    plugin = NextPlugin()
    monkeypatch.setattr(plugin, "_apps", lambda _ctx: apps)
    if method == "alive":
        plugin.alive(ctx)
    else:
        assert [hit.file_path for hit in plugin.endpoints(ctx)] == [f"app{i}/pages/index.tsx" for i in range(count)]
    assert files.visited == len(files)


def test_next_keeps_the_first_app_reason_for_a_file_copied_into_nested_apps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    package = '{"dependencies": {"next": "*"}}'
    monkeypatch.setattr(
        ts_next,
        "copied_places",
        lambda _root: {"shared/view.tsx": {"web/app/item/layout.tsx", "web/nested/app/page.tsx"}},
    )
    graph = _build(
        tmp_path,
        {
            "web/package.json": package,
            "web/app/index/page.tsx": "export default function Home() { return <main />; }",
            "web/nested/package.json": package,
            "web/nested/app/start/page.tsx": "export default function Start() { return <main />; }",
            "shared/view.tsx": "export default function Shared() { return <main />; }",
        },
    )
    status, reason = _status(graph, f"{F}shared/view.tsx:Shared:Component")
    assert status == "alive"
    assert reason == "alive_framework: nextjs: default export of layout"
    assert set(_routes(graph)) == {("GET", "/index"), ("GET", "/start")}
