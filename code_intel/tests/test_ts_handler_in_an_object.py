"""A function in an object that a call gets, with a text beside it: ``app.route({ method: "GET", url: "/orders", handler: async (req) => ... })``."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import Repo, build, load, stored_db_diff
from code_intel.tests.graph_fixture import build_graph

SHOP = "export function load(id: string) { return id }\nexport function auth() {}\nexport function audit() {}\n"
APP = 'import Fastify from "fastify"\nimport { audit, auth, load } from "./shop"\nconst app = Fastify()\n'
FROM_FILE = "src/app.ts:app.ts:File"
ROUTE = '{ method: "GET", url: "/api/v1/organizations/:organizationId/projects/:projectId", handler: (req) => load(req.id) }'
TABLE = ", ".join(f'text{i}: "Text {i}"' for i in range(9))


def _built(tmp_path: Path, code: str, more: dict[str, str] | None = None) -> KnowledgeGraph:
    packages = '{"dependencies": {"fastify": "5"}}'
    return build_graph(tmp_path, {"package.json": packages, "src/shop.ts": SHOP, "src/app.ts": APP + code, **(more or {})})


def _ends(graph: KnowledgeGraph, kind: EdgeType) -> set[tuple[str, str]]:
    return {(e.source_id.removeprefix("src/"), e.target_id.split(":")[1]) for e in graph.iter_edges() if e.type == kind}


#: the code -> the function that calls ``load``, which the route leads to as well
ROUTES = {
    "an arrow function": ('app.route({ method: "GET", url: "/orders", handler: async (req) => load(req.id) })', "app.route.handler#1"),
    "a method": ('app.route({ method: "GET", url: "/orders", async handler(req) { return load(req.id) } })', "app.route.handler#1"),
    "a function on a line of its own": (
        'app.route({\n  method: "GET",\n  url: "/orders",\n  handler:\n    function (req) { return load(req.id) },\n})',
        "app.route.handler#1",
    ),
    "in short": ('const handler = async (req) => load(req.id)\napp.route({ method: "GET", url: "/orders", handler })', "handler"),
    "with options": ('app.get("/orders", { schema: {}, handler: async (req) => load(req.id) })', "app.get.handler#1"),
    "in a constant": (
        'const route = { method: "GET", url: "/orders", handler: async (req) => load(req.id) }\napp.route(route)',
        "route.handler",
    ),
    "in a constant, a method": (
        'const route = { method: "GET", url: "/orders", handler(req) { return load(req.id) } }\napp.route(route)',
        "route.handler",
    ),
    "in a plugin": (
        'export async function orders(on: FastifyInstance) {\n  on.route({ method: "GET", url: "/orders", handler: async (req) => load(req.id) })\n}',
        "orders.on.route.handler#1",
    ),
}


@pytest.mark.parametrize("name", ROUTES)
def test_the_handler_of_a_route_that_is_declared_as_an_object(tmp_path: Path, name: str) -> None:
    code, handler = ROUTES[name]
    graph = _built(tmp_path, code)
    assert _ends(graph, EdgeType.ROUTES_TO) == {("endpoint:GET:/orders", handler)}
    assert {source for source, target in _ends(graph, EdgeType.CALLS) if target == "load"} == {f"app.ts:{handler}:Function"}


def test_a_constant_of_another_file(tmp_path: Path) -> None:
    route = 'import { auth, load } from "./shop"\nexport const route = { method: "GET", url: "/orders", preHandler: auth, handler: (req) => load(req.id) }\n'
    graph = _built(tmp_path, 'import { route } from "./route"\napp.route(route)', {"src/route.ts": route})
    assert _ends(graph, EdgeType.ROUTES_TO) == {("endpoint:GET:/orders", "route.handler")}


@pytest.mark.parametrize("hooks", ["preHandler: [auth, audit]", "preHandler: auth, onSend: audit"])
@pytest.mark.parametrize("way", ['route({ method: "GET", url: "/orders", %s, handler: load })', 'get("/orders", { %s }, load)'])
def test_what_runs_around_a_handler_is_in_use(tmp_path: Path, way: str, hooks: str) -> None:
    graph = _built(tmp_path, f"app.{way % hooks}")
    reasons = {n.name: (n.metadata or {}).get("alive_reason", "") for n in graph.iter_nodes() if n.name in ("auth", "audit")}
    assert _ends(graph, EdgeType.ROUTES_TO) == {("endpoint:GET:/orders", "load")}
    assert reasons == dict.fromkeys(("audit", "auth"), "alive_framework: express: middleware")


@pytest.mark.parametrize(
    ("code", "found"),
    [
        ('define({ id: "sum", run: () => load("1") })', {"define.run#1": 'define({ id: "sum" }).run'}),
        ('define({ id: "a", run() { load("1") } }, { id: "b", run() { load("2") } })', {"define.run#1": 'define({ id: "a" }).run', "define.run#2": 'define({ id: "b" }).run'}),
        ('define([{ id: "sum", run: () => load("1") }])', {"define.run#1": 'define({ id: "sum" }).run'}),
        ('define("sum", { run: () => load("1") })', {"define.run#1": 'define("sum").run'}),
        ('define("sum", { by: "id", run: () => load("1") })', {"define.run#1": 'define("sum").run'}),
        ('app.route({ url: "/a", handler() {} }).route({ url: "/b", handler() {} })', {"app.route.handler#1": 'app.route({ url: "/a" }).handler', "app.route.handler#2": 'app.route({ url: "/b" }).handler'}),
        (f"app.route({ROUTE})", {"app.route.handler#1": f"app.route({ROUTE[:60]}…).handler"}),  # as far as a name has room
        ('define("sum", () => load("1"))()', {"define#1": 'define("sum")'}),
        (f"translate({{ {TABLE}, items: (n) => load(n) }})", {"translate.items#1": f"translate({f'{{ {TABLE} }}'[:60]}…).items"}),
        # nothing says what it is for, or somebody holds it
        ("sort({ by: (a) => load(a) })", {}),
        ('sort({ name: "", by: (a) => load(a) })', {}),
        ('store("cart", { actions: { add() { load("1") } } })', {}),
        ('const all = { id: "sum", run: () => load("1") }', {}),
        ('new Job({ id: "sum", run: () => load("1") })', {}),
    ],
)  # fmt: skip
def test_which_functions_of_an_object_are_symbols(tmp_path: Path, code: str, found: dict[str, str]) -> None:
    handed = {n.id.split(":")[1]: n.name for n in _built(tmp_path, code).iter_nodes() if (n.metadata or {}).get("handed") is not None}
    assert handed == found


def test_a_long_path_is_kept_whole(tmp_path: Path) -> None:
    """A function is asked for by it, also where its name has no room for it."""
    graph = _built(tmp_path, f"app.route({ROUTE})")
    said = [n.metadata["said"] for n in graph.iter_nodes() if n.metadata and "said" in n.metadata]
    assert [[text for text, *_ in each] for each in said] == [['"GET"', '"/api/v1/organizations/:organizationId/projects/:projectId"']]


def test_none_in_a_test(tmp_path: Path) -> None:
    graph = _built(tmp_path, "", {"src/app.test.ts": 'import { load } from "./shop"\ncase({ name: "adds", run: () => load("1") })\n'})
    assert {source for source, target in _ends(graph, EdgeType.CALLS) if target == "load"} == {"app.test.ts:app.test.ts:File"}


def test_an_edit_of_such_a_route(tmp_path: Path) -> None:
    """Who calls ``load`` is found after each update as in a build from nothing, also where the text beside it comes and goes."""
    way = 'app.route({ method: "GET", url: %s, handler: async (req) => load(req.id) })\n'
    repo, db = Repo(tmp_path / "repo"), tmp_path / "graph.db"
    for path, text in {
        "package.json": '{"dependencies": {"fastify": "5"}}',
        "src/shop.ts": SHOP,
        "src/app.ts": APP + way % '"/orders"',
    }.items():
        repo.write(path, text)
    repo.commit("shop")
    build(repo.path, db, incremental=False)
    texts = [
        way % '"/bills"',
        "\n\n" + way % '"/bills"',
        "app.route({ method, url, handler: async (req) => load(req.id) })\n",
        way % '"/orders"',
    ]
    for n, text in enumerate(texts):
        repo.write("src/app.ts", APP + text)
        repo.commit(str(n))
        build(repo.path, db, incremental=True)
        build(repo.path, tmp_path / f"{n}.db", incremental=False)
        assert not stored_db_diff(db, tmp_path / f"{n}.db"), n
        callers = {source for source, target in _ends(load(db), EdgeType.CALLS) if target == "load"}
        assert callers == {FROM_FILE.removeprefix("src/") if "url," in text else "app.ts:app.route.handler#1:Function"}, n
