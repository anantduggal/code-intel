"""The type analyzer reads annotations with the Python grammar, so it must look at Python files only."""

from __future__ import annotations

from pathlib import Path

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline.symbol_table import SymbolTable
from pipeline.type_analyzer import analyze_types

# Valid Python and an annotated function; saved under a Python name and under a name another plug-in owns.
SOURCE = "class Order:\n    pass\n\n\ndef place(order: Order) -> Order:\n    return order\n"


def _graph(path: str) -> KnowledgeGraph:
    g = KnowledgeGraph()
    name = path.rsplit("/", 1)[-1]
    g.add_node(Node(id=f"{path}:{name}:File", name=name, kind=NodeKind.FILE, file_path=path))
    g.add_node(Node(id=f"{path}:Order:Class", name="Order", kind=NodeKind.CLASS, file_path=path, start_line=1, end_line=2))
    g.add_node(Node(id=f"{path}:place:Function", name="place", kind=NodeKind.FUNCTION, file_path=path,
                    start_line=5, end_line=6))
    for target in ("Order:Class", "place:Function"):
        g.add_edge(Edge(source_id=f"{path}:{name}:File", target_id=f"{path}:{target}", type=EdgeType.DEFINES))
    return g


def _uses_type(tmp_path: Path, path: str) -> int:
    (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / path).write_text(SOURCE)
    g = analyze_types(_graph(path), SymbolTable(), tmp_path)
    return sum(1 for e in g.iter_edges() if e.type == EdgeType.USES_TYPE)


def test_python_file_gets_uses_type_edges(tmp_path: Path) -> None:
    assert _uses_type(tmp_path, "orders/place.py") == 2  # param + return


def test_other_languages_files_are_not_read_as_python(tmp_path: Path) -> None:
    # before: a .java/.go/.ts file was parsed with the Python grammar (slow error recovery on real code, and
    # USES_TYPE edges from any file that happened to parse)
    for path in ("orders/Place.java", "orders/place.go", "orders/place.ts"):
        assert _uses_type(tmp_path, path) == 0, path
