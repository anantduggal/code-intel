"""A route has no name that another line could say, and an event has none: who asks for one writes its path or its text. ``impact`` names those lines.
Anybody outside of the project can ask, too, so it never says that these are all; of the functions with a name it still does."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from code_intel.commands import cli
from code_intel.db import GraphStore
from code_intel.freshness.revisions import graph_dir, resolve_graph
from code_intel.mcp.code import Source
from code_intel.mcp.serving import ServingGraph
from code_intel.mcp.tools import asked_by_text
from code_intel.mcp.tools.asked_by_text import Asked
from code_intel.mcp.tools.callers import open_lines
from code_intel.models import is_unnamed
from code_intel.tests.differential import Repo, build, stored_db_diff

STORE = "export function load(id: string) {\n  return id\n}\n"
SERVER = """import express from 'express'
import { load } from './store'

const app = express()
const router = express.Router()
router.get(
  '/orders/:id',
  (req, res) => res.json(load(req.params.id)),
)
app.use('/api', router)
"""
UNDER_A_MOUNT = SERVER.replace("'/orders/:id'", "'/:id'").replace("'/api'", "'/orders'")
AT_THE_END = SERVER.replace("'/orders/:id'", "'/orders'")
CATCH_ALL = SERVER.replace("'/orders/:id'", "'*'").replace("'/api', ", "")
WINDOW = "import { load } from './store'\nipcMain.handle('save', () => load('1'))\n"
SOCKET = "import { load } from './store'\nsocket.on(\n  'done',\n  () => load('1'),\n)\n"


def _printed(tmp_path: Path, files: dict[str, str]) -> tuple[Repo, Path, str]:
    """The project, its graph, and what ``impact load`` prints there."""
    repo, db = Repo(tmp_path / "repo"), tmp_path / "repo/.code-intel/graph.db"
    for path, text in {
        "package.json": '{"dependencies": {"express": "4", "ky": "1", "axios": "1"}}\n',
        "src/store.ts": STORE,
        **files,
    }.items():
        repo.write(path, text)
    repo.commit("shop")
    build(repo.path, db, incremental=False)
    given = ["impact", "load", "--db", str(db), "--repo", str(repo.path)]
    return repo, db, CliRunner().invoke(cli, given, catch_exceptions=False, env={"COLUMNS": "300"}).stdout


def _asked(tmp_path: Path, files: dict[str, str]) -> tuple[str, Asked, str, list[Any]]:
    """The function without a name in a project, what asks for it, the printed answer, and the lines of requests that a link leads to it."""
    repo, db, printed = _printed(tmp_path, files)
    with GraphStore(resolve_graph(db)) as store:
        store.init_db(read_only=True)
        [handler] = [
            i for i, name in store.query("SELECT id, name FROM CodeNode") if is_unnamed(i, name) and i.startswith("src/server.ts:")
        ]
        found = open_lines([handler], ServingGraph(store), Source({"": repo.path}, graph_dir(db)), store, 200)
        linked = store.query(
            "SELECT a.file_path, a.start_line FROM Link r JOIN CodeNode a ON a.num = r.source WHERE r.type = 'CALLS_ENDPOINT'"
        )
    [(name, asked)] = found.asked_by_text.items()
    return name, asked, printed, linked


def _asking(tmp_path: Path, files: dict[str, str]) -> set[tuple[str, int]]:
    name, asked, printed, linked = _asked(tmp_path, files)
    lines = asked["lines"]
    assert f"`{name}`, by `{asked['looked_for']}`" in printed and not asked["any"]
    assert lines is not None and "Whole" in printed and ", but for who asks for a route or an event by its text: no other line" in printed
    assert ("none found for" in printed) is not bool(lines) and all(f"{path}: {line}" in printed for path, line in lines)
    return {*lines, *linked}


@pytest.mark.parametrize(
    ("server", "path", "text", "line"),
    [
        (SERVER, "web/api.ts", "import axios from 'axios'\nconst api = axios.create({ baseURL: process.env.API })\nexport const one = (id) => api.get('/orders/' + id)\n", 3),
        (SERVER, "web/api.ts", "import ky from 'ky'\nconst api = ky.create({ prefixUrl: '/api' })\nexport const all = () => api.get('orders')\n", 3),
        (SERVER, "web/api.ts", "export const url = (id: string) => [\n  '/api',\n  'orders',\n  id,\n].join('/')\n", 3),
        (SERVER, "web/api.ts", "export const url = (id: string) => BASE.replace(/\\/\\//g, '/') + 'orders/' + id\n", 1),
        (SERVER, "web/mail.ts", "export const mail = (id: string) => `\n  Your order: https://shop.example/api/orders/${id}\n`\n", 2),
        (SERVER, "web/page.tsx", "export const Page = () => <p>Don't <a href=\"/api/orders/5\">go</a></p>\n", 1),
        (SERVER, "web/page.html", '<p>Orders</p>\n<form action="/api/orders/5"></form>\n<b hx-get="/api/goods/5"></b>\n', 2),
        (SERVER, "api.yaml", "paths:\n  /api/orders/{id}:\n    get: {}\n", 2),
        (SERVER, "nginx.conf", "server {\n  location /api/orders/ { proxy_pass http://shop; }\n}\n", 2),
        (SERVER, "src/old.ts", "import express from 'express'\nconst old = express()\nold.get('/old/:id', (req, res) => res.redirect('/api/orders/' + req.params.id))\n", 3),
        (AT_THE_END, "web/api.ts", "export const url = (query: string) => `${BASE}/orders${query}`\n", 1),
        (AT_THE_END, "web/api.ts", "export const caps = () => BASE + '/Orders'\n", 1),
        (AT_THE_END, "web/api.ts", "export const go = () => fetch('/users').then(() => location.assign('/api/orders'))\n", 1),
        (AT_THE_END, "web/api.ts", "export const page = (n: number) => send('orders?page=' + n)\n", 1),
        (AT_THE_END, "web/api.ts", "import { hc } from 'hono/client'\nexport const all = () => hc(BASE).api.orders.$get()\n", 2),
        (UNDER_A_MOUNT, "web/api.ts", "export const url = (id: string) => BASE + '/orders/' + id\n", 1),
        (SERVER.replace("(req, res) =>", "cache.wrap('one', (req, res) =>").replace("id)),", "id))),"), "web/api.ts", "export const url = (id: string) => BASE + '/orders/' + id\n", 1),
        (AT_THE_END.replace("/orders'", "/order-:id'"), "web/api.ts", "export const url = (id: string) => BASE + '/order-' + id\n", 1),
        (SERVER.replace("router.get(", "router.on(\n  'GET',"), "web/api.ts", "export const url = (id: string) => BASE + '/orders/' + id\n", 1),
        (SERVER, "web/mail.ts", "export const mail = (id: string) => `<a href=\"${BASE}/orders/${id}\">Your order</a>`\n", 1),
        (AT_THE_END, "gateway.ts", "import express from 'express'\nexpress().use('/orders', createProxyMiddleware({ target: SHOP }))\n", 2),
        (WINDOW, "web/api.ts", "export const save = () => ipcRenderer.invoke('save')\n", 1),
        (SOCKET, "web/api.ts", "export const EVENTS = { DONE: 'done' }\nexport const end = () => emit(EVENTS.DONE)\n", 1),
        (SOCKET, "web/Page.vue", "<template>\n  <button @click=\"emit('done')\">Done</button>\n</template>\n", 2),
        (SOCKET, "end.sh", "# done\ncurl $SHOP -d '{\"event\": \"done\"}'\n", 2),
        (SOCKET.replace("'done'", "'player1'"), "web/api.ts", "export const ready = (n: number) => emit(`player${n}`)\n", 1),
        (SOCKET, "web/kind.ts", "export default 'done'\n", 1),
        (SOCKET, "web/api.ts", "export const end = () => socket.emit('done', 1, () => ended())\n", 1),
        (SOCKET, "web/api.ts", "export const relay = () => upstream.on('done', () => io.emit('done'))\n", 1),
        (SOCKET, "hooks.yaml", "hooks:\n  - events: [failed, done]  # when it ends\n", 2),
        (SOCKET.replace("'done'", "'update-value'"), "web/api.ts", "export const set = () => this.$emit('updateValue')\n", 1),
        (SOCKET.replace("'done'", "'order:done'"), "web/api.ts", "export const end = (kind: string) => emit(`order:${kind}`)\n", 1),
        (SOCKET.replace("'done'", "`order-${id}`"), "web/api.ts", "const order = 1\nexport const end = () => emit(`order-${id}`, order)\n", 2),
        (AT_THE_END.replace("'/orders'", "'/'").replace("'/api', ", ""), "web/page.tsx", "export const Page = () => <p>a / b <br /><a href=\"/orders\">1</a>\n  <a href=\"/\">2</a></p>\n", 2),
        (AT_THE_END.replace("'/orders'", "'/'").replace("'/api', ", ""), "up.sh", "# curl /\ncurl http://localhost:3000/orders/\ncurl http://localhost:3000/\n", 3),
        (AT_THE_END.replace("'/orders'", "'/'").replace("'/api', ", ""), "web/api.ts", "export const go = () => location.assign('/?from=page')\n", 1),
        (SOCKET.replace("'done'", "'->'"), "web/api.ts", "export const end = (): (() => void) => () => emit('->')\nexport const no = 'a -> b'\n", 1),
        (SOCKET.replace("'done'", "`${id} - x`"), "web/api.ts", "export const range = '3 - 4'\nexport const end = () => emit('5 - x')\n", 2),
    ],
)  # fmt: skip
def test_the_line_that_asks_for_it_is_named(tmp_path: Path, server: str, path: str, text: str, line: int) -> None:
    assert _asking(tmp_path, {"src/server.ts": server, path: text}) == {(path, line)}


@pytest.mark.parametrize(
    ("server", "text"),
    [
        (SERVER, "// GET /api/orders/5\nimport { orders } from './orders'\nexport const Page = () => <p>orders {orders.length}</p>\n"),
        (AT_THE_END, "import express from 'express'\nconst old = express()\nold.get('/old/orders', list)\nold.use('/orders', old)\n"),
        (AT_THE_END, "export const said = ['/orders-old', '/orders.json', '/reorders/5', 'all orders']\n"),
        (SOCKET, "export const said = ['all done', 'undone']\ntype Kind = 'done' | 'failed'\nsocket.on('done', ended)\nif (kind === 'done') close()\n"),
        (SOCKET.replace("() => load('1')", "() => {\n    log('done')\n    load('1')\n  }"), ""),
    ],
)  # fmt: skip
def test_what_only_looks_like_it_is_not_named(tmp_path: Path, server: str, text: str) -> None:
    assert _asking(tmp_path, {"src/server.ts": server, "web/other.tsx": text}) == set()


@pytest.mark.parametrize(
    ("server", "kind", "lines"),
    [
        (CATCH_ALL, "address", [("web/api.ts", 1)]),
        (CATCH_ALL.replace("'*'", "'/:id'"), "address", [("web/api.ts", 1)]),
        (SOCKET.replace("'done'", "`${kind}`"), "text", []),
    ],
)
def test_where_anything_can_be_meant_the_answer_says_so_and_not_that_none_was_found(
    tmp_path: Path, server: str, kind: str, lines: list[tuple[str, int]]
) -> None:
    """With the requests whose address nobody can read, where it is one."""
    text = "export const any = (url: string) => fetch(url)\nexport const one = () => [fetch('/orders/5'), emit('done')]\n"
    name, asked, printed, _ = _asked(tmp_path, {"src/server.ts": server, "web/api.ts": text})
    assert asked == {"looked_for": "", "any": kind, "lines": lines}
    theirs = "; requests that do not say theirs: web/api.ts: 1" if lines else ""
    assert f"- `{name}`: any {kind} can be meant{theirs}\n" in printed and "none found for" not in printed


def test_an_update_notes_what_a_fresh_build_notes(tmp_path: Path) -> None:
    """A mount in one file says under which path the route of another one is asked for."""
    routes = "import express from 'express'\nimport { load } from './store'\nexport const router = express.Router()\nrouter.get('/:id', (req, res) => load(req.params.id))\n"
    mount = "import express from 'express'\nimport { router } from './routes'\nconst app = express()\napp.use('/orders', router)\n"
    asks = "export const url = (id: string) => BASE + '/goods/' + id\nexport const any = (url: string) => fetch(url)\n"
    repo, db = Repo(tmp_path / "repo"), tmp_path / "graph.db"
    for path, text in {"package.json": '{"dependencies": {"express": "4"}}\n', "src/store.ts": STORE, "src/routes.ts": routes}.items():
        repo.write(path, text)
    repo.write("src/server.ts", mount)
    repo.write("web/api.ts", asks)
    repo.commit("shop")
    build(repo.path, db, incremental=False)
    for n, (path, text) in enumerate(
        [("src/server.ts", mount.replace("orders", "goods")), ("web/api.ts", "// lower\n" + asks), ("src/server.ts", "")]
    ):
        repo.write(path, text)
        repo.commit(str(n))
        build(repo.path, db, incremental=True)
        build(repo.path, tmp_path / f"{n}.db", incremental=False)
        assert not stored_db_diff(db, tmp_path / f"{n}.db")


def test_each_function_of_an_object_is_asked_for_by_its_texts(tmp_path: Path) -> None:
    """They are noted on the first one, here the one that runs before the handler."""
    route = "{ method: 'GET', url: '/orders/:id', preHandler: (req, res, next) => next(), handler: (req) => load(req.params.id) }"
    server = f"import Fastify from 'fastify'\nimport {{ load }} from './store'\nconst app = Fastify()\napp.route({route})\n"
    mail = "export const mail = (id: string) => `https://shop.example/orders/${id}`\n"
    *_, printed = _printed(tmp_path, {"src/server.ts": server, "web/mail.ts": mail})
    assert ".handler`, by `/orders`: web/mail.ts: 1" in " ".join(printed.split())


@pytest.mark.parametrize("beside", ["", "before: () => ready(), "])
def test_each_function_beside_an_event_is_asked_for_by_its_text(tmp_path: Path, beside: str) -> None:
    """No route leads to it, so the texts that the first one has are all there is."""
    bus = f"import {{ load }} from './store'\nbus.on('order:done', {{ {beside}after: () => load('1') }})\n"
    page = "export const finish = (bus) => bus.emit('order:done')\n"
    *_, printed = _printed(tmp_path, {"src/bus.ts": bus, "web/page.ts": page})
    assert "after`, by `order:done`: web/page.ts: 1" in " ".join(printed.split())


def test_the_texts_of_a_long_table_do_not_fill_the_answer(tmp_path: Path) -> None:
    table = ", ".join(f"text{i}: 'Text number {i}'" for i in range(400))
    code = f"import {{ load }} from './store'\ntranslate({{ {table}, items: (n) => load(n) }})\n"
    *_, printed = _printed(tmp_path, {"src/texts.ts": code})
    assert "Text number 0 or Text number 1 or" in printed and "Text number 399" not in printed


def test_the_word_to_look_for_is_worked_out_once_for_each_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each place in the project that has the word is held beside the text: with 400 of them the word is still the same."""
    asked = list[str]()
    words = asked_by_text._words
    monkeypatch.setattr(asked_by_text, "_words", lambda text: asked.append(text) or words(text))
    lines = "".join(f"export const n{n} = 'reorders{n}'\n" for n in range(400))
    assert _asking(tmp_path, {"src/server.ts": AT_THE_END, "src/many.ts": lines, "src/ask.ts": "fetch('/api/orders')\n"}) == {
        ("src/ask.ts", 1)
    }
    assert asked.count("orders") < 10, asked.count("orders")
