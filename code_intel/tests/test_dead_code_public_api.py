"""Exports and the public API of a library are dead-code roots.

Any repo: an explicit re-export (``from .core import Context as Context``) or an ``__all__`` entry keeps its
target alive. A library (packaging metadata, no console scripts; or ``public-api = true``): every public symbol
in a public module of a package is alive."""

from __future__ import annotations

from pathlib import Path

from code_intel.tests.graph_fixture import build_python_graph, dead_status

CORE = (
    "class Context:\n"
    "    def scope(self):\n"
    "        return self\n"
    "\n\n"
    "class _Frame:\n"
    "    def push(self):\n"
    "        return self\n"
    "\n\n"
    "def make_order():\n"
    "    return 1\n"
    "\n\n"
    "def _make_draft():\n"
    "    return 1\n"
    "\n\n"
    "class Helper:\n"
    "    pass\n"
)
APP = "[project]\nname = 'shop'\n\n[project.scripts]\nshop = 'shop.cli:main'\n"
LIB = "[project]\nname = 'shop'\n"


def _alive_reason(graph, node_id: str) -> str:
    return (graph.get_node(node_id).metadata or {}).get("alive_reason", "")


def test_explicit_reexport_and_dunder_all_are_roots_in_any_repo(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "pyproject.toml": APP,
            "shop/cli.py": "def main():\n    return 0\n",
            "shop/core.py": CORE,
            "shop/__init__.py": "from .core import Context as Context\nfrom .core import make_order\n\n__all__ = ['make_order']\n",
        },
    )
    assert dead_status(graph, "shop/core.py:Context:Class") == "alive"
    assert "re-export" in _alive_reason(graph, "shop/core.py:Context:Class")
    assert dead_status(graph, "shop/core.py:make_order:Function") == "alive"


def test_plain_import_in_an_application_init_is_not_a_root(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "pyproject.toml": APP,
            "shop/cli.py": "def main():\n    return 0\n",
            "shop/core.py": CORE,
            "shop/__init__.py": "from .core import Helper\n",
        },
    )
    assert dead_status(graph, "shop/core.py:Helper:Class") == "dead"
    assert dead_status(graph, "shop/core.py:make_order:Function") == "dead"


def test_library_public_api_is_alive_and_private_names_are_not(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "pyproject.toml": LIB,
            "src/shop/__init__.py": "",
            "src/shop/core.py": CORE,
            "src/shop/_impl.py": "def hidden_engine():\n    return 1\n",
            "tests/helpers.py": "def build_fixture():\n    return 1\n",
        },
    )
    for nid in ("src/shop/core.py:Context:Class", "src/shop/core.py:Context.scope:Method",
                "src/shop/core.py:make_order:Function"):
        assert dead_status(graph, nid) == "alive", nid
        assert "public API" in _alive_reason(graph, nid)
    for nid in ("src/shop/core.py:_make_draft:Function", "src/shop/core.py:_Frame.push:Method",
                "src/shop/_impl.py:hidden_engine:Function"):
        assert dead_status(graph, nid) == "dead", nid
    # tests/ is never public API (its symbols are kept alive by the test classifier instead)
    assert "public API" not in _alive_reason(graph, "tests/helpers.py:build_fixture:Function")


def test_public_api_mode_can_be_switched_off(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "pyproject.toml": LIB + "\n[tool.code-intel.dead-code]\npublic-api = false\n",
            "shop/__init__.py": "",
            "shop/core.py": CORE,
        },
    )
    assert dead_status(graph, "shop/core.py:make_order:Function") == "dead"


def test_console_scripts_in_setup_py_make_an_application(tmp_path: Path) -> None:
    # Django declared its command in setup.py, then in setup.cfg: either place must give the same answer
    setup_py = "from setuptools import setup\n\nsetup(name='shop', entry_points={'console_scripts': ['shop = shop.cli:main']})\n"
    graph = build_python_graph(tmp_path, {"setup.py": setup_py, "shop/__init__.py": "", "shop/core.py": CORE})
    assert dead_status(graph, "shop/core.py:make_order:Function") == "dead"


def test_library_reexport_from_a_private_module_is_public_api(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "pyproject.toml": LIB,
            "shop/__init__.py": "from ._extension import load_extension\n",
            "shop/_extension.py": "def load_extension(app):\n    return app\n\n\ndef _private_hook():\n    return 1\n",
        },
    )
    assert dead_status(graph, "shop/_extension.py:load_extension:Function") == "alive"
    assert dead_status(graph, "shop/_extension.py:_private_hook:Function") == "dead"
