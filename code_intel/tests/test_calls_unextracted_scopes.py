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
    local = (
        "\n\ndef build():\n"
        "    class LocalBox:\n"
        "        mark = Segment('z')\n"
        "\n"
        "        def render(self):\n"
        "            return Style.parse('i')\n"
        "    return LocalBox\n"
    )
    graph = build_python_graph(
        tmp_path,
        {"shop/__init__.py": "", "shop/segment.py": SEGMENT, "shop/style.py": STYLE, "shop/demo.py": DEMO + local},
    )
    assert _no_dangling_edges(graph) is None
    calls = {(e.source_id, e.target_id) for e in graph.iter_edges() if e.type.value == "CALLS"}
    file_id = "shop/demo.py:demo.py:File"
    # A class under ``if __name__ == '__main__':`` is a module class since 2026-12-16: its body, method and
    # nested class are their own callers.
    box = "shop/demo.py:ColorBox:Class"
    assert graph.get_node(box) is not None
    assert (box, "shop/style.py:Style.parse:Method") in calls
    assert ("shop/demo.py:ColorBox.render:Method", "shop/segment.py:Segment:Class") in calls
    assert ("shop/demo.py:ColorBox.Inner:Class", "shop/segment.py:Segment:Class") in calls
    assert (file_id, box) in calls
    # A class inside a def is that def's symbol since 2026-12-17 (test_calls_classes_in_defs.py): its body and its
    # method are their own callers too.
    local_box = "shop/demo.py:build.LocalBox:Class"
    assert graph.get_node(local_box) is not None
    assert (local_box, "shop/segment.py:Segment:Class") in calls
    assert ("shop/demo.py:build.LocalBox.render:Method", "shop/style.py:Style.parse:Method") in calls
