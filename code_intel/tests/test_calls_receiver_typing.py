"""``x.method()`` resolves when the type of the local ``x`` is known: an annotated parameter, an annotated or
constructed local, a classmethod factory, or ``cls``; methods are looked up through base classes."""

from __future__ import annotations

from pathlib import Path

from code_intel.constants import MAY_RUN
from code_intel.tests.graph_fixture import build_python_graph, call_edge, call_pairs, called_by

CART = (
    "class Base:\n"
    "    def save(self):\n"
    "        return True\n"
    "\n\n"
    "class Cart(Base):\n"
    "    def __init__(self, items=None):\n"
    "        self.items = items or []\n"
    "\n"
    "    @classmethod\n"
    "    def empty(cls):\n"
    "        return cls([])\n"
    "\n"
    "    @staticmethod\n"
    "    def count(items):\n"
    "        return len(items)\n"
    "\n"
    "    @classmethod\n"
    "    def restore(cls, data):\n"
    "        cart = cls.empty()\n"
    "        return cart\n"
    "\n"
    "    def total(self):\n"
    "        return self.save()\n"
    "\n"
    "    def add(self, item):\n"
    "        self.items.append(item)\n"
)
ORDER = "class Order:\n    def total(self):\n        return 0\n"


def _graph(tmp_path: Path, body: str, extra: dict[str, str] | None = None):
    files = {"shop/__init__.py": "", "shop/cart.py": CART, "shop/order.py": ORDER, "shop/checkout.py": body}
    files.update(extra or {})
    return build_python_graph(tmp_path, files, dead_code=False)


def test_annotated_parameter(tmp_path: Path) -> None:
    graph = _graph(tmp_path, "from shop.cart import Cart\n\n\ndef pay(cart: Cart):\n    return cart.total()\n")
    edge = call_edge(graph, "shop/checkout.py:pay:Function", "shop/cart.py:Cart.total:Method")
    assert edge is not None
    assert edge.metadata["resolution_tier"] == "receiver_method"


def test_optional_and_quoted_annotations(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path,
        "from typing import Optional\n"
        "from shop.cart import Cart\n"
        "\n\n"
        "def pay(a: Optional[Cart], b: 'Cart', c: Cart | None = None):\n"
        "    a.total()\n"
        "    b.add(1)\n"
        "    c.save()\n",
    )
    targets = {t for s, t in call_pairs(graph) if s == "shop/checkout.py:pay:Function"}
    assert {"shop/cart.py:Cart.total:Method", "shop/cart.py:Cart.add:Method", "shop/cart.py:Base.save:Method"} <= targets


def test_local_built_by_constructor(tmp_path: Path) -> None:
    graph = _graph(tmp_path, "from shop.cart import Cart\n\n\ndef pay():\n    cart = Cart()\n    cart.add(1)\n    return cart\n")
    assert call_edge(graph, "shop/checkout.py:pay:Function", "shop/cart.py:Cart.add:Method") is not None


def test_local_built_by_module_qualified_constructor(tmp_path: Path) -> None:
    graph = _graph(tmp_path, "from shop import cart as carts\n\n\ndef pay():\n    c = carts.Cart()\n    c.add(1)\n")
    assert call_edge(graph, "shop/checkout.py:pay:Function", "shop/cart.py:Cart.add:Method") is not None


def test_local_built_by_classmethod_factory(tmp_path: Path) -> None:
    graph = _graph(tmp_path, "from shop.cart import Cart\n\n\ndef pay():\n    cart = Cart.empty()\n    cart.add(1)\n")
    assert call_edge(graph, "shop/checkout.py:pay:Function", "shop/cart.py:Cart.add:Method") is not None


def test_staticmethod_result_is_not_assumed_to_be_an_instance(tmp_path: Path) -> None:
    graph = _graph(tmp_path, "from shop.cart import Cart\n\n\ndef pay(items):\n    n = Cart.count(items)\n    return n.add(1)\n")
    assert call_edge(graph, "shop/checkout.py:pay:Function", "shop/cart.py:Cart.add:Method") is None


def test_with_target(tmp_path: Path) -> None:
    graph = _graph(tmp_path, "from shop.cart import Cart\n\n\ndef pay():\n    with Cart() as cart:\n        cart.add(1)\n")
    assert call_edge(graph, "shop/checkout.py:pay:Function", "shop/cart.py:Cart.add:Method") is not None


def test_a_local_assigned_two_classes_may_call_either(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path,
        "from shop.cart import Cart\nfrom shop.order import Order\n\n\n"
        "def pay(flag):\n    x = Cart()\n    if flag:\n        x = Order()\n    return x.total()\n",
    )
    called = called_by(graph, "shop/checkout.py:pay:Function")
    assert called["shop/cart.py:Cart.total:Method"] == called["shop/order.py:Order.total:Method"] == [MAY_RUN]


def test_none_then_constructed_keeps_the_type(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path,
        "from shop.cart import Cart\n\n\ndef pay(flag):\n    cart = None\n    if flag:\n        cart = Cart()\n    return cart.total()\n",
    )
    assert call_edge(graph, "shop/checkout.py:pay:Function", "shop/cart.py:Cart.total:Method") is not None


def test_inherited_method_through_self_and_through_an_instance(tmp_path: Path) -> None:
    graph = _graph(tmp_path, "from shop.cart import Cart\n\n\ndef pay(cart: Cart):\n    return cart.save()\n")
    assert call_edge(graph, "shop/cart.py:Cart.total:Method", "shop/cart.py:Base.save:Method") is not None
    assert call_edge(graph, "shop/checkout.py:pay:Function", "shop/cart.py:Base.save:Method") is not None


def test_cls_receiver_in_a_classmethod(tmp_path: Path) -> None:
    graph = _graph(tmp_path, "")
    assert call_edge(graph, "shop/cart.py:Cart.restore:Method", "shop/cart.py:Cart.empty:Method") is not None


def test_module_scope_local(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path,
        "from shop.cart import Cart\n\nif __name__ == '__main__':\n    cart = Cart()\n    cart.add(1)\n",
    )
    assert call_edge(graph, "shop/checkout.py:checkout.py:File", "shop/cart.py:Cart.add:Method") is not None


def test_alias_of_a_method_on_an_annotated_parameter(tmp_path: Path) -> None:
    graph = _graph(tmp_path, "from shop.cart import Cart\n\n\ndef pay(cart: Cart):\n    add = cart.add\n    add(1)\n")
    edge = call_edge(graph, "shop/checkout.py:pay:Function", "shop/cart.py:Cart.add:Method")
    assert edge is not None
    assert edge.metadata["via_alias"] == "add"
