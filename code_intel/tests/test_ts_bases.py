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
    assert _bases(graph, EdgeType.IMPLEMENTS) == {("Option:Class", "Shape:Interface"), ("Option:Class", "Named:TypeAlias")}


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
