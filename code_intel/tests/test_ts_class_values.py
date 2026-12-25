"""A class that is written as a value, ``const Shop = class {}``, and one that a function makes, ``(Base) => class extends Base {}``."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.tests.graph_fixture import build_graph

BASE = """export class Y { open() { return 1 } keep() { return this.open() } }
export class W { open() { return 9 } }
export class V { open() { return 8 } }
export type Ctor<T = {}> = new (...a: any[]) => T
"""
TAKES = 'import { Y, W, type Ctor } from "./y"\n'
OPEN = "{ open() { return 2 } }"


def _links(graph: KnowledgeGraph, kind: EdgeType) -> dict[tuple[str, str], float]:
    """The links of a kind that do not begin in y.ts, by the names of their ends, and how sure each is."""
    links = [e for e in graph.iter_edges() if e.type == kind and not e.source_id.startswith("y.ts")]
    return {(e.source_id.split(":")[1], e.target_id.split(":")[1]): e.confidence for e in links}


@pytest.mark.parametrize(
    ("code", "shown"),
    [
        (f"export const X = class extends Y {OPEN}", "X"),
        (f"export const X = class N extends Y {OPEN}", "X"),  # N is known inside alone
        (f"export function f() {{ const X = class extends Y {OPEN}\n return new X().open() }}", "f.X"),
        (f"export const all = {{ X: class extends Y {OPEN} }}", "all.X"),
        (f"export default class extends Y {OPEN}", "shop"),
        (f"export class S {{ static Inner = class extends Y {OPEN} }}", "S.Inner"),
        (f"export class S {{ make() {{ return class extends Y {OPEN} }} }}", "S.make.class"),
        (f"define('y', class extends Y {OPEN})", "class"),
        (f"export const all = [class extends W {{}}, class extends Y {OPEN}]", "class#2"),
        (f"export function mix(Base) {{ return class extends Base {OPEN} }}\nnew (mix(Y))().open()", "mix.class"),
        (f"export function mix(Base: any) {{ class Named extends Base {OPEN}\n return Named }}\nexport const X = mix(Y)", "mix.Named"),
        (f"export const mix = (Base: Ctor<Y>) => class extends Base {OPEN}", "mix.class"),  # its type says what it is given
        (f"export const mix = (Base: new () => Y) => class extends Base {OPEN}", "mix.class"),
        (f"export function mix<B extends Ctor<Y>>(Base: B) {{ return class Named extends Base {OPEN} }}", "mix.Named"),
        (
            f"const a = (B) => class extends B {{ shut() {{}} }}\nconst b = (B) => class extends B {OPEN}\nexport class Z extends b(a(Y)) {{}}",
            "b.class",
        ),
        (f"export function mix(Base) {{ return class extends Base {{}} }}\nexport class Z extends mix(Y) {OPEN}", "Z"),
        (f"const a = (B) => class extends B {{}}\nconst b = (B) => class extends B {{}}\nexport class Z extends b(a(Y)) {OPEN}", "Z"),
    ],
)
def test_who_takes_the_place_of_a_method(tmp_path: Path, code: str, shown: str) -> None:
    graph = build_graph(tmp_path, {"y.ts": BASE, "shop.ts": f"{TAKES}{code}\n"})
    assert _links(graph, EdgeType.IMPLEMENTS) == {(f"{shown}.open", "Y.open"): 0.9}
    shop = graph.get_node(f"shop.ts:{shown}:Class")
    assert shop is not None and shop.kind == NodeKind.CLASS


def test_what_several_calls_give_is_possible_and_each_class_stands_on_its_own(tmp_path: Path) -> None:
    files = {
        "y.ts": BASE,
        "mix.js": f"export const mix = (Base) => class extends Base {OPEN}\n",
        "a.js": f'import {{ Y }} from "./y"\nimport {{ mix }} from "./mix"\nexport class A extends mix(Y) {OPEN}\nexport function a() {{ new A().keep() }}\n',
        "b.js": 'import { W } from "./y"\nimport { mix } from "./mix"\nexport class B extends mix(W) {}\n',
    }
    graph = build_graph(tmp_path, files)
    assert _links(graph, EdgeType.EXTENDS) == {
        ("mix.class", "Y"): 0.6,
        ("mix.class", "W"): 0.6,
        ("A", "mix.class"): 1.0,
        ("B", "mix.class"): 1.0,
    }
    # an object of B runs the ``open`` of ``mix`` in place of W's, one of A its own
    assert _links(graph, EdgeType.IMPLEMENTS) == {
        ("mix.class.open", "Y.open"): 0.6,
        ("mix.class.open", "W.open"): 0.9,
        ("A.open", "mix.class.open"): 0.9,
        ("A.open", "Y.open"): 0.9,
    }
    assert _links(graph, EdgeType.CALLS)["a", "Y.keep"] == 0.8


def test_a_mixin_that_nobody_calls_is_built_on_nothing(tmp_path: Path) -> None:
    graph = build_graph(tmp_path, {"y.ts": BASE, "mix.js": f"export const mix = (Base) => class extends Base {OPEN}\n"})
    assert _links(graph, EdgeType.EXTENDS) == _links(graph, EdgeType.IMPLEMENTS) == {}


def test_calls_and_fields_of_what_a_mixin_makes(tmp_path: Path) -> None:
    """Each expectation is what Node runs."""
    code = """const { Walks, Swims, Plain } = require("./parts")
class Animal { eat() {} }
class Dog extends Walks(Swims(Animal)) { go() { this.walk(); this.swim(); this.eat() } }
const Cat = Walks(Animal)
class Tom extends Cat { eat() { super.eat() } }
function dog() { const d = new Dog(); d.walk(); d.swim(); d.eat(); d.go() }
function cat() { const c = new Cat(); c.walk(); c.eat() }
function tom() { new Tom().eat(); new Tom().walk() }
function plain() { const Rest = Plain(); return new Rest().rest() }
function inPlace() { new (Swims(Animal))().swim() }
"""
    parts = """const Walks = (Base) => class extends Base { walk() { this.step() } step() {} }
function Swims(Base) { return class Swimmer extends Base { swim() {} } }
function Plain() { return class { left = 1; rest() { return this.left } } }
module.exports = { Walks, Swims, Plain }
"""
    graph = build_graph(tmp_path, {"parts.js": parts, "use.js": code})
    links: dict[str, set[str]] = {}
    for (caller, called), sure in _links(graph, EdgeType.CALLS).items():
        if "." in called and sure >= 0.8:
            links.setdefault(caller, set()).add(called)
    walk, swim, eat = "Walks.class.walk", "Swims.Swimmer.swim", "Animal.eat"
    assert {caller: called - {"Walks.class", "Swims.Swimmer", "Plain.class"} for caller, called in links.items()} == {
        "Walks.class.walk": {"Walks.class.step"},
        "Dog.go": {walk, swim, eat},
        "dog": {walk, swim, eat, "Dog.go"},
        "cat": {walk, eat},
        "Tom.eat": {eat},
        "tom": {"Tom.eat", walk},
        "plain": {"Plain.class.rest"},
        "inPlace": {swim},
    }
    assert ("Plain.class.rest", "Plain.class.left") in _links(graph, EdgeType.READS)
