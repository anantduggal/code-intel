"""eval/dead_code_by_language.py: dead-code statuses per language, and the symbols no call reaches (``no_caller``),
which show a change to the call graph even for a language that dead code skips."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from eval.dead_code_by_language import counts
from pipeline.symbol_table import SymbolTable

pytestmark = pytest.mark.measuring

JAVA = "src/main/java/shop/Cart.java"


def _method(name: str, *, test: bool = False, status: str | None = None) -> Node:
    meta = {"language": "java", **({"dead_status": status} if status else {})}
    return Node(id=f"{JAVA}:Cart.{name}:Method", name=name, kind=NodeKind.METHOD, file_path=JAVA, is_test=test, metadata=meta)


def test_no_caller_counts_unreached_symbols_outside_tests(tmp_path: Path) -> None:
    g = KnowledgeGraph()
    for n in (_method("total"), _method("add"), _method("unused"), _method("checkTotal", test=True)):
        g.add_node(n)
    g.add_edge(Edge(f"{JAVA}:Cart.total:Method", f"{JAVA}:Cart.add:Method", EdgeType.CALLS))
    KnowledgeGraph.serialize(g, SymbolTable(), tmp_path / "graph.pickle")
    # total and unused have no caller; the test method has none either, but tests are not dead code's business
    assert counts(str(tmp_path)) == {"java": {"no_caller": 2, "skipped": 4, "total": 4}}


def test_no_caller_is_independent_of_dead_status(tmp_path: Path) -> None:
    g = KnowledgeGraph()
    g.add_node(_method("main", status="alive_entry"))
    KnowledgeGraph.serialize(g, SymbolTable(), tmp_path / "graph.pickle")
    assert counts(str(tmp_path), "java")["java"] == {"alive_entry": 1, "no_caller": 1, "total": 1}
