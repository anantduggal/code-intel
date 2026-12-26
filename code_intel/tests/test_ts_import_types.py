"""``import("./shop").Order`` in a type is the ``Order`` of a namespace import, wherever a type can stand."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.graph import KnowledgeGraph
from code_intel.tests.graph_fixture import build_graph

SHOP = """export class Shop { count = 1; open() { return new Till() } }
export class Till { ring() {} }
export interface Door { open(): number }
export interface Page<T> { item: T }
export enum Kind { Big, Small }
export function make() { return new Shop() }
export const made = new Shop()
export default Shop
"""
FORMS = [
    "export function f(x: @Shop) { x.open(); x.count = 2 }",
    "export function g(): @Shop { return null as any }\nexport function f() { g().open() }",
    "export function f(x: @Shop | null) { x?.open() }",
    "export function f(x: @Shop[]) { x[0].open(); for (const s of x) s.open() }",
    "export function f(x: readonly @Shop[]) { for (const s of x) s.open() }",
    "export function f(x: Array<@Shop>) { for (const s of x) s.open() }",
    "export function f(x: @Page<@Shop>) { x.item.open() }",
    "export function f(k: keyof @Shop, x: @Shop) { x.open() }",
    "export function f(k: `${@Kind}`, x: @Shop) { x.open() }",
    "export function f(x: @Shop['count'], y: @Shop) { y.open() }",
    "export function f(x: typeof @made) { x.open() }",
    "export function f(x: ReturnType<typeof @make>) { x.open() }",
    "export function f(x: Awaited<@Shop>) { x.open() }",
    "export function f(x: any) { (x as @Shop).open() }",
    "export function f(x: @default) { x.open() }",
    "export class f implements @Door { open() { return 1 } }",
    "export class f { constructor(private x: @Shop) {}\n  go() { this.x.open() } }",
    "export interface f { x: @Shop[]; y: @Till }",
    "export const f = (x: @Shop, y = {} as @Page<string>) => x.open()",
    "export function f(x: @/* the one */Shop) { x.open() }",
]
WRITTEN = "import('./shop')."


def _links(graph: KnowledgeGraph, path: str) -> list[tuple[str, str, str, float]]:
    """What leaves the symbols of a file. The file itself imports by another line in each of the two."""
    return sorted(
        (e.source_id.split(":", 1)[1], str(e.type), e.target_id, e.confidence)
        for e in graph.iter_edges()
        if e.source_id.startswith(f"{path}:") and e.target_id.startswith("shop.ts:") and not e.source_id.endswith(":File")
    )


@pytest.fixture(scope="module")
def both(tmp_path_factory: pytest.TempPathFactory) -> KnowledgeGraph:
    files = {"shop.ts": SHOP}
    for number, code in enumerate(FORMS):
        files[f"loaded{number}.ts"] = f"\n{code.replace('@', WRITTEN)}\n"
        files[f"named{number}.ts"] = f"import * as all from './shop'\n{code.replace('@', 'all.')}\n"
    files["script.ts"] = (
        f"function f(x: {WRITTEN}Shop[]) {{ x[0].open() }}\n"  # no import, no export: the graph keeps each name that it reads
    )
    return build_graph(tmp_path_factory.mktemp("both"), files)


@pytest.mark.parametrize("number", range(len(FORMS)), ids=FORMS)
def test_a_type_of_another_module_has_the_links_of_a_namespace_import(both: KnowledgeGraph, number: int) -> None:
    links = _links(both, f"named{number}.ts")
    assert _links(both, f"loaded{number}.ts") == links
    assert links or "interface f" in FORMS[number]


def test_the_file_takes_the_type_whatever_stands_between_the_dot_and_its_name(both: KnowledgeGraph) -> None:
    """As with ``import type { Shop } from './shop'``, which is a link of the file."""
    takes = {
        e.source_id.partition(":")[0] for e in both.iter_edges() if e.source_id.endswith(":File") and e.target_id == "shop.ts:Shop:Class"
    }
    assert {f"loaded{n}.ts" for n, code in enumerate(FORMS) if "@Shop" in code or "@/*" in code} <= takes


def test_the_graph_shows_what_the_file_says(both: KnowledgeGraph) -> None:
    """The tree has another name there. Nobody is to read it: not in the parameters, not in a field's type, not in a value that is set."""
    assert not [each for each in [*both.iter_nodes(), *both.iter_edges()] if "$0" in repr(each)]
    parameters = {n.file_path: n.parameters for n in both.iter_nodes() if n.name == "f" and n.parameters}
    assert parameters["loaded6.ts"] == f"(x: {WRITTEN}Page<{WRITTEN}Shop>)"
    fields = {n.id: (n.metadata or {}).get("type") for n in both.iter_nodes()}
    assert fields["loaded17.ts:f.x:Field"] == f"{WRITTEN}Shop[]"


def test_the_file_takes_what_a_type_import_takes(tmp_path: Path) -> None:
    """With the place of each name, on whatever line it stands. The same text in a string or a comment takes nothing."""
    use = """export function f(
  é: string, x: import(
    "./shop"
  ).Shop[],
) {}
// x: import('./shop').Till
export const text = "import('./shop').Till"
"""
    graph = build_graph(tmp_path, {"shop.ts": SHOP, "use.ts": use, "other.ts": 'import type { Shop } from "./shop"\nexport const f = 1\n'})
    taken = {
        (e.source_id.split(":")[0], str(e.type), e.target_id): (e.metadata or {}).get("call_at")
        for e in graph.iter_edges()
        if e.source_id.endswith(":File") and e.target_id.startswith("shop.ts")
    }
    assert {(kind, target) for path, kind, target in taken if path == "use.ts"} == {(k, t) for path, k, t in taken if path == "other.ts"}
    assert taken["use.ts", "USES_TYPE", "shop.ts:Shop:Class"] == [4, 4]


def test_a_module_that_is_loaded_is_still_loaded(tmp_path: Path) -> None:
    """``import("./shop").then(...)`` runs it. That it stands beside a type of the same module changes nothing, and nothing is lost."""
    use = """export function f(x: import('./shop').Shop[]) { x[0].open() }
export function g() { return import('./shop').then((m) => m.make()) }
export const h = async () => { (await import('./shop')).make() }
"""
    graph = build_graph(tmp_path, {"shop.ts": SHOP, "use.ts": use})
    calls = {
        (e.source_id.split(":")[1], e.target_id.split(":")[1])
        for e in graph.iter_edges()
        if e.type == EdgeType.CALLS and e.source_id.startswith("use.ts")
    }
    assert calls >= {("f", "Shop.open"), ("g", "make"), ("h", "make")}


def test_a_name_over_several_lines_is_one_name(tmp_path: Path) -> None:
    use = "import * as all from './shop'\nexport function f(x: all\n  .Shop) { x.open() }\n"
    graph = build_graph(tmp_path, {"shop.ts": SHOP, "use.ts": use})
    assert any(e.source_id == "use.ts:f:Function" and e.target_id == "shop.ts:Shop.open:Method" for e in graph.iter_edges())


def test_a_file_that_has_such_a_name_of_its_own(tmp_path: Path) -> None:
    use = "const $00000 = { Shop: 1 }\nexport function f(x: import('./shop').Shop) { x.open(); return $00000.Shop }\n"
    graph = build_graph(tmp_path, {"shop.ts": SHOP, "use.ts": use})
    assert any(e.source_id == "use.ts:f:Function" and e.target_id == "shop.ts:Shop.open:Method" for e in graph.iter_edges())
