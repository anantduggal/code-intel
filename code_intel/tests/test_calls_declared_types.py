"""Method-call receivers typed from declared facts: return annotations, the self.x attribute table, super(),
cls(), chained calls, typing wrappers, module globals, except-as and aliases. Unknown means no edge."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import MAY_RUN
from code_intel.tests.graph_fixture import build_python_graph, call_pairs, called_by

MODELS = (
    "class Cart:\n"
    "    def total(self):\n"
    "        return 1\n"
    "\n"
    "    @classmethod\n"
    "    def empty(cls):\n"
    "        return cls()\n"
    "\n"
    "    @classmethod\n"
    "    def restore(cls, rows) -> 'Cart':\n"
    "        return cls()\n"
    "\n\n"
    "class Order:\n"
    "    def ship(self):\n"
    "        return 2\n"
    "\n\n"
    "class Gateway:\n"
    "    def charge(self):\n"
    "        return 3\n"
    "\n\n"
    "class PaymentError(Exception):\n"
    "    def retry(self):\n"
    "        return 4\n"
    "\n\n"
    "def get_cart() -> Cart:\n"
    "    return Cart()\n"
    "\n\n"
    "def load() -> tuple[Cart, Order]:\n"
    "    return Cart(), Order()\n"
)

TOTAL = "shop/models.py:Cart.total:Method"
SHIP = "shop/models.py:Order.ship:Method"
CHARGE = "shop/models.py:Gateway.charge:Method"


def _graph(tmp_path: Path, flow: str):
    return build_python_graph(tmp_path, {"shop/models.py": MODELS, "shop/flow.py": flow}, dead_code=False)


def _targets(graph, caller: str) -> set[str]:
    return {t for s, t in call_pairs(graph) if s == caller}


def test_return_annotation_and_tuple_unpack(tmp_path: Path) -> None:
    g = _graph(
        tmp_path,
        (
            "from shop.models import get_cart, load\n\n\n"
            "def run():\n"
            "    cart = get_cart()\n"
            "    cart.total()\n"
            "    c, o = load()\n"
            "    o.ship()\n"
        ),
    )
    assert {TOTAL, SHIP} <= _targets(g, "shop/flow.py:run:Function")


def test_a_tuple_unpacked_from_a_declared_name_or_attribute(tmp_path: Path) -> None:
    """``a, b = t`` types each name as item i of ``t``'s declared ``tuple[...]`` (a parameter, an attribute)."""
    g = _graph(
        tmp_path,
        (
            "from shop.models import Cart, Order\n\n\n"
            "class Desk:\n"
            "    pair: tuple[Cart, Order]\n"
            "\n"
            "    def run(self, both: tuple[Cart, Order]):\n"
            "        cart, order = both\n"
            "        cart.total()\n"
            "        first, second = self.pair\n"
            "        second.ship()\n"
        ),
    )
    assert {TOTAL, SHIP} <= _targets(g, "shop/flow.py:Desk.run:Method")


def test_an_item_of_a_declared_container_has_the_declared_item_type(tmp_path: Path) -> None:
    """``rows[-1]`` of a ``list[tuple[A, B]]`` is a ``tuple[A, B]``: unpacked, or subscripted again."""
    g = _graph(
        tmp_path,
        (
            "from shop.models import Cart, Order\n\n\n"
            "def run(rows: list[tuple[Cart, Order]], grid: list[list[Cart]]):\n"
            "    cart, order = rows[-1]\n"
            "    order.ship()\n"
            "    grid[0][1].total()\n"
        ),
    )
    assert {TOTAL, SHIP} <= _targets(g, "shop/flow.py:run:Function")


def test_a_tuple_unpacked_from_an_undeclared_or_open_ended_value_gives_no_type(tmp_path: Path) -> None:
    g = _graph(
        tmp_path,
        (
            "from shop.models import Cart\n\n\n"
            "def run(rows, many: tuple[Cart, ...], pair: tuple[Cart, Cart]):\n"
            "    a, b = rows\n"
            "    a.total()\n"
            "    c, d = many\n"
            "    d.total()\n"
            "    (e, f), g = pair\n"
            "    e.total()\n"
        ),
    )
    assert TOTAL not in _targets(g, "shop/flow.py:run:Function")


def test_self_attribute_table_from_init_params_constructors_and_class_body(tmp_path: Path) -> None:
    g = _graph(
        tmp_path,
        (
            "from shop.models import Cart, Gateway, Order\n\n\n"
            "class Checkout:\n"
            "    order: Order\n"
            "\n"
            "    def __init__(self, gateway: Gateway, backup=None):\n"
            "        self.gw = gateway or backup\n"
            "        self.cart = Cart()\n"
            "\n"
            "    def pay(self):\n"
            "        self.gw.charge()\n"
            "        self.cart.total()\n"
            "        self.order.ship()\n"
            "\n\n"
            "class GiftCheckout(Checkout):\n"
            "    def wrap(self):\n"
            "        return self.cart.total()\n"
        ),
    )
    assert {CHARGE, TOTAL, SHIP} <= _targets(g, "shop/flow.py:Checkout.pay:Method")
    assert TOTAL in _targets(g, "shop/flow.py:GiftCheckout.wrap:Method")  # attribute inherited from the base


def test_super_cls_and_chained_receivers(tmp_path: Path) -> None:
    g = _graph(
        tmp_path,
        (
            "from shop.models import Cart, get_cart\n\n\n"
            "class GiftCart(Cart):\n"
            "    def total(self):\n"
            "        return super().total() + 1\n"
            "\n"
            "    @classmethod\n"
            "    def fresh(cls):\n"
            "        return cls()\n"
            "\n\n"
            "def run():\n"
            "    Cart().total()\n"
            "    get_cart().total()\n"
            "    Cart.restore([]).total()\n"
        ),
    )
    assert TOTAL in _targets(g, "shop/flow.py:GiftCart.total:Method")
    assert "shop/flow.py:GiftCart:Class" in _targets(g, "shop/flow.py:GiftCart.fresh:Method")
    assert TOTAL in _targets(g, "shop/flow.py:run:Function")


def test_typing_wrappers_module_globals_except_as_and_aliases(tmp_path: Path) -> None:
    g = _graph(
        tmp_path,
        (
            "import typing as t\n"
            "from shop.models import Cart, Order, PaymentError\n\n"
            "_order = Order()\n\n\n"
            "def run(cart: t.Optional['Cart']):\n"
            "    current = cart\n"
            "    current.total()\n"
            "    _order.ship()\n"
            "    try:\n"
            "        pass\n"
            "    except PaymentError as err:\n"
            "        err.retry()\n"
        ),
    )
    assert {TOTAL, SHIP, "shop/models.py:PaymentError.retry:Method"} <= _targets(g, "shop/flow.py:run:Function")


def test_method_return_types_and_with_as(tmp_path: Path) -> None:
    g = _graph(
        tmp_path,
        (
            "from shop.models import Cart\n\n\n"
            "class Store:\n"
            "    def cart(self) -> Cart:\n"
            "        return Cart()\n"
            "\n"
            "    def open_cart(self) -> 'Cart':\n"
            "        return Cart()\n"
            "\n"
            "    def run(self):\n"
            "        with self.open_cart() as c:\n"
            "            c.total()\n"
            "\n\n"
            "def outside(store: Store):\n"
            "    picked = store.cart()\n"
            "    picked.total()\n"
        ),
    )
    assert TOTAL in _targets(g, "shop/flow.py:Store.run:Method")
    assert TOTAL in _targets(g, "shop/flow.py:outside:Function")


def test_an_attribute_of_two_classes_may_call_the_one_that_has_the_method(tmp_path: Path) -> None:
    g = _graph(
        tmp_path,
        (
            "from shop.models import Cart, Order\n\n\n"
            "def make(value):\n"
            "    return value\n"
            "\n\n"
            "class Mixed:\n"
            "    def __init__(self, flag):\n"
            "        self.thing = Cart() if flag else None\n"
            "        self.item = Cart()\n"
            "        self.mystery = make(1)\n"
            "\n"
            "    def reset(self):\n"
            "        self.item = Order()\n"
            "\n"
            "    def go(self):\n"
            "        self.item.total()\n"
            "        self.mystery.total()\n"
        ),
    )
    assert called_by(g, "shop/flow.py:Mixed.go:Method") == {TOTAL: [MAY_RUN]}  # self.item; nothing says what ``mystery`` is


def test_per_clause_except_for_elements_class_aliases_and_agreeing_hints(tmp_path: Path) -> None:
    g = _graph(
        tmp_path,
        (
            "import typing as t\n"
            "from shop.models import Cart, Order, PaymentError, get_cart\n\n"
            "_Cart = Cart\n\n\n"
            "def orders() -> t.List['Order']:\n"
            "    return []\n"
            "\n\n"
            "def run(carts: 'list[Cart]', flag):\n"
            "    try:\n"
            "        pass\n"
            "    except (KeyError, ValueError) as err:\n"
            "        raise\n"
            "    except PaymentError as err:\n"
            "        err.retry()\n"
            "    for o in orders():\n"
            "        o.ship()\n"
            "    for c in carts:\n"
            "        c.total()\n"
            "    _Cart.empty()\n"
            "    picked = get_cart()\n"
            "    if flag:\n"
            "        picked = Cart()\n"
            "    picked.total()\n"
        ),
    )
    got = _targets(g, "shop/flow.py:run:Function")
    assert {"shop/models.py:PaymentError.retry:Method", SHIP, TOTAL, "shop/models.py:Cart.empty:Method"} <= got


def test_class_attribute_holding_a_class_constructs_it(tmp_path: Path) -> None:
    g = _graph(
        tmp_path,
        (
            "import typing as t\n"
            "from shop.models import Cart, Order\n\n\n"
            "class Store:\n"
            "    cart_class: t.Type[Cart] = Cart\n"
            "    order_class = Order\n"
            "\n"
            "    def open(self):\n"
            "        cart = self.cart_class()\n"
            "        cart.total()\n"
            "        self.order_class().ship()\n"
        ),
    )
    assert {TOTAL, SHIP} <= _targets(g, "shop/flow.py:Store.open:Method")


def test_a_local_of_two_classes_may_call_either(tmp_path: Path) -> None:
    g = _graph(
        tmp_path,
        (
            "from shop.models import Cart, Order\n\n\n"
            "def run(flag):\n"
            "    thing = Cart()\n"
            "    if flag:\n"
            "        thing = Order()\n"
            "    thing.total()\n"
            "    thing.ship()\n"
        ),
    )
    called = called_by(g, "shop/flow.py:run:Function")
    assert (called[TOTAL], called[SHIP]) == ([MAY_RUN], [MAY_RUN])


def test_an_unannotated_parameter_is_not_a_class_alias(tmp_path: Path) -> None:
    g = _graph(tmp_path, ("from shop.models import Cart\n\n\ndef run(Cart):\n    picked = Cart\n    picked.total()\n"))
    assert TOTAL not in _targets(g, "shop/flow.py:run:Function")


def test_incremental_builds_keep_declared_type_edges(tmp_path: Path) -> None:
    """Return types and attribute tables live on the callee's nodes: an incremental re-trace of a changed
    caller (and of a caller whose callee's return type changed) must match a full build."""
    from code_intel.tests.differential import run_replay

    def add_typed_caller(repo) -> None:
        repo.write(
            "shop/checkout/receipt.py",
            (
                "from shop.products.catalog import find_product\n\n\n"
                "class Receipt:\n"
                "    def __init__(self):\n"
                "        self.product = find_product(None, 'sku')\n"
                "\n"
                "    def keep(self):\n"
                "        self.product.save()\n"
                "\n\n"
                "def issue():\n"
                "    found = find_product(None, 'sku')\n"
                "    found.save()\n"
            ),
        )

    def touch_caller_only(repo) -> None:
        text = (repo.path / "shop/checkout/receipt.py").read_text()
        repo.write("shop/checkout/receipt.py", text + "\n\ndef reissue():\n    return find_product(None, 'x').save()\n")

    def change_return_type(repo) -> None:
        text = (repo.path / "shop/products/catalog.py").read_text()
        repo.write("shop/products/catalog.py", text.replace("-> Product:", "-> 'Repository':"))

    steps = [("typed caller", add_typed_caller), ("caller only", touch_caller_only), ("return type", change_return_type)]

    def calls(keys):
        return {k for k in keys if k[2] == "CALLS"}

    for step in run_replay(tmp_path, steps):
        assert step.incremental_path_taken, step.name
        assert not calls(step.diff.missing_edges) and not calls(step.diff.stale_edges), step.name
        save = "shop/core/base.py:BaseModel.save:Method"
        has = {(e.source_id, e.target_id) for e in step.full.iter_edges() if e.type == "CALLS"}
        if step.name != "return type":
            assert ("shop/checkout/receipt.py:issue:Function", save) in has
            assert ("shop/checkout/receipt.py:Receipt.keep:Method", save) in has
        else:
            assert ("shop/checkout/receipt.py:issue:Function", save) not in has


def test_properties_conditionals_and_self_attribute_reads(tmp_path: Path) -> None:
    g = _graph(
        tmp_path,
        (
            "from typing import Optional\n"
            "from shop.models import Cart, Order, get_cart\n\n\n"
            "class Store:\n"
            "    def __init__(self, cart: Optional[Cart] = None):\n"
            "        self.cart = cart if cart is not None else get_cart()\n"
            "\n"
            "    @property\n"
            "    def order(self) -> Order:\n"
            "        return Order()\n"
            "\n"
            "    def run(self, flag):\n"
            "        self.order.ship()\n"
            "        self.cart.total()\n"
            "        current = self.cart\n"
            "        current.total()\n"
            "        either = Cart() if flag else get_cart()\n"
            "        either.total()\n"
            "        mixed = Cart() if flag else Order()\n"
            "        mixed.ship()\n"
        ),
    )
    got = _targets(g, "shop/flow.py:Store.run:Method")
    assert {SHIP, TOTAL} <= got
    ships = called_by(g, "shop/flow.py:Store.run:Method")[SHIP]
    assert len(ships) == 2 and ships[0] == MAY_RUN < ships[1]  # ``mixed`` is Cart or Order; self.order is an Order


def test_an_attribute_assigned_a_parenthesized_value(tmp_path: Path) -> None:
    # ``self.x = (a if c else b)``, wrapped over lines as formatters do, is the conditional itself
    flow = (
        "from typing import Optional\n"
        "from shop.models import Cart, get_cart\n\n\n"
        "class Store:\n"
        "    def __init__(self, cart: Optional[Cart] = None):\n"
        "        self.cart = (\n"
        "            cart\n"
        "            if cart is not None\n"
        "            else get_cart()\n"
        "        )\n\n"
        "    def run(self):\n"
        "        return self.cart.total()\n"
    )
    assert TOTAL in _targets(_graph(tmp_path, flow), "shop/flow.py:Store.run:Method")


def test_an_attribute_s_own_annotation_is_its_type(tmp_path: Path) -> None:
    # ``self.cart: Cart`` decides, though a later assignment takes a ``Union[Cart, str]`` parameter (rich's Layout.split)
    flow = (
        "from typing import Union\n"
        "from shop.models import Cart, get_cart\n\n\n"
        "class Store:\n"
        "    def __init__(self):\n"
        "        self.cart: Cart = get_cart()\n\n"
        "    def swap(self, cart: Union[Cart, str]):\n"
        "        self.cart = (cart if isinstance(cart, Cart) else get_cart())\n\n"
        "    def run(self):\n"
        "        return self.cart.total()\n"
    )
    assert TOTAL in _targets(_graph(tmp_path, flow), "shop/flow.py:Store.run:Method")


def test_a_slice_of_a_declared_list_or_sequence_is_that_container(tmp_path: Path) -> None:
    """``batch = carts[0:2]`` keeps ``list[Cart]``; iterating ``orders[1:]`` of a ``Sequence[Order]`` gives orders."""
    g = _graph(
        tmp_path,
        (
            "from typing import Sequence\n\n"
            "from shop.models import Cart, Order\n\n\n"
            "def run(carts: list[Cart], orders: Sequence[Order]):\n"
            "    batch = carts[0:2]\n"
            "    totals = [c.total() for c in batch]\n"
            "    for order in orders[1:]:\n"
            "        order.ship()\n"
            "    return totals\n"
        ),
    )
    assert {TOTAL, SHIP} <= _targets(g, "shop/flow.py:run:Function")


def test_a_slice_of_an_object_with_its_own_getitem_gives_no_type(tmp_path: Path) -> None:
    """A class's ``__getitem__`` may return anything for a slice: only declared lists and sequences pass through."""
    g = _graph(
        tmp_path,
        (
            "from shop.models import Cart\n\n\n"
            "class Shelf:\n"
            "    def __getitem__(self, k) -> Cart:\n"
            "        return Cart()\n\n\n"
            "def run(shelf: Shelf):\n"
            "    for c in shelf[1:]:\n"
            "        c.total()\n"
        ),
    )
    assert TOTAL not in _targets(g, "shop/flow.py:run:Function")


def test_an_item_taken_out_of_a_declared_dict_list_or_set_has_the_declared_item_type(tmp_path: Path) -> None:
    """``get``/``pop``/``setdefault`` of a ``dict[K, V]`` give a V, ``values()`` gives Vs, a list's ``pop()`` a T,
    ``copy()`` the same container; on an attribute (``self.orders.get``) or a local, assigned or called at once."""
    g = _graph(
        tmp_path,
        (
            "from shop.models import Cart, Gateway, Order\n\n\n"
            "class Book:\n"
            "    def __init__(self):\n"
            "        self.orders: dict[str, Order] = {}\n\n"
            "    def ship(self, key: str):\n"
            "        order = self.orders.get(key)\n"
            "        if order:\n"
            "            order.ship()\n\n\n"
            "def run(carts: dict[str, Cart], stack: list[Gateway], orders: dict[int, Order]):\n"
            "    carts.get('a').total()\n"
            "    stack.pop().charge()\n"
            "    for order in orders.values():\n"
            "        order.ship()\n\n\n"
            "def again(carts: dict[str, Cart], stack: list[Gateway]):\n"
            "    cart = carts.setdefault('a', Cart())\n"
            "    cart.total()\n"
            "    for gateway in stack.copy():\n"
            "        gateway.charge()\n"
        ),
    )
    assert SHIP in _targets(g, "shop/flow.py:Book.ship:Method")
    assert {TOTAL, CHARGE, SHIP} <= _targets(g, "shop/flow.py:run:Function")
    assert {TOTAL, CHARGE} <= _targets(g, "shop/flow.py:again:Function")


def test_a_method_of_an_undeclared_container_or_of_a_project_class_is_not_read_as_a_dict_method(
    tmp_path: Path,
) -> None:
    """``rows.get(k)`` of an unannotated ``rows`` gives no type; a project class's own ``get`` is that method."""
    g = _graph(
        tmp_path,
        (
            "from shop.models import Gateway\n\n\n"
            "class Registry:\n"
            "    def get(self, key) -> Gateway:\n"
            "        return Gateway()\n\n\n"
            "def run(rows, registry: Registry):\n"
            "    rows.get('a').total()\n"
            "    registry.get('a').charge()\n"
        ),
    )
    found = _targets(g, "shop/flow.py:run:Function")
    assert CHARGE in found
    assert TOTAL not in found


def test_an_element_of_a_class_that_declares_its_iterator_has_that_type(tmp_path: Path) -> None:
    """``for c in shelf`` with ``Shelf.__iter__ -> Iterator[Cart]`` gives carts; so does a union whose members all
    give carts (``Union[list[Cart], Shelf]``)."""
    g = _graph(
        tmp_path,
        (
            "from typing import Iterator, Union\n\n"
            "from shop.models import Cart\n\n\n"
            "class Shelf:\n"
            "    def __iter__(self) -> Iterator[Cart]:\n"
            "        return iter([])\n\n\n"
            "def run(shelf: Shelf):\n"
            "    for cart in shelf:\n"
            "        cart.total()\n\n\n"
            "def again(either: Union[list[Cart], Shelf]):\n"
            "    for i, cart in enumerate(either):\n"
            "        cart.total()\n"
        ),
    )
    assert TOTAL in _targets(g, "shop/flow.py:run:Function")
    assert TOTAL in _targets(g, "shop/flow.py:again:Function")


def test_an_element_of_one_of_two_lists_may_be_either_and_an_undeclared_iterator_gives_none(tmp_path: Path) -> None:
    g = _graph(
        tmp_path,
        (
            "from typing import Union\n\n"
            "from shop.models import Cart, Order\n\n\n"
            "class Bag:\n"
            "    def __iter__(self):\n"
            "        return iter([Cart()])\n\n\n"
            "def run(mixed: Union[list[Cart], list[Order]], bag: Bag):\n"
            "    for x in mixed:\n"
            "        x.total()\n"
            "    for y in bag:\n"
            "        y.total()\n"
        ),
    )
    assert called_by(g, "shop/flow.py:run:Function") == {TOTAL: [MAY_RUN]}


def test_a_two_name_loop_target_unpacks_the_declared_element_of_its_iterable(tmp_path: Path) -> None:
    """``for k, v in d.items()`` of a ``dict[K, V]`` and ``for a, b in pairs`` of a ``list[tuple[A, B]]`` type each
    name as ``a, b = t`` does; on an attribute, a local, a call's declared return, and in a comprehension."""
    g = _graph(
        tmp_path,
        (
            "from shop.models import Cart, Order\n\n\n"
            "class Book:\n"
            "    def __init__(self):\n"
            "        self.orders: dict[str, Order] = {}\n\n"
            "    def ship_all(self):\n"
            "        for key, order in self.orders.items():\n"
            "            order.ship()\n\n\n"
            "def pairs() -> list[tuple[Cart, Order]]:\n"
            "    return []\n\n\n"
            "def run(carts: dict[str, Cart], rows: list[tuple[Cart, Order]]):\n"
            "    for name, cart in carts.items():\n"
            "        cart.total()\n"
            "    for cart, order in rows:\n"
            "        order.ship()\n\n\n"
            "def again():\n"
            "    return [cart.total() for cart, order in pairs()]\n"
        ),
    )
    assert SHIP in _targets(g, "shop/flow.py:Book.ship_all:Method")
    assert {TOTAL, SHIP} <= _targets(g, "shop/flow.py:run:Function")
    assert TOTAL in _targets(g, "shop/flow.py:again:Function")


def test_a_two_name_loop_target_over_an_undeclared_or_open_ended_iterable_is_untyped(tmp_path: Path) -> None:
    """No declared element, or a ``list[tuple[Cart, ...]]`` whose items may be any number: no type."""
    g = _graph(
        tmp_path,
        (
            "from shop.models import Cart\n\n\n"
            "def run(rows, many: list[tuple[Cart, ...]]):\n"
            "    for a, b in rows:\n"
            "        a.total()\n"
            "    for c, d in many:\n"
            "        d.total()\n"
        ),
    )
    assert TOTAL not in _targets(g, "shop/flow.py:run:Function")


IN_PARENTHESES = {
    "a field": "class Page:\n    def __init__(self, x):\n        self.cart: (\n            {}\n        ) = x\n\n    def run(self):\n        self.cart.total()\n",
    "a field of the class body": "class Page:\n    cart: (\n        {}\n    )\n\n    def run(self):\n        self.cart.total()\n",
    "a parameter": "class Page:\n    def run(self, cart: (\n        {}\n    )):\n        cart.total()\n",
    "a variable": "class Page:\n    def run(self, x):\n        cart: (\n            {}\n        ) = x\n        cart.total()\n",
    "a result": "def make() -> (\n    {}\n):\n    ...\n\n\nclass Page:\n    def run(self):\n        make().total()\n",
}


@pytest.mark.parametrize("written", ["models.Cart", "models.Cart | None", "models  # ours\n        .Cart", '"models.Cart"', "Cart"])
@pytest.mark.parametrize("code", IN_PARENTHESES.values(), ids=IN_PARENTHESES)
def test_a_type_in_parentheses_is_the_type(tmp_path: Path, code: str, written: str) -> None:
    """Black puts a long type in parentheses, on lines of its own."""
    graph = _graph(tmp_path, "from shop import models\nfrom shop.models import Cart\n\n\n" + code.format(written))
    assert _targets(graph, "shop/flow.py:Page.run:Method") - {"shop/flow.py:make:Function"} == {TOTAL}
