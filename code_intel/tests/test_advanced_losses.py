"""``changes`` and ``tests_for`` put a removed line in the symbol that lost it, not in the one before the gap."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

import code_intel.advanced.changes as changes_module
from code_intel.advanced.changes import changes
from code_intel.advanced.tests_for import tests_for as select_for  # not collected as a test
from code_intel.constants import NodeKind
from code_intel.db import GraphStore
from code_intel.models import Node
from code_intel.tests.conftest import GitRepo
from code_intel.tests.graph_fixture import build_python_graph
from eval.changes import check, mutant

RATES = 'RATES = {\n    "a": 1,\n    "b": 2,\n}\nLIMIT = 1\n'
FUNCTIONS = "\n\ndef first():\n    one = 1\n    return one\n\n\ndef second():\n    two = 2\n    return two\n"
CART = "\n\nclass Cart:\n    def add(self):\n        return 1\n\n    def total(self):\n        return 2\n"
SECOND = "\n\ndef second():\n    two = 2\n    return two\n"
TOTAL = "\n    def total(self):\n        return 2\n"

# file -> before, after, what changes counts (symbol, added, removed), what tests_for selects for
CASES = {
    "last_function_gone.py": (FUNCTIONS, FUNCTIONS.replace(SECOND, ""), [], ["last_function_gone.py"]),
    "last_method_gone.py": (CART, CART.replace(TOTAL, ""), [("Cart", 0, 3)], ["Cart"]),
    "last_line_gone.py": (FUNCTIONS, FUNCTIONS.replace("    return two\n", ""), [("second", 0, 1)], ["second"]),
    "one_gone_one_grew.py": (
        FUNCTIONS,
        FUNCTIONS.replace("    return one\n" + SECOND, "    return one + 1\n"),
        [("first", 1, 1)],
        ["first"],
    ),
    "method_renamed.py": (CART, CART.replace("def total(", "def sum("), [("Cart.sum", 1, 1)], ["sum"]),
    "function_renamed.py": (FUNCTIONS, FUNCTIONS.replace("def second(", "def last("), [("last", 1, 1)], ["last"]),
    "entry_gone.py": (RATES, RATES.replace('    "b": 2,\n', ""), [("RATES", 0, 1)], ["RATES"]),
    "another_value.py": (RATES, RATES.replace("LIMIT = 1", "LIMIT = 2"), [("LIMIT", 1, 1)], ["LIMIT"]),
    "moved.py": (CART, CART.replace(TOTAL, ""), [("Cart", 0, 3)], ["Cart"]),  # it was old/moved.py
}


def _constants(path: str, text: str) -> list[Node]:
    """The full build finds constants; the fixture's stages do not."""
    lines = text.splitlines()
    spans = {"RATES": (1, lines.index("}") + 1), "LIMIT": (len(lines), len(lines))} if text.startswith("RATES") else {}
    return [
        Node(id=f"{path}:{n}:Constant", name=n, kind=NodeKind.CONSTANT, file_path=path, start_line=a, end_line=b)
        for n, (a, b) in spans.items()
    ]


@pytest.fixture(scope="module")
def edited(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """A repository whose last commit makes every edit, each in a file of its own, and its graph."""
    folder = tmp_path_factory.mktemp("losses")
    repo = GitRepo(folder / "repo")
    for path, (before, *_) in CASES.items():
        repo.write(f"old/{path}" if path == "moved.py" else path, before)
    repo.commit("before")
    repo.move("old/moved.py", "moved.py")
    files = {path: after for path, (_, after, *_) in CASES.items()}
    for path, after in files.items():
        repo.write(path, after)
    repo.commit("after")
    graph = build_python_graph(repo.path, files)
    for path, after in files.items():
        for node in _constants(path, after):
            graph.add_node(node)
    adapter = GraphStore(folder / "graph.db")
    adapter.init_db()
    adapter.bulk_load(graph)
    adapter.close()
    return folder / "graph.db", repo.path


@pytest.fixture
def adapter(edited) -> Iterator[GraphStore]:
    adapter = GraphStore(edited[0])
    adapter.init_db(read_only=True)
    yield adapter
    adapter.close()


def test_a_removed_line_counts_where_it_was(edited, adapter):
    counted = {path: [] for path in CASES}
    for c in changes(adapter, "", "HEAD~1", repo=edited[1]).changed:
        counted[c.node.file_path].append((c.node.qualified, c.added, c.removed))
    assert counted == {path: counts for path, (_, _, counts, _) in CASES.items()}


def test_tests_are_selected_for_the_symbol_that_lost_a_line(edited, adapter):
    selected = {path: [] for path in CASES}
    for t in select_for(adapter, diff="HEAD~1..HEAD", repo=edited[1]).targets:
        selected[t.file_path].append(t.name)
    assert selected == {path: targets for path, (_, _, _, targets) in CASES.items()}


def test_the_checker_counts_by_the_same_rule_and_finds_the_mutant(edited, monkeypatch):
    db, repo = edited
    some = ["check.py", str(db), str(repo), "HEAD~1", "5"]  # the whole repository and a few of its files
    assert check.main(some) == 0
    monkeypatch.setattr(changes_module, "_count", mutant._outermost)
    assert check.main(some) == 1
