"""The MCP tool surface: five core tools by default, short trigger-phrase descriptions, names accepted for symbols."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.db import KuzuAdapter
from code_intel.graph import KnowledgeGraph
from code_intel.mcp.surface import CORE_TOOLS, enabled_tools
from code_intel.models import Edge, Node
from search.build import write_search_indexes
from search.text_repr import generate_text_representations

#: Bytes of tools/list + instructions the default surface may use (measured ~5.1 KB; the full surface ~17 KB).
SURFACE_BUDGET_BYTES = 6000


def _fn(path: str, name: str, line: int, kind: NodeKind = NodeKind.FUNCTION, **kw) -> Node:
    return Node(id=f"{path}:{name}:{kind.value}", name=name.split(".")[-1], kind=kind, file_path=path,
                start_line=line, end_line=line + 4, qualified_name=f"{path}:{name}", **kw)


@pytest.fixture()
def db(tmp_path: Path) -> Path:
    g = KnowledgeGraph()
    nodes = [
        _fn("shop/cart.py", "apply_discount", 10, docstring="Apply a discount code to an order total."),
        _fn("shop/checkout.py", "checkout", 3),
        _fn("shop/checkout.py", "quick_checkout", 20),
        _fn("shop/cart.py", "Cart", 30, kind=NodeKind.CLASS),
        _fn("shop/cart.py", "Cart.save", 40, kind=NodeKind.METHOD),
        _fn("shop/orders.py", "Order.save", 12, kind=NodeKind.METHOD),
        _fn("tests/test_checkout.py", "test_checkout", 5, is_test=True),
    ]
    for n in nodes:
        g.add_node(n)
    for src, dst in [("checkout", "apply_discount"), ("quick_checkout", "checkout"), ("test_checkout", "checkout")]:
        s = next(n for n in nodes if n.name == src)
        d = next(n for n in nodes if n.name == dst)
        g.add_edge(Edge(source_id=s.id, target_id=d.id, type=EdgeType.CALLS, confidence=0.95))
    path = tmp_path / "repo" / ".code-intel" / "graph.db"
    path.parent.mkdir(parents=True)
    write_search_indexes(g, path.parent, generate_text_representations(g))
    writer = KuzuAdapter(path)
    writer.init_db()
    writer.bulk_load(g)
    writer._conn.close()
    writer._db.close()
    return path


def _server(db: Path, monkeypatch, tools: str | None = None):
    from code_intel.explorer.app import create_mcp_server

    if tools is None:
        monkeypatch.delenv("CODE_INTEL_TOOLS", raising=False)
    else:
        monkeypatch.setenv("CODE_INTEL_TOOLS", tools)
    return create_mcp_server(db)


def _call(mcp, name: str, **args) -> str:
    out = asyncio.run(mcp.call_tool(name, args))
    return "".join(getattr(c, "text", "") for c in (out[0] if isinstance(out, tuple) else out))


def _surface_bytes(mcp) -> int:
    tools = asyncio.run(mcp.list_tools())
    listing = json.dumps({"tools": [t.model_dump(by_alias=True, exclude_none=True) for t in tools]})
    return len(listing.encode()) + len((mcp.instructions or "").encode())


# -- which tools are served ------------------------------------------------------------------------------------

def test_default_surface_is_the_five_core_tools(db, monkeypatch):
    mcp = _server(db, monkeypatch)
    assert {t.name for t in asyncio.run(mcp.list_tools())} == set(CORE_TOOLS)
    assert mcp.instructions and "who calls X" in mcp.instructions


def test_extras_are_opt_in(db, monkeypatch):
    names = {t.name for t in asyncio.run(_server(db, monkeypatch, "core,dead_code").list_tools())}
    assert names == set(CORE_TOOLS) | {"dead_code"}
    names = {t.name for t in asyncio.run(_server(db, monkeypatch, "all").list_tools())}
    assert {"query", "detect_changes", "diff_impact", "dead_code", "coupling", "feature_flag"} <= names


def test_unknown_tool_names_are_ignored():
    assert enabled_tools({"CODE_INTEL_TOOLS": "search,no_such_tool"}) == {"search"}
    assert enabled_tools({}) == set(CORE_TOOLS)


def test_default_surface_fits_its_budget(db, monkeypatch):
    small = _surface_bytes(_server(db, monkeypatch))
    full = _surface_bytes(_server(db, monkeypatch, "all"))
    assert small <= SURFACE_BUDGET_BYTES
    assert small * 2 < full


# -- descriptions ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("tool", "opening"),
    [
        ("search", "Where is X defined or handled?"),
        ("callers", "Who calls X?"),
        ("impact", "What breaks if I change X?"),
        ("context", "Tell me about X"),
        ("cypher", "Any other question about the code graph"),
    ],
)
def test_descriptions_open_with_the_question_they_answer(db, monkeypatch, tool, opening):
    tools = {t.name: t for t in asyncio.run(_server(db, monkeypatch).list_tools())}
    desc = tools[tool].description or ""
    assert desc.startswith(opening)
    assert len(desc) <= (1200 if tool == "cypher" else 450)  # cypher carries the schema


# -- names resolve -------------------------------------------------------------------------------------------

def test_callers_by_name_lists_direct_callers_with_lines(db, monkeypatch):
    out = _call(_server(db, monkeypatch), "callers", symbol_id="checkout")
    assert "Callers of checkout [shop/checkout.py:3]: 2" in out
    assert "quick_checkout [shop/checkout.py:20]" in out
    assert "test_checkout [tests/test_checkout.py:5]" in out


def test_callers_accepts_full_ids_and_backticked_calls(db, monkeypatch):
    mcp = _server(db, monkeypatch)
    by_id = _call(mcp, "callers", symbol_id="shop/cart.py:apply_discount:Function")
    assert "checkout [shop/checkout.py:3]" in by_id
    assert _call(mcp, "callers", symbol_id="`apply_discount()`") == by_id


def test_an_ambiguous_name_lists_its_candidates(db, monkeypatch):
    out = _call(_server(db, monkeypatch), "callers", symbol_id="save")
    assert "names 2 symbols" in out
    assert "shop/cart.py:Cart.save:Method" in out and "shop/orders.py:Order.save:Method" in out
    assert "Callers of" not in out


def test_an_unknown_name_points_to_search(db, monkeypatch):
    assert "No symbol named `no_such_fn`" in _call(_server(db, monkeypatch), "callers", symbol_id="no_such_fn")


def test_context_and_impact_take_names_and_answer_first(db, monkeypatch):
    mcp = _server(db, monkeypatch)
    ctx = _call(mcp, "context", symbol_id="checkout")
    assert "quick_checkout" in ctx and "apply_discount" in ctx  # callers and callees listed, not just counted
    imp = _call(mcp, "impact", symbol_id="apply_discount")
    assert "checkout" in imp and "quick_checkout" in imp


def test_search_rows_carry_file_and_line(db, monkeypatch):
    out = _call(_server(db, monkeypatch), "search", query="apply_discount")
    assert "apply_discount [shop/cart.py:10]" in out
    assert "Hybrid unavailable" not in out
