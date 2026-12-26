"""``import { Cart } from "./index"``, where the index only passes ``Cart`` on: the file uses ``Cart``, not the index alone, and who asks for the users of
``Cart`` is told so. Each form stands in a folder of its own."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.constants import EdgeType
from code_intel.db import GraphStore
from code_intel.mcp.tools.callers import format_callers
from code_intel.mcp.tools.impact import _batch_bfs
from code_intel.tests.differential import Repo, load, stored_db_diff
from code_intel.tests.graph_fixture import build_graph

CART = "export class Cart { pay() { return 1 } }\nexport function sum() { return 1 }\n"
ORDER = """export const Order = shape({})
export type Order = Read<typeof Order>
export interface Way { a: 1 }
export const Way = { a: 1 }
"""
COMMON = """function open() {}
function hidden() {}
function ring() {}
module.exports = { open, other: hidden }
module.exports.ring = ring
"""
USES, IMPORTS = EdgeType.USES_TYPE, EdgeType.IMPORTS

# name -> the files beside use.ts, use.ts, and what use.ts takes: symbol -> how
FORMS: dict[str, tuple[dict[str, str], str, dict[str, EdgeType]]] = {
    "by a star": (
        {"index.ts": 'export * from "./cart"\n'},
        'import { Cart, sum } from "./index"\n',
        {"cart.ts:Cart:Class": IMPORTS, "cart.ts:sum:Function": IMPORTS},
    ),
    "by name": ({"index.ts": 'export { Cart } from "./cart"\n'}, 'import { Cart } from "./index"\n', {"cart.ts:Cart:Class": IMPORTS}),
    "under another name": (
        {"index.ts": 'export { Cart as Basket } from "./cart"\n'},
        'import { Basket } from "./index"\n',
        {"cart.ts:Cart:Class": IMPORTS},
    ),
    "under another name, twice": (
        {"index.ts": 'export { Cart as Basket } from "./cart"\n'},
        'import { Basket as Mine } from "./index"\n',
        {"cart.ts:Cart:Class": IMPORTS},
    ),
    "through two": (
        {"index.ts": 'export * from "./all"\n', "all.ts": 'export * from "./cart"\n'},
        'import { Cart } from "./index"\n',
        {"cart.ts:Cart:Class": IMPORTS},
    ),
    "in a circle": (
        {"index.ts": 'export * from "./all"\n', "all.ts": 'export * from "./index"\nexport * from "./cart"\n'},
        'import { Cart, none } from "./index"\n',
        {"cart.ts:Cart:Class": IMPORTS},
    ),
    "imported first, exported then": (
        {"index.ts": 'import { Cart } from "./cart"\nexport { Cart }\n'},
        'import { Cart } from "./index"\n',
        {"cart.ts:Cart:Class": IMPORTS},
    ),
    "a name of its own": (
        {"index.ts": 'export * from "./more"\n', "more.ts": "function sell() { return 1 }\nexport { sell as buy }\n"},
        'import { buy } from "./index"\n',
        {"more.ts:sell:Function": IMPORTS},
    ),
    "the default under a name": (
        {"index.ts": 'export { default as Shop } from "./shop"\n', "shop.ts": "export default class Store {}\n"},
        'import { Shop } from "./index"\n',
        {"shop.ts:Store:Class": IMPORTS},
    ),
    "a name as the default": (
        {"index.ts": 'export { Cart as default } from "./cart"\n'},
        'import Any from "./index"\n',
        {"cart.ts:Cart:Class": IMPORTS},
    ),
    "the default under any name": (
        {"shop.ts": "export default class Store {}\n"},
        'import Any from "./shop"\n',
        {"shop.ts:Store:Class": IMPORTS},
    ),
    "a type": (
        {"index.ts": 'export * from "./cart"\n'},
        'import type { Cart } from "./index"\nimport { type sum } from "./index"\n',
        {"cart.ts:Cart:Class": USES, "cart.ts:sum:Function": USES},
    ),
    "every kind": (
        {
            "index.ts": 'export * from "./kinds"\n',
            "kinds.ts": "export interface Way { a: 1 }\nexport type Or = 1 | 2\nexport enum Size { Big }\nexport const LIMIT = 3\n",
        },
        'import { Way, Or, Size, LIMIT } from "./index"\n',
        {
            "kinds.ts:Way:Interface": IMPORTS,
            "kinds.ts:Or:TypeAlias": IMPORTS,
            "kinds.ts:Size:Enum": IMPORTS,
            "kinds.ts:LIMIT:Constant": IMPORTS,
        },
    ),
    "a constant that stands for a class, with a type of its name": (
        {
            "index.ts": 'export { Known as Cart } from "./known"\n',
            "known.ts": 'import { Cart } from "./cart"\ninterface Known extends Cart {}\nconst Known = Cart as { new (): Known }\nexport { Known }\n',
        },
        'import { Cart } from "./index"\n',
        {"known.ts:Known:Interface": IMPORTS, "cart.ts:Cart:Class": IMPORTS},
    ),
    "the type alone of such a pair": (
        {
            "known.ts": 'import { Cart } from "./cart"\ninterface Known extends Cart {}\nconst Known = Cart as { new (): Known }\nexport { Known }\n',
        },
        'import type { Known } from "./known"\n',
        {"known.ts:Known:Interface": USES},
    ),
    "a constant that nobody exports where it stands": (
        {"known.ts": 'import { sum } from "./cart"\nconst add = sum\nexport { add as plus }\n'},
        'import { plus } from "./known"\n',
        {"cart.ts:sum:Function": IMPORTS},
    ),
    "a default that a call makes, beside a function of the importer's name": (
        {
            "shop.ts": "function open() { return 1 }\nfunction plugin() { return open() }\nexport default wrap(plugin)\ndeclare function wrap<T>(x: T): T\n"
        },
        'import open from "./shop"\n',
        {"shop.ts:plugin:Function": IMPORTS},
    ),
    "a default that several calls make, one in the other": (
        {"shop.ts": "class Nav {}\nexport default connect(null, {})(translated()(Nav))\n"},
        'import Bar from "./shop"\n',
        {"shop.ts:Nav:Class": IMPORTS},
    ),
    "all that a CommonJS module is, passed on by another": (
        {"index.js": 'module.exports = require("./shop")\n', "shop.js": "class Store {}\nmodule.exports = Store\n"},
        'import Any from "./index"\n',
        {"shop.js:Store:Class": IMPORTS},
    ),
    "all that a CommonJS module is, made by a call": (
        {"shop.js": "class Nav {}\nmodule.exports = watched(memo(Nav))\n"},
        'import Bar from "./shop"\n',
        {"shop.js:Nav:Class": IMPORTS},
    ),
    "a default that is made of an object": (
        {
            "shop.ts": "export const NAME = 'shop'\nexport const API = { open() { return NAME } }\nexport default Object.freeze(register(NAME, API))\n"
        },
        'import page from "./shop"\n',
        {"shop.ts:API:Constant": IMPORTS},
    ),
    "a default that is made of a class": (
        {"log.ts": "class Logger {}\nexport default new Logger()\n"},
        'import Log from "./log"\n',
        {"log.ts:Logger:Class": IMPORTS},
    ),
    "a default that waits for a call": (
        {"log.ts": "class Logger {}\nexport default await started(new Logger())\n"},
        'import Log from "./log"\n',
        {"log.ts:Logger:Class": IMPORTS},
    ),
    "a default that is a function with its first argument": (
        {"log.ts": "function log() {}\nexport default log.bind(null)\n"},
        'import Log from "./log"\n',
        {"log.ts:log:Function": IMPORTS},
    ),
    "a default with a style": (
        {"nav.tsx": "function Nav() { return <nav /> }\nexport default styled(Nav)`color: red`\n"},
        'import Bar from "./nav"\n',
        {"nav.tsx:Nav:Component": IMPORTS},
    ),
    "a default that a call makes of a class which has its name there": (
        {"nav.tsx": "export default observer(class Nav extends Bar { render() { return <nav /> } })\n"},
        'import Bar from "./nav"\n',
        {"nav.tsx:Nav:Class": IMPORTS},
    ),
    "a default that is made of one that is made": (
        {
            "nav.ts": "class Nav {}\nexport default connect(null)(translated()(Nav))\n",
            "all.ts": 'import Bar from "./nav"\nexport default memo(shown(Bar))\n',
        },
        'import Any from "./all"\n',
        {"nav.ts:Nav:Class": IMPORTS},
    ),
    "all that a module is, by require": (
        {"shop.ts": "class Shop {}\nexport = Shop\n"},
        'import Shop = require("./shop")\n',
        {"shop.ts:Shop:Class": IMPORTS},
    ),
    "all that a module is, by require under another name, for its type": (
        {"shop.ts": "class Shop {}\nexport = Shop\n"},
        'import type Any = require("./shop")\n',
        {"shop.ts:Shop:Class": USES},
    ),
    "a part of all that a module is": (
        {"shop.ts": "function run() {}\nfunction hidden() {}\nexport = { run, stop: hidden }\n"},
        'import { run, stop } from "./shop"\n',
        {"shop.ts:run:Function": IMPORTS, "shop.ts:hidden:Function": IMPORTS},
    ),
    "what a CommonJS module says in another way": (
        {
            "shop.js": "class Shop {}\nObject.defineProperty(exports, '__esModule', { value: true })\nexports.default = Shop\n",
            "sum.js": "function sum() {}\nif (typeof module !== 'undefined') { module.exports = sum }\n",
        },
        'import Shop from "./shop"\nimport sum from "./sum"\n',
        {"shop.js:Shop:Class": IMPORTS, "sum.js:sum:Function": IMPORTS},
    ),
    "a type with the name of a constant that the file keeps": (
        {"level.ts": "const Level = ['a', 'b']\nexport type Level = 'a' | 'b'\nconsole.log(Level)\n"},
        'import { Level } from "./level"\n',
        {"level.ts:Level:TypeAlias": IMPORTS},
    ),
    "a default that is a text itself": (
        {"version.ts": "const VERSION = '1.0'\nexport default VERSION\n"},
        'import NOW from "./version"\n',
        {"version.ts:VERSION:Constant": IMPORTS},
    ),
    "a default that is one or the other": (
        {"page.ts": "import { Kit } from 'kit'\nclass Page {}\nexport default Kit ?? (flag ? Page : Kit)\n"},
        'import Any from "./page"\n',
        {"page.ts:Page:Class": IMPORTS},
    ),
    "a constant that keeps what a call makes": (
        {
            "box.tsx": "function Box() { return <p /> }\nconst Styled = styled(Box)`a`\nexport default Styled\n",
            "two.ts": "class Two {}\nconst set = { a: 1 }\nconst Made = connect(1)(Two)\nexport default shown(set, Made)\n",
            "three.ts": "class Three {}\nconst three = new Three()\nexport { three as Third }\n",
            "four.js": "class Four {}\nconst wrapped = memo(Four)\nmodule.exports = wrapped\n",
        },
        'import Bar from "./box"\nimport Any from "./two"\nimport { Third } from "./three"\nimport Other from "./four"\n',
        {
            "box.tsx:Box:Component": IMPORTS,
            "two.ts:Two:Class": IMPORTS,
            "three.ts:Three:Class": IMPORTS,
            "four.js:wrapped:Function": IMPORTS,  # it is a symbol itself
        },
    ),
    "a component whose class has the name of the file": (
        {"Card.vue": "<script lang='ts'>\nclass Card extends Vue {}\nexport default toNative(Card)\n</script>\n"},
        'import Card from "./Card.vue"\n',
        {"Card.vue:Card:Component": IMPORTS},
    ),
    "a part of an object that is all of a module": (
        {"shop.ts": "function run() {}\nconst api = { run }\nexport = api\n"},
        'import { run } from "./shop"\n',
        {"shop.ts:run:Function": IMPORTS},
    ),
    "a name of the importer's in a default that is an object or a list": (
        {"one.ts": "class One {}\nexport default { One }\n", "two.ts": "class Two {}\nexport default [Two]\n"},
        'import One from "./one"\nimport Two from "./two"\n',
        {"one.ts:One:Class": IMPORTS, "two.ts:Two:Class": IMPORTS},
    ),
    "a text that is all of a module": (
        {"a.js": "const VERSION = '1.0'\nmodule.exports = VERSION\n", "b.ts": "const LEVEL = 3\nexport = LEVEL\n"},
        'import NOW from "./a"\nimport HERE = require("./b")\n',
        {"a.js:VERSION:Constant": IMPORTS, "b.ts:LEVEL:Constant": IMPORTS},
    ),
    "a component whose script a call makes": (
        {
            "Card.vue": "<script>\nimport { Mix } from './mix'\nexport default mixins(Mix).extend({ name: 'Card' })\n</script>\n",
            "mix.ts": "export class Mix {}\n",
        },
        'import Card from "./Card.vue"\n',
        {"Card.vue:Card:Component": IMPORTS},
    ),
    "a name of the importer's that stands in what makes the default": (
        {
            "log.ts": "class Logger { static one() { return new Logger() } }\nexport default Logger.one()\n",
            "model.ts": "class Model {}\nexport default Model.extend({ a: 1 })\n",
            "routes.ts": "function routes() {}\nexport default routes()\n",
            "button.ts": "class Button {}\nexport default styled(Button).attrs({ a: 1 })((p) => p.a)\n",
            "page.ts": "class Page {}\nclass Other {}\nexport default flag ? Other : Page\n",
        },
        'import Logger from "./log"\nimport Model from "./model"\nimport routes from "./routes"\nimport Button from "./button"\nimport Page from "./page"\n',
        {
            "log.ts:Logger:Class": IMPORTS,
            "model.ts:Model:Class": IMPORTS,
            "routes.ts:routes:Function": IMPORTS,
            "button.ts:Button:Class": IMPORTS,
            "page.ts:Page:Class": IMPORTS,
        },
    ),
    "a default that is made of a package, a text of another file and a class": (
        {
            "names.ts": "export const NAME = 'home'\n",
            "page.ts": "import { Kit } from 'kit'\nimport * as all from './cart'\nimport { NAME } from './names'\nclass Page {}\nexport default made(Kit, all, NAME, Page)\n",
            "index.ts": 'export { default as Home } from "./page"\n',
        },
        'import { Home } from "./index"\n',
        {"page.ts:Page:Class": IMPORTS},
    ),
    "a package of the workspace": (
        {
            "package.json": '{"name": "top", "workspaces": ["packages/*"]}',
            "packages/element/package.json": '{"name": "@shop/element", "main": "src/index.ts"}',
            "packages/element/src/index.ts": 'export * from "./cart"\n',
            "packages/element/src/cart.ts": CART,
        },
        'import { Cart } from "@shop/element"\n',
        {"packages/element/src/cart.ts:Cart:Class": IMPORTS},
    ),
    "a constant and a type of one name": (
        {"index.ts": 'export * from "./order"\n', "order.ts": ORDER},
        'import { Order, Way } from "./index"\n',
        {
            "order.ts:Order:Constant": IMPORTS,
            "order.ts:Order:TypeAlias": IMPORTS,
            "order.ts:Way:Constant": IMPORTS,
            "order.ts:Way:Interface": IMPORTS,
        },
    ),
    "the type alone of these": (
        {"order.ts": ORDER},
        'import type { Order } from "./order"\nimport { type Way } from "./order"\n',
        {"order.ts:Order:TypeAlias": USES, "order.ts:Way:Interface": USES},
    ),
    "all that a module is": (
        {"shop.ts": "class Store {}\nexport = Store\n"},
        'import Any from "./shop"\n',
        {"shop.ts:Store:Class": IMPORTS},
    ),
    "all that a CommonJS module is": (
        {"shop.js": "class Store {}\nmodule.exports = Store\n"},
        'import Any from "./shop"\n',
        {"shop.js:Store:Class": IMPORTS},
    ),
    "what a CommonJS module gives by name": (
        {"index.ts": 'export * from "./shop"\n', "shop.js": COMMON},
        'import { open, ring, hidden } from "./index"\n',
        {"shop.js:open:Function": IMPORTS, "shop.js:ring:Function": IMPORTS},
    ),
    "a CommonJS module that not all is known of": (
        {"shop.js": "function open() {}\nObject.assign(exports, { open })\n"},
        'import { open } from "./shop"\n',
        {"shop.js:open:Function": IMPORTS},
    ),
}
# What it must not lead to.
WITHOUT: dict[str, tuple[dict[str, str], str]] = {
    "two stars that differ": (
        {"index.ts": 'export * from "./cart"\nexport * from "./other"\n', "other.ts": "export class Cart {}\n"},
        'import { Cart } from "./index"\n',
    ),
    "a default behind a star": (
        {"index.ts": 'export * from "./shop"\n', "shop.ts": "export default class Store {}\n"},
        'import Store from "./index"\n',
    ),
    "a private name": (
        {"index.ts": 'export * from "./more"\n', "more.ts": "class Hidden {}\nexport const seen = 1\n"},
        'import { Hidden } from "./index"\n',
    ),
    "a private name, asked for where it stands": (
        {"more.ts": "class Hidden {}\nexport const seen = 1\n"},
        'import { Hidden } from "./more"\n',
    ),
    "a default that is not there, by the name of a private function": (
        {"more.ts": "function open() {}\nexport const seen = 1\n"},
        'import open from "./more"\n',
    ),
    "a default that is an object, by the name of a private function": (
        {"more.ts": "function open() {}\nfunction shut() {}\nexport default { shut }\n"},
        'import open from "./more"\n',
    ),
    "a namespace of the index beside a star": (
        {"index.ts": 'export * from "./cart"\nexport namespace sum { export const a = 1 }\n'},
        'import { sum } from "./index"\n',
    ),
    "a function of the index that has its code elsewhere, beside a star": (  # it has no symbol, and it is not that of the star
        {"index.ts": 'export * from "./cart"\nexport declare function sum(): 2\n'},
        'import { sum } from "./index"\n',
    ),
    "a second name of the index beside a star": (
        {"index.ts": 'export * from "./cart"\nnamespace N { export const s = 1 }\nexport import sum = N.s\n'},
        'import { sum } from "./index"\n',
    ),
    "a text alone that the call which makes the default is given": (
        {"shop.ts": "export const NAME = 'shop'\nexport default register(NAME, 3)\n"},
        'import page from "./shop"\n',
    ),
    "a name of a namespace that is all of a module": (
        {"shop.ts": "class Shop {}\nnamespace Shop { export type Size = 1 }\nexport = Shop\n"},
        'import { Size } from "./shop"\n',
    ),
    "a part of all that a module is, by require": (
        {"shop.ts": "class Shop { static Size = 1 }\nexport = Shop\n"},
        'const { Size } = require("./shop")\nconsole.log(Size)\n',
    ),
    "two defaults that are made of each other": (
        {
            "one.ts": 'import two from "./two"\nexport default made(two)\n',
            "two.ts": 'import one from "./one"\nexport default made(one)\n',
        },
        'import one from "./one"\nimport two from "./two"\n',
    ),
    "a variable that has another value by then": (
        {"more.ts": 'import { sum } from "./cart"\nlet add = sum\nadd = () => 2\nexport { add }\n'},
        'import { add } from "./more"\n',
    ),
}


def _taken(graph, folder: str) -> dict[str, EdgeType]:
    """The symbols that use.ts of a folder imports, by their id in it."""
    source = f"{folder}/use.ts:use.ts:File"
    return {
        e.target_id.removeprefix(f"{folder}/"): e.type
        for e in graph.iter_edges()
        if e.source_id == source and e.type in (USES, IMPORTS) and not e.target_id.endswith(":File") and e.target_id.startswith(folder)
    }


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    root = tmp_path_factory.mktemp("forms")
    files = {"tsconfig.json": "{}"}
    folders = {}
    for number, (name, (more, use, *_)) in enumerate({**FORMS, **WITHOUT}.items()):
        folder = folders[name] = f"p{number}"
        files |= {
            f"{folder}/{path}": text
            for path, text in {"package.json": json.dumps({"name": folder}), "cart.ts": CART, **more, "use.ts": use}.items()
        }
    return root, build_graph(root, files), folders


@pytest.mark.parametrize("form", FORMS)
def test_the_import_leads_to_the_symbol_itself(built, form: str) -> None:
    root, graph, folders = built
    folder, wanted = folders[form], FORMS[form][2]
    assert _taken(graph, folder) == wanted
    leads_to = {e.target_id for e in graph.get_edges(IMPORTS, source_id=f"{folder}/use.ts:use.ts:File")}
    assert any(target.endswith(":File") for target in leads_to), "the file that the import names is loaded, too"
    with GraphStore(root / "out" / "graph.db") as store:
        store.init_db(read_only=True)
        for symbol in wanted:
            users = {row["id"] for rows in _batch_bfs(store, f"{folder}/{symbol}").values() for row in rows}
            assert f"{folder}/use.ts:use.ts:File" in users
            assert f"{folder}/use.ts" in format_callers(f"{folder}/{symbol}", store)


@pytest.mark.parametrize("form", WITHOUT)
def test_what_an_index_does_not_give_is_no_user(built, form: str) -> None:
    _, graph, folders = built
    assert _taken(graph, folders[form]) == {}


def test_a_call_and_a_base_class_are_told_no_more_than_before(tmp_path: Path) -> None:
    """What a call makes of a class is not that class: a package can call what stands on it. An object that is frozen is the same one."""
    files = {
        "package.json": "{}",
        "base.js": 'const { mixin } = require("lit-kit")\nclass Core { go() { return 1 } }\nmodule.exports = mixin(Core)\n',
        "page.js": 'const Base = require("./base")\nclass Page extends Base { onLoad() { return 1 } }\nnew Page()\n',
        "deep.ts": "class Core { go() { return 1 } }\nexport default mixin(1)(other(2)(Core))\n",
        "leaf.ts": 'import Deep from "./deep"\nexport class Leaf extends Deep { onLoad() { return 1 } }\nnew Leaf()\n',
        "api.ts": "const api = { load() { return 1 } }\nexport default Object.freeze(api)\n",
        "use.ts": 'import api from "./api"\nexport function run() { return api.load() }\nrun()\n',
    }
    graph = build_graph(tmp_path, files)
    assert not [e for e in graph.get_edges(EdgeType.EXTENDS) if e.target_id.endswith("Core:Class")]
    assert [e.source_id for e in graph.get_edges(EdgeType.CALLS) if "api.load" in e.target_id] == ["use.ts:run:Function"]
    live = {n.id: (n.metadata or {}).get("dead_status") for n in graph.iter_nodes() if n.name == "onLoad"}
    assert live == {"page.js:Page.onLoad:Method": "alive", "leaf.ts:Leaf.onLoad:Method": "alive"}


def test_what_is_called_through_a_module_with_a_name(tmp_path: Path) -> None:
    files = {
        "package.json": "{}",
        "cart.ts": CART,
        "index.ts": 'export * as ns from "./cart"\n',
        "use.ts": 'import { ns } from "./index"\nexport function run() { return ns.sum() }\n',
    }
    build_graph(tmp_path, files)
    with GraphStore(tmp_path / "out" / "graph.db") as store:
        store.init_db(read_only=True)
        assert "use.ts" in format_callers("cart.ts:sum:Function", store)


def _built(repo: Repo, db: Path, *mode: str):
    result = CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(db), "--verbose", *mode], catch_exceptions=False)
    assert result.exit_code == 0 and "falling back" not in result.output, result.output
    assert not mode or "Incremental:" in result.output
    return load(db)


STAR = 'export * from "./cart"\n'
START = {
    "package.json": '{"name": "shop"}',
    "src/cart.ts": CART,
    "src/other.ts": "export class Other {}\n",
    "src/index.ts": STAR,
    "src/use.ts": 'import { Cart } from "./index"\n',
}
START |= {f"src/idle{n}.ts": f"export const idle{n} = {n}\n" for n in range(6)}  # an update of a third of the files is a whole build
# one edit after the other, and what use.ts takes then
EDITS: list[tuple[str, dict[str, str], dict[str, EdgeType]]] = [
    ("the body of a method behind the star", {"src/cart.ts": CART.replace("return 1 }", "return 2 }", 1)}, {"cart.ts:Cart:Class": IMPORTS}),
    ("it has another name", {"src/cart.ts": CART.replace("Cart", "Basket")}, {}),
    ("it is back", {"src/cart.ts": CART}, {"cart.ts:Cart:Class": IMPORTS}),
    (
        "a second star that has another one",
        {"src/index.ts": STAR + 'export * from "./other"\n', "src/other.ts": "export class Cart {}\n"},
        {},
    ),
    ("the other one is gone", {"src/other.ts": "export class Other {}\n"}, {"cart.ts:Cart:Class": IMPORTS}),
    ("the star is taken out", {"src/index.ts": 'export * from "./other"\n'}, {}),
    ("the index gives it under this name", {"src/index.ts": 'export { sum as Cart } from "./cart"\n'}, {"cart.ts:sum:Function": IMPORTS}),
    ("the index imports it first", {"src/index.ts": 'import { Cart } from "./cart"\nexport { Cart }\n'}, {"cart.ts:Cart:Class": IMPORTS}),
    (
        "it is imported and passed on under another name",
        {
            "src/index.ts": 'export { Cart as Kart } from "./cart"\n',
            "src/use.ts": 'import { Cart } from "./cart"\nexport { Kart } from "./index"\n',
        },
        {"cart.ts:Cart:Class": IMPORTS},
    ),
    ("an edit of what is taken twice", {"src/cart.ts": CART.replace("return 1 }", "return 3 }", 1)}, {"cart.ts:Cart:Class": IMPORTS}),
]


def test_an_update_leads_where_a_whole_build_does(tmp_path: Path) -> None:
    repo = Repo(tmp_path / "repo")
    for path, text in START.items():
        repo.write(path, text)
    repo.commit("start")
    updated = tmp_path / "updated" / "graph.db"
    assert _taken(_built(repo, updated), "src") == {"cart.ts:Cart:Class": IMPORTS}
    for number, (what, files, wanted) in enumerate(EDITS):
        for path, text in files.items():
            repo.write(path, text)
        repo.commit(what)
        whole = tmp_path / f"whole{number}" / "graph.db"
        assert _taken(_built(repo, whole), "src") == wanted, what
        assert _taken(_built(repo, updated, "--incremental"), "src") == wanted, what
        assert not stored_db_diff(updated, whole), what


def _dead(tmp_path: Path, passes_on: str) -> dict[str, tuple[str, str]]:
    files = {
        "package.json": '{"name": "shop", "private": true, "main": "main.ts"}',
        "worker.ts": "export interface Env { a: 1 }\nexport function scheduled(e: Env) { return 1 }\n",
        "types.ts": passes_on,
        "main.ts": 'import { Env } from "./types"\nexport function run(e: Env) { return 1 }\n',
    }
    graph = build_graph(tmp_path, files)
    said = {n.name: n.metadata or {} for n in graph.iter_nodes() if n.file_path == "worker.ts" and n.name in ("scheduled", "Env")}
    return {name: (marks.get("dead_status", ""), marks.get("dead_detail", "")) for name, marks in said.items()}


def test_a_type_that_another_file_passes_on_loads_no_file(tmp_path: Path) -> None:
    """No code of this project loads worker.ts, a framework may: nobody can say that it is dead. ``export *`` loads it."""
    assert _dead(tmp_path / "type", 'export type { Env } from "./worker"\n')["scheduled"] == ("suspected", "file_not_imported")
    assert _dead(tmp_path / "all", 'export * from "./worker"\n')["scheduled"][0] == "dead"


_OPEN = "function open() { return 1 }\nfunction hidden() { return 1 }\n"
COMMONJS_EDITS = {
    "a comment in a function": _OPEN.replace("return 1", "/* see exports */ return 1", 1) + "module.exports = { open }\n",
    "a name that a function gives later": _OPEN + "function later() { exports.hidden = hidden }\nmodule.exports = { open }\n",
    "it gives the name": _OPEN + "module.exports = { open, hidden }\n",
    "it may give more": _OPEN + "module.exports = { open }\nif (process.env.ALL) { exports.hidden = hidden }\n",
    "all by another name": _OPEN + "module.exports = { open, hidden: open }\n",
    "as at first": _OPEN + "module.exports = { open }\n",
}


def test_an_edit_of_a_commonjs_module_behind_an_index(tmp_path: Path) -> None:
    repo = Repo(tmp_path / "repo")
    start = {
        "package.json": '{"name": "shop"}',
        "src/t.js": COMMONJS_EDITS["as at first"],
        "src/index.ts": 'export * from "./t"\n',
        "src/use.ts": 'import { open, hidden } from "./index"\n',
        "src/call.js": 'const { hidden } = require("./t")\nhidden()\n',
    }
    for path, text in (start | {f"src/idle{n}.ts": f"export const idle{n} = {n}\n" for n in range(8)}).items():
        repo.write(path, text)
    repo.commit("start")
    updated = tmp_path / "updated" / "graph.db"
    assert _taken(_built(repo, updated), "src") == {"t.js:open:Function": IMPORTS}
    for number, (what, text) in enumerate(COMMONJS_EDITS.items()):
        repo.write("src/t.js", text)
        repo.commit(what)
        whole = tmp_path / f"whole{number}" / "graph.db"
        _built(repo, whole)
        _built(repo, updated, "--incremental")
        assert not stored_db_diff(updated, whole), what
