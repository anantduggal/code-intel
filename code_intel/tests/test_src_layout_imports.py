"""Absolute imports of a package kept under ``src/`` (the src layout) resolve to the files under ``src/``."""

from __future__ import annotations

from pathlib import Path

from code_intel.tests.graph_fixture import build_python_graph, call_edge

TAX = "def rate(region):\n    return 0.2\n"
TEST = "from shop.tax import rate\n\n\ndef test_rate():\n    assert rate('eu') == 0.2\n"


def test_absolute_import_of_a_src_layout_package_resolves(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {"src/shop/__init__.py": "", "src/shop/tax.py": TAX, "tests/test_tax.py": TEST},
        dead_code=False,
    )
    edge = call_edge(graph, "tests/test_tax.py:test_rate:Function", "src/shop/tax.py:rate:Function")
    assert edge is not None
    assert edge.metadata["resolution_tier"] == "import_resolved"


def test_reexport_from_a_src_layout_package_init_resolves(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "src/shop/__init__.py": "from .tax import rate\n",
            "src/shop/tax.py": TAX,
            "tests/test_tax.py": "from shop import rate\n\n\ndef test_rate():\n    assert rate('eu') == 0.2\n",
        },
        dead_code=False,
    )
    edge = call_edge(graph, "tests/test_tax.py:test_rate:Function", "src/shop/tax.py:rate:Function")
    assert edge is not None
    assert edge.metadata["resolution_tier"] == "import_resolved"


def test_a_src_folder_that_is_itself_a_package_is_not_a_source_root(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {"src/__init__.py": "", "src/shop/__init__.py": "", "src/shop/tax.py": TAX, "tests/test_tax.py": TEST},
        dead_code=False,
    )
    edge = call_edge(graph, "tests/test_tax.py:test_rate:Function", "src/shop/tax.py:rate:Function")
    assert edge is None or edge.metadata["resolution_tier"] != "import_resolved"


def test_a_repo_root_package_wins_over_one_under_src(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "shop/__init__.py": "",
            "shop/tax.py": TAX,
            "src/shop/__init__.py": "",
            "src/shop/tax.py": TAX,
            "tests/test_tax.py": TEST,
        },
        dead_code=False,
    )
    assert call_edge(graph, "tests/test_tax.py:test_rate:Function", "shop/tax.py:rate:Function") is not None
    assert call_edge(graph, "tests/test_tax.py:test_rate:Function", "src/shop/tax.py:rate:Function") is None
