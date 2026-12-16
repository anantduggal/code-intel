"""Symbols named by declared entry points (console scripts, plugin entry points) are alive."""

from __future__ import annotations

from pathlib import Path

from code_intel.tests.graph_fixture import alive_reason, build_python_graph, dead_status

PACKAGE = {
    "shop/__init__.py": "",
    "shop/cli.py": "def main():\n    pass\n\n\ndef unused():\n    pass\n",
    "shop/plugins/__init__.py": "",
    "shop/plugins/invoice.py": "def register():\n    pass\n",
}


def test_pyproject_console_script_and_entry_point_targets_are_alive(tmp_path: Path) -> None:
    files = dict(PACKAGE)
    files["pyproject.toml"] = (
        "[project]\n"
        'name = "shop"\n'
        'version = "0.1.0"\n'
        "\n"
        "[project.scripts]\n"
        'shop = "shop.cli:main"\n'
        "\n"
        '[project.entry-points."shop.plugins"]\n'
        'invoice = "shop.plugins.invoice:register"\n'
    )
    graph = build_python_graph(tmp_path, files)
    assert dead_status(graph, "shop/cli.py:main:Function") == "alive"
    assert "declared entry point 'shop'" in alive_reason(graph, "shop/cli.py:main:Function")
    assert dead_status(graph, "shop/plugins/invoice.py:register:Function") == "alive"
    assert dead_status(graph, "shop/cli.py:unused:Function") == "dead"


def test_src_layout_target_is_matched(tmp_path: Path) -> None:
    files = {f"src/{path}": text for path, text in PACKAGE.items()}
    files["pyproject.toml"] = '[project]\nname = "shop"\nversion = "0"\n\n[project.scripts]\nshop = "shop.cli:main"\n'
    graph = build_python_graph(tmp_path, files)
    assert dead_status(graph, "src/shop/cli.py:main:Function") == "alive"


def test_setup_cfg_console_scripts(tmp_path: Path) -> None:
    files = dict(PACKAGE)
    files["setup.cfg"] = "[options.entry_points]\nconsole_scripts =\n    shop = shop.cli:main\n"
    graph = build_python_graph(tmp_path, files)
    assert dead_status(graph, "shop/cli.py:main:Function") == "alive"


def test_poetry_scripts(tmp_path: Path) -> None:
    files = dict(PACKAGE)
    files["pyproject.toml"] = '[tool.poetry]\nname = "shop"\n\n[tool.poetry.scripts]\nshop = "shop.cli:main"\n'
    graph = build_python_graph(tmp_path, files)
    assert dead_status(graph, "shop/cli.py:main:Function") == "alive"


def test_unparsable_pyproject_is_ignored(tmp_path: Path) -> None:
    files = dict(PACKAGE)
    files["pyproject.toml"] = "[project\nname = \n"
    graph = build_python_graph(tmp_path, files)
    assert dead_status(graph, "shop/cli.py:main:Function") == "dead"
