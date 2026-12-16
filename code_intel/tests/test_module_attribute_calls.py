"""``mod.func()`` resolves when ``mod`` is an imported module: to the function or class defined there, or to the
name the module itself imports (a package re-export)."""

from __future__ import annotations

from pathlib import Path

from code_intel.tests.graph_fixture import build_python_graph, call_edge

TAX = "def rate(region):\n    return 0.2\n\n\nclass Receipt:\n    pass\n"


def _graph(tmp_path: Path, caller: str, init: str = ""):
    return build_python_graph(
        tmp_path,
        {"shop/__init__.py": init, "shop/tax.py": TAX, "shop/hooks.py": "def register(fn):\n    return fn\n",
         "shop/checkout.py": caller},
        dead_code=False,
    )


CALLER = "shop/checkout.py:total:Function"


def test_from_package_import_module(tmp_path: Path) -> None:
    graph = _graph(tmp_path, "from shop import tax\n\n\ndef total():\n    return tax.rate('eu'), tax.Receipt()\n")
    edge = call_edge(graph, CALLER, "shop/tax.py:rate:Function")
    assert edge is not None
    assert edge.metadata["resolution_tier"] == "import_resolved"
    assert call_edge(graph, CALLER, "shop/tax.py:Receipt:Class") is not None


def test_relative_module_import(tmp_path: Path) -> None:
    graph = _graph(tmp_path, "from . import tax\n\n\ndef total():\n    return tax.rate('eu')\n")
    assert call_edge(graph, CALLER, "shop/tax.py:rate:Function") is not None


def test_aliased_dotted_module_import(tmp_path: Path) -> None:
    graph = _graph(tmp_path, "import shop.tax as tax_mod\n\n\ndef total():\n    return tax_mod.rate('eu')\n")
    assert call_edge(graph, CALLER, "shop/tax.py:rate:Function") is not None


def test_package_reexport(tmp_path: Path) -> None:
    graph = _graph(tmp_path, "import shop\n\n\ndef total():\n    return shop.rate('eu')\n", init="from .tax import rate\n")
    assert call_edge(graph, CALLER, "shop/tax.py:rate:Function") is not None


def test_unaliased_dotted_import_binds_only_the_top_package(tmp_path: Path) -> None:
    # ``import shop.tax`` binds ``shop``; ``tax.rate()`` here refers to an unrelated local ``tax``.
    graph = _graph(tmp_path, "import shop.tax\n\n\ndef total(tax):\n    return tax.rate('eu')\n")
    assert call_edge(graph, CALLER, "shop/tax.py:rate:Function") is None


def test_module_qualified_bare_decorator(tmp_path: Path) -> None:
    graph = _graph(tmp_path, "from shop import hooks\n\n\n@hooks.register\ndef total():\n    return []\n")
    assert call_edge(graph, "shop/checkout.py:checkout.py:File", "shop/hooks.py:register:Function") is not None


def test_a_local_named_like_an_imported_module_is_not_the_module(tmp_path: Path) -> None:
    graph = _graph(tmp_path, "from shop import tax\n\n\ndef total(tax):\n    return tax.rate('eu')\n")
    assert call_edge(graph, CALLER, "shop/tax.py:rate:Function") is None
