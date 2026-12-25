"""A class that is written in a function is one class, whoever asks for it and in whatever order (`TsCallTracer.class_info`)."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.graph import KnowledgeGraph
from code_intel.tests.graph_fixture import build_graph
from code_intel.tests.test_ts_update_equals_fresh import LAYOUTS, _kept_and_fresh

#: It takes what is inside another one of its kind, as TypeScript's compiler does (``class _SymbolTrackerImpl``).
_UNWRAPS = "constructor(it) { while (it instanceof Own) { it = it.inner } this.inner = it }\n  go() { return this.inner.go() }"


def _calls(graph: KnowledgeGraph) -> set[tuple[str, str]]:
    edges = [e for e in graph.iter_edges() if e.type == EdgeType.CALLS]
    return {(e.source_id.split(":")[1], e.target_id.split(":")[1]) for e in edges}


@pytest.mark.parametrize("name", ["a.ts", "a.js"])
@pytest.mark.parametrize(
    ("text", "own"),
    [
        (f"export function make() {{\n  class Own {{ {_UNWRAPS} }}\n  return new Own(1)\n}}\n", "make.Own"),
        (f"export function make() {{\n  const Own = class {{ {_UNWRAPS} }}\n  return new Own(1)\n}}\n", None),
        (f"export function make() {{\n  const Mine = class Own {{ {_UNWRAPS} }}\n  return new Mine(1)\n}}\n", None),
        (f"export const make = () => {{\n  class Own {{ {_UNWRAPS} }}\n  return new Own(1)\n}}\n", "make.Own"),
        (f"export class Shop {{\n  make() {{\n    class Own {{ {_UNWRAPS} }}\n    return new Own(1)\n  }}\n}}\n", "Shop.make.Own"),
    ],
    ids=["function", "no name", "two names", "arrow", "method"],
)
def test_a_class_in_a_function_that_unwraps_its_own_kind(tmp_path: Path, name: str, text: str, own: str | None) -> None:
    """Each walk of its constructor asked for a new class, and so for the type of a field that nobody had asked for yet, without an end."""
    calls = _calls(build_graph(tmp_path, {name: text}))
    assert own is None or (own.rpartition(".")[0], own) in calls


_TWINS = """export function one() { class Own { constructor(a) { this.a = a } go() { return 1 } } return new Own(1).go() }
export function two() { class Own { constructor(a) { this.a = a } go() { return 2 } } return new Own(2).go() }
"""


def test_two_classes_of_one_name_stay_two(tmp_path: Path) -> None:
    calls = _calls(build_graph(tmp_path / "lines", {"a.js": _TWINS}))
    assert {(f, t) for f, t in calls if t.endswith(".go")} == {("one", "one.Own.go"), ("two", "two.Own.go")}
    # in a bundle both stand on one line, where the graph has a symbol of the first alone: no call of the other one is a call of it
    calls = _calls(build_graph(tmp_path / "line", {"a.js": _TWINS.replace("\n", " ")}))
    assert {t for _, t in calls if t.endswith(".go")} == {"one.Own.go"}
    assert ("two", "one.Own.go") not in calls


def test_a_class_in_a_namespace_is_not_the_one_of_the_file(tmp_path: Path) -> None:
    text = "export class Cart { stop() { return 1 } }\nexport namespace N { export class Cart { go() { return this.stop() } stop() { return 2 } } }\n"
    assert not {t for f, t in _calls(build_graph(tmp_path, {"a.ts": text})) if t == "Cart.stop"}


@pytest.mark.parametrize("layout", LAYOUTS)
def test_an_update_gives_the_class_what_a_fresh_build_gives_it(tmp_path: Path, layout: str) -> None:
    """Who asks first is another one in an update: the file is read again, or only the one that uses what it gives. Here the only user in the
    file stands before the class."""
    inner = "\n\nclass Base { run() { return 0 } }\nfunction start() { return 1 }\n"
    made = """export function make(old) {
  const use = () => new Own(old).go()
  class Own extends Base {
    constructor(it) { super(); while (it instanceof Own) { it = it.inner } this.inner = it; this.other = new Base() }
    go() { return this.inner.go() + this.other.run() }
  }
  return new Own(use)
}
"""
    files = {"src/make.ts": made + inner, "src/use.ts": 'import { make } from "./make"\nexport function use() { return make(1).go() }\n'}
    steps = [
        lambda web: web.write("src/use.ts", files["src/use.ts"] + "export function more() { return make(2).go() }\n"),
        lambda web: web.write("src/make.ts", files["src/make.ts"].replace("this.other.run() }", "start() }")),
        lambda web: web.write("src/make.ts", "\n" + files["src/make.ts"]),
    ]
    for _, updated, fresh in _kept_and_fresh(tmp_path, layout, files, steps):
        assert updated == fresh, sorted(set(updated) ^ set(fresh))
