"""A bare call to a name bound in the caller's own scope, or imported from outside the repo, is never
matched by name to an unrelated symbol."""

from __future__ import annotations

from pathlib import Path

from code_intel.tests.graph_fixture import build_python_graph, call_edge, call_pairs

ORDERS = "def notify(order):\n    return order\n\n\nclass Receipt:\n    pass\n"


def _targets(graph, caller: str) -> set[str]:
    return {t for s, t in call_pairs(graph) if s == caller}


def test_nested_def_shadows_a_same_named_function_elsewhere(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "shop/orders.py": ORDERS,
            "tests/test_flow.py": (
                "def test_flow():\n"
                "    def notify(order):\n"
                "        return None\n"
                "    notify(1)\n"
            ),
        },
        dead_code=False,
    )
    assert "shop/orders.py:notify:Function" not in _targets(graph, "tests/test_flow.py:test_flow:Function")


def test_local_class_shadows_a_same_named_class_elsewhere(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "shop/orders.py": ORDERS,
            "tests/test_flow.py": (
                "def test_flow():\n"
                "    class Receipt:\n"
                "        pass\n"
                "    return Receipt()\n"
            ),
        },
        dead_code=False,
    )
    assert "shop/orders.py:Receipt:Class" not in _targets(graph, "tests/test_flow.py:test_flow:Function")


def test_parameter_shadows_a_same_file_function(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "shop/hooks.py": (
                "def notify(order):\n"
                "    return order\n"
                "\n\n"
                "def run_hook(order, notify):\n"
                "    return notify(order)\n"
            ),
        },
        dead_code=False,
    )
    assert call_edge(graph, "shop/hooks.py:run_hook:Function", "shop/hooks.py:notify:Function") is None


def test_name_imported_from_outside_the_repo_is_not_fuzzy_matched(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "shop/widget.py": "def display(obj):\n    return obj\n",
            "shop/live.py": (
                "from notebooklib.display import display\n"
                "\n\n"
                "def refresh(obj):\n"
                "    display(obj)\n"
            ),
        },
        dead_code=False,
    )
    assert "shop/widget.py:display:Function" not in _targets(graph, "shop/live.py:refresh:Function")


def test_function_local_import_from_outside_the_repo_is_not_fuzzy_matched(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "shop/widget.py": "def display(obj):\n    return obj\n",
            "shop/live.py": (
                "def refresh(obj):\n"
                "    from notebooklib.display import display\n"
                "    display(obj)\n"
            ),
        },
        dead_code=False,
    )
    assert "shop/widget.py:display:Function" not in _targets(graph, "shop/live.py:refresh:Function")


def test_global_declaration_is_not_a_local_binding(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "shop/hooks.py": (
                "def notify(order):\n"
                "    return order\n"
                "\n\n"
                "def reset(order):\n"
                "    global notify\n"
                "    result = notify(order)\n"
                "    notify = None\n"
                "    return result\n"
            ),
        },
        dead_code=False,
    )
    assert call_edge(graph, "shop/hooks.py:reset:Function", "shop/hooks.py:notify:Function") is not None


def test_an_unbound_bare_name_still_falls_back_to_a_name_match(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "shop/orders.py": ORDERS,
            "shop/flow.py": "def run(order):\n    receipt = notify(order)\n    return receipt\n",
        },
        dead_code=False,
    )
    edge = call_edge(graph, "shop/flow.py:run:Function", "shop/orders.py:notify:Function")
    assert edge is not None
    assert edge.metadata["resolution_tier"] == "global_fuzzy"
