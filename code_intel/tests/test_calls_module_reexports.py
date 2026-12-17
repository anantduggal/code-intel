"""``pkg.Name`` reaches what ``pkg`` re-exports, wherever the name is used as a type.

``shop/__init__.py`` re-exports ``Cart`` and ``make_cart`` from ``shop.cart``. A plain call ``shop.make_cart()``
already resolved through that re-export; now a constructor ``shop.Cart()``, a factory's return type, an annotation
``c: shop.Cart`` and a base class ``class Mine(shop.Cart)`` do too, by the same rule: a module's own top-level name
first, else a name it imports (never a submodule).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_python_graph

SHOP = {
    "shop/__init__.py": "from .cart import Cart, make_cart\n",
    "shop/cart.py": ("class Cart:\n    def total(self):\n        return 0\n\n\ndef make_cart() -> Cart:\n    return Cart()\n"),
}
TOTAL = "shop/cart.py:Cart.total:Method"


def _callees(tmp_path: Path, app: str, caller: str) -> set[str]:
    graph = build_python_graph(tmp_path, {**SHOP, "app.py": "import shop\n\n\n" + app}, dead_code=False)
    return {e.target_id for e in graph.get_edges(edge_type=EdgeType.CALLS) if e.source_id == f"app.py:{caller}"}


@pytest.mark.parametrize(
    ("app", "caller"),
    [
        ("def checkout():\n    return shop.Cart().total()\n", "checkout:Function"),  # a re-exported constructor
        ("def checkout():\n    cart = shop.make_cart()\n    return cart.total()\n", "checkout:Function"),  # its factory
        ("def checkout(cart: shop.Cart):\n    return cart.total()\n", "checkout:Function"),  # an annotation
        (
            "class Mine(shop.Cart):\n    def pay(self):\n        return self.total()\n",
            "Mine.pay:Method",
        ),  # a base class
    ],
)
def test_a_re_exported_name_types_the_receiver(tmp_path: Path, app: str, caller: str) -> None:
    assert TOTAL in _callees(tmp_path, app, caller)


def test_a_name_the_package_does_not_export_types_nothing(tmp_path: Path) -> None:
    app = "def checkout():\n    return shop.Basket().total()\n"
    assert TOTAL not in _callees(tmp_path, app, "checkout:Function")
