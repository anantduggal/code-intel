"""Answer-first replies: impact lists production code first and says how complete it is; counts are totals."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from code_intel.advanced.tests_for import tests_for as select_for  # not collected as a test
from code_intel.constants import EdgeType, NodeKind
from code_intel.db import GraphStore
from code_intel.graph import KnowledgeGraph
from code_intel.mcp import room
from code_intel.mcp.serving import ServingGraph
from code_intel.mcp.tools.callers import format_callers
from code_intel.mcp.tools.context import format_context
from code_intel.mcp.tools.impact_answer import format_impact_answer
from code_intel.models import Edge, Node
from code_intel.tests.graph_fixture import build_python_graph


def _node(path: str, name: str, line: int, kind: NodeKind = NodeKind.FUNCTION, **kw) -> Node:
    return Node(
        id=f"{path}:{name}:{kind.value}", name=name.split(".")[-1], kind=kind, file_path=path, start_line=line, end_line=line + 3, **kw
    )


@pytest.fixture()
def adapter(tmp_path: Path):
    """price <- cart_total <- checkout <- place_order <- api_order (a chain), plus a test and 12 callers of log."""
    g = KnowledgeGraph()
    chain = [
        _node("shop/pricing.py", "price", 5),
        _node("shop/cart.py", "Cart.cart_total", 20, kind=NodeKind.METHOD),
        _node("shop/checkout.py", "checkout", 8),
        _node("shop/orders.py", "place_order", 14),
        _node("shop/api.py", "api_order", 30),
    ]
    test = _node("tests/test_pricing.py", "test_price", 3, is_test=True)
    log = _node("shop/log.py", "log", 1)
    lonely = _node("shop/flags.py", "is_dark_mode", 2)
    loggers = [_node(f"shop/m{i}.py", f"step_{i}", 10 + i) for i in range(12)]
    for n in [*chain, test, log, lonely, *loggers]:
        g.add_node(n)
    for caller, callee in zip(chain[1:], chain):
        g.add_edge(Edge(source_id=caller.id, target_id=callee.id, type=EdgeType.CALLS, confidence=0.95))
    g.add_edge(Edge(source_id=test.id, target_id=chain[0].id, type=EdgeType.CALLS, confidence=0.95))
    for n in loggers:
        g.add_edge(Edge(source_id=n.id, target_id=log.id, type=EdgeType.CALLS, confidence=0.95))
    a = GraphStore(tmp_path / "graph.db")
    a.init_db()
    a.bulk_load(g)
    return a


PRICE = "shop/pricing.py:price:Function"


def test_impact_lists_production_code_first_and_tests_as_files(adapter):
    out = format_impact_answer(PRICE, adapter, max_depth=5)
    assert out.startswith("## Changing `price` [shop/pricing.py:5] affects 4 symbols in 4 files, and 1 test in 1 file")
    assert out.index("Cart.cart_total") < out.index("checkout") < out.index("place_order")
    assert "`Cart.cart_total`:20 -- will break (direct caller)" in out
    assert "Tests to run (1 file): tests/test_pricing.py" in out
    assert "test_price" not in out.split("Tests to run")[0]


def test_a_list_that_fits_is_whole_and_of_a_longer_one_the_rest_stands_by_file_and_line(tmp_path, monkeypatch):
    graph = KnowledgeGraph()
    price = _node("shop/pricing.py", "price", 5)
    users = [_node("shop/a_many.py" if i < 150 else f"shop/m{i:03d}.py", f"step_{i}", i + 1) for i in range(250)]
    tests = [_node(f"tests/test_{i:03d}.py", f"test_price_{i}", i + 1, is_test=True) for i in range(30)]
    for node in [price, *users, *tests]:
        graph.add_node(node)
    for node in [*users, *tests]:
        graph.add_edge(Edge(node.id, price.id, EdgeType.CALLS, 1.0))
    adapter = GraphStore(tmp_path / "graph.db")
    adapter.init_db()
    adapter.bulk_load(graph)
    whole = format_impact_answer(PRICE, adapter, include=["all"])
    assert format_impact_answer(PRICE, adapter) == whole == format_impact_answer(PRICE, adapter, 3).replace("has up to 3 steps", "has to the end")
    monkeypatch.setattr(room, "ROOM", 3_000)
    short = format_impact_answer(PRICE, adapter)  # one user more than there is room for takes none away: the rest stands by file and line
    named = short.count("will break (direct caller)")
    assert named > 40 and f"\n{len(users) - named} more, by file and line: shop/a_many.py: " in short
    assert all(f"{n.file_path}: {n.start_line}" in short for n in [users[-1], *tests]) and f", {users[149].start_line}; shop/m150.py: 151; " in short
    assert format_impact_answer(PRICE, adapter, include=["all"]) == whole


def test_more_symbols_than_an_answer_names_the_way_of_are_counted_all_the_same(tmp_path):
    graph = KnowledgeGraph()
    price = _node("shop/pricing.py", "price", 5)
    users = [_node("shop/many.py", f"step_{i}", i + 1) for i in range(620)]
    far = _node("shop/far.py", "far", 1)
    for node in [price, *users, far]:
        graph.add_node(node)
    for node, on in [*((user, price) for user in users), (far, users[7])]:
        graph.add_edge(Edge(node.id, on.id, EdgeType.CALLS, 1.0))
    adapter = GraphStore(tmp_path / "graph.db")
    adapter.init_db()
    adapter.bulk_load(graph)
    for served in (adapter, ServingGraph(adapter)):
        said = format_impact_answer(PRICE, served, 2)
        assert "affects 621 symbols in 2 files" in said and "- `step_7`:8 -- will break (direct caller)" in said


TESTS = {
    "python": ("tests/test_orders.py", "test_total", [], "tests/helpers.py", "make_order"),
    "go": ("shop/orders_test.go", "TestTotal", [], "shop/helpers_test.go", "makeOrder"),
    "rust": ("shop/tests/orders.rs", "adds_up", ["#[tokio::test]"], "shop/tests/common.rs", "make_order"),
}


@pytest.mark.parametrize(("path", "case", "attributes", "helpers", "helper"), TESTS.values(), ids=TESTS)
def test_only_a_test_is_counted_as_one(tmp_path, path, case, attributes, helpers, helper):
    """A test calls ``price``, a helper does, and the test's file imports it: one test, in two files to run."""
    graph = KnowledgeGraph()
    price = _node("shop/pricing.py", "price", 5)
    test = _node(path, case, 7, is_test=True, decorators=attributes or None)
    maker = _node(helpers, helper, 3, is_test=True)
    file = Node(id=f"{path}:{Path(path).name}:File", name=Path(path).name, kind=NodeKind.FILE, file_path=path, is_test=True)
    for node in (price, test, maker, file):
        graph.add_node(node)
    graph.add_edge(Edge(test.id, price.id, EdgeType.CALLS, 1.0))
    graph.add_edge(Edge(maker.id, price.id, EdgeType.CALLS, 1.0))
    graph.add_edge(Edge(file.id, price.id, EdgeType.IMPORTS, 1.0))
    adapter = GraphStore(tmp_path / "graph.db")
    adapter.init_db()
    adapter.bulk_load(graph)
    for served in (adapter, ServingGraph(adapter)):
        whole = format_impact_answer(PRICE, served)
        assert "affects 0 symbols in 0 files, and 1 test in 1 file\n" in whole and "Tests to run (2 files)" in whole
        assert f"{path}\n- `{case}`:7 -- will break (direct caller)\n" in whole + "\n"
        assert f"{helpers}\n- `{helper}`:3 -- will break (direct caller, no test itself)" in whole
        assert Path(path).name + "`" not in whole


FIXTURES = {
    "its own name": ("import pytest\n", "@pytest.fixture"),
    "with arguments": ("import pytest\n", "@pytest.fixture(scope='module')"),
    "imported": ("from pytest import fixture\n", "@fixture"),
    "imported under another name": ("from pytest import fixture as given\n", "@given()"),
    "pytest's older name": ("import pytest\n", "@pytest.yield_fixture"),
}


@pytest.mark.parametrize(("head", "decorator"), FIXTURES.values(), ids=FIXTURES)
def test_a_fixture_named_like_a_test_is_none(tmp_path, head, decorator):
    """pytest never collects a fixture; a test that only uses one, or that has another decorator, stays a test."""
    files = {
        "basket.py": "def tax():\n    return 2\n",
        "tests/test_basket.py": (
            f"import pytest\n{head}from basket import tax\n\n\n{decorator}\ndef test_rate():\n    return tax()\n\n\n"
            "def test_total(test_rate):\n    assert test_rate == tax()\n\n\n"
            "@pytest.mark.usefixtures('test_rate')\ndef test_marked():\n    assert tax()\n"
        ),
    }
    adapter = GraphStore(tmp_path / "graph.db")
    adapter.init_db()
    adapter.bulk_load(build_python_graph(tmp_path / "repo", files))
    for served in (adapter, ServingGraph(adapter)):
        out = format_impact_answer("basket.py:tax:Function", served, include=["all"])
        assert "2 tests in 1 file" in out
        assert [line for line in out.splitlines() if "no test itself" in line and "test_rate" in line]
    chosen = {h.node.name: h.reason for h in select_for(adapter, "tax", roots={"": tmp_path / "repo"}).hits}
    assert set(chosen) == {"test_total", "test_marked"}


def test_pytest_and_the_answer_agree_on_what_a_test_is(tmp_path):
    """Only pytest's own ``fixture`` takes a function out of the tests: a decorator of the project may have that name too."""
    decorated = {
        "own": "@pytest.fixture",
        "renamed": "@given()",
        "of_a_project": "@local.fixture",
        "of_a_project_renamed": "@mark",
        "of_a_project_old_name": "@yield_fixture",
        "marked": "@pytest.mark.usefixtures('tmp_path')",
        "own_name_of_a_helpers_import": "@same",
        "own_name_of_an_import_for_types": "@typed",
    }
    files = {
        "basket.py": "def tax():\n    return 2\n",
        "local.py": "def fixture(test):\n    return test\n\n\nyield_fixture = fixture\n",
        "tests/test_basket.py": "import local\nimport pytest\nfrom basket import tax\nfrom local import fixture as mark, yield_fixture\n"
        "from pytest import fixture as given\nfrom typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from pytest import fixture as typed\n"
        "else:\n\n    def typed(test):\n        return test\n\n\ndef same(test):\n    return test\n\n\n"
        "def helper():\n    from pytest import fixture as same\n\n    return same\n"
        + "".join(f"\n\n{decorator}\ndef test_{name}():\n    tax()\n" for name, decorator in decorated.items()),
    }
    adapter = GraphStore(tmp_path / "graph.db")
    adapter.init_db()
    adapter.bulk_load(build_python_graph(tmp_path / "repo", files))
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", "-c", os.devnull, "--rootdir", ".", "tests"],
        cwd=tmp_path / "repo",
        env=os.environ | {"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTEST_ADDOPTS": "", "PYTHONPATH": ""},
        capture_output=True,
        text=True,
        timeout=60,
    )
    collected = {line.rpartition("::")[2] for line in run.stdout.splitlines() if "::" in line}
    assert collected == {f"test_{name}" for name in decorated} - {"test_own", "test_renamed"}, run.stdout + run.stderr
    assert {h.node.name for h in select_for(adapter, "tax", roots={"": tmp_path / "repo"}).hits} == collected
    assert f"{len(collected)} tests in 1 file" in format_impact_answer("basket.py:tax:Function", adapter, include=["all"])


USED = {
    "pytest's": ("import pytest\n", "@pytest.fixture"),
    "pytest's older name": ("import pytest\n", "@pytest.yield_fixture"),
    "a plug-in's": ("from pytest_trio import trio_fixture\n", "@trio_fixture"),
    "kept in the module": ("import pytest\n\nmodule_fixture = pytest.fixture(scope='module')\n", "@module_fixture"),
    "imported under another name": ("from pytest import fixture as given\n", "@given"),
}


@pytest.mark.parametrize(("head", "decorator"), USED.values(), ids=USED)
def test_a_test_is_found_through_the_fixture_it_uses(tmp_path, head, decorator):
    files = {
        "basket.py": "def tax():\n    return 2\n",
        "tests/conftest.py": f"{head}\nfrom basket import tax\n\n\n{decorator}\ndef rate():\n    return tax()\n",
        "tests/test_basket.py": "def test_total(rate):\n    assert rate == 2\n",
    }
    adapter = GraphStore(tmp_path / "graph.db")
    adapter.init_db()
    adapter.bulk_load(build_python_graph(tmp_path / "repo", files))
    assert {h.node.name: h.reason for h in select_for(adapter, "tax", roots={"": tmp_path / "repo"}).hits} == {"test_total": "fixture"}


def test_only_a_call_is_named_a_caller(tmp_path):
    graph = KnowledgeGraph()
    price, pay, table = _node("shop/pricing.py", "price", 5), _node("shop/pay.py", "pay", 2), _node("shop/table.py", "table", 3)
    for node in (price, pay, table):
        graph.add_node(node)
    graph.add_edge(Edge(pay.id, price.id, EdgeType.CALLS, 1.0))
    graph.add_edge(Edge(table.id, price.id, EdgeType.REFERENCES, 1.0))
    adapter = GraphStore(tmp_path / "graph.db")
    adapter.init_db()
    adapter.bulk_load(graph)
    out = format_impact_answer(PRICE, adapter)
    assert "- `pay`:2 -- will break (direct caller)" in out
    assert "- `table`:3 -- will break (uses it directly)" in out


def test_no_callers_is_reported_as_unknown_risk(adapter):
    out = format_impact_answer("shop/flags.py:is_dark_mode:Function", adapter)
    assert "no callers found" in out
    assert "Risk unknown, not zero" in out


def test_a_depth_cut_leaves_farther_users_out_and_says_so(adapter):
    assert "Users farther away than 2 steps are left out, as asked." in format_impact_answer(PRICE, adapter, max_depth=2)
    assert "farther away" not in format_impact_answer(PRICE, adapter, max_depth=5)


def test_context_counts_are_totals_not_list_lengths(adapter):
    out = format_context("shop/log.py:log:Function", adapter, "", include=["callers"])
    assert "## Callers (12, showing 10)" in out
    assert "+2 more" in out
    assert "Callers: 12" in format_context("shop/log.py:log:Function", adapter, "")


def test_rows_use_names_the_tools_accept_back(adapter):
    out = format_callers(PRICE, adapter)
    assert "Cart.cart_total [shop/cart.py:20] (Method)" in out
    assert "-- id" not in out
