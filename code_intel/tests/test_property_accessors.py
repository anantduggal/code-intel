"""A property is one symbol, declared and typed by its getter.

``@x.setter`` and ``@x.deleter`` defs share the getter's name, so they would share its node id; the node stays the
getter's (its line, ``@property``, its return type), and the accessors' calls are still the property's. A receiver
typed through the property (``self.lines``) keeps the getter's return type, setter or not.
"""

from __future__ import annotations

from pathlib import Path

from code_intel.tests.graph_fixture import build_python_graph, call_pairs

CART = (
    "from typing import List\n\n\n"
    "def audit(value):\n"
    "    return value\n\n\n"
    "class Item:\n"
    "    def price(self):\n"
    "        return 1\n\n\n"
    "class Cart:\n"
    "    def __init__(self):\n"
    "        self._lines = []\n\n"
    "    @property\n"
    "    def lines(self) -> List[Item]:\n"
    "        return self._lines\n\n"
    "    @lines.setter\n"
    "    def lines(self, value: List[Item]) -> None:\n"
    "        self._lines = audit(value)\n\n"
    "    @lines.deleter\n"
    "    def lines(self) -> None:\n"
    "        self._lines = []\n\n"
    "    def total(self):\n"
    "        return sum(line.price() for line in self.lines)\n\n"
    "    def first(self):\n"
    "        return self.lines[0].price()\n"
)
LINES = "shop/cart.py:Cart.lines:Method"


def _graph(tmp_path: Path):
    return build_python_graph(tmp_path, {"shop/cart.py": CART}, dead_code=False)


def test_the_property_node_is_its_getter(tmp_path: Path) -> None:
    node = _graph(tmp_path).get_node(LINES)
    assert node is not None
    assert node.start_line == 18  # `def lines(self) -> List[Item]:`, not the setter's (22) or the deleter's (26)
    assert node.decorators == ["@property"]
    assert (node.metadata or {}).get("return_type") == "List[Item]"


def test_a_setter_call_is_still_the_property_s(tmp_path: Path) -> None:
    assert (LINES, "shop/cart.py:audit:Function") in call_pairs(_graph(tmp_path))


def test_a_receiver_typed_through_the_property_keeps_the_getter_s_type(tmp_path: Path) -> None:
    callers = {s for s, t in call_pairs(_graph(tmp_path)) if t == "shop/cart.py:Item.price:Method"}
    assert {"shop/cart.py:Cart.total:Method", "shop/cart.py:Cart.first:Method"} <= callers
