"""A comprehension's ``for`` variable is an element of its iterable, as a ``for`` statement's is.

``[item.price() for item in items]`` with ``items: List[Item]`` calls ``Item.price``, in list, set and dict
comprehensions and generator expressions, through chains (``for line in self.lines``) and a later clause's iterable
(``for group in groups for item in group.items``). The variable belongs to the comprehension: it hides an enclosing
name of the same name, and a bare call through it is never a module function's call.
"""

from __future__ import annotations

from pathlib import Path

from code_intel.tests.graph_fixture import build_python_graph, call_pairs

CART = (
    "from typing import List\n\n\n"
    "class Item:\n"
    "    def price(self):\n"
    "        return 1\n\n\n"
    "class Group:\n"
    "    def __init__(self, items: List[Item]):\n"
    "        self.items = items\n\n\n"
    "class Cart:\n"
    "    def __init__(self, items: List[Item]):\n"
    "        self.items = items\n\n"
    "    @property\n"
    "    def lines(self) -> List[Item]:\n"
    "        return self.items\n\n"
)
PRICE = "shop/cart.py:Item.price:Method"


def _callers_of_price(tmp_path: Path, methods: str, extra: dict[str, str] | None = None) -> set[str]:
    graph = build_python_graph(tmp_path, {"shop/cart.py": CART + methods, **(extra or {})}, dead_code=False)
    return {s.split(":")[1] for s, t in call_pairs(graph) if t == PRICE}


def test_each_kind_of_comprehension_types_its_variable(tmp_path: Path) -> None:
    methods = (
        "    def as_list(self, items: List[Item]):\n        return [item.price() for item in items]\n\n"
        "    def as_set(self, items: List[Item]):\n        return {item.price() for item in items}\n\n"
        "    def as_dict(self, items: List[Item]):\n        return {id(item): item.price() for item in items}\n\n"
        "    def as_generator(self, items: List[Item]):\n        return sum(item.price() for item in items)\n"
    )
    callers = _callers_of_price(tmp_path, methods)
    assert {f"Cart.{m}" for m in ("as_list", "as_set", "as_dict", "as_generator")} <= callers


def test_an_iterable_reached_through_a_chain_or_a_local(tmp_path: Path) -> None:
    methods = (
        "    def through_property(self):\n        return [line.price() for line in self.lines]\n\n"
        "    def through_local(self):\n        lines = self.lines\n        return [line.price() for line in lines]\n"
    )
    assert {"Cart.through_property", "Cart.through_local"} <= _callers_of_price(tmp_path, methods)


def test_a_later_clause_iterates_an_earlier_variable(tmp_path: Path) -> None:
    methods = "    def nested(self, groups: List[Group]):\n        return [item.price() for group in groups for item in group.items]\n"
    assert "Cart.nested" in _callers_of_price(tmp_path, methods)


def test_the_variable_hides_an_enclosing_name(tmp_path: Path) -> None:
    # ``item`` is a Group outside the comprehension; inside, it is each element of a list of strings
    methods = "    def shadowed(self, item: Group, names: List[str]):\n        return [item.price() for item in names]\n"
    assert "Cart.shadowed" not in _callers_of_price(tmp_path, methods)


def test_a_bare_call_through_the_variable_is_not_a_module_function(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "shop/hooks.py": (
                "def check(row):\n    return row\n\n\ndef run_all(checks, row):\n    return [check(row) for check in checks]\n"
            ),
        },
        dead_code=False,
    )
    assert ("shop/hooks.py:run_all:Function", "shop/hooks.py:check:Function") not in call_pairs(graph)
