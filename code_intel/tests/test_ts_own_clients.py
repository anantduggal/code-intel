"""A request that a project sends through functions of its own, ``get("/orders")``, is that of the call, and leads to the route."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.constants import EdgeType, NodeKind
from code_intel.db import LINKS, GraphStore
from code_intel.freshness.revisions import resolve_graph
from code_intel.tests.differential import Repo, build, load, stored_db_diff
from code_intel.tests.graph_fixture import build_graph
from pipeline.languages.ts_sends import Sends

SERVER = """import express from 'express'
import { add, list, one } from './store'
const app = express()
app.get('/api/orders', list)
app.get('/api/orders/:id', one)
app.post('/api/orders', add)
app.get('/orders', page)
app.get('/', page)
"""
STORE = "export function list(req, res) {}\nexport function one(req, res) {}\nexport function add(req, res) {}\n"
#: umami's way: a hook gives the page what sends its requests, and four functions make the address on the way.
URLS = """function trimmed(path: string) { return path.replace(/^\\/+/, '') }
function join(base: string, path: string) {
  if (!base) return `/${trimmed(path)}`
  return `${base}/${trimmed(path)}`
}
export function urlOf(url: string) {
  return join(join(process.env.BASE, '/api'), url)
}
export const withQuery = (path: string, query: object = {}): string => (query ? `${path}?${query}` : path)
"""
SEND = """import { withQuery } from './urls'
export async function request(method: string, url: string) {
  return fetch(url, { method }).then(async (res) => res.json())
}
export async function httpGet(path: string, query: object = {}) {
  return request('GET', withQuery(path, query))
}
"""
HOOK = """import { useCallback } from 'react'
import { httpGet } from './send'
import { urlOf } from './urls'
export function useApi() {
  const own = (url: string) => urlOf(url)
  return { get: useCallback(async (url: string, query: object = {}) => httpGet(own(url), query), []) }
}
"""
PAGE = """import { useApi } from './hook'
export function Page({ id }) {
  const { get } = useApi()
  const all = () => get('/orders')
  return <a onClick={all} onFocus={() => get(`/orders/${id}`, { full: 1 })} />
}
"""
CHAIN = {"web/urls.ts": URLS, "web/send.ts": SEND, "web/hook.ts": HOOK, "web/page.tsx": PAGE}
LIST, ONE, ADD = "GET:/api/orders", "GET:/api/orders/{id}", "POST:/api/orders"


def _shop(tmp_path: Path, files: dict[str, str]) -> tuple[Repo, Path]:
    repo, db = Repo(tmp_path / "repo"), tmp_path / "graph.db"
    packages = '{"dependencies": {"express": "4", "axios": "1", "react": "19"}}\n'
    for path, text in {"package.json": packages, "server.ts": SERVER, "store.ts": STORE, **files}.items():
        repo.write(path, text)
    repo.commit("shop")
    build(repo.path, db, incremental=False)
    return repo, db


def _asked(db: Path) -> set[tuple[str, str, float]]:
    """The function that sends a request through another one, the route that it leads to, and how sure that is; "" for no route."""
    with GraphStore(resolve_graph(db)) as store:
        store.init_db(read_only=True)
        nodes = store.query("SELECT id, metadata FROM CodeNode WHERE kind = 'APICall'")
        links = store.query(f"SELECT a.id, b.id, r.confidence FROM {LINKS} WHERE r.type = 'CALLS_ENDPOINT'")
    found = {i: json.loads(metadata) for i, metadata in nodes}
    through = {i: said["func_name"] for i, said in found.items() if said.get("through")}
    led = {(through[i], route.removeprefix("endpoint:"), sure) for i, route, sure in links if i in through}
    return led | {(name, "", 0) for i, name in through.items() if i not in {a for a, _, _ in links}}


@pytest.mark.parametrize(
    ("own", "call", "reached"),
    [
        ("export const send = (method, url) => fetch(url, { method })", "send('GET', '/api/orders')", {(LIST, 0.95)}),
        ("export const send = (method, url) => fetch(url, { method })", "send('POST', '/api/orders')", {(ADD, 0.95)}),
        ("export const send = ({ url, method = 'GET' }) => fetch(url, { method })", "send({ url: '/api/orders' })", {(LIST, 0.95)}),
        ("export const send = ({ url, method: verb }) => fetch(url, { method: verb })", "send({ method: 'POST', url: '/api/orders' })", {(ADD, 0.95)}),
        ("export function send(options) {\n  const { url, method } = options\n  return fetch(url, { method })\n}", "send({ url: '/api/orders', method: 'POST' })", {(ADD, 0.95)}),
        ("export const send = (path, init) => fetch('/api' + path, init)", "send('/orders')", {(LIST, 0.95)}),
        ("export const send = (path, init) => fetch('/api' + path, { ...init, cache: 'no-store' })", "send('/orders', { method: 'POST' })", {(ADD, 0.95)}),
        ("export const send = (path, init) => fetch('/api' + path, { method: init?.method ?? 'GET' })", "send('/orders', {})", {(LIST, 0.95)}),
        ("import axios from 'axios'\nexport const send = (options) => axios({ ...options })", "send({ url: '/api/orders', method: 'post' })", {(ADD, 0.6)}),
        ("export class Api {\n  base = '/api'\n  get(path) { return fetch(this.base + path) }\n}\nexport const send = (path) => new Api().get(path)", "send(`/orders/${id}`)", {(ONE, 0.85)}),
        ("export class Api {\n  constructor(private base) {}\n  get(path) { return fetch(this.base + path) }\n}\nconst api = new Api(HOST)\nexport const send = (path) => api.get(path)", "send('/api/orders')", {(LIST, 0.6)}),
        ("export const send = (path) => fetch(new URL(path, location.origin).toString())", "send('/api/orders')", {(LIST, 0.6)}),
        ("export const send = (path) => fetch(path.startsWith('http') ? path : `/api${path}`)", "send('/orders')", {(LIST, 0.6)}),
        ("export const send = (path) => fetch('/api' + path)", "send(id ? `/orders/${id}` : '/orders')", {(LIST, 0.6), (ONE, 0.6)}),
        ("export const send = (path) => {\n  const request = new XMLHttpRequest()\n  request.open('GET', path)\n}", "send('/api/orders')", {(LIST, 0.95)}),
        ("export const send = (url, n = 3) => fetch(url).catch(() => send(url, n - 1))", "send('/api/orders')", {(LIST, 0.95)}),
        ("export const send = (method) => fetch('/api/orders', { method })", "send('POST')", {(ADD, 0.95)}),
        ("export function send(url) { if (!url) url = '/api/orders/1'; return fetch(url) }", "send('/api/orders')", {(LIST, 0.6), (ONE, 0.6)}),
        # what it is given is changed before it is sent, or somebody else may run
        ("export function send(url, init = {}) { init.method = 'POST'; return fetch(url, init) }", "send('/api/orders')", {(LIST, 0.6), (ADD, 0.6)}),
        ("export function send(init) { init.url = '/api' + init.url; return fetch(init.url) }", "send({ url: '/orders' })", {(LIST, 0.6)}),
        ("export const send = (url, init = { method: 'POST' }) => fetch(url, init)", "[send('/api/orders'), send('/api/orders', {})]", {(LIST, 0.95), (ADD, 0.95)}),
        ("export const send = (url, { json, ...init } = {}) => fetch(url, init)", "send('/api/orders', { method: 'POST', json: 1 })", {(ADD, 0.95)}),
        ("export const send = (url, n) => (n ? send(url + '/1', n - 1) : fetch(url))", "send('/api/orders', 1)", {(LIST, 0.6)}),
        ("class A {\n  base = '/api'\n  url(path) { return this.base + path }\n  get(path) { return fetch(this.url(path)) }\n}\nclass B extends A {\n  base = '/v2'\n}\nexport const send = (path) => new B().get(path)", "send('/orders')", {("", 0)}),
        ("class A {\n  base = '/x'\n  url(path) { return this.base + path }\n  get(path) { return fetch(this.url(path)) }\n}\nclass B extends A {\n  base = '/api'\n}\nexport const send = (path) => new B().get(path)", "send('/orders')", {(LIST, 0.95)}),
        ("class A {\n  base = '/x'\n  url(path) { return this.base + path }\n  get(path) { return fetch(this.url(path)) }\n}\nclass B extends A {\n  base = '/api'\n}\nexport const send = (path) => new A().get(path)", "send('/orders')", {("", 0)}),
        ("class A {\n  base = '/x'\n  url(path) { return this.base + path }\n  get(path) { return fetch(this.url(path)) }\n}\nclass B extends A {\n  constructor() { super(); this.base = '/api' }\n}\nclass C extends B {}\nexport const send = (path) => new C().get(path)", "send('/orders')", {(LIST, 0.95)}),
        ("class A {\n  base = '/x'\n  url(path) { return this.base + path }\n  get(path) { return fetch(this.url(path)) }\n}\nclass B extends A {\n  base = '/api'\n}\nconst load = (a: A, path) => a.get(path)\nexport const send = (path) => load(MADE, path)", "send('/orders')", {(LIST, 0.6)}),
        ("class A {\n  base = '/x'\n  use(b) { this.base = b }\n  get(path) { return fetch(this.base + path) }\n}\nexport const send = (path) => new A().get(path)", "send('/orders')", {(LIST, 0.6), ("GET:/orders", 0.6)}),
        ("class A {\n  base = '/x'\n  constructor(on) { if (on) this.base = '/api' }\n  get(path) { return fetch(this.base + path) }\n}\nexport const send = (path) => new A(1).get(path)", "send('/orders')", {(LIST, 0.6)}),
        ("class A {\n  base = this.base\n  get(path) { return fetch(this.base + path) }\n}\nexport const send = (path) => new A().get(path)", "send('/api/orders')", {(LIST, 0.6)}),
        ("class A {\n  base = ''\n  get(path) { return fetch(this.base + path) }\n}\nclass B extends A {\n  base = '/api'\n}\nconst load = (a: A, path) => a.get(path)\nexport const send = (path) => load(MADE, path)", "send('/orders')", {(LIST, 0.6), ("GET:/orders", 0.6)}),
        ("class A {\n  base = ''\n  get(path) { return fetch(this.base + path) }\n}\nconst api = new A()\napi.base = '/api'\nexport const send = (path) => api.get(path)", "send('/orders')", {(LIST, 0.6), ("GET:/orders", 0.6)}),
        ("interface Http { get(path: string): any }\nclass A implements Http { get(path: string) { return fetch('/api' + path) } }\nclass B implements Http { get(path: string) { return fetch(path) } }\nexport const send = (http: Http, path: string) => http.get(path)", "send(made, '/orders')", {(LIST, 0.6), ("GET:/orders", 0.6)}),
        # no address is given, the function says it itself, or the address is not what it is given
        ("export const send = ({ url, keys }) => url ? fetch(url) : keys", "send({ keys: [] })", set()),
        ("export const send = (id) => fetch(`/api/orders/${id}`)", "send(5)", set()),
        ("export const send = (url) => { console.log(url); return fetch('/api/orders') }", "send('/api/orders/5')", set()),
        ("export const send = (url) => fetch(TABLE[url])", "send('/api/orders')", set()),
        ("export const send = (url) => fetch(url === '/api/orders' ? '/a' : '/b')", "send('/api/orders')", set()),
    ],
)  # fmt: skip
def test_a_call_of_an_own_function_that_sends_a_request(tmp_path: Path, own: str, call: str, reached: set[tuple[str, float]]) -> None:
    _, db = _shop(
        tmp_path, {"web/api.ts": own + "\n", "web/page.ts": f"import {{ send }} from './api'\nexport const page = (id) => {call}\n"}
    )
    assert {(route, sure) for name, route, sure in _asked(db) if name == "page"} == reached


@pytest.mark.parametrize(
    ("body", "sure"),
    [
        ("let url = '/api' + path\n  if (query) url += '?' + query\n  return fetch(url)", 0.95),
        ("if (!path.startsWith('/api')) path = '/api' + path\n  return fetch(path)", 0.6),
        ("let url\n  url = `/api${path}`\n  return fetch(url)", 0.95),
    ],
)
def test_an_address_that_is_made_step_by_step(tmp_path: Path, body: str, sure: float) -> None:
    own, page = (
        f"export function send(path, query) {{\n  {body}\n}}\n",
        "import { send } from './api'\nexport const page = () => send('/orders')\n",
    )
    _, db = _shop(tmp_path, {"web/api.ts": own, "web/page.ts": page})
    assert _asked(db) == {("page", LIST, sure)}


def test_request_notes_keep_the_owner_at_the_call_site(tmp_path: Path) -> None:
    _, db = _shop(
        tmp_path,
        {
            "web/page.ts": "function send(url: string) { return fetch(url) }\n"
            "export const page = () => send('/api/orders');\n"
            "send('/api/orders/2');\n"
        },
    )
    assert {name for name, route, _ in _asked(db) if route == LIST} == {"page"}
    assert {name for name, route, _ in _asked(db) if route == ONE} == {"page.ts"}


def _paths_asked(folder: Path, own: str, page: str) -> set[str]:
    """What the calls in a page ask for."""
    _, db = _shop(folder, {"web/api.ts": own + "\n", "web/page.ts": page + "\n"})
    asked = [n for n in load(db).iter_nodes() if n.kind == NodeKind.API_CALL and n.file_path.endswith("page.ts")]
    return {(n.metadata or {})["url_path"] for n in asked}


@pytest.mark.parametrize(
    ("body", "paths"),
    [
        # a number that changes is any
        ("for (let i = 0; i < n; i++) get(`/api/${os}/${i}`)", {"/api/mac/:param"}),
        ("let i = 3\n  while (i) { get(`/api/${os}/${i}`); --i }", {"/api/mac/:param"}),
        ("let i = 1\n  while (n) { get(`/api/${os}/${i}`); i += 1 }", {"/api/mac/:param"}),
        ("let i = 1\n  while (n) { get(`/api/${os}/${i}`); i -= 1 }", {"/api/mac/:param"}),
        ("let i = 1\n  while (n) { get(`/api/${os}/${i}`); i = i + 1 }", {"/api/mac/:param"}),
        ("let i = 1\n  if (n) i = 2\n  get(`/api/${os}/${i}`)", {"/api/mac/:param"}),
        ("let o = { i: 1 }\n  o.i++\n  get(`/api/${os}/${o.i}`)", {"/api/mac/:param"}),
        ("const o = { i: 1 }\n  o.i++\n  get(`/api/${os}/${o.i}`)", {"/api/mac/:param"}),
        # one that does not is what it is
        ("const i = 1\n  get(`/api/${os}/${i}`)", {"/api/mac/1"}),
        ("let i = 1\n  get(`/api/${os}/${i}`)", {"/api/mac/1"}),
        # of two texts one or the other, or one behind the other
        ("let url = `/api/${os}/a`\n  url ??= '/api/b'\n  get(url)", {"/api/mac/a", "/api/b"}),
        ("let url = `/api/${os}/a`\n  url ||= '/api/b'\n  get(url)", {"/api/mac/a", "/api/b"}),
        ("let url = `/api/${os}`\n  url += '/b'\n  get(url)", {"/api/mac", "/api/mac/b"}),
        ("let url = `/api/${os}/`\n  url += 1\n  get(url)", {"/api/mac/", "/api/mac/1"}),
        # digits in quotes are a text
        ("let v = '1'\n  if (n) v = '2'\n  get(`/api/v${v}/${os}`)", {"/api/v1/mac", "/api/v2/mac"}),
        ("let v = '1'\n  v ||= '2'\n  get(`/api/${os}/${v}`)", {"/api/mac/1", "/api/mac/2"}),
        ("let v = '1'\n  v += 2\n  get(`/api/${os}/${v}`)", {"/api/mac/1", "/api/mac/12"}),
        ("let v = 1\n  if (n) v = 2\n  get(`/api/v${v}/${os}`)", {"/api/v:param/mac"}),
    ],
)
def test_a_variable_that_is_given_a_value_by_an_operator(tmp_path: Path, body: str, paths: set[str]) -> None:
    own = f"const get = (url) => fetch(url)\nexport function report(n, os) {{\n  {body}\n}}"
    asked = _paths_asked(tmp_path, own, "import { report } from './api'\nexport const page = () => report(1, 'mac')")
    assert asked and asked <= paths


@pytest.mark.parametrize(
    ("own", "path"),
    [
        ("class Api {\n  i = 1\n  next(path) { this.i++; return fetch(`/api/${this.i}${path}`) }\n}\nexport const api = new Api()", "/api/:param/orders"),
        ("export const api = { next: (path) => fetch(`/api/${1 + 1}${path}`) }", "/api/:param/orders"),
        ("export const api = { next: (path) => fetch(`/api/v${1}${path}`) }", "/api/v1/orders"),
    ],
)  # fmt: skip
def test_a_number_in_an_address(tmp_path: Path, own: str, path: str) -> None:
    assert _paths_asked(tmp_path, own, "import { api } from './api'\nexport const page = () => api.next('/orders')") == {path}


@pytest.mark.parametrize("beside", ["", "web/a-other.ts", "web/z-other.ts"])
def test_a_file_that_has_nothing_to_do_with_a_page_leaves_its_requests(tmp_path: Path, beside: str) -> None:
    """The request in the middle says ``/api/v1`` itself, and no route answers: the page asks for it all the same, whichever file is read first."""
    other = "const send = (path: string) => fetch('/api' + path)\nexport const other = () => send('/orders')\n"
    page = "import { next } from './m-api'\nexport const page = () => next('/orders')\n"
    files = {"web/m-api.ts": "export const next = (path: string) => fetch(`/api/v1${path}`)\n", "web/page.ts": page}
    graph = build_graph(tmp_path, {"server.ts": SERVER, **files, **({beside: other} if beside else {})})
    asked = [n for n in graph.iter_nodes() if n.kind == NodeKind.API_CALL and n.file_path == "web/page.ts"]
    assert [(n.metadata or {})["url_path"] for n in asked] == ["/api/v1/orders"]


def test_a_counter_in_an_object_leads_to_the_route_of_any(tmp_path: Path) -> None:
    page = "const o = { i: 0 }\nexport function page() {\n  while (o.i < 3) { fetch(`/api/orders/${o.i}`); o.i++ }\n}"
    assert _paths_asked(tmp_path, "", page) == {"/api/orders/:param"}


@pytest.mark.parametrize(
    ("top", "own", "last"),
    [
        ("let page = 0", "", "0"),
        ("let page = 0", "let page = 3\n  page++", ":param"),  # its own: what it is counted to is any
        ("let page = 0\nexport function next() { page++ }", "", ":param"),
        ("let page = 0", "page++", ":param"),
        ("let page = 0\nexport function back() { --page }", "", ":param"),
        ("const FIRST = 0\nlet page = FIRST\nexport function next() { page++ }", "", ":param"),
        ("let page = '1'\nexport function next() { page++ }", "", ":param"),
        ("let page = 0\nexport function next() { let page = 3; page++; return page }", "", "0"),  # another one
    ],
)
def test_a_counter_of_the_file(tmp_path: Path, top: str, own: str, last: str) -> None:
    page = f"{top}\nexport function load() {{\n  {own}\n  return fetch(`/api/orders/${{page}}`)\n}}"
    assert _paths_asked(tmp_path, "", page) == {f"/api/orders/{last}"}


def test_a_counter_of_another_file(tmp_path: Path) -> None:
    own = "export let page = 0\nexport function next() { page++ }"
    page = "import { page } from './api'\nexport const load = () => fetch(`/api/orders/${page}`)"
    assert _paths_asked(tmp_path, own, page) == {"/api/orders/:param"}


def test_an_object_that_is_changed_before_the_call(tmp_path: Path) -> None:
    page = "import { send } from './api'\nexport function page() {\n  const init: RequestInit = {}\n  init.method = 'POST'\n  return send('/api/orders', init)\n}\n"
    _, db = _shop(tmp_path, {"web/api.ts": "export const send = (url, init) => fetch(url, init)\n", "web/page.ts": page})
    assert _asked(db) == {("page", LIST, 0.6), ("page", ADD, 0.6)}


def test_a_hook_and_the_functions_that_make_the_address(tmp_path: Path) -> None:
    """The page ``/orders`` is no route of theirs: every way puts ``/api`` before it that says so much."""
    _, db = _shop(tmp_path, CHAIN)
    assert _asked(db) == {("Page.all", LIST, 0.6), ("Page", ONE, 0.6)}


EDITS = [
    ("web/send.ts", "'GET'", "'POST'", {("Page.all", ADD, 0.6), ("Page", "", 0)}),
    ("web/urls.ts", "'/api'", "'/v2'", {("Page.all", "", 0), ("Page", "", 0)}),
    ("web/send.ts", "fetch(url", "print(url", set()),
    ("web/hook.ts", "httpGet(own(url)", "httpGet(url", {("Page.all", "GET:/orders", 0.95), ("Page", "", 0)}),
    ("web/hook.ts", "=> urlOf(url)", "=> '/api/orders'", {("useApi.get", LIST, 0.95)}),
    ("server.ts", "'/api/orders/:id'", "'/api/orders/:id/full'", {("Page.all", LIST, 0.6), ("Page", "", 0)}),
]


@pytest.mark.parametrize(("path", "old", "new", "asked"), EDITS)
def test_an_edit_on_the_way_changes_the_requests_of_a_page_that_nobody_touched(
    tmp_path: Path, path: str, old: str, new: str, asked: set[tuple[str, str, float]]
) -> None:
    """And taking it back gives the first ones again: each time an update has what a build from nothing has."""
    repo, db = _shop(tmp_path, CHAIN)
    before = {**CHAIN, "server.ts": SERVER}[path]
    assert old in before
    for n, (text, expected) in enumerate([(before.replace(old, new), asked), (before, {("Page.all", LIST, 0.6), ("Page", ONE, 0.6)})]):
        repo.write(path, text)
        repo.commit(str(n))
        build(repo.path, db, incremental=True)
        build(repo.path, tmp_path / f"{n}.db", incremental=False)
        assert _asked(db) == expected and not stored_db_diff(db, tmp_path / f"{n}.db")


@pytest.mark.parametrize(
    "page",
    [
        "export const page = (all: Shop[]) => all.map((shop) => shop.get('/orders'))\n",
        "export function page() {\n  const make = () => new Shop()\n  return [make].map((run) => run().get('/orders'))\n}\n",
    ],
    ids=["a list of a type", "a list with a function"],
)
def test_what_a_call_tells_its_callback_is_known_when_all_files_are_walked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, page: str
) -> None:
    """Which base address counts hangs on the class of ``shop``, which only the ``map`` around it says. An update has what a build from nothing has,
    also where it walks the page last of all, only because its function sends something now."""
    api = "class Api {\n  base = '/x'\n  get(path: string): void { %s(this.base + path) }\n}\nexport class Shop extends Api {\n  base = '/api'\n}\n"
    repo, db = _shop(tmp_path, {"web/api.ts": api % "print", "web/page.ts": "import { Shop } from './api'\n" + page})
    assert not _asked(db)
    last: list[set[str]] = []

    def not_walked(*given: Any, real: Callable[..., set[str]] = Sends._not_walked) -> set[str]:
        last.append(real(*given))
        return last[-1]

    monkeypatch.setattr(Sends, "_not_walked", not_walked)
    repo.write("web/api.ts", api % "fetch")
    repo.commit("it sends")
    build(repo.path, db, incremental=True)
    assert last[0] == {"web/page.ts"} and last[-1] == set()
    build(repo.path, tmp_path / "anew.db", incremental=False)
    assert _asked(tmp_path / "anew.db") == {("page", LIST, 0.95)} and not stored_db_diff(db, tmp_path / "anew.db")


def test_a_file_that_an_update_walks_twice_notes_its_requests_once(tmp_path: Path) -> None:
    """Once for what its ``go`` is made with, and once for the path that it gives to a package from now on."""
    make = "import { Umzug } from 'umzug'\nexport function migrator(dir: string): { go: number } { %s; return { go: 1 } }\n"
    use = "import { go } from './start'\nexport function use() { return %s }\n"
    start = "import { migrator } from './make'\nimport { httpGet } from './send'\n"
    start += "export const { go } = migrator('migrations/*.ts')\nexport const orders = () => httpGet('/api/orders')\n"
    files = {**CHAIN, "web/make.ts": make % "log(dir)", "web/use.ts": use % "1", "web/start.ts": start}
    repo, db = _shop(tmp_path, files)
    repo.write("web/make.ts", make % "new Umzug({ migrations: { glob: dir } })")
    repo.write("web/use.ts", use % "go")
    repo.commit("it gives the path on")
    build(repo.path, db, incremental=True)
    build(repo.path, tmp_path / "anew.db", incremental=False)
    assert ("orders", LIST, 0.95) in _asked(db) and not stored_db_diff(db, tmp_path / "anew.db")


@pytest.mark.parametrize("folder", ["web", "frontend"])
def test_a_class_that_gives_a_field_another_value_in_a_file_that_nobody_touched(tmp_path: Path, folder: str) -> None:
    """Who is asked is read for the class that is made. Each time an update has what a build from nothing has."""
    base = "export class Api {\n  base = '/x'\n  get(path: string) { return fetch(%spath) }\n}\n"
    shop = "import { Api } from './api'\nexport class Shop extends Api {\n  base = '%s'\n}\nexport const shop = new Shop()\n"
    page = "import { shop } from './shop'\nexport const page = () => shop.get('/orders')\n"
    files = {
        f"{folder}/api.ts": base % "",
        f"{folder}/shop.ts": shop % "/api",
        f"{folder}/page.ts": page,
        f"{folder}/main.ts": "import './page'\n",
    }
    repo, db = _shop(tmp_path, files)
    known, other = {("page", LIST, 0.95)}, "GET:/orders"
    assert _asked(db) == {("page", other, 0.95)}
    states = [
        (f"{folder}/api.ts", base % "this.base + ", known),
        (f"{folder}/shop.ts", shop % "", {("page", other, 0.95)}),
        (f"{folder}/shop.ts", shop % "/api", known),
        (f"{folder}/main.ts", "import { shop } from './shop'\nshop.base = location.host\n", {("page", LIST, 0.6), ("page", other, 0.6)}),
        (f"{folder}/main.ts", "import './page'\n", known),
        (f"{folder}/api.ts", base % "", {("page", other, 0.95)}),
    ]
    for n, (path, text, asked) in enumerate(states):
        repo.write(path, text)
        repo.commit(str(n))
        build(repo.path, db, incremental=True)
        build(repo.path, tmp_path / f"{n}.db", incremental=False)
        assert _asked(db) == asked and not stored_db_diff(db, tmp_path / f"{n}.db"), n


STAND_IN = "import express from 'express'\nconst fake = express()\nfake.get('%s', stand)\nfunction stand(req, res) {}\n"
ASKS = "import { httpGet } from '%s'\nexport const %s = () => httpGet('%s')\n"


@pytest.mark.parametrize("path", ["/api/orders/7", "/api/orders/:id", "/api/:kind/7"])
def test_a_page_does_not_ask_the_server_of_a_test(tmp_path: Path, path: str) -> None:
    """Neither where the path of that one is more exact, nor where both have the same. Its own test asks it, through the same function."""
    own = STAND_IN % path + ASKS % ("../web/send", "own", "/api/orders/7")
    other = ASKS % ("../web/send", "other", "/api/orders/7")
    page = ASKS % ("./send", "page", "/api/orders/7")
    _, db = _shop(tmp_path, {**CHAIN, "web/page.ts": page, "test/a.test.ts": own, "test/b.test.ts": other})
    asked = {(name, sure) for name, _, sure in _asked(db) if name in ("page", "own", "other")}
    with GraphStore(resolve_graph(db)) as store:
        store.init_db(read_only=True)
        links = store.query(f"SELECT a.name, b.name FROM {LINKS} WHERE r.type = 'CALLS' AND b.name IN ('one', 'stand')")
    assert asked == {("page", 0.95), ("own", 0.95), ("other", 0.95)}
    assert {tuple(link) for link in links if link[0] in ("page", "own", "other")} == {("page", "one"), ("other", "one"), ("own", "stand")}


def test_an_open_path_of_a_test_does_not_answer_for_the_page(tmp_path: Path) -> None:
    """``/bills/:id`` of a stand-in fits all that ``send`` can ask for. The application has ``/bills/open``, and only the page says ``open``."""
    send = "export const send = (kind: string) => fetch(`/bills/${kind}`)\n"
    page = "import { send } from './api'\nexport const page = () => send('open')\n"
    real = SERVER + "app.get('/bills/open', open)\nfunction open(req, res) {}\n"
    _, db = _shop(tmp_path, {"server.ts": real, "web/api.ts": send, "web/page.ts": page, "test/a.test.ts": STAND_IN % "/bills/:id"})
    assert _asked(db) == {("page", "GET:/bills/open", 0.95)}


#: Who sends a request through a class or a function, and the only thing that is known of its address, in five ways.
THROUGH = {
    "of_base/api.ts": "import { Base } from './base'\nexport class Api extends Base {\n  get(path: string) { return fetch(this.base + path) }\n}\n",
    "of_base/base.ts": "export class Base {\n  base = '/api'\n}\n",
    "of_base/page.ts": "import { Api } from './api'\nexport const of_base = () => new Api().get('/items/7')\n",
    "of_subclass/api.ts": "export class Api {\n  base = '/api'\n  get(path: string) { return fetch(this.base + path) }\n}\n",
    "of_subclass/two.ts": "import { Api } from './api'\nexport class Two extends Api {\n  base = '/v2'\n}\n",
    "of_subclass/page.ts": "import { Two } from './two'\nexport const of_subclass = () => new Two().get('/items/7')\n",
    "from_outside/api.ts": "export class Api {\n  base = '/api'\n  get(path: string) { return fetch(this.base + path) }\n}\nexport const api = new Api()\n",
    "from_outside/boot.ts": "import { api } from './api'\nexport function boot() { api.base = '/v2' }\n",
    "from_outside/page.ts": "import { api } from './api'\nexport const from_outside = () => api.get('/items/7')\n",
    "of_interface/port.ts": "export interface Port { get(path: string): any }\n",
    "of_interface/api.ts": "import type { Port } from './port'\nexport class Api implements Port {\n  get(path: string) { return fetch('/api' + path) }\n}\n",
    "of_interface/page.ts": "import type { Port } from './port'\nexport const of_interface = (port: Port) => port.get('/items/7')\n",
    "plain/api.ts": "export const get = (path: string) => fetch('/api' + path)\n",
    "plain/page.ts": "import { get } from './api'\nexport const plain = () => get('/items/7')\n",
}
#: In Python, for ``--frontend`` reads no TypeScript beside that of the other repository.
ITEMS = """from fastapi import FastAPI
app = FastAPI()
@app.get("/api/items/{id}")
def one(id): ...
@app.get("/v2/items/{id}")
def two(id): ...
"""


@pytest.mark.parametrize(
    "layout", ["", "web/", "frontend/", "apps/frontend/", "frontend/frontend/", "frontend/src/", "--frontend", "[[repos]]"]
)
def test_a_request_leads_to_the_same_route_from_any_folder(tmp_path: Path, layout: str) -> None:
    """``frontend/`` is a folder like any other, but where ``--frontend`` puts another repository there."""
    apart, folder = layout in ("--frontend", "[[repos]]"), "" if layout.startswith(("--", "[[")) else layout
    server, pages = Repo(tmp_path / "ws/server"), Repo(tmp_path / "ws/frontend")
    server.write("server.py", ITEMS)
    for path, text in THROUGH.items():
        (pages if apart else server).write(folder + path, text)
    server.commit("server")
    if apart:
        pages.commit("pages")
    (tmp_path / "ws/.code-intel.toml").write_text(
        '[[repos]]\nname = "server"\npath = "server"\n\n[[repos]]\nname = "pages"\npath = "frontend"\n'
    )
    repo = tmp_path / "ws" if layout == "[[repos]]" else server.path
    more = ["--frontend", str(pages.path)] if layout == "--frontend" else []
    done = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(tmp_path / "graph.db"), *more])
    assert done.exit_code == 0, done.output
    api, v2 = "GET:/api/items/{id}", "GET:/v2/items/{id}"
    assert _asked(tmp_path / "graph.db") == {
        ("of_base", api, 0.95),
        ("of_subclass", v2, 0.95),
        ("from_outside", api, 0.6),
        ("from_outside", v2, 0.6),
        ("of_interface", api, 0.6),
        ("plain", api, 0.95),
    }


@pytest.mark.parametrize("folder", ["", "web/", "frontend/"])
def test_the_route_of_the_own_app_answers_a_page_in_any_folder(tmp_path: Path, folder: str) -> None:
    """Two servers have the route. The page is in no package of its own, so the one beside it answers, and not that of the package."""
    mock = "import express from 'express'\nconst app = express()\nexport function mocked(req, res) {}\napp.get('/api/items/:id', mocked)\n"
    page = "export const page = () => fetch('/api/items/7')\n"
    files = {"server.py": ITEMS, "tools/mock/package.json": '{"name": "mock"}\n', "tools/mock/server.ts": mock, f"{folder}page.ts": page}
    links = build_graph(tmp_path, files).get_edges(EdgeType.CALLS)
    assert {(e.target_id, e.confidence) for e in links if e.source_id.endswith("page.ts:page:Function")} == {
        ("server.py:one:Function", 0.95)
    }


@pytest.mark.parametrize("folder", ["web/", "frontend/", "frontend/frontend/"])
@pytest.mark.parametrize("field", ["base = API.base", "base\n  constructor() { this.base = API.base }"], ids=["a field", "the constructor"])
def test_an_edit_of_a_file_that_writes_into_what_a_class_reads(tmp_path: Path, folder: str, field: str) -> None:
    """The class takes its base address from an object, and another file writes into that. Only that file is edited."""
    files = {
        "urls.ts": "export const API = { base: '/api' }\n",
        "setup.ts": "import { API } from './urls'\nAPI.base = '/v1'\n",
        "api.ts": f"import {{ API }} from './urls'\nexport class Api {{\n  {field}\n  get(path: string) {{ return fetch(this.base + path) }}\n}}\n",
        "page.ts": "import { Api } from './api'\nexport const page = () => new Api().get('/items/7')\n",
    }
    repo, db = Repo(tmp_path / "repo"), tmp_path / "graph.db"
    for path, text in {"server.py": ITEMS, **{folder + path: text for path, text in files.items()}}.items():
        repo.write(path, text)
    repo.commit("pages")
    build(repo.path, db, incremental=False)
    repo.write(f"{folder}setup.ts", files["setup.ts"].replace("/v1", "/v2"))
    build(repo.path, db, incremental=True)
    assert _asked(db) == {("page", "GET:/api/items/{id}", 0.6), ("page", "GET:/v2/items/{id}", 0.6)}
    build(repo.path, tmp_path / "anew.db", incremental=False)
    assert not stored_db_diff(db, tmp_path / "anew.db")


#: What sends a request for the page beside it: a class, a function with the address from another one, and a function alone.
SENDERS = {
    "a class": "class Api {\n  base = '%s'\n  get(path: string) { return fetch(this.base + path) }\n}\nexport const get = (path: string) => new Api().get(path)\n",
    "two functions": "const url = (path: string) => '%s' + path\nexport const get = (path: string) => fetch(url(path))\n",
    "one function": "export const get = (path: string) => fetch('%s' + path)\n",
}


@pytest.mark.parametrize("sender", SENDERS)
@pytest.mark.parametrize("base", ["/api", "/v2"])
@pytest.mark.parametrize("folder", ["web/", "frontend/"])
def test_two_files_of_a_name_send_a_request_each(tmp_path: Path, folder: str, base: str, sender: str) -> None:
    """One at the root and one in a folder: neither says anything of the other, also after an edit of the first."""
    repo, db, routes = Repo(tmp_path / "repo"), tmp_path / "graph.db", {"/api": "one", "/v2": "two"}
    for at, address in (("", "/api"), (folder, base)):
        repo.write(f"{at}api.ts", SENDERS[sender] % address)
        repo.write(f"{at}page.ts", THROUGH["plain/page.ts"])
    repo.write("server.py", ITEMS)
    repo.commit("pages")
    for number, address in enumerate(("/api", "/v2")):
        repo.write("api.ts", SENDERS[sender] % address)
        build(repo.path, db, incremental=number > 0)
        links = load(db).get_edges(EdgeType.CALLS)
        assert {(e.source_id, e.target_id, e.confidence) for e in links if e.target_id.startswith("server.py:")} == {
            ("page.ts:plain:Function", f"server.py:{routes[address]}:Function", 0.95),
            (f"{folder}page.ts:plain:Function", f"server.py:{routes[base]}:Function", 0.95),
        }
    build(repo.path, tmp_path / "anew.db", incremental=False)
    assert not stored_db_diff(db, tmp_path / "anew.db")
