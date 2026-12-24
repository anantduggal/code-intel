"""Tree-sitter gives what a search of a file finds in no fixed order: a graph must not depend on it."""

from __future__ import annotations

import random
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import tree_sitter

from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.tests.graph_fixture import build_graph

FIELDS = [f"f{n}" for n in range(40)]
FILES = {
    "shop.py": "class Many:\n    def __init__(self):\n"
    + "".join(f"        self.{f} = 1\n" for f in FIELDS)
    + "    def again(self):\n"
    + "".join(f"        self.{f} = 2\n" for f in FIELDS),
    "app.py": (
        "import os\nimport shop\nfrom shop import Many\n\n\ndef outer(x):\n    def one(): return two()\n    def two(): return x\n"
        "    def three(): return 1\n    return one()\n\n\ndef use(m: Many):\n    match m:\n        case Many(f1=1, f2=2): return m.f3\n"
        "        case Many(f3=1): return m.f4\n    for os in range(3): pass\n    return shop.Many().again()\n"
    ),
    "lib.ts": "".join(
        f"export function a{n}() {{ return b{n}() }}\nexport function b{n}() {{ function inner() {{ return a{n}() }} return inner() }}\n"
        for n in range(30)
    )
    + "let x = a1()\nx = a2()\nexport class Cart { size = 1; total() { return this.size } }\nObject.assign(Cart.prototype, { more() {} })\n",
    "use.ts": "import { a1, Cart } from './lib'\nimport * as lib from './lib'\n"
    "export function use() { let c = new Cart(); c = lib.a3(); return c.total() + a1() + lib.b2() }\n",
}


def _all_of(graph: KnowledgeGraph) -> tuple[list[Any], list[Any]]:
    edges = [(e.source_id, e.target_id, e.type.value, e.confidence, e.metadata) for e in graph.iter_edges()]
    return edges, [(n.id, n.start_line, n.end_line, n.decorators, n.metadata) for n in graph.iter_nodes()]


@pytest.fixture
def _shuffled(monkeypatch: pytest.MonkeyPatch) -> Iterator[random.Random]:
    """Every search gives its nodes in an order that the test chooses."""
    real, chance = tree_sitter.QueryCursor, random.Random(0)

    class Cursor:
        def __init__(self, query: Any) -> None:
            self._real = real(query)

        def __getattr__(self, name: str) -> Any:
            return getattr(self._real, name)

        def captures(self, node: Any) -> dict[str, list[Any]]:
            return {name: chance.sample(nodes, len(nodes)) for name, nodes in self._real.captures(node).items()}

    for module in [m for m in sys.modules.values() if getattr(m, "QueryCursor", None) is real]:
        monkeypatch.setattr(module, "QueryCursor", Cursor)
    yield chance


def test_the_graph_is_the_same_whatever_the_order(tmp_path: Path, _shuffled: random.Random) -> None:
    built = []
    for seed in range(4):
        _shuffled.seed(seed)
        built.append(_all_of(build_graph(tmp_path / str(seed), FILES)))
    assert all(each == built[0] for each in built)


def test_a_field_stands_where_the_class_names_it_first(tmp_path: Path) -> None:
    for time in range(5):
        graph = build_graph(tmp_path / str(time), FILES)
        fields = {n.name: (n.start_line, (n.metadata or {})["default"]) for n in graph.iter_nodes() if n.kind == NodeKind.FIELD}
        assert {name: fields[name] for name in FIELDS} == {name: (line, "1") for line, name in enumerate(FIELDS, 3)}
