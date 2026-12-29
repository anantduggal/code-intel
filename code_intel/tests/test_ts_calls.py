"""TS/JS in-body calls: binding table, export table, declared-type receivers (pipeline/languages/ts_calls.py)."""

from __future__ import annotations

import json
import subprocess
import textwrap
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest
from click.testing import CliRunner
from tree_sitter import Node

from code_intel.cli import cli
from code_intel.constants import EdgeType, NodeKind
from code_intel.graph_diff import load_graph
from code_intel.tests.graph_fixture import build_graph
from pipeline.languages.ts_calls import Module, TsCallTracer, _Walker
from pipeline.ts_parser import replaces_require
from pipeline.ts_scopes import var_names
from pipeline.tsconfig import read_tsconfig, strip_jsonc

GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]

SHOP = {
    "pnpm-workspace.yaml": "packages:\n  - 'packages/*'\n",
    "package.json": '{"name": "shop", "private": true}\n',
    "tsconfig.base.json": '{\n  "$schema": "https://json.schemastore.org/tsconfig",\n  // shared\n  "compilerOptions": {"strict": true,},\n}\n',
    "packages/core/package.json": '{"name": "@shop/core", "main": "src/index.ts"}\n',
    "packages/core/tsconfig.json": '{"extends": "../../tsconfig.base.json", /* own */ "compilerOptions": {"rootDir": "src"}}\n',
    "packages/core/src/index.ts": """
        export * from './cart'
        export * from './orders'
        export { priceOf as price } from './pricing'
        export * as pricing from './pricing'
        export { default as Checkout } from './checkout'
    """,
    "packages/core/src/removable.ts": """
        export abstract class Removable {
          scheduleGc(): void {
            this.clear()
          }
          clear(): void {}
        }
    """,
    "packages/core/src/cart.ts": """
        import { Removable } from './removable'
        import { priceOf } from './pricing'

        export interface CartLine {
          product: Product
          qty: number
        }

        export class Product {
          label(): string { return 'p' }
          sku(): string { return 's' }
          code(): string { return 'c' }
          weight(): number { return 1 }
        }

        export class Owner {
          greet(): string { return 'hi' }
        }

        export class Cart extends Removable {
          #lines: Array<CartLine> = []
          items: Product[] = []
          byId = new Map<string, Product>()

          constructor(private owner: Owner) {
            super()
          }

          add(p: Product): void {
            this.items.push(p)
            this.scheduleGc()
          }

          total(): number {
            let sum = 0
            for (const p of this.items) {
              sum += priceOf(p) + p.weight()
            }
            this.items.forEach((p) => p.label())
            this.#lines.map((line) => line.product.sku())
            this.byId.get('x')?.code()
            this.owner.greet()
            return sum
          }

          first(): Product | undefined {
            return this.items[0]
          }
        }

        export const defaultCart = new Cart(new Owner())
    """,
    "packages/core/src/pricing.ts": """
        import type { Product } from './cart'

        export function priceOf(p: Product): number {
          return discount(1)
        }

        function discount(n: number): number {
          return n
        }
    """,
    "packages/core/src/orders.ts": """
        import { Cart, Owner } from './cart'

        export function createOrderService() {
          function place() {}
          return { place, cancel() {} }
        }

        export const orderService = createOrderService()

        export function makeCart(): Cart {
          return new Cart(new Owner())
        }

        export async function loadCart(): Promise<Cart> {
          return makeCart()
        }
    """,
    "packages/core/src/checkout.ts": "export default function checkout() {}\n",
    "packages/core/src/a.ts": "export function dup() {}\n",
    "packages/core/src/b.ts": "export function dup() {}\n",
    "packages/core/src/ambiguous.ts": "export * from './a'\nexport * from './b'\n",
    "packages/web/package.json": '{"name": "@shop/web"}\n',
    "packages/web/src/widget.tsx": """
        export function Widget() {
          return <span>w</span>
        }
    """,
    "packages/web/src/app.tsx": """
        import { Cart, makeCart, loadCart, price, pricing, Checkout, orderService, defaultCart } from '@shop/core'
        import * as core from '@shop/core'
        import { dup } from '../../core/src/ambiguous'
        import { Button } from 'some-ui-lib'
        import { Widget as ShopWidget } from './widget'

        export async function run() {
          const c = makeCart()
          c.total()
          const loaded = await loadCart()
          loaded.first()?.label()
          price(null as any)
          pricing.priceOf(null as any)
          core.makeCart()
          Checkout()
          orderService.place()
          defaultCart.add(null as any)
          const local = (x: number) => x
          local(1)
          dup()
          const anything: any = c
          anything.code()
          return new Cart(null as any)
        }

        export function shadow() {
          const makeCart = () => 1
          return makeCart()
        }

        export function App() {
          return (
            <div>
              <ShopWidget />
              <Button />
            </div>
          )
        }
    """,
    "packages/web/src/legacy.js": """
        const { priceOf } = require('../../core/src/pricing')

        function legacy() {
          return priceOf()
        }

        module.exports = { legacy }
    """,
}


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, src in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(src).lstrip())


def _git_repo(path: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run([*GIT, "add", "-A"], cwd=path, check=True)
    subprocess.run([*GIT, "commit", "-q", "-m", "init"], cwd=path, check=True)


def _make(root: Path) -> tuple[Path, Path]:
    be = root / "be"
    be.mkdir(parents=True)
    (be / "keep.py").write_text("x = 1\n")
    _git_repo(be)
    fe = root / "shop"
    _write(fe, SHOP)
    _git_repo(fe)
    return be, fe


def _build(be: Path, fe: Path, db: Path, *extra: str) -> None:
    res = CliRunner().invoke(cli, ["build", "--repo", str(be), "--frontend", str(fe), "--db", str(db), *extra])
    assert res.exit_code == 0, res.output


def _short(node_id: str) -> str:
    return node_id.removeprefix("frontend/packages/")


def _call_edges(g) -> dict[tuple[str, str], tuple[str, str]]:
    out = {}
    for e in g.iter_edges():
        if e.type in (EdgeType.CALLS, EdgeType.RENDERS) and (e.metadata or {}).get("language") == "typescript":
            out[(_short(e.source_id), _short(e.target_id))] = (e.metadata["resolution_tier"], e.metadata["call_kind"])
    return out


def _node(g, node_id: str):
    """The node, which must exist: a missing one fails here naming its id, not later as an attribute error on None."""
    node = g.get_node(node_id)
    assert node is not None, node_id
    return node


def _metadata(node) -> dict:
    assert node.metadata is not None
    return node.metadata


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory):
    root = tmp_path_factory.mktemp("tscalls")
    be, fe = _make(root)
    db = root / "out" / "graph.db"
    _build(be, fe, db)
    return be, fe, db, load_graph(db.parent)


RUN = "web/src/app.tsx:run:Function"
CART = "core/src/cart.ts:"


def test_imports_through_barrels_aliases_namespaces_and_defaults(built) -> None:
    calls = _call_edges(built[3])
    assert calls[(RUN, "core/src/orders.ts:makeCart:Function")] == ("import_resolved", "call")  # export * barrel
    assert calls[(RUN, "core/src/pricing.ts:priceOf:Function")] == ("import_resolved", "call")  # {priceOf as price}
    assert calls[(RUN, "core/src/checkout.ts:checkout:Function")] == ("import_resolved", "call")  # {default as X}
    assert calls[(RUN, CART + "Cart:Class")] == ("import_resolved", "new")
    assert calls[("web/src/legacy.js:legacy:Function", "core/src/pricing.ts:priceOf:Function")][0] == "import_resolved"
    assert calls[("core/src/pricing.ts:priceOf:Function", "core/src/pricing.ts:discount:Function")] == ("same_file", "call")


def test_declared_type_receivers(built) -> None:
    calls = _call_edges(built[3])
    expect = {
        (RUN, CART + "Cart.total:Method"),  # const c = makeCart(): Cart
        (RUN, CART + "Cart.first:Method"),  # await loadCart(): Promise<Cart>
        (RUN, CART + "Product.label:Method"),  # first(): Product | undefined
        (RUN, CART + "Cart.add:Method"),  # export const defaultCart = new Cart(...)
        (CART + "Cart.add:Method", "core/src/removable.ts:Removable.scheduleGc:Method"),  # inherited, abstract base
        ("core/src/removable.ts:Removable.scheduleGc:Method", "core/src/removable.ts:Removable.clear:Method"),  # this
        (CART + "Cart.total:Method", CART + "Product.weight:Method"),  # for (const p of this.items)
        (CART + "Cart.total:Method", CART + "Product.label:Method"),  # items.forEach((p) => p.label())
        (CART + "Cart.total:Method", CART + "Product.sku:Method"),  # #lines: Array<CartLine>, interface field
        (CART + "Cart.total:Method", CART + "Product.code:Method"),  # Map<string, Product>.get()
        (CART + "Cart.total:Method", CART + "Owner.greet:Method"),  # constructor(private owner: Owner)
    }
    for pair in expect:
        assert calls.get(pair, ("missing",))[0] == "receiver_method", pair
    assert calls[(RUN, "core/src/orders.ts:createOrderService.place:Function")][0] == "receiver_method"  # factory object
    assert calls[(CART + "Cart.constructor:Method", "core/src/removable.ts:Removable:Class")] == ("import_resolved", "super")
    assert all(
        e.confidence == 0.8
        for e in built[3].iter_edges()
        if (e.metadata or {}).get("resolution_tier") == "receiver_method" and (e.metadata or {}).get("language") == "typescript"
    )


def test_no_edge_for_locals_ambiguous_stars_any_or_third_party(built) -> None:
    calls = _call_edges(built[3])
    targets_from_run = {t for (s, t) in calls if s == RUN}
    assert not any(t.startswith(("core/src/a.ts", "core/src/b.ts")) for t in targets_from_run)  # two stars disagree
    assert (RUN, CART + "Product.code:Method") not in calls  # `any` receiver
    shadow = {t for (s, t) in calls if s == "web/src/app.tsx:shadow:Function"}
    assert all(t.startswith("web/src/app.tsx:shadow.") for t in shadow)  # local shadows the import
    ids = {n.id for n in built[3].iter_nodes()}
    assert ("web/src/app.tsx:App:Component", "web/src/widget.tsx:Widget:Component") in calls  # aliased JSX import
    dangling = [e for e in built[3].iter_edges() if e.target_id not in ids]
    assert not dangling, dangling[:3]  # <Button /> from a library leaves no edge


def test_a_tag_or_hook_of_a_library_is_not_linked_to_one_of_the_same_name(tmp_path: Path) -> None:
    page = 'import {{ Button, useCart, useQuery }} from "{}"\nexport function Page() {{ useCart(); useQuery("/x"); return <Button /> }}\n'
    files = {
        "own.tsx": "export function Button() { return <b /> }\nexport function useCart() {}\nexport function useQuery(url: string) {}\n",
        "library.tsx": page.format("some-ui"),
        "here.tsx": page.format("./own"),
    }
    uses = (EdgeType.CALLS, EdgeType.RENDERS, EdgeType.USES_HOOK)
    links = {(e.source_id.split(":")[0], e.target_id.split(":")[1]) for e in build_graph(tmp_path, files).iter_edges() if e.type in uses}
    assert links == {("here.tsx", name) for name in ("Button", "useCart", "useQuery")}


def test_module_level_initialisers_belong_to_the_file(built) -> None:
    calls = _call_edges(built[3])
    assert calls[("core/src/cart.ts:cart.ts:File", CART + "Cart:Class")][1] == "new"
    assert not any(s.endswith(":defaultCart:Constant") for (s, _t) in calls)


def test_check_and_incremental_match_full(built, tmp_path: Path) -> None:
    be, fe, db, _g = built
    assert CliRunner().invoke(cli, ["check", "--db", str(db)]).exit_code == 0
    work = tmp_path / "w"
    be2, fe2 = _make(work)
    db2 = work / "out" / "graph.db"
    _build(be2, fe2, db2)
    pricing = fe2 / "packages/core/src/pricing.ts"
    pricing.write_text(
        pricing.read_text().replace("return discount(1)", "return rebate(discount(1))")
        + "\nexport function rebate(n: number): number {\n  return n\n}\n"
    )
    subprocess.run([*GIT, "commit", "-qam", "rebate"], cwd=fe2, check=True)
    _build(be2, fe2, db2, "--incremental")
    inc = _call_edges(load_graph(db2.parent))
    full_db = work / "full" / "graph.db"
    _build(be2, fe2, full_db)
    full = _call_edges(load_graph(full_db.parent))
    assert ("core/src/pricing.ts:priceOf:Function", "core/src/pricing.ts:rebate:Function") in full
    assert inc == full


def test_strip_jsonc_and_extends(tmp_path: Path) -> None:
    raw = '{"$schema": "https://json.schemastore.org/tsconfig", // c\n "a": [1, 2,], /* x, */ "s": "//not,}",}'
    assert json.loads(strip_jsonc(raw)) == {"$schema": "https://json.schemastore.org/tsconfig", "a": [1, 2], "s": "//not,}"}
    _write(
        tmp_path,
        {
            "base.json": '{"compilerOptions": {"baseUrl": ".", "strict": true}}',
            "pkg/tsconfig.json": '{\n  "$schema": "https://x/y",\n  "extends": "../base.json",\n  "compilerOptions": {"strict": false},\n}',
        },
    )
    config = read_tsconfig(tmp_path, tmp_path / "pkg/tsconfig.json")
    assert config is not None and config["compilerOptions"] == {"baseUrl": str(tmp_path), "strict": False}


# -- F7: JSX tags and hooks bind in the file's scope, never to the first definition of the name ----------------------

_TWO_APPS = {
    "package.json": '{"name": "shop-examples", "private": true}\n',
    "examples/cart/src/index.tsx": """
        export function Post() {
          return <li />;
        }
        export function App() {
          return <ul><Post /></ul>;
        }
    """,
    "examples/orders/src/posts.tsx": """
        export function Post() {
          return <p />;
        }
        export function useOrders() {
          return 1;
        }
    """,
    "examples/orders/src/page.tsx": """
        import { Post, useOrders } from "./posts";
        export function Page() {
          useOrders();
          return <Post />;
        }
    """,
    "examples/checkout/src/hooks.ts": """
        export function useOrders() {
          return 2;
        }
    """,
}


def test_jsx_and_hooks_bind_in_file_scope_not_to_the_first_name_match(tmp_path: Path) -> None:
    """On TanStack query, main linked 82 of 262 resolved RENDERS edges (and 165 of 290 USES_HOOK) to a component or
    hook of the same name in another app: the import resolver's name pick took the first definition. The binding
    table must win: a local declaration, else the import, else no edge."""
    be = tmp_path / "be"
    be.mkdir()
    (be / "keep.py").write_text("x = 1\n")
    _git_repo(be)
    fe = tmp_path / "examples"
    _write(fe, _TWO_APPS)
    _git_repo(fe)
    db = tmp_path / "out" / "graph.db"
    _build(be, fe, db)
    g = load_graph(db.parent)
    picks = set()
    for e in g.iter_edges():
        if e.type in (EdgeType.RENDERS, EdgeType.USES_HOOK, EdgeType.CALLS):
            s, t = g.get_node(e.source_id), g.get_node(e.target_id)
            if s is not None and t is not None:
                picks.add((s.file_path.removeprefix("frontend/"), s.name, t.file_path.removeprefix("frontend/"), t.name))
    assert ("examples/cart/src/index.tsx", "App", "examples/cart/src/index.tsx", "Post") in picks  # the local Post
    assert ("examples/orders/src/page.tsx", "Page", "examples/orders/src/posts.tsx", "Post") in picks  # the imported one
    assert ("examples/orders/src/page.tsx", "Page", "examples/orders/src/posts.tsx", "useOrders") in picks
    wrong = {p for p in picks if p[3] in ("Post", "useOrders") and p[0].split("/")[1] != p[2].split("/")[1]}
    assert not wrong, wrong  # nothing crosses into an app the file does not import


# -- TS test files are walked, marked is_test, and their calls count -------------------------------------------------

_TESTED = {
    "package.json": '{"name": "cart-lib", "private": true}\n',
    "src/cart.ts": """
        export function total(items: number[]) {
          return items.reduce((a, b) => a + b, 0);
        }
        export function onlyTested() {
          return 1;
        }
        export function unused() {
          return 2;
        }
    """,
    "src/app.ts": """
        import { total } from "./cart";
        export function checkout() {
          return total([1]);
        }
    """,
    "src/__tests__/cart.test.ts": """
        import { total, onlyTested } from "../cart";
        function sumOf(xs: number[]) {
          return total(xs);
        }
        describe("cart", () => {
          it("sums", () => {
            expect(sumOf([1, 2])).toBe(3);
            onlyTested();
          });
        });
    """,
    "src/__mocks__/cart.ts": "export function total() { return 0; }\n",
}


def test_test_files_are_walked_marked_and_their_calls_count(tmp_path: Path) -> None:
    """The walker used to drop .test/.spec files and __tests__ folders, so "which tests exercise X" had no answer and
    code only tests call looked dead. On TanStack query-core + react-query, 38 % of src functions are called from
    tests and 12.9 % only from tests. Tests are walked now and marked is_test (File and symbols). Their calls are
    traced like any other, from a named function or, inside describe/it callbacks, from the File. A mock is a test file,
    and an import of the real file links to the real one."""
    be = tmp_path / "be"
    be.mkdir()
    (be / "keep.py").write_text("x = 1\n")
    _git_repo(be)
    fe = tmp_path / "cart-lib"
    _write(fe, _TESTED)
    _git_repo(fe)
    db = tmp_path / "out" / "graph.db"
    _build(be, fe, db)
    g = load_graph(db.parent)
    test_file = g.get_node("frontend/src/__tests__/cart.test.ts:cart.test.ts:File")
    assert test_file is not None and test_file.is_test is True
    assert _node(g, "frontend/src/__tests__/cart.test.ts:sumOf:Function").is_test is True
    assert not _node(g, "frontend/src/cart.ts:cart.ts:File").is_test
    assert not _node(g, "frontend/src/cart.ts:total:Function").is_test
    mocked = [n for n in g.iter_nodes() if "__mocks__/cart.ts" in n.file_path]
    assert mocked and all(n.is_test and (n.metadata or {}).get("dead_status") != "dead" for n in mocked)
    assert not [
        e for e in g.iter_edges() if e.type != EdgeType.DEFINES and e.target_id in {n.id for n in mocked if n.kind == NodeKind.FUNCTION}
    ]

    calls = {(e.source_id, e.target_id) for e in g.iter_edges() if e.type == EdgeType.CALLS}
    assert ("frontend/src/__tests__/cart.test.ts:sumOf:Function", "frontend/src/cart.ts:total:Function") in calls
    assert (test_file.id, "frontend/src/cart.ts:onlyTested:Function") in calls  # from inside it(() => ...)
    assert ("frontend/src/app.ts:checkout:Function", "frontend/src/cart.ts:total:Function") in calls

    status = {n.name: (n.metadata or {}).get("dead_status") for n in g.iter_nodes() if n.file_path == "frontend/src/cart.ts"}
    assert status["onlyTested"] != "dead"  # only a test calls it: alive, and impact lists the test
    assert status["unused"] == "dead"


def test_an_import_alone_is_no_call(tmp_path: Path) -> None:
    files = {
        "lib.ts": "export function used() { return 1 }\nexport function idle() { return 2 }\nexport function top() { return 3 }\n",
        "app.ts": 'import { idle, top, used } from "./lib"\ntop()\nexport function run() { return used() }\nexport const handlers = [idle]\n',
    }
    g = build_graph(tmp_path, files)
    into = {(e.source_id, e.target_id) for e in g.iter_edges() if e.type == EdgeType.CALLS}
    assert into == {("app.ts:app.ts:File", "lib.ts:top:Function"), ("app.ts:run:Function", "lib.ts:used:Function")}
    assert _metadata(_node(g, "lib.ts:idle:Function"))["dead_status"] == "alive"  # imported, so used


def test_a_class_field_that_holds_a_function_is_a_method(tmp_path: Path) -> None:
    files = {
        "app.ts": """export class Reply {
  text() { return "" }
}
export class App {
  count = 1
  static make = function () { return new App() }
  #load = async (n: number) => helper(n)
  request = (path: string): Reply => {
    this.#load(1)
    return new Reply()
  }
}
function helper(n: number) { return n }
""",
        "use.ts": 'import { App } from "./app"\nexport function run() {\n  const app = new App()\n  App.make()\n  return app.request("/").text()\n}\n',
    }
    g = build_graph(tmp_path, files)
    calls = {(e.source_id.split(":")[1], e.target_id.split(":")[1]) for e in g.iter_edges() if e.type == EdgeType.CALLS}
    assert {
        ("run", "App.request"),
        ("run", "App.make"),
        ("run", "Reply.text"),
        ("App.request", "App.#load"),
        ("App.#load", "helper"),
    } <= calls
    load = _node(g, "app.ts:App.#load:Method")
    assert (load.is_async, load.parameters) == (True, "(n: number)")
    assert _metadata(_node(g, "app.ts:App.make:Method"))["is_static"] is True
    assert g.get_node("app.ts:App.count:Method") is None


def test_comments_after_the_word_import_take_no_longer(tmp_path: Path) -> None:
    files = {
        "a.ts": f"import {'/* why */ ' * 40}{{ b }} from './b'\nexport function one() {{ return b() }}\n",
        "b.ts": "export function b() { return 1 }\n",
    }
    assert _calls(tmp_path, files, "b.ts") == {"one": {"b"}}


def test_re_exports_and_dynamic_imports_link_their_files(tmp_path: Path) -> None:
    files = {
        "lib.ts": "export function a() { return 1 }\nexport function b() { return 2 }\nexport interface T { x: 1 }\n",
        "stars.ts": "export const S = 1\n",
        "both.ts": "export function used() { return 1 }\n",
        "lazy.ts": "export function late() { return 1 }\n",
        "page.ts": "export const Page = 1\n",
        "index.ts": 'import { used } from "./both"\nexport { a, b as c, type T } from "./lib"\nexport * from "./stars"\nexport { used } from "./both"\nused()\n',
        "app.ts": 'const lazy = (load: unknown) => load\nlazy(() => import("./page"))\n'
        'export async function run(name: string) {\n  const { late } = await import("./lazy")\n  await import(`./${name}`)\n  return late()\n}\n',
    }
    g = build_graph(tmp_path, files)
    links = {(e.source_id.split(":")[0], e.target_id.split(":", 1)[1], str(e.type)): e.metadata for e in g.iter_edges()}
    for target in ("lib.ts:File", "a:Function", "b:Function", "stars.ts:File", "both.ts:File"):
        assert links["index.ts", target, "IMPORTS"]["reexport"] is True
    assert "deferred" not in links["index.ts", "lib.ts:File", "IMPORTS"]
    assert links["index.ts", "T:Interface", "USES_TYPE"]["reexport"] is True
    for target in ("page.ts:File", "lazy.ts:File", "late:Function"):
        assert links["app.ts", target, "IMPORTS"]["deferred"] is True


def test_a_name_reused_in_a_block_keeps_to_that_block(tmp_path: Path) -> None:
    files = {
        "lib.ts": "export class A { go() {} }\nexport class B { go() {} }\nexport function load() {}\n",
        "use.ts": """import { A, B, load } from "./lib"
export function inside() { const x = new A(); { const x = new B(); x.go() } }
export function after() { const x = new A(); { const x = new B(); String(x) } x.go() }
export function branch(f: boolean) { const x = new A(); if (f) { const x = new B(); String(x) } x.go() }
export function loop(xs: B[]) { const x = new A(); for (const x of xs) { String(x) } x.go() }
export function counted() { const x = new A(); for (let x = new B(); ; ) { String(x) } x.go() }
export function cases(k: number) { const x = new A(); switch (k) { case 1: const x = new B(); String(x) } x.go() }
export function handler() { const x = new A(); try { load() } catch (x) { x.go() } }
export function hoisted() { { var x = new B() } x.go() }
export function local() { { const load = () => 1; load() } }
export function imported() { { const load = () => 1; String(load) } load() }
""",
    }
    g = build_graph(tmp_path, files)
    calls: dict[str, set[str]] = {}
    for e in g.iter_edges():
        if e.type == EdgeType.CALLS and e.metadata["call_kind"] == "call":
            calls.setdefault(e.source_id.split(":")[1], set()).add(e.target_id.split(":")[1])
    assert calls == {
        "inside": {"B.go"},
        "after": {"A.go"},
        "branch": {"A.go"},
        "loop": {"A.go"},
        "counted": {"A.go"},
        "cases": {"A.go"},
        "handler": {"load"},
        "hoisted": {"B.go"},
        "local": {"local.load"},
        "imported": {"load"},
    }


def test_a_class_field_with_a_function_type_is_a_method(tmp_path: Path) -> None:
    files = {
        "types.ts": """import type { App } from "./app"
export interface Route {
  (path: string): App
  <T>(path: string, handler: T): App
}
export type Handler = (() => App) | undefined
export interface Options { strict: boolean }
""",
        "app.ts": """import type { Handler, Options, Route } from "./types"
export function match(): App { return new App() }
export class App {
  get!: Route
  missing?: Handler
  find: typeof match = match
  options!: Options
  router!: Map<string, string>
}
""",
        "use.ts": """import { App } from "./app"
export function chained() { return new App().get("/").get("/x").missing() }
export function typed(app: App) { app.find().get("/") }
""",
    }
    g = build_graph(tmp_path, files)
    calls = {(e.source_id.split(":")[1], e.target_id.split(":")[1]) for e in g.iter_edges() if e.type == EdgeType.CALLS}
    assert {("chained", "App.get"), ("chained", "App.missing"), ("typed", "App.find"), ("typed", "App.get")} <= calls
    methods = {n.name for n in g.iter_nodes() if n.kind == NodeKind.METHOD}
    assert methods == {"get", "missing", "find"}  # a field that holds data is no method
    assert _metadata(_node(g, "app.ts:App.get:Method"))["dead_status"] == "alive"
    assert {(e.source_id, e.target_id) for e in g.get_edges(EdgeType.REFERENCES)} >= {
        ("app.ts:App.find:Method", "app.ts:match:Function")
    }


def test_a_call_through_an_interface_links_the_member_it_declares(tmp_path: Path) -> None:
    files = {
        "store.ts": """export interface Store {
  size: number
  load(id: string): Row
  save: (row: Row) => void
}
export type Row = { touch(): void }
export class Disk implements Store {
  size = 0
  load(id: string): Row { return { touch() {} } }
  save = (row: Row) => {}
}
""",
        "use.ts": 'import type { Store } from "./store"\nexport function run(s: Store) {\n  s.save(s.load("1"))\n  s.load("2").touch()\n}\n',
    }
    g = build_graph(tmp_path, files)
    calls = {e.target_id for e in g.iter_edges() if e.type == EdgeType.CALLS and e.source_id == "use.ts:run:Function"}
    assert calls == {"store.ts:Store.load:Method", "store.ts:Store.save:Method", "store.ts:Row.touch:Method"}
    assert g.get_node("store.ts:Store.size:Method") is None
    assert _metadata(_node(g, "store.ts:Store.load:Method"))["dead_status"] == "alive"
    owners = {e.source_id for e in g.iter_edges() if e.type == EdgeType.DEFINES and e.target_id == "store.ts:Store.save:Method"}
    assert owners == {"store.ts:Store:Interface"}


def test_destructuring_in_an_abstract_signature_belongs_to_the_method(tmp_path: Path) -> None:
    graph = build_graph(
        tmp_path,
        {"shop.ts": "export interface Shop { name: string }\n"
                    "export abstract class Store { abstract label({ name }: Shop): string }\n"},
    )
    assert {(e.source_id, e.target_id) for e in graph.get_edges(EdgeType.READS)} == {
        ("shop.ts:Store.label:Method", "shop.ts:Shop.name:Field"),
    }


def test_functions_and_classes_inside_functions_are_symbols(tmp_path: Path) -> None:
    files = {
        "lib.ts": "export function save() {}\nexport class Base { stop() {} }\n",
        "make.ts": """import { Base, save } from "./lib"
export function make() {
  start()
  const flush = async (n: number): Promise<Base> => { save(); return new Base() }
  function start() { flush(1).then((b) => b) }
  class Timer extends Base {
    tick() { const step = () => save(); step() }
  }
  new Timer().tick()
  return { flush, run: start, stop() {} }
}
export async function use() { const m = make(); (await m.flush(1)).stop(); m.run(); m.stop() }
""",
        "a.test.ts": """import { save } from "./lib"
describe("save", () => {
  const helper = () => save()
  it("one", () => { helper() })
  it("two", () => {
    const helper = () => 1
    helper()
  })
})
""",
    }
    g = build_graph(tmp_path, files)
    calls = {(e.source_id.split(":")[1], e.target_id.split(":")[1]) for e in g.iter_edges() if e.type == EdgeType.CALLS}
    assert calls >= {
        ("make", "make.start"),
        ("make.start", "make.flush"),
        ("make.flush", "save"),
        ("make.flush", "Base"),
        ("make", "make.Timer"),
        ("make", "make.Timer.tick"),
        ("make.Timer.tick", "make.Timer.tick.step"),
        ("make.Timer.tick.step", "save"),
        ("use", "make.flush"),
        ("use", "make.start"),
        ("use", "make"),
        ("a.test.ts", "helper#1"),
        ("a.test.ts", "helper#2"),
        ("helper#1", "save"),
    }
    assert ("make", "save") not in calls and ("a.test.ts", "save") not in calls
    flush = _node(g, "make.ts:make.flush:Function")
    assert (flush.name, flush.is_async, flush.parameters) == ("flush", True, "(n: number)")
    assert _metadata(flush)["nested_in"] == "make.ts:make:Function"
    assert _metadata(_node(g, "a.test.ts:helper#1:Function"))["nested_in"] == "a.test.ts:a.test.ts:File"


def test_a_callback_parameter_has_the_type_its_place_declares(tmp_path: Path) -> None:
    files = {
        "types.ts": """export class Ctx { json() {} }
export class Row { save() {} }
export type Next = () => Promise<void>
export type Handler<E = any> = (c: Ctx, next: Next) => void
export type Middleware = (c: Ctx, next: Next) => Promise<void>
export type H = Handler | Middleware
export interface Route {
  (path: string, handler: H): App
  <M extends H>(handler: M): App
  (...handlers: [H, H & Handler]): App
}
export interface Options { onError?: (c: Ctx) => void; label(c: Ctx): string }
export class App {
  get!: Route
  each(run: (row: Row) => void): void
  each(run: (row: Ctx) => void, all: boolean): void
  each(run: any): void {}
}
export function on(run: (c: Ctx) => void): void
export function on(run: (r: Row) => void): void
export function on(run: any): void {}
export function setup(options: Options) {}
""",
        "use.ts": """import { App, Ctx, Handler, on, setup } from "./types"
import type { Middleware } from "./types"
const app = new App()
export const path = () => { app.get("/", (c) => c.json()) }
export const only = () => { app.get((c) => { c.json() }) }
export const pair = () => { app.get(async (a, next) => next(), (b) => b.json()) }
export const typed: Handler = (c) => c.json()
export const returned = (): Middleware => async (c, next) => { c.json() }
export const option = () => { setup({ onError: (c) => c.json(), label(c) { c.json(); return "" } }) }
export const arity = () => { app.each((row) => row.save()) }
export const disagree = () => { on((x) => x.json()) }
export const own = () => { app.get("/", (c: any) => c.json()) }
""",
    }
    g = build_graph(tmp_path, files)
    calls: dict[str, set[str]] = {}
    for e in g.iter_edges():
        if e.type == EdgeType.CALLS and e.target_id.split(":")[1] in ("Ctx.json", "Row.save"):
            calls.setdefault(e.source_id.split(":")[1], set()).add(e.target_id.split(":")[1])
    json = {"Ctx.json"}
    # `disagree`: the first overload that takes the function gives its parameter the type, as in TypeScript itself
    assert {
        e.confidence for e in g.iter_edges() if e.type == EdgeType.CALLS and ":disagree:" in e.source_id and ":Ctx." in e.target_id
    } == {0.8}
    del calls["disagree"]
    assert calls == {"path.app.get#1": json, "only": json, "pair": json, "typed": json, "returned": json, "option": json, "arity": {"Row.save"}}


def test_a_function_in_a_table_or_a_list_has_the_type_that_is_declared_for_all_of_them(tmp_path: Path) -> None:
    files = {
        "types.ts": """export class Files { undo() {} redo() {} }
export class Log { undo() {} }
export interface Run { files: Files; log: Log }
export type Action = (r: Run) => void
export type Named = "first" | "second"
export interface Open { [key: string]: Action; }
export interface Mixed { [key: string]: Action; special: (l: Log) => void }
export interface Under extends Open {}
""",
        "use.ts": """import type { Action, Log, Mixed, Named, Open, Run, Under } from "./types"
export class App { private table: Record<string, (r: Run) => Promise<void>> = { undo: async (r) => { r.files.undo() } } }
export const alias: Record<string, Action> = { one: (r) => r.files.undo() }
export const index: { [key: string]: (r: Run) => void } = { one: (r) => r.files.undo() }
export const mapped: { [K in Named]: (r: Run) => void } = { first: (r) => r.files.undo(), second(r) { r.files.redo() } }
export const maybe: Partial<Record<Named, Action>> = { first: (r) => r.files.undo() }
export const open: Open = { one: (r) => r.files.undo() }
export const under: Under = { one: (r) => r.files.undo() }
export const mixed: Mixed = { one: (r) => r.files.undo(), special: (r) => r.undo() }
export const deep: Record<string, Record<string, Action>> = { a: { b: (r) => r.files.undo() } }
export const list: Action[] = [(r) => r.files.undo()]
export const longer: ReadonlyArray<(r: Run) => void> = [(r) => r.files.undo(), (r) => r.files.redo()]
export const both: [(r: Run) => void, (l: Log) => void] = [(r) => r.files.undo(), (l) => l.undo()]
export function given(all: Record<string, Action>) {}
export function gives() { given({ one: (r) => r.files.undo() }) }
export const unknown: Record<string, any> = { one: (r) => r.files.undo() }
export function read(logs: { [key: string]: Log }, name: string) { logs[name].undo() }
export function named(logs: { [key: string]: Log }) { logs.first.undo() }
""",
    }
    calls: dict[str, set[str]] = {}
    for user, used in _calls(tmp_path, files, "types.ts").items():
        calls.setdefault(user.split(".")[0], set()).update(used - {"Log", "Files"})
    undo, redo, log = "Files.undo", "Files.redo", "Log.undo"
    assert {k: v for k, v in calls.items() if v} == {
        **{k: {undo} for k in ("App", "alias", "index", "maybe", "open", "under", "deep", "list", "gives")},
        "mapped": {undo, redo}, "longer": {undo, redo}, "mixed": {undo, log}, "both": {undo, log}, "read": {log}, "named": {log},
    }


def test_a_function_that_is_assigned_has_the_type_that_is_declared_for_its_place(tmp_path: Path) -> None:
    files = {
        "types.ts": "export class Files { undo() {} }\nexport interface Params { items: string[]; album?: string }\n",
        "use.ts": """import { Files, Params } from "./types"
type Handler = (p: Params & { files: Files }) => Promise<void>
interface Shared { run: Handler; table: Record<string, Handler> }
export class App {
  private table: Record<string, Handler>
  private one: Handler
  constructor() { this.table = { undo: async (p) => p.files.undo() } }
  later() { this.one = async (p) => { p.files.undo() } }
  empty() { this.one ??= async (p) => { p.files.undo() } }
  entry(name: string) { this.table[name] = async (p) => p.files.undo(); }
  named() { this.table.redo = async (p) => p.files.undo() }
}
export function member(shared: Shared) { shared.run = async (p) => p.files.undo() }
export function inside(shared: Shared) { shared.table = { a: async (p) => p.files.undo() } }
let handler: Handler
export function ofFile() { handler = async (p) => p.files.undo() }
export function local() { let run: Handler; run = async (p) => p.files.undo(); return run }
export function given(run: Handler) { run = async (p) => p.files.undo(); return run }
export function other() { let run; run = async (p) => p.files.undo(); return run }
""",
    }
    users = {user.split("#")[0] for user, used in _calls(tmp_path, files, "types.ts").items() if "Files.undo" in used}
    ways = ("later", "empty", "entry", "named")
    assert {user.removesuffix(".run").removesuffix(".handler") for user in users} == {
        # Calls in installed bodies belong to those bodies, including in a constructor or a local function.
        "App.constructor.this.table.undo", "inside.shared.table.a",
        *(f"App.{way}" for way in ways), "member", "handler", "local", "given",
    }  # fmt: skip


def _calls(tmp_path: Path, files: dict[str, str], of: str, sure: bool = True) -> dict[str, set[str]]:
    """Caller -> what it calls in file *of*, as ``Class.method`` or ``function``: the links the tracer is sure of, or the
    others."""
    out: dict[str, set[str]] = {}
    for e in build_graph(tmp_path, files).iter_edges():
        if e.type == EdgeType.CALLS and (e.confidence >= 0.7) == sure and e.target_id.startswith(of + ":"):
            out.setdefault(e.source_id.split(":")[1], set()).add(e.target_id.split(":")[1])
    return out


_TWO = """export class A { go() { return "A" } }
export class B { go() { return "B" } }
"""


def test_the_arguments_choose_the_overload_where_no_type_checker_is_needed(tmp_path: Path) -> None:
    """How many arguments there are, and a function where none is taken, rule an overload out. Which value a literal
    is does not: every overload that is left is a possible link."""
    files = {
        "two.ts": _TWO,
        "make.ts": """import { A, B } from "./two"
export function make(k: 10, run: (b: B) => string): B
export function make(k: number, run: (a: A) => string): A
export function make(k: any, run: any): any { return run(k) }
export async function open(): Promise<Factory> { return {} as Factory }
export interface Factory { get(k: "a"): A; get(k: "b"): B; get(run: () => void): B; get(k: string, twice: boolean): A }
export class Kid extends A {}
export function same(k: "a"): A
export function same(k: "b"): Kid
export function same(k: any): any { return k }
""",
        "use.ts": """import { Factory, make, open, same } from "./make"
export function hex() { return make(0xa, (x) => x.go()) }
export function result() { return make(1_0, () => "").go() }
export function literal(f: Factory) { return f.get("\\x62").go() }
export function byKind(f: Factory) { return f.get(() => {}).go() }
export function byCount(f: Factory) { return f.get("a", true).go() }
export function inherited() { return same("b").go() }
export async function later() { return (await open()).get("a").go() }
""",
    }
    both = {"A.go", "B.go"}
    assert _calls(tmp_path / "sure", files, "two.ts") == {"byKind": {"B.go"}, "byCount": {"A.go"}, "inherited": {"A.go"}}
    assert _calls(tmp_path / "other", files, "two.ts", sure=False) == {"hex": both, "result": both, "literal": both, "later": both}


def test_a_type_declared_in_a_function_is_not_the_built_in(tmp_path: Path) -> None:
    files = {
        "two.ts": """export class A { go() { return "A" } }
export class B extends A { go() { return "B" } }
""",
        "use.ts": """import { A, B } from "./two"
export function array() { type Array<T> = B[]; const xs: Array<A> = [new B()]; return xs[0].go() }
export function set() { type Set<T> = B[]; const xs: Set<A> = [new B()]; for (const x of xs) return x.go() }
export function map() { type Map<K, V> = { get(k: K): B }; const m: Map<string, A> = { get: () => new B() }; return m.get("k").go() }
export async function promise() { type Promise<T> = B; const x: Promise<A> = new B(); return (await x).go() }
export function cases(k: number, xs: Array<A>) { switch (k) { case 1: type Array<T> = B[]; default: let ys: Array<A>; return ys[0].go() } }
export function builtIn() { const xs: Array<A> = []; return xs[0].go() }
""",
    }
    assert {c: t for c, t in _calls(tmp_path, files, "two.ts").items() if "A.go" in t} == {"builtIn": {"A.go"}}


def test_a_missing_commonjs_member_is_asked_once_per_receiver(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    asked: Counter[tuple[bytes, str]] = Counter()
    scoped: Counter[bytes] = Counter()
    export, scope = _Walker.required_export, TsCallTracer.scope_of

    def lookup(self: _Walker, obj: Node | None, ot: tuple | None, prop: str) -> tuple | None:
        if obj is not None:
            asked[obj.text or b"", prop] += 1
        return export(self, obj, ot, prop)

    def enclosing(self: TsCallTracer, module: Module, name: Node) -> Node | None:
        if name.parent is not None and name.parent.type in ("call_expression", "member_expression"):
            scoped[name.text or b""] += 1
        return scope(self, module, name)

    monkeypatch.setattr(_Walker, "required_export", lookup)
    monkeypatch.setattr(TsCallTracer, "scope_of", enclosing)
    graph = build_graph(tmp_path, {
        "lib.js": "function run() {}\nmodule.exports = { run };",
        "use.js": """const lib = require('./lib')
const local = () => 1
const alias = lib
const go = alias['run']
const { run } = lib
function use(input) { input.skip(); local(); alias.run() }
function chain() { go() }
function named() { run() }
function shadow(require) { require('./lib').run() }
function hidden(alias) { alias.run() }
function forward(x, y) { x.f.call(null); y.g.apply(null, []) }
""",
    })
    links = {
        e.source_id: (e.confidence, e.metadata["call_line"], e.metadata["resolution_tier"])
        for e in graph.iter_edges()
        if e.type == EdgeType.CALLS and e.target_id == "lib.js:run:Function"
    }
    assert links == {
        "use.js:use:Function": (1.0, 6, "import_resolved"),
        "use.js:chain:Function": (1.0, 7, "import_resolved"),
        "use.js:named:Function": (0.8, 8, "receiver_method"),
    }
    assert asked[b"input", "skip"] == 1
    # When f or g cannot be called, the receiver may have its own method called call or apply.
    assert asked[b"x.f", "call"] == asked[b"y.g", "apply"] == 1
    assert scoped[b"input"] == scoped[b"local"] == 0, scoped


def test_what_a_name_of_a_module_is_is_worked_out_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each use of a name asks."""
    asked: Counter[tuple[str, str]] = Counter()
    bound_by = TsCallTracer._bound_by

    def counted(self: TsCallTracer, m: Module, name: str) -> tuple | None:
        if m.path == "use.ts":
            asked[m.path, name] += 1
        return bound_by(self, m, name)

    monkeypatch.setattr(TsCallTracer, "_bound_by", counted)
    uses = "\n".join(f"export function f{n}(b: Box) {{ const x = new Box(); x.go(); b.go(); load().go() }}" for n in range(20))
    found = _calls(
        tmp_path,
        {
            "box.ts": "export class Box { go() {} }\nexport function load() { return new Box() }\n",
            "all.ts": "export * from './box'\n",
            "use.ts": f"import {{ Box, load }} from './all'\n{uses}\n",
        },
        "box.ts",
    )
    assert found["f7"] == {"Box", "Box.go", "load"}
    assert asked and max(asked.values()) == 1, asked.most_common(3)


@pytest.mark.parametrize(("search", "none"), [(var_names, set()), (replaces_require, False)])
def test_a_file_without_the_word_is_not_searched_for_it(search: Callable[[Node], object], none: object) -> None:
    class Unread:
        text = b"let total = 1"

        @property
        def named_children(self) -> list[Node]:
            raise AssertionError("searched")

        children = named_children

    assert search(cast("Node", Unread())) == none


def test_a_loop_with_a_variable_of_the_same_name_assigns_nothing_to_that_of_the_file(tmp_path: Path) -> None:
    files = {
        "one.ts": "export function real() {}\nexport const go = real\nexport function all(xs: number[]) { for (const go of xs) { String(go) } }\n",
        "use.ts": "import { go } from './one'\nexport function f() { go() }\n",
    }
    assert _calls(tmp_path / "a", files, "one.ts")["f"] == {"real"}
    files["one.ts"] = files["one.ts"].replace("const go = real", "let go = real").replace("for (const go of", "for (go of")
    # The import still names the mutable binding. The loop supplies no additional callable body.
    assert _calls(tmp_path / "b", files, "one.ts")["f"] == {"go"}


@pytest.mark.parametrize(
    ("again", "sure"),
    [
        ("x = new B()", False),
        ("x ??= new B()", False),
        ("[x] = [new B()]", False),
        ("({ y: x } = { y: new B() })", False),
        ("for (x of [new B()]) {}", False),
        ("(() => { x = new B() })()", False),
        ("for (const x of [new B()]) {}", True),
        ("{ let x = new B(); x.go() }", True),
        ("const o = { x: new B() }", True),
    ],
)
def test_a_variable_keeps_its_first_type_only_while_nothing_else_is_assigned(tmp_path: Path, again: str, sure: bool) -> None:
    text = f"{_TWO}export function f() {{ let x: A | B = new A(); {again}; return () => x.go() }}\n"
    certain = _calls(tmp_path, {"one.ts": text}, "one.ts").get("f", set())
    assert ("A.go" in certain) == sure, certain


def test_a_file_with_its_own_require_loads_nothing_through_it(tmp_path: Path) -> None:
    own = {
        "declared.ts": "function require(name: string) { return { read: () => name } }",
        "value.ts": "const require = (name: string) => ({ read: () => name })",
        "imported.ts": 'import { load as require } from "./own"',
        "unpacked.ts": 'const { require } = { require: (name: string) => ({ read: () => "local" }) }',
        "renamed.ts": "const { load: [require] } = own",
        "defaulted.ts": "const { require = own } = options",
        "rest.ts": "const [, ...require] = own",
    }
    made = {
        "node.mjs": 'import { createRequire } from "node:module"\nconst require = createRequire(import.meta.url)',
        "whole.mjs": 'import module from "node:module"\nconst require = module.createRequire(import.meta.url)',
        "late.mjs": 'const { createRequire: make } = await import("node:module")\nconst require = make(import.meta.url)',
    }
    use = '\nconst { read } = require("./lib")\nexport function run() { return read() }\n'
    files = {
        "lib.ts": "export function read() { return 1 }\n",
        **{name: text + use for name, text in own.items()},
        **{name: text + use for name, text in made.items()},
        "plain.js": use,
    }
    g = build_graph(tmp_path, files)
    into = {
        (e.type, e.source_id.split(":")[0]) for e in g.iter_edges() if e.target_id == "lib.ts:read:Function" and e.type != EdgeType.DEFINES
    }
    assert into == {(t, f) for t in (EdgeType.CALLS, EdgeType.IMPORTS) for f in (*made, "plain.js")}


def test_a_variable_that_can_hold_two_classes_links_to_neither(tmp_path: Path) -> None:
    files = {
        "two.ts": _TWO,
        "use.ts": """import { A, B } from "./two"
export function loop() { let x: A | B = new A(); for (x of [new B()]) {} return x.go() }
export function plain() { let x: A | B = new A(); x = new B(); return x.go() }
export function list() { let x: A | B = new A(); [x] = [new B()]; return x.go() }
export function object() { let x: A | B = new A(); ({ x } = { x: new B() }); return x.go() }
export function callback() { let x: A | B = new A(); const set = () => { x = new B() }; set(); return x.go() }
export function either(f: boolean) { const x = f ? new A() : new B(); return x.go() }
export function same(f: boolean) { const x = f ? new B() : new B(); return x.go() }
export function maybe(f: boolean) { const x = f ? new B() : null; return x?.go() }
export function once() { let x: A | B = new B(); return x.go() }
export function shadowed() { let x: A | B = new B(); for (const x of [1]) {} return x.go() }
let top: A | B = new A()
export function swap() { top = new B() }
export function useTop() { return top.go() }
""",
    }
    calls = _calls(tmp_path, files, "two.ts")
    assert {k: v & {"A.go", "B.go"} for k, v in calls.items() if v & {"A.go", "B.go"}} == {
        k: {"B.go"} for k in ("same", "maybe", "once", "shadowed", "plain", "list", "object")
    }


_SET_AGAIN = """class Shop { save() { return "Shop" } }
class Order { save() { return "Order" } next() { return this } }
function plain() { let x = new Shop(); x = new Order(); return x.save() }
function before() { let x = new Shop(); const was = x.save(); x = new Order(); return was }
function empty() { let x; x = new Order(); return x.save() }
function none() { let x = null; x = new Order(); return x.save() }
function given(x) { x = new Order(); return x.save() }
function both(f) { let x = new Shop(); if (f) { x = new Order() } else { x = new Order() } return x.save() }
function other() { let x = new Shop(); { let x = new Order(); x.next() } return x.save() }
function gone(f) { let x = new Shop(); if (f) { x = new Order(); return x.next() } return x.save() }
function late() { let x; const go = () => { x = new Order() }; go(); return x.save() }
function apart(o) { let x = new Shop(); ({ x } = { x: new Order() }); return x.save() }
function swapped() { let x = new Shop(), y = new Order(); [x, y] = [y, x]; return x.save() }
function round(n) { let x = new Order(), y; while (n--) { y = x; x = y } return x.save() }
function unless() { let x; x ??= new Order(); return x.save() }
function some(f) { let x = new Shop(); if (f) x = new Order(); return x.save() }
function loop(n) { let x = new Shop(); for (let i = 0; i < n; i++) x = new Order(); return x.save() }
function again(n) { let x = new Shop(); while (n--) { x.save(); x = new Order() } }
function and(f) { let x = new Shop(); f && (x = new Order()); return x.save() }
function caught(f) { let x = new Shop(); try { f(); x = new Order(); f() } catch {} return x.save() }
function chosen(k) { let x = new Shop(); switch (k) { case 1: x = new Order(); break; case 2: k() } return x.save() }
function called(f) { let x = new Shop(); const go = () => { x = new Order() }; f(go); return x.save() }
let top = new Shop()
function swap() { top = new Order() }
function ofFile() { return top.save() }
let shared
function open() { shared = new Order() }
function use() { return shared.save() }
"""


@pytest.mark.parametrize("name", ["a.js", "a.ts"])
def test_a_variable_that_is_set_again_is_what_it_holds_where_it_is_read(tmp_path: Path, name: str) -> None:
    sure, possible = (
        {k: {u for u in v if u.endswith(".save")} for k, v in _calls(tmp_path / str(s), {name: _SET_AGAIN}, name, sure=s).items()}
        for s in (True, False)
    )
    order = {"plain", "empty", "none", "given", "both", "late", "apart", "swapped", "round", "unless", "use"}
    assert {k: v for k, v in sure.items() if v} == {
        **{k: {"Order.save"} for k in order},
        **{k: {"Shop.save"} for k in ("before", "other", "gone")},
    }
    several = ("some", "loop", "again", "and", "caught", "chosen", "called", "ofFile")
    assert possible == {k: {"Shop.save", "Order.save"} for k in several}


def test_an_object_that_takes_the_place_of_a_value_has_the_members_of_its_type(tmp_path: Path) -> None:
    """``form = { ...all, stop }`` shows stop itself, and what comes from the rest is as the type of the variable says."""
    code = """interface Form { send(): void; stop(): void }
function stop() {}
export function take(all: Form) { let form = {} as Form; form = { ...all, stop }; form.send(); form.stop() }
"""
    assert _calls(tmp_path, {"a.ts": code}, "a.ts") == {"take": {"Form.send", "stop"}}


_FIELDS = """class Shop { save() {} }
class Order { save() {} }
const store = new Shop()
class Swap { constructor() { this.store = new Shop() } turn() { this.store = new Order() } go() { this.store.save() } }
class Branch { constructor(f) { if (f) this.store = new Shop(); else this.store = new Order() } go() { this.store.save() } }
class Arrow { store = new Shop(); turn = () => { this.store = new Order() }; go() { this.store.save() } }
class Late { constructor() { this.store = null } open() { this.store = new Order() } go() { this.store.save() } }
class Init { open() { this.store = new Order() } go() { this.store.save() } }
class Maybe { open() { this.store ??= new Order() } go() { this.store.save() } }
class Named { constructor() { const store = new Order(); this.store = store } go() { this.store.save() } }
class Given { constructor(store) { this.store = store } go() { this.store.save() } }
class Same { store = new Shop(); reset() { this.store = new Shop() } go() { this.store.save() } }
class Other { store = new Shop(); run() { return { set() { this.store = new Order() } } } go() { this.store.save() } }
class Fixed { store = new Shop(); static turn() { this.store = new Order() } go() { this.store.save() } }
class Sub extends Same { turn() { this.store = new Order() } own() { this.store.save() } }
class Quoted { store = new Shop(); turn() { this["store"] = new Order() } go() { this.store.save() } }
class Single { store = new Shop(); turn() { this['store'] = new Order() } go() { this.store.save() } }
class Beside { store = new Shop(); turn() { this["other"] = new Order() } go() { this.store.save() } }
"""


@pytest.mark.parametrize("name", ["a.js", "a.ts"])
def test_a_field_holds_each_value_that_its_class_puts_there(tmp_path: Path, name: str) -> None:
    """Each expectation is what Node runs, for one order of the calls or another."""
    sure, possible = (
        {
            user.split(".")[0]: {u for u in used if u.endswith(".save")}
            for user, used in _calls(tmp_path / str(s), {name: _FIELDS}, name, sure=s).items()
            if user.endswith((".go", ".own"))
        }
        for s in (True, False)
    )
    assert {k: v for k, v in sure.items() if v} == {
        **{k: {"Order.save"} for k in ("Late", "Init", "Maybe", "Named")},
        **{k: {"Shop.save"} for k in ("Same", "Other", "Fixed", "Beside")},
    }
    assert possible == {k: {"Shop.save", "Order.save"} for k in ("Swap", "Branch", "Arrow", "Sub", "Quoted", "Single")}


def test_a_function_that_the_code_puts_in_place_of_another_may_run(tmp_path: Path) -> None:
    """``attach = other`` inside of ``attach`` itself, as Emscripten writes it: a call runs the first one or the other."""
    code = """const Module = (() => {
  function attach(h) { attach = (x) => x; return attach(h) }
  function clone(h) { return attach(h) }
  attach({})
  return { clone }
})()
export function load() { return Module }
"""
    links = {
        (e.source_id.split(":")[1].split("#")[0], e.confidence >= 0.7)
        for e in build_graph(tmp_path, {"a.js": code}).iter_edges()
        if e.type == EdgeType.CALLS and e.target_id.split(":")[1].startswith("attach")
    }
    assert ("clone", False) in links and ("clone", True) not in links


def test_a_value_that_nothing_is_known_of_can_be_another_class(tmp_path: Path) -> None:
    """TypeScript lets only what fits the first value take its place, unless it checks nothing of it; JavaScript lets anything."""
    code = """class Shop { save() {} next() { return unknown() } }
function some() { let x = new Shop(); x = x.next(); x.save() }
"""
    typed = code + """function any(o: any) { let x = new Shop(); x = o; x.save() }
function cast(o: any) { let x = new Shop(); x = o as any; x.save() }
function part(o: any) { let x = new Shop(); ({ x } = o); x.save() }
function lib(o: Lib) { let x: Lib = new Shop(); x = o; x.save() }
"""
    assert _calls(tmp_path / "js", {"a.js": code}, "a.js") == {"some": {"Shop", "Shop.next"}}
    assert _calls(tmp_path / "ts", {"a.ts": typed}, "a.ts") == {
        "some": {"Shop", "Shop.next", "Shop.save"},
        **{k: {"Shop"} for k in ("any", "cast", "part", "lib")},
    }
    assert _calls(tmp_path / "maybe", {"a.ts": typed}, "a.ts", sure=False) == {k: {"Shop.save"} for k in ("any", "cast", "part")}


def test_two_inner_functions_of_one_name_stay_two(tmp_path: Path) -> None:
    files = {
        "sides.ts": "export function left() {}\nexport function right() {}\n",
        "use.ts": """import { left, right } from "./sides"
export function choose(flag: boolean) {
  if (flag) {
    function run() { return left() }
    return run()
  } else {
    function run() { return right() }
    return run()
  }
}
""",
    }
    assert _calls(tmp_path, files, "sides.ts") == {"choose.run": {"left"}, "choose.run#2": {"right"}}


def test_factory_members_link_to_the_function_they_hold(tmp_path: Path) -> None:
    files = {
        "make.ts": """export function left() {}
export function right() {}
export function twice() { function work() {} return { start: work, run: work } }
export function outside() { return { run: left, own() {} } }
export function either(f: boolean) { if (f) return { run: left }; return { run: right } }
""",
        "use.ts": """import { either, outside, twice } from "./make"
export function start() { twice().start() }
export function run() { twice().run() }
export function outer() { outside().run() }
export function own() { outside().own() }
export function unsure() { either(true).run() }
""",
    }
    assert _calls(tmp_path, files, "make.ts") == {
        "start": {"twice", "twice.work"}, "run": {"twice", "twice.work"}, "outer": {"outside", "left"}, "own": {"outside", "outside.own"}, "unsure": {"either"},
    }  # fmt: skip


def test_undefined_can_be_a_name_of_the_code(tmp_path: Path) -> None:
    files = {
        "a.ts": """export class A { go() { return 1 } }
export function local(undefined: any, f: boolean) { const x = f ? undefined : new A(); return x.go() }
export function plain(f: boolean) { const x = f ? undefined : new A(); return x.go() }
""",
    }
    calls = _calls(tmp_path, files, "a.ts")
    assert {user for user, used in calls.items() if "A.go" in used} == {"plain"}


def test_a_var_in_a_block_is_a_name_of_the_whole_file(tmp_path: Path) -> None:
    body = """
export class A { go() { return 1 } }
export function use() { const x = true ? undefined : new A(); return x.go() }
export function all() { const xs = new Map<string, A>(); return xs.get("a").go() }
"""
    hidden = {
        "block": "if (true) { var undefined = {} as any; var Map = {} as any }",
        "loop": "for (var undefined of [1]) { for (var Map = 1; ; ) {} }",
        "elsewhere": "function other() { if (true) { var undefined = {} as any; var Map = 1 } }",
    }
    users = {}
    for name, start in hidden.items():
        calls = _calls(tmp_path / name, {"a.ts": start + body}, "a.ts")
        users[name] = {user for user, used in calls.items() if "A.go" in used}
    assert users == {"block": set(), "loop": set(), "elsewhere": {"use", "all"}}


def test_an_argument_of_type_void_can_be_left_out(tmp_path: Path) -> None:
    files = {
        "make.ts": """export class A { go() {} }
export class B { go() {} }
type Nothing = void
export function plain(x: void): A
export function plain(x?: string): B
export function plain(x: any): any { return x }
export function named(x: number | Nothing): A
export function named(x?: string): B
export function named(x: any): any { return x }
export function needed(x: number): A
export function needed(x?: string): B
export function needed(x: any): any { return x }
""",
        "use.ts": """import { named, needed, plain } from "./make"
export function one() { plain().go() }
export function two() { named().go() }
export function three() { needed().go() }
""",
    }
    calls = {user: {u for u in used if "." in u} for user, used in _calls(tmp_path, files, "make.ts").items()}
    assert calls == {"one": set(), "two": set(), "three": {"B.go"}}


def test_the_classes_of_a_file_are_looked_up_in_one_walk(tmp_path: Path, monkeypatch) -> None:
    walks: list[str] = []
    walk = TsCallTracer.class_nodes
    monkeypatch.setattr(TsCallTracer, "class_nodes", staticmethod(lambda m: walks.append(m.path) or walk(m)))
    inner = "".join(f"  class C{i} {{ constructor() {{ start() }} }}\n  function f{i}() {{ return new C{i}() }}\n" for i in range(20))
    calls = _calls(tmp_path, {"a.ts": f"function start() {{}}\nexport function all() {{\n{inner}}}\n"}, "a.ts")
    assert calls["all.C7"] == {"all.C7.constructor"}
    assert len(walks) == 1


_MAKE = """export function make() {
  function read() { return 3 }
  const held = () => 4
  return { set: () => 1, reset() { return 2 }, late: function () { return 5 }, read, held, get size() { return 6 } }
}
"""
_GIVEN_BACK = {("make", "make.read", False), ("make", "make.held", False)}  # what the function in `_MAKE` names in its object


def test_a_call_on_a_built_object_goes_to_the_function_it_holds(tmp_path: Path) -> None:
    names = ("set", "reset", "late", "read", "held", "size")
    uses = "".join(f"export function use_{n}() {{ return api.{n}() }}\n" for n in names)
    files = {"make.ts": _MAKE + "export const api = make()\n", "use.ts": 'import { api } from "./make"\n' + uses}
    held = {f"use_{n}": {f"make.{n}"} for n in names if n != "size"}  # what a getter gives is not known
    assert _calls(tmp_path / "sure", files, "make.ts") == {"make.ts": {"make"}, **held}
    assert _calls(tmp_path / "possible", files, "make.ts", sure=False) == {}


def test_members_of_one_name_do_not_stand_for_each_other(tmp_path: Path) -> None:
    files = {
        "make.ts": """export function pick(f: boolean) { const go = () => 1; return { go: () => 2 } }
export function either(f: boolean) { if (f) return { go: () => 1 }; return { go: () => 2 } }
export function deep() { return { inner: { go: () => 1 } } }
""",
        "use.ts": """import { deep, either, pick } from "./make"
export function one() { return pick(true).go() }
export function two() { return either(true).go() }
export function three() { return deep().inner.go() }
""",
    }
    graph = build_graph(tmp_path, files)
    calls = {
        (e.source_id.split(":")[1], e.target_id, e.confidence >= 0.8)
        for e in graph.iter_edges()
        if e.type == EdgeType.CALLS and "use.ts" in e.source_id and "." in e.target_id.split(":")[1]
    }
    assert calls == {
        ("one", "make.ts:pick.go#2:Function", True), ("three", "make.ts:deep.inner.go:Function", True),
    }  # fmt: skip


def test_a_cast_decides_what_a_function_returns(tmp_path: Path) -> None:
    files = {
        "make.ts": """export type Store = { save: () => number }
export function cast() { return { save() { return 1 } } as Store }
export const arrow = () => ({ save: () => 1 }) as Store
export function kept() { return { save() { return 1 } } as const }
export function mixed(f: boolean) { if (f) return { save() { return 1 } }; return other() as Store }
declare function other(): unknown
""",
        "use.ts": """import { arrow, cast, kept, mixed } from "./make"
export function one() { return cast().save() }
export function two() { return arrow().save() }
export function three() { return kept().save() }
export function four() { return mixed(true).save() }
""",
    }
    calls = {user: {u for u in used if "." in u} for user, used in _calls(tmp_path, files, "make.ts").items()}
    assert calls == {"one": {"Store.save"}, "two": {"Store.save"}, "three": {"kept.save"}, "four": set()}


def test_the_last_member_of_a_name_is_the_one_an_object_holds(tmp_path: Path) -> None:
    built = {
        "after": "{ send() { return 1 }, ...newer }",
        "before": "{ ...newer, send() { return 1 } }",
        "computed": "{ send() { return 1 }, [name]: () => 2 }",
        "twice": "{ send: old, send() { return 1 } }",
        "getter": "{ send() { return 1 }, get send() { return old } }",
    }
    returns = {
        "cached": "if (f) return newer; return { send() { return 1 } }",
        "nothing": "if (f) return null; return { send() { return 1 } }",
        "absent": "if (f) return undefined; return { send() { return 1 } }",
        "inherited": "if (f) return { __proto__: newer }; return { send() { return 1 } }",
        "lacking": "if (f) return { other: 1 }; return { send() { return 1 } }",
        "hidden": "if (f) return { ...newer }; return { send() { return 1 } }",
        "chosen": "return f ? { send: old } : { send: old }",
    }
    bodies = {**{k: f"return {v}" for k, v in built.items()}, **returns}
    files = {
        "make.ts": "const newer = { send() { return 2 } }\nexport const name = 'send'\nfunction old() { return 0 }\n"
        + "".join(f"export function {k}(f: boolean) {{\n  {v}\n}}\n" for k, v in bodies.items()),
        "use.ts": f"import {{ {', '.join(bodies)} }} from './make'\n"
        + "".join(f"export function use_{k}() {{ return {k}(true)?.send() }}\n" for k in bodies),
    }
    own = {f"use_{k}": {k, f"{k}.send"} for k in ("before", "twice", "nothing", "absent")}
    unsure = {f"use_{k}": {k} for k in ("after", "computed", "getter", "cached", "hidden", "inherited", "lacking")}
    assert _calls(tmp_path / "sure", files, "make.ts") == {**own, **unsure, "use_chosen": {"chosen", "old"}}
    assert _calls(tmp_path / "possible", files, "make.ts", sure=False) == {
        "use_cached": {"cached.send", "newer.send"},
        **{f"use_{k}": {f"{k}.send"} for k in ("hidden", "inherited", "lacking")},
    }


def test_an_object_holds_the_nearest_thing_of_a_name(tmp_path: Path) -> None:
    files = {
        "make.ts": """export function send() { return 0 }
export function given(send: any) { return { send } }
export function taken(o: any) { const { send } = o; return { send } }
export function block(o: any) { if (o) { let send = o.x; return { send: send } } return { send: send } }
export function caught() { try { return null } catch (send) { return { send } } }
export function own() { return { send } }
export function named(undefined: any, f: boolean) { if (f) return undefined; return { send } }
""",
        "use.ts": """import { block, caught, given, named, own, taken } from "./make"
export function one() { return given(1).send() }
export function two() { return taken(1).send() }
export function three() { return block(1).send() }
export function four() { return caught().send() }
export function five() { return own().send() }
export function six() { return named({}, true).send() }
""",
    }
    calls = _calls(tmp_path, files, "make.ts")
    assert {user for user, used in calls.items() if "send" in used} == {"five"}


def test_a_function_of_the_factory_is_found_in_its_own_block(tmp_path: Path) -> None:
    files = {
        "make.ts": """export function hoisted() { return { send }; function send() { return 1 } }
export function constant() { const send = () => 1; return { go: send } }
export function other(o: any) { if (o.a) { const send = () => 1; send() } const send = o.b; return { send } }
export function changed(o: any) { let send = () => 1; send = o.b; return { send } }
""",
        "use.ts": """import { changed, constant, hoisted, other } from "./make"
export function one() { return hoisted().send() }
export function two() { return constant().go() }
export function three() { return other({}).send() }
export function four() { return changed({}).send() }
""",
    }
    calls = {user: {u for u in used if "." in u} for user, used in _calls(tmp_path, files, "make.ts").items()}
    assert calls == {"one": {"hoisted.send"}, "two": {"constant.send"}, "other": {"other.send"}, "three": set(), "four": set()}


def test_a_generator_and_an_async_function_do_not_return_what_they_write(tmp_path: Path) -> None:
    files = {
        "make.ts": """export function* steps() { yield 1; return { next() { return 5 } } }
export async function later() { return { then() { return 1 }, go() { return 1 } } }
""",
        "use.ts": """import { later, steps } from "./make"
export function one() { return steps().next() }
export function two() { return later().then() }
export async function three() { return (await later()).go() }
""",
    }
    calls = _calls(tmp_path, files, "make.ts")
    assert calls == {"one": {"steps"}, "two": {"later"}, "three": {"later", "later.go"}}


def _references(tmp_path: Path, files: dict[str, str]) -> set[tuple[str, str, bool]]:
    """(user, used, whether the used one built the value) of every REFERENCES link."""
    return {
        (e.source_id.split(":")[1], e.target_id.split(":")[1], bool((e.metadata or {}).get("built_by")))
        for e in build_graph(tmp_path, files).iter_edges()
        if e.type == EdgeType.REFERENCES
    }


def test_a_value_depends_on_what_built_it_and_its_users_on_the_value(tmp_path: Path) -> None:
    files = {
        "make.ts": _MAKE + "export const api = make()\nexport const alias = api\n",
        "use.ts": """import * as all from "./make"
import { alias, api } from "./make"
export function apply() { return api.set() }
export function second() { return alias.set() }
export function space() { return all.api.set() }
export function other(api: any) { return api.set() }
export function inner() { const api = 1; return api }
""",
    }
    assert _references(tmp_path / "links", files) == {
        ("api", "make", True), ("alias", "api", False), ("apply", "api", False), ("second", "alias", False), ("space", "api", False),
        *_GIVEN_BACK,
    }  # fmt: skip
    # The module's code calls make when it loads, whether or not anyone reads the value.
    assert {k for k, v in _calls(tmp_path / "calls", files, "make.ts").items() if "make" in v} == {"make.ts"}


def test_impact_reaches_the_users_of_a_built_value_and_callers_does_not_name_them(tmp_path: Path) -> None:
    files = {
        "store.ts": "export function make() { return { save() { return 1 } } }\nexport const api = make()\n",
        "bill.ts": "import { api } from './store'\nexport function apply() { return api.save() }\n",
    }
    for name, text in files.items():
        (tmp_path / name).write_text(text)
    _git_repo(tmp_path)
    db = tmp_path / "out" / "graph.db"
    _build(tmp_path, tmp_path, db)

    def rows(command: str) -> dict[str, set[str]]:
        result = CliRunner().invoke(cli, [command, "make", "--json", "--db", str(db), "--repo", str(tmp_path)])
        assert result.exit_code == 0, result.output
        answer = json.loads(result.output)
        groups = answer.get("tiers", answer)
        return {k: {row["name"] for row in v} for k, v in groups.items() if isinstance(v, list)}

    impact, callers = rows("impact"), rows("callers")
    assert impact["uses_it"] == {"store.ts", "api"} and "apply" in impact["likely_affected"]
    assert "store.ts" in callers["callers"] and "apply" not in callers["callers"]


def test_the_users_of_an_aliased_default_value_still_depend_on_what_built_it(tmp_path: Path) -> None:
    files = {
        "make.ts": _MAKE
        + """export const { set, reset: again } = make()
const hidden = make()
export function inside() { return hidden.set() }
const passed = hidden
export default passed
""",
        "use.ts": """import passed, { again, set } from "./make"
export function a() { return set() }
export function b() { return again() }
export function c() { return passed.set() }
export function d(x = passed) { return x }
""",
    }
    taken = {("make.ts", "make.set", False), ("make.ts", "make.reset", False)}  # the file takes both out of what ``make`` gives
    alias = {("passed", "make", True), *((user, "passed", False) for user in ("make.ts", "c", "d"))}
    assert _references(tmp_path, files) == {(user, "make", True) for user in ("inside", "a", "b", "c", "d")} | alias | taken | _GIVEN_BACK


def test_members_of_joined_types_and_of_several_bases(tmp_path: Path) -> None:
    files = {
        "types.ts": """import type { Far } from "far"
export type Shown = { show: () => string } & { serial: number }
export interface Seen { see(): void }
export interface Held { hold(): void; see(): void }
export type Both<T> = Seen & { show: () => T }
export type Deep = { a: 1 } & ({ b: 2 } & Both<string>)
export type Twice = Seen & Held
export type Unsure = Far & { show(): void }
export interface Many extends Seen, Held { own(): void }
export interface Partly extends Far, Seen {}
""",
        "use.ts": """import type { Both, Deep, Held, Many, Partly, Seen, Shown, Twice, Unsure } from "./types"
export function shown(x: Shown) { x.show() }
export function both(x: Both<number>) { x.show(); x.see() }
export function deep(x: Deep) { x.show(); x.see() }
export function twice(x: Twice) { x.see(); x.hold() }
export function unsure(x: Unsure) { x.show() }
export function many(x: Many) { x.own(); x.see(); x.hold() }
export function partly(x: Partly) { x.see() }
export function inline(x: Seen & { more: 1 }) { x.see() }
export function same(x: Seen & Seen) { x.see() }
""",
    }
    assert _calls(tmp_path, files, "types.ts") == {
        "shown": {"Shown.show"},
        "both": {"Both.show", "Seen.see"},
        "deep": {"Both.show", "Seen.see"},
        "twice": {"Held.hold"},
        "many": {"Many.own", "Seen.see", "Held.hold"},
        "inline": {"Seen.see"},
        "same": {"Seen.see"},
    }
    # both parts of Twice have it: two overloads, of which only the type checker can choose
    assert _calls(tmp_path / "again", files, "types.ts", sure=False) == {
        "twice": {"Seen.see", "Held.see"},
        "partly": {"Seen.see"},  # the other part is not known and may have one, too
        "unsure": {"Unsure.show"},
    }


def test_a_field_that_several_parts_of_a_joined_type_have_is_what_each_says(tmp_path: Path) -> None:
    """``Params & { files: Files }`` where Params has ``files?: Files`` too: TypeScript gives the field both types at once."""
    files = {
        "files.ts": "export class Files { undo() {} }\nexport class Log { undo() {} print() {} }\n",
        "use.ts": """import { Files, Log } from "./files"
interface Params { items: string[]; files?: Files }
interface Counted { files: { count: number } }
interface Logged { files: Log }
type With = Params & { files: Files }
export function same(p: Params & { files: Files }) { p.files.undo() }
export function named(p: With) { p.files.undo() }
export function apart({ files }: With) { files.undo() }
export function more(p: Counted & { files: Files }) { p.files.undo() }
export function three(p: Params & Counted & { files: Files }) { p.files.undo() }
export function both(p: Logged & { files: Files }) { p.files.undo() }
export function one(p: Logged & { files: Files }) { p.files.print() }
export function optional(p: Params & { files?: Files }) { p.files?.undo() }
""",
    }
    undo, called = {"Files.undo"}, _calls(tmp_path / "sure", files, "files.ts")
    assert called == {**dict.fromkeys(("same", "named", "apart", "more", "three", "optional"), undo), "one": {"Log.print"}}
    assert _calls(tmp_path / "possible", files, "files.ts", sure=False) == {"both": {"Files.undo", "Log.undo"}}


def test_every_part_that_has_a_member_counts_however_the_types_are_joined(tmp_path: Path) -> None:
    """TypeScript 6.0.3 takes A.load wherever a text is passed. Nobody can say what Far has, so nothing is said where C has the
    member and Far may; Partly's own member is the one that is called, whatever Far has."""
    files = {
        "types.ts": """import type { Far } from "far"
export interface A { load(id: string): void }
export interface B { load(id: number): void }
export interface C { load(id: boolean): void; only(): void }
export type AB = A & B
export type Flat = A & B & C
export type Nested = AB & C
export interface Named extends AB {}
export type Deep = Named & C
export interface Partly extends Far { mine(): void }
export type Unsure = Partly & C
""",
        "use.ts": """import type { C, Deep, Flat, Named, Nested, Unsure } from "./types"
export function flat(x: Flat) { x.load("item"); x.only() }
export function nested(x: Nested) { x.load("item"); x.only() }
export function named(x: Named) { x.load("item") }
export function deep(x: Deep) { x.load("item"); x.only() }
export function alone(x: C) { x.load(true) }
export function unsure(x: Unsure) { x.load(true); x.only() }
export function mine(x: Unsure) { x.mine() }
""",
    }
    every = {"A.load", "B.load", "C.load"}
    assert _calls(tmp_path, files, "types.ts") == {
        "flat": {"C.only"},
        "nested": {"C.only"},
        "deep": {"C.only"},
        "alone": {"C.load"},
        "mine": {"Partly.mine"},
    }
    possible = {"flat": every, "nested": every, "named": every - {"C.load"}, "deep": every, "unsure": {"C.load", "C.only"}}
    assert _calls(tmp_path / "again", files, "types.ts", sure=False) == possible


def test_a_method_an_abstract_class_declares_is_a_symbol(tmp_path: Path) -> None:
    files = {
        "a.ts": """export abstract class Box {
  abstract pay(to: string): Box
  abstract get size(): number
  protected abstract make(): Bill
  run(): Box { return this.pay("a") }
  bill() { this.make().send() }
}
export class Bill { send() {} }
export class Real extends Box { pay(to: string) { return this } make() { return new Bill() } get size() { return 1 } }
export abstract class Part extends Box { run() { return super.run() } }
""",
        "use.ts": """import { Box, Part, Real } from "./a"
export function base(b: Box) { b.pay("a") }
export function real(b: Real) { b.pay("a") }
export function part(b: Part) { b.pay("a").run() }
""",
        "take.ts": """import type { Bill } from "./a"
export abstract class Taker { abstract take(bill: Bill): void }
export const written: Taker = { take(bill) { bill.send() } }
""",
    }
    graph = build_graph(tmp_path, files)
    calls = {
        (e.source_id.split(":")[1], e.target_id.split(":")[1])
        for e in graph.iter_edges()
        if e.type == EdgeType.CALLS and e.confidence >= 0.7
    }
    assert {
        ("Box.run", "Box.pay"), ("Box.bill", "Box.make"), ("Box.bill", "Bill.send"), ("base", "Box.pay"), ("real", "Real.pay"),
        ("part", "Box.pay"), ("part", "Box.run"), ("Part.run", "Box.run"),
    } <= calls  # fmt: skip
    assert [e for e in graph.iter_edges() if e.source_id.startswith("take.ts:") and e.target_id == "a.ts:Bill.send:Method"]
    declared = {n.name: n for n in graph.iter_nodes() if n.id.split(":")[1] in ("Box.pay", "Box.make", "Box.size")}
    assert declared["pay"].start_line == 2 and (declared["size"].metadata or {})["accessor"] == "get"
    assert not [n.id for n in declared.values() if (n.metadata or {}).get("dead_status") == "dead"]


def test_a_call_on_an_object_literal_goes_to_the_function_it_holds(tmp_path: Path) -> None:
    files = {
        "lib.ts": """import { sign } from "./sign"
export class Store { load() { return 1 } }
export const book = { stamp: () => 1, seal() { return 2 }, sign, inner: { deep() { return help() } }, store: new Store() }
export const other = { stamp: () => 3, ...book }
export let changed = { stamp: () => 4 }
changed = other
export const typed: Record<string, () => number> = { stamp: () => 5 }
function help() { return 1 }
export function local() { const own = { go() { return help() } }; return own.go() }
""",
        "sign.ts": "export function sign() { return 1 }\n",
        "use.ts": """import { book, changed, other, typed } from "./lib"
export function one() { book.stamp(); book.seal(); book.sign() }
export function two() { book.inner.deep(); book.store.load() }
export function three() { other.stamp() }
export function four() { changed.stamp() }
export function five() { typed.stamp() }
export function six(book: any) { book.stamp() }
""",
    }
    assert _calls(tmp_path / "lib", files, "lib.ts") == {
        "one": {"book.stamp", "book.seal"},
        "two": {"book.inner.deep", "Store.load"},
        "lib.ts": {"Store"},
        "book.inner.deep": {"help"},
        "local": {"local.own.go"},
        "local.own.go": {"help"},
    }
    assert _calls(tmp_path / "sign", files, "sign.ts") == {"one": {"sign"}}


def test_what_a_function_returns_has_a_type_without_a_written_one(tmp_path: Path) -> None:
    files = {
        "a.ts": """export class Bill { pay() {} open() { const next = new Bill(); return next } self() { return this } }
const cache = () => 1
function submit() {}
function defer() {}
export function open() { const bill = new Bill(); return { bill, rows: [bill] } }
export function found(f: boolean) { if (f) { const early = new Bill(); return early } return null }
export function held() { return cache }
let other = () => 1
other = cache
export function replaced() { return other }
export function inner() { const go = () => 1; return go }
export async function later() { return new Bill() }
export function given(b: Bill) { return b }
export function shadowed(bill: any) { { const bill = new Bill() } return bill }
export function changed(o: any) { let bill = new Bill(); bill = o; return bill }
export function* many() { return new Bill() }
export function round(n: number): any { return n }
export function ping(n: number) { if (n) return new Bill(); return pong(n) }
export function pong(n: number) { if (n) return new Bill(); return ping(n) }
""",
        "use.ts": """import { Bill, changed, found, given, held, inner, later, many, open, ping, pong, replaced, shadowed } from "./a"
export function apart() { const { bill } = open(); bill.pay() }
export function chained() { open().bill.pay() }
export function early() { found(true)?.pay() }
export function called() { held()() }
export function local() { inner()() }
export function swapped() { replaced()() }
export async function waited() { (await later()).pay() }
export function parameter(b: Bill) { given(b).pay() }
export function method(b: Bill) { b.open().self().pay() }
export function hidden() { shadowed(1).pay() }
export function other() { changed(1).pay() }
export function generated() { many().pay() }
export function circle() { ping(1).pay(); pong(1).pay() }
""",
        "pick.ts": """function submit() {}
function defer() {}
export function choose(f: boolean) { const pay = f ? submit : defer; pay() }
export function inline(f: boolean) { (f ? submit : defer)() }
""",
    }
    pay = {"apart", "chained", "early", "waited", "parameter", "method"}
    sure, possible = (_calls(tmp_path / str(s), files, "a.ts", sure=s) for s in (True, False))
    assert {user for user, used in sure.items() if "Bill.pay" in used} == pay
    assert sure["called"] == {"held", "cache"} and sure["local"] == {"inner", "inner.go"} and "cache" in sure["swapped"]
    assert sure["method"] == {"Bill.open", "Bill.self", "Bill.pay"}
    assert possible == {"other": {"Bill.pay"}}  # a value that TypeScript does not check may take the first one's place
    both = {"submit", "defer"}
    assert _calls(tmp_path / "pick", files, "pick.ts", sure=False) == {"choose": both, "inline": both}


@pytest.mark.parametrize("name", ["a.ts", "a.js"])
def test_this_as_a_result_is_what_the_method_is_called_on(tmp_path: Path, name: str) -> None:
    code = """export class Cart { add() { return this } twice() { return this.add().add() } async later() { return this } save() {} }
export class Gift extends Cart { save() {} wrap() {} }
export function gift() { new Gift().add().save() }
export function own() { new Gift().add().wrap() }
export function twice() { new Gift().twice().save() }
export function later() { new Gift().later().then((g) => g.save()) }
export function cart() { new Cart().twice().save() }
"""
    assert _calls(tmp_path, {name: code}, name) == {
        "Cart.twice": {"Cart.add"},
        "gift": {"Gift", "Cart.add", "Gift.save"},
        "own": {"Gift", "Cart.add", "Gift.wrap"},
        "twice": {"Gift", "Cart.twice", "Gift.save"},
        "later": {"Gift", "Cart.later", "Gift.save"},
        "cart": {"Cart", "Cart.twice", "Cart.save"},
    }


@pytest.mark.parametrize("name", ["a.js", "a.ts"])
def test_a_function_returns_what_a_variable_holds_at_its_return(tmp_path: Path, name: str) -> None:
    """Each expectation is what Node runs."""
    makers = {
        "plain": ("let x = new Shop(); x = new Order(); return x", "Order"),
        "after": ("let x = new Shop(); return x; x = new Order()", "Shop"),
        "empty": ("let x; x = new Order(); return x", "Order"),
        "both": ("let x = new Shop(); if (f) { x = new Order() } else { x = new Order() } return x", "Order"),
        "thrown": ("let x = new Shop(); if (f) { x = new Order(); throw 1 } return x", "Shop"),
        "block": ("let x = new Shop(); { let x = new Order(); x.next() } return x", "Shop"),
        "value": ("let x = new Shop(); return (x = new Order())", "Order"),
        "inside": ("const Shop = Order; function go() { return new Shop() } return go()", "Order"),
        "around": ("let x = new Shop(); x = new Order(); const go = () => x; return go()", "Order"),
        "branch": ("let x = new Shop(); if (f) x = new Order(); return x", ""),
        "loop": ("let x = new Shop(); for (let i = 0; i < f; i++) x = new Order(); return x", ""),
        "early": ("let x = new Shop(); if (f) return x; x = new Order(); return x", ""),
        "called": ("let x = new Shop(); const go = () => { x = new Order() }; f(go); return x", ""),
    }
    code = "class Shop { save() {} }\nclass Order { save() {} next() {} }\n"
    code += "".join(f"function {k}(f) {{ {body} }}\nfunction use_{k}(f) {{ {k}(f).save() }}\n" for k, (body, _) in makers.items())
    sure, possible = (
        {k[4:]: {u for u in v if u.endswith(".save")} for k, v in _calls(tmp_path / str(s), {name: code}, name, sure=s).items() if k[:4] == "use_"}
        for s in (True, False)
    )
    assert {k: v for k, v in sure.items() if v} == {k: {f"{runs}.save"} for k, (_, runs) in makers.items() if runs}
    assert possible == {k: {"Shop.save", "Order.save"} for k, (_, runs) in makers.items() if not runs}


def test_a_member_taken_out_of_an_object_is_still_that_function(tmp_path: Path) -> None:
    files = {
        "lib.ts": """export function other() { return 9 }
export const book = { stamp() { return 1 }, seal: () => 2, inner: { deep() { return 3 } } }
export class Box { go() { return 1 } static of() { return 1 } }
export const { seal: sealed } = book
""",
        "use.ts": """import { book, Box, sealed, other } from "./lib"
export function apart() { const { stamp, seal: s, inner } = book; stamp(); s(); inner.deep() }
export function named() { const f = book.stamp; f(); const { go } = new Box(); go(); const { of } = Box; of() }
export function module() { sealed() }
export function changed() { let { stamp } = book; stamp = other; stamp() }
export function either(f: boolean) { const { stamp } = f ? book : { stamp: other }; stamp() }
export function surely() { const { stamp = other } = book; stamp() }
interface Options { make?(): number }
export function given({ make = () => 1 }: Options) { make() }
export function renamed({ make: made = () => 1 }: Options) { made() }
""",
    }
    graph = build_graph(tmp_path, files)
    links: dict[tuple[str, bool], set[str]] = {}
    for e in graph.iter_edges():
        if e.type == EdgeType.CALLS:
            links.setdefault((e.source_id.split(":")[1], e.confidence >= 0.7), set()).add(e.target_id.split(":")[1])
    assert links == {
        ("apart", True): {"book.stamp", "book.seal", "book.inner.deep"},
        ("named", True): {"book.stamp", "Box", "Box.go", "Box.of"},
        ("surely", True): {"book.stamp"},
        ("changed", True): {"other"},
        ("given", False): {"Options.make"},
        ("renamed", False): {"Options.make"},
        ("module", True): {"book.seal"},
        ("either", False): {"book.stamp", "other"},
    }


def test_this_is_the_object_whose_method_the_call_stands_in(tmp_path: Path) -> None:
    files = {
        "a.ts": """function other() { return 9 }
export const book = { stamp() { return 1 }, seal() { return this.stamp() }, late() { return [1].map(() => this.stamp()) } }
export const loose = { stamp() { return 1 }, free() { return function () { return this.stamp() } } }
export const wrote = { stamp() { return 1 }, seal() { this.stamp = other; return this.stamp() } }
export function make() { return { stamp() { return 1 }, seal: function () { return this.stamp() } } }
export class C {
  stamp() { return 1 }
  inside() { return { stamp() { return 2 }, b() { return this.stamp() }, c: () => this.stamp() } }
  free() { return function () { return this.stamp() } }
  arrow() { return () => this.stamp() }
}
""",
    }
    graph = build_graph(tmp_path, files)
    links = {
        (e.source_id.split(":")[1], e.target_id.split(":")[1], e.confidence >= 0.7) for e in graph.iter_edges() if e.type == EdgeType.CALLS
    }
    assert links == {
        ("book.seal", "book.stamp", True),
        ("book.late", "book.stamp", True),
        ("wrote.seal", "wrote.stamp", False),
        ("make.seal", "make.stamp", True),
        ("C.inside.b", "C.inside.stamp", True),
        ("C.inside.c", "C.stamp", True),
        ("C.arrow", "C.stamp", True),
    }


def test_a_member_that_is_written_later_is_only_a_possible_target(tmp_path: Path) -> None:
    lib = """export const book = { stamp() { return 1 }, seal() { return 2 }, inner: { deep() { return 3 } } }
export function other() { return 9 }
function make() { return { go() { return 1 }, stay() { return 2 } } }
export function local() { const own = make(); own.go = other; own.go(); own.stay() }
"""
    use = """import { book } from "./lib"
export function one() { book.stamp() }
export function two() { book.seal() }
export function three() { book.inner.deep() }
"""
    writes = {
        "member": ("book.stamp = other", {"one"}),
        "inner": ("book.inner.deep = other", {"three"}),
        "any": ("export function set(k: string) { (book as any)[k] = other }", {"one", "two", "three"}),
        "assign": ("Object.assign(book, { stamp: other })", {"one", "two", "three"}),
        "read": ("export const names = Object.keys(book); export const first = book.stamp", set()),
    }
    for name, (write, unsure) in writes.items():
        graph = build_graph(tmp_path / name, {"lib.ts": lib + write + "\n", "use.ts": use})
        sure = {
            (e.source_id.split(":")[1], e.target_id.split(":")[1]): e.confidence >= 0.7
            for e in graph.iter_edges()
            if e.type == EdgeType.CALLS
        }
        calls = {("one", "book.stamp"), ("two", "book.seal"), ("three", "book.inner.deep")}
        assert {pair[0] for pair in calls if pair in sure and not sure[pair]} == unsure, name
        assert calls <= set(sure), name
        assert (sure["local", "make.go"], sure["local", "make.stay"]) == (False, True)


def test_what_runs_at_load_is_used_though_nobody_reads_the_value(tmp_path: Path) -> None:
    files = {"main.ts": "function startServer() { return 1 }\nfunction unused() { return 1 }\nexport const server = startServer()\n"}
    status = {n.name: (n.metadata or {}).get("dead_status") for n in build_graph(tmp_path, files).iter_nodes()}
    assert status["startServer"] not in ("dead", "suspected") and status["unused"] == "dead"


def test_a_call_on_a_module_imported_on_the_spot(tmp_path: Path) -> None:
    files = {
        "lib.ts": "export function left() {}\n",
        "use.ts": 'export async function read() { return (await import ("./lib")).left() }\n',
    }
    assert _calls(tmp_path, files, "lib.ts") == {"read": {"left"}}
    deferred = [
        e for e in build_graph(tmp_path / "again", files).iter_edges() if e.type == EdgeType.IMPORTS and (e.metadata or {}).get("deferred")
    ]
    assert {(e.source_id.split(":")[0], e.target_id) for e in deferred} == {
        ("use.ts", "lib.ts:lib.ts:File"),
        ("use.ts", "lib.ts:left:Function"),
    }


def test_a_constructed_class_links_to_the_constructor_it_runs(tmp_path: Path) -> None:
    files = {
        "k.ts": """export class Base { constructor(a: number) {} }
export class Kid extends Base {}
export class Own extends Base { constructor() { super(1) } }
export class Plain {}
export class Unused { constructor() {} }
""",
        "use.ts": """import { Kid, Own, Plain } from "./k"
export function kid() { return new Kid(1) }
export function own() { return [new Own(), new Own()] }
export function plain() { return new Plain() }
""",
        "m.py": "class P:\n    def __init__(self):\n        pass\n\n\ndef make():\n    return P()\n",
    }
    graph = build_graph(tmp_path, files)
    inits = [
        (e.source_id.split(":")[1], e.target_id.split(":")[1])
        for e in graph.iter_edges()
        if (e.metadata or {}).get("resolution_tier") == "constructor_init"
    ]
    assert sorted(inits) == [("Base", "Base.constructor"), ("Kid", "Base.constructor"), ("Own", "Own.constructor"), ("P", "P.__init__")]


def test_a_callback_is_typed_by_the_argument_it_is(tmp_path: Path) -> None:
    files = {
        "two.ts": _TWO,
        "take.ts": """import { A, B } from "./two"
import type { Handler } from "elsewhere"
export function both(cb: (a: A, b: B) => string) { return cb(new A(), new B()) }
export function last(k: string, prev: (a: A) => string, cb: (b: B) => string) { return cb(new B()) }
export type Visit<A> = (v: A) => string
export type Hold<F extends (a: A) => string> = F
export function pick(k: string | (() => void), cb: (b: B) => string): string
export function pick(k: number, cb: (a: A) => string): string
export function pick(k: any, cb: any): string { return cb(k) }
export function partly(cb: ((a: A) => string) | Handler) {}
export function given<F extends (a: A) => string>(cb: F) {}
export function rest(...cbs: [(a: A) => string, (b: B) => string]) {}
export function open(...cbs: [(a: A) => string, ...((b: B) => string)[]]) {}
export function closed(...cbs: [...((a: A) => string)[], (b: B) => string]) {}
export function many(k: string, ...cbs: [(a: A) => string]): void
export function many(k: string, ...cbs: [(a: A) => string, (b: B) => string]): void
export function many(...all: any[]) {}
""",
        "use.ts": """import { A, B } from "./two"
import { both, closed, given, last, many, open, partly, pick, rest, Hold, Visit } from "./take"
const pair: [string, (a: A) => string] = ["a", (a) => "skip"]
export function plain() { both((x) => x.go()) }
export function comment() { both((/* payload */ x) => x.go()) }
export function receiver() { both(function (this: void, x) { return x.go() }) }
export function spread() { last(...pair, (v) => v.go()) }
export function generic() { const visit: Visit<B> = (v) => v.go(); return visit }
export function held() { const hold: Hold<(b: B) => string> = (v) => v.go(); return hold }
export function union() { pick("b", (x) => x.go()) }
export function number() { pick(1, (x) => x.go()) }
export function unread() { partly((x) => x.go()) }
export function inferred() { given((x) => x.go()) }
export function written() { given<(b: B) => string>((x: any) => x.go()); given<(b: B) => string>((x) => x.go()) }
export function second() { rest((a) => "", (b) => b.go()) }
export function after() { open((a) => "", (b) => "", (b) => b.go()) }
export function before() { closed((a) => "", (b) => b.go()) }
export function counted() { many("k", (a) => a.go()); many("k", (a) => "", (b) => b.go()) }
export function local() { class A { go() {} } const x: A = new A(); x.go() }
""",
    }
    calls = {k: v & {"A.go", "B.go"} for k, v in _calls(tmp_path, files, "two.ts").items() if v & {"A.go", "B.go"}}
    a, b = {"A.go"}, {"B.go"}
    assert calls == {
        "plain": a,
        "comment": a,
        "receiver": a,
        "union.pick#1": b,
        "number": a,
        "inferred": a,
        "second": b,
        "counted.many#1": a,
        "counted.many#3": b,
        "after": b,
    }


def test_an_update_calls_members_of_files_that_did_not_change(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    files = {
        "types.ts": "export class A { go() {} }\nexport type Handler = () => A\n",
        "store.ts": 'import type { Handler } from "./types"\nexport interface Store { load: Handler }\n',
        "page.ts": 'import type { Store } from "./store"\nexport function display(s: Store) { return s.load().go() }\n',
    }
    repo.mkdir()
    for name, text in files.items():
        (repo / name).write_text(text)

    def commit() -> None:
        for args in (["init", "-q"], ["add", "."], ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "x"]):
            subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)

    def build(db: str, *flags: str) -> set[tuple[str, str]]:
        args = ["build", "--repo", str(repo), "--frontend", str(repo), "--db", str(tmp_path / db / "graph.db"), *flags]
        result = CliRunner().invoke(cli, args)
        assert result.exit_code == 0, result.output
        edges = load_graph(tmp_path / db).iter_edges()
        return {(e.source_id.split(":")[1], e.target_id.split(":")[1]) for e in edges if e.type == EdgeType.CALLS}

    commit()
    build("kept")
    (repo / "page.ts").write_text("\n" + files["page.ts"])
    commit()
    assert build("kept", "--incremental") == build("fresh") == {("display", "Store.load"), ("display", "A.go")}


def test_a_cast_replaces_the_type_and_satisfies_keeps_it(tmp_path: Path) -> None:
    files = {
        "two.ts": _TWO + "export interface Shape { go(): string }\n",
        "use.ts": """import { A, B, Shape } from "./two"
export function cast() { return (new A() as unknown as B).go() }
export function angle() { return (<B>(<unknown>new A())).go() }
export function unread() { return (new A() as Record<string, () => string>).go() }
export function loose() { return (new A() as any).go() }
export function constant() { return (new A() as const).go() }
export function satisfied() { return (new A() satisfies Shape).go() }
""",
    }
    calls = {k: v - {"A", "B"} for k, v in _calls(tmp_path, files, "two.ts").items() if v - {"A", "B"}}
    assert calls == {"cast": {"B.go"}, "angle": {"B.go"}, "loose": {"A.go"}, "constant": {"A.go"}, "satisfied": {"A.go"}}


def test_a_tag_in_an_inner_function_links_to_no_namesake(tmp_path: Path) -> None:
    files = {
        "other/list.ts": "export interface Message { text: string }\n",
        "app/message.tsx": "export function Message() { return <p /> }\n",
        "app/page.tsx": """import { Message } from "./message"
export function Home() {
  const send = () => { return <Message /> }
  return <button onClick={send} />
}
""",
    }
    renders = {(e.source_id, e.target_id) for e in build_graph(tmp_path, files).iter_edges() if e.type == EdgeType.RENDERS}
    assert renders == {("app/page.tsx:Home.send:Function", "app/message.tsx:Message:Component")}


def test_a_second_name_of_a_function_is_followed_to_the_function(tmp_path: Path) -> None:
    files = {
        "one.ts": """export function insert() {}
export class Row { width() { return 1 } }
export const add = insert
export const append = add
export const Line = Row
export class Sub extends Line { size() { return this.width() } }
export const typed: () => void = insert
export const casted = insert as unknown as () => void
export let loose: () => void = insert
export let changing = insert
changing = () => {}
""",
        "use.ts": """import * as one from "./one"
import { add, append, casted, changing, Line, loose, typed } from "./one"
export function second() { add() }
export function third() { append() }
export function space() { one.add() }
export function built() { return new Line() }
export function declared() { typed() }
export function cast() { casted() }
export function held() { loose() }
export function changed() { changing() }
""",
    }
    links: dict[EdgeType, dict[str, set[str]]] = {EdgeType.CALLS: {}, EdgeType.REFERENCES: {}}
    g = build_graph(tmp_path, files)
    for e in g.iter_edges():
        if e.type in links:
            links[e.type].setdefault(e.source_id.split(":")[1], set()).add(e.target_id.split(":")[1])
    insert = {"insert"}
    assert links[EdgeType.CALLS] == {
        "second": insert, "third": insert, "space": insert, "built": {"Row"}, "Sub.size": {"Row.width"},
        "held": {"insert", "loose"}, "declared": {"insert", "typed"}, "cast": {"insert", "casted"},
        "changed": {"changing", "changing#1"},
    }  # fmt: skip
    assert links[EdgeType.REFERENCES] == {
        "second": {"add"}, "third": {"append"}, "space": {"add"}, "built": {"Line"}, "append": {"add"}, "Sub": {"Line"},
        "add": insert, "typed": insert, "casted": insert, "Line": {"Row"},  # what they are made of
        "loose": insert, "one.ts": insert, "changed": insert,
    }  # fmt: skip
    assert not [n.id for n in g.iter_nodes() if n.name in ("add", "append", "Line") and (n.metadata or {}).get("dead_status") == "dead"]


def test_a_value_of_which_one_branch_cannot_be_read_gives_a_possible_link(tmp_path: Path) -> None:
    files = {"two.ts": _TWO, "use.ts": 'import { A } from "./two"\nexport function run(x: any) { return (x ? new A() : x).go() }\n'}
    assert _calls(tmp_path / "sure", files, "two.ts") == {"run": {"A"}}
    assert _calls(tmp_path / "other", files, "two.ts", sure=False) == {"run": {"A.go"}}


def test_an_object_type_written_in_place_gives_its_members_types(tmp_path: Path) -> None:
    files = {
        "two.ts": _TWO,
        "use.ts": """import { A, B } from "./two"
export function taken({ a, b: other }: { a?: A; b: B }) { (a || new A()).go(); other.go() }
export function defaulted({ a = make() }: { a?: A }) { a.go() }
export function whole(options: { inner: { b: B } }) { options.inner.b.go() }
export function given(options: { run: (a: A) => void }) {}
export function passes() { given({ run: (x) => { x.go() } }) }
export function generic<A>({ a }: { a: A }) { (a as any).go() }
""",
    }
    assert _calls(tmp_path, files, "two.ts") == {
        "taken": {"A", "A.go", "B.go"},
        "defaulted": {"A.go"},
        "whole": {"B.go"},
        "passes": {"A.go"},
    }


def test_a_default_inside_a_pattern_is_a_call(tmp_path: Path) -> None:
    files = {
        "make.ts": "export function make() { return 1 }\n",
        "use.ts": """import { make } from "./make"
export function parameter({ a = make() }: { a?: number }) { return a }
export const arrow = ([a = make()]: number[]) => a
export function variable(x: any) { const { b: { c = make() } } = x; return c }
""",
    }
    assert _calls(tmp_path, files, "make.ts") == {"parameter": {"make"}, "arrow": {"make"}, "variable": {"make"}}


def test_an_operator_before_a_call_with_type_arguments(tmp_path: Path) -> None:
    files = {
        "a.ts": """class User { greet() {} }
class Db {
  async query<T>(sql: string): Promise<User> { return new User() }
  from<T>(): Query { return new Query() }
}
class Query { async first(): Promise<User> { return new User() } }
async function get<T>(id: string): Promise<User> { return new User() }
function has<T>(x: T): boolean { return true }
function one<T>(): T { return null as any }
export async function method(db: Db) { const u = await db.query<User>("x"); u.greet() }
export async function plain() { const u = await get<User>("x"); u.greet() }
export async function chain(db: Db) { const u = await db.from<User>().first(); u.greet() }
export async function chosen(q: boolean) { const u = q ? await get<User>("a") : await get<User>("b"); u.greet() }
export async function statement() { await get<User>("x") }
export function not(u: User) { if (!has<User>(u)) return; void has<User>(u) }
export function sum() { return 1 + one<number>() }
""",
        "same.ts": """class Box<T> { open() {} }
function get<T>(x?: unknown): Box<T> { return new Box<T>() }
function tag<T>(parts: TemplateStringsArray) { return new Box<T>() }
async function wait() { return get }
export function made() { return new Box<string>().open() }
export function plain() { get<string>().open() }
export function optional() { get?.<string>()?.open() }
export function cast() { (get<string>() as Box<string>).open(); (get<string>() satisfies Box<string>).open() }
export function compared(a: number, b: number, c: number) { return !(a < b) || a > c }
export async function brackets() { (await wait())<string>("x").open() }
""",
        "old.js": "export function get(x) {}\nexport function compared(b, c) { return !get < b > (c) }\n",
    }
    found = _calls(tmp_path, files, "a.ts")
    assert found["method"] == {"Db.query", "User.greet"}
    assert found["plain"] == found["chosen"] == {"get", "User.greet"}
    assert found["chain"] == {"Db.from", "Query.first", "User.greet"}
    assert found["statement"] == {"get"} and found["not"] == {"has"} and found["sum"] == {"one"}
    same = _calls(tmp_path / "same", files, "same.ts")
    assert same["made"] == {"Box", "Box.open"}
    assert same["plain"] == same["optional"] == same["cast"] == {"get", "Box.open"}
    assert "compared" not in same and "wait" in same["brackets"]
    assert not _calls(tmp_path / "js", files, "old.js")


def test_an_awaited_call_with_type_arguments_gives_what_its_promise_holds(tmp_path: Path) -> None:
    files = {
        "a.ts": """class Row { first() {} }
class Query { first() {} then<R>(done: (row: Row) => R): Promise<R> { return null as any } }
class Later extends Promise<Row> { first() {} }
function from<T>(): Query { return new Query() }
function later<T>(): Later { return null as any }
export async function typed() { const row = await from<Row>(); row.first() }
export async function extended() { const row = await later<Row>(); row.first() }
export async function held() { const row = await from<Row>().then<Row>((row) => row); row.first() }
""",
    }
    found = _calls(tmp_path, files, "a.ts")
    assert found["typed"] == {"from"} and found["extended"] == {"later"}
    assert found["held"] == {"from", "Query.then", "Row.first"}  # ``Promise<R>`` with the R that the call says


def test_an_operator_does_not_move_a_call_or_end_it_early(tmp_path: Path) -> None:
    files = {
        "a.ts": """class Row { catch(run?: unknown) {} }
async function load<T>(): Promise<Row> { return new Row() }
class Part { next<T>(): Part { return this } }
function part<T>(n: number): Part { return new Part() }
export function lines(n: number) {
  return `${n}` +
    "b" +
    part<string>(1).next().next<string>()
}
export async function early(row: Row) { return row ?? await load<Row>()!.catch(null) }
""",
    }
    lines = {
        e.target_id.split(":")[1]: e.metadata["call_line"]
        for e in build_graph(tmp_path, files).iter_edges()
        if e.type == EdgeType.CALLS and e.source_id == "a.ts:lines:Function"
    }
    assert lines == {"part": 8, "Part.next": 8}
    assert _calls(tmp_path / "early", files, "a.ts")["early"] == {"load"}


def test_a_module_is_asked_once_for_a_name_however_many_routes_lead_to_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[tuple[str, str]] = []
    said = TsCallTracer.target
    monkeypatch.setattr(TsCallTracer, "target", lambda self, m, spec, *how: (asked.append((m.path, spec)), said(self, m, spec, *how))[1])
    steps = 12  # two barrels at each, both of which export both of the next: 4,096 routes
    files = {f"{side}{n}.ts": f'export * from "./a{n + 1}"\nexport * from "./b{n + 1}"\n' for n in range(steps) for side in "ab"}
    files |= {f"{side}{steps}.ts": 'export * from "./make"\n' for side in "ab"}
    files |= {"make.ts": "export function make() {}\n", "use.ts": 'import { make } from "./a0"\nexport function use() { make() }\n'}
    assert _calls(tmp_path, files, "make.ts") == {"use": {"make"}}
    followed = [star for star in asked if not star[0].endswith("use.ts")]  # every barrel but b0, which nothing imports
    assert len(followed) == len(set(followed)) == 4 * steps


def test_export_star_follows_the_rules_of_the_language(tmp_path: Path) -> None:
    files = {
        "one.ts": "export function make() {}\nexport function own() {}\n",
        "two.ts": "export function make() {}\n",
        "again.ts": 'export * from "./one"\n',
        "same.ts": 'export * from "./one"\nexport * from "./again"\n',  # one binding by two routes
        "clash.ts": 'export * from "./one"\nexport * from "./two"\n',
        "below.ts": 'export * from "./clash"\nexport * from "./one"\n',  # the clash is one module further
        "first.ts": 'export { make } from "./two"\nexport * from "./one"\n',  # its own export comes first
        "round.ts": 'export * from "./trip"\n',
        "trip.ts": 'export * from "./round"\nexport * from "./one"\n',
        "use.ts": "".join(
            f'import {{ make as {name} }} from "./{name}"\nexport function use_{name}() {{ {name}() }}\n'
            for name in ("same", "clash", "below", "first", "round")
        ),
    }
    found = {
        (e.source_id.split(":")[1], e.target_id.split(":")[0])
        for e in build_graph(tmp_path, files).iter_edges()
        if e.type == EdgeType.CALLS and e.source_id.startswith("use.ts:use_")
    }
    assert found == {("use_same", "one.ts"), ("use_first", "two.ts"), ("use_round", "one.ts")}


def test_a_name_is_followed_through_any_number_of_modules(tmp_path: Path) -> None:
    files = {f"m{n}.ts": f'export * from "./m{n + 1}"\n' for n in range(150)}
    files |= {"m150.ts": "export function make() {}\n", "use.ts": 'import { make } from "./m0"\nexport function use() { make() }\n'}
    assert _calls(tmp_path, files, "m150.ts") == {"use": {"make"}}


@pytest.mark.parametrize("elsewhere", [False, True], ids=["one of each name", "two of each name"])
def test_a_tag_and_a_hook_have_a_line_and_a_tier_whatever_else_has_the_name(tmp_path: Path, elsewhere: bool) -> None:
    """How a tag stands in the code makes no difference: in a fragment, after a condition, for each item, inside another."""
    parts = "".join(
        f"export function {name}(p: any) {{ return <b>{{p.children}}</b> }}\n" for name in ("Row", "Cell", "Box", "Item", "Old")
    )
    hooks = "export function useCount() { return 1 }\nexport function useQuery(url: string) { return url }\n"
    files = {
        "parts.tsx": parts + "export const useStore = (pick: any) => pick\n" + hooks,
        "page.tsx": """import * as ui from "./parts"
import { Box, Cell, Item, Old, Row, useCount, useQuery, useStore as usePicked } from "./parts"
export function Page({ items, flag }: any) {
  const n = useCount()
  usePicked(useQuery("/x"))
  return <><Row n={n} />
    {flag && <Cell />}
    {flag ? <Box><Item /></Box> : <Old />}
    {items.map((i: any) => <ui.Item key={i} />)}</>
}
export const useBoth = () => useCount()
export const Kept = memo(() => <Row />)
export function helper() { return useCount() }
export function Tree({ deep }: any) { return deep ? <Tree /> : <b /> }
""",
    }
    if elsewhere:
        files["another.tsx"] = files["parts.tsx"]
    found = {}
    for e in build_graph(tmp_path, files).iter_edges():
        if e.source_id.startswith("page.tsx:") and (e.type in (EdgeType.RENDERS, EdgeType.USES_HOOK) or e.metadata.get("call_line")):
            assert e.target_id.startswith("parts.tsx:"), e
            found[e.source_id.split(":")[1], e.target_id.split(":")[1]] = (
                e.type.value,
                e.metadata.get("call_line"),
                e.metadata.get("resolution_tier"),
            )
    renders = {
        ("Page", name): ("RENDERS", line, "import_resolved")
        for name, line in (("Row", 6), ("Cell", 7), ("Box", 8), ("Item", 8), ("Old", 8))
    }
    uses = {("Page", name): ("USES_HOOK", line, "import_resolved") for name, line in (("useCount", 4), ("useStore", 5), ("useQuery", 5))}
    assert found == renders | uses | {
        ("useBoth", "useCount"): ("USES_HOOK", 11, "import_resolved"),
        ("Kept", "Row"): ("RENDERS", 12, "import_resolved"),
        ("helper", "useCount"): ("CALLS", 13, "import_resolved"),  # neither a component nor a hook
    }


def test_a_call_that_leaves_the_repository_says_where_its_function_comes_from(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    files = {
        "tsconfig.json": '{"compilerOptions": {"paths": {"made/*": ["./generated/*"]}}}',
        "api.ts": 'import axios from "axios"\nconst api = axios.create({ baseURL: "/v1" })\nexport default api\n',
        "index.ts": 'export { default as client } from "./api"\nexport * from "ky"\nexport * from "./own"\n',
        "own.ts": "export function own() {}\n",
        "use.ts": """import { client, get as read, own } from "./index"
import * as z from "zod"
import { readFile } from "node:fs/promises"
import { Client } from "pg"
import { made } from "made/here"
import { far } from "~/far"
class Shop {
  http = client
  load() { return this.http.post("/shop") }
}
export async function use(fetched: any) {
  const db = new Client()
  client.get("/x"); read("/y"); own(); z.string().min(1); readFile("a"); db.query("q"); made(); far()
  fetch("/z"); globalThis.fetch("/g"); JSON.stringify({}); fetched.get("/any")
  const answer = await read("/w")
  answer.json()
  const late = await import("pino")
  new EventSource("/e"); new Shop()
  late.info("hi"); (JSON)
    .parse("1")
}
export function shadow(fetch: any) { fetch("/s") }
""",
    }
    found: dict[str, tuple[str, str] | None] = {}

    def notes(said: Callable[[_Walker, Node], None]) -> Callable[[_Walker, Node], None]:
        def visit(self: _Walker, node: Node) -> None:
            if self.m.path.endswith("use.ts"):
                found[(node.text or b"").decode()] = self.origin(node)
            said(self, node)

        return visit

    monkeypatch.setattr(_Walker, "call", notes(_Walker.call))
    monkeypatch.setattr(_Walker, "new", notes(_Walker.new))
    calls = _calls(tmp_path, files, "own.ts")
    assert calls == {"use": {"own"}}
    assert found == {
        'client.get("/x")': ("axios", "default.create().get"),
        'this.http.post("/shop")': ("axios", "default.create().post"),
        'read("/y")': ("ky", "get"),
        'read("/w")': ("ky", "get"),
        "z.string()": ("zod", "string"),
        "z.string().min(1)": ("zod", "string().min"),
        'readFile("a")': ("node:fs/promises", "readFile"),
        "new Client()": ("pg", "Client"),
        'db.query("q")': ("pg", "new Client().query"),
        'new EventSource("/e")': ("", "EventSource"),
        "new Shop()": None,
        'fetch("/z")': ("", "fetch"),
        'globalThis.fetch("/g")': ("", "fetch"),
        "JSON.stringify({})": ("", "JSON.stringify"),
        '(JSON)\n    .parse("1")': ("", "JSON.parse"),
        'late.info("hi")': ("pino", "info"),
        'import("pino")': None,
        "own()": None,  # of the repository
        "made()": None,  # an alias to a file that another program writes
        "far()": None,  # no name a package can have
        'fetched.get("/any")': None,
        "answer.json()": None,
        'fetch("/s")': None,  # a parameter
    }


def test_a_line_above_renames_no_symbol(tmp_path: Path) -> None:
    """A second symbol of a name has its turn in its id, not its line. One that goes away is gone, whatever stands above."""
    code = """export function pick(quick: boolean) {
  if (quick) { function run() { return 1 } return run() }
  function run() { return 2 }
  return run()
}
;(() => { function run() { pick(true) } run() })()
;(() => { function run() { pick(false) } run() })()
"""

    def ids(name: str, text: str) -> set[str]:
        return {n.id.split(":")[1] for n in build_graph(tmp_path / name, {"a.ts": text}).iter_nodes() if n.id.endswith(":Function")}

    before = ids("before", code)
    assert before == {"pick", "pick.run", "pick.run#2", "run#1", "run#2"}
    assert ids("after", "// one line\n// and another\n" + code) == before
    assert before - ids("less", "// one line\n" + code.replace("  function run() { return 2 }\n", "")) == {"pick.run#2"}


def test_a_function_that_is_given_its_this_calls_the_method_of_that_object(tmp_path: Path) -> None:
    files = {
        "page.ts": """export class Page {
  go() { return 1 }
  bound() { setTimeout(function () { this.go() }.bind(this), 1) }
  kept() { const f = (function () { this.go() }).bind(this); f() }
  called() { return function () { return this.go() }.call(this) }
  mapped() { return [1].map(function () { return this.go() }, this) }
  loose() { setTimeout(function () { this.go() }, 1) }
  other(x: Page) { return function () { return this.go() }.apply(x) }
  own(list: List) { return list.map(function () { return this.go() }, this) }
}
export class List { map(f: () => void, x: unknown) { f() } }
""",
    }
    calls = _calls(tmp_path, files, "page.ts")
    assert {k for k, v in calls.items() if "Page.go" in v} == {"Page.bound", "Page.kept", "Page.called", "Page.mapped", "Page.other"}


def test_a_member_that_the_using_file_replaces_is_a_possible_call(tmp_path: Path) -> None:
    files = {
        "lib.ts": "export const api = { save() { return 1 }, load: () => 2 }\n",
        "use.ts": """import { api } from "./lib"
export function replaced() { api.save = jest.fn(); return api.save() }
export function same_file() { return api.save() }
export function not_replaced() { return api.load() }
""",
        "calm.ts": 'import { api } from "./lib"\nexport function calm() { return api.save() }\n',
    }
    assert _calls(tmp_path / "sure", files, "lib.ts") == {"not_replaced": {"api.load"}, "calm": {"api.save"}}
    assert _calls(tmp_path / "possible", files, "lib.ts", sure=False) == {"replaced": {"api.save"}, "same_file": {"api.save"}}


def test_only_the_librarys_own_assign_writes_into_an_object(tmp_path: Path) -> None:
    """``Object.assign`` is resolved, not compared by its spelling; and a second name at the top of a file leads to the function."""
    lib = "export const book = { seal() { return 1 }, open() { return 2 } }\nexport function other() { return 9 }\n"
    use = """import { book, other } from "./lib"
%s
export function call() { return book.seal() }
"""
    writes = {
        "library": ("Object.assign(book, { seal: other })", False),
        "global": ("globalThis.Object.assign(book, { seal: other })", False),
        "own": ("const Object = { assign(x: unknown, y: unknown) { return [x, y] } }\nObject.assign(book, { seal: other })", True),
        "inner": ("export function run(Object: any) { Object.assign(book, { seal: other }) }", True),
        "reads": ("export const names = Object.keys(book)", True),
    }
    for name, (write, sure) in writes.items():
        files = {"lib.ts": lib, "use.ts": use % write}
        found = _calls(tmp_path / f"{name}-sure", files, "lib.ts").get("call", set())
        possible = _calls(tmp_path / f"{name}-possible", files, "lib.ts", sure=False).get("call", set())
        assert (found, possible) == (({"book.seal"}, set()) if sure else (set(), {"book.seal"})), name
    second = {"lib.ts": lib, "use.ts": 'import { book } from "./lib"\nexport const f = book.seal\nexport function call() { return f() }\n'}
    second["far.ts"] = 'import { f } from "./use"\nexport function far() { return f() }\n'
    calls = _calls(tmp_path / "second", second, "lib.ts")
    assert (calls["call"], calls["far"]) == ({"book.seal"}, {"book.seal"})


def test_a_getter_runs_where_it_is_read_and_a_setter_where_it_is_written(tmp_path: Path) -> None:
    files = {
        "box.ts": """export function on_read() { return 1 }
export function on_write() { return 2 }
export function on_static() { return 3 }
export class Box {
  get size() { return on_read() }
  set size(x: number) { on_write() }
  static get size() { return on_static() }
  own() { return this.size }
  make() { return 1 }
  static make() { return 2 }
}
export abstract class Shape { abstract get area(): number }
""",
        "use.ts": """import { Box, type Shape } from "./box"
export function reads(b: Box) { return b.size ? [b.size] : 0 }
export function writes(b: Box) { b.size = 1 }
export function both(b: Box) { b.size += 1 }
export function counts(b: Box) { b.size++ }
export function by_list(b: Box) { [b.size] = [3] }
export function by_key(b: Box) { ({ a: b.size } = { a: 4 }) }
export function by_loop(b: Box) { for (b.size of [1, 2]) { } }
export function of_class() { return Box.size }
export function made(b: Box) { b.make() }
export function made_by_class() { Box.make() }
export function apart(b: Box) { const { size } = b; return size }
export function apart_by_name({ size: n }: Box) { return n }
export function apart_in_a_loop(all: Box[]) { for (const { size = 1 } of all) size }
export function apart_in_a_callback(all: Box[]) { return all.map(({ size }) => size) }
export function apart_again(b: Box, n: number) { ({ size: n } = b); return n }
export function apart_by_a_text(b: Box) { const { "size": n } = b; return n }
export function in_brackets(b: Box) { (b.size) = 3 }
export function as_any(b: Box) { (b.size as any)++ }
export function by_a_text(b: Box) { return b["size"] }
export function by_a_text_written(b: Box) { b["size"] = 5 }
export function by_any_name(b: Box, name: "size") { return b[name] }
export function in_another({ first: { size } }: { first: Box }) { return size }
export function in_another_with_less(s: { first?: Box }) { const { first: { size } = new Box() } = s; return size }
export function in_a_list([{ size }]: Box[]) { return size }
export function of_a_shape(s: Shape) { return s.area }
""",
    }
    calls = _calls(tmp_path, files, "box.ts")
    read, written, static = "Box.size", "Box.size#2", "Box.size#3"
    assert calls == {
        read: {"on_read"}, written: {"on_write"}, static: {"on_static"}, "Box.own": {read}, "reads": {read}, "writes": {written},
        "both": {read, written}, "counts": {read, written}, "by_list": {written}, "by_key": {written}, "by_loop": {written},
        "of_class": {static}, "made": {"Box.make"}, "made_by_class": {"Box.make#2"}, "of_a_shape": {"Shape.area"},
        "apart": {read}, "apart_by_name": {read}, "apart_in_a_loop": {read}, "apart_in_a_callback": {read}, "apart_again": {read},
        "apart_by_a_text": {read}, "in_brackets": {written}, "as_any": {read, written}, "by_a_text": {read}, "by_a_text_written": {written},
        "in_another": {read}, "in_another_with_less": {"Box", read}, "in_a_list": {read},
    }  # fmt: skip


@pytest.mark.parametrize("asks", ["interface HasTotal { total: number }", "interface HasTotal { readonly total: number }", "abstract class HasTotal { total = 0 }"])
def test_a_getter_that_stands_for_a_declared_field_is_as_alive_as_its_class(tmp_path: Path, asks: str) -> None:
    kind = "extends" if "class" in asks else "implements"
    code = f"""{asks}
class Bill {kind} HasTotal {{ get total() {{ return 1 }} get other() {{ return 2 }} }}
class Unused {kind} HasTotal {{ get total() {{ return 3 }} }}
function show(h: HasTotal) {{ return h.total }}
show(new Bill())
"""
    graph = build_graph(tmp_path, {"a.ts": code})
    assert {n.id.split(":")[1] for n in graph.iter_nodes() if (n.metadata or {}).get("dead_status") in ("dead", "suspected")} == {
        "Bill.other", "Unused", "Unused.total",
    }  # fmt: skip


def test_a_function_that_is_named_without_a_call_is_used_there(tmp_path: Path) -> None:
    files = {
        "core.ts": """export class Core {
  constructor() {}
  save() { return 1 }
  static make() { return new Core() }
}
export function check(x: number) { return x }
export const kit = { cut(x: number) { return x } }
export function never() { return 0 }
function second() { return 0 }
export { second as other }
""",
        "use.ts": """import { check, Core, kit } from "./core"
import * as all from "./core"
export function hands() { return [1].map(check) }
export function binds(core: Core) { setTimeout(core.save.bind(core), 1) }
export function through() { return [2].map(all.check) }
export function by_other_name() { return [2].map(all.other) }
export function of_object() { return [2].map(kit.cut) }
export function held(core: Core) { const f = core.save; return f }
export function apart(core: Core) { const { save } = core; return save }
export function by_a_text(core: Core) { return [2].map(core["save"]) }
export function replaces(core: Core) { core.save = () => 2; core["save"] = () => 3; (core.save) = () => 4 }
export function calls(core: Core) { return check(core.save()) }
export function shadows(check: number) { return check }
export function class_of(core: Core) { return core.constructor }
export const table = { check, make: Core.make }
""",
    }
    graph = build_graph(tmp_path, files)
    used: dict[str, set[str]] = {}
    for e in graph.iter_edges():
        if e.type == EdgeType.REFERENCES and e.target_id.rsplit(":", 1)[1] in ("Function", "Method"):
            used.setdefault(e.source_id.split(":")[1], set()).add(e.target_id.split(":")[1])
    assert used == {
        "hands": {"check"}, "binds": {"Core.save"}, "through": {"check"}, "by_other_name": {"second"}, "of_object": {"kit.cut"}, "held": {"Core.save"}, "apart": {"Core.save"}, "by_a_text": {"Core.save"},
        "table": {"check", "Core.make"},
    }  # fmt: skip


_NAMED_TYPES = {
    "own.ts": """export class Repo<T> { from(): number { return 1 } }
export class Other { from() { return 2 } save() { return 1 } }
export interface Entity { check(): boolean }
export class User implements Entity { check() { return true } }
export function createStore(): Repo<string> { return new Repo<string>() }
export function makeBus() { return { emit() { return 1 } } }
export function same<T extends Entity>(x: T): T { return x }
export const shared = createStore()
export type Db = Repo<number>
export type Maybe<T> = T | null
export type Pick1<T, F = Other> = [T] extends [string] ? Maybe<F> : [T] extends [number] ? F : never
export type Shop = { db: Db; bus: ReturnType<typeof makeBus> }
""",
    "use.ts": """import type { Db, Entity, Maybe, Pick1, Shop } from "./own"
import { createStore, makeBus, Other, Repo, same, shared, User } from "./own"
export function alias(db: Db) { return db.from() }
export function alias_of_union(db: Maybe<Db>) { return db!.from() }
export function branches(x: Pick1<string>) { return x!.save() }
export function argument(x: Pick1<string, Repo<1>>) { return x!.from() }
export function both_of_one(x: Repo<1> | Repo<2>) { return x.from() }
export function either(x: Repo<1> | Other) { return x.from() }
export function returned(s: ReturnType<typeof createStore>) { return s.from() }
export function returned_object(b: ReturnType<typeof makeBus>) { return b.emit() }
export function type_of(x: typeof shared) { return x.from() }
export function instance(x: InstanceType<typeof Other>) { return x.save() }
export function utility(x: Readonly<Partial<Other>>) { return x.save?.() }
export async function awaited(x: Awaited<Promise<Other>>) { return x.save() }
export function fields(s: Shop) { return s.db.from() }
export function bound<T extends Entity>(x: T) { return x.check() }
export function each_call_decides() { return same(new User()).check() }
export function own_name<Db extends Entity>(x: Db) { return x.check() }
""",
}


def test_a_name_for_a_type_leads_to_the_methods_of_that_type(tmp_path: Path) -> None:
    """``type Db = Repo<number>``, a union, both ends of a conditional type, ``typeof``, ``ReturnType`` and its like."""
    found: dict[str, set[tuple[str, bool]]] = {}
    for e in build_graph(tmp_path, _NAMED_TYPES).iter_edges():
        caller, target = e.source_id.split(":")[1], e.target_id.split(":")[1]
        if e.type == EdgeType.CALLS and e.source_id.startswith("use.ts:") and target.partition(".")[2]:
            found.setdefault(caller, set()).add((target, e.confidence >= 0.7))
    repo, save, check = {("Repo.from", True)}, {("Other.save", True)}, {("Entity.check", True)}
    assert found == {
        "alias": repo, "alias_of_union": repo, "argument": repo, "both_of_one": repo, "returned": repo, "type_of": repo, "fields": repo,
        "branches": save, "instance": save, "utility": save, "awaited": save,
        "either": {("Repo.from", False), ("Other.from", False)},
        "returned_object": {("makeBus.emit", True)},
        "bound": check, "own_name": check, "each_call_decides": {("User.check", True)},
    }  # fmt: skip


_THEMSELVES = {
    "own.ts": """export class Leaf { grow() { return 1 } }
export class Twig { grow() { return 2 } }
export type Maybe<T> = T | null
export type List<T> = T[]
export type End<T> = T extends 0 ? End<1> : T extends 1 ? End<[T]> : Leaf
export type Tree = Leaf | Tree[]
export type Nil = null
export type Loop = Loop | Leaf
export type Either<T> = T | Promise<T>
""",
    "use.ts": """import type { Either, End, Leaf, List, Loop, Maybe, Nil, Tree, Twig } from "./own"
export function one_end(x: End<0>) { x.grow() }
export function maybe_in_maybe(x: Maybe<Maybe<Maybe<Maybe<Leaf>>>>) { x!.grow() }
export function no_value_by_name(x: Leaf | Nil) { x!.grow() }
export function list_of_lists(x: List<List<List<Leaf>>>) { x[0][0][0].grow() }
export function names_itself(x: Loop) { x.grow() }
export async function promise_of_promise(x: Awaited<Promise<Promise<Leaf>>>) { x.grow() }
export function two_uses(x: Maybe<Leaf> | Maybe<Twig>) { x!.grow() }
export function apart(x: Maybe<Leaf> | Maybe<Twig>[]) { x.grow() }
export function lists_of_both(x: Leaf[] | List<Twig>) { for (const one of x) one.grow() }
export function awaited_union(x: Awaited<Promise<Leaf> | Twig>) { x.grow() }
export function tree(x: Tree) { x.grow() }
export function each_other<T extends U, U extends T>(x: T) { x.grow() }
export function what_other_returns(): ReturnType<typeof what_first_returns> { return what_first_returns() }
export function what_first_returns(): ReturnType<typeof what_other_returns> { return what_other_returns() }
export function after(x: ReturnType<typeof what_first_returns>) { x.grow() }
""",
}


def test_a_type_that_names_itself_or_one_name_twice_is_read_to_its_ends(tmp_path: Path) -> None:
    """What a type adds to itself is nothing new, and one name used twice stands for both; the build ends for each of them."""
    found: dict[str, set[tuple[str, bool]]] = {}
    for e in build_graph(tmp_path, _THEMSELVES).iter_edges():
        if e.type == EdgeType.CALLS and e.target_id.startswith("own.ts:"):
            found.setdefault(e.source_id.split(":")[1], set()).add((e.target_id.split(":")[1].split(".")[0], e.confidence >= 0.7))
    leaf, both = {("Leaf", True)}, {("Leaf", False), ("Twig", False)}
    assert found == {
        "one_end": leaf, "maybe_in_maybe": leaf, "no_value_by_name": leaf, "list_of_lists": leaf, "names_itself": leaf,
        "promise_of_promise": leaf, "two_uses": both, "lists_of_both": both, "awaited_union": both,
        "tree": {("Leaf", False)}, "apart": {("Leaf", False)},
    }  # fmt: skip


@pytest.mark.parametrize("kind", ["branches", "containers"])
def test_a_type_costs_its_length_and_not_all_the_ways_through_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    """A type that names itself in twelve branches, and eight types that hold each other in lists, promises and maps."""
    branches = "type Deep<T, U> = " + "".join(f"T extends {i} ? Deep<{i + 1}, [T, U]> : " for i in range(12)) + "Leaf"
    rows = (f"T | Hold{(i + 1) % 8}<T>[] | Promise<Hold{(i + 3) % 8}<T>> | Map<string, Hold{(i + 5) % 8}<T>>" for i in range(8))
    containers = "\n".join(f"type Hold{i}<T> = {row}" for i, row in enumerate(rows))
    source, use = (branches, "Deep<0, 1>") if kind == "branches" else (containers, "Hold0<Leaf>")
    asked, real = [], TsCallTracer.class_named
    monkeypatch.setattr(TsCallTracer, "class_named", lambda self, m, ref: asked.append(ref) or real(self, m, ref))
    files = {"use.ts": f"class Leaf {{ grow() {{ return 1 }} }}\n{source}\nexport function use(x: {use}) {{ x.grow() }}\n"}
    assert _calls(tmp_path, files, "use.ts", sure=kind == "branches") == {"use": {"Leaf.grow"}}
    assert len(asked) < (100 if kind == "branches" else 10_000), len(asked)
def test_a_member_with_a_name_in_quotes_and_one_of_a_readonly_type_are_symbols(tmp_path: Path) -> None:
    """``schema["~run"]()`` as valibot writes it, and ``const Node1: Factory = freeze(...)`` with ``type Factory = Readonly<{...}>``."""
    files = {
        "own.ts": """export interface Schema { '~run': (x: string) => number; "check"(x: number): boolean }
export type NodeFactory = Readonly<{ create(name: string): number; clone: (x: number) => number }>
function freeze<T>(x: T): Readonly<T> { return Object.freeze(x) }
export const Node1: NodeFactory = freeze<NodeFactory>({ create(name) { return 1 }, clone: (x) => x })
export class Kept { '~go'() { return 1 } ["stay"]() { return 2 } run = () => this['~go']() }
export const plain = { '~do'() { return 1 }, 'x-y': () => 2, run() { return plain['~do']() + plain["x-y"]() } }
export const byName: Record<string, Kept> = {}
""",
        "use.ts": """import { byName, type Schema, Node1, Kept, plain } from "./own"
export function quoted(s: Schema) { return s['~run']("a") }
export function plainly(s: Schema) { return s.check(1) }
export function factory() { return Node1.create("a") + Node1.clone(1) }
export function of_class(k: Kept) { return k['~go']() + k["stay"]() + k.stay() }
export function of_object() { return plain['~do']() }
export function by_index() { return byName["one"]["stay"]() }
export function not_known(k: Kept, name: "stay") { return k[name]() }
""",
    }
    calls = {k: v - {"freeze"} for k, v in _calls(tmp_path, files, "own.ts").items()}
    assert {k: v for k, v in calls.items() if v} == {
        "quoted": {"Schema.~run"},
        "plainly": {"Schema.check"},
        "factory": {"NodeFactory.create", "NodeFactory.clone"},
        "of_class": {"Kept.~go", "Kept.stay"},
        "of_object": {"plain.~do"},
        "by_index": {"Kept.stay"},
        "Kept.run": {"Kept.~go"},
        "plain.run": {"plain.~do", "plain.x-y"},
    }


def test_a_method_of_a_type_that_is_only_partly_known(tmp_path: Path) -> None:
    """A member that a conditional type makes a function, and one of ``A & T`` where nobody can say what ``T`` has."""
    files = {
        "own.ts": """import type { Gone } from "elsewhere"
type Sender<T> = T extends string ? (value: T) => number : () => number
export interface Sink { push: Sender<string> }
export interface Labelled { label(): string }
type Sku<T> = Labelled & { stock: number } & T
export function box<T>(x: T): Sku<T> & { valid: true } { return x as any }
export type Mixed = Labelled & Gone
""",
        "use.ts": """import { box, type Mixed, type Sink } from "./own"
export function store(s: Sink) { return s.push("blue") }
export function read() { return box(5).label() }
export function mixed(m: Mixed) { return m.label() }
""",
    }
    assert _calls(tmp_path / "sure", files, "own.ts") == {"store": {"Sink.push"}, "read": {"box"}}
    assert _calls(tmp_path / "possible", files, "own.ts", sure=False) == {"read": {"Labelled.label"}, "mixed": {"Labelled.label"}}



def test_a_part_that_a_condition_decides_and_the_first_overload_that_fits(tmp_path: Path) -> None:
    """``Postage & (T extends number ? Heavy : Full)``: both ends are known, so who has ``price`` is, too."""
    files = {
        "own.ts": """export interface Postage { price(): number }
export interface Heavy { weigh(): number }
export interface Full { fill(): number }
type Ticket<T> = Postage & (T extends number ? Heavy : Full)
type Twice<T> = Postage & (T extends number ? Postage : { price(): number })
export function wrap<T>(x: T): Ticket<T>
export function wrap(x: unknown): unknown
export function wrap(x: unknown): any { return x }
export function pick(x: string): Heavy
export function pick(x: number): Full
export function pick(x: any): any { return x }
export function pair<T>(a: T, b: T): Heavy
export function pair(a: unknown, b: unknown): Full
export function pair(a: any, b: any): any { return a }
export function twice<T>(x: T): Twice<T> { return x as any }
""",
        "use.ts": """import { pair, pick, twice, wrap } from "./own"
export function part() { return wrap(2).price() }
export function end() { return wrap(2).weigh() }
export function literal() { return pick("a").weigh() + pick(1).fill() }
export function not_seen(n: number) { return pick(n).fill() }
export function one_type_for_two(n: number) { return pair(n, "a").fill() }
export function both() { return twice(1).price() }
""",
    }
    functions = {"wrap", "pick", "pair", "twice"}
    sure, possible = (_calls(tmp_path / str(s), files, "own.ts", sure=s) for s in (True, False))
    assert {k: v - functions for k, v in sure.items() if v - functions} == {
        "part": {"Postage.price"}, "end": {"Heavy.weigh"}, "literal": {"Heavy.weigh", "Full.fill"},
        "not_seen": {"Full.fill"}, "one_type_for_two": {"Full.fill"},  # Heavy has none
    }  # fmt: skip
    assert possible == {"both": {"Postage.price"}}


def test_a_call_on_one_of_several_types_goes_to_the_one_that_has_the_member(tmp_path: Path) -> None:
    files = {
        "own.ts": """export interface Cart { price(): number }
export interface Blue { dye(): number }
export interface Red { dry(): string }
type Order<T> = Cart & (T extends string ? { code: T } : { count: number })
export function checkout<T>(...args: T extends never ? [string] : []): void
export function checkout<T>(item: T): Order<T>
export function checkout(...items: unknown[]): unknown { return items[0] }
export function mix<T>(p: T): T extends string ? Blue : Red
export function mix(p: unknown): unknown { return p }
export interface Box<T> { item: T }
type Inner<T> = T extends Box<infer U> ? U : never
export type Held = Inner<Box<Cart>>
export type Same = Cart extends infer U ? U : never
export type Of<T> = T extends readonly (infer U)[] ? U : never
export type Second<T> = T extends [unknown, infer U] ? U : never
export type Deep<T> = T extends Box<infer U> ? Deep<U> : T
export type Both = Blue | (Red & { dye(): number })
""",
        "use.ts": """import { type Blue, type Both, type Box, type Cart, type Deep, type Held, type Of, type Red, type Same, type Second } from "./own"
import { checkout, mix } from "./own"
export function nothing_first() { return checkout("a").price() }
export function told() { return checkout<number>(7).price() }
export function one_end() { return mix("blue").dye() }
export function kept() { const b = mix("blue"); return b.dye() }
export function narrowed(x: Blue | Red) { return "dye" in x ? x.dye() : x.dry() }
export function inferred(x: Held) { return x.price() }
export function itself(x: Same) { return x.price() }
export function element(x: Of<Array<Cart>>) { return x.price() }
export function second(x: Second<[Blue, Cart]>) { return x.price() }
export function deep(x: Deep<Box<Box<Cart>>>) { return x.price() }
export function both(x: Both) { return x.dye() }
""",
    }
    sure, possible = (_calls(tmp_path / str(s), files, "own.ts", sure=s) for s in (True, False))
    cart, blue = {"Cart.price"}, {"Blue.dye"}
    assert {k: v - {"checkout", "mix"} for k, v in sure.items()} == {
        "nothing_first": cart, "told": cart, "one_end": blue, "kept": blue, "narrowed": {"Blue.dye", "Red.dry"}, "inferred": cart, "itself": cart,
        "element": cart, "second": cart,
    }  # fmt: skip
    assert possible == {"both": blue, "deep": cart}  # whether a Cart is a Box is not asked




def test_typeof_names_what_is_known_where_it_is_written(tmp_path: Path) -> None:
    files = {
        "a.ts": """export class A { go() {} }
export class B { go() {} }
declare const some: any
const base = new B()
function make() { return new B() }
export function hidden() { const base = new A(); const next: typeof base = some; next.go() }
export function given(base: A) { let next: typeof base; next = some; next.go() }
export function outer() { const next: typeof base = some; next.go() }
export function copied() { const first = new A(); const next: typeof first = { ...first }; next.go() }
export function returned() { const make = () => new A(); const r: ReturnType<typeof make> = some; r.go() }
export function returnedOuter() { const r: ReturnType<typeof make> = some; r.go() }
export function instance() { class B { go() {} }; const r: InstanceType<typeof B> = some; r.go() }
export function circle() { let a: typeof b; let b: typeof a; a.go() }
""",
    }
    calls = _calls(tmp_path, files, "a.ts")
    assert {user: found for user, called in calls.items() if (found := called & {"A.go", "B.go"})} == {
        "hidden": {"A.go"},
        "given": {"A.go"},
        "outer": {"B.go"},
        "copied": {"A.go"},
        "returnedOuter": {"B.go"},
    }


def test_an_interface_has_the_methods_of_a_generic_one_that_it_extends(tmp_path: Path) -> None:
    files = {
        "base.ts": """export interface Base<T> { run(x: string): T; "~run"(x: string): T }
export interface Plain { run(x: string): void }
export interface Other { stop(): void }
""",
        "a.ts": """import type { Base, Other } from "./base"
interface Near<T> { go(x: string): T }
interface Loose extends Base<string> {}
interface Mid<T> extends Base<T> {}
interface Low extends Mid<string> {}
interface Own extends Base<string> { run(x: string): string }
interface Here extends Near<string> {}
interface Part extends Omit<Base<string>, "run"> {}
interface Picked extends Pick<Base<string>, "run"> {}
interface Half extends Partial<Base<string>> {}
interface Fixed extends Readonly<Base<string>> {}
interface Twice extends Omit<Base<string>, "~run"> {}
interface Twice extends Other {}
interface Again extends Other {}
interface Again extends Partial<Base<string>> {}
export function far(s: Loose) { s.run("x") }
export function quoted(s: Loose) { s["~run"]("x") }
export function through(s: Low) { s.run("x") }
export function own(s: Own) { s.run("x") }
export function here(s: Here) { s.go("x") }
export function part(s: Part) { s.run("x") }
export function kept(s: Part) { s["~run"]("x") }
export function picked(s: Picked) { s.run("x") }
export function unpicked(s: Picked) { s["~run"]("x") }
export function half(s: Half) { s.run?.("x") }
export function fixed(s: Fixed) { s.run("x") }
export function twice(s: Twice) { s.run("x"); s.stop() }
export function again(s: Again) { s.stop(); s.run?.("x") }
""",
        "b.ts": """import type * as ns from "./base"
interface Base<T> { run(x: string): T }
interface Plain { run(x: string): void }
interface Spaced extends ns.Base<string> {}
interface Simple extends ns.Plain {}
export function spaced(s: Spaced) { s.run("x") }
export function simple(s: Simple) { s.run("x") }
""",
    }
    sure = {of: _calls(tmp_path / of, files, of) for of in files}
    assert sure == {
        "base.ts": {
            **{name: {"Base.run"} for name in ("far", "through", "spaced", "picked", "half", "fixed")},
            **{name: {"Base.~run"} for name in ("quoted", "kept")},
            **{name: {"Base.run", "Other.stop"} for name in ("twice", "again")},  # declared twice, over a part of Base and over Other
            "simple": {"Plain.run"},
        },
        "a.ts": {"own": {"Own.run"}, "here": {"Near.go"}},
        "b.ts": {},
    }
    assert [_calls(tmp_path / f"possible-{of}", files, of, sure=False) for of in files] == [{}, {}, {}]


@pytest.mark.parametrize("bases", ["Other", "Other, Far", "Named<Dog>", "Partial<Named<Dog>>", 'Omit<Named<Dog>, "kind">', "Missing<Dog>", "Short", "Named<Dog>, Other"])
def test_an_index_signature_counts_whatever_the_interface_extends(tmp_path: Path, bases: str) -> None:
    files = {
        "dog.ts": """export class Dog { bark() {} }
export class Cat { bark() {} }
export interface Named<T> { first: T; kind: string }
export interface Other { stop(): void }
export interface Far { near: string }
export type Short = Partial<Named<Dog>>
""",
        "a.ts": f"""import {{ Dog, Cat }} from "./dog"
import type {{ Named, Other, Far, Short }} from "./dog"
import type {{ Missing }} from "elsewhere"
interface Dogs extends {bases} {{ [id: string]: Dog }}
interface HasPet {{ pet: Cat }}
interface Heard extends {bases} {{ [id: string]: (dog: Dog) => void }}
export function by_key(dogs: Dogs, id: string) {{ dogs[id].bark() }}
export function by_name(dogs: Dogs) {{ dogs.rex.bark() }}
export function either(dogs: Dogs | HasPet) {{ dogs.pet.bark() }}
export const heard: Heard = {{ rex: (dog) => {{ dog.bark() }} }}
""",
    }
    assert _calls(tmp_path / "sure", files, "dog.ts") == {name: {"Dog.bark"} for name in ("by_key", "by_name", "heard.rex")}
    assert _calls(tmp_path / "possible", files, "dog.ts", sure=False) == {"either": {"Cat.bark"}}  # for a Dogs it is a Dog


@pytest.mark.parametrize(
    "without_run",
    [
        'Omit<Shop<string>, "run">',
        'Partial<Omit<Shop<string>, "run">>',
        'Omit<Readonly<Shop<string>>, "run">',
        'Readonly<Pick<Shop<string>, "load">>',
        "Rest",
        "Partial<Rest>",
        'Without<Shop<string>, "run">',
        "Without<Shop<string>>",
        "Omit<Shop<string>, Keys>",
        "Partial<Omit<Shop<string>, keyof Runner>>",
    ],
)
def test_a_member_that_a_type_leaves_out_is_not_that_of_its_base(tmp_path: Path, without_run: str) -> None:
    files = {
        "shop.ts": """export interface Shop<T> { run(): T; load(): T }
export interface Runner { run(): void }
export type Keys = "run" | "walk"
export type Rest = Omit<Shop<string>, "run">
export type Without<T, K = "run"> = Omit<T, K>
""",
        "a.ts": f"""import type {{ Shop, Runner, Keys, Rest, Without }} from "./shop"
interface Till extends {without_run} {{}}
export class Mine implements Till {{ run() {{}} load() {{ return "" }} }}
export function load(till: Till) {{ till.load() }}
""",
    }
    graph = build_graph(tmp_path, files)
    places = {(e.source_id.split(":")[1], e.target_id.split(":")[1]) for e in graph.get_edges() if e.type == EdgeType.IMPLEMENTS}
    assert places == {("Mine", "Till"), ("Mine.load", "Shop.load")}
    calls = {(e.source_id.split(":")[1], e.target_id.split(":")[1]) for e in graph.get_edges() if e.type == EdgeType.CALLS}
    assert calls == {("load", "Shop.load")}


@pytest.mark.parametrize(
    ("code", "called"),
    [
        ("(x: Loud) { if (x instanceof Dog) x.loud() }", {"Loud.loud"}),
        ("(x: Loud | Cat) { if (x instanceof Dog) x.loud(); else x.purr() }", {"Loud.loud", "Cat.purr"}),
        ("(x: Loud | Cat) { return x instanceof Dog ? x.loud() : x.purr() }", {"Loud.loud", "Cat.purr"}),
        ("(x: Loud | Cat) { if (!(x instanceof Dog)) return x.purr(); x.loud(); x.bark() }", {"Loud.loud", "Cat.purr", "Dog.bark"}),
        ("(x: Louder | Cat) { if (x instanceof Dog) { x.louder(); x.loud(); x.bark() } }", {"Louder.louder", "Loud.loud", "Dog.bark"}),
        ("(x: Two | Cat) { if (x instanceof Dog) x.two(); else x.purr() }", {"Two.two", "Cat.purr"}),  # the second of two bases
        ("(x: Told | Cat) { if (x instanceof Kennel) x.told(); else x.purr() }", {"Told.told", "Cat.purr"}),  # a generic one
        ("(x: Both | Cat) { if (x instanceof Dog) x.name(); else x.purr() }", {"Named.name", "Cat.purr"}),  # a part of ``A & B``
        ("(x: Either | Cat) { if (x instanceof Dog) x.name(); else x.purr() }", {"Named.name", "Cat.purr"}),  # each end of a part is one
        ("(x: Named | Loud) { if (x instanceof Dog) x.loud(); else x.name() }", {"Loud.loud", "Named.name"}),
        ("(x: Loud) { if (x instanceof Pup) x.yap() }", {"Pup.yap"}),
        ('(x: Some | Cat) { if (x instanceof Dog) return; if ("some" in x) x.some() }', {"Some.some"}),  # ``Partial<Dog>`` is no Dog
        ('(x: Fixed | Cat) { if (x instanceof Dog) return; if ("fixed" in x) x.fixed() }', {"Fixed.fixed"}),
        ('(x: Made<Partial<Dog>> | Cat) { if (x instanceof Dog) return; if ("more" in x) x.more() }', {"More.more"}),
        ("(x: Real | Cat) { if (x instanceof Dog) x.real(); else x.purr() }", {"Real.real", "Cat.purr"}),
        ("(x: Round) { if (x instanceof Dog) x.bark() }", {"Dog.bark"}),  # it stands on itself, which is no program, and the search ends
    ],
)
def test_an_interface_over_a_class_is_one_of_it(tmp_path: Path, code: str, called: set[str]) -> None:
    """What ``instanceof`` leaves of a type asks every base of an interface, and every part of ``A & B``."""
    files = {
        "dog.ts": """export class Dog { bark() {} }
export class Pup extends Dog { yap() {} }
export class Cat { purr() {} }
export class Kennel<T> { first?: T }
export interface Named { name(): void }
export interface Loud extends Dog { loud(): void }
export interface Louder extends Loud { louder(): void }
export interface Two extends Named, Dog { two(): void }
export interface Told extends Kennel<Dog> { told(): void }
export type Both = Named & Dog
export type Either = Named & (Dog | Pup)
export interface Some extends Partial<Dog> { some(): void }
type Still<T> = Readonly<T>
export interface More { more(): void }
export type Made<T> = T & More
export interface Fixed extends Still<Dog> { fixed(): void }
export interface Real extends NonNullable<Dog> { real(): void }
export interface Round extends Turn { round(): void }
export interface Turn extends Round { turn(): void }
""",
        "a.ts": f"""import {{ Dog, Pup, Cat, Kennel }} from "./dog"
import type {{ Named, Loud, Louder, Two, Told, Both, Either, Some, Fixed, Made, Real, Round }} from "./dog"
export function f{code}
""",
    }
    assert _calls(tmp_path, files, "dog.ts") == {"f": called}


@pytest.mark.parametrize(
    ("value", "called"),
    [
        ("Disc", {"Circle.draw"}),
        ("OwnDisc", {"OwnDisc.draw"}),  # what is called is that of the value, as with a class
        ("Two", set()),  # the first of several bases that has it need not be the one that is written
        ("OfGen", {"Gen.draw"}),
        ("Disc | null", {"Circle.draw"}),
        ("Disc | Square", set()),  # it can be both
    ],
)
def test_an_interface_in_a_variable_of_several_types_stays_what_it_is(tmp_path: Path, value: str, called: set[str]) -> None:
    files = {
        "a.ts": f"""interface Circle {{ draw(): void; r: number }}
interface Square {{ draw(): void; s: number }}
interface Disc extends Circle {{ flat(): void }}
interface OwnDisc extends Circle {{ draw(): void; flat(): void }}
interface Two extends Other, Circle {{ flat(): void }}
interface Other {{ draw(): void }}
interface Gen<T> {{ draw(): void; g: T }}
interface OfGen extends Gen<string> {{ flat(): void }}
type Written = Circle | Square | Gen<string> | null
declare function isFlat(x: any): x is {{ flat(): void }}
export function made(v: {value}) {{ const x: Written = v; x!.draw() }}
export function put(v: {value}) {{ let x: Written; x = v; x!.draw() }}
export function asked(v: {value}) {{ const x: Written = v; if (isFlat(x)) x.flat() }}
""",
    }
    drawn = {"made": called, "put": called} if called else {}
    own = {"asked": {f"{value.partition(' ')[0]}.flat"}} if value != "Two" else {}  # what it has itself is not forgotten
    assert _calls(tmp_path, files, "a.ts") == {**drawn, **own}


@pytest.mark.parametrize(
    ("holds", "called"),
    [
        ("A & { [id: string]: (d: Dog) => void }", {"Cat.bark"}),
        ("A & B & { [id: string]: (d: Dog) => void }", None),  # both say what ``on`` is, and that is not the index signature
        ("{ [id: string]: (d: Dog) => void } & B & A", None),
        ("C & { [id: string]: (d: Dog) => void }", {"Dog.bark"}),
        ("C & D & { [id: string]: (d: Dog) => void }", {"Dog.bark"}),
        ("Away & { [id: string]: (d: Dog) => void }", None),  # nobody can say whether a type from outside has an ``on``
    ],
)
def test_an_index_signature_is_for_names_that_no_part_has(tmp_path: Path, holds: str, called: set[str] | None) -> None:
    files = {
        "a.ts": f"""import type {{ Away }} from "away"
class Dog {{ bark() {{}} }}
class Cat {{ bark() {{}} }}
interface A {{ on: (c: Cat) => void }}
interface B {{ on: (c: Cat) => void }}
interface C {{ off: (c: Cat) => void }}
interface D {{ off: (c: Cat) => void }}
type Heard = {holds}
export const heard: Heard = {{ on: (d) => {{ d.bark() }} }}
export const deep: {{ pet: Heard }} = {{ pet: {{ on(d) {{ d.bark() }} }} }}
""",
    }
    assert set().union(*_calls(tmp_path, files, "a.ts").values()) == (called or set())


@pytest.mark.parametrize("table", ["Plain", "Below", "Of<Dog>", "A & B & Plain", "{ [id: string]: (d: Dog) => void }"])
def test_what_is_put_into_a_table_by_a_key_has_the_type_of_its_entries(tmp_path: Path, table: str) -> None:
    """``table[key] = ..`` asks for an entry without a name, which no part has."""
    code = f"""class Dog {{ bark() {{}} }}
interface A {{ on: () => void }}
interface B {{ on: () => void }}
interface Plain {{ [id: string]: (d: Dog) => void }}
interface Below extends Plain {{}}
interface Of<T> extends A {{ [id: string]: (d: Dog) => void }}
export function put(table: {table}, key: string) {{ table[key] = (d) => {{ d.bark() }} }}
"""
    assert set().union(*_calls(tmp_path, {"a.ts": code}, "a.ts").values()) == {"Dog.bark"}


def test_an_interface_that_leaves_out_its_own_names_ends(tmp_path: Path) -> None:
    code = """interface Shop<T> { run(): T }
interface Till extends Omit<Shop<string>, keyof Till> { go(): void }
type Round<T> = Partial<Round<T>>
interface Loop extends Round<string> { go(): void }
export function go(till: Till, loop: Loop) { till.go(); loop.go(); till.run(); loop.run() }
"""
    assert _calls(tmp_path, {"a.ts": code}, "a.ts")["go"] >= {"Till.go", "Loop.go"}


def test_a_link_is_certain_only_where_no_other_one_can_be_meant(tmp_path: Path) -> None:
    files = {
        "a.ts": """import type { Away } from "elsewhere"
export class A { send() {} }
export class B { go() {} }
export class Far extends Away {}
export class Untyped { send }
interface Any { [name: string]: () => void }
interface Twice { ok: true }
interface Twice { send(): void }
class Base { base() {} }
class Both extends Base { own() {} }
interface Both extends Twice { more(): void }
export function narrowed(x: A | B) { if ("send" in x) x.send() }
export function far(x: A | Far) { x.send() }
export function untyped(x: A | Untyped) { x.send() }
export function index(x: A | Any) { x.send() }
export function twice(x: A | Twice) { x.send() }
export function merged(x: Twice, y: Both) { x.send(); y.base(); y.own(); y.more() }
export function near(quick: boolean) {
  const walk = (to: string) => {}
  const ride = (to: string) => {}
  const go = (way: typeof walk) => { way("a") }
  const apply = (way: typeof walk) => { way.apply(null, ["a"]) }
  go(quick ? walk : ride)
}
export function one(to: string) {}
export function two(to: string) {}
export function same() { const run: typeof two = one; run("a") }
export function make() { return new A() }
export function handed(run: typeof one) { run("a") }
export function applied(run: typeof one) { run.apply(null, ["a"]) }
export function taken({ run }: { run: typeof one }) { run("a") }
export function returned(x: ReturnType<typeof make>) { x.send() }
handed(two)
""",
    }
    sure, possible = (_calls(tmp_path / str(s), files, "a.ts", sure=s) for s in (True, False))
    assert sure == {
        "narrowed": {"A.send"},
        "merged": {"Twice.send", "Base.base", "Both.own", "Both.more"},
        "near": {"near.go"},
        "same": {"one"},  # the value says it, not a type that one like it has
        "make": {"A"},
        "returned": {"A.send"},
        "a.ts": {"handed"},
    }
    assert possible == {
        "far": {"A.send"},
        "untyped": {"A.send"},
        "index": {"A.send"},
        "twice": {"A.send", "Twice.send"},
        "near.go": {"near.walk"},  # ``typeof walk`` is the type of ride as well
        "near.apply": {"near.walk"},
        **{name: {"one"} for name in ("handed", "applied", "taken")},  # and that of one is the type of two
    }


@pytest.mark.parametrize("name", ["a.js", "a.ts"])
def test_the_items_of_a_list_that_is_written_on_the_spot_have_a_type(tmp_path: Path, name: str) -> None:
    code = """class Shop { save() {} }
class Order { save() {} }
const all = new Map([["a", new Shop()]])
function shops() { return new Shop() }
function written() { return [shops()].map((s) => s.save()) }
function joined() { return [...[new Shop()], new Shop()].map((s) => s.save()) }
function loop() { for (const s of [new Order()]) s.save() }
function at() { return [new Order()][0].save() }
function two() { return [new Shop(), new Order()].map((s) => s.save()) }
function pushed() { const l = [new Shop()]; l.push(new Order()); return l.map((s) => s.save()) }
"""
    if name == "a.ts":
        code += "function values(of: Map<string, Shop>) { return [...of.values()].map((s) => s.save()) }\n"
    sure, possible = (
        {k: {u for u in v if u.endswith(".save")} for k, v in _calls(tmp_path / str(s), {name: code}, name, sure=s).items()} for s in (True, False)
    )
    shop = {k: {"Shop.save"} for k in ("written", "joined", *(("values",) if name == "a.ts" else ()))}
    assert {k: v for k, v in sure.items() if v} == {**shop, "loop": {"Order.save"}, "at": {"Order.save"}}
    assert possible == {"two": {"Shop.save", "Order.save"}, "pushed": {"Shop.save", "Order.save"}}


@pytest.mark.parametrize(
    "loop", ["for (const { n = make() } of all)", "for (let [n = make()] of all)", "for (const { n: { m = make() } } of all)"]
)
def test_a_default_value_in_the_pattern_of_a_loop_is_called(tmp_path: Path, loop: str) -> None:
    code = f"function make() {{ return 1 }}\nexport function run(all: any[]) {{ {loop} {{}} }}\n"
    assert _calls(tmp_path, {"a.ts": code}, "a.ts") == {"run": {"make"}}


def test_a_loop_binds_the_parts_of_its_item(tmp_path: Path) -> None:
    code = """class Chunk { finish() {} }
class Key { finish() {} }
export function objectLoop(chunks: { chunk: Chunk }[]) {
  for (const { chunk: item } of chunks) item.finish();
}
export function mapLoop(chunks: Map<Key, Chunk>) {
  for (const [key, chunk] of chunks) { key.finish(); chunk.finish(); }
}
export function tupleLoop(chunks: [string, Chunk][]) {
  for (const [, chunk] of chunks) chunk.finish();
}
export function trackWrite(chunks: Map<Key, Chunk>) {
  for (let [, chunk] of chunks) {
    chunk.finish();
    chunk = new Key();
    chunk.finish();
  }
}
export function wholeEntry(chunks: Map<Key, Chunk>) {
  for (const entry of chunks) {
    entry.finish();
    entry[1].finish();
  }
}
export function record(chunks: Record<string, Chunk>) {
  for (const entry of chunks) entry.finish();
}
export function arrayLoop(chunks: Chunk[]) {
  for (const chunk of chunks) chunk.finish();
}
export function shadow(chunks: [string, Chunk][]) {
  for (const [, chunk] of chunks) { const chunk = new Key(); chunk.finish(); }
}
"""
    graph = build_graph(tmp_path, {"a.ts": code})
    found = {
        (edge.source_id.split(":")[1], edge.target_id.split(":")[1], (edge.metadata or {}).get("call_line"))
        for edge in graph.get_edges(EdgeType.CALLS)
        if edge.target_id.endswith(".finish:Method")
    }
    assert found == {
        ("objectLoop", "Chunk.finish", 4),
        ("mapLoop", "Key.finish", 7),
        ("mapLoop", "Chunk.finish", 7),
        ("tupleLoop", "Chunk.finish", 10),
        ("trackWrite", "Chunk.finish", 14),
        ("trackWrite", "Key.finish", 16),
        ("wholeEntry", "Chunk.finish", 22),
        ("arrayLoop", "Chunk.finish", 29),
        ("shadow", "Key.finish", 32),
    }


def test_a_loop_preserves_an_asserted_iterable_type(tmp_path: Path) -> None:
    heads = {
        "arrayCast": ("const item", "[unknownItem()] as Chunk[]"),
        "aliasCast": ("const item", "([unknownItem()] as Chunks)"),
        "readonlyCast": ("const item", "[unknownItem()] as readonly Chunk[]"),
        "genericCast": ("const item", "[unknownItem()] as Array<Chunk>"),
        "doubleCast": ("const item", "[unknownItem()] as unknown as Chunk[]"),
        "angleCast": ("const item", "<Chunk[]>[unknownItem()]"),
        "emptyCast": ("const item", "[] as Chunk[]"),
        "typeofCast": ("const item", "[unknownItem()] as (typeof sample)[]"),
        "tupleCast": ("const [, item]", "[[unknownItem(), unknownItem()]] as [string, Chunk][]"),
        "fieldCast": ("const { chunk: item }", "[unknownItem()] as { chunk: Chunk }[]"),
        "constList": ("const item", "[new Chunk()] as const"),
        "nonnullList": ("const item", "[new Chunk()]!"),
    }
    code = """class Chunk { value = 1; finish() {} }
declare function unknownItem(): any;
const sample = new Chunk();
type Chunks = Chunk[];
"""
    code += "\n".join(
        f"export function {name}() {{ for ({binding} of {values}) {{ item.finish(); item.value; }} }}"
        for name, (binding, values) in heads.items()
    )
    graph = build_graph(tmp_path, {"a.ts": code})
    for edge_type, member in ((EdgeType.CALLS, "finish"), (EdgeType.READS, "value")):
        assert {
            edge.source_id.split(":")[1]
            for edge in graph.get_edges(edge_type)
            if edge.target_id.split(":")[1] == f"Chunk.{member}" and edge.confidence > 0.6
        } == heads.keys()


def test_a_loop_assignment_tracks_the_callable_in_its_entry(tmp_path: Path) -> None:
    code = """export function later() { return 1 }
export let run = () => 0;
export function forward(items: Map<string, typeof later>) {
  for ([, run] of items) run();
}
"""
    graph = build_graph(tmp_path, {"a.ts": code})
    assert "a.ts:later:Function" in {
        edge.target_id for edge in graph.get_edges(EdgeType.CALLS, source_id="a.ts:forward:Function")
    }


@pytest.mark.parametrize(
    "signature, body",
    [
        ("items: [Chunk, Chunk]", "items.map(chunk => chunk.finish());"),
        ("items: [Chunk, Chunk]", "items.forEach(chunk => chunk.finish());"),
        ("items: [Chunk, Chunk]", "const copied = [...items]; copied[0].finish();"),
        ("[, chunk]: [string, Chunk]", "chunk.finish();"),
    ],
    ids=["map", "forEach", "spread", "parameter-pattern"],
)
def test_a_tuple_still_supplies_its_items_to_other_array_uses(tmp_path: Path, signature: str, body: str) -> None:
    code = f"class Chunk {{ finish() {{}} }}\nexport function use({signature}) {{ {body} }}\n"
    assert _calls(tmp_path, {"a.ts": code}, "a.ts") == {"use": {"Chunk.finish"}}


@pytest.mark.parametrize("keyword", ["const", "let", "export const"])
def test_a_pattern_with_a_written_type_at_the_top_of_a_file(tmp_path: Path, keyword: str) -> None:
    code = f"""class Shop {{ save() {{}} }}
{keyword} {{ shop, other: named }}: {{ shop: Shop; other: Shop }} = JSON.parse("")
export function one() {{ shop.save() }}
export function two() {{ named.save() }}
"""
    assert _calls(tmp_path, {"a.ts": code}, "a.ts") == {"one": {"Shop.save"}, "two": {"Shop.save"}}


def test_a_constant_that_a_call_made_is_called_and_so_is_the_function_that_it_holds(tmp_path: Path) -> None:
    files = {
        "make.ts": """export function throttle(fn: any) { const ret = () => { fn() }; return ret }
export const draw_later = throttle(() => {})
export const book = { seal() {} }
export const seal = book.seal
""",
        "use.tsx": """import { draw_later, seal } from "./make"
export function use() { draw_later(); seal() }
const wrap = (name: string) => { const Inner = () => <b/>; return Inner }
export const Dialog = wrap("d")
export const Page = () => <Dialog />
""",
    }
    links = {
        (e.source_id.split(":")[1], e.type, e.target_id.split(":")[1])
        for e in build_graph(tmp_path, files).iter_edges()
        if e.source_id.split(":")[1] in ("use", "Page") and e.type in (EdgeType.CALLS, EdgeType.RENDERS, EdgeType.REFERENCES)
    }
    assert links == {
        ("use", EdgeType.CALLS, "draw_later"),
        ("use", EdgeType.CALLS, "throttle.ret"),
        ("use", EdgeType.CALLS, "book.seal"),
        ("use", EdgeType.REFERENCES, "seal"),  # only another name of that function
        ("Page", EdgeType.RENDERS, "Dialog"),
        ("Page", EdgeType.RENDERS, "wrap.Inner"),
    }


@pytest.mark.parametrize(
    ("export", "imported"),
    [
        ("const value = make(); export { value }", "{ value }"),
        ("const base = make(); const value = base; export { base, value }", "{ value }"),
        ("const value = make(); export default value", "value"),
        ("const value = make(); export { value as default }", "value"),
    ],
)
def test_the_exported_constant_does_not_add_a_hop_to_its_builder(tmp_path: Path, export: str, imported: str) -> None:
    files = {
        "make.ts": f"export function make() {{ return 1 }}\n{export}",
        "use.ts": f'import {imported} from "./make"; export function use() {{ return value }}',
        "use.test.ts": 'import { use } from "./use"; test("reads the value", () => { expect(use()).toBe(1) })',
    }
    graph = build_graph(tmp_path, files)
    assert graph.get_node("make.ts:value:Constant") is not None
    runner = CliRunner()
    common = ["--repo", str(tmp_path / "repo"), "--db", str(tmp_path / "out" / "graph.db"), "--json"]
    callers = runner.invoke(cli, ["callers", "make.ts:value", *common], catch_exceptions=False)
    assert callers.exit_code == 0 and "use.ts" in callers.output, callers.output
    impact = runner.invoke(cli, ["impact", "make.ts:make", "--depth", "1", *common], catch_exceptions=False)
    assert impact.exit_code == 0, impact.output
    rows = [row for tier in json.loads(impact.output)["tiers"].values() for row in tier]
    assert any(row["id"] == "use.ts:use:Function" and row["depth"] == 1 and row["called_at"] for row in rows)
    selected = runner.invoke(cli, ["tests-for", "make.ts:make", *common], catch_exceptions=False)
    assert selected.exit_code == 0, selected.output
    chosen = json.loads(selected.output)["tests"]
    assert any(row["file"] == "use.test.ts" and row["depth"] == 2 for row in chosen), chosen


def test_namespace_class_uses_its_local_heritage_and_owns_its_method_calls(tmp_path: Path) -> None:
    graph = build_graph(
        tmp_path,
        {
            "order.ts": "export interface Order { id: number; sum(): number }\n",
            "paid.ts": (
                'import { Order } from "./order";\n'
                "function inside() {} function outside() {}\n"
                "export namespace Local { export interface Order { id: number } "
                "export class Paid implements Order { id = 1; total() { inside() } } } "
                "export class Paid { total() { outside() } }\n"
            ),
        },
    )
    assert not any(
        edge.source_id == "paid.ts:Local.Paid:Class" and edge.target_id == "order.ts:Order:Interface"
        for edge in graph.get_edges(edge_type=EdgeType.IMPLEMENTS)
    )
    calls = {
        (edge.source_id, edge.target_id) for edge in graph.get_edges(edge_type=EdgeType.CALLS)
        if edge.target_id in ("paid.ts:inside:Function", "paid.ts:outside:Function")
    }
    assert calls == {
        ("paid.ts:Local.Paid.total:Method", "paid.ts:inside:Function"),
        ("paid.ts:Paid.total:Method", "paid.ts:outside:Function"),
    }
