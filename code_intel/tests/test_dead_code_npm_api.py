"""What an npm package gives its users is not dead, though nothing in the repository uses it."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from code_intel.tests.differential import Repo, build, load, run_replay
from pipeline.languages.ts_calls import trace_ts_calls

COMPILED = {"types": "./dist/index.d.ts", "import": "./dist/index.js", "require": "./dist/index.cjs"}


def _package(name: str, **more: object) -> str:
    return json.dumps({"name": name, "version": "1.0.0", **more})


FILES = {
    "package.json": json.dumps({"name": "root", "private": True, "workspaces": ["packages/*"]}),
    # the entry is compiled and not here; the build settings say what it is made of, and one subpath leads to nothing
    "packages/client/package.json": _package("@shop/client", main="./dist/index.js", exports={".": COMPILED, "./gone": "./dist/gone.js"}),
    "packages/client/tsup.config.ts": "import { defineConfig } from 'tsup';\nexport default defineConfig({ entry: { index: 'src/entry.ts' }, outDir: 'dist' });\n",
    "packages/client/src/entry.ts": "export { Client } from './client';\nexport * from './errors';\n",
    "packages/client/src/client.ts": """import { Generated } from './generated/operations';

export class Client extends Generated {
  withToken(token: string) { return token; }
  get baseUrl() { return 'x'; }
  protected send() { return 1; }
  [Symbol.dispose]() { return 1; }
  private secret() { return 2; }
  #hidden() { return 3; }
}
""",
    "packages/client/src/generated/operations.ts": """export abstract class Generated {
  cloneBoard(id: string) { return id; }
  getWebsiteGoal(id: string) { return id; }
  private inner() { return 1; }
}
""",
    "packages/client/src/errors.ts": "export function isApiError(e: unknown) { return !!e; }\n",
    "packages/client/src/helper.ts": "export function forgotten() { return 1; }\n",
    # no settings: the one folder that has the entry's file
    "packages/plain/package.json": _package("plain", main="dist/index.js"),
    "packages/plain/src/index.ts": """import { Hidden, Users } from './parts';

export function open(): Hidden { return new Hidden(); }
export function make() { const made = new Built(); return made; }
export const api = { get() { return 1; }, users: new Users() };
class Built { run() { return 1; } }
class Unused { never() { return 1; } }
""",
    "packages/plain/src/parts.ts": """export class Hidden { close() { return 1; } }
export class Users { list() { return []; } }
export class Other { lost() { return 1; } }
""",
    # a pattern, and a build command that names its source
    "packages/many/package.json": _package(
        "many",
        exports={".": "./lib/main.js", "./features/*": "./lib/features/*.js"},
        scripts={"build": "esbuild code/main.ts --outdir=lib"},
    ),
    "packages/many/code/main.ts": "export const start = () => 1;\n",
    "packages/many/code/features/one.ts": "export function feature() { return 1; }\n",
    "packages/many/code/inside/two.ts": "export function kept() { return 1; }\n",
    # CommonJS, not compiled
    "packages/old/package.json": _package("old"),
    "packages/old/index.js": "function run() { return 1; }\nfunction own() { return 2; }\nmodule.exports = { run, more: require('./more') };\n",
    "packages/old/more.js": "exports.extra = function () { return 1; };\n",
    # the default and another name for one class; what its method gives back is not exported, and its base came in under another name
    "packages/shop/package.json": _package("shop", main="./dist/index.js", exports={".": COMPILED}),
    "packages/shop/tsup.config.ts": "export default { entry: { index: 'src/shop.ts' }, outDir: 'dist' };\n",
    "packages/shop/src/shop.ts": "export { Store as default, Store as Market } from './store.js';\nexport * from './public.js';\n",
    "packages/shop/src/public.ts": "export function listPrices() { return [1]; }\n",
    "packages/shop/src/base.ts": """export class Base {
  refund() { return 4; }
  protected reserve() { return 3; }
  private localOnly() { return 2; }
  #extra() { return 1; }
}
""",
    "packages/shop/src/store.ts": """import { Base as Parent } from './base.js';
class Order {
  pay() { return 7; }
}
export class Store extends Parent {
  price() { return 2; }
  create(): Order { return new Order(); }
}
function unused() { return 8; }
export function behindClosedEntry() { return 9; }
""",
    # what a user holds is an interface: a call runs the member of the class behind it, of any that can be there
    "packages/query/package.json": _package("query", main="./dist/index.js"),
    "packages/query/src/index.ts": """export type { Query } from './types';
export { api, each, from } from './make';
""",
    "packages/query/src/types.ts": """export interface Runs { execute(): number; }
export interface Query extends Runs { where(x: string): Query; }
export interface Inside { away(): number; }
""",
    "packages/query/src/make.ts": """import type { Inside, Query } from './types';

class Slow {
  execute() { return 1; }
}
class QueryImpl implements Query {
  where(x: string): Query { return this; }
  execute() { return 3; }
  private note() { return 2; }
}
class Cached extends Slow implements Query {
  where(x: string): Query { return this; }
  tune() { return 4; }
}
class Quiet implements Inside {
  away() { return 5; }
}
interface Api { ping(): number; }
function build(): Api { return { ping() { return 6; } }; }
export function from(): Query { return new QueryImpl(); }
export function each(run: (q: Query) => void) { run(new Cached()); }
export function api(): Api { const made = build(); return made; }
""",
    # an object reaches the user on any way; a package that is private is bundled into this one
    "packages/ways/package.json": _package("ways", main="./dist/index.js"),
    "packages/ways/src/index.ts": """import { Inner } from '@shop/inner';
import * as base from './base';

class Invoice { settle() { return 1; } }
class Receipt { print() { return 1; } }
class Bill { send() { return 1; } }
class Entry { update() { return 1; } }
class Gift { wrap() { return 1; } }
class Failed extends Error { again() { return 1; } }
class Row { cells() { return 1; } }
class Part { fit() { return 1; } }
class Paper { fold() { return 1; } }
class Card extends Paper { sign() { return 1; } private secret() { return 1; } }
class Badge extends base.Marked(base.Plate) { pin() { return 1; } }
class Event { stop() { return 1; } }
class Never { asked() { return 1; } }
export function invoices() { return [new Invoice()]; }
const hidden = { receipt: new Receipt() };
export const ledger = { ...hidden };
export const bills = [new Bill()];
export const gift = Promise.resolve(new Gift());
export class Index {
  private cache = new Entry();
  #parts: unknown[] = [];
  current() { return this.cache; }
  parts() { this.#parts.push(new Part()); return this.#parts; }
}
export function check() { throw new Failed(); }
export function* rows() { yield new Row(); }
export function listen(run: Function) { run(new Event()); }
export const card = () => { let made; made = new Card(); return made; };
export const badges = () => new Map([['one', new Badge()]]);
export const inner = () => new Inner();
function unread() { return new Never(); }
""",
    "packages/ways/src/base.ts": """export class Plate { flat() { return 1; } }
export class Unused { flat2() { return 1; } }
export const Marked = (kind: any) => kind;
""",
    "packages/inner/package.json": _package("@shop/inner", private=True, main="src/index.ts"),
    "packages/inner/src/index.ts": "export class Inner { used() { return 1; } }\nexport class Spare { idle() { return 1; } }\n",
    # what a class is built on, by every way to name it; and TypeScript's own ``export =``
    "packages/built/package.json": _package("built", exports={".": "./dist/index.js", "./whole": "./dist/whole.js"}),
    "packages/built/src/index.ts": """import { First } from './inner';
import Renamed, { Second as Other } from './inner';
import * as inner from './inner';

const mixin = (base: any) => base;
const Mixed = mixin(inner.Fourth);
export class A extends First {}
export class B extends Renamed {}
export class C extends mixin(Other) {}
export class D extends inner.Third {}
export class E extends Mixed {}
export function make() {
  class Local { near() { return 1; } }
  return class F extends Local {};
}
""",
    "packages/built/src/inner/index.ts": "export * from './all';\nexport { default } from './last';\n",
    "packages/built/src/inner/all.ts": """export class First { one() { return 1; } }
export class Second { two() { return 1; } }
export class Third { three() { return 1; } }
export class Fourth { four() { return 1; } }
export class Fifth { five() { return 1; } }
""",
    "packages/built/src/inner/last.ts": "export default class Last { sixth() { return 1; } }\n",
    "packages/built/src/whole.ts": """import { part } from './part';
class Whole { all() { return 1; } }
class Rest { left() { return 1; } }
export = { Whole, part };
""",
    "packages/built/src/part.ts": "export function part() { return 1; }\nexport function apart() { return 1; }\n",
    # nobody can install these
    "packages/app/package.json": _package("app", private=True, main="src/index.ts"),
    "packages/app/src/index.ts": "export function forApp() { return 1; }\n",
    "packages/tool/package.json": _package("tool"),
    "packages/tool/src/tool.ts": "export function forTool() { return 1; }\n",
}

GIVEN = {
    "Client.withToken", "Client.baseUrl", "Client.send", "Client.[Symbol.dispose]", "Generated.cloneBoard", "Generated.getWebsiteGoal", "isApiError",
    "open", "make", "Hidden.close", "Users.list", "Built.run", "start", "feature", "run",
    "listPrices", "Base.refund", "Base.reserve", "Store.price", "Store.create", "Order.pay",
    "from", "each", "api", "QueryImpl.where", "QueryImpl.execute", "Cached.where", "Cached.tune", "Slow.execute", "build.ping",
    "Invoice.settle", "Receipt.print", "Bill.send", "Entry.update", "Gift.wrap", "Failed.again", "Row.cells", "Part.fit", "Paper.fold",
    "Card.sign", "Event.stop", "Inner.used", "Badge.pin", "Plate.flat",
    "First.one", "Second.two", "Third.three", "Fourth.four", "Last.sixth", "make.Local.near", "Whole.all", "part",
}  # fmt: skip
DEAD = {
    "Client.secret", "Client.#hidden", "Generated.inner", "forgotten", "Unused.never", "Other.lost", "kept", "own", "forApp", "forTool",
    "Base.localOnly", "Base.#extra", "unused", "behindClosedEntry", "QueryImpl.note", "Quiet.away",
    "Card.secret", "Never.asked", "unread", "Spare.idle", "Unused.flat2", "Fifth.five", "Rest.left", "apart",
}  # fmt: skip


def _judged(graph: KnowledgeGraph) -> dict[str, tuple[str, str]]:
    """Name -> what dead-code says of it, and the reason."""
    return {
        node.id.split(":")[1]: (str(meta.get("dead_status", "")), str(meta.get("alive_reason", "")))
        for node in graph.iter_nodes()
        if (meta := node.metadata or {}) and node.file_path.startswith("packages/")
    }


@pytest.fixture(scope="module")
def judged(tmp_path_factory: pytest.TempPathFactory) -> dict[str, tuple[str, str]]:
    root = tmp_path_factory.mktemp("npm")
    repo = Repo(root / "repo")
    for path, text in FILES.items():
        repo.write(path, text)
    repo.commit("base")
    build(repo.path, root / "graph.db", incremental=False)
    return _judged(load(root / "graph.db"))


@pytest.mark.parametrize("name", sorted(GIVEN))
def test_what_an_entry_leads_to_is_alive(judged: dict[str, tuple[str, str]], name: str) -> None:
    status, reason = judged[name]
    assert status not in ("dead", "suspected"), judged[name]
    ways = ("alive_public_api: given to the users of ", "has live callers", "alive_override: ")  # the last: built on Error, or on a mixin
    assert reason.startswith(ways), judged[name]


def test_what_an_entry_exports_says_for_whom(judged: dict[str, tuple[str, str]]) -> None:
    given = {name: judged[name][1] for name in ("Client", "isApiError", "open", "feature", "run")}
    of = {"Client": "@shop/client", "isApiError": "@shop/client", "open": "plain", "feature": "many", "run": "old"}
    assert given == {name: f"alive_public_api: given to the users of {package}" for name, package in of.items()}


def test_types_and_functions_that_lead_to_each_other_have_no_end(tmp_path: Path) -> None:
    """A generated client names thousands of types in one another."""
    many = 3000
    types = "".join(f"export interface T{n} {{ next: T{(n + 1) % many}; other: T{n * 7 % many}; }}\n" for n in range(many))
    chain = "".join(f"function f{n}() {{ return f{n + 1}(); }}\n" for n in range(many))
    last = f"class End {{ reached() {{ return 1; }} }}\nfunction f{many}() {{ return new End(); }}\nexport const start = () => f0();\n"
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", _package("deep", main="dist/index.js"))
    repo.write("src/index.ts", types + chain + last)
    repo.commit("base")
    build(repo.path, tmp_path / "graph.db", incremental=False)
    found = {n.id.split(":")[1]: (n.metadata or {}).get("dead_status") for n in load(tmp_path / "graph.db").iter_nodes()}
    assert found["End.reached"] == found["start"] == "alive"


@pytest.mark.parametrize("name", sorted(DEAD))
def test_what_no_entry_leads_to_is_judged_as_before(judged: dict[str, tuple[str, str]], name: str) -> None:
    assert judged[name][0] in ("dead", "suspected"), judged[name]  # the latter where no code imports the file


def test_an_update_gives_the_marks_a_full_build_gives(tmp_path: Path) -> None:
    entry = "packages/client/src/entry.ts"
    steps = [
        (
            "elsewhere",
            lambda repo: repo.write("packages/plain/src/parts.ts", FILES["packages/plain/src/parts.ts"] + "export const N = 1;\n"),
        ),
        ("no_more_exported", lambda repo: repo.write(entry, "export * from './errors';\n")),
        ("exported_again", lambda repo: repo.write(entry, FILES[entry])),
    ]
    found = run_replay(tmp_path, steps, initial_files=FILES)
    for step in found:
        assert step.diff.empty, (step.name, step.diff.summary())
        assert _judged(step.incremental) == _judged(step.full), step.name
    assert [_judged(step.incremental)["Generated.cloneBoard"][0] == "suspected" for step in found] == [
        False,
        True,
        False,
    ]  # no import loads its file
    assert found[0].incremental_path_taken


def test_the_marks_of_other_languages_stay(tmp_path: Path) -> None:
    """With ``--frontend`` an update has them all in one graph."""
    (tmp_path / "index.ts").write_text("export class A { a() { return 1; } }\n")
    marks = {"dead_code_refs": ["shop/cart.go:Cart.Total:Method"], "dead_code_root": "alive_exported: exported by the package"}
    graph = KnowledgeGraph()
    graph.add_node(Node(id="shop/cart.go:Cart:Class", name="Cart", kind=NodeKind.CLASS, file_path="shop/cart.go", metadata=dict(marks)))
    trace_ts_calls(graph, tmp_path)
    node = graph.get_node("shop/cart.go:Cart:Class")
    assert node is not None and node.metadata == marks
