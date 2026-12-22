"""TS/JS in-body calls: binding table, export table, declared-type receivers (pipeline/languages/ts_calls.py)."""

from __future__ import annotations

import json
import subprocess
import textwrap
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.constants import EdgeType, NodeKind
from code_intel.graph_diff import load_graph
from pipeline.ts_import_resolver import _read_tsconfig, strip_jsonc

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
    assert calls[(RUN, "core/src/orders.ts:createOrderService:Function")][0] == "receiver_method"  # factory object
    assert calls[(CART + "Cart.constructor:Method", "core/src/removable.ts:Removable:Class")] == ("import_resolved", "super")
    assert all(e.confidence == 0.8 for e in built[3].iter_edges() if (e.metadata or {}).get("resolution_tier") == "receiver_method"
               and (e.metadata or {}).get("language") == "typescript")


def test_no_edge_for_locals_ambiguous_stars_any_or_third_party(built) -> None:
    calls = _call_edges(built[3])
    targets_from_run = {t for (s, t) in calls if s == RUN}
    assert not any(t.startswith(("core/src/a.ts", "core/src/b.ts")) for t in targets_from_run)  # two stars disagree
    assert (RUN, CART + "Product.code:Method") not in calls  # `any` receiver
    assert not any(s == "web/src/app.tsx:shadow:Function" for (s, _t) in calls)  # local shadows the import
    ids = {n.id for n in built[3].iter_nodes()}
    assert ("web/src/app.tsx:App:Component", "web/src/widget.tsx:Widget:Component") in calls  # aliased JSX import
    dangling = [e for e in built[3].iter_edges() if e.target_id not in ids]
    assert not dangling, dangling[:3]  # <Button /> from a library leaves no __unresolved__ edge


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
    pricing.write_text(pricing.read_text().replace("return discount(1)", "return rebate(discount(1))") + "\nexport function rebate(n: number): number {\n  return n\n}\n")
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
    _write(tmp_path, {
        "base.json": '{"compilerOptions": {"baseUrl": ".", "strict": true}}',
        "pkg/tsconfig.json": '{\n  "$schema": "https://x/y",\n  "extends": "../base.json",\n  "compilerOptions": {"strict": false},\n}',
    })
    read = _read_tsconfig(tmp_path, tmp_path / "pkg/tsconfig.json")
    assert read is not None and read["compilerOptions"] == {"baseUrl": ".", "strict": False}


def test_truth_scorer(tmp_path: Path, built) -> None:
    from eval.oracle.ts_truth import main, score

    _be, _fe, db, g = built
    rows = [
        {"caller_file": "packages/web/src/app.tsx", "caller_name": "run", "caller_line": "7",
         "callee_file": "packages/core/src/orders.ts", "callee_name": "makeCart", "callee_line": "10", "kind": "call"},
        {"caller_file": "packages/web/src/app.tsx", "caller_name": "run", "caller_line": "7",
         "callee_file": "packages/core/src/a.ts", "callee_name": "dup", "callee_line": "1", "kind": "call"},
    ]
    rep = score(g, rows, "frontend/")
    assert rep["fn_recall"]["hit"] == 1 and rep["fn_recall"]["n"] == 2
    truth = tmp_path / "t.tsv"
    cols = ["caller_file", "caller_name", "caller_line", "callee_file", "callee_name", "callee_line", "kind", "site_line"]
    truth.write_text("\t".join(cols) + "\n" + "\n".join("\t".join([*(r[c] for c in cols[:-1]), "1"]) for r in rows) + "\n")
    assert main(["--graph", str(db.parent), "--truth", str(truth)]) == 0



def test_truth_scorer_judges_only_edges_whose_caller_the_truth_covers() -> None:
    """With `--under`, the truth lists only the calls made from those packages, but it names callee files in other
    packages too. An edge between two of those callee files was judged anyway, and the truth has no row for it: on
    the held-out TanStack packages, query-core's internal calls scored as false positives (precision 0.35, really
    1.0). Precision must judge an edge only when its caller passes the scope the truth rows were filtered by."""
    from code_intel.graph import KnowledgeGraph
    from code_intel.models import Edge, Node
    from eval.oracle.ts_truth import score

    g = KnowledgeGraph()
    for path, name, line in (("web/src/app.ts", "run", 1), ("core/src/cart.ts", "total", 1), ("core/src/cart.ts", "tax", 5)):
        g.add_node(Node(id=f"frontend/{path}:{name}:Function", name=name, kind=NodeKind.FUNCTION,
                        file_path=f"frontend/{path}", start_line=line, end_line=line + 2))
    g.add_edge(Edge("frontend/web/src/app.ts:run:Function", "frontend/core/src/cart.ts:total:Function", EdgeType.CALLS))
    g.add_edge(Edge("frontend/core/src/cart.ts:total:Function", "frontend/core/src/cart.ts:tax:Function", EdgeType.CALLS))
    rows = [{"caller_file": "web/src/app.ts", "caller_name": "run", "caller_line": "2",
             "callee_file": "core/src/cart.ts", "callee_name": "total", "callee_line": "1", "kind": "call"},
            {"caller_file": "web/src/app.ts", "caller_name": "run", "caller_line": "2",
             "callee_file": "core/src/cart.ts", "callee_name": "tax", "callee_line": "5", "kind": "call"}]
    unscoped = score(g, rows, "frontend/")
    assert unscoped["fn_precision"]["hit"] == 1 and unscoped["fn_precision"]["n"] == 2  # core -> core judged
    scoped = score(g, rows, "frontend/", caller_scope=lambda p: p.startswith("web/"))
    assert scoped["fn_precision"]["hit"] == 1 and scoped["fn_precision"]["n"] == 1
    assert scoped["fn_recall"] == unscoped["fn_recall"]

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
    traced like any other, from a named function or, inside describe/it callbacks, from the File. Mocks stay out."""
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
    assert not [n for n in g.iter_nodes() if "__mocks__" in n.file_path]

    calls = {(e.source_id, e.target_id) for e in g.iter_edges() if e.type == EdgeType.CALLS}
    assert ("frontend/src/__tests__/cart.test.ts:sumOf:Function", "frontend/src/cart.ts:total:Function") in calls
    assert (test_file.id, "frontend/src/cart.ts:onlyTested:Function") in calls  # from inside it(() => ...)
    assert ("frontend/src/app.ts:checkout:Function", "frontend/src/cart.ts:total:Function") in calls

    status = {n.name: (n.metadata or {}).get("dead_status") for n in g.iter_nodes() if n.file_path == "frontend/src/cart.ts"}
    assert status["onlyTested"] != "dead"  # only a test calls it: alive, and impact lists the test
    assert status["unused"] == "dead"

    from eval.oracle.ts_truth import score_tests

    row = {"caller_file": "src/__tests__/cart.test.ts", "caller_name": "<module>", "caller_line": "0",
           "callee_file": "src/cart.ts", "kind": "call"}
    rows = [{**row, "callee_name": "onlyTested", "callee_line": "4"}, {**row, "callee_name": "total", "callee_line": "1"}]
    rep = score_tests(g, rows, "frontend/")
    assert (rep["test_recall"]["hit"], rep["test_recall"]["n"]) == (2, 2)
    assert (rep["test_precision"]["hit"], rep["test_precision"]["n"]) == (2, 2)
    assert rep["test_zero_caller"]["hit"] == 0
