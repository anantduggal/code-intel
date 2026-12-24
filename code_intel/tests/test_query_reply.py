"""What ``include`` adds to a ``query`` answer: the ranks of each hit, and the processes that the hits belong to."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.db import GraphStore
from code_intel.explorer import app
from code_intel.graph import KnowledgeGraph
from code_intel.mcp.tools.query import format_query_results
from code_intel.models import Edge, Node
from search.build import write_search_indexes
from search.hybrid import SearchResult
from search.text_repr import generate_text_representations


def _hit(node_id: str, place: int) -> SearchResult:
    return SearchResult(node_id, 1.0 / place, bm25_rank=place, semantic_rank=place + 10, text_snippet=f"about {node_id.split(':')[1]}")


PAY, FORM, LOG, MENU = (
    _hit(node_id, place)
    for place, node_id in enumerate(
        ("app/pay.py:pay:Function", "frontend/form.ts:form:Function", "app/log.py:log:Function", "frontend/menu.ts:menu:Function"), 1
    )
)


def _rows(answer: str) -> list[str]:
    """The headings and hits of an answer, each hit as its place and its name."""
    found = re.findall(r"^(#{2,3} .+?)(?: \(\d.*)?$|^(\d+\.|-) \W*(\w+) \[", answer.split("## Next Steps")[0], re.M)
    return [heading or f"{place} {name}" for heading, place, name in found]


@pytest.mark.parametrize("include", [["rank_detail"], ["snippets", "rank_detail"], ["all"], ["snippets"], None])
def test_each_hit_says_why_it_stands_where_it_does_when_the_ranks_are_asked_for(include: list[str] | None) -> None:
    answer = format_query_results([PAY, LOG], {}, "", include=include)
    asked = include is not None and include != ["snippets"]
    assert ("(BM25: #1, Semantic: #11)" in answer, "(BM25: #3, Semantic: #13)" in answer) == (asked, asked)
    assert ("about pay" in answer) == (include not in (None, ["rank_detail"]))
    assert _rows(answer)[1:] == (["- pay", "- log"] if include == ["snippets"] else ["1. pay", "2. log"])


ONE, TWO = [PAY, LOG], [PAY, FORM, LOG, MENU]


@pytest.mark.parametrize("include", [None, ["snippets"], ["process_groups"], ["all"]])
@pytest.mark.parametrize(
    ("hits", "listed", "grouped"),
    [
        (ONE, ["1. pay", "2. log"], ["### `Checkout`", "1. pay", "### Other Results", "2. log"]),
        (
            TWO,
            ["## Backend", "1. pay", "3. log", "## Frontend", "2. form", "4. menu"],
            [
                *("## Backend", "### `Checkout`", "1. pay", "### Other Results", "3. log"),
                *("## Frontend", "### `Checkout`", "2. form", "### Other Results", "4. menu"),
            ],
        ),
    ],
    ids=["one repository", "two"],
)
def test_the_hits_stand_by_process_exactly_where_that_is_asked_for_and_only_then_it_is_said(
    hits: list[SearchResult], listed: list[str], grouped: list[str], include: list[str] | None
) -> None:
    asked = include in (["process_groups"], ["all"])
    groups = {"Checkout": [hit for hit in (PAY, FORM) if hit in hits], "_ungrouped": [hit for hit in (LOG, MENU) if hit in hits]}
    answer = format_query_results(hits, groups, "", include=include)
    rows = [re.sub(r"^\d+\.", "-", row) for row in listed] if include == ["snippets"] else grouped if asked else listed
    assert _rows(answer)[1:] == rows
    assert ("Results are grouped by process" in answer) == asked


def test_a_hit_stands_once_in_each_of_its_processes() -> None:
    answer = format_query_results(ONE, {"Refund": [LOG, PAY, PAY], "Checkout": [PAY]}, "", include=["process_groups"])
    assert _rows(answer)[1:] == ["### `Checkout`", "1. pay", "### `Refund`", "1. pay", "2. log"]


def test_a_process_of_which_the_scope_leaves_no_hit_is_not_named() -> None:
    groups = {"Checkout": [PAY], "Navigation": [MENU], "_ungrouped": [LOG]}
    answer = format_query_results(TWO, groups, "", include=["process_groups"], scope="be")
    assert _rows(answer)[1:] == ["### `Checkout`", "1. pay", "### Other Results", "2. log"]


@pytest.mark.parametrize(
    ("groups", "said"),
    [
        ({}, "No result belongs to a process."),
        ({"Navigation": [MENU]}, "No result belongs to a process."),
        (None, "The processes of these results could not be read."),
    ],
)
def test_who_asks_for_processes_that_no_hit_has_is_told_so(groups: dict[str, list[SearchResult]] | None, said: str) -> None:
    answer = format_query_results(ONE, groups, "", include=["process_groups"])
    assert said in answer and _rows(answer)[1:] == ["1. pay", "2. log"] and "grouped by process" not in answer
    assert said not in format_query_results(ONE, groups, "")


def test_the_server_asks_the_graph_for_processes_only_when_the_agent_does(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    graph = KnowledgeGraph()
    pay, form = (Node(id=hit.node_id, name="pay_order", kind=NodeKind.FUNCTION, file_path=hit.node_id.split(":")[0]) for hit in (PAY, FORM))
    checkout = Node(id="process:checkout", name="Checkout", kind=NodeKind.PROCESS, file_path="app/pay.py")
    for node in (pay, form, checkout):
        graph.add_node(node)
    for node in (pay, form):
        graph.add_edge(Edge(source_id=node.id, target_id=checkout.id, type=EdgeType.STEP_IN_PROCESS))
    write_search_indexes(graph, tmp_path, generate_text_representations(graph))
    with GraphStore(tmp_path / "graph.db") as store:
        store.init_db()
        store.bulk_load(graph)
    monkeypatch.setenv("CODE_INTEL_TOOLS", "core,query")
    asked: list[int] = []
    build = app._build_process_groups
    monkeypatch.setattr(app, "_build_process_groups", lambda results, graph: asked.append(len(results)) or build(results, graph))
    server = app.create_mcp_server(tmp_path / "graph.db")

    def answer(**how: list[str]) -> str:
        reply = asyncio.run(server.call_tool("query", {"query": "pay_order", "mode": "bm25", "kinds": ["Function"], **how}))
        return "".join(getattr(part, "text", "") for part in (reply[0] if isinstance(reply, tuple) else reply))

    assert "pay_order" in answer() and "grouped by process" not in answer() and asked == []
    assert answer(include=["process_groups"]).count("### `Checkout`") == 2 and asked == [2]
