"""An update joins and writes the links that it touched, and leaves what a build of the whole graph would."""

import copy
import itertools
import json
import random
from pathlib import Path

import pytest

import code_intel.graph as graphs
from code_intel.constants import EdgeType, NodeKind
from code_intel.db import GraphStore
from code_intel.graph import KnowledgeGraph, one_for_each_pair
from code_intel.models import Edge, Node


def _edge(rnd: random.Random, ids: list[str]) -> Edge:
    source, target = rnd.sample(ids, 2)
    said = {"call_at": [rnd.randint(1, 90), rnd.randint(0, 9)], **({"resolution_tier": "same_file"} if rnd.random() < 0.5 else {})}
    return Edge(source, target, rnd.choice([EdgeType.CALLS, EdgeType.REFERENCES]), rnd.choice([0.5, 0.8, 1.0]), said)


def _graph(rnd: random.Random) -> KnowledgeGraph:
    graph = KnowledgeGraph()
    for n in range(30):
        graph.add_node(Node(f"f{n % 5}.py:n{n}:Function", f"n{n}", NodeKind.FUNCTION, f"f{n % 5}.py"))
    ids = sorted(graph.node_ids())
    for _ in range(600):  # several between most of the pairs
        graph.add_edge(_edge(rnd, ids))
    graph.canonicalize_order(normalize=True)
    return graph


def _says(edges: dict[graphs.Pair, Edge]) -> list[tuple[object, ...]]:
    return [(*key, edge.confidence, json.dumps(edge.metadata)) for key, edge in edges.items()]


def _by_pair(graph: KnowledgeGraph) -> dict[graphs.Pair, Edge]:
    return {(edge.source_id, edge.target_id, edge.type): edge for edge in graph.iter_edges()}


def _adds(graph: KnowledgeGraph, rnd: random.Random) -> None:
    for _ in range(15):
        graph.add_edge(_edge(rnd, sorted(graph.node_ids())))


def _takes_away(graph: KnowledgeGraph, rnd: random.Random) -> None:
    graph.remove_edges(rnd.sample(graph.edges(), 15))


def _writes_into(graph: KnowledgeGraph, rnd: random.Random) -> None:
    for edge in rnd.sample(graph.edges(), 15):
        edge.metadata["lacks"] = "a"


def _is_surer(graph: KnowledgeGraph, rnd: random.Random) -> None:
    for edge in rnd.sample(graph.edges(), 15):
        edge.confidence = 0.9


def _loses_a_symbol(graph: KnowledgeGraph, rnd: random.Random) -> None:
    graph.remove_nodes({rnd.choice(sorted(graph.node_ids()))})


def _follows_a_file_again(graph: KnowledgeGraph, _rnd: random.Random) -> None:
    """Its links go, and come back as new objects that say the same."""
    links = [edge for edge in graph.edges() if edge.source_id.startswith("f1.py:")]
    graph.remove_edges(links)
    for edge in copy.deepcopy(links):
        graph.add_edge(edge)


def _does_nothing(_graph: KnowledgeGraph, _rnd: random.Random) -> None:
    pass


_EDITS = [_adds, _takes_away, _writes_into, _is_surer, _loses_a_symbol, _follows_a_file_again, _does_nothing]


@pytest.mark.parametrize("seed", range(4))
def test_the_links_are_joined_as_from_nothing(seed: int) -> None:
    """Whatever the stages do before the links are joined, and those that come between that and the store."""
    for before, between in itertools.product(_EDITS, repeat=2):
        what = f"{before.__name__}, then {between.__name__}"
        graph, rnd = _graph(random.Random(seed)), random.Random(seed)
        graph.open_links()
        before(graph, rnd)
        expected, *counts = one_for_each_pair(graph.edges(), graph.node_ids())
        assert graph.normalize_for_storage()[:2] == tuple(counts), what
        assert _says(graph.stored_links()) == _says(expected) == _says(_by_pair(graph)), what
        graph.canonicalize_order(normalize=True)
        assert _says(graph.stored_links()) == sorted(_says(expected)), what
        between(graph, rnd)
        expected, *counts = one_for_each_pair(graph.edges(), graph.node_ids())
        assert _says(graph.stored_links()) == _says(expected), what
        assert graph.normalize_for_storage()[:2] == tuple(counts), what
        assert _says(graph.stored_links()) == _says(expected) == _says(_by_pair(graph)), what
        graph.canonicalize_order()
        assert list(graph.stored_links()) == list(_by_pair(graph)), what
        assert graph.stored_links().keys() == expected.keys(), what


def test_only_the_links_of_the_edit_are_joined(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _graph(random.Random(1))
    with GraphStore(tmp_path / "graph.db") as store:
        store.init_db()
        store.bulk_load(graph)
        graph = store.read()
        graph.open_links()
        joined: list[tuple[str, str]] = []
        join = graphs._each_call

        def counted(kept: Edge, calls: list[Edge]) -> list[list[object]]:
            joined.append((kept.source_id, kept.target_id))
            return join(kept, calls)

        monkeypatch.setattr(graphs, "_each_call", counted)
        _follows_a_file_again(graph, random.Random(1))
        pair = next(link for link in graph.edges() if link.type == EdgeType.CALLS)
        graph.add_edge(Edge(pair.source_id, pair.target_id, EdgeType.CALLS, 1.0, {"call_at": [200, 1]}))
        graph.canonicalize_order(normalize=True)
        graph.normalize_for_storage()
        changes = store.update(graph)
    assert joined == [(pair.source_id, pair.target_id)]
    assert [(link.source_id, link.target_id) for link in changes.links] == joined
    assert not changes.nodes
