"""A call on a class object calls that class's method: ``Cart.empty()`` is ``Cart.empty``.

The class may be defined in the calling file (at module level too, an ``if __name__ == "__main__":`` block included),
imported, or reached through its module (``cart.Cart.empty()``); the method may be inherited. The call names the class
itself, so no subclass can run instead. A local name that shadows the class is not the class.
"""

from __future__ import annotations

from pathlib import Path

from code_intel.constants import USED_ON_VALUE
from code_intel.tests.graph_fixture import build_python_graph, call_edge, call_pairs

CART = (
    "class Base:\n"
    "    @classmethod\n"
    "    def create(cls):\n        return cls()\n\n"
    "    def describe(self):\n        return 'base'\n\n\n"
    "class Cart(Base):\n"
    "    @classmethod\n"
    "    def empty(cls):\n        return cls()\n\n"
    "    @staticmethod\n"
    "    def tax_rate():\n        return 0.2\n\n"
    "    def describe(self):\n        return Base.describe(self)\n\n\n"
    "def open_cart():\n    return Cart.empty(), Cart.tax_rate()\n\n\n"
    "if __name__ == '__main__':\n    print(Cart.empty())\n"
)
EMPTY, TAX, CREATE = "shop/cart.py:Cart.empty:Method", "shop/cart.py:Cart.tax_rate:Method", "shop/cart.py:Base.create:Method"


def _pairs(tmp_path: Path, extra: dict[str, str] | None = None):
    graph = build_python_graph(tmp_path, {"shop/__init__.py": "", "shop/cart.py": CART, **(extra or {})}, dead_code=False)
    return graph, call_pairs(graph)


def test_a_class_in_the_same_file(tmp_path: Path) -> None:
    _, pairs = _pairs(tmp_path)
    assert {("shop/cart.py:open_cart:Function", EMPTY), ("shop/cart.py:open_cart:Function", TAX)} <= pairs


def test_module_level_code_calls_it_too(tmp_path: Path) -> None:
    _, pairs = _pairs(tmp_path)
    assert ("shop/cart.py:cart.py:File", EMPTY) in pairs


def test_an_unbound_call_names_the_base_s_method_exactly(tmp_path: Path) -> None:
    graph, _ = _pairs(tmp_path)
    edge = call_edge(graph, "shop/cart.py:Cart.describe:Method", "shop/cart.py:Base.describe:Method")
    assert edge is not None and "dispatch_from" not in edge.metadata


def test_an_imported_class_s_inherited_method(tmp_path: Path) -> None:
    checkout = "from shop.cart import Cart\n\n\ndef start():\n    return Cart.create()\n"
    _, pairs = _pairs(tmp_path, {"shop/checkout.py": checkout})
    assert ("shop/checkout.py:start:Function", CREATE) in pairs


def test_a_class_reached_through_its_module(tmp_path: Path) -> None:
    checkout = "from shop import cart\n\n\ndef start():\n    return cart.Cart.empty()\n"
    _, pairs = _pairs(tmp_path, {"shop/checkout.py": checkout})
    assert ("shop/checkout.py:start:Function", EMPTY) in pairs


def test_a_local_name_shadowing_the_class_is_not_the_class(tmp_path: Path) -> None:
    checkout = "from shop.cart import Cart\n\n\ndef start(Cart):\n    return Cart.empty()\n"
    graph, _ = _pairs(tmp_path, {"shop/checkout.py": checkout})
    edge = call_edge(graph, "shop/checkout.py:start:Function", EMPTY)
    assert edge is not None and edge.metadata["resolution_tier"] == USED_ON_VALUE  # it may be anything with ``empty``
