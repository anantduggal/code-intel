"""From TypeScript source to the answer: who calls a method through an interface or a base, as `callers`, `impact` and `trace` say it."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.advanced.trace import trace
from code_intel.cli_graph.queries import callers_data, impact_data
from code_intel.constants import EdgeType
from code_intel.db import KuzuAdapter
from code_intel.graph import KnowledgeGraph
from code_intel.graph_diff import load_graph
from code_intel.tests.differential import Repo, build
from code_intel.tests.graph_fixture import build_graph

FILES = {
    "own.ts": """export interface Router<T> { add(route: T): void }
export type Shape = { area(): number }
export interface Table { add: (row: string) => void; drop?(row: string): void }
export interface Wide extends Router<string> { match(): void }
export abstract class Job {
  abstract run(): void
  go() { this.run() }
  own() { return 1 }
  static make() { return 1 }
}
export class Smart<T> implements Router<T> { add(route: T) {} }
export class Both implements Wide { add(route: string) {} match() {} }
export class Square implements Shape { area() { return 1 } }
export class Rows implements Table { add = (row: string) => {}; drop(row: string) {} }
export class Send extends Job { run() {} own() { return 2 } static make() { return 2 } }
export class Late extends Send { own() { return 3 } }
export class Plain { add(route: string) {} }
export class Taken extends Plain implements Router<string> {}
export class Apart { add(route: string) {} }
export class Beside extends Plain { static add(route: string) {} }
export class Box { get size() { return 1 } set size(n: number) {} }
export class Big extends Box { set size(n: number) {} get size() { return 2 } }
""",
    "use.ts": """import { type Box, Job, type Late, type Router, type Send, type Shape, type Smart, type Table } from "./own"
export function by_interface(r: Router<string>) { r.add("x") }
export function by_type(s: Shape) { return s.area() }
export function by_property(t: Table) { t.add("x") }
export function by_optional(t: Table) { t.drop?.("x") }
export function by_abstract(j: Job) { j.run() }
export function by_base(j: Job) { return j.own() }
export function by_middle(s: Send) { return s.own() }
export function by_last(l: Late) { return l.own() }
export function by_class(s: Smart<string>) { s.add("x") }
export function by_static() { return Job.make() }
export function by_reading(b: Box) { return b.size }
export function by_writing(b: Box) { b.size = 2 }
""",
}
SURE = ""


def test_each_caller_through_an_interface_or_a_base_is_named(tmp_path: Path) -> None:
    graph = build_graph(tmp_path, FILES)
    expected = {
        "Smart.add": {"by_class": SURE, "by_interface": "Router.add"},
        "Both.add": {"by_interface": "Router.add"},  # through ``Wide``, which has it from ``Router``
        "Square.area": {"by_type": "Shape.area"},
        "Rows.add": {"by_property": "Table.add"},
        "Rows.drop": {"by_optional": "Table.drop"},
        "Send.run": {"by_abstract": "Job.run", "Job.go": "Job.run"},
        "Job.own": {"by_base": SURE},
        "Send.own": {"by_middle": SURE, "by_base": "Job.own"},
        "Late.own": {"by_last": SURE, "by_middle": "Send.own", "by_base": "Job.own"},
        "Plain.add": {"by_interface": "Router.add"},  # ``Taken`` has it from ``Plain``, and is a ``Router``
        "Apart.add": {},
        "Beside.add": {},
        "Job.make": {"by_static": SURE},
        "Send.make": {},  # ``Job.make()`` runs that of ``Job``
        "Big.size": {"by_writing": "Box.size#2"},
        "Big.size#2": {"by_reading": "Box.size"},  # the getter for the getter, in whatever order they stand
    }
    with KuzuAdapter(tmp_path / "graph.db") as db:
        db.init_db()
        db.bulk_load(graph)
        for method, callers in expected.items():
            node = f"own.ts:{method}:Method"
            rows = callers_data(db, node)["callers"]
            assert {r["id"].split(":")[1]: r.get("through", ":").split(":")[1] for r in rows} == callers, method
            assert {r["id"].split(":")[1] for r in rows if r["confidence"] >= 0.7} == {
                c for c, through in callers.items() if through == SURE
            }
            assert all(r["called_at"] for r in rows)
        assert impact_data(db, "own.ts:Late.own:Method")["counts"]["likely_affected"] >= 2
        best = trace(db, "use.ts:by_base:Function", "own.ts:Late.own:Method").paths[0]
        assert [h.node.id.split(":")[1] for h in best.hops] == ["by_base", "Late.own"]


def _dispatch(graph: KnowledgeGraph) -> tuple[set[tuple], set[tuple]]:
    links = {
        (e.source_id, e.target_id, e.confidence, tuple(sorted((e.metadata or {}).items())))
        for e in graph.get_edges(edge_type=EdgeType.IMPLEMENTS)
    }
    return links, {(n.id, mark) for n in graph.iter_nodes() if (mark := (n.metadata or {}).get("dispatches"))}


@pytest.mark.parametrize("first", ["plain.ts", "taken.ts", "router.ts"])
def test_an_update_leaves_the_methods_that_a_fresh_build_finds(tmp_path: Path, first: str) -> None:
    """``Plain.add`` runs for ``Router.add`` because of ``Taken``: each of the three is in a file of its own, and is changed alone."""
    router = "export interface Router { add(route: string): void }\n"
    plain = "export class Plain { add(route: string) {} }\n"
    taken = (
        'import { Plain } from "./plain"\nimport type { Router } from "./router"\nexport class Taken extends Plain implements Router {}\n'
    )
    changed = {
        "plain.ts": ("export class Plain { put(route: string) {} }\n", plain),
        "taken.ts": ('import { Plain } from "./plain"\nexport class Taken extends Plain {}\n', taken),
        "router.ts": ("export interface Router { put(route: string): void }\n", router),
    }
    repo = Repo(tmp_path / "repo")
    for name, text in {"router.ts": router, "plain.ts": plain, "taken.ts": taken}.items():
        repo.write(name, text)
    repo.commit("start")
    build(repo.path, tmp_path / "kept" / "graph.db", incremental=False)
    links, marks = _dispatch(load_graph(tmp_path / "kept"))
    assert ("plain.ts:Plain.add:Method", "router.ts:Router.add:Method") in {link[:2] for link in links} and marks
    for step, text in enumerate((changed[first][0], changed[first][1], "// moved\n" + changed[first][1])):
        repo.write(first, text)
        repo.commit(f"step {step}")
        build(repo.path, tmp_path / "kept" / "graph.db", incremental=True)
        build(repo.path, tmp_path / f"fresh{step}" / "graph.db", incremental=False)
        kept, fresh = (_dispatch(load_graph(tmp_path / place)) for place in ("kept", f"fresh{step}"))
        assert kept == fresh, step
        assert bool(fresh[1]) == (step > 0)
