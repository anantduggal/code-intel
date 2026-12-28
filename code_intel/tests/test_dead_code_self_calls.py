"""A symbol's call to itself keeps nothing alive.

The C, C++ and Rust plug-ins record recursion as a CALLS edge from a function to itself, as their compilers' indexes
do; the Python tracer records none. Dead code reads a function that only it calls as it reads one nothing calls.
"""

from __future__ import annotations

from pathlib import Path

from code_intel.constants import EdgeType
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge
from code_intel.tests.graph_fixture import build_python_graph
from pipeline.dead_code import detect_dead_code

SOURCE = (
    "def countdown(n):\n"
    "    return countdown(n - 1) + helper() if n else 0\n"
    "\n\n"
    "def helper():\n"
    "    return 1\n"
    "\n\n"
    "def walk(n):\n"
    "    return walk(n - 1) if n else 0\n"
    "\n\n"
    "def main():\n"
    "    return walk(3)\n"
    "\n\n"
    "main()\n"
)
COUNTDOWN, HELPER, WALK = (f"app/rec.py:{name}:Function" for name in ("countdown", "helper", "walk"))


def _with_self_calls(tmp_path: Path) -> KnowledgeGraph:
    """The fixture's graph with the self-calls a C or Rust plug-in would add, then dead code run on it."""
    graph = build_python_graph(tmp_path, {"app/rec.py": SOURCE}, dead_code=False)
    for fn in (COUNTDOWN, WALK):
        graph.add_edge(Edge(source_id=fn, target_id=fn, type=EdgeType.CALLS, metadata={"call_line": 2}))
    return detect_dead_code(graph, tmp_path)


def _status(graph: KnowledgeGraph, node_id: str) -> str:
    node = graph.get_node(node_id)
    assert node is not None, node_id
    return (node.metadata or {}).get("dead_status", "")


def test_a_function_only_it_calls_is_dead(tmp_path: Path) -> None:
    assert _status(_with_self_calls(tmp_path), COUNTDOWN) == "dead"


def test_a_recursive_function_a_live_caller_calls_stays_alive(tmp_path: Path) -> None:
    assert _status(_with_self_calls(tmp_path), WALK) == "alive"


def test_what_only_a_dead_recursive_function_calls_is_dead_too(tmp_path: Path) -> None:
    assert _status(_with_self_calls(tmp_path), HELPER) == "dead"


def test_what_only_a_dead_circle_calls_is_dead_too(tmp_path: Path) -> None:
    """``ping`` and ``pong`` call each other, and nobody else calls them. ``leaf`` had a live caller all the same, and so had the next circle."""
    calls = {"ping": "pong", "pong": "ping() + leaf", "leaf": "tick", "tick": "tock", "tock": "tick"}
    source = "\n\n".join(f"def {name}():\n    return {called}()\n" for name, called in calls.items())
    for number, (last, expected) in enumerate((("", "dead"), ("\n\nping()\n", "alive"))):
        graph = build_python_graph(tmp_path / str(number), {"app/rec.py": source + last})
        assert {name: _status(graph, f"app/rec.py:{name}:Function") for name in calls} == dict.fromkeys(calls, expected)


def test_a_class_that_only_its_own_special_method_names_is_dead(tmp_path: Path) -> None:
    """Python calls ``__eq__`` on an object of the class, so somebody else must have made one."""
    pair = "class Pair:\n    def __eq__(self, other):\n        return isinstance(other, Pair)\n"
    for number, (last, expected) in enumerate((("", "dead"), ("\n\nprint(Pair())\n", "alive"))):
        graph = build_python_graph(tmp_path / str(number), {"app/pair.py": pair + last})
        assert _status(graph, "app/pair.py:Pair:Class") == expected
