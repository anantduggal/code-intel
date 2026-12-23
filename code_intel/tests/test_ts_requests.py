"""Requests of TypeScript code reach the handlers of the routes they call, in any project layout and with any known client.

One project with a FastAPI backend; each row is a file of the frontend and what its function ``send`` must reach.
"""

from __future__ import annotations

import gc
import json
import weakref
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.constants import EdgeType, NodeKind
from code_intel.db import KuzuAdapter
from code_intel.graph import KnowledgeGraph
from code_intel.mcp.tools.api_surface import _unlisted_clients
from code_intel.tests.differential import Repo, load
from pipeline.languages.http_clients import PACKAGES
from pipeline.languages.ts_calls import TsCallTracer

ROUTES = """from fastapi import FastAPI

app = FastAPI()


@app.get("/api/items")
def list_items():
    return []


@app.post("/api/items")
def add_item():
    return {}


@app.get("/api/items/{item_id}")
def one_item(item_id: int):
    return {}


@app.delete("/api/items/{item_id}")
def drop_item(item_id: int):
    return {}
"""
#: What stands beside every row: clients made in one file and used in others.
SHARED = {
    "web/lib/client.ts": 'import axios from "axios"\nexport const api = axios.create({ baseURL: "/api" })\nexport const items = axios.create({ baseURL: "/api/items" })\nexport default api\n',
    "web/lib/shop.ts": 'import { ofetch } from "ofetch"\nexport const shop = ofetch.create({ baseURL: "/api" })\n',
    "web/lib/index.ts": 'export { api } from "./client"\nexport * from "./paths"\n',
    "web/lib/paths.ts": 'export const BASE = "/api"\nexport const PATHS = { items: `${BASE}/items` }\nexport const HOST = process.env.API_URL\n',
}
LIST, ADD, ONE, DROP = "list_items", "add_item", "one_item", "drop_item"

ROWS: dict[str, tuple[str, dict[str, float]]] = {
    # the platform
    "fetch": ('export const send = () => fetch("/api/items")', {LIST: 0.95}),
    "fetch_window": ('export const send = () => window.fetch("/api/items")', {LIST: 0.95}),
    "fetch_method": ('export const send = () => fetch("/api/items", { method: "post", body: "" })', {ADD: 0.95}),
    "fetch_template": ('export const send = (id: string) => fetch(`/api/items/${id}`, { method: "DELETE" })', {DROP: 0.85}),
    "fetch_query": ('export const send = (q: string) => fetch("/api/items?q=" + q)', {LIST: 0.95}),
    "event_source": ('export function send() { return new EventSource("/api/items") }', {LIST: 0.95}),
    "xhr": ('export function send() {\n  const x = new XMLHttpRequest()\n  x.open("POST", "/api/items")\n  x.send()\n}', {ADD: 0.95}),
    # packages
    "axios": ('import axios from "axios"\nexport const send = () => axios.get("/api/items")', {LIST: 0.95}),
    "axios_renamed": ('import http from "axios"\nexport const send = () => http.post("/api/items", {})', {ADD: 0.95}),
    "axios_config": ('import axios from "axios"\nexport const send = () => axios({ url: "/api/items", method: "POST" })', {ADD: 0.95}),
    "ky": ('import ky from "ky"\nexport const send = () => ky("api/items", { prefixUrl: "/" })', {LIST: 0.95}),
    "ky_prefix": ('import ky from "ky"\nexport const send = () => ky.get("/items", { prefix: "/api/" })', {LIST: 0.95}),
    "ky_base": ('import ky from "ky"\nexport const send = () => ky.get("items", { baseUrl: "/api/" })', {LIST: 0.95}),
    "ky_base_of_a_server_alone": (
        'import ky from "ky"\nexport const send = () => ky.get("api/items", { baseUrl: "http://localhost:3000" })',
        {LIST: 0.6},
    ),
    "ky_both": (
        'import ky from "ky"\nexport const send = () => ky.get("items", { prefix: "/api", baseUrl: "https://other.example" })',
        {LIST: 0.6},
    ),
    "ky_base_elsewhere": (
        'import ky from "ky"\nconst api = ky.create({ baseUrl: "https://other.example/v1/" })\nexport const send = () => api.get("/api/items")',
        {},
    ),
    "ofetch": ('import { $fetch } from "ofetch"\nexport const send = () => $fetch("/api/items", { method: "POST" })', {ADD: 0.95}),
    # a client made in another file, its base address with it
    "made": ('import { api } from "./lib/client"\nexport const send = () => api.get("/items")', {LIST: 0.95}),
    "made_default": ('import client from "./lib/client"\nexport const send = (id: number) => client.delete(`/items/${id}`)', {DROP: 0.85}),
    "made_reexported": ('import { api } from "./lib"\nexport const send = () => api.get("/items")', {LIST: 0.95}),
    "made_in_a_class": (
        'import axios from "axios"\nexport class Shop {\n  private http = axios.create({ baseURL: "/api" })\n'
        '  send() { return this.http.get("/items") }\n}',
        {LIST: 0.95},
    ),
    "made_in_a_typed_field": (
        'import axios, { AxiosInstance } from "axios"\nexport class Shop {\n  private http: AxiosInstance = axios.create({ baseURL: "/api" })\n'
        '  send() { return this.http.get("/items") }\n}',
        {LIST: 0.95},
    ),
    "made_in_a_constructor": (
        'import axios, { AxiosInstance } from "axios"\nexport class Shop {\n  private http: AxiosInstance\n  constructor() {\n'
        '    this.http = axios.create({ baseURL: "/api" })\n  }\n  send() { return this.http.post("/items", {}) }\n}',
        {ADD: 0.95},
    ),
    "made_in_the_function": (
        'import axios from "axios"\nexport function send() {\n  const http = axios.create({ baseURL: "/api" })\n  return http.get("/items")\n}',
        {LIST: 0.95},
    ),
    "made_and_called_itself": (
        'import { shop } from "./lib/shop"\nexport const send = () => shop("/items", { method: "POST" })',
        {ADD: 0.95},
    ),
    "required": (
        'const fetch = require("node-fetch")\nfunction send() { return fetch("/api/items") }\nmodule.exports = { send }',
        {LIST: 0.95},
    ),
    # addresses put together
    "constant": ('import { BASE } from "./lib"\nexport const send = () => fetch(`${BASE}/items`)', {LIST: 0.95}),
    "constant_object": ('import { PATHS } from "./lib"\nexport const send = () => fetch(PATHS.items)', {LIST: 0.95}),
    "constant_local": ('export function send() {\n  const url = "/api/items"\n  return fetch(url)\n}', {LIST: 0.95}),
    # what is not read is possible, not certain
    "base_unread": ('import { HOST } from "./lib"\nexport const send = () => fetch(`${HOST}/api/items`)', {LIST: 0.6}),
    "this_machine": ('export const send = () => fetch("http://localhost:8000/api/items")', {LIST: 0.6}),
    "options_unread": ('export const send = (o: RequestInit) => fetch("/api/items", o)', {LIST: 0.6, ADD: 0.6}),
    "through_a_cast": (  # which base address the client has is not followed through it
        'import axios from "axios"\nclass Shop { http = axios.create({ baseURL: "/api" }) }\n'
        'export function send(ctx: unknown) { return (ctx as Shop).http.get("/items") }',
        {LIST: 0.6},
    ),
    # and these reach nothing
    "other_host": ('export const send = () => fetch("https://api.example.com/api/items")', {}),
    "base_alone": ('import { items } from "./lib/client"\nexport const send = () => items.get("")', {LIST: 0.95}),
    "base_and_a_computed_part": (
        'import { items } from "./lib/client"\nexport const send = (id: string) => items.get(`${id}`)',
        {ONE: 0.85},
    ),
    "the_body_is_no_config": (
        'import axios from "axios"\nexport const send = () => axios.post("/api/items", { baseURL: "https://other.example" })',
        {ADD: 0.95},
    ),
    "the_config_after_the_body": (
        'import axios from "axios"\nexport const send = () => axios.post("/api/items", { baseURL: "/" }, { baseURL: "https://other.example" })',
        {},
    ),
    "a_named_config": (
        'import axios from "axios"\nconst config = { baseURL: "https://other.example" }\nexport const send = () => axios.get("/api/items", config)',
        {},
    ),
    "a_base_in_a_named_config": (
        'import axios from "axios"\nconst config = { baseURL: "/api" }\nexport const send = () => axios.get("/items", config)',
        {LIST: 0.95},
    ),
    "a_spread_config": (
        'import axios from "axios"\nconst config = { baseURL: "https://other.example" }\n'
        'export const send = () => axios.get("/api/items", { ...config })',
        {LIST: 0.6},
    ),
    "a_config_from_outside": (
        'import axios from "axios"\nexport const send = (config: object) => axios.get("/api/items", config)',
        {LIST: 0.6},
    ),
    "a_config_without_a_base": (
        'import axios from "axios"\nexport const send = (q: string) => axios.get("/api/items", { params: { q }, timeout: 5 })',
        {LIST: 0.95},
    ),
    "base_in_short": (
        'import axios from "axios"\nconst baseURL = "/api"\nconst http = axios.create({ baseURL })\nexport const send = () => http.get("/items")',
        {LIST: 0.95},
    ),
    "address_and_method_in_short": (
        'import axios from "axios"\nconst url = "/api/items"\nexport function send() {\n  const method = "POST"\n  return axios({ url, method })\n}',
        {ADD: 0.95},
    ),
    "base_and_an_unread_path": ('import { api } from "./lib/client"\nexport const send = (path: string) => api.get(path)', {LIST: 0.6}),
    "address_unread": ("export const send = (url: string) => fetch(url)", {}),
    "two_hosts": (
        'export const send = () => Promise.all([fetch("/api/items"), fetch("https://other.example/api/items")])',
        {LIST: 0.95},
    ),
    "nobody_declares_it": ('export const send = () => request.get("/api/items")', {}),
    "own_function_named_fetch": ('const fetch = (s: string) => s\nexport const send = () => fetch("/api/items")', {}),
    "parameter_named_fetch": ('export const send = (fetch: (s: string) => void) => fetch("/api/items")', {}),
    "parameter_hides_the_constant": ('const url = "/api/items"\nexport const send = (url: string) => fetch(url)', {}),
    "assigned_again": ('let url = "/api/items"\nurl = "/other"\nexport const send = () => fetch(url)', {}),
    "unlisted": ('import push from "some-router"\nexport const send = () => push("/api/items")', {}),
    "unlisted_constant": ('import push from "some-router"\nimport { PATHS } from "./lib"\nexport const send = () => push(PATHS.items)', {}),
    "module_of_node": (
        'import { join } from "path"\nimport fs from "node:fs"\nexport const send = () => fs.readFileSync("/api/items") + join("/api/items", "x")',
        {},
    ),
    "not_an_address": ('import _ from "lodash"\nexport const send = () => _.get({}, "a.b")', {}),
}
DEPENDENCIES = {"axios": "1", "ky": "1", "ofetch": "1", "node-fetch": "2", "some-router": "1", "lodash": "4"}


def _build(repo: Repo, db: Path, *mode: str) -> KnowledgeGraph:
    done = CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(db), "--verbose", *mode])
    assert done.exit_code == 0, done.output
    return load(db)


@pytest.fixture(scope="module")
def database(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("requests") / "graph.db"


@pytest.fixture(scope="module")
def built(database: Path) -> KnowledgeGraph:
    root = database.parent
    repo = Repo(root / "repo")
    repo.write("package.json", json.dumps({"name": "web", "dependencies": DEPENDENCIES}))
    repo.write("server/main.py", ROUTES)
    for path, text in SHARED.items():
        repo.write(path, text)
    for name, (text, _) in ROWS.items():
        repo.write(f"web/{name}.ts", text + "\n")
    repo.commit("base")
    return _build(repo, database)


def _reached(graph: KnowledgeGraph, file: str) -> dict[str, float]:
    """Handler -> confidence, for each handler that a function of the file is linked to."""
    out = {}
    for edge in graph.get_edges(EdgeType.CALLS):
        if edge.source_id.startswith(f"{file}:") and edge.target_id.startswith("server/main.py:"):
            out[edge.target_id.split(":")[1]] = edge.confidence
    return out


@pytest.mark.parametrize("name", ROWS)
def test_the_sending_function_calls_the_handler(built: KnowledgeGraph, name: str) -> None:
    assert _reached(built, f"web/{name}.ts") == ROWS[name][1]


def test_the_link_starts_at_the_function_that_sends(built: KnowledgeGraph) -> None:
    callers = {e.source_id for e in built.get_edges(EdgeType.CALLS) if e.target_id == "server/main.py:list_items:Function"}
    assert {"web/fetch.ts:send:Function", "web/made_in_a_class.ts:Shop.send:Method"} <= callers


CALL = 'import axios from "axios"\nexport const send = () => axios.get("/items")\n'
FULL = CALL.replace("/items", "/api/items")
MADE = 'import axios from "axios"\nexport const api = axios.create({ baseURL: "/api" })\n'
CALL_MADE = 'import { api } from "./made"\nexport const send = () => api.get("/items")\n'
SETS = 'import axios from "axios"\naxios.defaults.baseURL = "/api"\n'
#: A base address that one file sets for a client, and what the call of another file reaches. Which value holds depends on what
#: has run before the call: the link is there, and never certain.
SET_LATER: dict[str, tuple[dict[str, str], dict[str, float]]] = {
    "nowhere": ({"web/setup.ts": 'import axios from "axios"\naxios.defaults.timeout = 5\n', "web/send.ts": FULL}, {LIST: 0.95}),
    "a_path": ({"web/setup.ts": SETS, "web/send.ts": CALL}, {LIST: 0.6}),
    "another_server": ({"web/setup.ts": SETS.replace("/api", "https://other.example"), "web/send.ts": FULL}, {LIST: 0.6}),
    "unread": ({"web/setup.ts": SETS.replace('"/api"', "process.env.API"), "web/send.ts": FULL}, {LIST: 0.6}),
    "by_the_sender": ({"web/send.ts": SETS + CALL.split("\n", 1)[1]}, {LIST: 0.6}),
    "in_a_function": (
        {
            "web/setup.ts": 'import axios from "axios"\nexport function setup() {\n  axios.defaults.baseURL = "/api"\n}\n',
            "web/send.ts": CALL,
        },
        {LIST: 0.6},
    ),
    "for_the_tests": ({"web/src/setupTests.ts": SETS.replace("/api", "https://api.test"), "web/send.ts": FULL}, {LIST: 0.6}),
    "by_a_test": ({"web/setup.test.ts": SETS.replace("/api", "https://api.test"), "web/send.ts": FULL}, {LIST: 0.95}),
    "in_another_app": (
        {"admin/package.json": '{"name": "admin"}', "admin/setup.ts": SETS.replace("/api", "/admin"), "web/send.ts": FULL},
        {LIST: 0.6},
    ),
    "of_a_made_client": (
        {"web/made.ts": MADE, "web/setup.ts": 'import { api } from "./made"\napi.defaults.baseURL = "/v2"\n', "web/send.ts": CALL_MADE},
        {LIST: 0.6},
    ),
    "of_the_package_only": ({"web/made.ts": MADE, "web/setup.ts": SETS.replace("/api", "/v2"), "web/send.ts": CALL_MADE}, {LIST: 0.95}),
    "the_call_says_it_itself": (
        {"web/setup.ts": SETS.replace("/api", "/v2"), "web/send.ts": CALL.replace('"/items"', '"/items", { baseURL: "/api" }')},
        {LIST: 0.95},
    ),
}


@pytest.mark.parametrize("name", SET_LATER)
def test_a_base_address_that_another_file_sets(tmp_path: Path, name: str) -> None:
    files, reached = SET_LATER[name]
    repo = Repo(tmp_path / "repo")
    repo.write("web/package.json", json.dumps({"name": "web", "dependencies": DEPENDENCIES}))
    repo.write("server/main.py", ROUTES)
    for path, text in files.items():
        repo.write(path, text)
    repo.commit("base")
    assert _reached(_build(repo, tmp_path / "graph.db"), "web/send.ts") == reached


def test_two_requests_on_one_line_that_differ_in_the_host_only(built: KnowledgeGraph) -> None:
    names = {n.name for n in built.iter_nodes() if n.kind == NodeKind.API_CALL and n.file_path == "web/two_hosts.ts"}
    assert names == {"GET /api/items", "GET other.example/api/items"}


def _unlisted(db: Path) -> dict[str, dict[str, int]]:
    """What the api_surface tool reads from the database: package -> file -> calls."""
    adapter = KuzuAdapter(db)
    adapter.init_db(read_only=True)
    try:
        return _unlisted_clients(adapter)
    finally:
        adapter.close()


def test_a_package_that_is_no_known_client_is_named(built: KnowledgeGraph, database: Path) -> None:
    assert _unlisted(database) == {"some-router": {"web/unlisted.ts": 1, "web/unlisted_constant.ts": 1}}


def test_of_several_apps_with_the_same_route_the_own_one_answers(tmp_path: Path) -> None:
    repo = Repo(tmp_path / "repo")
    route = "export async function POST() {\n  return Response.json({})\n}\n"
    page = 'export const send = () => fetch("/api/text", { method: "POST" })\n'
    for app in ("shop", "shop-admin", "docs"):  # one name begins as another does
        repo.write(f"apps/{app}/package.json", json.dumps({"name": app, "dependencies": {"next": "15"}}))
        repo.write(f"apps/{app}/lib/send.ts", page)
    for app in ("shop", "shop-admin"):
        repo.write(f"apps/{app}/app/api/text/route.ts", route)
    repo.commit("base")
    graph = _build(repo, tmp_path / "graph.db")
    found = {(e.source_id.split("/")[1], e.target_id.split("/")[1], e.confidence) for e in graph.get_edges(EdgeType.CALLS)}
    assert found == {("shop", "shop", 0.95), ("shop-admin", "shop-admin", 0.95), ("docs", "shop", 0.6), ("docs", "shop-admin", 0.6)}


def test_an_app_inside_another_one_is_another_app(tmp_path: Path) -> None:
    """The root is an app, and so is a folder in it. Both have the route."""
    repo = Repo(tmp_path / "repo")
    for folder in ("", "admin/"):
        repo.write(f"{folder}package.json", json.dumps({"name": folder.strip("/") or "shop", "dependencies": {"next": "15"}}))
        repo.write(f"{folder}app/api/text/route.ts", "export async function GET() {\n  return Response.json({})\n}\n")
        repo.write(f"{folder}lib/send.ts", 'export const send = () => fetch("/api/text")\n')
    repo.commit("base")
    found = {
        (e.source_id.split(":")[0], e.target_id.split(":")[0], e.confidence)
        for e in _build(repo, tmp_path / "graph.db").get_edges(EdgeType.CALLS)
    }
    assert found == {("lib/send.ts", "app/api/text/route.ts", 0.95), ("admin/lib/send.ts", "admin/app/api/text/route.ts", 0.95)}


def test_an_address_with_an_unread_beginning_may_be_another_app(tmp_path: Path) -> None:
    """A route of the web app passes the request on to the api, which has the same route."""
    repo = Repo(tmp_path / "repo")
    for app in ("web", "api"):
        repo.write(f"apps/{app}/package.json", json.dumps({"name": app, "dependencies": {"next": "15"}}))
    repo.write("apps/api/app/api/text/route.ts", "export async function GET() {\n  return Response.json({})\n}\n")
    repo.write("apps/web/app/api/text/route.ts", "export async function GET() {\n  return fetch(`${process.env.API_URL}/api/text`)\n}\n")
    repo.commit("base")
    found = {(e.source_id, e.target_id, e.confidence) for e in _build(repo, tmp_path / "graph.db").get_edges(EdgeType.CALLS)}
    assert found == {("apps/web/app/api/text/route.ts:GET:Function", "apps/api/app/api/text/route.ts:GET:Function", 0.6)}


def test_every_known_client_names_its_documentation() -> None:
    assert all(client.docs.startswith("https://") for client in PACKAGES.values())


CLIENT = 'import axios from "axios"\nexport const api = axios.create({ baseURL: "BASE" })\n'
CALLER = 'import { api } from "./client"\nconst note = () => 1\nexport const send = () => { note(); return api.get("/items") }\n'


DEFAULTS = 'import axios from "axios"\naxios.defaults.baseURL = "BASE"\n'


@pytest.mark.parametrize("beside", [True, False], ids=["frontend_beside", "one_repository"])
def test_an_update_gives_what_a_build_gives(tmp_path: Path, beside: bool) -> None:
    """Only the base address changes, in a file that sends nothing; then only the call, or its client; then only a route."""
    server = Repo(tmp_path / "server")
    web = Repo(tmp_path / "web") if beside else server
    frontend = ["--frontend", str(web.path)] if beside else []
    web.write("package.json", json.dumps({"name": "web", "dependencies": {"axios": "1", "some-router": "1"}}))
    web.write("src/client.ts", CLIENT.replace("BASE", "/api"))
    web.write("src/shop.ts", CALLER)
    for n in range(9):
        web.write(f"src/pad{n}.ts", f"export const pad{n} = {n}\n")
        server.write(f"pad{n}.py", f"pad = {n}\n")
    if beside:
        web.commit("base")
    server.write("main.py", ROUTES)
    server.commit("base")

    def links(name: str, *mode: str) -> set[tuple[EdgeType, str, str, float]]:
        db = tmp_path / name / "graph.db"
        done = CliRunner().invoke(cli, ["build", "--repo", str(server.path), *frontend, "--db", str(db), "--verbose", *mode])
        assert done.exit_code == 0 and "falling back" not in done.output, done.output
        # every kind: a file must not lose its other links because a handler it reaches has changed
        return {(e.type, e.source_id, e.target_id, e.confidence) for e in load(db).iter_edges() if e.type != EdgeType.MEMBER_OF}

    def sent(name: str) -> dict[str, object]:
        """Each request with all that is known of it."""
        return {n.id: n.metadata for n in load(tmp_path / name / "graph.db").iter_nodes() if n.kind == NodeKind.API_CALL}

    def reaches(found: set[tuple[EdgeType, str, str, float]]) -> bool:
        return any(kind == EdgeType.CALLS and target == "main.py:list_items:Function" for kind, _, target, _ in found)

    assert reaches(links("kept"))
    push = CALLER.replace("./client", "some-router").replace("api.get", "api")
    steps = [
        (web, "src/client.ts", CLIENT.replace("BASE", "/v2"), False),
        (web, "src/client.ts", CLIENT.replace("BASE", "/api"), True),
        (web, "src/shop.ts", CALLER.replace('"/items"', '"/nothing"'), False),
        (web, "src/shop.ts", push, False),
        (web, "src/shop.ts", CALLER, True),
        (server, "main.py", ROUTES.replace("/api/items", "/api/goods"), False),
        (server, "main.py", ROUTES, True),
        (server, "README.md", "No source file changes.\n", True),
        (web, "src/setup.ts", DEFAULTS.replace("BASE", "https://other.example"), True),
        (web, "src/plain.ts", CALL.replace("/items", "/api/items"), True),
        (web, "src/setup.ts", DEFAULTS.replace("BASE", "/api"), True),
        (web, "src/setup.ts", "export const nothing = 1\n", True),  # no file imports it, and src/plain.ts depends on it
    ]
    for number, (repo, path, text, reached) in enumerate(steps):
        repo.write(path, text)
        repo.commit(str(number))
        updated, fresh = links("kept", "--incremental"), links(f"fresh{number}")
        assert reaches(fresh) is reached, number
        assert updated == fresh, number
        assert sent("kept") == sent(f"fresh{number}"), number
        named = _unlisted(tmp_path / "kept" / "graph.db")
        assert named == _unlisted(tmp_path / f"fresh{number}" / "graph.db"), number
        assert set(named) == ({"some-router"} if text == push else set()), number


def test_the_parsed_files_are_free_when_the_walk_ends(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The tracer holds the syntax tree of every file. The build frees them before its large steps, and it collects cycles
    rarely, so nothing may point back at the tracer."""
    repo = Repo(tmp_path / "repo")
    repo.write("web/package.json", json.dumps({"name": "web", "dependencies": DEPENDENCIES}))
    repo.write("web/send.ts", CALL_MADE)
    repo.write("web/made.ts", MADE)
    repo.commit("base")
    tracers: list[weakref.ref[TsCallTracer]] = []
    run = TsCallTracer.run

    def watched(self: TsCallTracer, files: set[str] | None = None) -> int:
        tracers.append(weakref.ref(self))
        return run(self, files)

    monkeypatch.setattr(TsCallTracer, "run", watched)
    gc.disable()
    try:
        _build(repo, tmp_path / "graph.db")
        assert [tracer() for tracer in tracers] == [None]
    finally:
        gc.enable()
