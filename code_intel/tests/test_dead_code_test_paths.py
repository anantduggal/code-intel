"""Code called only from test files is "only reachable through test files", whatever the language's test layout.

The rule used to know only Python's layout (``/tests/``, ``test_*.py``) and ``is_test``. TypeScript keeps tests beside
the code (``label.test.ts``, ``Button.spec.tsx``, ``__tests__/``), so a TS function called only by its tests looked
alive.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline.dead_code import detect_dead_code, is_test_path


def _fn(file_path: str, name: str, line: int = 1) -> Node:
    return Node(
        id=f"{file_path}:{name}:Function",
        name=name,
        kind=NodeKind.FUNCTION,
        file_path=file_path,
        start_line=line,
        end_line=line + 2,
    )


def _meta(graph: KnowledgeGraph, node_id: str) -> dict:
    node = graph.get_node(node_id)
    assert node is not None, node_id
    return node.metadata or {}


@pytest.mark.parametrize(
    "path",
    [
        "src/label.test.ts",
        "src/Button.spec.tsx",
        "src/__tests__/label.ts",
        "web/test/label.js",
        "tests/test_orders.py",
        "shop/orders_test.py",
        "pkg/orders_test.go",
    ],
)
def test_test_paths(path: str) -> None:
    assert is_test_path(path)


@pytest.mark.parametrize("path", ["src/label.ts", "src/contest.ts", "src/testing_utils.ts", "shop/latest.py"])
def test_not_test_paths(path: str) -> None:
    assert not is_test_path(path)


def test_a_ts_function_called_only_from_its_spec_is_test_only(tmp_path: Path) -> None:
    graph = KnowledgeGraph()
    helper, used = _fn("src/label.ts", "formatLabel"), _fn("src/label.ts", "renderLabel", 10)
    spec, page = _fn("src/label.test.ts", "checksLabel"), _fn("src/page.ts", "renderPage")
    for node in (helper, used, spec, page):
        graph.add_node(node)
    graph.add_edge(Edge(source_id=spec.id, target_id=helper.id, type=EdgeType.CALLS))
    graph.add_edge(Edge(source_id=page.id, target_id=used.id, type=EdgeType.CALLS))
    detect_dead_code(graph, tmp_path)
    meta, used_meta = _meta(graph, helper.id), _meta(graph, used.id)
    assert meta["dead_status"] == "suspected"
    assert meta["dead_reason"] == "only reachable through test files"
    assert used_meta["dead_status"] != "suspected"
