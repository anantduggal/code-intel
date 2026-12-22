"""Kuzu 0.11.3 tests ``x IN list`` on the wrong row when a batch has one row (code_intel/cypher_conditions.py).

It reads up to 2,048 rows at a time. So a table of 2,049 rows ends in a batch of one, and the position that the batch
before left behind is used for it. The same goes for a symbol with one link after a symbol with several, in any graph.
"""

import importlib.util  # noqa: F401  # Kuzu reads importlib.util without importing it
import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from code_intel.constants import EdgeType, NodeKind
from code_intel.cypher_conditions import with_safe_conditions
from code_intel.db import KuzuAdapter
from code_intel.explorer.app import create_serve_app
from code_intel.freshness.delta import compute_storage_delta, storage_fingerprint
from code_intel.graph import KnowledgeGraph
from code_intel.mcp.tools.impact import _batch_query_callers
from code_intel.models import Edge, Node

ROWS = 2049
LAST = str(ROWS - 1)
IDS = {"ids": ["1", LAST]}
#: Symbol 1 has two incoming links, 2048 has one.
LINKS = [("2", "1", EdgeType.CONTAINS), ("3", "1", EdgeType.CALLS), ("4", LAST, EdgeType.IMPORTS)]


def _graph() -> KnowledgeGraph:
    graph = KnowledgeGraph()
    for i in range(ROWS):
        graph.add_node(Node(str(i), str(i), NodeKind.FUNCTION, "a.py", start_line=i))
    return graph


@pytest.fixture(scope="module")
def one_writer() -> Iterator[None]:
    """Two writers store the rows in an order that changes from load to load. One keeps ours, so 2048 is the last."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("code_intel.db.os.cpu_count", lambda: 1)
        yield


@pytest.fixture(scope="module")
def stored(tmp_path_factory: pytest.TempPathFactory, one_writer: None) -> Iterator[KuzuAdapter]:
    graph = _graph()
    for source, target, kind in LINKS:
        graph.add_edge(Edge(source, target, kind))
    with KuzuAdapter(tmp_path_factory.mktemp("conditions") / "graph.db") as db:
        db.init_db()
        db.bulk_load(graph)
        yield db


def test_impact_names_the_callers_that_are_stored(stored: KuzuAdapter) -> None:
    rows = _batch_query_callers(stored, IDS["ids"])
    assert sorted((r["id"], r["via"], r["target_id"]) for r in rows) == [("3", "CALLS", "1"), ("4", "IMPORTS", LAST)]


@pytest.mark.parametrize(
    "condition",
    [
        "n.id IN $ids",
        "(n.id IN $ids AND n.kind IN ['Function'])",
        "n.id IN $ids OR n.id IN $ids",
        "COUNT { MATCH (:CodeNode)-[r:CodeRelation]->(n) WHERE r.type IN ['CALLS', 'IMPORTS'] } IN [1]",
    ],
)
def test_a_list_condition_selects_its_own_rows(stored: KuzuAdapter, condition: str) -> None:
    query = f"MATCH (n:CodeNode) WHERE {condition} RETURN n.id"
    parameters = IDS if "$ids" in condition else {}
    assert sorted(stored.query(query, parameters)) == [["1"], [LAST]]
    assert sorted(stored.query_read_only(query, parameters)) == [["1"], [LAST]]  # the `cypher` tool


def test_the_explorer_page_shows_the_links_that_are_stored(tmp_path: Path, one_writer: None) -> None:
    graph = _graph()
    for source, target, kind in LINKS:
        graph.add_edge(Edge(source, target, kind))
    with KuzuAdapter(tmp_path / "graph.db") as db:
        db.init_db()
        db.bulk_load(graph)
    query = (
        f"MATCH (a:CodeNode)-[r:CodeRelation]->(b:CodeNode) WHERE b.id IN ['1', '{LAST}'] AND r.type IN ['CALLS', 'IMPORTS'] "
        "RETURN a.id AS source, b.id AS target ORDER BY source"
    )
    with TestClient(create_serve_app(tmp_path / "graph.db"), base_url="http://127.0.0.1") as page:
        call = {"id": 1, "method": "tools/call", "params": {"name": "cypher", "arguments": {"query": query}}}
        answer = page.post("/api/mcp", json=call).json()["result"]["content"][0]["text"]
    assert json.loads(answer) == [{"source": "3", "target": "1"}, {"source": "4", "target": LAST}]


@pytest.mark.parametrize("removed", [[LAST], ["1", LAST]])
@pytest.mark.parametrize("patch_with", ["apply_delta", "delta_load"])
def test_an_update_deletes_the_node_that_left_and_no_other(
    tmp_path: Path, one_writer: None, monkeypatch: pytest.MonkeyPatch, patch_with: str, removed: list[str]
) -> None:
    """The symbols have no links, so the count of the links, which an update checks, cannot show the wrong delete."""
    before, after = _graph(), _graph()
    after.remove_nodes(set(removed))
    with KuzuAdapter(tmp_path / "graph.db") as db:
        db.init_db()
        db.bulk_load(before)
        monkeypatch.setattr(db, "_rewrite", lambda graph: pytest.fail("the tables were written anew"))
        if patch_with == "apply_delta":
            db.apply_delta(after, compute_storage_delta(storage_fingerprint(before), after)[0])
        else:
            db.delta_load(after.diff(before), after)
        left = {row[0] for row in db.query("MATCH (n:CodeNode) RETURN n.id")}
    assert (left - after.node_ids(), after.node_ids() - left) == (set(), set())


def test_a_list_condition_on_null_selects_nothing(stored: KuzuAdapter) -> None:
    """Null stays null inside NOT NOT: neither the condition nor its opposite holds. No symbol has an is_test here."""
    for condition in ("n.is_test IN [true, false]", "NOT n.is_test IN [true, false]"):
        assert stored.query(f"MATCH (n:CodeNode) WHERE {condition} RETURN n.id") == []


def test_kuzu_keeps_the_safe_form_in_its_plan(stored: KuzuAdapter) -> None:
    plan = stored.query("EXPLAIN MATCH (n:CodeNode) WHERE n.id IN $ids RETURN n.id", IDS)[0][0]
    assert "NOT(NOT(LIST_CONTAINS(" in "".join(plan.split())


@pytest.mark.parametrize(
    ("condition", "safe"),
    [
        ("n.id IN $ids", "NOT NOT (n.id IN $ids)"),
        ("n.id IN $ids AND r.type = 'IN' and n.kind in $k", "NOT NOT (n.id IN $ids) AND r.type = 'IN' and NOT NOT (n.kind in $k)"),
        ("(n.a IN $x OR n.b = 1) AND (n.c IN $x AND n.d IS NULL)", "(n.a IN $x OR n.b = 1) AND (NOT NOT (n.c IN $x) AND n.d IS NULL)"),
        ("NOT n.id IN $ids AND contains(lower(n.a), $q)", "NOT n.id IN $ids AND contains(lower(n.a), $q)"),
        ("n.where IN $a // WHERE x IN $b\n", "NOT NOT (n.where IN $a) // WHERE x IN $b\n"),
        ("n.a IN $x AND -n.b + 1 < 2", "NOT NOT (n.a IN $x) AND -n.b + 1 < 2"),
        ("COUNT { MATCH (n) WHERE n.b IN $y } IN [1, 2]", "NOT NOT (COUNT { MATCH (n) WHERE NOT NOT (n.b IN $y) } IN [1, 2])"),
        ("n.a IN $x AND EXISTS { MATCH (n) WHERE n.b IN $y }", "NOT NOT (n.a IN $x) AND EXISTS { MATCH (n) WHERE NOT NOT (n.b IN $y) }"),
    ],
)
def test_only_a_list_condition_by_itself_is_put_differently(condition: str, safe: str) -> None:
    assert with_safe_conditions(f"MATCH (n:Where) WHERE {condition} RETURN n.id") == f"MATCH (n:Where) WHERE {safe} RETURN n.id"
    assert with_safe_conditions(f"MATCH (n:Where) WHERE {safe} RETURN n.id") == f"MATCH (n:Where) WHERE {safe} RETURN n.id"


@pytest.mark.parametrize(
    "rest", ["(n.a IN $x RETURN n", "n.a IN CASE WHEN n.b THEN $x ELSE $y END RETURN n", "n.a != 3 RETURN n", "n.a IN x.", ""]
)
def test_a_query_that_cannot_be_read_goes_to_kuzu_as_it_is(rest: str) -> None:
    assert with_safe_conditions(f"MATCH (n) WHERE {rest}") == f"MATCH (n) WHERE {rest}"
