"""Whitelists keep symbols alive that no call or read reveals: configured name/decorator globs, methods that a
stdlib base class calls implicitly (protocol methods), and benchmark methods an asv config discovers."""

from __future__ import annotations

from pathlib import Path

from code_intel.tests.graph_fixture import build_python_graph, dead_status

EXPORTS = (
    "def legacy_export(order):\n"
    "    return order\n"
    "\n\n"
    "def hook(fn):\n"
    "    return fn\n"
    "\n\n"
    "@hook\n"
    "def on_checkout(order):\n"
    "    return order\n"
    "\n\n"
    "def stale(order):\n"
    "    return order\n"
)


def _alive_reason(graph, node_id: str) -> str:
    return (graph.get_node(node_id).metadata or {}).get("alive_reason", "")


def test_ignore_names_and_ignore_decorators_from_code_intel_config(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "pyproject.toml": (
                "[project]\nname = 'shop'\n\n"
                "[tool.code-intel.dead-code]\nignore-names = ['legacy_*']\nignore-decorators = ['@hook']\n"
            ),
            "shop/exports.py": EXPORTS,
        },
    )
    assert dead_status(graph, "shop/exports.py:legacy_export:Function") == "alive"
    assert "ignore-names" in _alive_reason(graph, "shop/exports.py:legacy_export:Function")
    assert dead_status(graph, "shop/exports.py:on_checkout:Function") == "alive"
    assert dead_status(graph, "shop/exports.py:stale:Function") == "dead"


def test_vulture_config_is_honoured_when_there_is_no_code_intel_section(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "pyproject.toml": "[tool.vulture]\nignore_names = ['legacy_export']\nignore_decorators = ['@ho*']\n",
            "shop/exports.py": EXPORTS,
        },
    )
    assert dead_status(graph, "shop/exports.py:legacy_export:Function") == "alive"
    assert dead_status(graph, "shop/exports.py:on_checkout:Function") == "alive"
    assert dead_status(graph, "shop/exports.py:stale:Function") == "dead"


def test_stdlib_protocol_methods_are_alive_through_inheritance(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "shop/streams.py": (
                "import io\n"
                "\n\n"
                "class OrderReader(io.RawIOBase):\n"
                "    def readinto(self, buffer):\n"
                "        return 0\n"
                "\n\n"
                "class GzipOrderReader(OrderReader):\n"
                "    def readable(self):\n"
                "        return True\n"
                "\n\n"
                "class Plain:\n"
                "    def seekable_orders(self):\n"
                "        return False\n"
            ),
        },
    )
    assert dead_status(graph, "shop/streams.py:OrderReader.readinto:Method") == "alive"
    assert dead_status(graph, "shop/streams.py:GzipOrderReader.readable:Method") == "alive"
    assert "protocol" in _alive_reason(graph, "shop/streams.py:OrderReader.readinto:Method")
    assert dead_status(graph, "shop/streams.py:Plain.seekable_orders:Method") == "dead"


def test_asv_benchmark_methods_are_alive_only_with_an_asv_config(tmp_path: Path) -> None:
    bench = (
        "class CheckoutSuite:\n"
        "    def setup(self):\n"
        "        self.cart = []\n"
        "\n"
        "    def time_checkout(self):\n"
        "        return len(self.cart)\n"
        "\n"
        "    def peakmem_cart(self):\n"
        "        return 0\n"
        "\n"
        "    def stale_helper(self):\n"
        "        return 0\n"
    )
    with_asv = build_python_graph(
        tmp_path / "a", {"asv.conf.json": '{"version": 1, "benchmark_dir": "bench"}', "bench/bench_cart.py": bench},
    )
    for name in ("setup", "time_checkout", "peakmem_cart"):
        assert dead_status(with_asv, f"bench/bench_cart.py:CheckoutSuite.{name}:Method") == "alive", name
    assert dead_status(with_asv, "bench/bench_cart.py:CheckoutSuite.stale_helper:Method") == "dead"
    assert dead_status(with_asv, "bench/bench_cart.py:CheckoutSuite:Class") == "alive"

    without = build_python_graph(tmp_path / "b", {"bench/bench_cart.py": bench})
    assert dead_status(without, "bench/bench_cart.py:CheckoutSuite.time_checkout:Method") == "dead"
