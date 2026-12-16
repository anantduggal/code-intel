"""A bare call ``foo()`` binds to a module-scope name, never to a method ``Cls.foo``."""

from __future__ import annotations

from pathlib import Path

from code_intel.tests.graph_fixture import build_python_graph, call_edge, call_pairs

ORDERS = "shop/orders.py"


def test_bare_call_does_not_bind_to_a_method_in_the_same_file(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {ORDERS: "class Order:\n    def total(self):\n        return 1\n\n\ndef report():\n    return total()\n"},
        dead_code=False,
    )
    assert f"{ORDERS}:Order.total:Method" not in {t for _, t in call_pairs(graph)}


def test_bare_call_does_not_bind_to_a_method_in_another_file(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            ORDERS: "class Order:\n    def total(self):\n        return 1\n",
            "shop/report.py": "def report():\n    return total()\n",
        },
        dead_code=False,
    )
    assert f"{ORDERS}:Order.total:Method" not in {t for _, t in call_pairs(graph)}


def test_bare_call_inside_a_method_binds_to_the_module_function(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            ORDERS: (
                "class Order:\n"
                "    def total(self):\n"
                "        return total()\n"
                "\n\n"
                "def total():\n"
                "    return 2\n"
            )
        },
        dead_code=False,
    )
    edge = call_edge(graph, f"{ORDERS}:Order.total:Method", f"{ORDERS}:total:Function")
    assert edge is not None
    assert edge.metadata["resolution_tier"] == "same_file"
