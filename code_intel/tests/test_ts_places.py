"""What outlives a syntax tree of TypeScript or JavaScript names a node by its place, and the node is found again there in the next tree of the file."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple, cast

import pytest
from tree_sitter import Node

from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_graph
from pipeline.languages.ts_calls import Module, TsCallTracer
from pipeline.languages.ts_changed import Changes
from pipeline.languages.ts_given import Given
from pipeline.languages.ts_sends import Sends
from pipeline.ts_parser import parse_file
from pipeline.ts_scopes import extent, node_at

ODD = {
    "whole.ts": "'x'",
    "no value.ts": "const x = ;\nconst y = 1\n",
    "no bracket.ts": "function f(a { return a }\nclass A { m( {} }\n",
    "invented.ts": "f(a.`${",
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


class _Made(NamedTuple):
    """A node of a made tree in which each is all of the one around it, the inmost first. No grammar gives a tree with one kind twice."""

    kinds: tuple[str, ...]
    start_byte: int = 0
    end_byte: int = 2

    @property
    def type(self) -> str:
        return self.kinds[0]

    @property
    def parent(self) -> _Made | None:
        return _Made(self.kinds[1:]) if self.kinds[1:] else None

    def named_descendant_for_byte_range(self, _start: int, _end: int) -> _Made:
        return self


def test_a_place_of_nobody_or_of_two_is_an_error() -> None:
    root = parse_file("frontend/a.ts", b"f(a)").tree.root_node
    for nobody in (("identifier", 0, 2), ("array", 0, 1), ("identifier", 2, 2)):
        with pytest.raises(LookupError, match="0 of"):
            node_at(root, nobody)
    for kinds in (("array", "array"), ("array", "object", "array", "program")):  # also with one of another kind between them
        with pytest.raises(LookupError, match="2 of"):
            node_at(cast(Node, _Made(kinds)), ("array", 0, 2))
    assert node_at(cast(Node, _Made(("object", "array", "program"))), ("array", 0, 2)).type == "array"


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


def test_a_walker_that_is_through_holds_no_node(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """It stays for the calls that it has noted. By the numbers of nodes, which the next tree gives again, it keeps nothing."""
    looked: list[str] = []

    def look(tracer: TsCallTracer) -> None:
        noted = [*tracer.given._calls.values(), *tracer.sends._calls.values()]
        assert _nodes_in([noted, tracer.sends._functions]) == 0
        for walker in {id(walker): walker for calls in noted for walker, _ in calls}.values():
            held = {name: value for name, value in vars(walker).items() if name not in ("tr", "m", "fields")}
            looked.append(walker.m.path)
            assert _nodes_in(held) == 0 and not any(
                isinstance(key, int) for table in held.values() if isinstance(table, dict) for key in table if table is not walker.kinds
            )

    def finish(given: Given, real: Callable[[Given], list[str]] = Given.finish) -> list[str]:
        look(given.tr)
        return real(given)

    def field_of(sends: Sends, name: str, field: str, real: Callable[[Sends, str, str], object] = Sends._field_of) -> object:
        assert sends._functions and _nodes_in(sends._functions) == 0
        looked.append("a function's texts")
        return real(sends, name, field)

    monkeypatch.setattr(Given, "finish", finish)
    monkeypatch.setattr(Sends, "_field_of", field_of)
    page = "export const page = (all: Shop[]) => {\n  let one = all[0]\n  one = all[1]\n  one.get('/one')\n  all.map((shop) => shop.get('/orders'))\n}\n"
    page += "class Own extends Shop { get(path: string) { return super.get(path) } }\n"  # the last call that the walk looks at
    api = "export class Shop {\n  base = '/api'\n  url(path: string) { return this.base + path }\n  get(path: string) { return fetch(this.url(path)) }\n  call(path: string) { return this.get(path) }\n}\n"
    named = "import { Shop } from './api'\nexport class Named extends Shop {\n  call(path: string) { return super.call(path) }\n}\n"  # a method of that name
    build_graph(tmp_path, {"web/api.ts": api, "web/page.ts": "import { Shop } from './api'\n" + page, "web/named.ts": named})
    assert {"web/api.ts", "web/page.ts", "web/named.ts", "a function's texts"} <= set(looked)


CHANGED = "{ let x = new A(); if (a) x = new B(); return x }"
FILLED = "{ const all = []; all.push(new A()); return all }"
LISTED, SENT = '{ method: "GET", cache: "no" }', '{ method: "GET" }'
CODE = f"""export class A {{ go() {{}} }}
class B extends A {{}}
interface Named {{ name: string }}
interface Shop extends Readonly<Named> {{ open(): void }}
export function changed(a: boolean) {CHANGED}
export function filled() {FILLED}
export function list() {{ const init = {LISTED}; init.method = "POST"; return fetch("/list", init) }}
export function send() {{ const init = {SENT}; init.method = "PUT"; return fetch("/send", init) }}
"""


@pytest.fixture
def traced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[TsCallTracer, Module]:
    """The tracer of a build, and its file."""
    made: list[TsCallTracer] = []
    monkeypatch.setattr(TsCallTracer, "let_go", lambda tracer: made.append(tracer))
    build_graph(tmp_path, {"a.ts": CODE})
    m = made[0].module("a.ts")
    assert m is not None
    return made[0], m


def _at(m: Module, text: str) -> Node:
    start = CODE.index(text)
    node = m.tree.root_node.named_descendant_for_byte_range(start, start + len(text))
    assert node.text == text.encode()
    return node


def _parse_anew(tracer: TsCallTracer, m: Module) -> None:
    tracer._through(tracer.walker(m))
    m.tree = parse_file(m.path, m.source).tree


def _what_a_variable_holds(tracer: TsCallTracer, m: Module) -> object:
    flow = tracer.variable(m, "x", _at(m, CHANGED))
    flow.at_last()  # one that is worked out stays
    return flow


def _what_a_list_is_filled_with(tracer: TsCallTracer, m: Module) -> object:
    tracer.with_added(m, _at(m, FILLED), "all", ("elem", None))
    return len(tracer._added)


def _what_a_base_can_be(tracer: TsCallTracer, m: Module) -> object:
    return id(tracer._ends_of_part(m.classes["Shop"], _at(m, "Readonly<Named>")))


@pytest.mark.parametrize("ask", [_what_a_variable_holds, _what_a_list_is_filled_with, _what_a_base_can_be])
def test_what_was_found_is_found_again_in_the_next_tree(
    traced: tuple[TsCallTracer, Module], ask: Callable[[TsCallTracer, Module], object]
) -> None:
    before = ask(*traced)
    _parse_anew(*traced)
    assert ask(*traced) == before


def test_a_write_into_an_object_is_seen_in_the_next_tree(traced: tuple[TsCallTracer, Module]) -> None:
    tracer, m = traced
    changes = Changes(tracer.requests.names)
    assert changes.may_differ(m, _at(m, LISTED), "method")
    _parse_anew(tracer, m)
    assert changes.may_differ(m, _at(m, SENT), "method")


def test_what_a_commonjs_file_was_asked_is_found_again_in_the_next_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    made: list[TsCallTracer] = []
    monkeypatch.setattr(TsCallTracer, "let_go", lambda tracer: made.append(tracer))
    code = "function again(it) { return new it.constructor() }\nconst one = { open() {} }\nmodule.exports = { ...one, again }\n"
    build_graph(tmp_path, {"lib.js": code})
    tracer, m = made[0], made[0].module("lib.js")
    assert m is not None

    def asked() -> dict[tuple[object, ...], object]:
        """Which argument of ``again`` is made anew, and what the object that is given out copies from ``one``."""
        assert (
            m is not None
            and tracer.constructor_argument(("local", m, "again")) == 0
            and tracer.commonjs_copied_member(m, "open") is not None
        )
        return dict(tracer._types)

    before, tree = asked(), m.tree  # with the first tree still there, the next one has other numbers
    _parse_anew(tracer, m)
    m.commonjs = m.commonjs_object = m.commonjs_members = None
    tracer._declared.clear()
    assert asked() == before and m.tree is not tree
