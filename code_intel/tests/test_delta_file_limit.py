"""The cost of deciding to patch a revision should follow the changed-file count."""

from itertools import islice
from unittest.mock import patch

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.db import KuzuAdapter, _over_file_limit
from code_intel.freshness.delta import StorageDelta, compute_storage_delta, storage_fingerprint
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node


def _graph(count: int) -> KnowledgeGraph:
    graph = KnowledgeGraph()
    for i in range(count):
        path = f"{i}.py"
        graph.add_node(Node(path, path, NodeKind.FILE, path))
        graph.add_node(Node(f"f{i}", "f", NodeKind.FUNCTION, path))
    return graph


@pytest.mark.parametrize("files", [0, 1, 19, 20, 21, 39, 40, 41, 100])
@pytest.mark.parametrize("changed", [0, 1, 2, 5])
def test_limit_matches_the_original_full_count(files: int, changed: int) -> None:
    graph = _graph(files)
    expected = changed * 20 > sum(n.kind == NodeKind.FILE for n in graph.iter_nodes())
    assert _over_file_limit(graph, changed) == expected


def test_decision_stops_at_the_twentieth_file_and_still_checks_for_self_calls(tmp_path) -> None:
    graph = _graph(100)
    delta = StorageDelta(base_rev=None, full=False, files_changed=("0.py",), nodes_delete=("old",))

    # The twentieth file is the 39th row because files alternate with functions.
    def prefix():
        yield from islice(nodes, 39)
        pytest.fail("The file limit was already decided")

    nodes = graph.iter_nodes()
    with KuzuAdapter(tmp_path / "graph.db") as adapter:
        with patch.object(graph, "iter_nodes", side_effect=prefix), patch.object(adapter, "query", return_value=[[1]]) as query:
            assert adapter._requires_reload(graph, delta, {"old"})
            query.assert_called_once()


@pytest.mark.parametrize("changed", [0, 11])
def test_obvious_decisions_never_open_the_iterator(changed: int) -> None:
    graph = _graph(100)
    with patch.object(graph, "iter_nodes", side_effect=AssertionError("unneeded scan")):
        assert _over_file_limit(graph, changed) == bool(changed)


@pytest.mark.parametrize(("files", "reload_expected"), [(19, True), (20, False), (21, False)])
def test_deletion_matches_a_clean_database_at_the_five_percent_boundary(tmp_path, files, reload_expected):
    before = _graph(files)
    before.add_node(Node("old", "obsolete", NodeKind.FUNCTION, "0.py"))
    before.add_edge(Edge("old", "f1", EdgeType.CALLS))
    before.add_edge(Edge("f1", "f0", EdgeType.CALLS))
    after = _graph(files)
    after.add_edge(Edge("f1", "f0", EdgeType.CALLS))
    delta, _ = compute_storage_delta(storage_fingerprint(before), after, files_changed=("0.py",))
    with KuzuAdapter(tmp_path / "patch.db") as db, KuzuAdapter(tmp_path / "clean.db") as clean:
        db.init_db()
        db.bulk_load(before)
        clean.init_db()
        clean.bulk_load(after)
        with patch.object(db, "_rewrite", wraps=db._rewrite) as rewrite:
            db.apply_delta(after, delta)
        assert rewrite.call_count == int(reload_expected)
        for query in ("MATCH (n:CodeNode) RETURN n.*", "MATCH (a)-[r:CodeRelation]->(b) RETURN a.id,b.id,r.*"):
            assert sorted(db.query(query)) == sorted(clean.query(query))
        assert db.query("MATCH ()-[r:CodeRelation]->() RETURN count(r)") == [[1]]
