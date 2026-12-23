"""What the ``api_surface`` tool answers, on a scripted graph: by URL path or by FE module, which BE endpoints the FE
calls reach, which calls reach none, which endpoints no call reaches, and what a failed query does to the reply.

The graph is a fake that answers each of the tool's six queries from a table (or fails it), and records what it was
asked. The tool is taken from its registration, as the MCP server takes it.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import pytest

from code_intel.constants import UNLISTED_CLIENTS, EdgeType, NodeKind
from code_intel.mcp.tools.api_surface import register_api_surface_tool

ENDPOINTS, CALLERS, PATH_CALLS, MODULE_CALLS, TARGETS = "endpoints", "callers", "path calls", "module calls", "targets"
UNLISTED = "unlisted"
QUERY_OF = (  # a text only that query contains -> the query
    ("LIMIT", ENDPOINTS),
    ("ep.id IN $ep_ids", CALLERS),
    ("CONTAINS $api_path_match", PATH_CALLS),
    ("api.file_path CONTAINS $module", MODULE_CALLS),
    ("api.id IN $api_ids", TARGETS),
    ("f.metadata CONTAINS", UNLISTED),
)
MODULE_FILE = "frontend/packages/app/src/api/modules/invoice.ts"


class Graph:
    def __init__(self, **answers: list[tuple[Any, ...]] | Exception) -> None:
        self.answers = answers
        self.asked: list[tuple[str, dict[str, Any]]] = []
        self.cypher: dict[str, str] = {}

    def query(self, cypher: str, params: dict[str, Any]) -> list[tuple[Any, ...]]:
        name = next(query for text, query in QUERY_OF if text in cypher)
        self.asked.append((name, params))
        self.cypher[name] = cypher
        answer = self.answers.get(name.replace(" ", "_"), [])
        if isinstance(answer, Exception):
            raise answer
        return list(answer)

    def params(self, query: str) -> dict[str, Any]:
        return next(params for name, params in self.asked if name == query)


def ask(graph: Graph, header: str = "", **arguments: Any) -> str:
    captured = {}

    class Server:
        def tool(self):
            def keep(fn):
                captured["tool"] = fn
                return fn

            return keep

    register_api_surface_tool(Server(), graph, header)  # pyright: ignore[reportArgumentType]
    return asyncio.run(captured["tool"](**arguments))


def section(reply: str, title: str) -> list[str]:
    """The lines under ``### title``, up to the next blank line."""
    lines = reply.split("\n")
    start = lines.index(f"### {title}") + 1
    return lines[start : lines.index("", start) if "" in lines[start:] else len(lines)]


# -- by URL path ----------------------------------------------------------------------------------------------------


def test_a_path_pairs_each_endpoint_with_its_fe_callers_and_lists_both_kinds_of_orphan() -> None:
    graph = Graph(
        endpoints=[("ep1", "GET /v1/invoices", "be/api.py", 10), ("ep2", "POST /v1/invoices", "be/api.py", 20)],
        callers=[("c1", "listInvoices", "fe/invoice.ts", 3, "ep1"), ("c2", "loadInvoices", "fe/page.ts", 9, "ep1")],
        path_calls=[("c1", "listInvoices", "fe/invoice.ts", 3), ("c3", "deleteInvoice", "fe/invoice.ts", 12)],
    )
    reply = ask(graph, path="/v1/invoices")
    assert reply.split("\n")[:3] == ["## API Surface: /v1/invoices", "", "### Matched endpoints (2)"]
    assert "**GET /v1/invoices [be/api.py:10]**\n  - FE: listInvoices [fe/invoice.ts:3]\n  - FE: loadInvoices [fe/page.ts:9]" in reply
    assert "**POST /v1/invoices [be/api.py:20]**\n  - (no FE callers)" in reply
    assert section(reply, "Unmatched FE calls") == ["- deleteInvoice [fe/invoice.ts:12]"]
    assert section(reply, "Uncalled BE endpoints") == ["- POST /v1/invoices [be/api.py:20]"]
    assert reply.endswith(  # the next steps name both kinds of orphan found
        "- Unmatched FE calls may indicate missing BE endpoints or URL mismatch\n"
        "- Uncalled BE endpoints may be dead code -- verify with dead_code tool"
    )


def test_the_queries_ask_for_endpoints_api_calls_and_the_edges_between_them() -> None:
    graph = Graph(endpoints=[("ep1", "GET /v1/x", "be/api.py", 10)])
    ask(graph, path="/v1/x")
    assert f"ep.kind = '{NodeKind.ENDPOINT.value}'" in graph.cypher[ENDPOINTS]
    assert graph.cypher[ENDPOINTS].endswith("LIMIT 50")  # at most 50 endpoints
    assert f"r.type = '{EdgeType.CALLS_ENDPOINT.value}'" in graph.cypher[CALLERS]
    assert f"api.kind = '{NodeKind.API_CALL.value}'" in graph.cypher[PATH_CALLS]
    graph = Graph(module_calls=[("c1", "getX", MODULE_FILE, 4)])
    ask(graph, module="invoice", scope="be")
    assert [name for name, _ in graph.asked] == [MODULE_CALLS, TARGETS, UNLISTED]
    assert f"api.kind = '{NodeKind.API_CALL.value}'" in graph.cypher[MODULE_CALLS]
    assert "repo" not in graph.cypher[MODULE_CALLS]  # the scope filters the endpoints, not the module's calls
    assert f"r.type = '{EdgeType.CALLS_ENDPOINT.value}'" in graph.cypher[TARGETS]


def test_trailing_stars_add_nothing_and_the_scope_filters_only_the_endpoints() -> None:
    graph = Graph()
    ask(graph, path="/v1/invoice*", scope="be")  # CONTAINS already matches anywhere in the name
    assert graph.params(ENDPOINTS) == {"path_match": "/v1/invoice", "scope_ep": "be"}
    assert graph.params(PATH_CALLS) == {"api_path_match": "/v1/invoice"}
    assert "repo" not in graph.cypher[PATH_CALLS]  # FE calls are looked for in every repo
    graph = Graph()
    ask(graph, path="**")
    assert graph.params(ENDPOINTS) == {"path_match": ""}  # matches every endpoint name, in every repo


@pytest.mark.parametrize("scope", [None, "everything", "", "cross"])
def test_a_scope_other_than_fe_or_be_filters_nothing(scope: str | None) -> None:
    graph = Graph()
    ask(graph, path="/v1/x", scope=scope)
    assert graph.params(ENDPOINTS) == {"path_match": "/v1/x"}


def test_with_nothing_found_both_orphan_sections_say_none_and_the_hints_suggest_a_broader_question() -> None:
    reply = ask(Graph(), "(graph built 2 days ago)\n", path="/v1/nothing")
    assert reply.startswith("(graph built 2 days ago)\n\n## API Surface: /v1/nothing\n\n### Unmatched FE calls\n- None\n")
    assert "### Matched endpoints" not in reply
    assert section(reply, "Uncalled BE endpoints") == ["- None"]
    assert reply.endswith("- Use cypher for direct graph queries if you know the endpoint structure")
    assert ask(Graph(), path="/v1/nothing", include_hints=False).endswith("### Uncalled BE endpoints\n- None")


# -- by FE module ---------------------------------------------------------------------------------------------------


def test_a_module_lists_each_endpoint_once_in_the_order_its_calls_reach_it() -> None:
    graph = Graph(
        module_calls=[("c1", "listInvoices", MODULE_FILE, 3), ("c2", "getInvoice", MODULE_FILE, 8), ("c3", "legacy", MODULE_FILE, 20)],
        targets=[("c2", "ep2", "GET /v1/invoices/{id}", "be/api.py", 30), ("c1", "ep1", "GET /v1/invoices", "be/api.py", 10),
                 ("c3", "ep2", "GET /v1/invoices/{id}", "be/api.py", 30)],
    )  # fmt: skip
    reply = ask(graph, module="invoice", scope="fe", include_hints=False)
    assert reply.startswith(f"## API Surface: invoice ({MODULE_FILE})\n\n### Matched endpoints (2)\n\n**GET /v1/invoices/{{id}}")
    assert f"**GET /v1/invoices/{{id}} [be/api.py:30]**\n  - FE: getInvoice [{MODULE_FILE}:8]\n  - FE: legacy [{MODULE_FILE}:20]" in reply
    assert section(reply, "Unmatched FE calls") == ["- None"]
    assert section(reply, "Uncalled BE endpoints") == ["- None"]  # a module question starts from the calls
    assert graph.params(MODULE_CALLS) == {"module": "invoice"}
    assert graph.params(TARGETS) == {"api_ids": ["c1", "c2", "c3"], "scope_m": "fe"}


def test_a_module_call_that_reaches_no_endpoint_is_unmatched() -> None:
    graph = Graph(module_calls=[("c1", "listInvoices", MODULE_FILE, 3)])
    reply = ask(graph, module="invoice")
    assert section(reply, "Unmatched FE calls") == [f"- listInvoices [{MODULE_FILE}:3]"]


def test_a_module_question_takes_only_the_files_it_names() -> None:
    graph = Graph(module_calls=[("c1", "a", "web/invoice.ts", 3), ("c2", "b", "web/invoice-old.ts", 4), ("c3", "c", "web/invoice/x.ts", 5)])
    assert section(ask(graph, module="invoice"), "Unmatched FE calls") == ["- a [web/invoice.ts:3]"]


def test_the_endpoint_query_asks_about_the_module_calls_as_returned() -> None:
    call = ("c1", "listInvoices", MODULE_FILE, 3)
    graph = Graph(module_calls=[call, call])
    ask(graph, module="invoice")
    assert graph.params(TARGETS)["api_ids"] == ["c1", "c1"]


def test_a_path_wins_over_a_module_and_neither_is_an_error() -> None:
    graph = Graph()
    assert ask(graph, path="/v1/x", module="invoice").startswith("## API Surface: /v1/x")
    assert [name for name, _ in graph.asked] == [ENDPOINTS, PATH_CALLS, UNLISTED]  # no endpoints: no callers query
    assert ask(Graph(), path="", module="invoice").startswith("## API Surface: invoice (")  # an empty path is none
    assert ask(Graph(), "stale\n") == "stale\nError: Provide at least one of `path` or `module`."


# -- packages that are not known as clients --------------------------------------------------------------------------


def _file(path: str, **calls: int) -> tuple[str, str]:
    return (path, json.dumps({"language": "typescript", UNLISTED_CLIENTS: calls}))


def test_all_packages_not_known_as_clients_share_one_line() -> None:
    graph = Graph(unlisted=[_file("web/b.ts", router=1, rest=1), _file("web/a.ts", router=2)])
    reply = ask(graph, path="/v1/x", include_hints=False)
    assert reply.split("\n")[-2:] == [
        "",
        "Given an address, but not known as HTTP clients, so their calls are not listed here: "
        "`router` (3 calls: web/a.ts and 1 more file), `rest` (1 call: web/b.ts).",
    ]
    many = Graph(unlisted=[_file("web/a.ts", **{f"p{n}": 1 for n in range(8)})])
    assert ask(many, path="/v1/x", include_hints=False).endswith("`p4` (1 call: web/a.ts), and 3 more.")


def test_a_module_question_names_only_the_packages_of_its_files() -> None:
    graph = Graph(unlisted=[_file("web/invoice.ts", router=1), _file("web/cart.ts", rest=4)])
    reply = ask(graph, module="invoice")
    assert "`router` (1 call: web/invoice.ts)." in reply and "rest" not in reply


def test_without_such_a_package_or_without_an_answer_the_line_is_left_out() -> None:
    assert "not known as" not in ask(Graph(), path="/v1/x")
    assert "not known as" not in ask(Graph(unlisted=RuntimeError("database closed")), path="/v1/x")


# -- failed queries -------------------------------------------------------------------------------------------------


def test_the_first_query_failing_is_an_error_reply() -> None:
    down = RuntimeError("database closed")
    assert ask(Graph(endpoints=down), "h\n", path="/v1/x") == "h\nError: Failed to query endpoints for path '/v1/x'."
    assert ask(Graph(module_calls=down), module="invoice") == "Error: Failed to query API calls in module 'invoice'."


def test_each_failed_query_is_logged_with_what_it_was_asking(caplog: pytest.LogCaptureFixture) -> None:
    down = RuntimeError("database closed")
    with caplog.at_level(logging.ERROR, logger="code_intel.mcp.tools.api_surface"):
        ask(Graph(endpoints=down), path="/v1/x")
        ask(Graph(endpoints=[("ep1", "GET /v1/x", "be/api.py", 10)], callers=down, path_calls=down), path="/v1/x")
        ask(Graph(module_calls=down), module="invoice")
        ask(Graph(module_calls=[("c1", "getX", MODULE_FILE, 4)], targets=down), module="invoice")
    assert [(r.getMessage(), r.exc_info is not None) for r in caplog.records] == [
        ("Failed to query endpoints for path=/v1/x", True),
        ("Failed to query FE callers for endpoints", True),
        ("Failed to query unmatched FE API calls", True),
        ("Failed to query API calls in module=invoice", True),
        ("Failed to query CALLS_ENDPOINT targets for module=invoice", True),
    ]


def test_a_later_query_failing_leaves_out_what_it_would_have_added() -> None:
    down = RuntimeError("database closed")
    endpoint = ("ep1", "GET /v1/x", "be/api.py", 10)
    no_callers = ask(Graph(endpoints=[endpoint], callers=down, path_calls=[("c1", "getX", "fe/x.ts", 4)]), path="/v1/x")
    assert section(no_callers, "Unmatched FE calls") == ["- getX [fe/x.ts:4]"]  # with no callers known, nothing reaches
    assert section(no_callers, "Uncalled BE endpoints") == ["- GET /v1/x [be/api.py:10]"]
    no_orphans = ask(Graph(endpoints=[endpoint], path_calls=down), path="/v1/x")
    assert section(no_orphans, "Unmatched FE calls") == ["- None"]
    no_targets = ask(Graph(module_calls=[("c1", "getX", MODULE_FILE, 4)], targets=down), module="invoice")
    assert section(no_targets, "Unmatched FE calls") == [f"- getX [{MODULE_FILE}:4]"]


def test_a_query_that_breaks_partway_keeps_what_it_found_before() -> None:
    broken = ("c9", "half a row")  # unpacking it fails, after the rows before it were read
    endpoint = ("ep1", "GET /v1/x", "be/api.py", 10)
    reply = ask(
        Graph(endpoints=[endpoint], callers=[("c1", "getX", "fe/x.ts", 4, "ep1"), broken],
              path_calls=[("c2", "postX", "fe/y.ts", 6), broken]),
        path="/v1/x",
    )  # fmt: skip
    assert "**GET /v1/x [be/api.py:10]**\n  - FE: getX [fe/x.ts:4]" in reply  # the caller read before the break
    assert section(reply, "Uncalled BE endpoints") == ["- None"]
    assert section(reply, "Unmatched FE calls") == ["- postX [fe/y.ts:6]"]
