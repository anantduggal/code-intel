"""Calls at module scope and in class bodies run at import / class-creation time and are traced.

The caller is the File node (module scope) or the Class node (class body). A File caller is never
dead, so whatever module-level code calls (e.g. an ``if __name__ == "__main__":`` block) is alive.
"""

from __future__ import annotations

from pathlib import Path

from code_intel.tests.graph_fixture import build_python_graph, call_edge, dead_status

CLI = "shop/cli.py"
CLI_FILE = f"{CLI}:cli.py:File"


def test_main_guard_call_roots_main_and_its_callees(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            CLI: (
                "def main():\n"
                "    ship()\n"
                "\n\n"
                "def ship():\n"
                "    return 'shipped'\n"
                "\n\n"
                "def unused():\n"
                "    return None\n"
                "\n\n"
                "if __name__ == '__main__':\n"
                "    main()\n"
            )
        },
    )
    edge = call_edge(graph, CLI_FILE, f"{CLI}:main:Function")
    assert edge is not None
    assert edge.metadata["caller_scope"] == "module"
    assert dead_status(graph, f"{CLI}:main:Function") == "alive"
    assert dead_status(graph, f"{CLI}:ship:Function") == "alive"
    assert dead_status(graph, f"{CLI}:unused:Function") == "dead"


def test_module_level_call_in_an_assignment_is_traced(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {"shop/config.py": "def load_settings():\n    return {}\n\n\nSETTINGS = load_settings()\n"},
    )
    assert call_edge(graph, "shop/config.py:config.py:File", "shop/config.py:load_settings:Function") is not None
    assert dead_status(graph, "shop/config.py:load_settings:Function") == "alive"


def test_class_body_call_is_attributed_to_the_class(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "shop/orders.py": (
                "def compute_tax_rate():\n"
                "    return 0.2\n"
                "\n\n"
                "class Order:\n"
                "    TAX_RATE = compute_tax_rate()\n"
            )
        },
    )
    edge = call_edge(graph, "shop/orders.py:Order:Class", "shop/orders.py:compute_tax_rate:Function")
    assert edge is not None
    assert edge.metadata["caller_scope"] == "class_body"


def test_calls_in_a_def_nested_in_a_module_level_block_are_kept(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "shop/codec.py": (
                "def parse(text):\n"
                "    return text\n"
                "\n\n"
                "try:\n"
                "    from fastjson import loads\n"
                "except ImportError:\n"
                "    def loads(text):\n"
                "        return parse(text)\n"
                "\n\n"
                'DEFAULTS = loads("{}")\n'
            )
        },
    )
    # The fallback ``loads`` is a module function since 2026-12-16, and the call is kept, sourced from it, so
    # ``parse`` lives as long as ``loads`` does (here it runs at import).
    calls = {(e.source_id, e.target_id) for e in graph.iter_edges() if e.type == "CALLS"}
    assert ("shop/codec.py:loads:Function", "shop/codec.py:parse:Function") in calls
    assert dead_status(graph, "shop/codec.py:parse:Function") != "dead"


def test_method_calls_are_still_attributed_to_the_method(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "shop/orders.py": (
                "def audit(order):\n"
                "    return order\n"
                "\n\n"
                "class Order:\n"
                "    def close(self):\n"
                "        audit(self)\n"
            )
        },
        dead_code=False,
    )
    edge = call_edge(graph, "shop/orders.py:Order.close:Method", "shop/orders.py:audit:Function")
    assert edge is not None
    assert "caller_scope" not in edge.metadata
