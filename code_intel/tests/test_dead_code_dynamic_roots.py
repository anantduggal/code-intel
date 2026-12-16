"""Code reached without a call or a plain name read: registering decorators, f-string reads, getattr by prefix.

main 81a8c9a confirmed each of these dead. They are the alive controls of the planted oracle (eval/dead/planted.py),
and the first two were found by running code-intel on code-intel. Each test also checks that a truly unused
neighbour is still dead, so a rule cannot pass by keeping everything.
"""

from __future__ import annotations

from pathlib import Path

from code_intel.tests.graph_fixture import build_python_graph


def _status(graph, node_id: str) -> str | None:
    return (graph.get_node(node_id).metadata or {}).get("dead_status")


def _reason(graph, node_id: str) -> str:
    meta = graph.get_node(node_id).metadata or {}
    return meta.get("alive_reason") or meta.get("dead_reason") or ""


def test_functions_stored_by_a_registering_decorator_factory_are_alive(tmp_path: Path) -> None:
    source = (
        "CHECKS = {}\n\n\n"
        "def register_check(name):\n"
        "    def deco(fn):\n"
        "        CHECKS[name] = fn\n"
        "        return fn\n"
        "    return deco\n\n\n"
        "@register_check('stock')\n"
        "def _stock_is_positive(order):\n"
        "    return order\n\n\n"
        "def _never_registered(order):\n"
        "    return order\n\n\n"
        "def run_checks(order):\n"
        "    return [fn(order) for fn in CHECKS.values()]\n"
    )
    graph = build_python_graph(tmp_path, {"shop/checks.py": source})
    assert _status(graph, "shop/checks.py:_stock_is_positive:Function") == "alive"
    assert "@register_check stores it in a registry" in _reason(graph, "shop/checks.py:_stock_is_positive:Function")
    assert _status(graph, "shop/checks.py:_never_registered:Function") == "dead"


def test_a_plain_decorator_that_appends_registers_too(tmp_path: Path) -> None:
    source = (
        "HOOKS = []\n\n\ndef on_paid(fn):\n    HOOKS.append(fn)\n    return fn\n\n\n@on_paid\ndef _send_receipt(order):\n    return order\n"
    )
    graph = build_python_graph(tmp_path, {"shop/hooks.py": source})
    assert _status(graph, "shop/hooks.py:_send_receipt:Function") == "alive"


def test_a_decorator_that_only_wraps_registers_nothing(tmp_path: Path) -> None:
    source = (
        "import functools\n\n\n"
        "def logged(fn):\n"
        "    @functools.wraps(fn)\n"
        "    def inner(*args):\n"
        "        return fn(*args)\n"
        "    return inner\n\n\n"
        "@logged\n"
        "def _unused_total(order):\n"
        "    return order\n"
    )
    graph = build_python_graph(tmp_path, {"shop/log.py": source})
    assert _status(graph, "shop/log.py:_unused_total:Function") == "dead"


def test_a_constant_read_only_in_an_f_string_is_alive(tmp_path: Path) -> None:
    source = 'SKU_PREFIX = "sku"\nLABEL = f"{SKU_PREFIX}-label"\nUNUSED_PREFIX = "old"\n'
    graph = build_python_graph(tmp_path, {"shop/labels.py": source, "shop/use.py": "from shop.labels import LABEL\n\nprint(LABEL)\n"})
    assert _status(graph, "shop/labels.py:SKU_PREFIX:Constant") == "alive"
    assert _status(graph, "shop/labels.py:UNUSED_PREFIX:Constant") == "dead"


def test_methods_reached_by_getattr_with_a_prefix_are_alive(tmp_path: Path) -> None:
    source = (
        "class Router:\n"
        "    def dispatch(self, kind, order):\n"
        "        return getattr(self, '_handle_' + kind)(order)\n\n"
        "    def _handle_refund(self, order):\n"
        "        return order\n\n"
        "    def _archive(self, order):\n"
        "        return order\n\n\n"
        "Router().dispatch('refund', 1)\n"
    )
    graph = build_python_graph(tmp_path, {"shop/router.py": source})
    assert _status(graph, "shop/router.py:Router._handle_refund:Method") == "alive"
    assert "names starting '_handle_' are looked up by getattr" in _reason(graph, "shop/router.py:Router._handle_refund:Method")
    assert _status(graph, "shop/router.py:Router._archive:Method") == "dead"


def test_getattr_on_self_reaches_only_the_class_family(tmp_path: Path) -> None:
    # the base dispatches on self: a subclass's method is reached, a same-prefix method of an unrelated class is not
    source = (
        "class Exporter:\n"
        "    def run(self, fmt):\n"
        "        return getattr(self, 'export_' + fmt)()\n\n\n"
        "class CsvExporter(Exporter):\n"
        "    def export_csv(self):\n"
        "        return 'csv'\n\n\n"
        "class Invoice:\n"
        "    def export_pdf(self):\n"
        "        return 'pdf'\n\n\n"
        "CsvExporter().run('csv')\nInvoice()\n"
    )
    graph = build_python_graph(tmp_path, {"shop/export.py": source})
    assert _status(graph, "shop/export.py:CsvExporter.export_csv:Method") == "alive"
    assert _status(graph, "shop/export.py:Invoice.export_pdf:Method") == "dead"


def test_setattr_with_a_prefix_keeps_nothing_alive(tmp_path: Path) -> None:
    # setattr(cls, "get_%s_display" % name, ...) creates attributes; it reads no existing method
    source = (
        "class Field:\n"
        "    def contribute(self, cls, name):\n"
        "        setattr(cls, 'get_%s_display' % name, None)\n\n"
        "    def get_old_display(self):\n"
        "        return 1\n\n\n"
        "Field().contribute(object, 'x')\n"
    )
    graph = build_python_graph(tmp_path, {"shop/fields.py": source})
    assert _status(graph, "shop/fields.py:Field.get_old_display:Method") == "dead"


def test_roots_and_decorators_from_code_intel_toml(tmp_path: Path) -> None:
    # a plug-in folder loaded by path and a third-party hook decorator: nothing in the code reveals either
    (tmp_path / ".code-intel.toml").write_text(
        '[dead_code]\nroots = ["shop/plugins/*.py:*", "export_*"]\nalive_decorators = ["@hookimpl"]\n'
    )
    graph = build_python_graph(
        tmp_path,
        {
            "shop/plugins/tax.py": "def apply_tax(order):\n    return order\n",
            "shop/report.py": (
                "def export_csv(rows):\n    return rows\n\n\n"
                "@hookimpl\ndef on_refund(order):\n    return order\n\n\n"
                "def _old_report(rows):\n    return rows\n"
            ),
        },
    )
    assert _status(graph, "shop/plugins/tax.py:apply_tax:Function") == "alive"
    assert "root pattern 'shop/plugins/*.py:*'" in _reason(graph, "shop/plugins/tax.py:apply_tax:Function")
    assert _status(graph, "shop/report.py:export_csv:Function") == "alive"
    assert _status(graph, "shop/report.py:on_refund:Function") == "alive"
    assert _status(graph, "shop/report.py:_old_report:Function") == "dead"
