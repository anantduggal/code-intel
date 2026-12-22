"""``pyast.walk`` finds with a query what a walk of every node finds, in the same order."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
import tree_sitter_python
from tree_sitter import Language, Node, Parser

from pipeline.frameworks import pyast

SOURCE = b"""
from shop import (a, b as c)
import os.path
with open(first(1)(2)) as f, TestClient(app(x)) as client:
    y = z = client.get(url("/orders", kind=f"{g(h())}"))
@route(path("/x"))(lambda q: q.run(q()))
class K(Base(1), metaclass=make()):
    def m(self): return [self.n(i) for i in range(j(2)) if ok(i)]
    async def o(self):
        def inner(): return self.m()(self.m())
        return await inner()
"""
BROKEN = b'def f(:\n    client.get("/x", g(1)\nclass K(Base(2)\n    y = h("z")\n'  # calls and strings inside syntax errors
TYPES = [
    {"call"},
    {"import_statement", "import_from_statement"},
    {"function_definition"},
    {"assignment", "as_pattern"},
    {"call", "attribute"},
    {"string"},
]


def _every_node(node: Node) -> Iterator[Node]:
    yield node
    for child in node.children:
        yield from _every_node(child)


@pytest.mark.parametrize("source", [SOURCE, BROKEN], ids=["valid", "broken"])
@pytest.mark.parametrize("types", TYPES, ids=lambda t: "+".join(sorted(t)))
def test_walk_finds_what_a_walk_of_every_node_finds(types: set[str], source: bytes) -> None:
    root = Parser(Language(tree_sitter_python.language())).parse(source).root_node
    assert root.has_error == (source is BROKEN)
    assert source is BROKEN or any(n.type in types for n in _every_node(root))
    for start in _every_node(root):  # from inside too, where the first node may itself be one
        assert [n.id for n in pyast.walk(start, types)] == [n.id for n in _every_node(start) if n.type in types]
