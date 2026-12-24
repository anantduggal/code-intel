"""A certain link goes to what Python runs: the order of the base classes, a hidden property, what a factory really returns,
an attribute that may hold something else."""

from __future__ import annotations

import pytest

from code_intel.constants import MAY_RUN
from code_intel.tests.graph_fixture import build_python_graph, called_by

ORDER = """
class Node:
    def __init__(self): ...
    def collect(self): ...

class Mixin(Node): ...

class Item(Node):
    def __init__(self): ...

class File(Node): ...

class Names(Node):
    def collect(self): ...

class Function(Mixin, Item):
    def __init__(self): super().__init__()

class Module(File, Names):
    def collect(self): return super().collect()
    def again(self): return Plain().collect()

class Plain(File, Names): ...
"""
HIDDEN = """
class Failed(Exception):
    @property
    def message(self): return 1

class Missing(Failed):
    message = None
    def show(self): return str(self.message)

class Other(Failed):
    def show(self): return str(self.message)
"""
FACTORY = """
import copy
from contextlib import contextmanager

class Tool:
    def go(self): ...

class Box:
    def go(self): ...
    @classmethod
    def tool(cls): return Tool()
    @classmethod
    def new(cls): return cls()
    @classmethod
    def raw(cls):
        made = cls.__new__(cls)
        return made
    @classmethod
    def unknown(cls, x): return x
    @classmethod
    def made(cls):
        made = object.__new__(cls)
        return made
    @classmethod
    def upper(cls): return super().__new__(cls)
    @classmethod
    def kept(cls, name): return cls.ALL[name]
    @classmethod
    def copied(cls): return copy.copy(cls())
    @classmethod
    def one_or(cls, x): return Tool() if x else cls.ALL[x]
    @classmethod
    def each(cls): yield cls()
    @classmethod
    @contextmanager
    def opened(cls): yield cls()
    @classmethod
    def clear(cls): cls.ALL.clear()

class Made:
    def __new__(cls): return Tool()

class Under(Made):
    def go(self): ...
    @classmethod
    def new(cls): return super().__new__(cls)

def a(): Box.tool().go()
def b(): Box.new().go()
def c(): Box.raw().go()
def d(x): Box.unknown(x).go()
def e(): Box.made().go()
def f(): Box.upper().go()
def g(x): Box.kept(x).go()
def h(): Box.copied().go()
def i(x): Box.one_or(x).go()
def j(): Box.each().go()
def k():
    with Box.opened() as box: box.go()
def l(): Box.clear().go()
def m(): Under.new().go()
"""
HELD = """
from http.cookiejar import CookieJar
from typing import Union

class Cookies:
    def __init__(self, cookies: Union["Cookies", CookieJar, None] = None):
        if cookies is None:
            self.jar = CookieJar()
        else:
            self.jar = cookies
    def empty(self): self.jar.clear()
    def clear(self): ...

class Base:
    def go(self): ...

class Default(Base): ...

class One:
    def go(self): ...

class Late(One):
    def go(self): ...

class Two:
    def go(self): ...

class Pair:
    def __init__(self, first):
        if first:
            self.it = One()
        else:
            self.it = Two()
    def use(self): self.it.go()

class Page:
    def __init__(self, base: Base | None = None):
        self.base = base or Default()
    def use(self): self.base.go()
"""


SEVERAL = """
class Base:
    def go(self): ...

class Special(Base):
    def go(self): ...

class Page:
    def __init__(self, plain): self.base = Base() if plain else Special()
    def use(self): self.base.go()

def pick(plain):
    if plain:
        return Base()
    return Special()

def use(plain): pick(plain).go()

async def later(): return Base()

async def wait(): (await later()).go()
"""
GUARD = """
class Node:
    def load(self): ...
    def show(self):
        if isinstance(self, Leaf) and self.load():
            return self.show_all()
        return self.load()
    def show_all(self): ...

class Leaf(Node):
    def load(self): ...

class Twig(Node):
    def load(self): ...
"""


def _targets(root, code: str, source: str) -> tuple[set[str], set[str]]:
    """What *source* certainly calls, and what it only may call."""
    graph = build_python_graph(root / "repo", {"app.py": code}, dead_code=False)
    calls = [e for e in graph.iter_edges() if e.type.value == "CALLS" and e.source_id.split(":")[1] == source]
    certain = {e.target_id.split(":")[1] for e in calls if e.confidence >= 0.7}
    return certain, {e.target_id.split(":")[1] for e in calls} - certain


@pytest.mark.parametrize(
    ("code", "source", "expected", "possible"),
    [
        (ORDER, "Function.__init__", {"Item.__init__"}, set()),
        (ORDER, "Module.collect", {"Names.collect"}, set()),
        (ORDER, "Module.again", {"Plain", "Names.collect"}, set()),
        (HIDDEN, "Missing.show", set(), set()),
        (HIDDEN, "Other.show", {"Failed.message"}, set()),
        (FACTORY, "a", {"Box.tool", "Tool.go"}, set()),
        (FACTORY, "b", {"Box.new", "Box.go"}, set()),
        (FACTORY, "c", {"Box.raw", "Box.go"}, set()),
        (FACTORY, "d", {"Box.unknown"}, {"Box.go"}),
        (FACTORY, "e", {"Box.made", "Box.go"}, set()),
        (FACTORY, "f", {"Box.upper", "Box.go"}, set()),
        (FACTORY, "g", {"Box.kept"}, {"Box.go"}),
        (FACTORY, "h", {"Box.copied"}, {"Box.go"}),
        (FACTORY, "i", {"Box.one_or"}, {"Box.go", "Tool.go"}),
        (FACTORY, "j", {"Box.each"}, set()),
        (FACTORY, "k", {"Box.opened"}, {"Box.go"}),
        (FACTORY, "l", {"Box.clear"}, set()),
        (FACTORY, "m", {"Under.new", "Tool.go"}, set()),
        (HELD, "Cookies.empty", set(), {"Cookies.clear"}),
        (HELD, "Page.use", {"Base.go"}, set()),
        (HELD, "Pair.use", set(), {"One.go", "Two.go"}),
        (SEVERAL, "Page.use", {"Base.go"}, {"Special.go"}),
        (SEVERAL, "use", {"pick", "Base.go"}, {"Special.go"}),
        (SEVERAL, "wait", {"later", "Base.go"}, set()),
        (GUARD, "Node.show", {"Leaf.load", "Node.load", "Node.show_all"}, {"Twig.load"}),
    ],
)
def test_a_link_goes_to_what_python_runs(tmp_path, code, source, expected, possible):
    assert _targets(tmp_path, code, source) == (expected, possible)


BOTH = """class Loud:
    def say(self): ...

class Page:
    def say(self): ...
    def show(self):
        if isinstance(self, Loud):
            self.say()

class First(Page, Loud): ...
class Second(Loud, Page): ...
"""


def test_a_guard_on_self_by_a_class_that_is_no_subclass_makes_both_possible(tmp_path):
    """``First().show()`` runs ``Page.say``, ``Second().show()`` runs ``Loud.say``."""
    graph = build_python_graph(tmp_path / "repo", {"app.py": BOTH}, dead_code=False)
    called = called_by(graph, "app.py:Page.show:Method")
    assert called == {"app.py:Loud.say:Method": [MAY_RUN], "app.py:Page.say:Method": [MAY_RUN]}
