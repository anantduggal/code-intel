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


def test_an_edit_of_the_file_that_writes(tmp_path: Path) -> None:
    """It comes, writes another address, writes none, and goes; the file that asks stays as it is, and does not import it."""
    repo, db = Repo(tmp_path / "repo"), tmp_path / "graph.db"
    for path, text in {**PACKAGE, "api.ts": API, "ask.ts": FROM + ASK, "main.ts": FROM + "console.log(API.v1)\n"}.items():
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
