"""What the ``feature_flag`` tool answers, on a scripted graph: each matching flag with the FE and BE symbols it gates,
what the gated FE components render, its dead signals, and what a failed query does to the reply.

The graph is a fake that answers the tool's three queries (flags, GATES, RENDERS) from a table, or fails them, and
records what it was asked. The tool is taken from its registration, as the MCP server takes it.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import pytest

from code_intel.mcp.tools.feature_flag import register_feature_flag_tool

FLAGS, GATES, RENDERS = "flags", "gates", "renders"
QUERY_OF = (("flag.kind", FLAGS), ("'GATES'", GATES), ("'RENDERS'", RENDERS))


class Graph:
    """Answers each query from ``answers[name]``: rows, an exception to raise, or a dict from the asked id to rows."""

    def __init__(self, **answers: Any) -> None:
        self.answers = answers
        self.asked: list[tuple[str, dict[str, Any]]] = []

    def query(self, cypher: str, params: dict[str, Any]) -> list[tuple[Any, ...]]:
        name = next(query for text, query in QUERY_OF if text in cypher)
        self.asked.append((name, params))
        answer = self.answers.get(name, [])
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, dict):  # per flag: keyed by the flag id asked about
            answer = answer.get(params.get("fid"), [])
        return list(answer)


def ask(graph: Graph, header: str = "", **arguments: Any) -> str:
    captured = {}

    class Server:
        def tool(self):
            def keep(fn):
                captured["tool"] = fn
                return fn

            return keep

    register_feature_flag_tool(Server(), graph, header)  # pyright: ignore[reportArgumentType]
    return asyncio.run(captured["tool"](**arguments))


def meta(**fields: Any) -> str:
    return json.dumps(fields)


def gate(gated_id: str, name: str, kind: str, repo: str | None, gate_type: str = "if", **extra: Any) -> tuple[Any, ...]:
    return (gated_id, name, kind, f"{repo or 'x'}/{name}.ts", 3, repo, meta(gate_type=gate_type, **extra))


CHECKOUT = ("f1", "checkout-v2", meta(schema_type="variant", possible_values=["control", "v2"]))


def test_a_flag_shows_what_it_gates_on_each_side_and_what_the_gated_components_render() -> None:
    graph = Graph(
        flags=[CHECKOUT],
        gates=[
            gate("c1", "CheckoutPage", "Component", "fe", "variant", variant="v2"),
            gate("u1", "formatPrice", "Function", "fe"),
            gate("b1", "charge", "Function", "be", "kill"),
            gate("b2", "refund", "Method", None),  # no repo: the BE side
        ],
        renders=[("c1", "PaymentForm", "Component"), ("c1", "Summary", "Component")],
    )
    reply = ask(graph, key="checkout-v2", include_hints=False)
    assert reply.split("\n") == [
        "## Feature Flag: checkout-v2",
        "**Type:** DEFAULT_VARIANTS (control | v2)",
        "**Status:** Active on both FE and BE",
        "",
        "### Frontend (2 gated components)",
        "- CheckoutPage [fe/CheckoutPage.ts:3] (gate: variant='v2') -> renders PaymentForm, Summary",
        "- formatPrice [fe/formatPrice.ts:3] (gate: if)",
        "",
        "### Backend (2 gated functions)",
        "- charge [be/charge.ts:3] (gate: kill)",
        "- refund [x/refund.ts:3] (gate: if)",
        "",
        "### Dead flag signals",
        "- None (exists on both FE and BE)",
    ]
    assert graph.asked == [(FLAGS, {"key_match": "checkout-v2"}), (GATES, {"fid": "f1"}), (RENDERS, {"gated_ids": ["c1"]})]


def test_only_fe_components_and_hooks_are_asked_what_they_render() -> None:
    graph = Graph(flags=[CHECKOUT], gates=[gate("h1", "useCheckout", "Hook", "fe"), gate("c9", "Cart", "Component", "be")])
    ask(graph, key="checkout-v2")
    assert graph.asked[-1] == (RENDERS, {"gated_ids": ["h1"]})
    graph = Graph(flags=[CHECKOUT], gates=[gate("u1", "formatPrice", "Function", "fe")])
    ask(graph, key="checkout-v2")
    assert [name for name, _ in graph.asked] == [FLAGS, GATES]  # nothing to ask


def test_a_flag_missing_on_one_side_says_so_and_the_hints_point_at_it() -> None:
    graph = Graph(flags=[("f2", "old-paywall", meta(fe_missing=True))])
    reply = ask(graph, key="old-paywall")
    assert "**Status:** BE only (not in FE)" in reply
    assert "### Dead flag signals\n- Flag exists in BE but not in FE (not in FE)" in reply
    assert "### Frontend" not in reply and "### Backend" not in reply  # nothing gated: no sections
    assert "## Next Steps" in reply


@pytest.mark.parametrize("missing", ["fe_missing", "be_missing"])
def test_a_flag_missing_on_either_side_is_a_dead_signal_for_the_hints(missing: str) -> None:
    dead = ask(Graph(flags=[("f2", "old-paywall", meta(**{missing: True}))]), key="old-paywall")
    assert "- Dead flag signal detected -- consider cleanup" in dead
    alive = ask(Graph(flags=[("f2", "paywall", meta())]), key="paywall")
    assert "Dead flag signal detected" not in alive


def test_metadata_that_is_not_json_reads_as_none() -> None:
    reply = ask(Graph(flags=[("f3", "legacy", "not json")]), key="legacy", include_hints=False)
    assert reply.split("\n")[:3] == ["## Feature Flag: legacy", "**Type:** UNKNOWN", "**Status:** Active on both FE and BE"]


def test_each_matching_flag_gets_its_own_section_at_most_twenty() -> None:
    flags = [(f"f{i}", f"pay-{i}", meta()) for i in range(25)]
    graph = Graph(flags=flags)
    reply = ask(graph, "stale\n", key="pay-*", include_hints=False)
    assert reply.startswith("stale\n\n## Feature Flag: pay-0\n")  # the header is its own part of the reply
    assert reply.count("## Feature Flag: ") == 20
    assert [params["fid"] for name, params in graph.asked if name == GATES] == [f"f{i}" for i in range(20)]
    assert graph.asked[0] == (FLAGS, {"key_match": "pay-"})


def test_gates_are_asked_per_flag() -> None:
    graph = Graph(
        flags=[CHECKOUT, ("f2", "paywall", meta())],
        gates={"f1": [gate("b1", "charge", "Function", "be")], "f2": [gate("b2", "lock", "Function", "be")]},
    )
    reply = ask(graph, key="*", include_hints=False)
    assert reply.index("- charge [") < reply.index("## Feature Flag: paywall") < reply.index("- lock [")
    assert graph.asked == [(FLAGS, {"key_match": ""}), (GATES, {"fid": "f1"}), (GATES, {"fid": "f2"})]


@pytest.mark.parametrize(
    ("gates", "present", "absent"),
    [
        ([gate("c1", "Cart", "Component", "fe")], ["Run context on a gated component", "Run api_surface"], ["No gated symbols"]),
        ([gate("b1", "charge", "Function", "be")], ["Run api_surface"], ["Run context on a gated component", "No gated symbols"]),
        ([], ["No gated symbols found"], ["Run api_surface", "Multiple flags"]),
    ],
)
def test_the_hints_follow_what_the_flag_gates(gates: list[Any], present: list[str], absent: list[str]) -> None:
    reply = ask(Graph(flags=[CHECKOUT], gates=gates), key="checkout-v2")
    hints = reply[reply.index("## Next Steps") :]
    assert all(text in hints for text in present) and not any(text in hints for text in absent)


def test_a_flag_marked_missing_on_both_sides_reads_as_missing_in_fe() -> None:
    reply = ask(Graph(flags=[("f2", "orphan", meta(fe_missing=True, be_missing=True))]), key="orphan")
    assert "**Status:** BE only (not in FE)" in reply
    assert "- Flag exists in BE but not in FE (not in FE)" in reply


def test_no_matching_flag_and_a_failed_flag_query_are_one_line_replies(caplog: pytest.LogCaptureFixture) -> None:
    assert ask(Graph(), "stale\n", key="nope") == "stale\nNo feature flags found matching 'nope'."
    with caplog.at_level(logging.ERROR, logger="code_intel.mcp.tools.feature_flag"):
        reply = ask(Graph(flags=RuntimeError("database closed")), "stale\n", key="nope")
    assert reply == "stale\nError: Failed to query feature flags for key 'nope'."
    assert [r.getMessage() for r in caplog.records] == ["Failed to query feature flags for key=nope"]


def test_a_failed_gates_or_renders_query_is_logged_and_the_flag_is_still_shown(caplog: pytest.LogCaptureFixture) -> None:
    down = RuntimeError("database closed")
    with caplog.at_level(logging.ERROR, logger="code_intel.mcp.tools.feature_flag"):
        no_gates = ask(Graph(flags=[CHECKOUT], gates=down), key="checkout-v2", include_hints=False)
        no_renders = ask(
            Graph(flags=[CHECKOUT], gates=[gate("c1", "CheckoutPage", "Component", "fe")], renders=down),
            key="checkout-v2",
            include_hints=False,
        )
    assert no_gates.startswith("## Feature Flag: checkout-v2") and "### Frontend" not in no_gates
    assert "- CheckoutPage [fe/CheckoutPage.ts:3] (gate: if)\n" in no_renders  # no "-> renders"
    assert [r.getMessage() for r in caplog.records] == [
        "Failed to query GATES edges for flag=f1",
        "Failed to query RENDERS edges for gated components",
    ]


def test_a_renders_query_that_breaks_partway_keeps_what_it_read() -> None:
    graph = Graph(
        flags=[CHECKOUT],
        gates=[gate("c1", "CheckoutPage", "Component", "fe")],
        renders=[("c1", "PaymentForm", "Component"), ("half a row",)],
    )
    assert "-> renders PaymentForm" in ask(graph, key="checkout-v2")


def test_the_hints_follow_include_hints() -> None:
    graph = Graph(flags=[CHECKOUT, ("f2", "paywall", meta())])
    assert "## Next Steps" in ask(graph, key="*")
    assert "## Next Steps" not in ask(graph, key="*", include_hints=False)
