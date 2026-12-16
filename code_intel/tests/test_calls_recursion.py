"""A recursive call binds to the caller itself and must never fall through to fuzzy matching."""

from __future__ import annotations

from pathlib import Path

from code_intel.tests.graph_fixture import build_python_graph, call_edge, call_pairs

TREE = "shop/tree.py"
FILES = "shop/files.py"


def test_recursive_call_does_not_link_a_same_named_function_elsewhere(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            TREE: "def walk(node):\n    for child in node.children:\n        walk(child)\n",
            FILES: "def walk(path):\n    return path\n",
        },
        dead_code=False,
    )
    targets = {t for _, t in call_pairs(graph)}
    assert f"{FILES}:walk:Function" not in targets


def test_recursion_creates_no_self_edge(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {TREE: "def walk(node):\n    walk(node.left)\n"},
        dead_code=False,
    )
    assert call_edge(graph, f"{TREE}:walk:Function", f"{TREE}:walk:Function") is None


def test_ordinary_same_file_call_still_resolves(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            TREE: "def walk(node):\n    visit(node)\n    walk(node.left)\n\ndef visit(node):\n    return node\n",
            FILES: "def visit(path):\n    return path\n",
        },
        dead_code=False,
    )
    edge = call_edge(graph, f"{TREE}:walk:Function", f"{TREE}:visit:Function")
    assert edge is not None
    assert edge.confidence == 1.0
    assert edge.metadata["resolution_tier"] == "same_file"
    assert call_edge(graph, f"{TREE}:walk:Function", f"{FILES}:visit:Function") is None
