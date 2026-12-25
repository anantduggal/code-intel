"""An answer is short unless more is asked for: what each ``include`` tag opens, and the "Next Steps" that can be left out.

All cases read one small graph. What ``include`` adds to ``query``: test_query_reply.py. The tables name every section of an answer, so a tag that opens another section than its own is seen.
"""

from __future__ import annotations

import ast
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.db import GraphStore
from code_intel.graph import KnowledgeGraph
from code_intel.mcp.tools.context import format_context
from code_intel.mcp.tools.coupling import format_coupling
from code_intel.mcp.tools.dead_code import format_dead_code
from code_intel.mcp.tools.detect_changes import format_detect_changes
from code_intel.mcp.tools.impact import format_impact
from code_intel.mcp.tools.query import format_query_results
from code_intel.models import Edge, Node
from search.hybrid import SearchResult

TARGET = "app.py:handle:Function"


@pytest.fixture(scope="module")
def shop(tmp_path_factory: pytest.TempPathFactory) -> GraphStore:
    """``handle`` with something in each section of ``context``, a dependent in each tier of ``impact``, and code of each dead tier."""
    graph = KnowledgeGraph()

    def node(path: str, name: str, kind: NodeKind = NodeKind.FUNCTION, **metadata: Any) -> str:
        graph.add_node(Node(id=f"{path}:{name}:{kind}", name=name, kind=kind, file_path=path, start_line=1, metadata=metadata))
        return f"{path}:{name}:{kind}"

    def edge(source: str, kind: EdgeType, target: str, confidence: float = 1.0) -> None:
        graph.add_edge(Edge(source_id=source, target_id=target, type=kind, confidence=confidence))

    handle, near, far, farther = (node("app.py", name) for name in ("handle", "near", "far", "farther"))
    edge(near, EdgeType.CALLS, handle, 0.9)
    edge(far, EdgeType.CALLS, near, 0.7)
    edge(farther, EdgeType.CALLS, far, 0.3)
    for callee in ("save", "load"):
        edge(handle, EdgeType.CALLS, node("store.py", callee), 0.9)
    edge(handle, EdgeType.STEP_IN_PROCESS, node("processes", "checkout", NodeKind.PROCESS))
    edge(near, EdgeType.STEP_IN_PROCESS, node("processes", "refund", NodeKind.PROCESS))
    orders = node("communities", "orders", NodeKind.COMMUNITY)
    edge(handle, EdgeType.MEMBER_OF, orders)
    edge(node("peers.py", "peer"), EdgeType.MEMBER_OF, orders)
    edge(handle, EdgeType.EXTENDS, node("base.py", "Base", NodeKind.CLASS))
    edge(node("child.py", "Child", NodeKind.CLASS), EdgeType.EXTENDS, handle)
    edge(handle, EdgeType.USES_TYPE, node("types.py", "Request", NodeKind.CLASS))
    node("dead.py", "gone", dead_status="dead", dead_reason="no callers")
    for name in ("perhaps", "possibly"):
        node("maybe.py", name, dead_status="suspected", dead_reason="entry point exemption")

    adapter = GraphStore(tmp_path_factory.mktemp("shop") / "graph.db")
    adapter.init_db()
    adapter.bulk_load(graph)
    return adapter


FOUND = [
    SearchResult(node_id=f"app.py:{name}:Function", score=1.0, bm25_rank=1, semantic_rank=None, text_snippet=f"what {name} does")
    for name in ("handle", "near")
]

ANSWERS: dict[str, tuple[Callable[..., Any], str]] = {
    "context": (lambda shop, **how: format_context(TARGET, shop, "", **how), "Found 1 caller(s)"),
    "impact": (lambda shop, **how: format_impact(TARGET, shop, 3, "", **how), "symbol(s) that use it directly first"),
    "query": (lambda shop, **how: format_query_results(FOUND, None, "", **how), "Pick a symbol"),
    "query, nothing found": (lambda shop, **how: format_query_results([], None, "", **how), "Try a broader search term"),
    "dead_code": (lambda shop, **how: format_dead_code(shop, None, "", **how), "1 confirmed dead symbol(s)"),
    "detect_changes": (lambda shop, **how: format_detect_changes(shop, "/not/there", None, "", **how), "No symbols mapped"),
    "coupling": (lambda shop, **how: format_coupling(shop, "app.py", "", **how), "No coupling data found -- this file"),
}


@pytest.mark.parametrize("tool", ANSWERS)
def test_an_answer_ends_with_its_next_steps_unless_they_are_left_out(shop: GraphStore, tool: str) -> None:
    ask, step = ANSWERS[tool]
    answer, _, steps = ask(shop).partition("## Next Steps")
    assert step in steps
    assert ask(shop, include_hints=False).rstrip() == answer.rstrip()


def opened(answer: str, rows: dict[str, str]) -> set[str]:
    """The sections of which the answer shows a row."""
    return {section for section, row in rows.items() if row in answer}


CONTEXT = {
    "callers": ("Callers: 1", "- near ["),
    "callees": ("Callees: 2", "- save ["),
    "processes": ("Processes: 1", "- checkout"),
    "community": ("Community: orders (1 peers)", "- peer ["),
    "heritage": ("Heritage: 2", "- extended by Child"),
    "types": ("Types: 1", "- Request ["),
}


@pytest.mark.parametrize("include", [None, *([tag] for tag in CONTEXT), ["callers", "heritage"], ["all"], ["unknown"]])
def test_context_opens_the_sections_that_are_asked_for_and_counts_the_others(shop: GraphStore, include: list[str] | None) -> None:
    answer = format_context(TARGET, shop, "", include=include)
    assert answer.startswith("# handle\n") and "app.py:1" in answer
    asked = set(CONTEXT) & set(CONTEXT if include == ["all"] else include or ())
    assert opened(answer, {tag: row for tag, (_, row) in CONTEXT.items()}) == asked
    assert opened(answer, {tag: count for tag, (count, _) in CONTEXT.items()}) == set(CONTEXT) - asked


IMPACT = {
    "uses_it": "- near [",
    "likely_affected": "- far [",
    "may_need_testing": "- farther [",
    "callees": "- save [",
    "processes": "**Affected processes",
}


@pytest.mark.parametrize("include", [None, *([tag] for tag in IMPACT), ["will_break", "processes"], ["uses_it", "processes"], ["all"]])
def test_impact_opens_the_tiers_that_are_asked_for(shop: GraphStore, include: list[str] | None) -> None:
    answer = format_impact(TARGET, shop, 3, "", include=include)
    assert answer.startswith("# Impact Analysis: handle\n")
    assert "**4 symbols affected** -- 2 USE IT DIRECTLY -- 1 LIKELY AFFECTED -- 1 MAY NEED TESTING -- 1 processes impacted" in answer
    assert ("(USE IT DIRECTLY):** refund" if include == ["processes"] else "refund") in answer
    asked = {"uses_it" if tag == "will_break" else tag for tag in include or ()}  # its name before, which agents may still ask for
    assert opened(answer, IMPACT) == (set(IMPACT) if include == ["all"] else asked)


@pytest.mark.parametrize("include", [None, ["confirmed"], ["possibly_dead"], ["all"]])
def test_dead_code_always_lists_what_is_confirmed_and_the_rest_on_request(shop: GraphStore, include: list[str] | None) -> None:
    answer = format_dead_code(shop, None, "", include=include)
    assert isinstance(answer, str)  # and no error for an argument
    assert "1 confirmed in 1 files" in answer
    rest = {"listed"} if include in (["possibly_dead"], ["all"]) else {"counted"}
    assert opened(answer, {"gone": "- L1 `gone`", "listed": "- L1 `perhaps`", "counted": "_2 possibly dead ("}) == {"gone", *rest}


def test_the_tools_that_are_switched_on_describe_themselves_at_length() -> None:
    """The core tools carry short descriptions instead: test_tool_surface.py."""
    examples = {
        "query": "authentication",
        "detect_changes": "HEAD~3",
        "diff_impact": "HEAD~3",
        "dead_code": "app/api/",
        "coupling": "auth.py",
    }
    source = Path(__file__).parents[1] / "explorer" / "app.py"
    told = {
        node.name: ast.get_docstring(node) or ""
        for node in ast.walk(ast.parse(source.read_text()))
        if isinstance(node, ast.AsyncFunctionDef) and node.name in examples
    }
    lacking = {
        tool: [part for part in ("Args:", "Output:", "Related:", "include_hints", example) if part not in told.get(tool, "")]
        for tool, example in examples.items()
    }
    assert not any(lacking.values()), lacking
