"""The diff_impact reply, whole: its title, summary line, sections and blank lines, on a real graph with git replaced.

Two changed functions, ``load`` (a.py) and ``save`` (b.py). ``main`` (app.py) calls both, ``save`` with low
confidence, and is a step of the ``startup`` process. ``render`` (frontend/ui.ts) calls ``load``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.db import GraphStore
from code_intel.graph import KnowledgeGraph
from code_intel.mcp.scope import ScopeType
from code_intel.mcp.tools import diff_impact
from code_intel.mcp.tools.diff_impact import format_diff_impact
from code_intel.models import Edge, Node
from code_intel.tests.graph_fixture import whole_files


def _function(graph: KnowledgeGraph, path: str, name: str, line: int) -> str:
    node_id = f"{path}:{name}:Function"
    graph.add_node(Node(id=node_id, name=name, kind=NodeKind.FUNCTION, file_path=path, start_line=line))
    return node_id


def _load(graph: KnowledgeGraph, tmp_path: Path) -> GraphStore:
    adapter = GraphStore(tmp_path / "db")
    adapter.init_db()
    adapter.bulk_load(graph)
    return adapter


@pytest.fixture
def two_changes(tmp_path: Path) -> GraphStore:
    graph = KnowledgeGraph()
    load, save = _function(graph, "a.py", "load", 1), _function(graph, "b.py", "save", 1)
    main, render = _function(graph, "app.py", "main", 10), _function(graph, "frontend/ui.ts", "render", 5)
    for source, target, confidence in [(main, load, 0.9), (main, save, 0.5), (render, load, 0.9)]:
        graph.add_edge(Edge(source_id=source, target_id=target, type=EdgeType.CALLS, confidence=confidence))
    graph.add_node(Node(id="processes:startup:Process", name="startup", kind=NodeKind.PROCESS, file_path="processes"))
    graph.add_edge(Edge(source_id=main, target_id="processes:startup:Process", type=EdgeType.STEP_IN_PROCESS, confidence=1.0))
    return _load(graph, tmp_path)


def reply(
    adapter: GraphStore,
    monkeypatch: pytest.MonkeyPatch,
    changed: list[str],
    include: list[str] | None = None,
    scope: ScopeType = None,
) -> str:
    monkeypatch.setattr(diff_impact, "_get_changed_files", lambda repo, ref: list(changed))
    monkeypatch.setattr(diff_impact, "read_change", lambda graph, repo, ref: whole_files(graph, changed))
    return format_diff_impact(adapter, "/repo", "HEAD~1", 3, "", include_hints=False, include=include, scope=scope)


def test_all_names_each_affected_symbol_once_and_counts_them_for_each_change(two_changes, monkeypatch):
    # main is reached from both changes: merged, it keeps its most severe tier (from load).
    assert reply(two_changes, monkeypatch, ["a.py", "b.py"], include=["all"]) == (
        "# Diff Impact (2 changed symbols)\n\n"
        "**2 symbols affected** -- 2 USE IT DIRECTLY -- 1 processes impacted\n\n"
        "## USE IT DIRECTLY (2), may behave differently\n\n"
        "- main [app.py:10] (depth: 1, path_confidence: 0.90)\n"
        "- render [frontend/ui.ts:5] (depth: 1, path_confidence: 0.90)\n\n"
        "**Affected processes (USE IT DIRECTLY):** startup\n\n"
        "## Per-Symbol Breakdown\n\n"
        "### load [a.py:1]: 2 affected (2 USE IT DIRECTLY)\n\n"
        "### save [b.py:1]: 1 affected (1 LIKELY AFFECTED)\n\n"
        "What one of them reaches: `impact(symbol=NAME)`.\n"
    )


def test_a_scope_filters_the_merged_summary_but_not_each_changes_own_counts(two_changes, monkeypatch):
    # render is in the frontend: "be" drops it from the summary, while load's own line still counts it.
    assert reply(two_changes, monkeypatch, ["a.py", "b.py"], include=["per_symbol"], scope="be") == (
        "# Diff Impact (2 changed symbols)\n\n"
        "**1 symbols affected** -- 1 USE IT DIRECTLY -- 1 processes impacted\n\n"
        "## Per-Symbol Breakdown\n\n"
        "### load [a.py:1]: 2 affected (2 USE IT DIRECTLY)\n\n"
        "### save [b.py:1]: 1 affected (1 LIKELY AFFECTED)\n\n"
        "What one of them reaches: `impact(symbol=NAME)`.\n"
    )


def test_every_change_is_followed_however_many_there_are(tmp_path, monkeypatch):
    graph = KnowledgeGraph()
    for i in range(200):
        _function(graph, "many.py", f"f{i:03d}", i + 1)
        for n in range(2 if i < 199 else 1):  # the last one is the least called
            _function(graph, f"user{n}.py", f"use_{i:03d}", i + 1)
            graph.add_edge(Edge(f"user{n}.py:use_{i:03d}:Function", f"many.py:f{i:03d}:Function", EdgeType.CALLS, 1.0))
    text = reply(_load(graph, tmp_path), monkeypatch, ["many.py"], include=["summary"])
    assert text.startswith("# Diff Impact (200 changed symbols)\n\n**399 symbols affected** -- 399 USE IT DIRECTLY")
    assert "use_199 [user0.py:200]" in text


def test_the_whole_answer_does_not_grow_with_what_the_changes_share(tmp_path, monkeypatch):
    """50 changed functions that all reach the same 100 symbols: each of those has one line, not 50."""
    graph = KnowledgeGraph()
    _function(graph, "all.py", "entry", 1)
    for i in range(50):
        _function(graph, "many.py", f"f{i}", i + 1)
        graph.add_edge(Edge("all.py:entry:Function", f"many.py:f{i}:Function", EdgeType.CALLS, 1.0))
    for i in range(99):
        _function(graph, "users.py", f"user{i}", i + 1)
        graph.add_edge(Edge(f"users.py:user{i}:Function", "all.py:entry:Function", EdgeType.CALLS, 1.0))
    text = reply(_load(graph, tmp_path), monkeypatch, ["many.py"], include=["all"])
    assert "**100 symbols affected**" in text
    assert text.count("- user7 [users.py:8]") == 1
    assert len(text.splitlines()) < 300
