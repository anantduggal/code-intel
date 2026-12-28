"""The dead_code tool lists what to delete, with evidence, filters by path / language / kind, and refuses bad input.

Each test pins one complaint about the old tool (2026-12-16): the default output named nothing,
unknown arguments were silently ignored, constants never appeared, and `scope` only knew a frontend/backend pair.
"""

from __future__ import annotations

import asyncio

import pytest
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import CallToolResult, TextContent

from code_intel.constants import NodeKind
from code_intel.db import GraphStore
from code_intel.graph import KnowledgeGraph
from code_intel.mcp.tools.dead_code import dead_code_data, format_dead_code
from code_intel.models import Node
from code_intel.tests.mcp_fixture import build_mcp_db

EVIDENCE = "0 callers; 0 name reads outside its definition; not an entry point; no registry / framework decorator"


def _dead(id_: str, kind: NodeKind, file_path: str, line: int, **meta) -> Node:
    name = id_.split(":")[1].rsplit(".", 1)[-1]
    return Node(
        id=id_,
        name=name,
        kind=kind,
        file_path=file_path,
        start_line=line,
        metadata={
            "dead_status": "dead",
            "dead_reason": "zero callers, no alive classification",
            "dead_detail": "confirmed",
            "dead_evidence": EVIDENCE,
            **meta,
        },
    )


@pytest.fixture()
def adapter(tmp_path):
    graph = KnowledgeGraph()
    for node in (
        _dead("shop/orders.py:_legacy_total:Function", NodeKind.FUNCTION, "shop/orders.py", 12),
        _dead("shop/orders.py:Order._old_tax:Method", NodeKind.METHOD, "shop/orders.py", 40),
        _dead("shop/orders.py:RETRY_LIMIT:Constant", NodeKind.CONSTANT, "shop/orders.py", 3),
        _dead("shop/cart.py:_unused_cart_helper:Function", NodeKind.FUNCTION, "shop/cart.py", 7),
        _dead("web/widget.ts:renderLegacyWidget:Function", NodeKind.FUNCTION, "web/widget.ts", 5),
        _dead("tests/test_orders.py:_make_fixture_order:Function", NodeKind.FUNCTION, "tests/test_orders.py", 9),
        Node(
            id="shop/checkout.py:maybe_unused:Function",
            name="maybe_unused",
            kind=NodeKind.FUNCTION,
            file_path="shop/checkout.py",
            start_line=2,
            metadata={"dead_status": "suspected", "dead_reason": "only reachable through test files", "dead_detail": "test_only"},
        ),
        Node(
            id="shop/checkout.py:checkout:Function",
            name="checkout",
            kind=NodeKind.FUNCTION,
            file_path="shop/checkout.py",
            start_line=20,
            metadata={"dead_status": "alive"},
        ),
    ):
        graph.add_node(node)
    db = GraphStore(tmp_path / "graph.db")
    db.init_db()
    db.bulk_load(graph)
    return db


def test_default_output_names_the_symbols_with_path_line_kind_and_evidence(adapter):
    out = format_dead_code(adapter, None, "", include_hints=False)
    assert isinstance(out, str)  # the success path returns text; bad input returns an error result
    assert out.startswith("# Dead code: 5 confirmed in 3 files")
    # densest file first: orders.py has three dead symbols
    assert out.index("### shop/orders.py (3)") < out.index("### shop/cart.py (1)")
    assert "- L12 `_legacy_total` (Function): 0 callers; 0 name reads" in out
    assert "`RETRY_LIMIT` (Constant)" in out  # constants were left out of the old query
    assert "maybe_unused" not in out and "1 possibly dead" in out
    assert "_make_fixture_order" not in out and "1 dead symbols in test files not listed" in out


@pytest.mark.parametrize(
    ("exported", "reason"),
    [(True, "exported, but no package gives it out"), (False, "not exported"), (None, "not an entry point")],
)
def test_existing_graphs_show_the_symbols_export_mark(tmp_path, exported, reason):
    legacy = EVIDENCE.replace("not an entry point", "not exported, not an entry point")
    graph = KnowledgeGraph()
    graph.add_node(
        _dead(
            "web/widget.ts:widget:Function",
            NodeKind.FUNCTION,
            "web/widget.ts",
            5,
            exported=exported,
            default_export=exported is True,
            dead_evidence=legacy,
        )
    )
    with GraphStore(tmp_path / "graph.db") as db:
        db.init_db()
        db.bulk_load(graph)
        answer = dead_code_data(db)["confirmed"]
    assert [row["dead_evidence"] for row in answer] == [EVIDENCE.replace("not an entry point", reason)]


def test_language_kind_and_path_filters(adapter):
    assert [s["name"] for s in dead_code_data(adapter, language="typescript")["confirmed"]] == ["renderLegacyWidget"]
    assert [s["name"] for s in dead_code_data(adapter, kind="constant")["confirmed"]] == ["RETRY_LIMIT"]
    assert {s["name"] for s in dead_code_data(adapter, "shop/cart")["confirmed"]} == {"_unused_cart_helper"}
    assert "_make_fixture_order" in {s["name"] for s in dead_code_data(adapter, include_tests=True)["confirmed"]}


def test_legacy_scope_is_an_alias_for_language(adapter):
    be = {s["name"] for s in dead_code_data(adapter, scope="be")["confirmed"]}
    assert be == {"_legacy_total", "_old_tax", "RETRY_LIMIT", "_unused_cart_helper"}
    out = format_dead_code(adapter, None, "", include_hints=False, scope="fe")
    assert isinstance(out, str)  # the success path returns text; bad input returns an error result
    assert "renderLegacyWidget" in out and "_legacy_total" not in out and "deprecated: use language=" in out


@pytest.mark.parametrize(
    "kwargs, needle",
    [
        ({"include": ["everything"]}, "Unknown include tag 'everything'"),
        ({"language": "cobol"}, "language 'cobol' is not one of"),
        ({"kind": "module"}, "kind 'module' is not one of"),
        ({"scope": "mobile"}, "scope 'mobile' is not one of"),
        ({"limit": 0}, "limit must be >= 1"),
    ],
)
def test_bad_values_are_bad_input_errors(adapter, kwargs, needle):
    out = format_dead_code(adapter, None, "", **kwargs)
    assert isinstance(out, CallToolResult) and out.isError
    assert out.structuredContent is not None and out.structuredContent["status"] == "bad_input"
    first = out.content[0]
    assert isinstance(first, TextContent) and needle in first.text


def test_limit_counts_the_rest(adapter):
    out = format_dead_code(adapter, None, "", include_hints=False, limit=2)
    assert isinstance(out, str)  # the success path returns text; bad input returns an error result
    assert out.count("\n- L") == 2 and "... 3 more in" in out


def test_possibly_dead_tier_is_listed_on_request_with_its_detail(adapter):
    out = format_dead_code(adapter, None, "", include_hints=False, include=["possibly_dead"])
    assert isinstance(out, str)  # the success path returns text; bad input returns an error result
    assert "## Possibly dead (1)" in out and "`maybe_unused` (Function) [test_only]" in out


def test_the_mcp_tool_rejects_an_unknown_argument(tmp_path, monkeypatch):
    """A misspelt argument used to be dropped and the call answered as if it had not been passed."""
    from code_intel.explorer.app import create_mcp_server

    monkeypatch.setenv("CODE_INTEL_TOOLS", "core,dead_code")
    mcp = create_mcp_server(build_mcp_db(tmp_path))
    with pytest.raises(ToolError, match="paths"):
        asyncio.run(mcp.call_tool("dead_code", {"paths": "shop/"}))
    tools = {t.name: t for t in asyncio.run(mcp.list_tools())}
    assert tools["dead_code"].inputSchema.get("additionalProperties") is False
    out = asyncio.run(mcp.call_tool("dead_code", {"path": "shop/", "language": "python"}))
    text = "".join(getattr(c, "text", "") for c in (out[0] if isinstance(out, tuple) else out))
    assert text.startswith("# Dead code (path `shop/`; language python):")
