"""A decorator runs when its definition executes, so the enclosing scope (module or class body) calls it:
bare ``@dec``, ``@mod.dec`` and ``@dec(...)`` alike."""

from __future__ import annotations

from pathlib import Path

from code_intel.tests.graph_fixture import build_python_graph, call_edge, dead_status

HOOKS = (
    "def register(fn):\n"
    "    return fn\n"
    "\n\n"
    "def register_as(name):\n"
    "    def deco(fn):\n"
    "        return fn\n"
    "    return deco\n"
    "\n\n"
    "def route_name():\n"
    "    return 'orders'\n"
)
FILE = "shop/views.py:views.py:File"


def _graph(tmp_path: Path, views: str, dead_code: bool = False):
    return build_python_graph(
        tmp_path, {"shop/__init__.py": "", "shop/hooks.py": HOOKS, "shop/views.py": views}, dead_code=dead_code,
    )


def test_bare_decorator_is_called_by_the_module(tmp_path: Path) -> None:
    graph = _graph(tmp_path, "from shop.hooks import register\n\n\n@register\ndef list_orders():\n    return []\n")
    edge = call_edge(graph, FILE, "shop/hooks.py:register:Function")
    assert edge is not None
    assert edge.metadata["resolution_tier"] == "import_resolved"


def test_decorator_factory_and_its_arguments_are_called_by_the_module(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path,
        "from shop.hooks import register_as, route_name\n\n\n"
        "@register_as(route_name())\ndef list_orders():\n    return []\n",
    )
    assert call_edge(graph, FILE, "shop/hooks.py:register_as:Function") is not None
    assert call_edge(graph, FILE, "shop/hooks.py:route_name:Function") is not None
    assert call_edge(graph, "shop/views.py:list_orders:Function", "shop/hooks.py:register_as:Function") is None


def test_method_decorator_is_called_by_the_class_and_class_decorator_by_the_module(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path,
        "from shop.hooks import register, register_as\n\n\n"
        "@register\n"
        "class OrderView:\n"
        "    @register_as('get')\n"
        "    def get(self):\n"
        "        return []\n",
    )
    assert call_edge(graph, FILE, "shop/hooks.py:register:Function") is not None
    assert call_edge(graph, "shop/views.py:OrderView:Class", "shop/hooks.py:register_as:Function") is not None


def test_a_decorator_used_only_on_an_unused_function_is_alive(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path, "from shop.hooks import register\n\n\n@register\ndef unused_view():\n    return []\n", dead_code=True,
    )
    assert dead_status(graph, "shop/hooks.py:register:Function") != "dead"
