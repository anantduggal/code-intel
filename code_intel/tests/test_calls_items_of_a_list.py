"""The items of a list that is written out, or filled, have the types of what is put into it."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_python_graph

LIB = """
class P:
    def go(self): ...

    @property
    def child(self) -> "A": ...

    def copy(self): ...


class A(P):
    def go(self): ...


class B(P):
    def go(self): ...


class Other:
    def go(self): ...

    def copy(self): ...


def make() -> A: ...
"""


def _goes_to(tmp_path: Path, body: str, params: str = "ps: list[P], ok") -> dict[str, bool]:
    """Class -> whether it is certain, of each ``go`` that the def calls."""
    code = f"from lib import A, B, Other, P, make\n\n\ndef use({params}):\n{textwrap.indent(textwrap.dedent(body).strip(), '    ')}\n"
    graph = build_python_graph(tmp_path, {"lib.py": LIB, "app.py": code})
    return {
        e.target_id.split(":")[1].removesuffix(".go"): e.confidence >= 0.8
        for e in graph.get_edges(edge_type=EdgeType.CALLS)
        if e.source_id == "app.py:use:Function" and e.target_id.endswith(".go:Method")
    }


SURE, POSSIBLE = True, False
A_P = {"P": SURE, "A": POSSIBLE, "B": POSSIBLE}  # declared as P: an object of a class below it fits, too
LOOP = "\nfor x in xs:\n    x.go()"

WRITTEN = {
    "xs = [A(), A()]" + LOOP: {"A": SURE},
    "xs = [A(), B()]" + LOOP: {"A": POSSIBLE, "B": POSSIBLE},
    "xs = [A() for _ in ps]" + LOOP: {"A": SURE},
    "xs = [make() for _ in ps]" + LOOP: {"A": SURE},
    "xs = [p for p in ps]" + LOOP: A_P,
    "xs = [p.child for p in ps]" + LOOP: {"A": SURE},
    "xs = [p for p in ps if isinstance(p, A)]" + LOOP: {"A": SURE},
    "xs = [p for p in ps if ok and isinstance(p, A)]" + LOOP: {"A": SURE},
    "xs = [p for p in ps if isinstance(p, A)]\nreturn [x.go() for x in xs]": {"A": SURE},
    "xs = [x for x in [A(), None] if x is not None]" + LOOP: {"A": SURE},
    "xs = [x for x in [A(), None] if x]" + LOOP: {"A": SURE},
    "xs = {A(), A()}" + LOOP: {"A": SURE},
    "xs = {A() for _ in ps}" + LOOP: {"A": SURE},
    "xs = (A() for _ in ps)" + LOOP: {"A": SURE},
    "xs = (A(), A())" + LOOP: {"A": SURE},
    "xs = [x for _ in ps for x in [A()]]" + LOOP: {"A": SURE},
    "for x in [A(), A()]:\n    x.go()": {"A": SURE},
    "for x in (A(), B()):\n    x.go()": {"A": POSSIBLE, "B": POSSIBLE},
    "xs = [A()]\nxs[0].go()": {"A": SURE},
    "xs = [A()]\nxs.pop().go()": {"A": SURE},
    "xs = [A()] if ok else [B()]" + LOOP: {"A": POSSIBLE, "B": POSSIBLE},
    "xs = [[A()]]\nfor ys in xs:\n    for y in ys:\n        y.go()": {"A": SURE},
    'd = {"a": A()}\nd["a"].go()': {"A": SURE},
    'd = {"a": A()}\nfor x in d.values():\n    x.go()': {"A": SURE},
    'd = {"a": A()}\nfor k, x in d.items():\n    x.go()': {"A": SURE},
    "d = {p: A() for p in ps}\nfor k, x in d.items():\n    x.go()": {"A": SURE},
    "d = {A(): 1}\nfor x in d:\n    x.go()": {"A": SURE},
    "x, y = A(), B()\nx.go()": {"A": SURE},
    "for i, x in enumerate([A()]):\n    x.go()": {"A": SURE},
    "for x in [*ps, A()]:\n    x.go()": A_P,
    "for x in [1, 2]:\n    x.go()": {},
    "x, y = A(), B()\nx, y = y, x\nx.go()": {"A": POSSIBLE, "B": POSSIBLE},
    "for x in (A(), None):\n    x.go()": {"A": SURE},
    "for k, x in [(1, A()), (2, A())]:\n    x.go()": {"A": SURE},
    "return [x.go() for x in [p.child for p in ps]]": {"A": SURE},
    "xs = [q.child for p in ps for q in [p, p]]" + LOOP: {"A": SURE},
    "xs = [A() for _ in ps][1:]" + LOOP: {"A": SURE},
    "xs = [A()]\nys = xs" + LOOP.replace("xs", "ys"): {"A": SURE},
    "xs = [p for p in ps if not isinstance(p, A)]" + LOOP: A_P,
    "for x in [ok, A()]:\n    x.go()": {"A": POSSIBLE},
}

FILLED = {
    "history = [ok]\nr = A()\nwhile ok:\n    history = [r]\n    r = history.pop()\nr.go()": {"A": POSSIBLE},
    "todo = [p.child for p in ps]\nwhile todo:\n    x = todo.pop()\n    x.go()\n    todo.append(x.child)": {
        "A": POSSIBLE
    },  # an item leads back to itself
    "xs = [P()]" + LOOP: {"P": SURE},
    "xs = []\nfor p in ps:\n    xs.append(A())" + LOOP: {"A": SURE},
    "xs = []\nxs.append(A())\nxs.append(B())" + LOOP: {"A": POSSIBLE, "B": POSSIBLE},
    "xs = set()\nxs.add(A())" + LOOP: {"A": SURE},
    "xs = list()\nxs.append(A())" + LOOP: {"A": SURE},
    "xs = []\nxs.insert(0, A())" + LOOP: {"A": SURE},
    "xs = []\nxs.extend([A()])" + LOOP: {"A": SURE},
    "xs = []\nxs += [A()]" + LOOP: {"A": SURE},
    "xs = [A()]\nxs.append(B())" + LOOP: {"A": POSSIBLE, "B": POSSIBLE},
    "xs = [A()]\nxs.append(ok)" + LOOP: {"A": POSSIBLE},
    'd = {}\nd["a"] = A()\nfor x in d.values():\n    x.go()': {"A": SURE},
    "xs: list[A] = []\nxs.append(ok)" + LOOP: {"A": SURE},
    "xs = []" + LOOP: {},
    "xs = []\nfor p in ps:\n    if isinstance(p, A):\n        xs.append(p)" + LOOP: {"A": SURE},
    "xs = []\nfor p in ps:\n    xs.append(p)" + LOOP: A_P,
    "xs = list(ok)\nxs.append(A())" + LOOP: {"A": POSSIBLE},
    "xs = [ok.a for _ in ps]\nxs.append(A())" + LOOP: {"A": POSSIBLE},
    "xs = [A()]\nxs.extend(ok)" + LOOP: {"A": POSSIBLE},
    'd = {"a": A()}\nd.update(ok)\nfor x in d.values():\n    x.go()': {"A": POSSIBLE},
    "d = {}\nd.setdefault(ok, A())\nd[ok].go()": {"A": SURE},
    "xs = ok\nxs.append(A())" + LOOP: {},
    "xs = ()\nxs += (A(),)" + LOOP: {},
}

GUARDED = {
    "return [p.go() for p in ps if isinstance(p, A)]": {"A": SURE},
    "return [p.go() for p in ps if not isinstance(p, A)]": A_P,
    "return [p.go() for p in ps if isinstance(p, A) and p.go()]": {"A": SURE},
    "return {p: p.go() for p in ps if isinstance(p, A)}": {"A": SURE},
    "return any(p.go() for p in ps if ok if isinstance(p, A))": {"A": SURE},
}


@pytest.mark.parametrize("body", [*WRITTEN, *FILLED, *GUARDED])
def test_an_item_is_what_was_put_in(tmp_path: Path, body: str) -> None:
    assert _goes_to(tmp_path, body) == (WRITTEN | FILLED | GUARDED)[body]


FIELDS = """from lib import A, B


class Box:
    fixed = [A(), A()]

    def __init__(self, more):
        self.xs = [A(), A()]
        self.by_name = {"a": B()}
        self.mixed = [A()]
        self.mixed = more

    def use(self):
        for x in self.xs:
            x.go()

    def named(self):
        self.by_name["a"].go()

    def first(self):
        self.fixed[0].go()

    def some(self):
        for x in self.mixed:
            x.go()


def outside(box: Box):
    return [x.go() for x in box.xs]
"""


def test_a_field_that_holds_a_list(tmp_path: Path) -> None:
    graph = build_python_graph(tmp_path, {"lib.py": LIB, "app.py": FIELDS})
    goes = {
        (e.source_id.split(":")[1], e.target_id.split(":")[1], e.confidence >= 0.8)
        for e in graph.get_edges(edge_type=EdgeType.CALLS)
        if e.target_id.endswith(".go:Method")
    }
    assert goes == {
        ("Box.use", "A.go", SURE),
        ("Box.named", "B.go", SURE),
        ("Box.first", "A.go", SURE),
        ("Box.some", "A.go", POSSIBLE),
        ("outside", "A.go", SURE),
    }
