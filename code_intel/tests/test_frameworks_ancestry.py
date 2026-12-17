"""A class's framework ancestry (pipeline/frameworks/context.py): the out-of-repo base names it derives from through
its in-repo bases. Each reachable class is read once, so shared mixins (diamonds) cost the hierarchy's size, not its
number of paths.
"""

from __future__ import annotations

from pathlib import Path

from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from pipeline.frameworks.context import FrameworkCtx


def _ctx(classes: dict[str, list[str]]) -> tuple[FrameworkCtx, dict[str, Node]]:
    """A graph of classes, each declaring its bases as written; no heritage edges, so bases resolve by name."""
    graph = KnowledgeGraph()
    nodes = {}
    for i, (name, bases) in enumerate(classes.items()):
        node = Node(f"app/models.py:{name}:Class", name, NodeKind.CLASS, "app/models.py", i + 1, i + 1, metadata={"base_classes": bases})
        graph.add_node(node)
        nodes[name] = node
    return FrameworkCtx(graph, [("", Path("."))]), nodes


def test_a_chain_of_diamonds_is_read_once_per_class():
    depth = 12  # 2**12 paths from the top class to the framework base
    classes = {f"Level{depth}": ["models.Model"]}
    for i in range(depth - 1, -1, -1):
        classes |= {f"Left{i}": [f"Level{i + 1}"], f"Right{i}": [f"Level{i + 1}"], f"Level{i}": [f"Left{i}", f"Right{i}"]}
    ctx, nodes = _ctx(classes)
    reads = []
    base_refs = ctx.base_refs
    ctx.base_refs = lambda cls: reads.append(cls.id) or base_refs(cls)  # type: ignore[method-assign]
    assert ctx.ancestry(nodes["Level0"]) == {"Model"}
    assert len(reads) == len(classes)  # once per class, where following every path read 2**depth classes


def test_a_cycle_ends_and_every_class_in_it_sees_the_framework_base():
    ctx, nodes = _ctx({"A": ["B", "views.View"], "B": ["A"]})
    assert ctx.ancestry(nodes["A"]) == {"View"}
    assert ctx.ancestry(nodes["B"]) == {"View"}


def test_an_in_repo_base_is_followed_not_counted():
    ctx, nodes = _ctx({"BaseCommand": ["object"], "Mine": ["BaseCommand"]})
    # the repository's own BaseCommand is not the framework's
    assert ctx.ancestry(nodes["Mine"]) == {"object"}
