"""`code-intel sites`: the graph's edges joined with a word search, every hit classified, nothing dropped."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.db import KuzuAdapter
from code_intel.skills.sites import Sites, find_sites, render
from code_intel.skills.source import LineView, Match, PythonView, search, use_shape
from code_intel.tests.graph_fixture import build_python_graph

FILES = {
    "shop/__init__.py": "",
    "shop/cart.py": '''"""Carts. A total is the sum of the prices."""


class Cart:
    def __init__(self):
        self.items = []

    def total(self):
        return sum(self.items)


class Order:
    def total(self):
        return 0


def checkout(cart: Cart, order: Order):
    # the total decides the charge
    a = cart.total()
    b = order.total()
    return a + b


def report(cart: Cart):
    def line():
        return cart.total()
    return line()


def registry(fn):
    return fn
''',
    "shop/api.py": """from shop.cart import checkout as co
from shop.cart import Cart, Order, registry


@registry
def handle():
    return co(Cart(), Order())


def dynamic(obj):
    return getattr(obj, "total")()
""",
    "tests/test_cart.py": """from shop.cart import Cart


def test_total():
    assert Cart().total() == 0
""",
    "README.md": "Call checkout() to pay the total.\n",
}
CART_TOTAL = "shop/cart.py:Cart.total:Method"


@pytest.fixture(scope="module")
def shop(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    root = tmp_path_factory.mktemp("sites") / "repo"
    graph = build_python_graph(root, FILES)
    db = root.parent / "graph.db"
    adapter = KuzuAdapter(db)
    adapter.init_db()
    adapter.drop_and_recreate()
    adapter.bulk_load(graph)
    del adapter
    return root, db


@pytest.fixture(scope="module")
def adapter(shop: tuple[Path, Path]) -> KuzuAdapter:
    a = KuzuAdapter(shop[1])
    a.init_db(read_only=True)
    return a


@pytest.fixture(scope="module")
def cart_total(shop: tuple[Path, Path], adapter: KuzuAdapter) -> Sites:
    return find_sites(adapter, CART_TOTAL, shop[0])


def class_at(sites: Sites, path: str, line: int) -> str:
    return next(h.cls for h in sites.hits if (h.path, h.line) == (path, line))


@pytest.mark.parametrize(
    ("path", "line", "cls"),
    [
        ("shop/cart.py", 19, "calls-target"),  # cart.total(): the graph resolves it to Cart.total
        ("shop/cart.py", 20, "calls-other"),  # order.total(): Order.total, a different symbol of the same name
        ("shop/cart.py", 8, "definition"),
        ("shop/cart.py", 13, "definition"),
        ("shop/cart.py", 1, "text"),  # the module docstring
        ("shop/cart.py", 18, "text"),  # a comment
        ("shop/api.py", 11, "name-string"),  # getattr(obj, "total"): a possible dynamic call
        ("README.md", 1, "unindexed"),  # a file the graph does not parse
    ],
)
def test_each_hit_gets_the_class_its_line_calls_for(cart_total: Sites, path: str, line: int, cls: str) -> None:
    assert class_at(cart_total, path, line) == cls


def test_every_whole_word_occurrence_lands_in_exactly_one_class(cart_total: Sites) -> None:
    assert len(cart_total.hits) == sum(len(re.findall(r"\btotal\b", text)) for text in FILES.values())


def test_a_call_inside_a_nested_def_is_credited_to_the_nested_def(cart_total: Sites) -> None:
    hit = next(h for h in cart_total.hits if (h.path, h.line) == ("shop/cart.py", 26))
    assert (hit.cls, hit.enclosing) == ("calls-target", "report.line")
    assert "shop/cart.py:report.line" in cart_total.callers()
    assert "shop/cart.py:report" not in cart_total.callers()


def test_an_open_line_makes_the_caller_list_a_lower_bound(cart_total: Sites) -> None:
    assert cart_total.open_items(include_tests=True) >= 1
    assert "lower bound" in render(cart_total, include_tests=True)


def test_hits_in_tests_are_counted_but_listed_only_on_request(cart_total: Sites) -> None:
    assert "in tests: --tests lists them" in render(cart_total)
    assert "tests/test_cart.py" in render(cart_total, include_tests=True)


def test_an_import_alias_is_searched_and_its_calls_are_callers(shop: tuple[Path, Path], adapter: KuzuAdapter) -> None:
    sites = find_sites(adapter, "shop/cart.py:checkout:Function", shop[0])
    assert "co" in sites.names
    assert class_at(sites, "shop/api.py", 7) == "calls-target"  # co(Cart(), Order())
    assert sites.callers() == ["shop/api.py:handle"]


def test_with_no_open_line_the_answer_says_it_is_complete(shop: tuple[Path, Path], adapter: KuzuAdapter) -> None:
    sites = find_sites(adapter, "shop/cart.py:checkout:Function", shop[0])
    assert not sites.graph_only  # the module-level import edge is covered by the import line
    assert "complete for these names" in render(sites)


def test_a_decorator_use_is_a_caller(shop: tuple[Path, Path], adapter: KuzuAdapter) -> None:
    sites = find_sites(adapter, "shop/cart.py:registry:Function", shop[0])
    assert class_at(sites, "shop/api.py", 5) == "decorator"
    assert sites.callers() == ["shop/api.py:handle"]


def test_cli_text_report_names_the_other_callee(shop: tuple[Path, Path]) -> None:
    root, db = shop
    run = CliRunner().invoke(cli, ["sites", "Cart.total", "--db", str(db), "--repo", str(root)])
    assert run.exit_code == 0, run.output
    assert "CALLS THE TARGET" in run.output and "-> Order.total" in run.output


def test_cli_json_carries_callers_and_counts(shop: tuple[Path, Path]) -> None:
    root, db = shop
    run = CliRunner().invoke(cli, ["sites", "checkout", "--db", str(db), "--repo", str(root), "--json"])
    data = json.loads(run.output)
    assert data["callers"] == ["shop/api.py:handle"] and data["counts"]["calls-target"] == 1


def test_cli_path_line_means_the_def_holding_that_line(shop: tuple[Path, Path]) -> None:
    root, db = shop  # the skills tell agents to pass a call line on, to get its caller's own sites
    run = CliRunner().invoke(cli, ["sites", "shop/cart.py:19", "--db", str(db), "--repo", str(root)])
    assert run.exit_code == 0, run.output
    assert run.output.startswith("sites of ") and "checkout" in run.output.splitlines()[0]


def test_cli_name_mode_searches_a_word_with_no_graph_symbol(shop: tuple[Path, Path]) -> None:
    root, db = shop
    run = CliRunner().invoke(cli, ["sites", "--name", "items", "--db", str(db), "--repo", str(root)])
    assert run.exit_code == 0 and "Name mode" in run.output and "shop/cart.py:6" in run.output


# ------------------------------------------------------------------------------------------------ source.py


def test_search_outside_git_walks_the_tree_and_skips_dependencies_and_binaries(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("def total():\n    return total\n")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "b.js").write_text("total()\n")
    (tmp_path / "bin.dat").write_bytes(b"\0total")
    assert [(m.path, m.line) for m in search(tmp_path, ["total"])] == [("a.py", 1), ("a.py", 2)]


def match(text: str, name: str = "total") -> Match:
    return Match("x", 1, text.index(name), text, name)


@pytest.mark.parametrize(
    ("text", "shape"),
    [("x = total(1)", "call"), ("total <int>(1)", "call"), ("total!(x)", "call"), ("@total", "decorator"), ("f(total)", "")],
)
def test_use_shape_reads_the_characters_around_the_name(text: str, shape: str) -> None:
    assert use_shape(match(text)) == shape


@pytest.mark.parametrize(
    ("text", "seen_as"),
    [
        ("x = total()", None),  # code
        ("// the total", ""),  # a comment
        ('k = "total"', "total"),  # inside a one-line literal: its value
        ('msg = "the total is"', "the total is"),
    ],
)
def test_line_view_tells_text_from_code(text: str, seen_as: str | None) -> None:
    assert LineView().text_at(match(text)) == seen_as


def test_python_view_reads_scopes_and_strings_from_the_parser() -> None:
    view = PythonView.parse('def outer():\n    def total():\n        return "total"\n')
    assert view is not None
    assert view.enclosing(3) == "outer.total"
    assert view.defines(Match("x", 2, 8, "    def total():", "total"))
    assert view.text_at(Match("x", 3, 16, '        return "total"', "total")) == "total"


def test_python_view_is_none_for_a_file_that_does_not_parse() -> None:
    assert PythonView.parse("def (:\n") is None
