"""A name that code gives itself, or that a namespace declares, is that one, not another of the file with the same name."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_graph

OUTSIDE = """function f(n) { return n }
class Shop { open() {} }
"""
SPACE = """namespace N {
  export function f(n: number) { return 2 }
  export class Shop { open() {} }
  export const g = (n: number) => 3
"""


@pytest.mark.parametrize(
    ("code", "called"),
    [
        ("const use = function f(n) { return n ? f(n - 1) : 0 }", {"use": {"use"}}),
        ("const use = { sum: function f(n) { return n ? f(n - 1) : 0 } }", {"use.sum": {"use.sum"}}),
        ("[1].map(function f(n) { return n ? f(n - 1) : 0 })", {}),
        ("const use = function (n) { return f(n) }", {"use": {"f"}}),  # it has no name of its own
        ("const use = function f(n) { const g = f; return g(n) }", {"use": {"use"}}),
        (
            "const K = class Shop { again() { const Made = Shop; new Made().open() } }",
            {"K.again": {"K"}},
        ),  # Shop in it is K, which has no ``open``
        ("const use = function f(f) { return f(1) }", {}),  # its parameter
        ("function use(n) { const h = function f(m) { return m }; return f(n) }", {"use": {"f"}}),  # known in it alone
        ("const K = class Shop { open() {} use() { new Shop().open() } }", {"K.use": {"K", "K.open"}}),
        (
            "function use() { const K = class Shop { again() { new Shop() } }; new Shop().open() }",
            {"use": {"Shop", "Shop.open"}, "use.K.again": {"use.K"}},
        ),
        (SPACE + "  export function use() { new Shop().open(); return f(1) + g(1) }\n}", {}),
        (SPACE + "}\nexport function use() { new Shop().open(); return f(1) }", {"use": {"Shop", "Shop.open", "f"}}),
    ],
)
def test_a_name_that_code_gives_itself_hides_the_one_of_the_file(tmp_path: Path, code: str, called: dict[str, set[str]]) -> None:
    graph = build_graph(tmp_path, {"a.ts": f"{OUTSIDE}{code}\n"})
    found: dict[str, set[str]] = {}
    for e in graph.get_edges(edge_type=EdgeType.CALLS):
        found.setdefault(e.source_id.split(":")[1], set()).add(e.target_id.split(":")[1])
    assert found == called
