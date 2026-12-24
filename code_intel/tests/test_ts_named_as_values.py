"""A class, an enum or a function that code names without calling it is in use there."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_graph

SHOP = """export class Shop { static make() { return new Shop() } static open = true; save() {} }
export enum Kind { Big }
export interface Face {}
"""


def _named(tmp_path: Path, code: str) -> set[tuple[str, str]]:
    text = f'import {{ Shop, Kind, Face }} from "./shop"\ndeclare function show(...x: unknown[]): any\n{code}\n'
    links = build_graph(tmp_path, {"shop.ts": SHOP, "use.ts": text}).iter_edges()
    return {
        (e.source_id.split(":")[1], e.target_id.split(":")[1])
        for e in links
        if e.type == EdgeType.REFERENCES and e.source_id.startswith("use.ts") and e.confidence == 1.0
    }


@pytest.mark.parametrize(
    ("code", "named"),
    [
        ("export function f() { show(Shop) }", {("f", "Shop")}),
        ("export function f() { return [Shop] }", {("f", "Shop")}),
        ("export function f() { return { provide: Shop } }", {("f", "Shop")}),
        ("export function f() { return { Shop } }", {("f", "Shop")}),
        ("export function f(x: unknown) { return x instanceof Shop }", {("f", "Shop")}),
        ("export const f = [Shop]", {("f", "Shop")}),
        ("export function f() { return Shop.open }", {("f", "Shop")}),  # a field has no symbol, so the class is what is used
        ("export function f() { return Kind.Big }", {("f", "Kind")}),
        ("export default Shop", {("use.ts", "Shop")}),
        ("export const TABLE = { shop: Shop }", {("TABLE", "Shop")}),
        ("const TABLE = { Shop }", {("TABLE", "Shop")}),
        ("const table = { Shop }", {("use.ts", "Shop")}),  # a constant that is no symbol
        ("export function f() { show(Kind) }", {("f", "Kind")}),
        ("export function f() { class In {} show(In) }", {("f", "f.In")}),
        ("export function f() { function g() {} show(g) }", {("f", "f.g")}),
        ("export function f() { const g = () => {}; return { g } }", {("f", "f.g")}),
        # these have a link of their own, or read no value
        ("export function f() { return new Shop() }", set()),
        ("export function f() { return Shop.make() }", set()),
        ("export class Sub extends Shop {}", set()),
        ("export function f(x: Shop, y: Kind): Face { return x }", set()),
        ("export { Shop, Kind }", set()),
        ("export function f(Shop: number) { show(Shop) }", set()),  # another Shop
        ("export function f() { function g() { g() } g() }", set()),
    ],
)
def test_what_is_named_as_a_value_is_in_use(tmp_path: Path, code: str, named: set[tuple[str, str]]) -> None:
    assert _named(tmp_path, code) == named


def test_a_value_of_an_enum_and_a_class_that_is_named_through_its_module(tmp_path: Path) -> None:
    code = 'import * as shop from "./shop"\nexport function f() { show(shop.Shop) }\nexport function g() { return shop.Kind.Big }\n'
    assert _named(tmp_path, code) == {("f", "Shop"), ("g", "Kind")}


def test_an_inner_function_is_named_by_the_code_around_it_alone(tmp_path: Path) -> None:
    """Who reads ``Rules`` depends on what it is made of, and an inner function of one of its functions is no part of that."""
    code = """function chain(f: () => number) { return { build: f } }
const Rules = {
  before: () => { const maker = () => 1; return chain(maker) },
  after: () => { class Made {} return chain(() => [Made].length) },
}
export function use() { return Rules.before() }
"""
    links = build_graph(tmp_path, {"a.ts": code}).iter_edges()
    named = {(e.source_id.split(":")[1], e.target_id.split(":")[1]) for e in links if e.type == EdgeType.REFERENCES}
    assert ("Rules.before", "Rules.before.maker") in named and ("Rules.after", "Rules.after.Made") in named
    assert not [pair for pair in named if pair[0] == "use" and pair[1].endswith(("maker", "Made"))]


@pytest.mark.parametrize(
    ("page", "function"),
    [
        ("  const show = (v: string) => v\n  return <List render={show} />", "Page.show"),
        ("  function show(v: string) { return v }\n  return <List render={show} />", "Page.show"),
        ("  const show = (v: string) => v\n  return <>{all.map(show)}</>", "Page.show"),
        ("  const show = (v: string) => v\n  return { show }", "Page.show"),
        ("  const show = (v: string) => v\n  return { render: show }", "Page.show"),
        ("  return <List render={top} />", "top"),
    ],
)
def test_who_hands_on_a_function_of_a_component(tmp_path: Path, page: str, function: str) -> None:
    code = f"""import {{ List }} from "./list"
const top = (v: string) => v
export function Page({{ all }}: {{ all: string[] }}) {{
{page}
}}
"""
    shown = "export function List({ render }: { render?: (v: string) => string }) { return <p>{render?.('a')}</p> }\n"
    links = build_graph(tmp_path, {"list.tsx": shown, "page.tsx": code}).iter_edges()
    assert {e.source_id.split(":")[1] for e in links if e.type == EdgeType.REFERENCES and e.target_id.split(":")[1] == function} == {"Page"}
