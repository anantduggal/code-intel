"""A class is not used because it says that it implements something; its methods are, once an object of it can exist."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from code_intel.tests.graph_fixture import build_python_graph
from pipeline.dead_code import detect_dead_code

SHAPES = {
    "shapes.py": "from typing import Protocol\n\n\nclass Shape(Protocol):\n    def area(self): ...\n\n\n"
    "class Square(Shape):\n    def area(self):\n        return 1\n\n\nclass Old(Shape):\n    def area(self):\n        return 2\n",
    "main.py": "from shapes import Shape, Square\n\n\ndef show(shape: Shape):\n    return shape.area()\n\n\n"
    'if __name__ == "__main__":\n    show(Square())\n',
}


def test_an_unused_class_that_implements_a_protocol_is_dead(tmp_path: Path) -> None:
    graph = build_python_graph(tmp_path, SHAPES)
    dead = {n.id for n in graph.iter_nodes() if (n.metadata or {}).get("dead_status") == "dead" and n.kind != NodeKind.FILE}
    assert dead == {"shapes.py:Old:Class", "shapes.py:Old.area:Method"}


@pytest.mark.parametrize("said", [True, False], ids=["the code says so", "it only fits, as in Go"])
@pytest.mark.parametrize(
    ("used", "dead"),
    [("Old", {"Newer"}), ("Newer", set()), (None, {"Old", "Old.area", "Newer"})],
    ids=["its class is used", "a subclass is used", "neither is used"],
)
def test_a_method_that_implements_another_lives_with_its_class(tmp_path: Path, used: str | None, dead: set[str], said: bool) -> None:
    graph = KnowledgeGraph()
    kinds = {"Shape": "Interface", "Shape.area": "Method", "Old": "Class", "Old.area": "Method", "Newer": "Class", "main": "Function"}
    for line, (name, kind) in enumerate(kinds.items(), 1):
        reason = {"dead_code_root": "alive_exported: used outside"} if name in ("Shape", "Shape.area", "main") else {}
        graph.add_node(Node(f"a.ts:{name}:{kind}", name, NodeKind(kind), "a.ts", start_line=line, metadata=reason))
    reads = {"name_reads": {"Old": [5]}}  # ``class Newer extends Old``
    graph.add_node(Node("a.ts:a.ts:File", "a.ts", NodeKind.FILE, "a.ts", metadata=reads))
    ids = {name: f"a.ts:{name}:{kind}" for name, kind in kinds.items()}
    for source, target, edge_type in (
        ("Shape", "Shape.area", EdgeType.DEFINES),
        ("Old", "Old.area", EdgeType.DEFINES),
        ("Old", "Shape", EdgeType.IMPLEMENTS),
        ("Old.area", "Shape.area", EdgeType.IMPLEMENTS),
        ("Newer", "Old", EdgeType.EXTENDS),
        *([("main", used, EdgeType.CALLS)] if used else []),
    ):
        fits = edge_type == EdgeType.IMPLEMENTS and not said
        graph.add_edge(
            Edge(ids[source], ids[target], edge_type, confidence=0.5 if fits else 1.0, metadata={"by_shape": True} if fits else {})
        )
    detect_dead_code(graph, tmp_path)
    found = {n.name for n in graph.iter_nodes() if (n.metadata or {}).get("dead_status") in ("dead", "suspected")}
    assert found == dead
