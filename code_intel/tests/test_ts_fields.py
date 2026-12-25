"""Fields of TypeScript and JavaScript code: what is one, who reads it, and who sets it, to what."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge
from code_intel.tests.differential import Repo, load
from code_intel.tests.graph_fixture import build_graph

TILL = """export interface Price { amount: number; readonly unit?: string }; export interface Cost { amount: string }
export interface Dear extends Price { amount: 1 }; export enum Kind { Big, Small = "small" }
export class Base { rate = 5 }
export class Till extends Base {
  count: number = 0
  price?: Price
  rate = 4
  static open = true
  #secret = 1
  onSave: () => void
  constructor(private left: number, plain: string) { super(); this.count = left }
  pay() { this.count += 1; return this.#secret }
}
"""


def _fields(graph: KnowledgeGraph) -> dict[str, tuple[str, str | None, str | None, dict[str, bool] | None]]:
    """Name -> its owner, type, default, and what else TypeScript says of it."""
    return {
        n.id.split(":")[1]: (about["owner"].split(":")[1], about.get("type"), about.get("default"), about.get("typescript"))
        for n in graph.iter_nodes()
        if n.kind == NodeKind.FIELD and (about := n.metadata or {})
    }


def test_the_fields_of_classes_types_and_enums(tmp_path: Path) -> None:
    code = "export type Row = Price & { extra: boolean | null }\nexport type Seat = Readonly<{ no: number }> & Partial<{ free: boolean }>\nexport function f() { class In { y = 2 }; return In }\n"
    assert _fields(build_graph(tmp_path, {"till.ts": TILL + code})) == {
        "Price.amount": ("Price", "number", None, None),
        "Price.unit": ("Price", "string", None, {"readonly": True, "optional": True}),
        "Cost.amount": ("Cost", "string", None, None),
        "Dear.amount": ("Dear", "1", None, None),
        "Kind.Big": ("Kind", None, None, None),
        "Kind.Small": ("Kind", None, '"small"', None),
        "Base.rate": ("Base", None, "5", None),
        "Till.count": ("Till", "number", "0", None),
        "Till.price": ("Till", "Price", None, {"optional": True}),
        "Till.rate": ("Till", None, "4", None),
        "Till.open": ("Till", None, "true", {"static": True}),
        "Till.#secret": ("Till", None, "1", None),
        "Till.left": ("Till", "number", None, None),
        "Row.extra": ("Row", "boolean | null", None, None),
        "Seat.no": ("Seat", "number", None, None),
        "Seat.free": ("Seat", "boolean", None, None),
        "f.In.y": ("f.In", None, "2", None),
    }  # `onSave` holds a function, so it is a method


@pytest.mark.parametrize(
    ("load", "kit"),
    [
        ('import { z } from "zod"', "z.object"),
        ('import * as v from "valibot"', "v.object"),
        ('import { Type } from "@sinclair/typebox"', "Type.Object"),
    ],
)
def test_the_keys_of_a_validator_are_fields(tmp_path: Path, load: str, kit: str) -> None:
    kit_name = kit.split(".")[0]
    code = f"""{load}
export const Order = {kit}({{ id: {kit_name}.string().min(1), note: {kit_name}.string().optional() }}).strict()
export const other = make({{ id: {kit_name}.string() }})
export const config = {kit_name}.make({{ size: 1 }})
"""
    assert _fields(build_graph(tmp_path, {"order.ts": code})) == {
        "Order.id": ("Order", f"{kit_name}.string().min(1)", None, None),
        "Order.note": ("Order", f"{kit_name}.string().optional()", None, None),
    }


def test_javascript_declares_a_field_where_a_class_sets_it_first(tmp_path: Path) -> None:
    code = """export class Shop {
  constructor() { this.count = 0; [1].forEach(() => { this.inner = 2 }) }
  add() { this.count = 1; this.late = 3; function other() { this.no = 1 } }
}
"""
    fields = _fields(build_graph(tmp_path, {"shop.js": code}))
    assert set(fields) == {"Shop.count", "Shop.inner", "Shop.late"}


def test_a_constant_has_its_type_and_its_value(tmp_path: Path) -> None:
    graph = build_graph(tmp_path, {"a.ts": "export const LIMIT: number = 3\nexport const names = [\n  'a',\n  'b',\n]\n"})
    about = {n.name: {k: (n.metadata or {}).get(k) for k in ("type", "default")} for n in graph.iter_nodes() if n.kind == NodeKind.CONSTANT}
    assert about == {"LIMIT": {"type": "number", "default": "3"}, "names": {"type": None, "default": "[ 'a', 'b', ]"}}


def _uses(tmp_path: Path, code: str) -> dict[str, set[str]]:
    """``reads`` and ``writes`` of a function `f`, each with its value; a possible one ends in "?"."""
    use = f'import {{ Cost, Dear, Kind, Till, Price }} from "./till"\nfunction take(p: Price) {{}}\nfunction keep<T extends Price>(p: Omit<T, "id"> & ThisType<T>): T {{ return p as T }}\nfunction either(p: Price): void\nfunction either(p: Cost): void\nfunction either(p: any) {{}}\nfunction apart(p: Price): void\nfunction apart(p: {{ amount: 1; each?: true }}): void\nfunction apart(p: any) {{}}\ntype Lamp = Readonly<{{ on: boolean }}>\ntype Seat = Readonly<{{ no: number }}> & Partial<{{ free: boolean }}>\nclass Twice {{ static log = 1; log = 2 }}\n{code}\n'
    links: list[Edge] = [
        e for e in build_graph(tmp_path, {"till.ts": TILL, "use.ts": use}).iter_edges() if e.source_id == "use.ts:f:Function"
    ]
    found: dict[str, set[str]] = {}
    for e in links:
        if e.type in (EdgeType.READS, EdgeType.WRITES):
            name, about = e.target_id.split(":")[1] + ("" if e.confidence == 1 else "?"), e.metadata
            values = {f"{name} = {text}" for _, text in about.get("values", [])} or {name}
            found.setdefault(e.type.value.lower(), set()).update(values)
    return found


@pytest.mark.parametrize(
    ("code", "uses"),
    [
        ("export function f(t: Till) { return t.count + t['rate'] }", {"reads": {"Till.count", "Till.rate"}}),
        ("export function f(t: Till) { return t.price?.amount }", {"reads": {"Till.price", "Price.amount"}}),
        ("export function f() { return Kind.Big && Till.open }", {"reads": {"Kind.Big", "Till.open"}}),
        ("export function f({ count, price: { amount: a } }: Till) {}", {"reads": {"Till.count", "Till.price", "Price.amount"}}),
        ("export function f(t: Till) { const { count: c, ...rest } = t }", {"reads": {"Till.count"}}),
        ("export function f(all: Till[]) { all.map(({ count }) => count) }", {"reads": {"Till.count"}}),
        (
            "export function f() { either({ amount: 1, unit: 'x' }) }",
            {"writes": {"Price.amount? = 1", "Cost.amount? = 1", "Price.unit = 'x'"}},
        ),
        ("export function f() { apart({ amount: 1 }) }", {"writes": {"Price.amount? = 1"}}),  # or the type that is written in place
        ("export function f(t: Twice) { return [t.log, Twice.log] }", {"reads": {"Twice.log", "Twice.log#2"}}),
        ("export function f(x: Omit<Till, 'price' | 'left'> & { price: Kind }) { return x.price }", {}),  # not that of `Till`
        ("export function f(t: Till) { t.count = 4 }", {"writes": {"Till.count = 4"}}),
        ("export function f(t: Till) { (t as Till).count = 4 }", {"writes": {"Till.count = 4"}}),
        ("export function f(t: Till) { t.count += 1 }", {"reads": {"Till.count"}, "writes": {"Till.count = t.count += 1"}}),
        ("export function f(t: Till) { t.count++ }", {"reads": {"Till.count"}, "writes": {"Till.count = t.count++"}}),
        ("export function f(t: Till) { delete t.price }", {"writes": {"Till.price = delete t.price"}}),
        ("export function f(t: Till) { [t.count] = [1] }", {"writes": {"Till.count"}}),
        ("export function f(): Price { return { amount: 3 } }", {"writes": {"Price.amount = 3"}}),
        (
            "export function f() { const amount = 2; take({ amount, unit: 'x' }) }",
            {"writes": {"Price.amount = amount", "Price.unit = 'x'"}},
        ),
        ("export function f(t: Till) { t.price = { amount: 3 } }", {"writes": {"Till.price = { amount: 3 }", "Price.amount = 3"}}),
        ("export function f(x: Till | Price) { return x.amount }", {"reads": {"Price.amount?"}}),
        (
            "export function f(all: Map<string, Till>) { let t = all.get('a'); if (!t) { t = { count: 1 } as const }; return t.count }",
            {"reads": {"Till.count"}},
        ),
        ("export function f(s: Seat, l: Lamp) { return s.no && s.free && l.on }", {"reads": {"Seat.no", "Seat.free", "Lamp.on"}}),
        ("export function f(x: { a: 1 } & (Price | Cost)) { return x.amount }", {"reads": {"Price.amount?", "Cost.amount?"}}),
        ("export function f(x: Omit<Till, 'price'> & Price) { return x.count + x.amount }", {"reads": {"Till.count", "Price.amount"}}),
        ("export function f(x: Pick<Till, 'count'> & Cost) { return x.count + x.amount }", {"reads": {"Till.count", "Cost.amount"}}),
        ("export function f() { return new Till(7, 'x') }", {"writes": {"Till.left = 7"}}),
        # nothing is guessed from the name
        ("export function f(x: any) { x.count = x.rate }", {}),
        ("export function f() { const x = { count: 1 }; return x.count }", {}),
        ("export function f(t: Till) { t.onSave() }", {}),  # a call of a method
    ],
)
def test_who_reads_a_field_and_who_sets_it(tmp_path: Path, code: str, uses: dict[str, set[str]]) -> None:
    assert _uses(tmp_path, code) == uses


def test_a_link_says_which_of_its_lines_are_only_possible(tmp_path: Path) -> None:
    code = """import type { Cost, Price } from "./till"
function either(p: Price): void
function either(p: Cost): void
function either(p: any) {}
export function f(p: Price, x: any) {
  p.amount = 4
  either({ amount: x })
}
"""
    links = build_graph(tmp_path, {"till.ts": TILL, "use.ts": code}).iter_edges()
    set_ = {
        e.target_id.split(":")[1]: (e.confidence, e.metadata)
        for e in links
        if e.type == EdgeType.WRITES and e.source_id.startswith("use.ts")
    }
    said = {"resolution_tier": "field", "language": "typescript"}
    assert set_ == {
        "Price.amount": (1.0, {"lines": [6, 7], "places": [[6], [7, None, 0.6]], "values": [[6, "4"], [7, "x"]], **said}),
        "Cost.amount": (0.6, {"lines": [7], "values": [[7, "x"]], **said}),
    }


@pytest.mark.parametrize("command", ["callers", "impact"])
def test_an_answer_says_which_lines_of_a_field_are_only_possible(tmp_path: Path, command: str) -> None:
    """Line 3 surely reads the price, and line 4 reads that of a Price or of a Cost."""
    repo = Repo(tmp_path / "repo")
    use = 'import type { Cost, Price } from "./till"\nexport function f(p: Price, either: Price | Cost) {\n  const sure = p.amount\n  return sure + either.amount\n}\n'
    for path, text in {"till.ts": TILL, "use.ts": use}.items():
        repo.write(path, text)
    repo.commit("start")
    db = str(tmp_path / "graph.db")
    assert CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", db]).exit_code == 0
    said = CliRunner().invoke(cli, [command, "Price.amount", "--repo", str(repo.path), "--db", db], env={"COLUMNS": "200"}).output
    assert "3, 4 (uncertain)" in said, said


def test_this_in_an_object_is_what_the_object_is_said_to_be(tmp_path: Path) -> None:
    code = 'import type { Price } from "./till"\nexport const price: Price & { go(): void } = { amount: 1, go() { this.amount++ } }\n'
    links = build_graph(tmp_path, {"till.ts": TILL, "use.ts": code}).iter_edges()
    uses = {(e.type, e.source_id.split(":")[1]) for e in links if e.target_id == "till.ts:Price.amount:Field"}
    assert uses == {(EdgeType.WRITES, "use.ts"), (EdgeType.READS, "price.go"), (EdgeType.WRITES, "price.go")}


def test_a_link_has_all_its_lines_and_a_class_that_declares_a_field_anew_sets_it(tmp_path: Path) -> None:
    code = 'import { Till } from "./till"\nexport function f(t: Till) {\n  t.count = 1\n  t.count = 2\n  return t.count\n}\n'
    graph = build_graph(tmp_path, {"till.ts": TILL, "use.ts": code})
    about: dict[tuple[str, str, str], dict[str, Any]] = {
        (e.type.value, e.source_id, e.target_id): e.metadata for e in graph.iter_edges() if e.type in (EdgeType.READS, EdgeType.WRITES)
    }
    said = {"resolution_tier": "field", "language": "typescript"}
    f, count = "use.ts:f:Function", "till.ts:Till.count:Field"
    assert about["WRITES", f, count] == {"lines": [3, 4], "values": [[3, "1"], [4, "2"]], **said}
    assert about["READS", f, count] == {"lines": [5], **said}
    assert about["WRITES", "till.ts:Till.rate:Field", "till.ts:Base.rate:Field"] == {"lines": [7], "values": [[7, "4"]], **said}


def test_an_update_gives_the_fields_that_a_new_build_gives(tmp_path: Path) -> None:
    repo = Repo(tmp_path / "repo")
    more = {f"pad{n}.ts": f"export const pad{n} = {n}\n" for n in range(12)}
    use = 'import { Till } from "./till"\nexport function f(t: Till) { t.count = 1; return t.price?.amount }\n'
    for path, text in {**more, "till.ts": TILL, "use.ts": use}.items():
        repo.write(path, text)
    repo.commit("start")

    def build(name: str, *mode: str) -> tuple[set[str], set[tuple[str, str, str]]]:
        db = tmp_path / name / "graph.db"
        result = CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(db), "--verbose", *mode], catch_exceptions=False)
        assert result.exit_code == 0 and "falling back" not in result.output, result.output
        assert not mode or "Incremental:" in result.output, "a new build, so this proves nothing"
        graph = load(db)
        return {n.id for n in graph.iter_nodes() if n.kind == NodeKind.FIELD}, {
            (e.type.value, e.source_id, e.target_id) for e in graph.iter_edges() if e.type in (EdgeType.READS, EdgeType.WRITES)
        }

    build("kept")
    repo.write("till.ts", TILL.replace("  price?: Price\n", "  price?: Price\n  more = 1\n").replace("amount: number", "sum: number"))
    repo.commit("another field, and one that has gone")
    kept, fresh = build("kept", "--incremental"), build("fresh")
    assert (
        kept == fresh and "till.ts:Till.more:Field" in fresh[0] and ("WRITES", "use.ts:f:Function", "till.ts:Till.count:Field") in fresh[1]
    )
    assert "till.ts:Price.amount:Field" not in fresh[0]


def test_a_tag_sets_what_its_component_gets(tmp_path: Path) -> None:
    code = """interface Props { name: string; open?: boolean; onPick?: () => void }
export function Item({ name }: Props) { return <b>{name}</b> }
export const Row = (props: Props) => <i>{props.open}</i>
export function List() { return <><Item name={"a" + 1} open /><Row name="b" {...{}} onPick={() => {}} /></> }
"""
    links = [e for e in build_graph(tmp_path, {"a.tsx": code}).iter_edges() if e.type in (EdgeType.READS, EdgeType.WRITES)]
    assert {(e.source_id.split(":")[1], e.target_id.split(":")[1]): e.metadata.get("values") for e in links} == {
        ("Item", "Props.name"): None,
        ("Row", "Props.open"): None,
        ("List", "Props.name"): [[4, '"a" + 1'], [4, '"b"']],
        ("List", "Props.open"): [[4, "true"]],
    }


OPTIONS = """export interface Tcp { transport: 1; options?: { host: string } }
export interface Own { customClass: any; options?: Record<string, any> }
export type Any = Tcp | Far
export function create(given: { transport: 2 } & Any): void
export function create(given: Any): void
export function create(given: Own): void
export function create(given: any) {}
export function known(given: Own): void
export function known(given: any) {}
export function Item(props: any) {}
"""


@pytest.mark.parametrize(
    ("code", "sure"),
    [
        ("create({ options: { url: 'a' } })", False),  # the other two ask for a type that is not read here
        ("known({ options: { url: 'a' } })", True),
        ("function f(x: Far & Own) { return x.options }", False),
        ("function f(x: Own) { return x.options }", True),
    ],
)
def test_a_type_that_cannot_be_read_may_be_the_one_that_is_meant(tmp_path: Path, code: str, sure: bool) -> None:
    head = 'import type { Far } from "far"\n'
    use = f'{head}import {{ create, known, type Own }} from "./options"\n{code}\n'
    links = build_graph(tmp_path, {"options.ts": head + OPTIONS, "use.ts": use}).iter_edges()
    found = [e.confidence for e in links if e.type in (EdgeType.READS, EdgeType.WRITES) and e.target_id == "options.ts:Own.options:Field"]
    assert [each == 1.0 for each in found] in ([sure], [] if not sure else [sure])


@pytest.mark.parametrize(
    ("code", "read"),
    [
        ("export function f() { return Cat.name }", set()),  # what every class has: how it is called
        ("export function f() { return Cat.length }", set()),
        ("export function f() { return Cat.kinds }", {"Cat.kinds"}),
        ("export function f(c: Cat) { return c.name + c.length }", {"Cat.name", "Cat.length"}),
        ("export function f(c: Cat) { return (c as any).kinds + c.kinds }", set()),  # no cat has it
        ("export function f() { return Tom.name + Tom.kinds }", {"Cat.kinds"}),
        ("export class Kit extends Cat { static f() { return this.name } }", set()),
        ("export class Kit extends Cat { static f() { return this.kinds } }", {"Cat.kinds"}),
        ("export class Kit extends Cat { static { console.log(() => this.kinds, this.name) } }", {"Cat.kinds"}),
        ("export class Kit extends Cat { f() { return [1].map(() => this.name) } }", {"Cat.name"}),
    ],
)
def test_a_class_has_not_the_fields_of_its_objects(tmp_path: Path, code: str, read: set[str]) -> None:
    cat = "export class Cat { static kinds = 3; name: string = ''; length = 1 }\nexport class Tom extends Cat {}\n"
    links = build_graph(tmp_path, {"cat.ts": cat, "use.ts": f'import {{ Cat, Tom }} from "./cat"\n{code}\n'}).iter_edges()
    assert {e.target_id.split(":")[1] for e in links if e.type == EdgeType.READS and e.source_id.startswith("use.ts")} == read
