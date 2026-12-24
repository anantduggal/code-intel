"""``self.call_method("_render")``: who gives an object the name of its own method may run that method."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_python_graph, dead_status

BASE = "class Base:\n    def tell(self, name, *more, how=None):\n        return TABLE[name](self)\n\n    def _inherited(self):\n        return 1\n"
TOLD = {
    "an argument": ("self.tell('_render')", "Shop._render"),
    "with others, over lines": ("self.tell(\n            '_render',\n            1,\n        )", "Shop._render"),
    "by keyword": ("self.tell(1, how='_render')", "Shop._render"),
    "a method of the class above": ("self.tell('_inherited')", "Base._inherited"),
    "no method of that name": ("self.tell('_nothing')", None),
    "told to another object": ("other.tell('_render')", None),
    "to a function": ("print('_render')", None),
    "a key": ("self.rows['_render']", None),
    "a sentence with the name": ("self.tell('_render it')", None),
    "a name put together": ("self.tell(f'_render{other}')", None),
}


@pytest.mark.parametrize(("line", "named"), TOLD.values(), ids=TOLD)
def test_a_method_that_its_object_is_told_by_name_may_run(tmp_path: Path, line: str, named: str | None) -> None:
    shop = f"\n\nclass Shop(Base):\n    def run(self, cls, other):\n        return {line}\n\n    def _render(self):\n        return 1\n\n\nShop().run(Shop, None)\n"
    graph = build_python_graph(tmp_path, {"shop.py": "from table import TABLE\n\n\n" + BASE + shop})
    links = [e for e in graph.get_edges(EdgeType.REFERENCES, source_id="shop.py:Shop.run:Method") if e.metadata["call_type"] == "named"]
    assert [(e.target_id, e.confidence) for e in links] == ([(f"shop.py:{named}:Method", 0.6)] if named else [])
    if named:
        assert dead_status(graph, f"shop.py:{named}:Method") == "alive"


WHOSE = {
    "its own object": ("def run(self):\n        return self.tell('_render')", True),
    "whatever it is called": ("def run(this):\n        return this.tell('_render')", True),
    "the class of a class method": ("@classmethod\n    def run(cls):\n        return cls.tell('_render')", True),
    "in a function inside": ("def run(self):\n        def later():\n            return self.tell('_render')\n\n        return later", True),
    "another one by now": ("def run(self):\n        self = Other()\n        return self.tell('_render')", False),
    "an argument called cls": ("def run(self, cls):\n        return cls.tell('_render')", False),
    "an argument of a static method": ("@staticmethod\n    def run(self):\n        return self.tell('_render')", False),
    "an argument of a function inside": (
        "def run(self):\n        def later(self):\n            return self.tell('_render')\n\n        return later",
        False,
    ),
}


@pytest.mark.parametrize(("method", "linked"), WHOSE.values(), ids=WHOSE)
def test_the_name_is_told_to_the_object_itself_not_to_one_that_is_called_so(tmp_path: Path, method: str, linked: bool) -> None:
    shop = f"\n\nclass Shop(Base):\n    {method}\n\n    def _render(self):\n        return 1\n"
    graph = build_python_graph(tmp_path, {"shop.py": "from table import TABLE\n\n\n" + BASE + "\n\nclass Other(Base): ...\n" + shop})
    named = [e for e in graph.get_edges(EdgeType.REFERENCES) if e.metadata["call_type"] == "named"]
    assert [e.target_id for e in named] == (["shop.py:Shop._render:Method"] if linked else [])


@pytest.mark.parametrize(
    ("own", "leads_to"), [("", "shop.py:_render:Function"), ("\n\n    def _render(self): ...", "shop.py:Shop._render:Method")]
)
def test_a_name_that_the_class_has_not_is_the_function_beside_it(tmp_path: Path, own: str, leads_to: str) -> None:
    code = f"def _render(): ...\n\n\nclass Shop:\n    def run(self):\n        return self.tell('_render'){own}\n\n\nclass Other:\n    def _render(self): ...\n"
    graph = build_python_graph(tmp_path, {"shop.py": code})
    assert [e.target_id for e in graph.get_edges(EdgeType.REFERENCES) if e.metadata["call_type"] == "named"] == [leads_to]
