"""A request whose address is read from an object or a variable that is given another value: each of them is an address that it asks."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import Repo, build, load, stored_db_diff
from code_intel.tests.graph_fixture import build_graph

SERVER = "import express from 'express'\nconst app = express()\napp.get('/api/orders', (q, r) => r.json(1))\napp.get('/api/v2/orders', (q, r) => r.json(2))\napp.listen(1)\n"
PACKAGE = {"package.json": '{"dependencies": {"express": "5", "axios": "1"}}', "server.ts": SERVER}
API = "export const API = { orders: '/api/orders', v1: { orders: '/api/orders' } }\n"
FROM = "import { API } from './api'\n"
ASK = "export const ask = () => fetch(API.orders)\n"
LATER = "export function later() { API.orders = '/api/v2/orders' }\n"
OLD, NEW = "endpoint:GET:/api/orders", "endpoint:GET:/api/v2/orders"
ONE, BOTH = {OLD: 0.95}, {OLD: 0.6, NEW: 0.6}


def _asked(graph: KnowledgeGraph) -> dict[str, float]:
    return {e.target_id: e.confidence for e in graph.iter_edges() if e.type == EdgeType.CALLS_ENDPOINT and e.confidence is not None}


@pytest.mark.parametrize(
    ("api", "ask", "late", "reached"),
    [
        # written, wherever: the declared address and each that is written
        (API + LATER, FROM + ASK, "", BOTH),
        (API, FROM + ASK + LATER, "", BOTH),
        (API, FROM + ASK, FROM + LATER, BOTH),
        (API, FROM + ASK, FROM + "Object.assign(API, { orders: '/api/v2/orders' })", BOTH),
        (API, FROM + ASK, "import * as all from './index'\nall.API.orders = '/api/v2/orders'", BOTH),
        (API, FROM + ASK.replace("API.orders", "API.v1.orders"), FROM + "API.v1 = { orders: '/api/v2/orders' }", BOTH),
        ("export default { orders: '/api/orders' }", "import API from './api'\n" + ASK, "import API from './api'\n" + LATER, BOTH),
        # one that cannot be read leaves the others possible
        (API, FROM + ASK, FROM + "API.orders = process.env.ORDERS", {OLD: 0.6}),
        # read, handed on, another key, or what a test writes
        (API, FROM + ASK, FROM + "import { show } from 'show'\nshow(API)\nconsole.log(API.orders)", ONE),
        (API, FROM + ASK, FROM + "API.v1.orders = '/api/v2/orders'", ONE),
    ],
)
def test_an_object_that_is_written_into(tmp_path: Path, api: str, ask: str, late: str, reached: dict[str, float]) -> None:
    files = {"api.ts": api, "index.ts": "export * from './api'\n", "ask.ts": ask, "late.ts": late + "\n"}
    assert _asked(build_graph(tmp_path, {**PACKAGE, **files})) == reached


@pytest.mark.parametrize(
    ("code", "reached"),
    [
        ("let url = '/api/orders'\n  if (n) url = '/api/v2/orders'\n  return fetch(url)", BOTH),
        ("let url\n  if (n) url = '/api/v2/orders'\n  else url = '/api/orders'\n  return fetch(url)", BOTH),
        ("let url = '/api/orders'\n  url = '/api/v2/orders'\n  return fetch(url)", {NEW: 0.95}),
        ("let url = '/api/orders'\n  const got = fetch(url)\n  url = '/api/v2/orders'\n  return got", ONE),
        ("let kind = 'orders'\n  if (n) kind = 'v2/orders'\n  return fetch(`/api/${kind}`)", BOTH),
        ("let url = '/api/orders'\n  if (n) url = '/api/v2/orders'\n  return axios.get(url)", BOTH),
        ("let url = '/api/orders'\n  if (n) url = process.env.URL\n  return fetch(url)", {OLD: 0.6}),
        ("for (let i = 0; i < n; i++) fetch(`/api/orders/${i}`)", {}),
    ],
)
def test_a_variable_that_is_given_another_value(tmp_path: Path, code: str, reached: dict[str, float]) -> None:
    ask = f"import axios from 'axios'\nexport function ask(n) {{\n  {code}\n}}\n"
    assert _asked(build_graph(tmp_path, {**PACKAGE, "ask.ts": ask})) == reached


SEND = "export async function get(url) { return fetch(url) }\nexport const send = (options) => fetch(options.url)\n"
THROUGH = FROM + "import { get, send } from './send'\n"
ALL = "export const API = { orders: '/api/orders', base: '/api', options: { url: '/api/orders' } }\n"


@pytest.mark.parametrize(
    ("ask", "late", "reached"),
    [
        ("export const ask = () => get(API.orders)", "", ONE),
        ("export const ask = () => get(API.orders)", "API.orders = '/api/v2/orders'", BOTH),
        ("export const ask = () => send({ url: API.orders })", "API.orders = '/api/v2/orders'", BOTH),
        ("export const ask = () => send(API.options)", "API.options.url = '/api/v2/orders'", BOTH),
        ("export const ask = () => get(`${API.base}/orders`)", "API.base = '/api/v2'", BOTH),
        ("export const ask = () => get(API.orders)", "API.orders = process.env.ORDERS", {OLD: 0.6}),
        # a variable: what it holds where it is handed on
        ("export function ask(n) {\n  let url = '/api/orders'\n  if (n) url = '/api/v2/orders'\n  return get(url)\n}", "", BOTH),
        ("export function ask(n) {\n  let url = '/api/orders'\n  url = '/api/v2/orders'\n  return get(url)\n}", "", {NEW: 0.95}),
        ("let url = '/api/orders'\nexport const next = () => { url = '/api/v2/orders' }\nexport const ask = () => get(url)", "", BOTH),
        # a key that the same function writes
        ("export function ask(n) {\n  const o = { v: 'orders' }\n  if (n) o.v = 'v2/orders'\n  return get(`/api/${o.v}`)\n}", "", BOTH),
        # what the function itself adds, what one gives back, and what a class holds
        ("const own = (path) => fetch(API.base + path)\nexport const ask = () => own('/orders')", "API.base = '/api/v2'", BOTH),
        ("const urlOf = () => API.orders\nexport const ask = () => get(urlOf())", "API.orders = '/api/v2/orders'", BOTH),
        (
            "class Client {\n  base = API.base\n  get(path) { return fetch(this.base + path) }\n}\nexport const ask = () => new Client().get('/orders')",
            "API.base = '/api/v2'",
            BOTH,
        ),
    ],
)
def test_an_address_that_goes_through_a_function_of_the_project(tmp_path: Path, ask: str, late: str, reached: dict[str, float]) -> None:
    files = {"api.ts": ALL, "send.ts": SEND, "ask.ts": f"{THROUGH}{ask}\n", "late.ts": f"{FROM}export function later() {{ {late} }}\n"}
    assert _asked(build_graph(tmp_path, {**PACKAGE, **files})) == reached


@pytest.mark.parametrize(
    "ask",
    [
        "let v = args[0]\nif (args[1]) v = 'v' + v\nget(`/api/x/${v}/y`)",
        "const o = { p: args[0] }\nif (args[1]) o.p = 'v' + o.p\nget(`/api/x/${o.p}/y`)",
        "export function ask(p) {\n  if (args[1]) p = 'v' + p\n  return get(`/api/x/${p}/y`)\n}\nask(args[0])",
    ],
)
def test_an_address_that_can_lead_to_several_routes_stays_beside_one_that_leads_to_one(tmp_path: Path, ask: str) -> None:
    """``/api/x/${v}/y`` can ask each of them, ``/api/x/v${v}/y`` the last one alone."""
    routes = "".join(f"app.get('/api/x/{one}/y', (q, r) => r.json(1))\n" for one in ("latest", "v1"))
    server = f"import express from 'express'\nconst app = express()\n{routes}app.listen(1)\n"
    files = {"server.ts": server, "send.ts": SEND, "ask.ts": f"import {{ get }} from './send'\nconst args = process.argv.slice(2)\n{ask}\n"}
    assert _asked(build_graph(tmp_path, {"package.json": '{"name": "a", "dependencies": {"express": "4"}}', **files})) == {
        "endpoint:GET:/api/x/latest/y": 0.6,
        "endpoint:GET:/api/x/v1/y": 0.6,
    }


@pytest.mark.parametrize(
    "ask", [ASK, "import { get } from './send'\nconst urlOf = () => API.orders\nexport const ask = () => get(urlOf())\n"]
)
def test_an_edit_of_the_file_that_writes(tmp_path: Path, ask: str) -> None:
    """It comes, writes another address, writes none, and goes; the file that asks stays as it is, and does not import it."""
    repo, db = Repo(tmp_path / "repo"), tmp_path / "graph.db"
    for path, text in {**PACKAGE, "api.ts": API, "send.ts": SEND, "ask.ts": FROM + ask, "main.ts": FROM + "console.log(API.v1)\n"}.items():
        repo.write(path, text)
    repo.commit("shop")
    build(repo.path, db, incremental=False)
    steps = [
        ("late.ts", FROM + LATER, BOTH),
        ("late.ts", FROM + LATER.replace("/api/v2/orders", "/api/v3/orders"), {OLD: 0.6}),
        ("late.ts", FROM + "export const later = () => API.orders\n", ONE),
        ("main.ts", FROM + LATER, BOTH),
        ("main.ts", None, ONE),
    ]
    for n, (path, text, reached) in enumerate(steps):
        repo.write(path, text) if text is not None else (repo.path / path).unlink()
        repo.commit(str(n))
        build(repo.path, db, incremental=True)
        build(repo.path, tmp_path / f"{n}.db", incremental=False)
        assert not stored_db_diff(db, tmp_path / f"{n}.db"), n
        assert _asked(load(db)) == reached, n


ITEMS = (
    "import express from 'express'\nconst app = express()\n"
    + "".join(f"app.get('/{v}/items', (q, r) => r.json([]))\n" for v in ("api", "v2", "v3"))
    + "app.listen(1)\n"
)
HANDS = """export const send = (p, { base = '/api' } = {}) => fetch(base + p)
export const second = (p, base = '/api') => fetch(base + p)
export const get = (url = '/api/items') => fetch(url)
export const nullish = (p, o) => fetch((o?.base ?? '/api') + p)
export const either = (p, o) => fetch((o?.base || '/api') + p)
export const through = (p, base) => send(p, { base })
export const bare = (url) => fetch(url)
"""
SET = "let base\n  if (beta) base = '/v2'\n  "
AT = "let url\n  if (beta) url = '/v2/items'\n  "


@pytest.mark.parametrize(
    ("code", "sure", "asked"),
    [
        # not set: the default of a parameter counts, over a function between, too
        (SET + "return send('/items', { base })", 0.6, "api v2"),
        (SET + "return second('/items', base)", 0.6, "api v2"),
        (SET + "return through('/items', base)", 0.6, "api v2"),
        (AT + "return get(url)", 0.6, "api v2"),
        # written out: undefined takes the default, null does not
        ("let base = undefined\n  if (beta) base = '/v2'\n  return send('/items', { base })", 0.6, "api v2"),
        ("let base = '/v2'\n  if (beta) base = undefined\n  return send('/items', { base })", 0.6, "api v2"),
        ("return send('/items', { base: beta ? '/v2' : undefined })", 0.6, "api v2"),
        ("return second('/items', beta ? '/v2' : null)", 0.95, "v2"),
        ("return second('/items', undefined)", 0.95, "api"),
        ("return second('/items', beta ? '/v2' : void 0)", 0.6, "api v2"),
        # ?? and ||, in the function and in the page
        (SET + "return nullish('/items', { base })", 0.6, "api v2"),
        (SET + "return either('/items', { base })", 0.6, "api v2"),
        ("let base = null\n  if (beta) base = '/v2'\n  return nullish('/items', { base })", 0.6, "api v2"),
        ("return either('/items', { base: '' })", 0.95, "api"),
        (AT + "return fetch(url ?? '/api/items')", 0.6, "api v2"),
        (AT + "return fetch(url || '/api/items')", 0.6, "api v2"),
        ("return fetch(null ?? '/api/items')", 0.95, "api"),
        (AT + "return bare(url ?? '/api/items')", 0.6, "api v2"),
        # as a part of a longer text, in its place and over a constant
        (SET + "return fetch((base || '/api') + '/items')", 0.6, "api v2"),
        (SET + "return fetch((base ?? '/api') + '/items')", 0.6, "api v2"),
        (SET + "return bare((base || '/api') + '/items')", 0.6, "api v2"),
        (SET + "return fetch(`${base ?? '/api'}/items`)", 0.6, "api v2"),
        (SET + "const at = base || '/api'\n  return fetch(at + '/items')", 0.6, "api v2"),
        ("const o = {}\n  if (beta) o.base = '/v2'\n  return fetch((o.base || '/api') + '/items')", 0.6, "api v2"),
        ("const o = {}\n  if (beta) o.base = '/v2'\n  return o.base && fetch((o.base || '/api') + '/items')", 0.95, "v2"),
        ("const o = {}\n  if (beta) o.base = '/v2'\n  return fetch(o.base + '/items')", 0.95, "v2"),  # ``undefined/items`` is no route
        ("const o = {}\n  o.base = '/v2'\n  return fetch((o.base || '/api') + '/items')", 0.95, "v2"),
        ("const o = {}\n  o.base = '/v2'\n  if (beta) return send('/items', { base: o.base })", 0.95, "v2"),
        ("const o = {}\n  if (beta) o.base = '/v2'\n  return send('/items', { base: o.base })", 0.6, "api v2"),
        ("const o = {}\n  o.base = '/v2'\n  return send('/items', o)", 0.6, "v2"),
        # given a value where it had none
        (SET + "base ??= '/v3'\n  return send('/items', { base })", 0.6, "v2 v3"),
        (SET + "base ||= '/v3'\n  return send('/items', { base })", 0.6, "v2 v3"),
        ("let base = null\n  if (beta) base = '/v2'\n  base ??= '/v3'\n  return nullish('/items', { base })", 0.6, "v2 v3"),
        # one behind the other
        ("let a, b\n  if (beta) a = '/v3/items'\n  if (more) b = '/v2/items'\n  return fetch(a ?? b ?? '/api/items')", 0.6, "api v2 v3"),
        ("return fetch(null ?? undefined ?? '/api/items')", 0.95, "api"),
        # a key that is set later, and a loop that may not run
        ("const o = {}\n  if (beta) o.base = '/v2'\n  return send('/items', o)", 0.6, "api v2"),
        ("let base\n  for (const b of beta) base = '/v2'\n  return send('/items', { base })", 0.6, "api v2"),
        ("let base\n  switch (beta) { case 1: base = '/v2'; break; case 3: base = '/v3' }\n  return send('/items', { base })", 0.6, "api v2 v3"),
        # set whenever it is read, or asked for only then
        ("let base = '/api'\n  if (beta) base = '/v2'\n  return send('/items', { base })", 0.6, "api v2"),
        (SET + "else base = '/v3'\n  return send('/items', { base })", 0.6, "v2 v3"),
        ("let base\n  base = '/v2'\n  return send('/items', { base })", 0.95, "v2"),
        ("let base\n  if (!beta) return\n  base = '/v2'\n  return send('/items', { base })", 0.95, "v2"),
        (AT + "return url && fetch(url)", 0.95, "v2"),
        (SET + "return base && send('/items', { base })", 0.95, "v2"),
        (SET + "if (!base) return\n  return send('/items', { base })", 0.95, "v2"),
        (SET + "if (base === undefined) return\n  return send('/items', { base })", 0.95, "v2"),
        (SET + "if (base != null) return send('/items', { base })", 0.95, "v2"),
        (SET + "if (base !== null) return send('/items', { base })", 0.6, "api v2"),
        (SET + "if (typeof base === 'string') return send('/items', { base })", 0.95, "v2"),
        (SET + "if (typeof base !== 'string') return\n  return send('/items', { base })", 0.95, "v2"),
        (SET + "if (typeof base !== 'undefined') return send('/items', { base })", 0.95, "v2"),
    ],
)  # fmt: skip
def test_a_variable_that_nothing_may_have_set(tmp_path: Path, code: str, sure: float, asked: str) -> None:
    """Each was run in node with and without *beta*, and asks for these."""
    page = (
        f"import {{ bare, either, get, nullish, second, send, through }} from './send'\nexport function load(beta, more) {{\n  {code}\n}}\n"
    )
    graph = build_graph(tmp_path, {**PACKAGE, "server.ts": ITEMS, "web/send.ts": HANDS, "web/page.ts": page})
    links = [e for e in graph.iter_edges() if e.type == EdgeType.CALLS_ENDPOINT and "web/page.ts" in e.source_id]
    assert {e.target_id: e.confidence for e in links} == {f"endpoint:GET:/{version}/items": sure for version in asked.split()}


@pytest.mark.parametrize(
    ("page", "asked"),
    [
        ("export let base = undefined\nexport const load = () => second('/items', base)", 0.6),
        ("export let base = null\nexport const load = () => fetch((base ?? '/api') + '/items')", 0.6),  # each route that ends so
        ("const base = undefined\nexport const load = () => second('/items', base)", 0.95),
    ],
)
def test_what_a_component_is_given_by_the_page_around_it(tmp_path: Path, page: str, asked: float) -> None:
    """``export let base = null`` of Svelte is only what it is without one, so the default of the function is not sure."""
    web = {
        "web/send.ts": HANDS,
        "web/Items.svelte": f"<script>\nimport {{ second }} from './send'\n{page}\n</script>\n<button on:click={{load}}>go</button>\n",
    }
    graph = build_graph(tmp_path, {**PACKAGE, "server.ts": ITEMS, **web})
    sure = [e.confidence or 0 for e in graph.iter_edges() if e.type == EdgeType.CALLS_ENDPOINT and "Items.svelte" in e.source_id]
    assert max(sure, default=0.0) == asked
