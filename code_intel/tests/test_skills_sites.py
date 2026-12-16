"""`code-intel sites`: the graph's edges joined with a word search, every hit classified, nothing dropped."""

from __future__ import annotations

import json
import re

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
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


@pytest.fixture(scope="module")
def shop(tmp_path_factory):
    from code_intel.db import KuzuAdapter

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
def adapter(shop):
    from code_intel.db import KuzuAdapter

    a = KuzuAdapter(shop[1])
    a.init_db(read_only=True)
    return a


def classes(result):
    return {(h.path, h.line): h.cls for h in result.hits}


def test_same_name_methods_are_told_apart_and_nothing_is_dropped(shop, adapter):
    from code_intel.skills.sites import find_sites

    res = find_sites(adapter, "shop/cart.py:Cart.total:Method", shop[0])
    got = classes(res)
    assert got[("shop/cart.py", 19)] == "calls-target"  # cart.total()
    assert got[("shop/cart.py", 20)] == "calls-other"  # order.total(): Order.total, not the target
    assert got[("shop/cart.py", 8)] == "definition" and got[("shop/cart.py", 13)] == "definition"
    assert got[("shop/cart.py", 1)] == "text" and got[("shop/cart.py", 18)] == "text"  # docstring and comment
    assert got[("shop/api.py", 11)] == "name-string"  # getattr(obj, "total"): a possible dynamic call
    assert got[("README.md", 1)] == "unindexed"
    # every whole-word occurrence of the name is accounted for, in exactly one class
    assert len(res.hits) == sum(len(re.findall(r"\btotal\b", text)) for text in FILES.values())


def test_a_call_inside_a_nested_def_is_credited_to_the_nested_def(shop, adapter):
    from code_intel.skills.sites import find_sites

    res = find_sites(adapter, "shop/cart.py:Cart.total:Method", shop[0])
    hit = next(h for h in res.hits if (h.path, h.line) == ("shop/cart.py", 26))
    assert hit.cls == "calls-target" and hit.enclosing == "report.line"
    assert "shop/cart.py:report.line" in res.callers()
    assert "shop/cart.py:report" not in res.callers()


def test_unresolved_calls_keep_the_list_a_lower_bound(shop, adapter):
    from code_intel.skills.sites import find_sites, render

    res = find_sites(adapter, "shop/cart.py:Cart.total:Method", shop[0])
    text = render(res, include_tests=True)
    assert "lower bound" in text
    assert res.open_items(include_tests=True) >= 1
    # tests are counted but listed only on request
    assert "in tests: --tests lists them" in render(res)


def test_import_alias_is_followed_and_a_complete_answer_says_so(shop, adapter):
    from code_intel.skills.sites import find_sites, render

    res = find_sites(adapter, "shop/cart.py:checkout:Function", shop[0])
    assert "co" in res.names
    assert classes(res)[("shop/api.py", 7)] == "calls-target"  # co(Cart(), Order())
    assert res.callers() == ["shop/api.py:handle"]
    assert not res.graph_only  # the module-level import edge is covered by the import line
    assert "complete for these names" in render(res)


def test_decorator_use_is_a_caller(shop, adapter):
    from code_intel.skills.sites import find_sites

    res = find_sites(adapter, "shop/cart.py:registry:Function", shop[0])
    assert classes(res)[("shop/api.py", 5)] == "decorator"
    assert res.callers() == ["shop/api.py:handle"]


def test_cli_text_json_and_name_mode(shop):
    root, db = shop
    run = CliRunner().invoke(cli, ["sites", "Cart.total", "--db", str(db), "--repo", str(root)])
    assert run.exit_code == 0, run.output
    assert "CALLS THE TARGET" in run.output and "-> Order.total" in run.output
    data = json.loads(CliRunner().invoke(cli, ["sites", "checkout", "--db", str(db), "--repo", str(root), "--json"]).output)
    assert data["callers"] == ["shop/api.py:handle"] and data["counts"]["calls-target"] == 1
    named = CliRunner().invoke(cli, ["sites", "--name", "items", "--db", str(db), "--repo", str(root)])
    assert named.exit_code == 0 and "Name mode" in named.output and "shop/cart.py:6" in named.output


def test_text_search_without_git_walks_the_tree(tmp_path):
    from code_intel.skills.sites import text_hits

    (tmp_path / "a.py").write_text("def total():\n    return total\n")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "b.js").write_text("total()\n")
    (tmp_path / "bin.dat").write_bytes(b"\0total")
    hits = text_hits(tmp_path, ["total"])
    assert [(p, ln) for p, ln, *_ in hits] == [("a.py", 1), ("a.py", 2)]
