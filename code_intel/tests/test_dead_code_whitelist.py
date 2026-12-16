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


def test_stdlib_base_reached_through_an_imported_name_and_extra_protocols(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "shop/streams.py": (
                "import textwrap\n"
                "from io import RawIOBase\n"
                "from typing import BinaryIO\n"
                "\n\n"
                "class _Reader(RawIOBase, BinaryIO):\n"
                "    def readinto(self, buffer):\n"
                "        return 0\n"
                "\n\n"
                "class Wrapper(textwrap.TextWrapper):\n"
                "    def _handle_long_word(self, chunks, line, width, max_width):\n"
                "        return None\n"
                "\n\n"
                "class Widget:\n"
                "    def _repr_mimebundle_(self, include=None, exclude=None):\n"
                "        return {}\n"
                "\n"
                "    def __subclasshook__(cls, other):\n"
                "        return NotImplemented\n"
            ),
        },
    )
    for nid in ("shop/streams.py:_Reader.readinto:Method", "shop/streams.py:Wrapper._handle_long_word:Method",
                "shop/streams.py:Widget._repr_mimebundle_:Method", "shop/streams.py:Widget.__subclasshook__:Method"):
        assert dead_status(graph, nid) == "alive", nid


def test_asv_class_without_a_benchmark_method_is_not_a_suite(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "asv.conf.json": '{"version": 1}',
            "benchmarks/bench_cart.py": "class CartSuite:\n    def setup(self):\n        pass\n\n    def test_cart(self):\n        pass\n",
        },
    )
    assert dead_status(graph, "benchmarks/bench_cart.py:CartSuite:Class") == "dead"
    assert dead_status(graph, "benchmarks/bench_cart.py:CartSuite.setup:Method") == "dead"


def test_a_duck_typed_stream_keeps_its_file_protocol_methods(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "shop/streams.py": (
                "class ReceiptStream:\n"
                "    def __init__(self, raw):\n"
                "        self.raw = raw\n"
                "\n"
                "    def write(self, text):\n"
                "        return self.raw.write(text)\n"
                "\n"
                "    def writelines(self, lines):\n"
                "        for line in lines:\n"
                "            self.write(line)\n"
                "\n"
                "    def isatty(self):\n"
                "        return False\n"
                "\n"
                "    def stale_helper(self):\n"
                "        return 1\n"
                "\n\n"
                "class Order:\n"
                "    def close(self):\n"
                "        return None\n"
                "\n\n"
                "def open_receipt(raw):\n"
                "    return ReceiptStream(raw), Order()\n"
            ),
        },
    )
    for m in ("writelines", "isatty"):
        assert dead_status(graph, f"shop/streams.py:ReceiptStream.{m}:Method") == "alive", m
    assert dead_status(graph, "shop/streams.py:ReceiptStream.stale_helper:Method") == "dead"
    # one protocol-named method does not make a class a stream
    assert dead_status(graph, "shop/streams.py:Order.close:Method") == "dead"
