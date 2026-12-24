"""A property read runs its getter: it is a call of it, with no parentheses.

``self.size``, ``box.size + 1``, ``if self.flag``, ``f"{self.name}"``, ``box.name.upper()``: each reads a ``@property``
or ``@cached_property`` and gets a ``CALLS`` edge to its getter, of call type ``property``, at the line it is read.
The name is resolved as a call through the same receiver would be (``self``'s class and its bases, a typed
parameter), so a getter read only as a property has callers like any other function. A plain attribute is no
property: no edge. ``Box.size`` on the class itself gives the property object without running it: a value that is used, a
``REFERENCES`` edge, as for a method used as one.
"""

from __future__ import annotations

from pathlib import Path

from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_python_graph
from pipeline.invariants import check_invariants

SHAPES = """from functools import cached_property


class Base:
    @property
    def size(self):
        return 1


class Box(Base):
    @cached_property
    def name(self):
        return "b"

    @property
    def flag(self):
        return True

    def plain(self):
        return 0

    def report(self):
        if self.flag and self.size > 0:
            return f"{self.name}"
        return self.plain


def use(box: Box):
    return box.size + 1


def store(box: Box):
    box.n = 3
    return box.n


def klass():
    return Box.size


def chained(box: Box):
    return box.name.upper()
"""
P = "pkg/shapes.py"


def _graph(tmp_path: Path):
    return build_python_graph(tmp_path, {"pkg/__init__.py": "", P: SHAPES}, dead_code=False)


def _reads(graph, source: str) -> dict[str, int | None]:
    """The property getters *source* reads: target -> line."""
    return {
        e.target_id.split(":")[1]: (e.metadata or {}).get("call_line")
        for e in graph.get_edges(edge_type=EdgeType.CALLS)
        if e.source_id == f"{P}:{source}" and (e.metadata or {}).get("call_type") == "property"
    }


def test_a_property_read_through_self_is_a_call_of_its_getter_own_inherited_or_cached(tmp_path: Path) -> None:
    graph = _graph(tmp_path)
    assert _reads(graph, "Box.report:Method") == {"Box.flag": 23, "Base.size": 23, "Box.name": 24}  # the f-string's too
    assert check_invariants(graph) == []  # `code-intel check` passes on a graph with property reads


def test_a_property_read_through_a_typed_name_or_inside_a_longer_name_is_a_call(tmp_path: Path) -> None:
    graph = _graph(tmp_path)
    assert _reads(graph, "use:Function") == {"Base.size": 29}
    assert _reads(graph, "chained:Function") == {"Box.name": 42}  # box.name, then .upper() on what it returns


def test_a_plain_attribute_the_class_itself_or_a_method_value_is_no_property_read(tmp_path: Path) -> None:
    graph = _graph(tmp_path)
    assert _reads(graph, "store:Function") == {}
    assert _reads(graph, "klass:Function") == {}  # Box.size is the property object: nothing runs
    refs = {e.target_id for e in graph.get_edges(edge_type=EdgeType.REFERENCES) if e.source_id == f"{P}:Box.report:Method"}
    assert refs == {f"{P}:Box.plain:Method"}  # a method used as a value is still a reference


BASE = """from abc import ABC, abstractmethod


class Base(ABC):
    @abstractmethod
    def kind(self):
        ...

    @property
    @abstractmethod
    def scenario(self):
        ...

    def describe(self):
        return self.kind(), self.scenario
"""
IMPL = """from pkg.base import Base


class Impl(Base):
    def kind(self):
        return "impl"

    @property
    def scenario(self):
        return "s"
"""
SHOW = """from pkg.base import Base


def show(item: Base):
    return item.scenario
"""


def _targets(graph, source: str) -> dict[str, tuple[str | None, str | None]]:
    """What *source* calls or reads: target -> (call type, resolution tier)."""
    return {
        e.target_id.split(":", 1)[1]: ((e.metadata or {}).get("call_type"), (e.metadata or {}).get("resolution_tier"))
        for e in graph.get_edges(edge_type=EdgeType.CALLS)
        if e.source_id == source
    }


def test_a_property_read_reaches_every_override_as_a_method_call_does(tmp_path: Path) -> None:
    files = {"pkg/__init__.py": "", "pkg/base.py": BASE, "pkg/impl.py": IMPL, "pkg/show.py": SHOW}
    graph = build_python_graph(tmp_path, files, dead_code=False)
    describe = _targets(graph, "pkg/base.py:Base.describe:Method")
    assert describe["Impl.kind:Method"][1] == "override_dispatch"  # the method call, as before
    assert describe["Base.scenario:Method"][0] == "property"
    assert describe["Impl.scenario:Method"] == ("property", "override_dispatch")  # through self
    show = _targets(graph, "pkg/show.py:show:Function")
    assert show["Base.scenario:Method"][0] == "property"
    assert show["Impl.scenario:Method"] == ("property", "override_dispatch")  # through a typed name
    assert check_invariants(graph) == []
