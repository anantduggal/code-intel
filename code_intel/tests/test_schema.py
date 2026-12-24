"""``repo://schema``: what an agent reads before it writes a query of its own."""

import re

from code_intel.constants import EdgeType, NodeKind
from code_intel.db import SYMBOL_COLUMNS, GraphStore
from code_intel.graph import KnowledgeGraph
from code_intel.mcp.resources import _EDGE_SEMANTICS, _build_context_markdown, _build_schema_markdown
from code_intel.models import Edge, Node


def _build_fixture_graph(db_path):
    """Build a small fixture graph with known counts for verification."""
    graph = KnowledgeGraph()

    # 5 nodes: 2 Functions, 1 Class, 1 Endpoint, 1 Method
    graph.add_node(
        Node(
            id="app.py:handle:Function",
            name="handle",
            kind=NodeKind.FUNCTION,
            file_path="app.py",
            start_line=10,
        )
    )
    graph.add_node(
        Node(
            id="app.py:checkout:Function",
            name="checkout",
            kind=NodeKind.FUNCTION,
            file_path="app.py",
            start_line=20,
        )
    )
    graph.add_node(
        Node(
            id="models.py:User:Class",
            name="User",
            kind=NodeKind.CLASS,
            file_path="models.py",
            start_line=1,
        )
    )
    graph.add_node(
        Node(
            id="routes.py:login:Endpoint",
            name="login",
            kind=NodeKind.ENDPOINT,
            file_path="routes.py",
            start_line=5,
        )
    )
    graph.add_node(
        Node(
            id="models.py:User.save:Method",
            name="save",
            kind=NodeKind.METHOD,
            file_path="models.py",
            start_line=10,
        )
    )

    # 4 edges: 1 CALLS, 1 EXTENDS, 1 ROUTES_TO, 1 DEFINES
    graph.add_edge(
        Edge(
            source_id="app.py:handle:Function",
            target_id="app.py:checkout:Function",
            type=EdgeType.CALLS,
            confidence=0.9,
        )
    )
    graph.add_edge(
        Edge(
            source_id="models.py:User:Class",
            target_id="models.py:User:Class",
            type=EdgeType.EXTENDS,
            confidence=1.0,
        )
    )
    graph.add_edge(
        Edge(
            source_id="routes.py:login:Endpoint",
            target_id="app.py:handle:Function",
            type=EdgeType.ROUTES_TO,
            confidence=1.0,
        )
    )
    graph.add_edge(
        Edge(
            source_id="app.py:handle:Function",
            target_id="models.py:User:Class",
            type=EdgeType.DEFINES,
            confidence=1.0,
        )
    )

    adapter = GraphStore(db_path)
    adapter.init_db()
    adapter.bulk_load(graph)
    return adapter


def _counts(output: str) -> dict[str, int]:
    """Node kinds and edge types with the number the schema shows for each."""
    found = re.findall(r"^(?:- (\w+): (\d+)|\*\*(\w+)\*\* \((\d+)\))$", output, re.M)
    return {kind or edge: int(nodes or edges) for kind, nodes, edge, edges in found}


def test_the_schema_counts_every_kind_and_edge_type_of_the_graph(tmp_path):
    output = _build_schema_markdown(_build_fixture_graph(tmp_path / "db"))
    here = {"Function": 2, "Class": 1, "Endpoint": 1, "Method": 1, "CALLS": 1, "EXTENDS": 1, "ROUTES_TO": 1, "DEFINES": 1}
    assert _counts(output) == {**{str(name.value): 0 for name in (*NodeKind, *EdgeType)}, **here}
    assert "5 total" in output and "4 total" in output
    for meaning, _, confidence in _EDGE_SEMANTICS.values():
        assert meaning in output and f"Confidence: {confidence}" in output


def test_an_empty_graph_has_the_same_schema(tmp_path):
    adapter = GraphStore(tmp_path / "db")
    adapter.init_db()
    assert _counts(_build_schema_markdown(adapter)) == {str(name.value): 0 for name in (*NodeKind, *EdgeType)}


def test_every_example_query_of_the_schema_runs(tmp_path):
    """An agent copies them. They name every column they use as the store does."""
    store = _build_fixture_graph(tmp_path / "db")
    page = _build_schema_markdown(store)
    assert f"Properties: {SYMBOL_COLUMNS}\n" in page and "repo" in SYMBOL_COLUMNS.split(", ")
    examples = dict(re.findall(r"^\*\*\d+\. (.+?)\*\*\n```sql\n(.+?)\n```", page, re.M | re.S))
    rows = {title: [tuple(row) for row in store.ask(sql, 5)[1]] for title, sql in examples.items()}
    assert len(rows) == 9
    assert rows["Find by name"] == [("app.py:checkout:Function", "Function", "app.py")]
    assert rows["Direct callers"] == [("app.py:handle:Function", 0.9)]


def test_the_context_names_the_repository(tmp_path):
    assert "my-repo" in _build_context_markdown(_build_fixture_graph(tmp_path / "db"), "my-repo")
