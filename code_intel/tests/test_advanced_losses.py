"""``changes`` and ``tests_for`` put a removed line in the symbol that lost it, not in the one before the gap."""

from __future__ import annotations

import pytest

import code_intel.advanced.changes as changes_module
from code_intel.advanced.changes import changes
from code_intel.advanced.tests_for import tests_for as select_for  # not collected as a test
from code_intel.constants import NodeKind
from code_intel.db import KuzuAdapter
from code_intel.models import Node
from code_intel.tests.graph_fixture import build_python_graph
from eval.changes import check, mutant

RATES = 'RATES = {\n    "a": 1,\n    "b": 2,\n}\nLIMIT = 1\n'
FUNCTIONS = "\n\ndef first():\n    one = 1\n    return one\n\n\ndef second():\n    two = 2\n    return two\n"
CART = "\n\nclass Cart:\n    def add(self):\n        return 1\n\n    def total(self):\n        return 2\n"
SECOND = "\n\ndef second():\n    two = 2\n    return two\n"
TOTAL = "\n    def total(self):\n        return 2\n"

# before, after -> what changes counts (symbol, added, removed), what tests_for selects for
CASES = {
    "a function after another is gone": (FUNCTIONS, FUNCTIONS.replace(SECOND, ""), [], ["shop.py"]),
    "a method after another is gone": (CART, CART.replace(TOTAL, ""), [("Cart", 0, 3)], ["Cart"]),
    "a function lost its last line": (FUNCTIONS, FUNCTIONS.replace("    return two\n", ""), [("second", 0, 1)], ["second"]),
    "a function is gone and the one before it grew": (
        FUNCTIONS,
        FUNCTIONS.replace("    return one\n" + SECOND, "    return one + 1\n"),
        [("first", 1, 1)],
        ["first"],
    ),
    "a method has another name": (CART, CART.replace("def total(", "def sum("), [("Cart.sum", 1, 1)], ["sum"]),
    "a function has another name": (FUNCTIONS, FUNCTIONS.replace("def second(", "def last("), [("last", 1, 1)], ["last"]),
    "a constant lost an entry": (RATES, RATES.replace('    "b": 2,\n', ""), [("RATES", 0, 1)], ["RATES"]),
    "a constant has another value": (RATES, RATES.replace("LIMIT = 1", "LIMIT = 2"), [("LIMIT", 1, 1)], ["LIMIT"]),
}


def _constants(text: str) -> list[Node]:
    """The full build finds constants; the fixture's stages do not."""
    lines = text.splitlines()
    spans = {"RATES": (1, lines.index("}") + 1), "LIMIT": (len(lines), len(lines))} if text.startswith("RATES") else {}
    return [Node(id=f"shop.py:{n}:Constant", name=n, kind=NodeKind.CONSTANT, file_path="shop.py", start_line=a, end_line=b)
            for n, (a, b) in spans.items()]  # fmt: skip


@pytest.fixture
def edited(git_repo, tmp_path):
    def edit(before: str, after: str, was: str = "shop.py") -> tuple[KuzuAdapter, object]:
        repo = git_repo("repo")
        repo.write(was, before)
        repo.commit("before")
        if was != "shop.py":
            repo.move(was, "shop.py")
        repo.write("shop.py", after)
        repo.commit("after")
        graph = build_python_graph(repo.path, {"shop.py": after})
        for node in _constants(after):
            graph.add_node(node)
        adapter = KuzuAdapter(tmp_path / "graph.db")
        adapter.init_db()
        adapter.bulk_load(graph)
        return adapter, repo.path

    return edit


@pytest.mark.parametrize(("before", "after", "counted", "selected"), CASES.values(), ids=CASES)
def test_a_removed_line_counts_where_it_was(edited, before, after, counted, selected):
    adapter, repo = edited(before, after)
    assert [(c.node.qualified, c.added, c.removed) for c in changes(adapter, "", "HEAD~1", repo=repo).changed] == counted


@pytest.mark.parametrize(("before", "after", "counted", "selected"), CASES.values(), ids=CASES)
def test_tests_are_selected_for_the_symbol_that_lost_a_line(edited, before, after, counted, selected):
    adapter, repo = edited(before, after)
    assert [t.name for t in select_for(adapter, diff="HEAD~1..HEAD", repo=repo).targets] == selected


def test_a_method_lost_in_a_moved_file_counts_in_its_class(edited):
    adapter, repo = edited(CART, CART.replace(TOTAL, ""), was="old/cart.py")
    assert [(c.node.qualified, c.added, c.removed) for c in changes(adapter, "", "HEAD~1", repo=repo).changed] == [("Cart", 0, 3)]
    assert [t.name for t in select_for(adapter, diff="HEAD~1..HEAD", repo=repo).targets] == ["Cart"]


@pytest.mark.parametrize(("before", "after"), [case[:2] for case in CASES.values()], ids=CASES)
def test_the_checker_counts_a_removed_line_by_the_same_rule(edited, tmp_path, before, after):
    adapter, repo = edited(before, after)
    del adapter  # closes the graph, so the checker can open it
    assert check.main(["check.py", str(tmp_path / "graph.db"), str(repo), "HEAD~1"]) == 0


def test_the_checker_finds_the_mutant(edited, tmp_path, monkeypatch):
    adapter, repo = edited(CART, CART.replace("return 2", "return 3"))
    del adapter
    monkeypatch.setattr(changes_module, "_count", mutant._outermost)
    assert check.main(["check.py", str(tmp_path / "graph.db"), str(repo), "HEAD~1"]) == 1
