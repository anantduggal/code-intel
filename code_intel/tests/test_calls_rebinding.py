"""A local that starts as ``self`` (or any typed value) and is rebound from its own method calls keeps that class.

``price = self`` types ``price`` as the enclosing class, as ``self`` is. ``price = price.with_tax()`` is typed from the
assignment it follows: when every assignment to ``price`` then agrees on one class, ``price.total()`` resolves. A
rebinding to another class leaves the name untyped, so nothing is guessed (rich's ``Measurement.clamp`` rebinds
``measurement = measurement.with_minimum(...)`` this way). ``a or b`` is either operand, as ``a if c else b`` is either
branch (rich's ``Console.render``: ``_options = options or self.options``, then ``_options = _options.reset_height()``).
"""

from __future__ import annotations

from pathlib import Path

from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_python_graph

PRICING = """from typing import Optional


class Coupon:
    def apply(self):
        return 0


class Price:
    def with_tax(self) -> "Price":
        return self

    def rounded(self) -> "Price":
        return self

    def as_coupon(self) -> Coupon:
        return Coupon()

    def total(self):
        return 1

"""


def _callees(tmp_path: Path, method: str) -> set[str]:
    graph = build_python_graph(tmp_path, {"shop/__init__.py": "", "shop/pricing.py": PRICING + method}, dead_code=False)
    caller = "shop/pricing.py:Price.final:Method"
    return {e.target_id for e in graph.get_edges(edge_type=EdgeType.CALLS) if e.source_id == caller}


def _method(name: str) -> str:
    return f"shop/pricing.py:Price.{name}:Method"


def test_a_local_bound_to_self_is_the_enclosing_class(tmp_path: Path) -> None:
    method = "    def final(self):\n        price = self\n        return price.total()\n"
    assert _method("total") in _callees(tmp_path, method)


def test_a_local_rebound_from_its_own_method_calls_keeps_its_class(tmp_path: Path) -> None:
    method = (
        "    def final(self, taxed):\n"
        "        price = self\n"
        "        if taxed:\n"
        "            price = price.with_tax()\n"
        "        price = price.rounded()\n"
        "        return price.total()\n"
    )
    assert {_method("with_tax"), _method("rounded"), _method("total")} <= _callees(tmp_path, method)


def test_a_rebinding_from_a_constructed_value_keeps_its_class(tmp_path: Path) -> None:
    method = "    def final(self):\n        price = Price()\n        price = price.rounded()\n        return price.total()\n"
    assert {_method("rounded"), _method("total")} <= _callees(tmp_path, method)


def test_a_rebinding_to_another_class_leaves_the_name_untyped(tmp_path: Path) -> None:
    # after ``price = price.as_coupon()`` the name may hold a Price or a Coupon: neither ``apply`` nor ``total`` is guessed
    method = (
        "    def final(self, used):\n"
        "        price = self\n"
        "        if used:\n"
        "            price = price.as_coupon()\n"
        "        price.apply()\n"
        "        return price.total()\n"
    )
    callees = _callees(tmp_path, method)
    assert "shop/pricing.py:Coupon.apply:Method" not in callees
    assert _method("total") not in callees


def test_a_rebinding_that_may_keep_the_old_value_keeps_its_class(tmp_path: Path) -> None:
    # ``x = x.f() if c else x``: the ``else x`` branch adds no type, so x stays the class both other branches agree on
    method = (
        "    def final(self, plain):\n"
        "        price = self.with_tax()\n"
        "        price = price.rounded() if plain else price\n"
        "        return price.total()\n"
    )
    assert {_method("rounded"), _method("total")} <= _callees(tmp_path, method)


def test_either_operand_of_or_when_both_are_the_same_class(tmp_path: Path) -> None:
    method = (
        "    def final(self, given: Optional[Price] = None):\n"
        "        price = given or self\n"
        "        price = price.rounded()\n"
        "        return price.total()\n"
    )
    assert {_method("rounded"), _method("total")} <= _callees(tmp_path, method)


def test_an_or_of_two_classes_leaves_the_name_untyped(tmp_path: Path) -> None:
    method = "    def final(self, coupon: Coupon):\n        price = coupon or self\n        return price.total()\n"
    assert _method("total") not in _callees(tmp_path, method)


def test_a_rebinding_seeded_by_two_classes_leaves_the_name_untyped(tmp_path: Path) -> None:
    # before ``price.rounded()`` the name may hold a Price or a Coupon: nothing after it is guessed
    method = (
        "    def final(self, used):\n"
        "        price = self\n"
        "        if used:\n"
        "            price = Coupon()\n"
        "        price = price.rounded()\n"
        "        return price.total()\n"
    )
    callees = _callees(tmp_path, method)
    assert _method("rounded") not in callees and _method("total") not in callees
