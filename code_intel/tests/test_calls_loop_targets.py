"""A ``for`` target that unpacks ``enumerate`` or ``zip`` types each name from the iterable it comes from.

``for i, item in enumerate(items)``: ``item`` is an element of ``items`` (``i`` is the index); ``for a, b in zip(xs,
ys)``: ``a`` is an element of ``xs``, ``b`` of ``ys``. The same holds in a comprehension's ``for`` clause.
"""

from __future__ import annotations

from pathlib import Path

from code_intel.tests.graph_fixture import build_python_graph, call_pairs

CART = (
    "from typing import List\n\n\n"
    "class Item:\n    def price(self):\n        return 1\n\n\n"
    "class Tag:\n    def label(self):\n        return ''\n\n\n"
    "class Cart:\n"
    "    def __init__(self, items: List[Item], tags: List[Tag]):\n"
    "        self.items = items\n"
    "        self.tags = tags\n\n"
)
PRICE, LABEL = "shop/cart.py:Item.price:Method", "shop/cart.py:Tag.label:Method"


def _callees(tmp_path: Path, method: str, name: str) -> set[str]:
    graph = build_python_graph(tmp_path, {"shop/cart.py": CART + method}, dead_code=False)
    return {t for s, t in call_pairs(graph) if s == f"shop/cart.py:Cart.{name}:Method"}


def test_enumerate_s_second_name_is_an_element(tmp_path: Path) -> None:
    method = "    def numbered(self):\n        for i, item in enumerate(self.items, 1):\n            item.price()\n"
    assert PRICE in _callees(tmp_path, method, "numbered")


def test_zip_types_each_name_from_its_own_iterable(tmp_path: Path) -> None:
    method = (
        "    def paired(self):\n        for item, tag in zip(self.items, self.tags):\n            item.price()\n            tag.label()\n"
    )
    assert {PRICE, LABEL} <= _callees(tmp_path, method, "paired")


def test_a_comprehension_clause_unpacks_the_same_way(tmp_path: Path) -> None:
    method = "    def listed(self):\n        return [item.price() for i, item in enumerate(self.items)]\n"
    assert PRICE in _callees(tmp_path, method, "listed")


def test_enumerate_s_index_is_no_element(tmp_path: Path) -> None:
    method = "    def swapped(self):\n        for item, i in enumerate(self.items):\n            item.price()\n"
    assert PRICE not in _callees(tmp_path, method, "swapped")
