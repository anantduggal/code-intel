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


def test_a_one_character_prefix_counts_only_on_self(tmp_path: Path) -> None:
    # getattr(self, "_" + style) reaches this class's _* methods; getattr(obj, "_" + style) is too wide to count
    source = (
        "class Caption:\n"
        "    def draw(self):\n"
        "        return getattr(self, '_' + self.style)()\n\n"
        "    def _paper(self):\n"
        "        return 'paper'\n\n\n"
        "class Ticket:\n"
        "    def _stub(self):\n"
        "        return 1\n\n\n"
        "def render(obj, style):\n"
        "    return getattr(obj, '_' + style)()\n\n\n"
        "Caption().draw()\nTicket()\nrender(Ticket(), 'stub')\n"
    )
    graph = build_python_graph(tmp_path, {"shop/caption.py": source})
    assert _status(graph, "shop/caption.py:Caption._paper:Method") == "alive"
    assert _status(graph, "shop/caption.py:Ticket._stub:Method") == "dead"


def test_getattr_on_self_outside_a_class_reaches_methods_not_functions(tmp_path: Path) -> None:
    # a module-level property factory: self is an instance, so "_" + name reaches methods, never a module function
    source = (
        "def _computed(name):\n"
        "    return property(lambda self: getattr(self, '_' + name)())\n\n\n"
        "def _never_called():\n"
        "    return 1\n\n\n"
        "class Shape:\n"
        "    area = _computed('area')\n\n"
        "    def _area(self):\n"
        "        return 1\n\n\n"
        "def run():\n"
        "    return Shape().area\n"
    )
    graph = build_python_graph(tmp_path, {"shop/props.py": source, "main.py": "from shop.props import run\nrun()\n"})
    assert _status(graph, "shop/props.py:Shape._area:Method") == "alive"
    assert _status(graph, "shop/props.py:_never_called:Function") == "dead"


DISPATCH = """\
class Formatter:
    def format(self, pieces):
        return [getattr(self, piece)() for piece in pieces]


class DateFormat(Formatter):
    def I(self):
        return 1

    def _unused_helper(self):
        return 2


class Cache:
    def get(self, name):
        return getattr(self, name)

    def compute(self):
        return 3


class Unrelated:
    def I(self):
        return 4


def make_getter(name):
    return lambda self: getattr(self, name)()


def stray():
    return 5


def run():
    return DateFormat().format("I"), Cache().get("x"), make_getter("x"), Unrelated()
"""

TWO_STEP = """\
import re


class View:
    def dispatch(self, method):
        handler = getattr(self, method.lower(), self.not_allowed)
        return handler()

    def not_allowed(self):
        return 405


class Detail(View):
    def get(self):
        return 200


class Store:
    def read(self, name):
        value = getattr(self, name)
        return value

    def compute(self):
        return 3


class Other:
    def get(self):
        return 1

    def I(self):
        return 2


FLAGS = re.I


def run():
    return Detail().dispatch("GET"), Store().read("x"), Other(), FLAGS
"""


def test_a_computed_getattr_on_self_that_is_called_reaches_the_class_family(tmp_path: Path) -> None:
    # Django's dateformat: Formatter.format calls getattr(self, piece)() for each format character, so every method
    # of the formatter's family may run; on any class outside that family, or from outside a class, it reaches nothing
    graph = build_python_graph(tmp_path, {"shop/fmt.py": DISPATCH, "main.py": "from shop.fmt import run\nrun()\n"})
    assert _status(graph, "shop/fmt.py:DateFormat.I:Method") == "alive"
    assert _status(graph, "shop/fmt.py:DateFormat._unused_helper:Method") == "alive"  # any name: the family's methods
    assert "computed getattr on self" in _reason(graph, "shop/fmt.py:DateFormat.I:Method")
    assert _status(graph, "shop/fmt.py:Unrelated.I:Method") == "dead"
    assert _status(graph, "shop/fmt.py:Cache.compute:Method") == "dead"  # getattr(self, name) not called: data
    assert _status(graph, "shop/fmt.py:stray:Function") == "dead"


def test_a_computed_getattr_on_self_assigned_and_then_called_reaches_the_class_family(tmp_path: Path) -> None:
    # Django's View.dispatch: handler = getattr(self, method, ...); return handler(...). Assigned but never called,
    # it reads data; and re.I reads the re module, not Other.I
    graph = build_python_graph(tmp_path, {"shop/views.py": TWO_STEP, "main.py": "from shop.views import run\nrun()\n"})
    assert _status(graph, "shop/views.py:Detail.get:Method") == "alive"
    assert "computed getattr on self" in _reason(graph, "shop/views.py:Detail.get:Method")
    assert _status(graph, "shop/views.py:Store.compute:Method") == "dead"
    assert _status(graph, "shop/views.py:Other.get:Method") == "dead"
    assert _status(graph, "shop/views.py:Other.I:Method") == "dead"


NESTED = """\
class ScreenshotCase:
    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        for case in ("dark", "light"):
            def test(self, _case=case):
                return getattr(self, _case)()

            setattr(cls, "test_" + case, test)

    def dark(self):
        return 1


class HomePage(ScreenshotCase):
    pass


class Report:
    def render(self):
        return 2

    def _stale(self):
        return 3


def run():
    return HomePage(), Report().render()
"""


def test_a_computed_getattr_on_self_in_a_nested_def_reaches_only_its_class_family(tmp_path: Path) -> None:
    # Django's SeleniumTestCase.__init_subclass__ defines `def test(self, ...)` that calls getattr(self, case)().
    # Since nested defs are their own nodes, the read sat in a function with no class, which reached every method of
    # every class: one such test helper kept each would-be-dead method of Django alive. Its class is the class of
    # the method the def sits in
    graph = build_python_graph(tmp_path, {"shop/shots.py": NESTED, "main.py": "from shop.shots import run\nrun()\n"})
    assert _status(graph, "shop/shots.py:ScreenshotCase.dark:Method") == "alive"
    assert "computed getattr on self" in _reason(graph, "shop/shots.py:ScreenshotCase.dark:Method")
    assert _status(graph, "shop/shots.py:Report._stale:Method") == "dead"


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


def test_third_party_framework_registries_keep_handlers_alive(tmp_path: Path) -> None:
    # the framework calls these; no call or read in the repo reaches them
    source = (
        "from flask import Blueprint\n"
        "import pluggy\n"
        "from django import template\n"
        "from celery import Celery\n\n"
        "bp = Blueprint('orders', __name__)\n"
        "hookimpl = pluggy.HookimplMarker('shop')\n"
        "register = template.Library()\n"
        "worker = Celery('shop')\n\n\n"
        "@bp.get('/orders')\ndef list_orders():\n    return []\n\n\n"
        "@bp.errorhandler(404)\ndef order_missing(error):\n    return 'missing'\n\n\n"
        "@hookimpl\ndef shop_configure(config):\n    return config\n\n\n"
        "@register.filter\ndef money(value):\n    return value\n\n\n"
        "@worker.task\ndef send_invoice(order_id):\n    return order_id\n\n\n"
        "def _unused_helper():\n    return 1\n"
    )
    graph = build_python_graph(tmp_path, {"shop/_hooks.py": source})
    for name in ("list_orders", "order_missing", "shop_configure", "money", "send_invoice"):
        assert _status(graph, f"shop/_hooks.py:{name}:Function") == "alive", name
    assert _status(graph, "shop/_hooks.py:_unused_helper:Function") == "dead"


def test_pytest_hooks_in_conftest_are_alive(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {"tests/conftest.py": "def pytest_configure(config):\n    config.addinivalue_line('markers', 'slow')\n"},
    )
    assert _status(graph, "tests/conftest.py:pytest_configure:Function") == "alive"


def test_a_plugin_marker_under_any_name_registers(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "shop/markers.py": "import pluggy\n\nimpl = pluggy.HookimplMarker('shop')\n",
            "shop/_plugin.py": "from shop.markers import impl\n\n\n@impl\ndef shop_ready(config):\n    return config\n",
        },
    )
    assert _status(graph, "shop/_plugin.py:shop_ready:Function") == "alive"
    assert "HookimplMarker at shop/markers.py:3" in _reason(graph, "shop/_plugin.py:shop_ready:Function")


def test_mock_patch_is_not_a_route(tmp_path: Path) -> None:
    # `patch` is an HTTP verb, but mock.patch takes a dotted target, not a path
    source = "from unittest import mock\n\n\n@mock.patch('shop.orders.now')\ndef _old_check(now):\n    return now\n"
    graph = build_python_graph(tmp_path, {"shop/_checks.py": source})
    assert _status(graph, "shop/_checks.py:_old_check:Function") == "dead"
