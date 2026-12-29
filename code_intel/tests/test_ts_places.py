"""What outlives a syntax tree of TypeScript or JavaScript names a node by its place, and the node is found again there in the next tree of the file."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from tree_sitter import Node

from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_graph
from pipeline.languages.ts_calls import TsCallTracer
from pipeline.languages.ts_given import Given
from pipeline.ts_parser import parse_file
from pipeline.ts_scopes import extent, node_at

ODD = {
    "whole.ts": "'x'",
    "no value.ts": "const x = ;\nconst y = 1\n",
    "no bracket.ts": "function f(a { return a }\nclass A { m( {} }\n",
    "open.ts": "import { a from 'b'\nexport const c = (\n",
    "nested.tsx": "const a = `${`${b}`}`!, c = [[, ,], ,], d = <A><B /></A>\nimport('x').then(((y)))\n",
    "mended.ts": 'export type * from "./x"\ninterface A {\n  (): A\n  <T>(x: T): B\n}\nlet a: import("./shop").Order[] = []\n',
    "page.vue": '<template><p @click="go(1)">{{ a.b }}</p></template>\n<script setup lang="ts">\nconst a = make({ x: 1 });\nconst b = ;\n</script>\n',
}


def _named(root: Node) -> list[Node]:
    found = [root]
    for node in found:  # it grows
        found += node.named_children
    return found


@pytest.mark.parametrize("path", ODD)
def test_each_node_is_found_in_the_next_tree(path: str) -> None:
    """Also in code that is no code, in what is mended before it is parsed, and in a component, whose tree is of a part of the file."""
    one, two = (parse_file(f"frontend/{path}", ODD[path].encode()).tree.root_node for _ in range(2))
    there = _named(two)
    assert [node_at(two, extent(node)) for node in _named(one)] == there and len({extent(node) for node in there}) == len(there)


def test_a_place_that_nobody_has_is_an_error() -> None:
    """The parser puts a name of no width into broken code. Beside it stands another node, and that one is not meant."""
    root = parse_file("frontend/a.ts", b"f(a.`${").tree.root_node
    lost = [node for node in _named(root) if node.is_missing]
    assert lost
    for node in lost:
        with pytest.raises(LookupError):
            node_at(root, extent(node))


def _nodes_in(held: object) -> int:
    if isinstance(held, Node):
        return 1
    if isinstance(held, dict):
        return _nodes_in(list(held.items()))
    return sum(map(_nodes_in, held)) if isinstance(held, (list, tuple, set, frozenset)) else 0


@pytest.mark.parametrize(
    ("files", "called"),
    [
        (
            {"a.ts": "export const enclosing = function named() { return [named].map(run => run()) }\nenclosing()\n"},
            {("a.ts:a.ts:File", "a.ts:enclosing:Function")},
        ),
        (
            {
                "a.ts": "class A { go() {} }\nexport function f() {\n  const make = () => new A()\n  return [make].map((run) => run().go())\n}\n"
            },
            {
                ("a.ts:f.make:Function", "a.ts:A:Class"),
                ("a.ts:f:Function", "a.ts:f.make:Function"),
                ("a.ts:f:Function", "a.ts:A.go:Method"),
            },
        ),
        (  # a variable that holds it, and an assignment that puts it there
            {
                "a.ts": "class A { go() {} }\nexport function f() {\n  let make = () => new A()\n  return [make].map((run) => run().go())\n}\n",
                "b.ts": "class B { go() {} }\nexport function g() {\n  let make = null\n  return [make = () => new B()].map((run) => run().go())\n}\n",
            },
            {("a.ts:f:Function", "a.ts:A.go:Method"), ("b.ts:g:Function", "b.ts:B.go:Method")},
        ),
        (  # an object brings it into another file
            {
                "a.ts": "export class A { go() {} }\nexport const other = function again() { return { again, one: new A() } }\n",
                "b.ts": "import { other } from './a'\nexport function g() { const { again } = other(); again().one.go() }\n",
            },
            {("a.ts:other:Function", "a.ts:A:Class"), ("b.ts:g:Function", "a.ts:other:Function")},
        ),
        (  # a factory puts functions on what it makes: one inside a function, one that a function gives back, one of the file
            {
                "package.json": '{"name": "made"}',
                "a.js": """export function inside() {
  const make = (install) => { const api = {}; install(api); return api }
  return make((api) => { api.tool = { run: () => 1 } }).tool.run()
}
const pick = () => { const make = function (install) { const api = {}; install(api); return api }; return make }
export function given() { return pick()((api) => { api.last = { run() { return 3 } } }).last.run() }
const build = (install) => { const api = {}; install(api); return api }
export function own() { return build((api) => { api.other = { run: () => 1 } }).other.run() }
""",
            },
            {
                ("a.js:inside:Function", "a.js:inside.api.tool.run:Function"),
                ("a.js:given:Function", "a.js:given.api.last.run:Function"),
                ("a.js:own:Function", "a.js:own.api.other.run:Function"),
            },
        ),
    ],
)
def test_a_type_holds_no_node(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files: dict[str, str], called: set[tuple[str, str]]) -> None:
    """A function inside another one is known by its place, wherever its type goes: to what a call gives a function, and to what an object holds."""
    held: list[object] = []

    def looked_at(given: Given, finish: Callable[[Given], list[str]] = Given.finish) -> list[str]:
        tracer: TsCallTracer = given.tr
        held.extend([tracer._types, *(walker.pending for calls in given._calls.values() for walker, _ in calls)])
        assert _nodes_in(held) == 0
        return finish(given)

    monkeypatch.setattr(Given, "finish", looked_at)
    graph = build_graph(tmp_path, files)
    assert any(held) and called <= {(e.source_id, e.target_id) for e in graph.iter_edges() if e.type == EdgeType.CALLS}
