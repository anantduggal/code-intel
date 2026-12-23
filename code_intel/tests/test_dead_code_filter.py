"""Tests for dead code CONTAINS filter optimization.

Verifies that ``_query_dead_symbols`` returns only dead/suspected/deprecated
symbols (never alive), returns results with the correct structure, and
respects the optional path filter.
"""

from __future__ import annotations

import pytest

from code_intel.constants import NodeKind
from code_intel.db import GraphStore
from code_intel.graph import KnowledgeGraph
from code_intel.mcp.tools.dead_code import NothingThere, _query_dead_symbols, dead_code_data, format_dead_code
from code_intel.models import Node


def _build_mixed_graph(db_path, *, files: bool = False) -> GraphStore:
    """Build a fixture graph with 6 symbols: 2 alive, 2 dead, 1 suspected, 1 deprecated. *files*: with the nodes of two files, too."""
    graph = KnowledgeGraph()
    for path in ("alive.py", "dead.py") if files else ():
        graph.add_node(Node(id=f"{path}:{path}:File", name=path, kind=NodeKind.FILE, file_path=path))

    # 2 alive symbols
    graph.add_node(Node(
        id="alive.py:func_a:Function",
        name="func_a",
        kind=NodeKind.FUNCTION,
        file_path="alive.py",
        start_line=1,
        metadata={"dead_status": "alive", "alive_reason": "has callers"},
    ))
    graph.add_node(Node(
        id="alive.py:ClassB:Class",
        name="ClassB",
        kind=NodeKind.CLASS,
        file_path="alive.py",
        start_line=10,
        metadata={"dead_status": "alive", "alive_reason": "imported"},
    ))

    # 2 dead symbols
    graph.add_node(Node(
        id="dead.py:dead_func:Function",
        name="dead_func",
        kind=NodeKind.FUNCTION,
        file_path="dead.py",
        start_line=1,
        metadata={"dead_status": "dead", "dead_reason": "no callers", "dead_detail": "confirmed"},
    ))
    graph.add_node(Node(
        id="dead.py:DeadClass:Class",
        name="DeadClass",
        kind=NodeKind.CLASS,
        file_path="dead.py",
        start_line=20,
        metadata={"dead_status": "dead", "dead_reason": "never imported", "dead_detail": "confirmed"},
    ))

    # 1 suspected
    graph.add_node(Node(
        id="suspect.py:suspect_func:Function",
        name="suspect_func",
        kind=NodeKind.FUNCTION,
        file_path="suspect.py",
        start_line=1,
        metadata={"dead_status": "suspected", "dead_reason": "entry point exemption", "dead_detail": "test_only"},
    ))

    # 1 deprecated
    graph.add_node(Node(
        id="deprecated.py:old_func:Function",
        name="old_func",
        kind=NodeKind.FUNCTION,
        file_path="deprecated.py",
        start_line=1,
        metadata={"dead_status": "deprecated", "dead_reason": "replaced by new_func", "dead_detail": "decorator"},
    ))

    adapter = GraphStore(db_path)
    adapter.init_db()
    adapter.bulk_load(graph)
    return adapter


def test_contains_excludes_alive(tmp_path):
    """_query_dead_symbols returns exactly 4 non-alive symbols and zero alive symbols."""
    adapter = _build_mixed_graph(tmp_path / "db_filter")
    results = _query_dead_symbols(adapter, None)

    assert len(results) == 4
    result_names = {r["name"] for r in results}
    assert result_names == {"dead_func", "DeadClass", "suspect_func", "old_func"}
    # No alive symbols returned
    for r in results:
        assert r["dead_status"] != "alive"


def test_result_equivalence(tmp_path):
    """All returned dicts have the expected 8 keys with valid values."""
    adapter = _build_mixed_graph(tmp_path / "db_equiv")
    results = _query_dead_symbols(adapter, None)

    expected_keys = {"id", "name", "kind", "file_path", "start_line", "end_line", "dead_status", "dead_reason",
                     "dead_detail", "dead_evidence"}
    valid_statuses = {"dead", "suspected", "deprecated"}

    for r in results:
        assert set(r.keys()) == expected_keys, f"Missing keys in {r}"
        assert r["dead_status"] in valid_statuses, f"Unexpected status: {r['dead_status']}"
        assert isinstance(r["dead_reason"], str) and r["dead_reason"], f"Empty dead_reason for {r['name']}"


def test_path_filter_with_contains(tmp_path):
    """When path='dead.py' is passed, only dead symbols in 'dead.py' are returned."""
    adapter = _build_mixed_graph(tmp_path / "db_path")
    results = _query_dead_symbols(adapter, "dead.py")

    assert len(results) == 2
    for r in results:
        assert r["file_path"] == "dead.py"


def test_dead_detail_expanded(tmp_path):
    """Expanded view shows [dead_detail] bracket tags; compact view does not."""
    adapter = _build_mixed_graph(tmp_path / "db_detail")

    # Expanded view should show bracket tags
    expanded = format_dead_code(adapter, None, "", include_hints=False, include=["all"])
    assert isinstance(expanded, str)  # the success path returns text; bad input returns an error result
    # possibly-dead rows carry their detail tag; confirmed rows sit under their own heading, untagged
    assert "[confirmed]" not in expanded, f"[confirmed] tag in expanded output:\n{expanded}"
    assert "[test_only]" in expanded, f"Missing [test_only] in expanded output:\n{expanded}"

    # Compact mode must NOT show bracket tags
    compact = format_dead_code(adapter, None, "", include_hints=False, include=None)
    assert isinstance(compact, str)  # the success path returns text; bad input returns an error result
    assert "[confirmed]" not in compact, f"[confirmed] leaked into compact output:\n{compact}"
    assert "[test_only]" not in compact, f"[test_only] leaked into compact output:\n{compact}"
    assert "[decorator]" not in compact, f"[decorator] leaked into compact output:\n{compact}"


def test_dead_detail_missing_backward_compat(tmp_path):
    """Symbols without dead_detail in metadata return empty string (pre-Phase-35 compat)."""
    graph = KnowledgeGraph()
    # Node without dead_detail -- simulates pre-Phase-35 data
    graph.add_node(Node(
        id="old.py:legacy_func:Function",
        name="legacy_func",
        kind=NodeKind.FUNCTION,
        file_path="old.py",
        start_line=1,
        metadata={"dead_status": "dead", "dead_reason": "no callers"},
    ))
    adapter = GraphStore(tmp_path / "db_compat")
    adapter.init_db()
    adapter.bulk_load(graph)

    results = _query_dead_symbols(adapter, None)
    assert len(results) == 1
    assert results[0]["dead_detail"] == "", f"Expected empty string, got: {results[0]['dead_detail']}"

    # Expanded view should not crash and should not show empty brackets
    expanded = format_dead_code(adapter, None, "", include_hints=False, include=["all"])
    assert isinstance(expanded, str)  # the success path returns text; bad input returns an error result
    assert "[]" not in expanded, f"Empty brackets in output:\n{expanded}"


@pytest.mark.parametrize("path", ["alive.py", "alive", "al", "dead.py"])
def test_a_path_that_holds_code_is_answered(tmp_path, path):
    """A prefix is enough, and nothing dead there is an answer."""
    adapter = _build_mixed_graph(tmp_path / "graph.db")
    try:
        assert dead_code_data(adapter, path)["counts"]["confirmed"] == (2 if path == "dead.py" else 0)
    finally:
        adapter.close()


@pytest.mark.parametrize(("path", "near"), [("alvie.py", "alive.py"), ("shop/dead.py", "dead.py"), ("nothing/like/it", "")])
def test_a_path_that_the_graph_does_not_hold_is_not_free_of_dead_code(tmp_path, path, near):
    adapter = _build_mixed_graph(tmp_path / "graph.db", files=True)
    said = f"no file of the graph lies under '{path}'" + (f"; did you mean {near}?" if near else "")
    try:
        with pytest.raises(NothingThere) as told:
            dead_code_data(adapter, path)
        reply = format_dead_code(adapter, path, "")
    finally:
        adapter.close()
    assert str(told.value) == said and not isinstance(reply, str) and reply.isError
    assert reply.structuredContent == {"status": "not_found", "path": path} and said in str(reply.content[0])
