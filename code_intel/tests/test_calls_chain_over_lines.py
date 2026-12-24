"""A chain of calls has the same links however its lines are broken: formatters put each step on a line of its own."""

from __future__ import annotations

import pytest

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
}


def _links(tmp_path, body: str) -> list[tuple[str, str]]:
    files = {"shop/__init__.py": "", "shop/q.py": QUERY, "shop/page.py": USE + body}
    graph = build_python_graph(tmp_path, files, dead_code=False)
    return sorted((str(e.type), e.target_id) for e in graph.iter_edges() if e.type == "CALLS" and e.source_id.endswith(":Page.rows:Method"))


@pytest.mark.parametrize("breaks", BREAKS)
@pytest.mark.parametrize("start", STARTS)
def test_a_chain_has_the_same_links_on_one_line_and_on_many(tmp_path, start, breaks):
    chain, (before, after) = STARTS[start], BREAKS[breaks]
    on_one = _links(tmp_path / "one", f"        return ({chain})\n")
    on_many = _links(tmp_path / "many", f"        return (\n            {chain.replace('.', f'{before}.{after}')}\n        )\n")
    assert on_many == on_one and sum(target.endswith("Query.keep:Method") for _, target in on_one) == chain.count(".keep(")


def test_what_a_broken_chain_gives_a_variable_is_known(tmp_path):
    links = _links(
        tmp_path,
        "        two = (\n            q\n            .keep(1)\n        )\n        three = made\\\n            .query()\n        return two.keep(2), three.keep(3)\n",
    )
    assert sum(target.endswith("Query.keep:Method") for _, target in links) == 3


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
