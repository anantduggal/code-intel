"""``self.x = <value>``: x has the type of the value, read as a local name's is."""

from __future__ import annotations

import pytest

from code_intel.constants import MAY_RUN, USED_ON_VALUE, EdgeType
from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import Repo, run_replay
from code_intel.tests.graph_fixture import build_python_graph, call_pairs, called_by

LIB = """import typing


class Item:
    def go(self): ...

    def next(self) -> "Item": ...


class Other:
    def go(self): ...


class Box:
    item: Item

    def first(self) -> Item: ...

    def all(self) -> list[Item]: ...

    async def later(self) -> Item: ...


def make(x=None) -> Item: ...
"""
CLASS = """import lib
from lib import Box, Item, Other, make

ITEM = Item()


class Page:
    def __init__(self, box: Box, items: list[Item], raw):
        {body}

    def other(self, raw): {other}

    def use(self):
        {use}
"""
GO = "self.x.go()"
EACH = "for y in self.x: y.go()"
FOUND = {
    "a method of a parameter": ("self.x = box.first()", GO),
    "an attribute of a parameter": ("self.x = box.item", GO),
    "an item of a parameter": ("self.x = items[0]", GO),
    "through a local name": ("one = box.first()\n        self.x = one.next()", GO),
    "through another attribute": ("self.box = box\n        self.x = self.box.first()", GO),
    "a module's object": ("self.x = ITEM", GO),
    "a function of a module": ("self.x = lib.make()", GO),
    "one whose items are set": ("self.x = box.first()\n        self.x[0] = self.x[1:2] = raw", GO),
    "a parameter or a new one": ("self.x = items[0] or Item()", GO),
    "a call that gives a list": ("self.x = box.all()", EACH),
}
UNKNOWN = {
    "a name made of itself": ("one = raw\n        one = one.next()\n        self.x = one", GO, "pass"),
    "an untyped parameter": ("self.x = raw", GO, "pass"),
    "a name that hides the module's": ("ITEM = raw\n        self.x = ITEM", GO, "pass"),
    "by another name only": ("page = self\n        page.x = box.first()", GO, "pass"),
}
POSSIBLE = {
    "a parameter that hides the module's": ("self.x = box.first()", "self.x = raw.first()", ["Item.go"]),
    "unknown in another method": ("self.x = items[0]", "self.x = raw", ["Item.go"]),
    "a new one, and unknown in another method": ("self.x = Item()", "self.x = raw", ["Item.go"]),
    "unpacked": ("self.x = items[0]", "self.x, y = raw", ["Item.go"]),
    "a loop variable": ("self.x = items[0]", "\n        for self.x in raw: pass", ["Item.go"]),
    "a with target": ("self.x = items[0]", "\n        with raw as self.x: pass", ["Item.go"]),
    "unknown by another name": ("self.x = items[0]", "\n        page = self\n        again = page\n        again.x = raw", ["Item.go"]),
    "set in a function inside": ("self.x = items[0]", "\n        def later(): self.x = raw\n        later()", ["Item.go"]),
    "one of two classes": ("self.x = box.first()", "self.x = Other()", ["Item.go", "Other.go"]),
}


def _by_type(graph: KnowledgeGraph, caller: str) -> set[str]:
    """What the caller calls because a type says so, and not since a value without one could be anything that has ``go``."""
    calls = graph.get_edges(edge_type=EdgeType.CALLS, source_id=caller)
    return {e.target_id.split(":")[1] for e in calls if e.metadata["resolution_tier"] != USED_ON_VALUE}


def _called(tmp_path, body: str, use: str, other: str = "pass") -> set[str]:
    app = CLASS.format(body=body, use=use, other=other)
    graph = build_python_graph(tmp_path / "repo", {"lib.py": LIB, "app.py": app}, dead_code=False)
    return _by_type(graph, "app.py:Page.use:Method")


@pytest.mark.parametrize(("body", "use"), FOUND.values(), ids=FOUND)
def test_an_attribute_has_the_type_of_what_is_assigned(tmp_path, body, use):
    assert _called(tmp_path, body, use) == {"Item.go"}


@pytest.mark.parametrize(("body", "use", "other"), UNKNOWN.values(), ids=UNKNOWN)
def test_an_attribute_that_holds_only_what_nobody_can_type_has_none(tmp_path, body, use, other):
    assert _called(tmp_path, body, use, other) == set()


@pytest.mark.parametrize(("body", "other", "called"), POSSIBLE.values(), ids=POSSIBLE)
def test_an_attribute_that_may_hold_something_else_may_call_each_that_is_known(tmp_path, body, other, called):
    app = CLASS.format(body=body, use=GO, other=other)
    graph = build_python_graph(tmp_path / "repo", {"lib.py": LIB, "app.py": app}, dead_code=False)
    found = called_by(graph, "app.py:Page.use:Method")
    assert found == {f"lib.py:{name}:Method": [MAY_RUN] for name in called}


@pytest.mark.parametrize(
    ("method", "expected"),
    [
        ("def find(self): return self.known\n\n    def load(self): self.x = self.find()", {"Item.go": 0.8}),  # nobody can say what it is
        ("def load(self, raw): self.x = raw['x']", {"Item.go": 0.8}),
        ("def load(self): self.x = dict()", {"Item.go": 0.6}),
        ("def load(self): self.x = Other()", {"Item.go": 0.6, "Other.go": 0.6}),
    ],
)
def test_beside_a_parameter_with_a_type_only_another_class_makes_it_unsure(tmp_path, method, expected):
    app = f"from lib import Item, Other\n\n\nclass Page:\n    def __init__(self, x: Item): self.x = x\n\n    {method}\n\n    def use(self): self.x.go()\n"
    graph = build_python_graph(tmp_path / "repo", {"lib.py": LIB, "app.py": app}, dead_code=False)
    found = {e.target_id.split(":")[1]: e.confidence for e in graph.iter_edges() if e.type.value == "CALLS" and "Page.use" in e.source_id}
    assert found == expected


SHARED = """from lib import Box, Item, Other


class Base:
    def __init__(self): self.x = Other()


class Page(Base):
    @staticmethod
    def fill(target, box: Box): target.x = box.first()

    def use(self): self.x.go()


class Saved(Base):
    def save(self, page, box: Box):
        page.x = box.first()
        page = self

    def use(self): self.x.go()


class Changed(Base):
    def save(self, other, box: Box):
        page = self
        page = other
        page.x = box.first()

    def use(self): self.x.go()


class Late:
    def __init__(self, box: Box): self.x = box.first()

    @property
    def x(self): return Other()

    @x.setter
    def x(self, value): self._x = value

    def use(self): self.x.go()
"""


@pytest.mark.parametrize(
    ("source", "expected"),
    [("Page.use", {"Other.go"}), ("Saved.use", {"Other.go"}), ("Changed.use", {"Other.go"}), ("Late.use", {"Late.x"})],
)
def test_a_store_counts_only_where_it_sets_the_attribute(tmp_path, source, expected):
    """Not through the first parameter of a static method, a name that is the method's own object only elsewhere, or where a
    property's setter takes the value."""
    graph = build_python_graph(tmp_path / "repo", {"lib.py": LIB, "app.py": SHARED}, dead_code=False)
    assert {t.split(":")[1] for s, t in call_pairs(graph) if s == f"app.py:{source}:Method"} == expected


def test_a_method_in_a_branch_of_the_class_assigns_it(tmp_path):
    app = (
        CLASS.format(body="pass", use=GO, other="pass")
        + "\n    if FAST:\n        def fill(self, box: Box):\n            self.x = box.first()\n"
    )
    graph = build_python_graph(tmp_path / "repo", {"lib.py": LIB, "app.py": app}, dead_code=False)
    assert ("app.py:Page.use:Method", "lib.py:Item.go:Method") in call_pairs(graph)


def test_a_subclass_reads_it(tmp_path):
    files = {
        "lib.py": LIB,
        "app.py": CLASS.format(body="self.x = box.first()", use="pass", other="pass"),
        "sub.py": "from app import Page\n\n\nclass Sub(Page):\n    def run(self):\n        self.x.go()\n",
    }
    graph = build_python_graph(tmp_path / "repo", files, dead_code=False)
    assert ("sub.py:Sub.run:Method", "lib.py:Item.go:Method") in call_pairs(graph)


def test_an_update_gives_the_links_a_full_build_does(tmp_path):
    def write(body: str, lib: str = LIB):
        def step(repo: Repo) -> None:
            repo.write("lib.py", lib)
            repo.write("app.py", CLASS.format(body=body, use="pass", other="pass"))
            repo.write("sub.py", "from app import Page\n\n\nclass Sub(Page):\n    def run(self):\n        self.x.go()\n")

        return step

    first = "self.x = box.first()"
    other = LIB.replace("def first(self) -> Item", "def first(self) -> Other")
    steps = run_replay(
        tmp_path,
        [
            ("unknown", write("self.x = raw")),
            ("known", write(first)),
            ("another class", write(first, other)),
            ("gone", write("pass", other)),
        ],
    )
    got = [_by_type(step.full, "sub.py:Sub.run:Method") for step in steps]
    assert got == [set(), {"Item.go"}, {"Other.go"}, set()]
    for step in steps[1:]:
        assert step.incremental_path_taken, step.name
        assert not {k for k in step.diff.missing_edges | step.diff.stale_edges if k[2] == "CALLS"}, step.name


def test_a_name_that_the_method_imports_itself_is_that_one(tmp_path):
    """The file's own ``make`` and ``Cart`` are another module's; what a method assigns, awaits or returns is read with its own imports."""
    lib = "class Cart:\n    def total(self): ...\n    async def load(self) -> 'Cart': ...\n\n\ndef make() -> Cart: ...\n\n\nasync def fetch() -> Cart: ...\n"
    app = """from other import Wrong as Cart, fetch, make


async def awaits():
    from lib import fetch
    x = await fetch()
    x.total()


async def outside():
    x = await fetch()
    x.total()


class Shop:
    def __init__(self, flag):
        from lib import make
        self.cart = make()
        self.two = make() if flag else None

    async def start(self):
        from lib import Cart
        self.later = await Cart().load()

    def one(self): self.cart.total()
    def both(self): self.two.total()
    def late(self): self.later.total()


def gives():
    from lib import make
    return make()


def uses(): gives().total()
"""
    graph = build_python_graph(tmp_path, {"lib.py": lib, "other.py": lib.replace("Cart", "Wrong"), "app.py": app}, dead_code=False)
    found = {source.split(":")[1]: target.split(":")[1] for source, target in call_pairs(graph) if target.endswith(".total:Method")}
    inside = ("awaits", "Shop.one", "Shop.both", "Shop.late", "uses")
    assert found == {"outside": "Wrong.total", **dict.fromkeys(inside, "Cart.total")}


def test_a_decorated_def_that_a_method_keeps_is_what_its_decorators_make(tmp_path):
    lib = """from typing import Callable, TypeVar

class Command:
    def go(self): ...
class Group(Command):
    def add(self): ...
class Own(Command):
    def add(self): ...
F = TypeVar("F", bound=Callable)
C = TypeVar("C", bound=Command)
def command(fn) -> Command: ...
def group(cls: type[C] = Group) -> Callable[[F], C]: ...
def option(*names: str) -> Callable[[F], F]: ...
"""
    app = """from other import Own, command, group, option


class Shop:
    def __init__(self, own):
        from lib import Own, command, group, option

        @command
        def one(): ...

        @option("-x")
        @group(cls=Own)
        def many(): ...

        @option("-x")
        @group(own)
        def unknown(): ...

        self.one = one
        self.many = many
        self.unknown = unknown

    def ones(self): self.one.go()
    def manys(self): self.many.add()
    def nobody_knows(self): self.unknown.add()


def gives():
    from lib import Own, group

    @group(Own)
    def many(): ...

    return many


def uses(): gives().add()
"""
    other = lib.replace("Command", "Wrong").replace("Group", "Bad")
    graph = build_python_graph(tmp_path, {"lib.py": lib, "other.py": other, "app.py": app}, dead_code=False)
    found = {
        source.split(":")[1]: target.rsplit(":", 1)[0]
        for source, target in call_pairs(graph)
        if target.endswith((".go:Method", ".add:Method"))
    }
    assert found == {"Shop.ones": "lib.py:Command.go", "Shop.manys": "lib.py:Own.add", "uses": "lib.py:Own.add"}
