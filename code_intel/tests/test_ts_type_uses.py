"""Who uses a type of a TypeScript project: each function, method, class, interface, alias and constant that names it."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.graph import one_for_each_pair, places_of
from code_intel.tests.differential import Repo, build, stored_db_diff
from code_intel.tests.graph_fixture import build_graph

TYPES = """export interface Item { id: string }
export type Mode = "a" | "b"
export class Files { all: Item[] = [] }
export enum Kind { One, Two }
export interface Options<T> { item: T; mode?: Mode }
export type Deep = { inner: Options<Item> }
export interface Store { load(kind: Kind): Item }
export const made = new Files()
"""
USE = """import type { Item, Mode, Options, Store } from "./types"
import { Files, Kind } from "./types"
import * as types from "./types"
export function take(item: Item, mode: Mode = "a"): Files { return new Files() }
export const held: Options<Item> = { item: { id: "1" } }
export class Panel implements Store {
  mode: Mode = "a"
  constructor(private files: Files) {}
  load(kind: Kind): Item { const x: types.Item = { id: "" }; return x as Item }
}
export function generic<T extends Item>(t: T) { return new Map<string, Mode>() }
export function guard(x: unknown): x is Item { return typeof x === "object" }
export function own<Item>(x: Item): Item { return x }
export function local() { interface Mode { a: string } const m: Mode = { a: "" }; return m }
export function queried(x: typeof types.made, y: InstanceType<typeof Files>) {}
export const arrow = (x: Options<Mode>) => x
export class Sub extends Files {}
export interface More extends Options<Item> { again: More }
export function outer() { return (x: Kind) => { const inner = (y: Mode) => y; return inner } }
"""


def test_whoever_names_a_type_uses_it(tmp_path: Path) -> None:
    graph = build_graph(tmp_path, {"types.ts": TYPES, "use.ts": USE})
    uses: dict[str, set[str]] = {}
    for e in graph.iter_edges():
        if e.type == EdgeType.USES_TYPE and not e.source_id.endswith(":File"):
            uses.setdefault(e.source_id.split(":")[1], set()).add(e.target_id.split(":")[1])
    assert uses == {
        "Files": {"Item"},
        "Options": {"Mode"},
        "Deep": {"Options", "Item"},
        "Store.load": {"Kind", "Item"},
        "take": {"Item", "Mode", "Files"},
        "held": {"Options", "Item"},
        "Panel": {"Store", "Mode"},
        "Panel.constructor": {"Files"},
        "Panel.load": {"Kind", "Item"},
        "generic": {"Item", "Mode"},
        "guard": {"Item"},
        "queried": {"made", "Files"},
        "arrow": {"Options", "Mode"},
        "Sub": {"Files"},
        "More": {"Options", "Item"},
        "outer": {"Kind"},
        "outer.inner": {"Mode"},
    }


def test_a_use_of_a_type_stands_where_its_name_is_written(tmp_path: Path) -> None:
    text = 'import * as t from "./types"\nexport function f(\n  "é": string, x: t.Item\n) {}\n'.replace('"é": string', "é: string")
    graph = build_graph(tmp_path, {"types.ts": TYPES, "use.ts": text})
    (use,) = [e for e in graph.iter_edges() if e.type == EdgeType.USES_TYPE and e.source_id == "use.ts:f:Function"]
    assert use.metadata["call_at"] == [3, text.split("\n")[2].index("Item")]


def test_every_use_of_a_type_has_its_place(tmp_path: Path) -> None:
    """Whoever renames ``Mail`` finds each line to change, also where one function names it three times."""
    lib = "export class Mail { a = 1 }\nexport interface Post { b: number }\n"
    use = """import {
  Mail,
} from "./lib"
import type { Post } from "./lib"

export function send(
  first: Mail,
  rest: Mail[],
): Mail {
  const again = first as Mail; const last: Mail = again
  return last
}
export function post(p: Post): Post { return p }
"""
    graph = build_graph(tmp_path, {"lib.ts": lib, "use.ts": use})
    stored, _, _ = one_for_each_pair(graph.iter_edges(), {n.id for n in graph.iter_nodes()})
    places = {(s, t): places_of(e.metadata) for (s, t, kind), e in stored.items() if kind == EdgeType.USES_TYPE and not s.endswith(":File")}
    assert places == {
        ("use.ts:send:Function", "lib.ts:Mail:Class"): [[7, 9], [8, 8], [9, 3], [10, 25], [10, 43]],
        ("use.ts:post:Function", "lib.ts:Post:Interface"): [[13, 24], [13, 31]],
    }


def test_a_type_and_a_constant_of_one_name_are_told_apart(tmp_path: Path) -> None:
    """``const Order = z.object(...)`` and ``type Order = z.infer<typeof Order>`` are the usual pair of a schema and its type."""
    order = "export const Order = { id: 1 }\nexport type Order = typeof Order\n"
    use = 'import { Order } from "./order"\nexport function f(x: Order) {}\nexport function g(x: typeof Order) {}\n'
    graph = build_graph(tmp_path, {"order.ts": order, "use.ts": use})
    assert {(e.source_id, e.target_id) for e in graph.iter_edges() if e.type == EdgeType.USES_TYPE} == {
        ("order.ts:Order:TypeAlias", "order.ts:Order:Constant"),
        ("use.ts:f:Function", "order.ts:Order:TypeAlias"),
        ("use.ts:g:Function", "order.ts:Order:Constant"),
    }


CART = """export interface Cart { id: string }
export class Till { count = 1 }
export enum Kind { One = 1, Two = 2 }
export type Money = number
export const cart = { id: "1" }
"""


_FORMS = [
    "export function user(x: T) {}",
    "export function user(): T { return null as any }",
    "export class user { held?: T }",
    "export type user = T | null",
    "export interface user { held: T }",
    "export function user() { return new Map<string, T>() }",
    "export function user(x: any) { return x as T }",
    "export function user(x: any) { return x satisfies T }",
    "export function user(x: any): x is T { return true }",
    "export function user(x: any): asserts x is T {}",
    "export function user<U extends T>(x: U) {}",
    "export function user<U = T>(x: U) {}",
    "export const user = (props: { held: T }) => null",
    "export function user({ held }: { held: T }) {}",
    "export type user = keyof T",
    "export type user = T['id']",
    "export type user = `${T}`",
    "export type user = { [K in keyof T]: string }",
    "export type user = [first: T, ...rest: T[]]",
    "export type user = (x: T) => void",
    "export function user() { const x: Array<Promise<T>> = []; return x }",
    "export function user() { try {} catch (e) { throw e as T } }",
    "export abstract class user { abstract load(x: T): void }",
    "export function user(this: T) {}",
    "export function user(x: any) { return <T>x }",
]


@pytest.mark.parametrize(
    ("head", "written"),
    [
        ("import type { T } from './cart'", "T"),
        ("import { T } from './cart'", "T"),
        ("import * as all from './cart'", "all.T"),
        ("import { T as Other } from './cart'", "Other"),
        ("", "import('./cart').T"),
    ],
)
def test_a_name_is_a_use_wherever_the_grammar_has_a_type(tmp_path: Path, head: str, written: str) -> None:
    """An interface, a class, an enum and an alias, each in every form: whoever names one is its user, at the place where the name stands."""
    texts = {
        f"use{number}{name}.ts": f"{head}\n{code.replace('T', written)}\n".replace("T", name)
        for number, code in enumerate(_FORMS)
        for name in ("Cart", "Till", "Kind", "Money")
    }
    found: dict[tuple[str, str], tuple[str, str]] = {}
    for e in build_graph(tmp_path, {"cart.ts": CART, **texts}).iter_edges():
        path, user, kind = e.source_id.split(":")
        if e.type == EdgeType.USES_TYPE and kind != "File" and path in texts:
            line, column = places_of(e.metadata)[0]
            found[path, user.split(".")[0]] = e.target_id.split(":")[1], texts[path].split("\n")[line - 1][column:]
    assert set(found) == {(path, "user") for path in texts}
    for (path, _), (used, text) in found.items():
        assert path.endswith(f"{used}.ts") and text.startswith("Other" if written == "Other" else used), path


@pytest.mark.parametrize(
    "code",
    [
        "export function user<Cart>(x: Cart): Cart { return x }",
        "export class user<Cart> { held?: Cart }",
        "export type user<Cart> = Cart[]",
        "export type user = { [Cart in 'a' | 'b']: Cart }",
        "export type user<X> = X extends Array<infer Cart> ? Cart : never",
        "export function user() { type Cart = 1; const x: Cart = 1; return x }",
        "export function user() { interface Cart { a: 1 } return { a: 1 } as Cart }",
        "export type user = { Cart: 1 }",
        "export function user(Cart: number) { return Cart }",
        "export const user = { Cart: 1 }",
        "export const user = class Cart { next?: Cart }",
        "export namespace user { export interface Cart { a: 1 }; export type Other = Cart; export function f(x: Cart) {} }",
        "declare module 'far' { export interface Cart { a: 1 }; export function user(x: Cart): void }",
        "export function user(cart: string, other: typeof cart) { const y: typeof cart = cart; return y }",
        "export const user = (cart: number) => { const y: typeof cart = 1; return y }",
        "export type user = (cart: string) => typeof cart",
        "export interface user { (cart: string): typeof cart; put(cart: number): typeof cart }",
        "export function user() { const cart = { a: 1 }; return null as any as typeof cart }",
        "export function user(p: any) { const { cart } = p; let x: typeof cart; return x }",
        "export function user(p: any) { for (const cart of p) { const x: typeof cart = cart } try {} catch (cart) { let y: typeof cart } }",
        "export function user(Till: any) { return class extends Till {} }",
    ],
)
def test_a_name_that_is_declared_nearer_is_no_use_of_the_type(tmp_path: Path, code: str) -> None:
    head = "import { type Cart, cart, Till } from './cart'\nvoid [cart, Till]\n"
    graph = build_graph(tmp_path, {"cart.ts": f"{CART}export class Till {{}}\n", "use.ts": f"{head}{code}\n"})
    uses = [e for e in graph.iter_edges() if e.type == EdgeType.USES_TYPE and e.source_id.startswith("use.ts:")]
    assert not [e for e in uses if "import_style" not in (e.metadata or {})]


def test_every_overload_is_a_use_by_the_function(tmp_path: Path) -> None:
    use = """import type { Cart } from './cart'
export function first(x: Cart): void
export function first(x: string): Cart
export function first(x: any): any { return x }
export class Desk { put(x: Cart): void; put(x: number): Cart; put(x: any): any { return x } }
export interface Till { ring(x: string): void; ring(x: Cart): void }
export function around() { function inner(x: Cart): void; function inner(x: any) {} return inner }
"""
    graph = build_graph(tmp_path, {"cart.ts": CART, "use.ts": use})
    stored, _, _ = one_for_each_pair(graph.iter_edges(), {n.id for n in graph.iter_nodes()})
    used = [(user, e) for (user, _, kind), e in stored.items() if kind == EdgeType.USES_TYPE and not user.endswith(":File")]
    lines = {user.split(":")[1]: len(places_of(e.metadata)) for user, e in used}
    assert lines == {"first": 2, "Desk.put": 2, "Till.ring": 1, "around.inner": 1}


def test_a_type_of_the_file_is_meant_before_a_value_that_is_imported_under_its_name(tmp_path: Path) -> None:
    """``import Shop from "shop"`` gives a value alone where the file has an ``interface Shop``."""
    use = """import Shop from 'shop'
interface Shop { open(): void }
export function user(shop: Shop) { shop.open() }
"""
    graph = build_graph(tmp_path, {"use.ts": use})
    links = {(str(e.type), e.target_id) for e in graph.iter_edges() if e.source_id == "use.ts:user:Function"}
    assert links >= {("USES_TYPE", "use.ts:Shop:Interface"), ("CALLS", "use.ts:Shop.open:Method")}


def test_what_stands_around_a_name_that_is_hidden_elsewhere(tmp_path: Path) -> None:
    """``Cart`` of the file where ``infer Cart`` is not known, the class that a function declares, an enum by one of its values, ``typeof``."""
    use = """import { type Cart, Kind, cart } from './cart'
export type other<X> = X extends Array<infer Cart> ? X : Cart
export function inner() { class Till { a = 1 } const t: Till = new Till(); return t }
export function one(k: Kind.One) {}
export function same(c: typeof cart, d: typeof cart.id) {}
export type last<X> = X extends [infer S extends Cart] ? S : never
export type filled = typeof Box<string>
export class Box<T> { held?: T }
"""
    graph = build_graph(tmp_path, {"cart.ts": CART, "use.ts": use})
    uses = {
        (e.source_id.split(":")[1], e.target_id.rsplit(":", 1)[0])
        for e in graph.iter_edges()
        if e.type == EdgeType.USES_TYPE and not e.source_id.endswith(":File")
    }
    assert uses == {("other", "cart.ts:Cart"), ("inner", "use.ts:inner.Till"), ("one", "cart.ts:Kind"), ("same", "cart.ts:cart")} | {
        ("last", "cart.ts:Cart"),
        ("filled", "use.ts:Box"),
    }


def test_an_update_stores_a_link_of_an_import_and_a_use_as_a_build_does(tmp_path: Path) -> None:
    """The file names the type in its import and at its top: one link that says two things. An update that does not read the file writes the same."""
    repo, db = Repo(tmp_path / "repo"), tmp_path / "graph.db"
    use = "import type { Item } from './types'\nlet first: Item | undefined\nlet last: Item | undefined\n"
    others = {f"other{n}.ts": f"export function other{n}() {{ return {n} }}\n" for n in range(12)}
    for path, text in {"types.ts": TYPES, "use.ts": use, **others}.items():
        repo.write(path, text)
    repo.commit("types")
    build(repo.path, db, incremental=False)
    repo.write("other0.ts", "export function other0() { return 10 }\n")
    assert "Incremental:" in build(repo.path, db, incremental=True)
    build(repo.path, tmp_path / "anew.db", incremental=False)
    assert not stored_db_diff(db, tmp_path / "anew.db")
