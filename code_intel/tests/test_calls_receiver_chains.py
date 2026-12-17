"""A method call on a typed receiver expression resolves: ``a.b.m()``, ``a[k].m()``, ``a.f().m()``.

Each step's type comes only from what the source declares: an attribute's type in its class, a ``@property``'s
return annotation, ``__getitem__``'s return annotation, a method's return annotation, or a declared ``list[T]`` /
``dict[K, V]``. A step with no declared type leaves the receiver unknown, and an unknown receiver gets no edge, never
a guess by method name.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_python_graph

SHOP = {
    "shop/__init__.py": "",
    "shop/pricing.py": "class Price:\n    def rounded(self):\n        return self\n",
    "shop/cart.py": """from shop.pricing import Price


class Customer:
    def greet(self):
        return "hi"


class Line:
    def __init__(self, price: Price):
        self.price = price

    def total(self) -> Price:
        return self.price


class Cart:
    def __init__(self):
        self.lines: list[Line] = []
        self.by_sku: dict[str, Line] = {}
        self.owner = Customer()

    @property
    def first(self) -> Line:
        return self.lines[0]

    def __getitem__(self, index) -> Line:
        return self.lines[index]

    def latest(self) -> "Line":
        return self.lines[-1]

    def all_lines(self) -> list[Line]:
        return self.lines
""",
}
TOTAL = "shop/cart.py:Line.total:Method"
ROUNDED = "shop/pricing.py:Price.rounded:Method"
GREET = "shop/cart.py:Customer.greet:Method"


def _callees(tmp_path: Path, body: str, params: str = "cart: Cart") -> set[str]:
    app = f"from shop.cart import Cart, Line\n\n\ndef checkout({params}):\n    {body}\n"
    graph = build_python_graph(tmp_path, {**SHOP, "app.py": app}, dead_code=False)
    return {e.target_id for e in graph.get_edges(edge_type=EdgeType.CALLS) if e.source_id == "app.py:checkout:Function"}


@pytest.mark.parametrize(
    ("body", "params", "target"),
    [
        ("return cart.first.total()", "cart: Cart", TOTAL),  # a @property's return type
        ("return cart.owner.greet()", "cart: Cart", GREET),  # an attribute's type in its class
        ("return cart[0].total()", "cart: Cart", TOTAL),  # __getitem__'s return type
        ("return cart.latest().total()", "cart: Cart", TOTAL),  # a method's return type (a string annotation)
        ("return cart.first.total().rounded()", "cart: Cart", ROUNDED),  # three steps
        ("return cart.lines[0].total()", "cart: Cart", TOTAL),  # an attribute declared list[Line]
        ('return cart.by_sku["a"].total()', "cart: Cart", TOTAL),  # an attribute declared dict[str, Line]
        ("return cart.all_lines()[0].total()", "cart: Cart", TOTAL),  # a method that returns list[Line]
        ("return lines[0].total()", "lines: list[Line]", TOTAL),  # a parameter declared list[Line]
        ("line = cart.first\n    return line.total()", "cart: Cart", TOTAL),  # a name assigned from a chain
        ("for line in cart.lines:\n        line.total()", "cart: Cart", TOTAL),  # a loop over a declared list[Line]
        ("for line in cart.all_lines():\n        line.total()", "cart: Cart", TOTAL),  # a loop over a list[Line] return
    ],
)
def test_a_method_call_on_a_declared_receiver_chain_resolves(tmp_path: Path, body: str, params: str, target: str) -> None:
    assert target in _callees(tmp_path, body, params)


def test_a_chain_through_self_resolves(tmp_path: Path) -> None:
    app = (
        "from shop.cart import Cart\n\n\nclass Checkout:\n    def __init__(self, cart: Cart):\n        self.cart = cart\n\n"
        "    def pay(self):\n        return self.cart.first.total()\n"
    )
    graph = build_python_graph(tmp_path, {**SHOP, "app.py": app}, dead_code=False)
    calls = {e.target_id for e in graph.get_edges(edge_type=EdgeType.CALLS) if e.source_id == "app.py:Checkout.pay:Method"}
    assert TOTAL in calls


@pytest.mark.parametrize(
    ("body", "params"),
    [
        ("return cart.first.total()", "cart"),  # the head has no declared type
        ("return cart.missing.total()", "cart: Cart"),  # Cart declares no ``missing``
        ("return cart.lines[1:].total()", "cart: Cart"),  # a slice is a list, not a Line
        ("return Cart.first.total()", ""),  # the class object: ``first`` is a property object there
    ],
)
def test_an_undeclared_step_leaves_the_receiver_unknown_and_unlinked(tmp_path: Path, body: str, params: str) -> None:
    assert TOTAL not in _callees(tmp_path, body, params)


def test_a_name_assigned_from_a_chain_is_typed_where_it_is_bound(tmp_path: Path) -> None:
    # ``line`` is bound in checkout from checkout's ``cart``; the inner def's own ``cart`` must not retype it
    app = (
        "from shop.cart import Cart\n\n\ndef checkout(cart: Cart):\n    line = cart.first\n\n"
        "    def inner(cart):\n        return line.total()\n\n    return inner\n"
    )
    graph = build_python_graph(tmp_path, {**SHOP, "app.py": app}, dead_code=False)
    calls = {e.target_id for e in graph.get_edges(edge_type=EdgeType.CALLS) if e.source_id == "app.py:checkout.inner:Function"}
    assert TOTAL in calls


@pytest.mark.parametrize("first", ["price.amount.strip()", "price.amount.digits.strip()"])
def test_an_attribute_type_does_not_depend_on_how_deep_it_was_first_looked_up(tmp_path: Path, first: str) -> None:
    # ``first`` asks for Till.line's type several steps deep before ``price.rounded()`` asks for it shallowly
    app = (
        "from shop.cart import Line\n\n\nclass Till:\n    def __init__(self, line: Line):\n        self.line = line\n\n"
        f"    def ring(self):\n        price = self.line.price\n        {first}\n        return price.rounded()\n"
    )
    graph = build_python_graph(tmp_path, {**SHOP, "app.py": app}, dead_code=False)
    calls = {e.target_id for e in graph.get_edges(edge_type=EdgeType.CALLS) if e.source_id == "app.py:Till.ring:Method"}
    assert ROUNDED in calls
