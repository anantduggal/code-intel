"""eval/review/mcp_places.py: every place code-intel's MCP replies showed a reviewing model, one neutral row per place,
for the blind noise audit of code-intel's answers. The replies are the real ones: the MCP server's tools on the shop
fixture, and the review's own graph tools on a two-commit repo."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from code_intel.tests.mcp_fixture import build_mcp_db
from eval.review import mcp_places as mp
from eval.review.draw_valid import Call

pytestmark = pytest.mark.measuring


def _reply(mcp, tool: str, **args) -> str:
    out = asyncio.run(mcp.call_tool(tool, args))
    content = getattr(out, "content", None) or (out[0] if isinstance(out, tuple) else out)
    return "".join(getattr(c, "text", "") for c in content)


def _places(tool: str, args: dict, text: str) -> list[tuple]:
    return [(p.section, p.path, p.line, p.text) for p in mp.reply_places(Call("mcp", tool, args, True, text, "completed"))]


def test_each_server_tools_places_carry_the_facts_its_reply_states_in_neutral_words(tmp_path: Path, monkeypatch):
    from code_intel.explorer.app import create_mcp_server

    monkeypatch.delenv("CODE_INTEL_REVIEW_CONTEXT", raising=False)
    mcp = create_mcp_server(build_mcp_db(tmp_path))
    ask = {"query": "apply discount code"}
    assert _places("search", ask, _reply(mcp, "search", **ask)) == [
        (
            "results",
            "shop/cart.py",
            10,
            "apply_discount (Function, shop/cart.py:10) matches a search for 'apply discount code'; "
            "it contains the words apply, discount, code.",
        ),
    ]
    sym = {"symbol": "apply_discount"}
    defined = ("definition", "shop/cart.py", 10, "apply_discount (shop/cart.py:10) is where `apply_discount` is defined.")
    assert _places("callers", sym, _reply(mcp, "callers", **sym)) == [
        defined,
        ("callers", "shop/checkout.py", 3, "checkout (Function, shop/checkout.py:3) calls `apply_discount`."),
    ]
    assert _places("context", sym, _reply(mcp, "context", **sym)) == [
        ("definition", "shop/cart.py", 10, "apply_discount (Function, shop/cart.py:10) is where `apply_discount` is defined."),
        ("callers", "shop/checkout.py", 3, "checkout (shop/checkout.py:3) calls `apply_discount`."),
    ]
    assert _places("impact", sym, _reply(mcp, "impact", **sym)) == [  # rows under a file heading; the tests line
        defined,
        (
            "dependents",
            "shop/checkout.py",
            3,
            "checkout (shop/checkout.py:3) depends on `apply_discount` (direct caller); a change to `apply_discount` will break it.",
        ),
        (
            "dependents",
            "shop/checkout.py",
            20,
            "quick_checkout (shop/checkout.py:20) depends on `apply_discount` (2 hops); a change to `apply_discount` likely affects it.",
        ),
        ("tests", "tests/test_checkout.py", None, "tests/test_checkout.py holds tests that exercise `apply_discount`."),
        (
            "dependents",
            "tests/test_checkout.py",
            5,
            "test_checkout (tests/test_checkout.py:5) depends on `apply_discount` (2 hops); a change to `apply_discount` likely affects it.",
        ),
    ]
    down = {"symbol": "checkout", "direction": "callees"}
    assert _places("impact", down, _reply(mcp, "impact", **down))[1:] == [
        ("callees", "shop/cart.py", 10, "`checkout` reaches apply_discount (shop/cart.py:10) through its calls, 1 call(s) away."),
    ]
    for _section, _path, _line, text in _places("impact", sym, _reply(mcp, "impact", **sym)):
        assert "code-intel" not in text and "impact" not in text and "score" not in text  # no tool, heading or score


def test_of_a_user_with_its_code_and_of_a_line_that_no_link_explains_the_place_is_taken(git_repo):
    from code_intel.explorer.app import create_mcp_server
    from code_intel.tests.differential import build

    repo = git_repo("shop")
    repo.write("cart.py", "def total(items):\n    return sum(items)\n")
    repo.write(
        "api.py", "from cart import total\n\n\ndef checkout(items, box):\n    note(total(items), 'see a.py:7')\n    box.total('b.py:8')\n"
    )
    repo.commit("cart")
    build(repo.path, repo.path / ".code-intel" / "graph.db", incremental=False)
    sym = {"symbol": "total"}
    said = _reply(create_mcp_server(repo.path / ".code-intel" / "graph.db", repo_path=repo.path), "callers", **sym)
    assert _places("callers", sym, said) == [
        ("definition", "cart.py", 1, "total (cart.py:1) is where `total` is defined."),
        ("callers", "api.py", 4, "checkout (Function, api.py:4) calls `total`."),
        ("named", "api.py", 6, "api.py:6 has the name `total`, and no link says what is meant."),
    ]


def test_the_review_graph_tools_places_name_the_subject_once_and_every_row_with_its_relation(git_repo):
    from code_intel.review.engine import review
    from code_intel.review.graph_tools import answer

    repo = git_repo("shop")
    repo.write("shop/__init__.py", "")
    repo.write("shop/cart.py", "def total(items):\n    return sum(items)\n")
    repo.write("shop/api.py", "from shop.cart import total\n\n\ndef checkout(items):\n    return total(items) + 1\n")
    repo.commit("cart")
    repo.write("shop/cart.py", "def total(items):\n    if not items:\n        return None\n    return sum(items)\n")
    repo.commit("an empty cart has no total")
    report = review(repo.path, "HEAD~1..HEAD")
    sym = {"symbol": "total"}
    defined = ("definition", "shop/cart.py", 1, "total (Function, shop/cart.py:1) is where `total` is defined.")
    caller = ("callers", "shop/api.py", 4, "checkout (Function, shop/api.py:4) calls `total`.")
    assert _places("callers", sym, answer(report, repo.path, "callers", sym)) == [defined, caller]
    used = ("used-by", "shop/api.py", 4, "checkout (Function, shop/api.py:4) uses `total`.")
    assert _places("context", sym, answer(report, repo.path, "context", sym)) == [defined, used]  # its code is skipped
    both = {"symbol": "total", "direction": "both"}
    assert _places("impact", both, answer(report, repo.path, "impact", both)) == [
        defined,
        ("dependents", "shop/api.py", None, "api.py (File, shop/api.py) depends on `total` (1 step(s) away)."),
        ("dependents", "shop/api.py", 4, "checkout (Function, shop/api.py:4) depends on `total` (1 step(s) away)."),
        defined,  # the callees part names the subject again: one row, two occurrences
    ]


def test_the_rows_of_the_review_graph_tools_say_a_call_and_another_use_apart():
    said = """shop/cart.py:total:Function  (shop/cart.py:1): 2 callers, 1 that use it otherwise, 1 that may call it
shop/api.py:checkout:Function  (shop/api.py:4)
    5 |     return total(items)
shop/api.py:both:Function  (shop/api.py:8)  calls it, hands it on or reads it
    9 |     return total(sorted(items, key=total))
shop/web.py:table:Variable  (shop/web.py:2)  hands it on or reads it
    2 | table = {"total": total}
shop/pay.py:pay:Function  (shop/pay.py:3) may call it: nothing says what its value is
Its name stands in 1 more lines that the graph has no link for (another thing of that name, or a text):
  (shop/old.py:7)  total = 3   [in close]"""
    assert [(section, path, line) for section, path, line, _ in _places("callers", {"symbol": "total"}, said)] == [
        ("definition", "shop/cart.py", 1),
        ("callers", "shop/api.py", 4),
        ("callers", "shop/api.py", 8),
        ("references", "shop/web.py", 2),
        ("may-call", "shop/pay.py", 3),
        ("named", "shop/old.py", 7),
    ]


CALLERS = "## Callers of apply_discount [shop/cart.py:10]: 1\n\n1. checkout [shop/checkout.py:3] (Function)\n"


def _codex(tool: str, args: dict, text: str, status: str = "completed") -> str:
    item = {"type": "mcp_tool_call", "server": "code_intel", "tool": tool, "arguments": json.dumps(args), "status": status}
    item |= {"result": {"content": [{"type": "text", "text": text}]}} if status == "completed" else {"error": {"message": text}}
    return json.dumps({"type": "item.completed", "item": item})


def test_rows_are_deduped_over_draws_and_strata_count_replies_per_tool(tmp_path: Path):
    events = tmp_path / "events"
    events.mkdir()
    for draw in (1, 2):  # the same reply in both draws: one row each place, two occurrences
        (events / f"{draw:03d}-1.jsonl").write_text(
            "\n".join(
                [
                    _codex("callers", {"symbol": "apply_discount"}, CALLERS),
                    _codex("review_context", {}, "## CODE-INTEL FLAGS: 1 raised ... (shop/cart.py:12)"),  # counted only
                    _codex("context", {"symbol": "nope"}, "no such symbol", status="failed"),
                ]
            )
        )
    stream = tmp_path / "claude.jsonl"  # a Claude Code run: tool_use, then its tool_result
    use = {"type": "tool_use", "id": "t1", "name": "mcp__code_intel__callers", "input": {"symbol": "apply_discount"}}
    result = {"type": "tool_result", "tool_use_id": "t1", "content": [{"type": "text", "text": CALLERS}]}
    stream.write_text(
        json.dumps({"type": "assistant", "message": {"content": [use]}})
        + "\n"
        + json.dumps({"type": "user", "message": {"content": [result]}})
        + "\n"
    )
    manifest = tmp_path / "manifest.jsonl"
    manifest.write_text(
        json.dumps({"case": "c001", "events": str(events)}) + "\n" + json.dumps({"case": "c002", "draw": 1, "stream": str(stream)}) + "\n"
    )
    gold = tmp_path / "gold.json"
    gold.write_text(json.dumps({"c001": ["shop/checkout.py"], "c002": ["shop/other.py"]}))
    out = tmp_path / "out"
    assert mp.main([str(manifest), str(out), "--gold", str(gold)]) == 0
    rows = [json.loads(line) for line in (out / "places.jsonl").read_text().splitlines()]
    caller = next(r for r in rows if r["item"]["case"] == "c001" and r["item"]["line"] == 3)
    assert caller["item"] == {
        "case": "c001",
        "path": "shop/checkout.py",
        "line": 3,
        "side": "RIGHT",
        "text": "checkout (Function, shop/checkout.py:3) calls `apply_discount`.",
    }
    assert caller["key"]["strata"] == ["mcp/callers:callers"] and caller["key"]["rules"] == [] and caller["key"]["span"] is None
    assert [(o["draw"], o["stratum"], o["rank"], o["generator"], o["check"]) for o in caller["key"]["occurrences"]] == [
        (1, "mcp/callers:callers", 1, "mcp", "callers"),
        (2, "mcp/callers:callers", 1, "mcp", "callers"),
    ]
    assert len(rows) == 4  # per case: the subject's place and its caller; review_context and the failure left out
    calls = json.loads((out / "CALLS.json").read_text())
    assert calls == {"replies": {"callers": 3}, "left_out": {"context:failed": 2, "review_context:counted only": 2}}
    strata = json.loads((out / "STRATA.json").read_text())
    assert strata["mcp/callers:callers"] == {"places_per_reply_median": 1, "duplicates_per_reply": 0, "bug_file": [1, 2]}
