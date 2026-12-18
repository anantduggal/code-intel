"""The places a change's review context flags go first in the MCP server's replies (CODE_INTEL_REVIEW_CONTEXT)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from code_intel.mcp.flagged import DIVIDER, ENV, TOP, Flagged
from code_intel.tests.mcp_fixture import build_mcp_db, release_databases  # noqa: F401
from search.symbols import SymbolEntry, SymbolIndex

pytestmark = pytest.mark.usefixtures("release_databases")

#: f2 flags apply_discount (shop/cart.py:10-14) and a call site inside checkout (shop/checkout.py:3-7), 4 lines below
#: checkout's first line; f1 flags a place no reply here names.
CTX = {
    "flags": [
        {
            "id": "f2",
            "rule": "contract-change",
            "rank": 2,
            "path": "shop/cart.py",
            "line": 12,
            "proof": [{"path": "shop/checkout.py", "line": 7}],
        },
        {"id": "f1", "rule": "removed-still-referenced", "rank": 1, "path": "shop/orders.py", "line": 50, "proof": []},
    ]
}


def _text(mcp, tool: str, **args) -> str:
    out = asyncio.run(mcp.call_tool(tool, args))
    content = out[0] if isinstance(out, tuple) else out
    return "".join(getattr(c, "text", "") for c in content)


def test_a_reply_puts_the_flagged_places_it_names_first_and_marks_them(tmp_path: Path, monkeypatch):
    from code_intel.explorer.app import create_mcp_server

    db = build_mcp_db(tmp_path)
    monkeypatch.delenv(ENV, raising=False)
    plain = _text(create_mcp_server(db), "callers", symbol="apply_discount")
    rc = tmp_path / "rc.json"
    rc.write_text(json.dumps(CTX))
    monkeypatch.setenv(ENV, str(rc))
    answer = _text(create_mcp_server(db), "callers", symbol="apply_discount")
    head, divider, body = answer.partition(f"\n\n{DIVIDER}\n\n")
    assert divider and head.splitlines()[0].startswith("## FLAGGED PLACES in this reply")
    assert head.splitlines()[1:] == [  # apply_discount by its own flag; checkout by the call site inside it
        "FLAG 1. Callers of apply_discount [shop/cart.py:10]: 1  [f2] contract-change",
        "FLAG 2. checkout [shop/checkout.py:3] (Function)  [f2] contract-change",
    ]
    assert body.replace("  FLAG [f2] contract-change", "") == plain  # the reply as before, those lines marked
    rc.write_text(json.dumps({"flags": [CTX["flags"][1]]}))
    assert _text(create_mcp_server(db), "callers", symbol="apply_discount") == plain  # names no flagged place


def test_places_are_listed_by_flag_rank_at_most_top_and_matched_near_a_site_or_by_their_symbol():
    symbols = SymbolIndex([SymbolEntry("a.py:f:Function", "f", "f", "Function", "a.py", 20, 40, "be", False)])
    flags = [{"id": f"x{n}", "rule": "r", "rank": n, "path": "b.py", "line": 100 + 10 * n, "proof": []} for n in range(1, 12)]
    flags.append({"id": "top", "rule": "r", "rank": 0, "path": "a.py", "line": 35, "proof": []})
    f = Flagged({"flags": flags}, symbols)
    assert [x.id for x in f.flags_at("a.py", 20)] == ["top"]  # f's first line: line 35 is inside f
    assert [x.id for x in f.flags_at("b.py", 112)] == ["x1"] and f.flags_at("b.py", 113) == []  # within 2 lines
    reply = "\n".join([*(f"{n}. g{n} [b.py:{100 + 10 * n}]" for n in range(1, 12)), "f [a.py:20] (Function)"])
    rows = f.mark(reply).split(f"\n\n{DIVIDER}\n\n")[0].splitlines()[1:]
    assert len(rows) == TOP and rows[0] == "FLAG 1. f [a.py:20] (Function)  [top] r" and rows[1].startswith("FLAG 2. g1 ")


def test_without_a_review_context_or_with_a_bad_one_nothing_is_marked(tmp_path: Path):
    assert Flagged.load(env={}) is None
    bad = tmp_path / "rc.json"
    bad.write_text("not json")
    assert Flagged.load(env={ENV: str(bad)}) is None and Flagged.load(env={ENV: str(tmp_path / "none.json")}) is None


def _full_flag(fid: str, rank: int, items: int) -> dict:
    """A flag as ``code-intel review-context --all`` writes it: its proof and every context item."""
    context = [
        {"kind": "caller", "path": f"shop/c{n}.py", "line": 3, "end_line": 4, "symbol": "", "in_pr": False, "why": "w", "code": f"code {n}"}
        for n in range(items)
    ]
    return {
        "id": fid,
        "rule": "contract-change",
        "kind": "contract",
        "severity": "warning",
        "title": f"title {fid}",
        "rank": rank,
        "path": "shop/cart.py",
        "line": 12,
        "proof": [{"path": "shop/checkout.py", "line": 7, "in_pr": False, "note": "calls it", "snippet": ""}],
        "context": context,
        "more": {"remaining": 0, "tools": []},
    }


def test_given_a_review_context_the_server_answers_review_context_from_it_with_every_page(tmp_path: Path, monkeypatch):
    from code_intel.explorer.app import create_mcp_server
    from code_intel.review.review_context import PAGE, answer_from, markdown

    def names(mcp) -> set[str]:
        return {t.name for t in asyncio.run(mcp.list_tools())}

    db = build_mcp_db(tmp_path)
    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.delenv("CODE_INTEL_TOOLS", raising=False)  # the default surface, the five core tools
    assert "review_context" not in names(create_mcp_server(db))
    full = {"flags": [_full_flag("f1", 1, PAGE + 2), _full_flag("f2", 2, 1)], "budget": {"every": True}, "notes": []}
    rc = tmp_path / "rc.json"
    rc.write_text(json.dumps(full))
    monkeypatch.setenv(ENV, str(rc))
    mcp = create_mcp_server(db)
    assert "review_context" in names(mcp)  # served with a review context, whatever the surface
    assert _text(mcp, "review_context") == markdown(answer_from(full))
    page2 = _text(mcp, "review_context", flag="f1", page=2)
    assert f"code {PAGE}" in page2 and "code 0" not in page2  # the items past the first page
    assert _text(mcp, "review_context", flag="nope").startswith("No flag `nope` on this change. Its flags, by rank: f1, f2")
    rc.write_text(json.dumps(full | {"budget": {}}))  # written without --all: its first page only
    partial = create_mcp_server(db)
    assert "is not in this server's review context" in _text(partial, "review_context", flag="f1", page=2)
    assert "### [f1]" in _text(partial, "review_context", flag="f1")
