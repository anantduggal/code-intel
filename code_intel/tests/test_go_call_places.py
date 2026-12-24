"""Each link of a call or of a use says where the name stands that is called: two calls on one line are told apart by it."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.go_fixture import RecordingGraph, link_module

SHOP = """package shop

type Goods struct{}

func (Goods) price(n int) int { return n }

type Shipping struct{}

func (Shipping) price(n, m int) int { return n }

type query struct{}

func (q query) keep(n int) query { return q }

func add(n int) int { return n }

func first[T any](x T) T { return x }

func run(f func(int) int) {}
"""


def _places(tmp_path: Path, body: str, kind: EdgeType = EdgeType.CALLS, **files: str) -> list[tuple[str, int, list[int] | None]]:
    """What `use` links to, in the order of the text: the name of each, its `call_line` and its `call_at`."""
    graph: RecordingGraph = link_module(
        tmp_path,
        {"shop.go": SHOP, "use.go": f"package shop\n\nfunc use(goods Goods, shipping Shipping, q query) {{\n{body}\n}}\n", **files},
    )
    links = [e for e in graph.added if e.type == kind and e.source_id == "use.go:use:Function"]
    said = [(e.target_id.rsplit(":", 2)[1], (e.metadata or {})["call_line"], (e.metadata or {}).get("call_at")) for e in links]
    return sorted(said, key=lambda one: one[2] or [0, 0])


@pytest.mark.parametrize(
    ("line", "places"),
    [
        ("\t_ = goods.price(2) + shipping.price(2, 3)", [("Goods.price", 4, [4, 11]), ("Shipping.price", 4, [4, 31])]),
        ("\t_ = add(add(1))", [("add", 4, [4, 5]), ("add", 4, [4, 9])]),
        ('\t_, _ = "é", add(1)', [("add", 4, [4, 13])]),
        ("\t_ = first[int](1)", [("first", 4, [4, 5])]),
        ("\t_ = (add)(1)", [("add", 4, [4, 6])]),
        ("\tq.keep(1).keep(2)", [("query.keep", 4, [4, 3]), ("query.keep", 4, [4, 11])]),
        ("\tq.\n\t\tkeep(1).\n\t\tkeep(2)", [("query.keep", 4, [5, 2]), ("query.keep", 4, [6, 2])]),
    ],
    ids=[
        "two methods of one name",
        "one inside another",
        "after an accent",
        "with its types",
        "in parentheses",
        "a chain",
        "a chain over three lines",
    ],
)
def test_a_call_says_where_its_name_begins(tmp_path: Path, line: str, places: list) -> None:
    assert _places(tmp_path, line) == places


def test_a_function_of_another_package(tmp_path: Path) -> None:
    files = {
        "lib/lib.go": "package lib\n\nfunc Open() {}\n",
        "main.go": 'package shop\n\nimport "shop/lib"\n\nfunc start() { lib.Open(); lib.Open() }\n',
    }
    graph = link_module(tmp_path, files)
    assert [(e.metadata or {})["call_at"] for e in graph.added if e.type == EdgeType.CALLS] == [[5, 19], [5, 31]]


def test_a_function_that_is_handed_on(tmp_path: Path) -> None:
    assert _places(tmp_path, "\trun(add)", EdgeType.REFERENCES) == [("add", 4, [4, 5])]


def test_what_the_text_does_not_name_has_no_place(tmp_path: Path) -> None:
    """`goods` is given where an interface asks for `price`: the method stands nowhere on the line."""
    more = "package shop\n\ntype priced interface{ price(n int) int }\n\nfunc show(p priced) {}\n"
    assert ("Goods.price", 4, None) in _places(tmp_path, "\tshow(goods)", EdgeType.REFERENCES, **{"more.go": more})
