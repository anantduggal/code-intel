"""``KnowledgeGraph.get_edges`` of one kind: what a pass over the graph asks dozens of times."""

from __future__ import annotations

import ast
import pickle
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge

KINDS = (EdgeType.CALLS, EdgeType.IMPORTS, EdgeType.DEFINES)


class Walked(list[Edge]):
    walks = 0

    def __iter__(self) -> Iterator[Edge]:
        self.walks += 1
        return super().__iter__()


def _graph() -> KnowledgeGraph:
    graph = KnowledgeGraph()
    graph._edges = [Edge(f"a{n}", f"b{-n}", KINDS[n % 3]) for n in range(300)]
    return graph


def test_the_links_are_gone_through_once_for_all_questions() -> None:
    graph = _graph()
    graph._edges = links = Walked(graph._edges)
    found = [len(graph.get_edges(kind)) for _ in range(47) for kind in KINDS]
    assert found == [100] * 3 * 47 and links.walks == 1


def _set_from_outside(graph: KnowledgeGraph) -> None:
    graph._edges = [e for e in graph._edges if e.source_id != "a3"] + [Edge("x", "y", EdgeType.CALLS)]  # as many as before


def _add_while_walking(graph: KnowledgeGraph) -> None:
    for edge in graph.get_edges(EdgeType.CALLS):
        graph.add_edge(Edge(edge.target_id, edge.source_id, EdgeType.CALLS))


def _empty_the_answer(graph: KnowledgeGraph) -> None:
    graph.get_edges(EdgeType.CALLS).clear()


@pytest.mark.parametrize(
    "change",
    [
        lambda graph: graph.add_edge(Edge("x", "y", EdgeType.CALLS)),
        lambda graph: graph.remove_edges(graph.get_edges(EdgeType.CALLS)[:5]),
        lambda graph: graph.canonicalize_order(),
        lambda graph: graph.canonicalize_order(normalize=True),
        _set_from_outside,
        _add_while_walking,
        _empty_the_answer,
    ],
    ids=[
        "a link more",
        "links taken away",
        "another order",
        "stored order",
        "a list from outside",
        "added on the way",
        "an answer changed",
    ],
)
def test_the_next_question_sees_a_change(change: Callable[[KnowledgeGraph], object]) -> None:
    graph = _graph()
    before = len(graph.get_edges(EdgeType.CALLS))
    change(graph)
    assert before == 100
    for kind in KINDS:
        assert graph.get_edges(kind) == [e for e in list(graph._edges) if e.type == kind]


def test_a_kept_graph_has_its_links_once() -> None:
    graph = _graph()
    alone = pickle.dumps(graph)
    graph.get_edges(EdgeType.CALLS)
    assert pickle.dumps(graph) == alone and pickle.loads(alone).get_edges(EdgeType.CALLS) == graph.get_edges(EdgeType.CALLS)


def test_no_code_gives_a_link_another_kind() -> None:
    """That alone the next question would not see. A new link in its place is seen: ``replace(edge, type=...)``."""
    root = Path(__file__).parents[2]
    files = [path for folder in ("code_intel", "pipeline", "search") for path in (root / folder).rglob("*.py") if "tests" not in path.parts]
    said = {path: text for path in files if ".type = " in (text := path.read_text(encoding="utf-8"))}  # few: SQL says it, too
    sets = [
        f"{path}:{node.lineno}"
        for path, text in said.items()
        for node in ast.walk(ast.parse(text))
        if isinstance(node, ast.Attribute) and node.attr == "type" and isinstance(node.ctx, ast.Store)
    ]
    assert len(files) > 200 and not sets
