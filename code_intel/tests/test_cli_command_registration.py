"""Commands registered on a CLI group or app object are alive (click groups, typer apps)."""

from __future__ import annotations

from pathlib import Path

from code_intel.tests.graph_fixture import alive_reason, build_python_graph, dead_status

CLICK_CLI = (
    "import click\n"
    "\n\n"
    "@click.group()\n"
    "def cli():\n"
    "    pass\n"
    "\n\n"
    "@cli.command()\n"
    "def ship():\n"
    "    pass\n"
    "\n\n"
    "@cli.group()\n"
    "def orders():\n"
    "    pass\n"
    "\n\n"
    "@orders.command('list')\n"
    "def list_orders():\n"
    "    pass\n"
)

TYPER_CLI = (
    "import typer\n"
    "\n"
    "app = typer.Typer()\n"
    "\n\n"
    "@app.command()\n"
    "def checkout():\n"
    "    pass\n"
)

PLAIN_DECORATOR = (
    "def traced(func):\n"
    "    return func\n"
    "\n\n"
    "@traced\n"
    "def helper():\n"
    "    pass\n"
)


def test_click_group_commands_and_subgroups_are_alive(tmp_path: Path) -> None:
    graph = build_python_graph(tmp_path, {"shop/cli.py": CLICK_CLI})
    for name in ("cli", "ship", "orders", "list_orders"):
        node_id = f"shop/cli.py:{name}:Function"
        assert dead_status(graph, node_id) == "alive", name
        assert alive_reason(graph, node_id).startswith("alive_framework"), name


def test_typer_app_commands_are_alive(tmp_path: Path) -> None:
    graph = build_python_graph(tmp_path, {"shop/app.py": TYPER_CLI})
    assert dead_status(graph, "shop/app.py:checkout:Function") == "alive"


def test_a_plain_decorator_does_not_make_a_function_alive(tmp_path: Path) -> None:
    graph = build_python_graph(tmp_path, {"shop/util.py": PLAIN_DECORATOR})
    assert dead_status(graph, "shop/util.py:helper:Function") == "dead"


def test_result_callback_is_registration(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {"shop/cli.py": CLICK_CLI + "\n\n@cli.result_callback()\ndef process_results(results):\n    pass\n"},
    )
    assert dead_status(graph, "shop/cli.py:process_results:Function") == "alive"
