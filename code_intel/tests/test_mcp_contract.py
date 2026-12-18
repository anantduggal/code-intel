"""Every core tool answers in plain text, or fails with isError and a status an agent can branch on."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from mcp.types import CallToolResult

from code_intel.tests.mcp_fixture import build_mcp_db, release_databases  # noqa: F401

pytestmark = pytest.mark.usefixtures("release_databases")


@pytest.fixture()
def mcp(tmp_path: Path, monkeypatch):
    from code_intel.explorer.app import create_mcp_server

    monkeypatch.delenv("CODE_INTEL_TOOLS", raising=False)
    return create_mcp_server(build_mcp_db(tmp_path))


def _call(mcp, name: str, **args) -> tuple[bool, dict, str]:
    """(is_error, structured content, text) of one tool call, through the low-level handler a client hits."""
    out = asyncio.run(mcp.call_tool(name, args))
    if isinstance(out, CallToolResult):
        return out.isError, out.structuredContent or {}, "".join(c.text for c in out.content)
    content = out[0] if isinstance(out, tuple) else out
    return False, {}, "".join(getattr(c, "text", "") for c in content)


VALID = [
    ("search", {"query": "apply_discount"}),
    ("search", {"query": "zzqx_marker_no_such_string"}),  # zero results is an answer, not an error
    ("callers", {"symbol": "checkout"}),
    ("context", {"symbol": "shop/cart.py:apply_discount:Function"}),
    ("impact", {"symbol": "apply_discount"}),
    ("cypher", {"query": "MATCH (n:CodeNode) RETURN n.name ORDER BY n.name LIMIT 3"}),
]


@pytest.mark.parametrize(("tool", "args"), VALID)
def test_valid_calls_answer(mcp, tool, args):
    is_error, _, text = _call(mcp, tool, **args)
    assert not is_error and text


@pytest.mark.parametrize("tool", ["callers", "context", "impact"])
def test_an_unknown_symbol_is_not_found(mcp, tool):
    is_error, data, text = _call(mcp, tool, symbol="no_such_symbol_anywhere")
    assert is_error and data["status"] == "not_found" and "search" in text


@pytest.mark.parametrize("tool", ["callers", "context", "impact"])
def test_an_ambiguous_name_returns_its_candidates(mcp, tool):
    is_error, data, _ = _call(mcp, tool, symbol="save")
    assert is_error and data["status"] == "ambiguous_id"
    assert data["total_candidates"] == 2
    assert set(data["candidates"]) == {"shop/cart.py:Cart.save:Method", "shop/orders.py:Order.save:Method"}


def test_a_write_or_file_query_is_rejected(mcp):
    for q in ("MATCH (n:CodeNode) SET n.name = 'x'", "LOAD FROM '/etc/hosts' RETURN *"):
        is_error, data, _ = _call(mcp, "cypher", query=q)
        assert is_error and data["status"] == "rejected" and data["reason"]


def test_a_broken_query_is_bad_input(mcp):
    is_error, data, _ = _call(mcp, "cypher", query="MATCH (n:NoSuchTable) RETURN n")
    assert is_error and data["status"] == "bad_input"


def test_filters_and_huge_queries_are_answered(mcp):
    assert not _call(mcp, "search", query="cart", kinds=["Class"])[0]
    assert not _call(mcp, "search", query="x" * 20000)[0]
    assert _call(mcp, "callers", symbol="x" * 20000)[1]["status"] == "not_found"


def test_search_without_an_index_says_index_missing(tmp_path, monkeypatch):
    from code_intel.explorer.app import create_mcp_server

    db = build_mcp_db(tmp_path)
    for f in db.parent.glob("bm25_*"):
        if f.is_dir():
            for g in f.iterdir():
                g.unlink()
            f.rmdir()
        else:
            f.unlink()
    monkeypatch.delenv("CODE_INTEL_TOOLS", raising=False)
    is_error, data, _ = _call(create_mcp_server(db), "search", query="apply_discount")
    assert is_error and data["status"] == "index_missing"


def test_core_tools_have_no_output_schema(mcp):
    for tool in asyncio.run(mcp.list_tools()):
        assert tool.outputSchema is None, tool.name
    json.dumps([t.model_dump(by_alias=True, exclude_none=True) for t in asyncio.run(mcp.list_tools())])


@pytest.mark.parametrize("tool", ["detect_changes", "diff_impact"])
def test_a_bad_git_ref_is_bad_ref_and_a_folder_with_no_repository_says_so(tmp_path, monkeypatch, tool):
    from code_intel.explorer.app import create_mcp_server

    monkeypatch.setenv("CODE_INTEL_TOOLS", "all")
    mcp = create_mcp_server(build_mcp_db(tmp_path))  # not a git repo: no ref resolves
    is_error, data, text = _call(mcp, tool, ref="--output=x.txt")  # refused before git sees it
    assert is_error and data["status"] == "bad_ref" and data["ref"] == "--output=x.txt" and "Bad ref" in text
    is_error, data, text = _call(mcp, tool, ref="no-such-branch")  # the folder, not the ref, is what is wrong
    assert is_error and data["status"] == "no_repository" and "No git repository" in text and "Bad ref" not in text


def test_the_schema_resource_states_the_contract(mcp):
    from code_intel.mcp.envelope import CONTRACT_VERSION, Status

    text = "".join(c.content for c in asyncio.run(mcp.read_resource("repo://schema")))
    first = text.splitlines()[0]
    assert first.startswith(f"contract: {CONTRACT_VERSION} ") and all(s.value in first for s in Status)
