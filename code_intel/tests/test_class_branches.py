"""A class body can hold ``if``, ``try``, ``with`` and the like, as a module can. What stands in one of their branches is of the
class all the same: a method, a property, a nested class, an attribute with its type."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.tests.graph_fixture import build_python_graph

BRANCHES = {
    "if": "if sys.version_info > (3, 12):\n    {0}",
    "elif": "if sys.platform == 'x':\n    pass\nelif sys.platform:\n    {0}",
    "else": "if sys.platform == 'x':\n    pass\nelse:\n    {0}",
    "try": "try:\n    {0}\nexcept ImportError:\n    pass",
    "except": "try:\n    import fast\nexcept ImportError:\n    {0}",
    "finally": "try:\n    pass\nfinally:\n    {0}",
    "with": "with open('x') as f:\n    {0}",
    "for": "for n in (1,):\n    {0}",
    "while": "while not sys:\n    {0}",
    "match": "match sys.platform:\n    case 'x':\n        pass\n    case _:\n        {0}",
    "two deep": "if sys:\n    try:\n        {0}\n    except ImportError:\n        pass",
}


def _shop(tmp_path: Path, branch: str, held: str, rest: str = ""):
    body = "\n".join(f"    {line}" for line in branch.replace("{0}", held).split("\n"))
    files = {
        "shop.py": f"import sys\n\n\nclass Till: ...\n\n\ndef count(): ...\n\n\nclass Shop:\n{body}\n\n    def plain(self): ...\n\n\n{rest}\n"
    }
    return build_python_graph(tmp_path, files, dead_code=False)


def _calls(graph, caller: str) -> set[str]:
    return {e.target_id.split(":")[1] for e in graph.get_edges(EdgeType.CALLS, source_id=f"shop.py:{caller}")}


@pytest.mark.parametrize("branch", BRANCHES.values(), ids=BRANCHES)
def test_a_method_in_a_branch(tmp_path, branch):
    graph = _shop(tmp_path, branch, "def pay(self): count()", "def use(s: Shop): s.pay()")
    assert graph.get_node("shop.py:Shop.pay:Method") is not None
    assert _calls(graph, "use:Function") == {"Shop.pay"}
    assert _calls(graph, "Shop.pay:Method") == {"count"}
    assert _calls(graph, "Shop:Class") == set()  # not the class's any more
    defines = {e.target_id for e in graph.get_edges(EdgeType.DEFINES, source_id="shop.py:Shop:Class")}
    assert defines == {"shop.py:Shop.pay:Method", "shop.py:Shop.plain:Method"}


def test_the_same_method_in_two_branches_is_one(tmp_path):
    both = "if sys.platform:\n    def pay(self): return 1\nelse:\n    def pay(self): return count()"
    graph = _shop(tmp_path, both, "")
    assert [n.id for n in graph.iter_nodes() if n.name == "pay"] == ["shop.py:Shop.pay:Method"]
    assert _calls(graph, "Shop.pay:Method") == {"count"}


def test_a_nested_class_in_a_branch(tmp_path):
    graph = _shop(tmp_path, BRANCHES["else"], "class Row:\n        def go(self): ...", "def use(): Shop.Row().go()")
    assert [n.kind for n in graph.iter_nodes() if n.id.startswith("shop.py:Shop.Row")] == [NodeKind.CLASS, NodeKind.METHOD]
    assert "Shop.Row.go" in _calls(graph, "use:Function")


def test_a_property_in_a_branch_is_one_with_its_setter(tmp_path):
    held = "@property\n    def size(self): return 1\n    @size.setter\n    def size(self, value): count()"
    graph = _shop(tmp_path, BRANCHES["if"], held, "def use(s: Shop): return s.size")
    assert [n.start_line for n in graph.iter_nodes() if n.name == "size"] == [13]
    assert _calls(graph, "use:Function") == {"Shop.size"} and _calls(graph, "Shop.size:Method") == {"count"}


@pytest.mark.parametrize(
    "rest", ["class Till:\n    def ring(self): ...\n\n\ndef use(s: Shop): s.till.ring()", "class Till:\n    def ring(self): ...\n\n\nclass Big(Shop):\n    def use(self): self.till.ring()"],
    ids=["from outside", "by a subclass"],
)  # fmt: skip
def test_an_attribute_that_a_branch_declares_has_its_type(tmp_path, rest):
    graph = _shop(tmp_path, BRANCHES["if"], "till: Till", rest)
    user = "Big.use:Method" if "class Big" in rest else "use:Function"
    assert _calls(graph, user) == {"Till.ring"}


def test_a_field_in_a_branch_is_a_field(tmp_path):
    code = (
        "from dataclasses import dataclass\nimport sys\n\n\n@dataclass\nclass Row:\n    a: int\n    if sys.platform:\n        b: str = ''\n"
    )
    graph = build_python_graph(tmp_path, {"row.py": code}, dead_code=False)
    row = graph.get_node("row.py:Row:Class")
    assert row is not None and (row.metadata or {})["fields"] == {"a": "int", "b": "str"}


#: Rare, and Python allows it: a lambda without parentheses beside a block, as what is asked, gone through or looked at there.
LAMBDAS = {
    "if": "if lambda: 1:\n    {0}",
    "if behind another statement": "count()\nif lambda: 1:\n    {0}",
    "elif": "if 0:\n    pass\nelif lambda: 1:\n    {0}",
    "while": "while lambda: 1:\n    {0}",
    "for": "for n in lambda: 1:\n    {0}",
    "except": "try:\n    pass\nexcept lambda: 1:\n    {0}",
    "match": "match lambda: 1:\n    case _:\n        {0}",
}


@pytest.mark.parametrize("branch", LAMBDAS.values(), ids=LAMBDAS)
def test_a_lambda_beside_a_block_of_a_module_does_not_end_the_build(tmp_path, branch):
    code = f"def count(): ...\n\n\n{branch.replace('{0}', 'def pay(): count()')}\n"
    compile(code, "shop.py", "exec")
    assert _calls(build_python_graph(tmp_path, {"shop.py": code}, dead_code=False), "pay:Function") == {"count"}


@pytest.mark.parametrize("branch", [*LAMBDAS.values(), "with lambda: 1:\n    {0}"], ids=[*LAMBDAS, "with"])
def test_a_lambda_beside_a_block_of_a_class(tmp_path, branch):
    """These never ended it."""
    assert _calls(_shop(tmp_path, branch, "def pay(self): count()"), "Shop.pay:Method") == {"count"}
