"""Fields of TypeScript and JavaScript code: what is one, who reads it, and who sets it, to what."""

from __future__ import annotations

import time
from collections import Counter
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.constants import MAY_RUN, EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph, places_of
from code_intel.models import Edge
from code_intel.tests.differential import Repo, build, load, stored_db_diff
from code_intel.tests.graph_fixture import build_graph
from pipeline.languages import ts_field_uses
from pipeline.languages.ts_calls import TsCallTracer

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


def test_described_keys_at_any_argument_are_read_from_their_own_object(tmp_path: Path) -> None:
    graph = build_graph(
        tmp_path,
        {
            "schema.ts": """
import { make, integer } from 'describer'
export const runs = make({ ignored: 1 }, 'runs', ({ attempt: (integer()) } as const), { ignoredAgain: 2 })
export const jobs = make({ attempt: integer(), parse: integer(), shape: integer() }, { notAField: 1 })
function unrelatedWrite() { let runs = 1; runs = 2 }
export let changed = make({ attempt: integer() })
export function replace() { changed = {} }
""",
            "use.ts": """
import { runs as table, jobs, changed } from './schema'
export function read() { return (table).attempt + (jobs!)["attempt"] }
export function maybeRead() { return changed.attempt }
export function api() { return jobs.parse('input') + jobs.shape.parse }
function unrelatedWrite() { let table = 1; table = 2 }
export function unrelated(table: { attempt: number }) { return table.attempt }
""",
        },
    )
    expected = {"schema.ts:runs.attempt:Field", "schema.ts:jobs.attempt:Field"}
    found = {node.id for node in graph.iter_nodes() if node.kind == NodeKind.FIELD}
    assert expected <= found
    assert not any("ignored" in id_ or "notAField" in id_ for id_ in found)
    seen = {
        (edge.source_id, edge.target_id, edge.confidence)
        for edge in graph.get_edges(edge_type=EdgeType.READS)
        if edge.target_id in expected | {"schema.ts:changed.attempt:Field"}
    }
    assert seen == {("use.ts:read:Function", id_, MAY_RUN) for id_ in expected}
    assert {(edge.target_id, edge.confidence) for edge in graph.get_edges(edge_type=EdgeType.READS, source_id="use.ts:api:Function")} == {
        ("schema.ts:jobs.shape:Field", MAY_RUN)
    }


def test_described_field_uses_follow_written_types_without_borrowing_members(tmp_path: Path) -> None:
    graph = build_graph(
        tmp_path,
        {
            "schema.ts": """
import { make, integer, schema } from 'describer'
export const runs = make("runs", { attempt: integer(), id: integer() })
export const order = schema.object({ total: schema.integer() })
export type Order = schema.Infer<typeof order>
type Independent = { total: number }
export const written: Independent = schema.object({ total: schema.integer() })
""",
            "use.ts": """
import { runs, written, type Order } from './schema'
type Run = typeof runs.$inferSelect
type Indexed = (typeof runs)["$inferSelect"]
interface Extra { tag: string }
type Own<T> = { attempt: number; of: T }
export function read(run: Run) { return run.attempt }
export function indexed(run: Indexed) { return run.attempt }
export function intersection(run: Run & Extra) { return run.attempt }
export function pickedIntersection(run: Pick<Run & Extra, "attempt">) { return run.attempt }
export function omittedIntersection(run: Omit<Run & Extra, "attempt">) { return run.attempt }
export function write(order: Order): Order { return { total: 42 } }
export function own(run: Own<typeof runs>) { return run.attempt }
export function distinct(order: { total: number }) { return order.total }
export function independent(value: typeof written) { return value.total }
export function included(run: Pick<Run, "attempt">) { return run.attempt }
export function excluded(run: Omit<Run, "attempt">) { return run.attempt }
""",
        },
    )
    ids = {"schema.ts:runs.attempt:Field", "schema.ts:order.total:Field", "schema.ts:written.total:Field"}
    seen = {
        (edge.source_id, edge.target_id, edge.type, edge.confidence)
        for edge in graph.iter_edges()
        if edge.type in (EdgeType.READS, EdgeType.WRITES) and edge.target_id in ids
    }
    assert seen == {
        ("use.ts:read:Function", "schema.ts:runs.attempt:Field", EdgeType.READS, MAY_RUN),
        ("use.ts:included:Function", "schema.ts:runs.attempt:Field", EdgeType.READS, MAY_RUN),
        ("use.ts:indexed:Function", "schema.ts:runs.attempt:Field", EdgeType.READS, MAY_RUN),
        ("use.ts:intersection:Function", "schema.ts:runs.attempt:Field", EdgeType.READS, MAY_RUN),
        ("use.ts:pickedIntersection:Function", "schema.ts:runs.attempt:Field", EdgeType.READS, MAY_RUN),
        ("use.ts:write:Function", "schema.ts:order.total:Field", EdgeType.WRITES, MAY_RUN),
    }


def test_described_query_fields_follow_the_table_used_by_the_chain(tmp_path: Path) -> None:
    graph = build_graph(
        tmp_path,
        {
            "query.ts": """
import { connect, make, integer } from 'describer'
const db = connect()
export const runs = make("runs", { attempt: integer(), id: integer() })
export async function read() {
    const [row] = await db.select().from(runs).where({ attempt: 7 })
    return row.attempt
}
export async function write() {
    await db.update(runs).set({ attempt: 3, unrelated: "control" })
    await db.insert(runs).values([{ id: 4 }, { id: 5 }])
}
export function shadow(runs: { attempt: number }) {
    return db.update(runs).set({ attempt: 4 })
}
export function unknown(runs: unknown) {
    return db.update(runs).where({ attempt: 7 })
}
""",
        },
    )
    seen = {
        (edge.source_id, edge.target_id, edge.type, tuple(edge.metadata.get("lines", ())))
        for edge in graph.iter_edges()
        if edge.type in (EdgeType.READS, EdgeType.WRITES) and edge.target_id.startswith("query.ts:runs.")
    }
    assert seen == {
        ("query.ts:read:Function", "query.ts:runs.attempt:Field", EdgeType.READS, (7,)),
        ("query.ts:write:Function", "query.ts:runs.attempt:Field", EdgeType.WRITES, (10,)),
        ("query.ts:write:Function", "query.ts:runs.id:Field", EdgeType.WRITES, (11,)),
    }


def test_described_chain_results_keep_the_actual_callback_result(tmp_path: Path) -> None:
    graph = build_graph(
        tmp_path,
        {
            "query.ts": """
import { connect, make, integer } from 'describer'
const db = connect()
export const runs = make("runs", { attempt: integer() })
function service() {
    async function first() {
        const [row] = await db.select().from(runs)
        return row
    }
    async function typed(): Promise<typeof runs.$inferSelect> { return first() }
    const latest = () => db.select().from(runs).then(rows => rows[0])
    return { first, get: typed, latest }
}
export async function inferred() { return (await service().first()).attempt }
export async function written() { return (await service().get()).attempt }
export async function callback() { return (await service().latest()).attempt }
export async function transaction() {
    const row = await db.transaction(async tx => {
        const [one] = await tx.update(runs).set({ attempt: 1 }).returning()
        return one
    })
    return row.attempt
}
export async function replaced() {
    const row = await db.select().from(runs).then(() => ({ attempt: 12 }))
    return row.attempt
}
const local = {
    transaction(_work: () => unknown) { return { attempt: "local" }; },
    update(_table: unknown) { return { set(_values: unknown) {} }; },
}
export async function unrelatedTransaction() {
    const row = await local.transaction(async () => {
        const [one] = await db.select().from(runs)
        return one
    });
    return row.attempt;
}
export function unrelatedSetter() {
    local.update(runs).set({ attempt: 42 });
}
""",
            "prototype.js": """
import { connect, make, integer } from 'describer';
const db = connect();
export const jobs = make("jobs", { attempt: integer() });
class Holder {}
Holder.prototype.transaction = () => JSON.parse('{"attempt": 0}');
export async function localPrototype() {
    const row = await new Holder().transaction(async () => {
        const [one] = await db.select().from(jobs);
        return one;
    });
    return row.attempt;
}
""",
            "validator.ts": """
import { z } from 'validator'
export const order = z.object({ total: z.number() })
export function parse(body: unknown) {
    const result = order.parse(body)
    return result.total + order.shape.total.parse(1)
}
""",
        },
    )
    assert any(
        edge.target_id == "prototype.js:Holder.prototype.transaction:Function"
        for edge in graph.get_edges(EdgeType.CALLS, source_id="prototype.js:localPrototype:Function")
    )
    assert not any(
        edge.target_id == "prototype.js:jobs.attempt:Field"
        for edge in graph.get_edges(EdgeType.READS, source_id="prototype.js:localPrototype:Function")
    )
    reads = {
        (e.source_id, e.target_id, e.confidence)
        for e in graph.get_edges(edge_type=EdgeType.READS)
        if e.target_id in {"query.ts:runs.attempt:Field", "validator.ts:order.total:Field"}
    }
    assert reads == {
        ("query.ts:inferred:Function", "query.ts:runs.attempt:Field", MAY_RUN),
        ("query.ts:written:Function", "query.ts:runs.attempt:Field", MAY_RUN),
        ("query.ts:callback:Function", "query.ts:runs.attempt:Field", MAY_RUN),
        ("query.ts:transaction:Function", "query.ts:runs.attempt:Field", MAY_RUN),
        ("validator.ts:parse:Function", "validator.ts:order.total:Field", MAY_RUN),
    }
    assert not any(
        edge.target_id == "query.ts:runs.attempt:Field"
        for edge in graph.get_edges(edge_type=EdgeType.WRITES, source_id="query.ts:unrelatedSetter:Function")
    )


def test_opaque_external_results_report_only_possible_argument_field_reads(tmp_path: Path) -> None:
    graph = build_graph(
        tmp_path,
        {
            "package.json": '{"dependencies":{"tables":"1.0.0","contexts":"1.0.0"}}',
            "schema.ts": """import { columns, alias, integer } from "tables";
import { box } from "contexts";
export const runs = columns({ id: integer(), attempt: integer() });
export const films = columns({ id: integer() });
export const Settings = box({ options: "", save: (name: string) => console.log(name) });
export function both() {
  const pair = alias(runs, films);
  const second = pair;
  return [second.id, second.attempt, runs.id];
}
export function writes() {
  const row = alias(runs);
  row.attempt = 2;
}
export function reassigned() {
  let row = alias(runs);
  row = { attempt: "own" };
  return row.attempt;
}
export interface Written { attempt: number }
export function written() {
  const row = alias(runs) as Written;
  return row.attempt;
}
""",
            "context.ts": """import { unbox } from "contexts";
import { Settings } from "./schema";
export function takes() {
  const { options } = unbox(Settings);
  return options;
}
export function invokes() {
  const settings = unbox(Settings);
  settings.save("a");
  settings.options();
}
""",
        },
    )
    inferred = {
        (e.source_id.rsplit(":", 2)[1], e.target_id.rsplit(":", 2)[1], e.type, at[0], at[2] if len(at) > 2 else e.confidence)
        for e in graph.iter_edges()
        if e.target_id.rsplit(":", 1)[1] == NodeKind.FIELD and e.type in (EdgeType.READS, EdgeType.WRITES)
        for at in places_of(e.metadata)
    }
    assert inferred == {
        ("both", "films.id", EdgeType.READS, 9, MAY_RUN),
        ("both", "runs.id", EdgeType.READS, 9, MAY_RUN),
        ("both", "runs.attempt", EdgeType.READS, 9, MAY_RUN),
        ("written", "Written.attempt", EdgeType.READS, 23, 1.0),
        ("takes", "Settings.options", EdgeType.READS, 4, MAY_RUN),
        ("invokes", "Settings.save", EdgeType.READS, 9, MAY_RUN),
    }


def test_named_field_checks_a_compiled_commonjs_default_binding(tmp_path: Path) -> None:
    repo = Repo(tmp_path / "project")
    repo.write("tsconfig.json", '{"compilerOptions":{"module":"commonjs","moduleResolution":"node10"}}')
    repo.write("lib.js", "module.exports = function box() {};\nmodule.exports.default = function () {};\n")
    repo.write(
        "use.ts",
        'import box from "./lib.js";\nenum Known { make }\nexport function read() { return [box.make, Known.make]; }\n',
    )
    repo.commit("default property and a declared enum field")
    db = tmp_path / "out" / "graph.db"
    build(repo.path, db, incremental=False)
    read = "use.ts:read:Function"
    edges = load(db).get_edges(EdgeType.READS, read)
    assert [(edge.target_id, edge.confidence) for edge in edges] == [("use.ts:Known.make:Field", 1.0)]


@pytest.mark.parametrize("directory", ["", "frontend/"], ids=["root", "frontend"])
@pytest.mark.parametrize("initial_read", [False, True], ids=["add-a-read", "remove-the-last-read"])
def test_external_literal_field_lifetime_matches_a_fresh_graph(tmp_path: Path, directory: str, initial_read: bool) -> None:
    repo = Repo(tmp_path / "project")
    repo.write("package.json", '{"dependencies":{"contexts":"1.0.0"}}')
    repo.write("app.py", "def unrelated(): return 1\n")
    repo.write(f"{directory}beside.ts", "export const beside = 1;\n")
    repo.write(f"{directory}also-beside.ts", "export const alsoBeside = 2;\n")
    repo.write(f"{directory}settings.ts", 'import { box } from "contexts";\nexport const Settings = box({ options: "" });\n')
    source = 'import { unbox } from "contexts";\nimport { Settings } from "./settings";\n'
    with_read = source + "export function read() { return unbox(Settings).options; }\n"
    without_read = source + "export function read() { return 0; }\n"
    repo.write(f"{directory}use.ts", with_read if initial_read else without_read)
    repo.commit("before the edit")
    updated = tmp_path / "updated" / "graph.db"
    build(repo.path, updated, incremental=False)
    target = f"{directory}settings.ts:Settings.options:Field"
    assert (load(updated).get_node(target) is not None) == initial_read

    repo.write(f"{directory}use.ts", without_read if initial_read else with_read)
    repo.commit("edit the reader")
    output = build(repo.path, updated, incremental=True)
    assert "Incremental build complete" in output and "falling back to full build" not in output, output
    fresh = tmp_path / "fresh" / "graph.db"
    build(repo.path, fresh, incremental=False)
    assert (load(fresh).get_node(target) is not None) != initial_read
    assert not (diff := stored_db_diff(updated, fresh)), diff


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


HTML = """export type Html = { size: 2; id: 3 }
export interface Own { size: 1 }
export type Keys = "size" | "color"
export type Rest = Omit<Html, "size">
export type Without<T, K extends string = "size"> = Omit<T, K>
export type Named = { [key: string]: number }
"""


@pytest.mark.parametrize(
    "part",
    [
        "Partial<Omit<Html, 'size'>>",
        "Required<Omit<Html, 'size'>>",
        "Omit<Omit<Html, 'size'>, 'color'>",
        "Omit<Omit<Html, 'color'>, 'size'>",
        "Omit<Readonly<Html>, 'size'>",
        "Omit<Html, keyof Own>",
        "Omit<Html, 'color' | keyof Own>",
        "Omit<Html, Keys>",
        "Omit<Html, Extract<keyof Html, 'size'>>",
        "Pick<Html, Exclude<keyof Html, 'size'>>",
        "Pick<Html, Exclude<keyof Html, keyof Own>>",
        "Partial<Pick<Html, 'id'>>",
        "Rest",
        "Partial<Rest>",
        "Without<Html>",
        "Without<Html, 'size' | 'id2'>",
    ],
)
def test_a_field_that_a_type_leaves_out_is_not_the_one_that_is_read(tmp_path: Path, part: str) -> None:
    """The field ``size`` of ``{ size: 1 } & Omit<Html, "size">`` is the first one alone."""
    use = f"""import type {{ Html, Own, Keys, Rest, Without }} from "./html"
export type Held = {{ size: 1 }} & {part}
export type Turned = {part} & Own
export interface Under extends {part}, Own {{ more: 1 }}
export function held(x: Held) {{ x.size; x.id }}
export function turned(x: Turned) {{ x.size; x.id }}
export function under(x: Under) {{ x.size; x.id }}
"""
    links = [e for e in build_graph(tmp_path, {"html.ts": HTML, "use.ts": use}).iter_edges() if e.type == EdgeType.READS]
    found = {(e.source_id.split(":")[1], e.target_id.split(":")[1], e.confidence) for e in links}
    own = {("held", "Held.size", 1.0), ("turned", "Own.size", 1.0), ("under", "Own.size", 1.0)}
    assert found == own | {(user, "Html.id", 1.0) for user in ("held", "turned", "under")}


@pytest.mark.parametrize(
    ("part", "sure"),
    [
        ("Omit<Html, K>", 0.0),  # K is "size": it is left out
        ("Omit<Html, Exclude<Keys, K>>", 1.0),  # here it stays
        ("Omit<Html, keyof Named>", 0.6),
        ("Omit<Html, keyof Missing>", 0.6),
        ("Round<Html>", 0.6),
    ],
)
def test_a_field_that_a_type_may_leave_out_is_a_possible_one(tmp_path: Path, part: str, sure: float) -> None:
    use = f"""import type {{ Html, Keys, Named }} from "./html"
import type {{ Missing }} from "elsewhere"
type Round<T, K = "id"> = Omit<T, Exclude<K, "a"> | Loop>
type Loop = Exclude<Loop, "b">
export type Held<K extends string> = {{ size: 1 }} & {part}
export function held(x: Held<"size">) {{ x.size }}
"""
    links = [e for e in build_graph(tmp_path, {"html.ts": HTML, "use.ts": use}).iter_edges() if e.type == EdgeType.READS]
    assert {(e.target_id.split(":")[1], e.confidence) for e in links} == {("Held.size", 1.0), *([("Html.size", sure)] if sure else [])}


_BY_KEYOF = "type Held = { z: 1 } & Omit<Html, keyof X>"


@pytest.mark.parametrize(
    ("types", "code", "read"),
    [
        # each type that a part can be has its own answer
        (
            "type Each<T, K extends keyof any> = T extends unknown ? Omit<T, K> : never\ntype Held = { size: 1 } & Each<Html, 'size'>",
            "x.size; x.b",
            {"Held.size": 1.0, "Html.b": 1.0},
        ),
        ("type Held = { size: 1 } & NonNullable<Omit<Html, 'size'> | null>", "x.size", {"Held.size": 1.0}),
        ("type Held = { size: 1 } & (Omit<Html, 'size'> | Omit<Html, 'size' | 'b'>)", "x.size", {"Held.size": 1.0}),
        ("type Held = { size: 1 } & (Omit<Html, 'size'> | Html)", "x.size", {"Held.size": 1.0, "Html.size": 0.6}),
        # ``keyof`` has the names that all can see, and that each type has
        ("type Held = { size: 1 } & Pick<Html, keyof Omit<Html, 'size'>>", "x.size", {"Held.size": 1.0}),
        (
            "type Rest = Omit<Html, 'size'>\ntype Held = { size: 1 } & Pick<Html, keyof Rest>",
            "x.size; x.b",
            {"Held.size": 1.0, "Html.b": 1.0},
        ),
        (f"class X {{ size = 1 }}\n{_BY_KEYOF}", "x.size; x.b", {"Html.b": 1.0}),
        (f"class X {{ private size = 1; open() {{}} }}\n{_BY_KEYOF}", "x.size", {"Html.size": 1.0}),
        (f"class X {{ constructor(protected size: number) {{}} }}\n{_BY_KEYOF}", "x.size", {"Html.size": 1.0}),
        (f"type X = {{ o: 1 }} & ({{ size: 1 }} | {{ q: 1 }})\n{_BY_KEYOF}", "x.size", {"Html.size": 1.0}),
        (f"type X = Pick<Own, 'b'>\n{_BY_KEYOF}", "x.size; x.b", {"Html.size": 1.0}),
        (
            "interface Named { [k: string]: number }\ntype X = { a: 1 } & Named\ntype Held = { size: 1 } & Omit<Html, keyof X>",
            "x.size",
            {"Held.size": 1.0, "Html.size": 0.6},
        ),
        # an alias in itself, and one that stands for what is written there
        ("type W<T, K extends string> = Omit<T, K>\ntype Held = { z: 1 } & W<W<Html, 'color'>, 'size'>", "x.size; x.b", {"Html.b": 1.0}),
        ("type Rest = Omit<{ size: 1; b: 1 }, 'size'>\ntype Held = { size: 2 } & Rest", "x.size; x.b", {"Held.size": 1.0, "Rest.b": 1.0}),
        # with a parameter: what is written for it is a part
        ("type Ordered<T> = T & { index: 1 }\ntype Held = Ordered<Html>", "x.size; x.index", {"Html.size": 1.0, "Ordered.index": 1.0}),
        ("type Ordered<T> = T & { index: 1 }\ntype Same<T> = T\ntype Held = Ordered<Same<Html>>", "x.size", {"Html.size": 1.0}),
        ("type Ordered<T = Html> = T & { index: 1 }\ntype Held = Ordered", "x.size", {"Html.size": 1.0}),
        ("type Ordered<T> = T & { index: 1 }\ntype Held = Ordered<Html | Own>", "x.size", {"Html.size": 0.6, "Own.size": 0.6}),
        ("type Twice<T> = T & { up: Twice<Twice<T>> }\ntype Held = Twice<Html>", "x.size; x.up", {"Html.size": 1.0, "Twice.up": 1.0}),
        ("type Round<T = Round> = T & { up: T }\ntype Held = Round & Html", "x.size", {}),  # TypeScript refuses it; the build ends
        # what an argument leaves out
        ("type Sized<T> = T & { size: string }\ntype Held = Sized<Omit<Html, 'size'>>", "x.size; x.b", {"Sized.size": 1.0, "Html.b": 1.0}),
        ("type Sized<T> = T & { size: string }\ntype Rest = Omit<Html, 'size'>\ntype Held = Sized<Rest>", "x.size", {"Sized.size": 1.0}),
        (
            "type Sized<T> = T & { size: 1 }\ntype Mid<T> = Sized<Omit<T, 'size'>>\ntype Held = Mid<Html>",
            "x.size; x.b",
            {"Sized.size": 1.0, "Html.b": 1.0},
        ),
        ("type Two<T, U> = T & U\ntype Held = Two<Omit<Html, 'size'>, Own>", "x.size; x.color", {"Own.size": 1.0, "Html.color": 1.0}),
        ("type Lack<T, K extends keyof T> = Omit<T, K> & { z: 1 }\ntype Held = Lack<Html, 'size'>", "x.size; x.b", {"Html.b": 1.0}),
        # names by a condition
        (
            "type Diff<T, U> = T extends U ? never : T\ntype Held = { z: 1 } & Omit<Html, Diff<keyof Html, 'size'>>",
            "x.size; x.b",
            {"Html.size": 1.0},
        ),
        (
            "type Diff<T, U> = T extends U ? never : T\ntype Over<T, U> = Pick<T, Diff<keyof T, keyof U>> & U\ntype Held = Over<Html, Own>",
            "x.size; x.color",
            {"Own.size": 1.0, "Html.color": 1.0},
        ),
        (
            "type With<K> = K extends `b${string}` ? K : never\ntype Held = { z: 1 } & Omit<Html, With<keyof Html>>",
            "x.size; x.b",
            {"Html.size": 1.0},
        ),
        (
            "type Hidden<M> = M extends 'edit' ? 'b' : 'size'\ntype Held = { z: 1 } & Omit<Html, Hidden<'edit'>>",
            "x.size; x.b",
            {"Html.size": 1.0},
        ),
        (
            "type If<C, A, B> = C extends true ? A : B\ntype Held = { size: 1 } & Pick<Html, Exclude<keyof Html, keyof If<true, Own, { b: 1 }>>>",
            "x.size",
            {"Held.size": 1.0},
        ),
        ("type Sized<T = Omit<Html, 'size'>> = T & { size: string }\ntype Held = Sized", "x.size; x.b", {"Sized.size": 1.0, "Html.b": 1.0}),
        # one way to ask which names are left out, also where an alias or a condition gives them
        ("type Keys<T> = keyof T\ntype Held = Own & Omit<Html, Keys<Own> | Keys<{ q: 1 }>>", "x.size", {"Own.size": 1.0}),
        (
            "type Keys<T> = keyof T\ntype Held = { z: 1 } & Pick<Html, Keys<{ size: 1 }> | Keys<{ b: 1 }>>",
            "x.size; x.b",
            {"Html.size": 1.0, "Html.b": 1.0},
        ),
        (
            "type Hidden<M> = M extends 'edit' ? 'size' : 'b'\ntype Rest<T, K extends keyof T> = Own & Pick<T, K>\ntype Held = Rest<Html, Hidden<'view'>>",
            "x.size",
            {"Own.size": 1.0},
        ),
        (
            "type Begins<K> = K extends `si${infer Rest}` ? K : never\ntype Held = Own & Omit<Html, Begins<keyof Html>>",
            "x.size; x.color",
            {"Own.size": 1.0, "Html.color": 1.0},
        ),
        # a condition asks each of several, and a number can be written in two ways
        (
            "type Sel<M> = M extends 'edit' ? Html : Own\ntype Held = { z: 1 } & Sel<'edit' | undefined>",
            "x.size",
            {"Html.size": 0.6, "Own.size": 0.6},
        ),
        ("type Sel<M> = M extends 0x10 ? Html : Own\ntype Held = { z: 1 } & Sel<16>", "x.size", {"Html.size": 0.6, "Own.size": 0.6}),
        (
            "type Keys<T> = T extends unknown ? keyof T : never\ntype Held = Own & Omit<Html, Keys<{ size: 1 } | { q: 1 }>>",
            "x.size",
            {"Html.size": 0.6, "Own.size": 1.0},
        ),
        # two types with a parameter of one name
        (
            "type Ordered<T> = T & { index: 1 }\ntype Mid<T> = Ordered<Ordered<T>>\ntype Pair<A, B> = { a: A; b: B } & { r: 1 }\ntype Held = Pair<Mid<Html>, Mid<Own>>",
            "x.b.size",
            {"Pair.b": 1.0, "Own.size": 1.0},
        ),
        # `Omit` of a class has not what is private in it
        ("class Ca { private size = 1; b = 2 }\ntype Held = Omit<Ca, 'z'> & Own", "x.size", {"Own.size": 1.0}),
        ("class Ca { private size = 1; b = 2 }\ntype Held = Omit<Ca & { q: 1 }, 'z'> & Own", "x.size", {"Own.size": 1.0}),
        ("class Ca { private size = 1; b = 2 }\ntype Held = Partial<Ca> & Own", "x.size", {"Ca.size": 0.6, "Own.size": 1.0}),
        # what `keyof` has
        *(
            (f"{x}\ntype Held = {{ size: 1 }} & Pick<Html, Exclude<keyof Html, keyof X>>", "x.size", {"Held.size": 1.0, **more})
            for x, more in {
                "class X { constructor(public size = 1) {} }": {},
                "class X { constructor(readonly size = 1) {} }": {},
                "class X { private static size = 1; size = 2 }": {},
                "class X { [k: string]: any }": {"Html.size": 0.6},
                "declare const KEY: 'size'; interface X { [KEY]: 1 }": {"Html.size": 0.6},
            }.items()
        ),
        ("type X = { size: 1 } | undefined\ntype Held = { z: 1 } & Omit<Html, keyof X>", "x.size", {"Html.size": 1.0}),  # `never`
        (
            "type A = Omit<{ size: 1; b: 1 }, 'size'>\ninterface X extends A { c: 1 }\ntype Held = { z: 1 } & Omit<Html, keyof X>",
            "x.size; x.b",
            {"Html.size": 1.0},
        ),
    ],
)
def test_the_parts_of_a_type_as_the_compiler_has_them(tmp_path: Path, types: str, code: str, read: dict[str, float]) -> None:
    """Each certain link is what TypeScript 5.8 says of the place."""
    lines = ["interface Html { size: number; b: number; color: 1 }", "interface Own { size: number; b: number }", *types.split("\n")]
    files = {"types.ts": "".join(f"export {line}\n" for line in lines)}
    files["use.ts"] = f'import type {{ Held }} from "./types"\nexport function f(x: Held) {{ {code} }}\n'
    links = [e for e in build_graph(tmp_path, files).iter_edges() if e.type == EdgeType.READS and e.source_id.startswith("use.ts")]
    assert {e.target_id.split(":")[1]: e.confidence for e in links} == read


def test_each_branch_of_a_condition_is_possible_where_the_call_does_not_decide_it(tmp_path: Path) -> None:
    """``make({ kind: "text" }).kind``: which branch it is hangs on T, also in another type, beside a line that surely reads one of them."""
    lib = """type Base = { id: string }
export type Line = Base & { kind: "line"; points: number }
export type Text = Base & { kind: "text"; points: number }
export type Kept<T extends Line | Text> = T & { gone: false }
export const make = <T extends "line" | "text" = "text">(given: { kind?: T }): Kept<T extends "line" ? Line : Text> => null!
export function put<T extends Line | Text>(element: T, extra: Partial<T>): T { return element }
"""
    use = """import { make, put } from './lib'
import type { Line } from './lib'
export function sure(line: Line) { return line.kind }
export function open() { const made = make({ kind: "text" }); return [{ is: made.kind }, made.id] }
export function set(any: any) { return put(any, { points: 1 }) }
"""
    links = [e for e in build_graph(tmp_path, {"lib.ts": lib, "use.ts": use}).iter_edges() if e.type in (EdgeType.READS, EdgeType.WRITES)]
    assert {(e.source_id.split(":")[1], e.target_id.split(":")[1], e.confidence) for e in links if e.source_id.startswith("use.ts")} == {
        ("sure", "Line.kind", 1.0), ("open", "Line.kind", 0.6), ("open", "Text.kind", 0.6), ("open", "Base.id", 1.0),
        ("set", "Line.points", 0.6), ("set", "Text.points", 0.6),
    }  # fmt: skip


def test_a_type_parameter_in_the_list_of_names_is_one_of_those_that_it_extends(tmp_path: Path) -> None:
    code = "export function f<K extends 'amount' | 'unit'>(x: Cost & Pick<Price, K>) { return x.amount }"
    assert _uses(tmp_path, code) == {"reads": {"Cost.amount", "Price.amount?"}}


def test_a_parameter_that_says_nothing_of_the_members_leaves_a_field_sure(tmp_path: Path) -> None:
    """As in MikroORM: the driver D stands in a member only, so the options have the ``dbName`` of a connection, whatever D is."""
    lib = """export interface Conn { dbName?: string }
export interface All<D> extends Conn { driver?: D; debug: boolean }
export const DEFAULTS = { debug: false }
export interface Options<D> extends Pick<All<D>, Exclude<keyof All<any>, keyof typeof DEFAULTS>>, Partial<All<D>> { entities?: string[] }
export type SqliteOptions<D> = Options<D>
export class Orm<D> { constructor(options: SqliteOptions<D>) {} }
"""
    use = "import { Orm } from './lib'\nexport function make() { return new Orm({ dbName: 'a' }) }\n"
    links = [e for e in build_graph(tmp_path, {"lib.ts": lib, "use.ts": use}).iter_edges() if e.type == EdgeType.WRITES]
    assert {(e.target_id, e.confidence) for e in links if e.source_id.startswith("use.ts")} == {("lib.ts:Conn.dbName:Field", 1.0)}


@pytest.mark.parametrize(
    "net",
    [
        ("type K{i}<T> = K{j}<T> | K{j}<T>", "type K{i}<T> = keyof T", "Own & Omit<Html, K0<Own>>"),
        ("type K{i}<T> = T extends 'a{i}' ? K{j}<T> : K{j}<T | 'b{i}'>", "type K{i}<T> = T", "Own & Omit<Html, K0<'size'>>"),
        ("type K{i}<T> = Omit<K{j}<T>, 'x'> | Omit<K{j}<T>, 'y'>", "type K{i}<T> = T", "Own & Omit<K0<Html>, 'size'>"),
        (
            "type K{i} = " + " | ".join(f"'n{{i}}_{n}'" for n in range(100)),
            "type K{i} = 'size'",
            " & ".join(["Own", *(f"Omit<Html, K{i} | K24>" for i in range(24))]),
        ),
    ],
)
def test_a_net_of_names_and_of_types_that_leave_something_out_ends(tmp_path: Path, net: tuple[str, str, str]) -> None:
    """Twenty-four names, each of which names the next one twice: 2 to the 24th ways through them."""
    each, last, held = net
    lines = [each.format(i=i, j=i + 1) for i in range(24)] + [last.format(i=24), f"export type Held = {held}"]
    types = "export interface Html { size: number }\nexport interface Own { size: number }\n" + "\n".join(lines)
    use = "import type { Held } from './types'\nexport function f(x: Held) { return x.size }\n"
    start = time.process_time()
    links = [e for e in build_graph(tmp_path, {"types.ts": types, "use.ts": use}).iter_edges() if e.type == EdgeType.READS]
    assert "Html.size" not in {e.target_id.split(":")[1] for e in links if e.confidence >= 0.7} and time.process_time() - start < 5


def test_a_net_of_types_with_arguments_takes_no_time(tmp_path: Path) -> None:
    """Each type names the next one twice, so a way through all of them would be two million ways."""
    levels = "".join(f"export type A{n} = Row<A{n + 1}, A{n + 1}[]>\n" for n in range(21))
    types = f"export type Row<A, B> = {{ held: A; other: B }} & {{ r: 1 }}\n{levels}export type A21 = {{ size: 1 }}\n"
    use = "import type { A0 } from './types'\nexport function f(x: A0) { return x.r }\n"
    start = time.process_time()
    links = [e for e in build_graph(tmp_path, {"types.ts": types, "use.ts": use}).iter_edges() if e.type == EdgeType.READS]
    assert {e.target_id.split(":")[1] for e in links} == {"Row.r"}
    assert time.process_time() - start < 10


@pytest.mark.parametrize("reader", ["a_loop.ts", "z_loop.ts"])
def test_a_type_that_needs_itself_is_unknown_whichever_file_is_read_first(tmp_path: Path, reader: str) -> None:
    kit = """import type { Loop } from "./loop"
export class Shop { size = 1; next!: Shop }
export class Kit { shop = new Shop(); swap(h: Loop) { this.shop = h.next; return h.size } }
export const kit = new Kit()
export function current() { return kit.shop }
"""
    loop = """import type { current } from "./kit"
type Ordered<T> = T & { index: 1 }
export type Loop = Ordered<ReturnType<typeof current>>
"""
    files = {
        "kit.ts": kit,
        "loop.ts": loop,
        reader: 'import type { Loop } from "./loop"\nexport function read(x: Loop) { return x.size }\n',
    }
    links = [e for e in build_graph(tmp_path, files).iter_edges() if e.target_id == "kit.ts:Shop.size:Field" and e.type == EdgeType.READS]
    assert {e.source_id for e in links if e.source_id.startswith("kit.ts")} == set()


@pytest.mark.parametrize(
    ("call", "set_"),
    [
        ("put(arrow, { elbowed: true })", {"Arrow.elbowed": 1.0}),
        ("put<Arrow>(arrow, { elbowed: true })", {"Arrow.elbowed": 1.0}),
        ("put(any, { elbowed: true })", {"Arrow.elbowed": 0.6}),
        ("put(ready, { elbowed: true, id: 1 })", {"Arrow.elbowed": 0.6, "Line.id": 0.6, "Arrow.id": 0.6}),  # of that type little is known
        ("put<Line | Arrow>(sub, { elbowed: true })", {"Arrow.elbowed": 1.0}),  # what is written there counts, not the argument
        ("put({ ...sub, elbowed: true }, { elbowed: true, id: 1 })", {"Arrow.elbowed": 0.6, "Arrow.id": 0.6, "Line.id": 0.6}),
        ("twice(sub, arrow, { elbowed: true })", {"Arrow.elbowed": 0.6}),  # which of the two it is hangs on more than their names
        ("twice(sub, sub, { elbowed: true })", {"Sub.elbowed": 1.0}),
        ("told(() => arrow, { elbowed: true })", {"Arrow.elbowed": 0.6}),
        ("more(arrow, 'elbowed', arrow, { elbowed: true })", {"Arrow.elbowed": 1.0}),  # ``keyof T`` and ``NoInfer<T>`` say nothing
        ("marked(sub, arrow, { elbowed: true })", {"Arrow.elbowed": 0.6}),  # a plain ``T`` counts before ``Readonly<T>``
        ("new Store<Arrow>().set<Line>({ points: 1 }, line)", {}),  # what is written there is for U, not for the T of the Store
        ("list({ items: [1], size: 1, elbowed: true })", {"Arrow.elbowed": 1.0, "Props.items": 1.0, "Props.size": 1.0}),
    ],
)
def test_a_type_parameter_is_what_the_call_says_that_it_is(tmp_path: Path, call: str, set_: dict[str, float]) -> None:
    lib = """export interface Line { id: number; points: number }
export interface Arrow { id: number; elbowed: boolean }
type Ready<T, K extends keyof T> = { [P in K]-?: NonNullable<T[P]> } & { [P in keyof T]: T[P] }
type Props<T, K extends string> = { items: T[]; size: number } & Omit<Arrow, K>
export function put<T extends Line | Arrow>(element: T, extra: Partial<T> & { more?: number }): T { return element }
export function list<T>(p: Props<T, "id">): void {}
export type Known = Ready<Arrow, "id">
export interface Sub extends Arrow { elbowed: true }
export function twice<T extends Line | Arrow>(one: T, other: T, extra: Partial<T>): void {}
export function told<T extends Line | Arrow>(make: () => T, extra: Partial<T>): void {}
export function marked<T extends Line | Arrow>(element: Readonly<T>, other: T, extra: Partial<T>): void {}
export function more<T extends Line | Arrow>(element: T, key: keyof T, other: NoInfer<T>, extra: Partial<T>): void {}
export class Store<T extends Line | Arrow> { set<U>(extra: Partial<T>, other: U): void {} }
"""
    use = f"""import {{ list, marked, more, put, Store, told, twice, type Arrow, type Known, type Line, type Sub }} from './lib'
export function use(arrow: Arrow, line: Line, sub: Sub, any: any, ready: Known) {{ return {call} }}
"""
    links = [e for e in build_graph(tmp_path, {"lib.ts": lib, "use.ts": use}).iter_edges() if e.type == EdgeType.WRITES]
    assert {e.target_id.split(":")[1]: e.confidence for e in links} == set_


def test_overloaded_tuple_returns_keep_shared_member_declarations(tmp_path: Path) -> None:
    lib = """
interface Dataset { value: unknown }
interface Options { abortEarly: boolean }
interface Standard { vendor: string }
interface Base {
  readonly '~run': (data: Dataset, options: Options) => void;
  readonly '~standard': Standard;
}
interface StringSchema extends Base { type: 'string' }
type First<T extends readonly unknown[]> = T[0];
type Piped<T extends readonly [Base, ...unknown[]]> = Omit<First<T>, '~run' | '~standard'> & {
  readonly '~run': (data: Dataset, options: Options) => void;
  readonly '~standard': Standard;
};
export function string(): StringSchema { return null!; }
export function pipe<Schema extends Base, Item>(schema: Schema, item: Item): Piped<readonly [Schema, Item]>;
export function pipe<Schema extends Base, Items extends readonly unknown[]>(
  schema: Schema, ...items: Items
): Piped<readonly [Schema, ...Items]>;
export function pipe<Schema extends Base, Items extends readonly unknown[]>(
  ...pipeline: [Schema, ...Items]
): Piped<readonly [Schema, ...Items]> { return null!; }
"""
    use = """
import { pipe, string } from './lib';
const schema = pipe(string(), {});
schema['~run']({ value: ' ' }, { abortEarly: true });
({ '~standard': { vendor: 'v' } } satisfies typeof schema);

interface FirstOptions { id: string }
interface SecondOptions { id: string }
interface FirstResult { run(options: FirstOptions): void; meta: FirstOptions }
interface SecondResult { run(options: SecondOptions): void; meta: SecondOptions }
declare const unknownResult: FirstResult | SecondResult;
unknownResult.run({ id: 'id' });
({ meta: { id: 'id' } } satisfies typeof unknownResult);
"""
    graph = build_graph(tmp_path, {"lib.ts": lib, "use.ts": use})
    writes = {e.target_id.split(":")[1]: e.confidence for e in graph.iter_edges() if e.type == EdgeType.WRITES}
    assert writes == {"Dataset.value": 1.0, "Options.abortEarly": 1.0, "Piped.~standard": 1.0, "Standard.vendor": 1.0}


@pytest.mark.parametrize("ann", ["Box | Oval", "Any"])
@pytest.mark.parametrize("begin", ["let c: {ann}\n  c = make()", "let c: {ann} = make()", "const c: {ann} = make()"])
def test_a_variable_with_a_written_type_is_one_of_its_parts_whatever_is_put_there(tmp_path: Path, ann: str, begin: str) -> None:
    """As in excalidraw: ``let container: ExcalidrawGenericElement`` gets a ``NonDeleted<..>``, and is no more than an element."""
    lib = """type Base = Readonly<{ id: string; gone: boolean }>
export type Box = Base & { type: "box"; round: number }
export type Oval = Base & { type: "oval" }
export type Any = Box | Oval
export type Live<T extends Any> = T & { gone: false }
export function make(): Live<Box> { return null! }
"""
    use = f"import {{ make, type Any, type Box, type Oval }} from './lib'\nexport function use() {{\n  {begin.format(ann=ann)}\n  return c.gone\n}}\n"
    links = [e for e in build_graph(tmp_path, {"lib.ts": lib, "use.ts": use}).iter_edges() if e.type == EdgeType.READS]
    assert {e.target_id.split(":")[1]: e.confidence for e in links} == {"Base.gone": 1.0}


def test_a_type_with_something_left_out_need_not_be_the_part_that_it_is_made_of(tmp_path: Path) -> None:
    lib = """export interface Box { size: number; id: number }
export interface Cup { size: number; q?: number }
export function make(): Omit<Box & { made: true }, "id"> { return null! }
"""
    use = "import { make, type Box, type Cup } from './lib'\nexport function use() { const c: Box | Cup = make(); return c.size }\n"
    links = [e for e in build_graph(tmp_path, {"lib.ts": lib, "use.ts": use}).iter_edges() if e.type == EdgeType.READS]
    assert {e.target_id.split(":")[1]: e.confidence for e in links} == {"Box.size": 0.6, "Cup.size": 0.6}


@pytest.mark.parametrize(
    ("extra", "set_"),
    [
        ("Partial<T>", {"Base.id": 1.0, "Arrow.elbowed": 0.6}),
        ("T & { more?: 1 }", {"Base.id": 0.6, "Arrow.elbowed": 0.6}),
        ("Omit<T, 'id'> & Partial<Pick<Base, 'id'>>", {"Base.id": 1.0, "Arrow.elbowed": 0.6}),  # that part does not hang on T
        ("Omit<T, 'id'> & Partial<Pick<Line | Arrow, 'id'>>", {"Base.id": 1.0, "Arrow.elbowed": 0.6}),
        ("Update<T>", {"Base.id": 1.0, "Arrow.elbowed": 0.6}),
        ("Partial<Arrow>", {"Base.id": 1.0, "Arrow.elbowed": 1.0}),
        ("{ id: string; elbowed: boolean } & Pick<T, 'more'>", {}),  # those of the function itself, which are no symbols
    ],
)
def test_what_only_one_of_several_has_is_open_where_a_type_parameter_can_be_more(
    tmp_path: Path, extra: str, set_: dict[str, float]
) -> None:
    """``put(arrow, { elbowed: true })`` with ``T extends Line | Arrow``: a T that is more than an Arrow can declare ``elbowed`` itself."""
    lib = f"""type Base = {{ id: string }}
export type Line = Base & {{ points: number }}
export type Arrow = Base & {{ elbowed: boolean }}
type Update<T> = Partial<T>
export function put<T extends Line | Arrow>(element: T, extra: {extra}): T {{ return element }}
"""
    use = "import { put } from './lib'\nexport function use(any: any) { return put(any, { id: '1', elbowed: true }) }\n"
    links = [e for e in build_graph(tmp_path, {"lib.ts": lib, "use.ts": use}).iter_edges() if e.type == EdgeType.WRITES]
    assert {e.target_id.split(":")[1]: e.confidence for e in links} == set_


@pytest.mark.parametrize(
    ("types", "code", "read"),
    [
        ("type Text = Base & Readonly<{ kind: 1 }>\ntype Held = { box: 1 } & Text", "x.kind; x.box", {"Text.kind": 1.0, "Held.box": 1.0}),
        ("type Text = Base & Readonly<{ kind: 1 }>\ntype Held = Text & { box: 1 }", "x.kind", {"Text.kind": 1.0}),
        (
            "type A = Base & { a: 1 }\ntype B = { b: 1 } & A\ntype Held = { c: 1 } & B",
            "x.a; x.b; x.c",
            {"A.a": 1.0, "B.b": 1.0, "Held.c": 1.0},
        ),
        ("type Text = Base & { kind: 1 }\ntype Held = { kind: 1 } & Text", "x.kind", {"Text.kind": 1.0, "Held.kind": 1.0}),  # it is both
        ("type A = { kind: 1 }\ntype B = { kind: 1 }\ntype Held = Base & (A | B)", "x.kind", {"A.kind": 0.6, "B.kind": 0.6}),  # one of them
        (
            "type A = { kind: 1 }\ntype B = { kind: 1 }\ntype C = Base & (A | B)\ntype Held = { b: 1 } & C",
            "x.kind",
            {"A.kind": 0.6, "B.kind": 0.6},
        ),
        (
            "type A = { kind: 1 }\ninterface B { kind: 1 }\ninterface C extends B { c: 1 }\ntype Held = A & C",
            "x.kind",
            {"A.kind": 1.0, "B.kind": 1.0},
        ),
        # what each value has beside one of several is certain
        ("type Held = { kind: 1 } & ({ kind: 1; a: 1 } | { kind: 1; b: 1 })", "x.kind", {"Held.kind": 1.0}),
        (
            "type A = { kind: 1 }\ntype B = { kind: 1 }\ntype Held = { kind: 1 } & (A | B)",
            "x.kind",
            {"Held.kind": 1.0, "A.kind": 0.6, "B.kind": 0.6},
        ),
        ("type A = { kind: 1 }\ntype B = { b: 1 }\ntype Held = { kind: 1 } & (A | B)", "x.kind", {"Held.kind": 1.0, "A.kind": 0.6}),
        (
            "type A = { kind: 1 }\ntype B = { kind: 1 }\ntype C = { c: 1 }\ntype Held = A & B & (C | Base)",
            "x.kind",
            {"A.kind": 1.0, "B.kind": 1.0},
        ),
        ("type A = { kind: 1 }\ntype C = A & { c: 1 }\ntype D = A & { d: 1 }\ntype Held = Base & (C | D)", "x.kind", {"A.kind": 1.0}),
        ("type A = { a: 1 }\ntype B = { b: 1 }\ntype Held = Base & (A | B)", "x.a", {"A.a": 1.0}),  # it can be no other
        ("type Rest = Base & Omit<{ kind: 1; b: 1 }, 'kind'>\ntype Held = { kind: 2 } & Rest", "x.kind", {"Held.kind": 1.0}),
        ("type Held = Base & { a: { kind: 1 }; kind: 2 }", "x.a.kind", {"Held.a": 1.0}),  # that of an object in it is no field of it
        ("type Wrap<T> = { in: T }\ntype Held = Wrap<{ kind: 1 }> & { kind: 2 }", "x.in.kind", {"Wrap.in": 1.0}),
        ("type Line = Base & { end: 1 }\ntype Held = Line & { arrow: 1 }", 'one<Held>("arrow").end', {"Line.end": 1.0}),
    ],
)
def test_a_field_belongs_to_the_type_that_it_is_written_in(tmp_path: Path, types: str, code: str, read: dict[str, float]) -> None:
    """Also where that type is a part of another one: ``Held = { box: 1 } & Text``."""
    files = {"types.ts": "\n".join(f"export {line}" for line in ["type Base = { id: 1 }", *types.split("\n")]) + "\n"}
    files["use.ts"] = (
        f'import type {{ Held }} from "./types"\nexport function f(x: Held) {{ {code} }}\nfunction one<T>(kind: string): T {{ return null as any }}\n'
    )
    links = [e for e in build_graph(tmp_path, files).iter_edges() if e.type == EdgeType.READS]
    assert {e.target_id.split(":")[1]: e.confidence for e in links} == read


def test_a_field_and_a_type_with_its_arguments_are_looked_up_once_however_often_they_are_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fields: list[tuple[str, str]] = []
    arguments: list[str] = []
    find, read = ts_field_uses._field, TsCallTracer._as_argument

    def counted_field(graph: KnowledgeGraph, path: str, name: str, *, static: bool) -> Any:
        fields.append((path, name))
        return find(graph, path, name, static=static)

    def counted_argument(tracer: TsCallTracer, ty: Any) -> Any:
        arguments.append(f"{ty[0].path}:{ty[1].start_byte}")
        return read(tracer, ty)

    monkeypatch.setattr(ts_field_uses, "_field", counted_field)
    monkeypatch.setattr(TsCallTracer, "_as_argument", counted_argument)
    types = [
        "type Base = { id: 1; at: 1 }",
        "type Ordered<T> = T & { index: string }",
        "type Held = Ordered<Base> & { kind: 1 }",
        "type Rest = Omit<Ordered<Base>, 'at'>",
        "type Some = Partial<Ordered<Base>>",
    ]
    uses = (f"export function f{n}(x: Held, y: Rest, z: Some) {{ return [x.id, x.kind, y.id, y.index, z.at] }}\n" for n in range(9))
    files = {
        "types.ts": "".join(f"export {line}\n" for line in types),
        "use.ts": 'import type { Held, Rest, Some } from "./types"\n' + "".join(uses),
    }
    links = [e for e in build_graph(tmp_path, files).iter_edges() if e.type == EdgeType.READS]
    assert Counter((e.target_id.split(":")[1], e.confidence) for e in links) == {
        (name, 1.0): 9 for name in ("Base.id", "Base.at", "Ordered.index", "Held.kind")
    }
    assert max(Counter(fields).values()) == 1
    assert max(Counter(arguments).values()) == 1


@pytest.mark.parametrize(
    ("base", "code", "read"),
    [
        ("Omit<Shape, 'name'>", "x.area; x.side", {"Shape.area": 1.0, "Held.side": 1.0}),
        (
            "Omit<Shape, 'area'>",
            "(x as any as Held & { area: 1 }).area; x.name",
            {"Shape.name": 1.0},
        ),  # what is left out is no use of the field
        ("Pick<Shape, 'area'>", "x.area", {"Shape.area": 1.0}),
        ("Partial<Shape>", "x.area", {"Shape.area": 1.0}),
        ("Rest", "x.name", {"Shape.name": 1.0}),  # a name for such a type
        ("Of<Shape>", "x.data; x.meta", {"Of.data": 1.0, "Of.meta": 1.0}),
        ("Ordered<Shape>", "x.area; x.index", {"Shape.area": 1.0, "Ordered.index": 1.0}),
        ("Shape", "x.area", {"Shape.area": 1.0}),
        ("Of<Shape>, Shape", "x.meta; x.area", {"Of.meta": 1.0, "Shape.area": 1.0}),
        ("Away<Shape>", "x.area; x.side", {"Held.side": 1.0}),  # of a package: what it has is not known
    ],
)
def test_an_interface_has_the_fields_of_its_one_base(tmp_path: Path, base: str, code: str, read: dict[str, float]) -> None:
    """Whatever is written behind ``extends``: a type with something left out, or with what stands for its parameters."""
    types = f"""import type {{ Away }} from "away"
export interface Shape {{ area: number; name: string }}
export interface Of<T> {{ data: T; meta: string }}
export type Ordered<T> = T & {{ index: string }}
export type Rest = Omit<Shape, "area">
export interface Held extends {base} {{ side: number }}
export interface Below extends Held {{ below: number }}
export type Joined = Held & {{ on: boolean }}
"""
    use = "import type { Below, Held, Joined } from './types'\n" + "".join(
        f"export function f{n}(x: {of}) {{ {code} }}\n" for n, of in enumerate(("Held", "Below", "Joined"))
    )
    links = [e for e in build_graph(tmp_path, {"types.ts": types, "use.ts": use}).iter_edges() if e.type == EdgeType.READS]
    for user in ("f0", "f1", "f2"):
        assert {e.target_id.split(":")[1]: e.confidence for e in links if e.source_id == f"use.ts:{user}:Function"} == read, user


def test_a_method_is_called_through_a_base_with_arguments(tmp_path: Path) -> None:
    """Also where two declarations of the interface are one, and only the second names the base."""
    types = "export interface Store<T> { get(): T }\nexport interface Till { side: number }\nexport interface Till extends Store<number> { open: 1 }\n"
    use = "import type { Till } from './types'\nexport function f(x: Till) { return x.get() + x.side }\n"
    links = {
        (e.type, e.target_id.split(":")[1]): e.confidence
        for e in build_graph(tmp_path, {"types.ts": types, "use.ts": use}).iter_edges()
        if ":f:" in e.source_id
    }
    assert links[EdgeType.CALLS, "Store.get"] >= 0.7
    assert links[EdgeType.READS, "Till.side"] == 1.0
