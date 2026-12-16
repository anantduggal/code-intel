"""A symbol with no callers is only *possibly* dead (``suspected``) when its name is read somewhere in the repo
outside its own definition: as a value, an attribute, a getattr string or an ``__all__`` entry (vulture's rule)."""

from __future__ import annotations

from pathlib import Path

from code_intel.tests.graph_fixture import build_python_graph
from pipeline.references import read_names_in_source

ORDERS = (
    "def apply_discount(order):\n"
    "    return order\n"
    "\n\n"
    "def unused_helper():\n"
    "    return unused_helper()\n"
    "\n\n"
    "def only_called_by_suspect():\n"
    "    return 1\n"
    "\n\n"
    "def dispatched():\n"
    "    return only_called_by_suspect()\n"
    "\n\n"
    "class Receipt:\n"
    "    def render(self):\n"
    "        return ''\n"
)


def _status(graph, node_id: str) -> tuple[str | None, str | None]:
    meta = graph.get_node(node_id).metadata or {}
    return meta.get("dead_status"), meta.get("dead_reason")


def test_value_read_demotes_dead_to_suspected_with_a_location(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "shop/orders.py": ORDERS,
            "shop/registry.py": "from shop import orders\n\nHANDLERS = {'discount': orders.apply_discount}\n",
        },
    )
    status, reason = _status(graph, "shop/orders.py:apply_discount:Function")
    assert status == "suspected"
    assert "shop/registry.py:3" in reason


def test_a_name_read_only_inside_its_own_definition_stays_dead(tmp_path: Path) -> None:
    graph = build_python_graph(tmp_path, {"shop/orders.py": ORDERS})
    assert _status(graph, "shop/orders.py:unused_helper:Function")[0] == "dead"


def test_getattr_string_and_all_entries_are_reads(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "shop/orders.py": ORDERS + "\n\n__all__ = ['Receipt']\n",
            "shop/view.py": "def show(receipt):\n    return getattr(receipt, 'render')()\n",
        },
    )
    assert _status(graph, "shop/orders.py:Receipt.render:Method")[0] == "suspected"
    assert _status(graph, "shop/orders.py:Receipt:Class")[0] != "dead"


def test_callees_of_a_possibly_alive_symbol_are_not_confirmed_dead(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "shop/orders.py": ORDERS,
            "shop/registry.py": "from shop.orders import dispatched\n\nHANDLERS = [dispatched]\n",
        },
    )
    assert _status(graph, "shop/orders.py:dispatched:Function")[0] in ("suspected", "alive")
    assert _status(graph, "shop/orders.py:only_called_by_suspect:Function")[0] != "dead"


def test_definitions_stores_params_and_keywords_are_not_reads() -> None:
    src = (
        "from shop.tax import rate as tax_rate, region\n"
        "import shop.legacy\n"
        "\n\n"
        "def total(order, discount=DEFAULT):\n"
        "    order.paid = True\n"
        "    subtotal = compute(order, scale=2)\n"
        "    for line_item in order.lines:\n"
        "        pass\n"
        "    return subtotal\n"
    )
    names = {name for name, _line in read_names_in_source(src.encode())}
    assert {"DEFAULT", "compute", "order", "lines", "subtotal", "rate"} <= names
    assert not {"total", "discount", "paid", "scale", "line_item", "tax_rate", "region", "legacy"} & names
