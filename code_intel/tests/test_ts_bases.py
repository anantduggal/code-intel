"""A TypeScript class or interface is linked to what its head names: what it extends and what it implements."""

from __future__ import annotations

from pathlib import Path

from code_intel.constants import EdgeType
from code_intel.graph import KnowledgeGraph
from code_intel.graph_diff import load_graph
from code_intel.tests.differential import Repo, build
from code_intel.tests.graph_fixture import build_graph

FILES = {
    "lib.ts": """export class Param { text() {} }
export interface Shape<T> { area(): number }
export type Named = { name(): string }
export default class Deep {}
export const Again = Param
export function mixed(base: any) { return base }
""",
    "all.ts": 'export * from "./lib"\n',
    "view.jsx": """import React from "react"
export class View extends React.Component { render() { return <b /> } }
export class Page extends View { render() { return <i /> } }
""",
    "use.ts": """import Deep, { Param, Shape as Form, type Named } from "./lib"
import * as lib from "./lib"
import { Param as Passed, Again, mixed } from "./all"
export class Option extends Param implements Form<number>, Named { text() {} area() { return 1 } name() { return "" } }
export class Far extends lib.Param { constructor() { super() } }
export class Near extends Deep {}
export class Through extends Passed {}
export class Second extends Again {}
export class Unknown extends mixed(Param) {}
export class Failure extends Error {}
export interface Big<T> extends Form<T>, Named { more(): void }
export function inside() {
  class Param { }
  class Inner extends Param { }
  return new Inner()
}
""",
}


def _bases(graph: KnowledgeGraph, kind: EdgeType) -> set[tuple[str, str]]:
    return {(e.source_id.split(":", 1)[1], e.target_id.split(":", 1)[1]) for e in graph.get_edges(edge_type=kind)}


def test_a_class_or_interface_is_linked_to_what_its_head_names(tmp_path: Path) -> None:
    graph = build_graph(tmp_path, FILES)
    assert _bases(graph, EdgeType.EXTENDS) == {
        ("Option:Class", "Param:Class"),
        ("Far:Class", "Param:Class"),
        ("Near:Class", "Deep:Class"),
        ("Through:Class", "Param:Class"),
        ("Second:Class", "Param:Class"),
        ("Big:Interface", "Shape:Interface"),
        ("Big:Interface", "Named:TypeAlias"),
        ("Page:Class", "View:Class"),
        ("inside.Inner:Class", "inside.Param:Class"),  # of the two, the one that is known there
    }
    assert _bases(graph, EdgeType.IMPLEMENTS) == {
        ("Option:Class", "Shape:Interface"),
        ("Option:Class", "Named:TypeAlias"),
        ("Option.area:Method", "Shape.area:Method"),  # and a method to the one it takes the place of
        ("Option.name:Method", "Named.name:Method"),
        ("Option.text:Method", "Param.text:Method"),
        ("Page.render:Method", "View.render:Method"),
    }


def _dead(tmp_path: Path, code: str) -> set[str]:
    nodes = build_graph(tmp_path, {"a.ts": code}).iter_nodes()
    return {n.id.split(":")[1] for n in nodes if (n.metadata or {}).get("dead_status") == "dead"}


def test_what_a_used_class_is_built_on_and_what_runs_for_an_interface_is_not_dead(tmp_path: Path) -> None:
    code = """interface Job { run(): number }
class Parent { stop() { return 0 } }
class Live extends Parent implements Job { run() { return 1 } rest() { return 2 } }
class Sub extends Live {}
class Idle extends Parent implements Job { run() { return 3 } }
class Below extends Idle {}
function start(j: Job) { return j.run() }
start(new Sub())
"""
    assert _dead(tmp_path, code) == {"Live.rest", "Parent.stop", "Idle", "Idle.run", "Below"}


def test_a_method_that_takes_the_place_of_code_is_in_use_only_if_somebody_calls_that(tmp_path: Path) -> None:
    code = """class Client {
  load() { return 1 }
  wipe() { return 2 }
  ask() { return 3 }
}
class Mid extends Client {
  ask() { return super.ask() }
  wipe() { return super.wipe() }
}
class Own extends Mid {
  load() { return super.load() }
  wipe() { return super.wipe() }
  ask() { return super.ask() }
}
function use(c: Client) { return c.load() + c.ask() }
use(new Own())
"""
    assert _dead(tmp_path, code) == {"Client.wipe", "Mid.wipe", "Own.wipe"}


def test_an_update_leaves_the_links_that_a_fresh_build_finds(tmp_path: Path) -> None:
    repo = Repo(tmp_path / "repo")
    for name, text in {
        "base.ts": "export class Client {\n  url(path: string) { return path }\n}\n",
        "all.ts": 'export * from "./base"\n',
        "api.ts": 'import { Client } from "./all"\nexport class Api extends Client {\n  url(path: string) { return "/api" + path }\n}\n',
        "own.ts": 'import { Api } from "./api"\nexport class Own extends Api {}\n',
        "main.py": "x = 1\n",
    }.items():
        repo.write(name, text)
    repo.commit("start")
    build(repo.path, tmp_path / "kept" / "graph.db", incremental=False)
    for step, (name, text, found) in enumerate(
        (
            (
                "base.ts",
                "// moved\n\nexport class Client {\n  url(path: string) { return path + '?' }\n}\n",
                {("Api", "Client"), ("Own", "Api")},
            ),
            ("main.py", "x = 2\n", {("Api", "Client"), ("Own", "Api")}),  # none of the classes' files
            ("base.ts", "export class Renamed {}\n", {("Own", "Api")}),
            ("base.ts", "export class Client {}\n", {("Api", "Client"), ("Own", "Api")}),
            ("own.ts", 'import { Client } from "./all"\nexport class Own extends Client {}\n', {("Api", "Client"), ("Own", "Client")}),
        )
    ):
        repo.write(name, text)
        repo.commit(name)
        build(repo.path, tmp_path / "kept" / "graph.db", incremental=True)
        build(repo.path, tmp_path / f"fresh{step}" / "graph.db", incremental=False)
        links = [
            {
                (e.source_id.split(":")[1], e.target_id.split(":")[1])
                for e in load_graph(tmp_path / place).get_edges(edge_type=EdgeType.EXTENDS)
            }
            for place in ("kept", f"fresh{step}")
        ]
        assert links == [found, found], (step, name)
