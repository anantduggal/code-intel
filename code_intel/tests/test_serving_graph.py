"""Parity is on rendered answers, including cutoffs, order and depth-limit warnings."""

import asyncio
from unittest.mock import patch

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.db import GraphStore
from code_intel.explorer.app import create_mcp_server
from code_intel.graph import KnowledgeGraph
from code_intel.mcp.serving import ServingGraph
from code_intel.mcp.tools.callers import format_callers
from code_intel.mcp.tools.context import format_context
from code_intel.mcp.tools.impact import format_impact
from code_intel.mcp.tools.impact_answer import format_impact_answer
from code_intel.models import Edge, Node
from code_intel.tests.mcp_fixture import build_mcp_db


def test_projected_tools_match_database(tmp_path):
    graph = KnowledgeGraph()

    def add(name, kind, path="a.py", line=1, **kw):
        sid = f"{path}:{name}:{kind.value}"
        graph.add_node(Node(sid, name, kind, path, start_line=line, **kw))
        return sid

    cls = add("Thing", NodeKind.CLASS, metadata={"public": True})
    method = add("Thing.run", NodeKind.METHOD, parameters="(self)")
    proc = add("Render", NodeKind.PROCESS)
    group = add("Models", NodeKind.COMMUNITY)
    child = add("Child", NodeKind.CLASS)
    test = add("check", NodeKind.FUNCTION, "tests/case.py", is_test=True)
    for source, target, kind in [
        (cls, method, EdgeType.DEFINES),
        (child, cls, EdgeType.EXTENDS),
        (test, method, EdgeType.CALLS),
        (method, method, EdgeType.CALLS),
        (test, proc, EdgeType.STEP_IN_PROCESS),
        (method, group, EdgeType.MEMBER_OF),
        (cls, group, EdgeType.MEMBER_OF),
        (method, child, EdgeType.USES_TYPE),
    ]:
        graph.add_edge(Edge(source, target, kind, 1.0))
    # Equal confidence and equal paths cross the context limit. Include
    # missing lines and a frontend caller so scope must run before LIMIT.
    for i in reversed(range(15)):
        caller = add(f"fn{i}", NodeKind.FUNCTION, "a.py" if i else "frontend/a.ts", 3 if i % 2 else None)
        graph.add_edge(Edge(caller, method, EdgeType.CALLS, 0.9))
        graph.add_edge(Edge(caller, group, EdgeType.MEMBER_OF, 1.0))

    with GraphStore(tmp_path / "graph.db") as db:
        db.init_db()
        db.bulk_load(graph)
        snap = ServingGraph(db)
        for sid in (method, cls, test, child, "missing"):
            assert format_callers(sid, snap) == format_callers(sid, db)
            assert format_impact_answer(sid, snap, 1) == format_impact_answer(sid, db, 1)
            assert format_context(sid, snap, "") == format_context(sid, db, "")
            for scope in (None, "fe", "be", "cross"):
                options = {"include": ["all"], "scope": scope}
                assert format_context(sid, snap, "", **options) == format_context(sid, db, "", **options)
                assert format_impact(sid, snap, 3, "", **options) == format_impact(sid, db, 3, "", **options)


def test_mcp_graph_reads_are_revision_local(tmp_path, monkeypatch):
    path = build_mcp_db(tmp_path)
    with GraphStore(path) as db:
        db.init_db(read_only=True)
        server = create_mcp_server(path, adapter=db)
        result = asyncio.run(server.call_tool("sql", {"query": "SELECT count(*) FROM CodeNode"}))
        assert "7" in str(result)
        monkeypatch.setattr(db, "query", lambda *args: pytest.fail("per-request database read"))
        # callers and impact ask the stored graph of the same revision what the files of the project say
        result = asyncio.run(server.call_tool("context", {"symbol": "apply_discount"}))
        assert "checkout" in str(result)


def test_sparse_offsets_after_deletion_and_empty_revisions(tmp_path):
    from code_intel.mcp.serving import serving_graph

    with GraphStore(tmp_path / "graph.db") as db:
        db.init_db()
        assert serving_graph(db) is db  # a writer may change in place
        assert ServingGraph(db).find_node("missing") is None
        graph = KnowledgeGraph()
        for name in ["a", "deleted", "c"]:
            graph.add_node(Node(name, name, NodeKind.FUNCTION, "a.py"))
        graph.add_edge(Edge("a", "c", EdgeType.CALLS, 0.75))
        db.bulk_load(graph)
        db.query("DELETE FROM CodeNode WHERE id = 'deleted'")
        snap = ServingGraph(db)
        assert snap.named("a") == ["a"]
        assert snap.find_node("deleted") is None
        assert format_callers("c", snap) == format_callers("c", db)
        db.query("UPDATE CodeNode SET name = 'changed' WHERE id = 'a'")
        assert ServingGraph(db).find_node("a")[1] == "changed"
        assert snap.find_node("a")[1] == "a"


def test_projection_failure_keeps_database_reads(tmp_path, monkeypatch):
    from code_intel.mcp.serving import serving_graph

    with GraphStore(build_mcp_db(tmp_path)) as db:
        db.init_db(read_only=True)

        def unavailable():
            raise RuntimeError("column scan unavailable")

        monkeypatch.setattr(db, "symbol_table", unavailable)
        assert serving_graph(db) is db


def test_impact_visits_skip_large_fields_until_explicit_lookup(tmp_path):
    graph = KnowledgeGraph()
    graph.add_node(Node("seed", "seed", NodeKind.FUNCTION, "a.py"))
    graph.add_node(Node("test", "test", NodeKind.FUNCTION, "test.py", 19, is_test=True, source="large body", docstring="large docs"))
    graph.add_edge(Edge("test", "seed", EdgeType.CALLS, 0.75))
    with GraphStore(tmp_path / "graph.db") as db:
        db.init_db()
        db.bulk_load(graph)
        snap = ServingGraph(db)
        with patch.object(snap, "_row", side_effect=AssertionError("impact requested a full row")):
            assert snap.more_callers(["seed"], set())
            assert snap.dependents(["seed"], {"CALLS": 0.5}) == [
                {
                    "id": "test",
                    "name": "test",
                    "kind": "Function",
                    "file_path": "test.py",
                    "start_line": 19,
                    "target_id": "seed",
                    "via": "CALLS",
                    "is_test": True,
                    "confidence": 0.375,
                    "constructs": False,
                    "only_a_name": False,
                }
            ]
            assert snap.callees(["test"]) == [("seed", "seed", "Function", "a.py", None, 0.75)]
        assert tuple(snap.find_node("test") or ()) == db.find_node("test")
        assert tuple(snap.find_node("seed") or ()) == db.find_node("seed")
        assert snap.dependents(["seed"], {"CALLS": 1.0})[0]["is_test"] is True
