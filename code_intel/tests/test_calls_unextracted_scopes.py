"""Calls inside a class the parser does not extract (e.g. one defined under ``if __name__ == "__main__":``) are
attributed to the nearest enclosing scope that is a node, never to a node id that does not exist."""

from __future__ import annotations

from pathlib import Path

from code_intel.tests.graph_fixture import build_python_graph
from pipeline.invariants import _no_dangling_edges

SEGMENT = "class Segment:\n    def __init__(self, text):\n        self.text = text\n"
STYLE = "class Style:\n    @classmethod\n    def parse(cls, text):\n        return cls()\n"
DEMO = (
    "from shop.segment import Segment\n"
    "from shop.style import Style\n"
    "\n\n"
    "def register(cls):\n"
    "    return cls\n"
    "\n\n"
    "if __name__ == '__main__':\n"
    "\n"
    "    @register\n"
    "    class ColorBox:\n"
    "        default = Style.parse('bold')\n"
    "\n"
    "        def render(self):\n"
    "            yield Segment('x')\n"
    "            self.helper()\n"
    "\n"
    "        class Inner:\n"
    "            mark = Segment('y')\n"
    "\n"
    "    ColorBox().render()\n"
)


def test_no_dangling_call_edges_from_an_unextracted_class(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {"shop/__init__.py": "", "shop/segment.py": SEGMENT, "shop/style.py": STYLE, "shop/demo.py": DEMO},
    )
    assert graph.get_node("shop/demo.py:ColorBox:Class") is None  # precondition: the parser skips it
    assert _no_dangling_edges(graph) is None

    calls = {(e.source_id, e.target_id) for e in graph.iter_edges() if e.type.value == "CALLS"}
    file_id = "shop/demo.py:demo.py:File"
    # The class body, its method and its nested class all run under the module.
    assert (file_id, "shop/segment.py:Segment:Class") in calls
    assert (file_id, "shop/style.py:Style.parse:Method") in calls
