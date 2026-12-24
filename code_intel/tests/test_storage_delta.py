"""What an update says it changed is exact: the rows, and the search records that have to be made again. For every kind of edit
test_incremental_differential.py shows it, which has built them all."""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterator
from pathlib import Path

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.db import GraphStore
from code_intel.freshness.delta import RowChanges, stale_records
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from code_intel.tests.differential import INITIAL_FILES, Repo, build, load
from code_intel.tests.graph_fixture import store
from search.text_repr import generate_body_representations


@pytest.fixture(autouse=True, scope="module")
def _no_embedding_keys() -> Iterator[None]:
    """For the whole file: its one build must not find a key either."""
    with pytest.MonkeyPatch.context() as patch:
        for key in ("GCP_CREDENTIALS_JSON", "GOOGLE_CREDENTIALS_JSON"):
            patch.delenv(key, raising=False)
        yield


def _update(db: Path, new: KnowledgeGraph, files_changed: Collection[str] = ()) -> tuple[RowChanges, frozenset[str]]:
    with GraphStore(db) as held:
        held.init_db()
        held.read()
        rows = held.update(new)
    return rows, stale_records(new, rows, files_changed)


@pytest.fixture(scope="module")
def shop(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """The repository, and the database of its one build."""
    folder = tmp_path_factory.mktemp("shop")
    repo = Repo(folder / "repo")
    for rel, text in INITIAL_FILES.items():
        repo.write(rel, text)
    repo.commit("initial shop")
    build(repo.path, folder / "graph.db", incremental=False)
    return repo.path, folder / "graph.db"


@pytest.fixture
def first(shop: tuple[Path, Path], tmp_path: Path) -> tuple[Path, KnowledgeGraph, Path]:
    """A database of its own for each test, the graph in it, and the repository."""
    root, db = shop
    store(load(db), tmp_path / "own" / "graph.db")
    return tmp_path / "own" / "graph.db", load(db), root


def test_nothing_changed(first: tuple[Path, KnowledgeGraph, Path]) -> None:
    db, base, _root = first
    rows, stale = _update(db, base)
    assert rows == RowChanges((), frozenset(), (), (), ()) and not stale
    assert rows.summary() == "nodes +0/-0, edges +0/-0"


def test_a_value_changed_in_place_is_seen_and_a_link_that_goes_makes_both_ends_stale(first: tuple[Path, KnowledgeGraph, Path]) -> None:
    db, base, _root = first
    call = next(e for e in base.iter_edges() if e.type is EdgeType.CALLS)
    target = base.get_node(call.target_id)
    assert target is not None
    target.metadata = {**(target.metadata or {}), "dead_reason": "probe"}  # Layer 2 writes metadata in place
    base.remove_edges_of_type(call.type)
    rows, stale = _update(db, base)
    assert rows.nodes == (target,)
    assert (call.source_id, call.target_id, call.type) in rows.links_gone
    assert {call.source_id, call.target_id} <= stale


def _stale_is_enough(first: tuple[Path, KnowledgeGraph, Path], change: Callable[[], None]) -> frozenset[str]:
    db, base, root = first
    old_docs = generate_body_representations(base, {"": root})
    change()
    _rows, stale = _update(db, base)  # no files_changed on purpose
    new_docs = generate_body_representations(base, {"": root})
    assert {**old_docs, **{k: new_docs[k] for k in stale if k in new_docs}} == new_docs
    return stale


def test_a_changed_method_span_makes_its_class_stale(first: tuple[Path, KnowledgeGraph, Path]) -> None:
    """A class's body record skips its methods' lines, so a method edit does not index the whole class again."""
    method = next(n for n in first[1].iter_nodes() if n.kind is NodeKind.METHOD and "." in n.id.rsplit(":", 2)[1])
    owner = f"{method.file_path}:{method.id.rsplit(':', 2)[1].rsplit('.', 1)[0]}:Class"

    def shrink() -> None:
        method.end_line = (method.end_line or 0) - 1

    assert owner in _stale_is_enough(first, shrink)


def test_a_new_name_under_the_same_id_makes_callers_and_callees_stale(first: tuple[Path, KnowledgeGraph, Path]) -> None:
    """Search headers name the top callers and callees, so they change when a neighbour does, even with no link changed."""
    call = next(e for e in first[1].iter_edges() if e.type is EdgeType.CALLS)
    callee = first[1].get_node(call.target_id)
    assert callee is not None

    def rename() -> None:
        callee.name += "_renamed"

    assert call.source_id in _stale_is_enough(first, rename)


def _graph(updated: bool) -> KnowledgeGraph:
    graph = KnowledgeGraph()
    for key in ("caller", "callee", "peer", "member", "body", "apart", "new" if updated else "old"):
        name = "renamed" if updated and key == "callee" else key
        graph.add_node(Node(key, name, NodeKind.FUNCTION, f"{key}.py"))
    graph.add_node(Node("group:Community", "group", NodeKind.COMMUNITY, "", metadata={"revision": int(updated)}))
    graph.add_edge(Edge("caller", "callee", EdgeType.CALLS))
    graph.add_edge(Edge("callee", "peer", EdgeType.CALLS))
    graph.add_edge(Edge("member", "group:Community", EdgeType.MEMBER_OF))
    graph.add_edge(Edge("peer", "peer", EdgeType.CALLS, metadata={"revision": int(updated)}))
    graph.add_edge(Edge("caller", "new" if updated else "old", EdgeType.CALLS))
    graph.add_edge(Edge("caller", "callee", EdgeType.CALLS, confidence=0.1))
    graph.add_edge(Edge("caller", "missing", EdgeType.CALLS))
    return graph


def test_every_reason_to_be_stale_and_no_other_symbol(tmp_path: Path) -> None:
    store(_graph(False), tmp_path / "graph.db")
    rows, stale = _update(tmp_path / "graph.db", _graph(True), ["body.py"])
    assert {n.id for n in rows.nodes} == {"callee", "group:Community", "new"} and rows.renamed == {"callee"}
    assert rows.nodes_gone == ("old",) and rows.links_gone == (("caller", "old", EdgeType.CALLS),)
    assert {(e.source_id, e.target_id) for e in rows.links} == {("peer", "peer"), ("caller", "new")}
    assert stale == {"caller", "callee", "peer", "member", "group:Community", "new", "body"}  # not "apart"
