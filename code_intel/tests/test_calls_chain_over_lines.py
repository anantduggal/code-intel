"""A chain of calls has the same links however its lines are broken: formatters put each step on a line of its own."""

from __future__ import annotations

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_python_graph

QUERY = """\
class Query:
    first: "Query"

    def keep(self, x) -> "Query":
        return self

    def all(self) -> list["Query"]:
        return [self]

    @classmethod
    def make(cls) -> "Query":
        return cls()


def query() -> Query:
    return Query()
"""
USE = """\
import shop.q
import shop.q as made
from shop.q import Query, query


class Page:
    def __init__(self, q: Query):
        self.q = q

    def rows(self, q: Query, many: list[Query], some: dict[str, Query]):
        one = query()
"""
STARTS = {
    "a parameter": "q.keep(1).keep(2).keep(3)",
    "a variable": "one.keep(1).keep(2)",
    "an attribute of its own": "self.q.keep(1).keep(2)",
    "a class": "Query().keep(1).keep(2)",
    "a class method": "Query.make().keep(1).keep(2)",
    "a function": "query().keep(1).keep(2)",
    "a function of a module": "made.query().keep(1).keep(2)",
    "an attribute between two steps": "q.keep(1).first.keep(2)",
    "an element of what comes back": "q.keep(1).all()[0].keep(2)",
    "an element of a list": "many[0].keep(1).keep(2)",
    "an element of a dict": 'some["a"].keep(1).keep(2)',
}
BREAKS = {
    "before each dot": ("\n            ", ""),
    "after each dot": ("", "\n            "),
    "with a comment": ("  # why\n            ", ""),
    "behind a backslash": ("\\\n            ", ""),
}


def test_a_chain_has_the_same_links_on_one_line_and_on_many(tmp_path):
    """One build: each chain in a file on one line, and in a file for each way to break it."""
    chains = {start: f"        return ({chain})\n" for start, chain in STARTS.items()}
    chains["variables that hold one"] = (
        "        two = (q.keep(1))\n        three = (made.query())\n        return (two.keep(2)), (three.keep(3))\n"
    )
    bodies = {}
    for start, body in chains.items():
        bodies[start, "one line"] = body
        for breaks, (before, after) in BREAKS.items():
            bodies[start, breaks] = body.replace(".", f"{before}.{after}")
    pages = {f"shop/page{n}.py": USE + body for n, body in enumerate(bodies.values())}
    links = {f"{page}:Page.rows:Method": [] for page in pages}
    for e in build_python_graph(tmp_path, {"shop/__init__.py": "", "shop/q.py": QUERY, **pages}, dead_code=False).get_edges(EdgeType.CALLS):
        if e.source_id in links:
            links[e.source_id].append(e.target_id.replace(e.source_id.partition(":")[0], "page"))
    found = {how: sorted(targets) for how, targets in zip(bodies, links.values(), strict=True)}
    assert found == {(start, breaks): found[start, "one line"] for start, breaks in bodies}
    for start, body in chains.items():
        assert sum(target.endswith("Query.keep:Method") for target in found[start, "one line"]) == body.count(".keep("), start


@pytest.mark.parametrize("annotation", ["Optional[Query]", "Union[Query, None]"])
def test_a_type_over_several_lines_is_the_same_type(tmp_path, annotation):
    def links(name: str, written: str) -> list[tuple[str, str]]:
        head = USE.replace("import shop.q\n", "from typing import Optional, Union\nimport shop.q\n", 1)
        body = head.replace("self, q: Query, many", f"self, q: {written}, many").replace(
            "def rows(self, q: Query,", f"def rows(self, q: {written},"
        )
        graph = build_python_graph(
            tmp_path / name,
            {"shop/__init__.py": "", "shop/q.py": QUERY, "shop/page.py": body + "        return q.keep(1)\n"},
            dead_code=False,
        )
        return sorted(
            (str(e.type), e.target_id) for e in graph.iter_edges() if e.source_id.endswith(":Page.rows:Method") and "keep" in e.target_id
        )

    many = annotation.replace("[", "[\n            ").replace("]", "\n        ]")
    assert links("many", many) == links("one", annotation) and links("one", annotation)


@pytest.mark.parametrize("dot", ["\n    .", ".\n    ", "  # why\n    ."])
def test_a_base_class_has_the_same_links_however_its_name_is_broken(tmp_path, dot: str) -> None:
    def links(name: str, base: str) -> set[tuple[str, str, str]]:
        use = f"import shop.q as made\n\n\nclass Mine({base}):\n    def go(self):\n        return self.keep(1)\n"
        graph = build_python_graph(tmp_path / name, {"shop/__init__.py": "", "shop/q.py": QUERY, "shop/use.py": use}, dead_code=False)
        return {(str(e.type), e.source_id, e.target_id) for e in graph.iter_edges() if e.source_id.startswith("shop/use.py")}

    flat = links("flat", "made.Query")
    assert links("broken", f"made{dot}Query") == flat
    assert ("CALLS", "shop/use.py:Mine.go:Method", "shop/q.py:Query.keep:Method") in flat
