"""The review's graph tools (``code-intel review --graph-tools``): read-only answers from the review's own index, history
up to the base only, capped replies, and a relay codex starts that serves the allowed tools and logs each draw."""

from __future__ import annotations

import asyncio
import io
import json
import sys

import pytest

from code_intel.review import graph_tools as gt
from code_intel.review.engine import review

BASE_CART = "def total(items):\n    return sum(items)\n\n\ndef helper():\n    return 1\n"
HEAD_CART = (
    "def total(items):\n    if not items:\n        raise ValueError('empty')\n    return sum(items)\n\n\ndef helper():\n    return 1\n"
)
API = "from shop.cart import total\n\n\ndef checkout(items):\n    return total(items)\n"
REPORT = "from shop.cart import total\n\n\ndef summary(items):\n    return total(items) * 2\n"
WEB = "from shop.api import checkout\n\n\ndef handle(request):\n    return checkout(request)\n"
TEST = "from shop.api import checkout\n\n\ndef test_checkout():\n    assert checkout([1]) == 1\n"
OTHER_HELPER = "def helper():\n    return 2\n"


@pytest.fixture
def change(git_repo):
    """A shop whose history pairs cart.py with api.py; the change (HEAD) touches cart.py with a new file, sibling.py."""
    repo = git_repo("shop")
    repo.write("shop/__init__.py", "")
    repo.write("shop/cart.py", BASE_CART)
    repo.write("shop/api.py", API)
    repo.commit("cart and api")
    repo.write("shop/cart.py", BASE_CART + "\n")
    repo.write("shop/api.py", API + "\n")
    repo.commit("cart and api again")
    repo.write("shop/report.py", REPORT)
    repo.write("shop/web.py", WEB)
    repo.write("shop/other.py", OTHER_HELPER)
    repo.write("tests/test_api.py", TEST)
    repo.commit("report, web, other and a test")
    base = repo.head()
    repo.write("shop/cart.py", HEAD_CART)
    repo.write("shop/sibling.py", "X = 1\n")
    repo.commit("an empty cart raises")
    report = review(repo.path, "HEAD~1..HEAD")
    assert report.context is not None
    return repo, report.context.hix, base


def test_callers_names_every_caller_with_its_file_and_line(change):
    _repo, ix, _base = change
    text = gt.callers(ix, "total")
    assert "shop/api.py:checkout:Function  (shop/api.py:4)" in text
    assert "shop/report.py:summary:Function  (shop/report.py:4)" in text
    assert text.splitlines()[0].startswith("shop/cart.py:total:Function") and ": 2 " in text.splitlines()[0]


def test_a_name_that_names_several_symbols_lists_them_and_asks_for_one_id(change):
    _repo, ix, _base = change
    text = gt.callers(ix, "helper")
    assert "names 2 symbols" in text and "shop/cart.py:helper:Function" in text and "shop/other.py:helper:Function" in text
    assert gt.callers(ix, "shop/other.py:helper:Function").startswith("shop/other.py:helper:Function")  # an id is exact
    assert "No symbol named `nowhere`" in gt.callers(ix, "nowhere")


def test_references_and_callees_follow_the_edges_both_ways(change):
    _repo, ix, _base = change
    assert "shop/cart.py:total:Function" in gt.callees(ix, "checkout")
    refs = gt.references(ix, "checkout")
    assert "shop/web.py:handle:Function" in refs and "tests/test_api.py:test_checkout:Function" in refs


def test_impact_walks_callers_to_the_depth_asked_and_marks_tests(change):
    _repo, ix, _base = change
    one = gt.impact(ix, "total", depth=1)
    assert "reaches 2 callers within 1 calls" in one and "handle" not in one
    two = gt.impact(ix, "total", depth=2)
    assert "2  shop/web.py:handle:Function" in two
    assert "2  test tests/test_api.py:test_checkout:Function" in two and "(1 in tests)" in two
    assert "within 3 calls" in gt.impact(ix, "total", depth=9)  # never deeper than MAX_DEPTH


def test_history_is_read_up_to_the_base_only_never_the_change_or_later(change):
    repo, _ix, base = change
    together = gt.cochange(repo.path, base, "shop/cart.py")
    assert "shop/api.py" in together and "changed in 2 commits" in together
    assert "sibling.py" not in together  # it changed with cart.py only in the change itself
    history = gt.line_history(repo.path, base, "shop/cart.py", 1, 2)
    assert "cart and api" in history and "an empty cart raises" not in history
    assert "No commit touched `shop/sibling.py`" in gt.cochange(repo.path, base, "shop/sibling.py")


def test_a_reply_is_capped_and_says_how_much_it_left_out():
    text = gt.capped([f"line {n}" for n in range(100)], "head")
    assert text.splitlines()[0] == "head" and text.splitlines()[-1] == f"... {100 - gt.MAX_LINES} more"
    assert len(gt.capped(["x" * 1000] * 10)) <= gt.MAX_CHARS + 20


def test_a_call_by_name_answers_a_bad_tool_or_argument_with_text_not_an_error(change):
    repo, ix, base = change
    assert gt.answer(ix, repo.path, base, "callers", {"symbol": "total"}) == gt.callers(ix, "total")
    assert gt.answer(ix, repo.path, base, "build", {}).startswith("No tool `build`")
    assert "could not answer" in gt.answer(ix, repo.path, base, "callers", {"name": "total"})


def test_every_allowed_tool_says_when_to_call_it():
    assert set(gt.DESCRIPTIONS) == set(gt.TOOLS)
    assert all("Call it" in gt.DESCRIPTIONS[t] for t in gt.TOOLS)
    assert "Worked example" in gt.INSTRUCTIONS and 'callers("total")' in gt.INSTRUCTIONS


def test_codex_gets_one_server_with_the_allow_list_and_a_draw_tag(change, tmp_path):
    repo, ix, base = change
    tools = gt.GraphTools(ix, repo.path, base)
    tools.folder = tmp_path  # the paths only: no server needed
    overrides = dict(o.split("=", 1) for o in tools.overrides(3))
    key = f"mcp_servers.{gt.SERVER}"
    keys = ("command", "args", "env", "enabled_tools", "startup_timeout_sec", "tool_timeout_sec")
    assert set(overrides) == {f"{key}.{k}" for k in keys}
    assert json.loads(overrides[f"{key}.enabled_tools"]) == list(gt.TOOLS)
    args = json.loads(overrides[f"{key}.args"])
    assert args[:3] == ["-m", "code_intel.review.graph_tools", "relay"] and args[args.index("--draw") + 1] == "3"
    assert json.loads(overrides[f"{key}.command"]) == sys.executable


async def _relay_session(sock: str, log: str, draw: int, calls: list[tuple[str, dict]]):
    """Start the relay as codex does (a stdio MCP server), list its tools and make *calls*."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from mcp.types import TextContent

    args = ["-m", "code_intel.review.graph_tools", "relay", "--socket", sock, "--log", log, "--draw", str(draw)]
    async with stdio_client(StdioServerParameters(command=sys.executable, args=args)) as (r, w):
        async with ClientSession(r, w) as s:
            init = await s.initialize()
            listed = sorted(t.name for t in (await s.list_tools()).tools)
            results = [await s.call_tool(name, a) for name, a in calls]
            replies = [c.text for r in results for c in r.content if isinstance(c, TextContent)]
            return init.instructions, listed, replies


def test_the_relay_offers_only_the_allowed_tools_and_logs_its_start_and_each_timed_call_by_draw(change, tmp_path):
    repo, ix, base = change
    tools = gt.GraphTools(ix, repo.path, base)
    tools.folder = tmp_path  # no socket behind it: the relay itself, end to end
    instructions, listed, replies = asyncio.run(
        _relay_session(str(tools.socket), str(tools.log), 4, [("callers", {"symbol": "total"}), ("impact", {"symbol": "x"})])
    )
    assert listed == sorted(gt.TOOLS) and "Worked example" in (instructions or "")
    assert all(r.startswith("The graph is not reachable") for r in replies)
    asyncio.run(_relay_session(str(tools.socket), str(tools.log), 5, [("lookup", {"name": "helper"})]))
    four, five = tools.draw(4), tools.draw(5)
    assert four["started"] and four["calls"] == {"callers": 1, "impact": 1} and len(four["ms"]["callers"]) == 1
    assert five["started"] and five["calls"] == {"lookup": 1}  # draws count apart
    assert tools.draw(99) == {"started": False, "calls": {}, "ms": {}}  # a relay that never came up


def test_the_review_side_answers_a_forwarded_call_line_with_the_tools_answer(change):
    repo, ix, base = change
    out = io.BytesIO()
    gt.serve_one(gt.GraphTools(ix, repo.path, base), io.BytesIO(b'{"tool": "callers", "args": {"symbol": "total"}}\n'), out)
    assert json.loads(out.getvalue()) == {"text": gt.callers(ix, "total")}


def test_through_the_review_socket_the_relay_answers_as_the_review_process_does(change):
    repo, ix, base = change
    tools = gt.GraphTools(ix, repo.path, base)
    try:
        tools.__enter__()
    except PermissionError as exc:  # a sandbox that forbids binding a unix socket (the gate's machine allows it)
        pytest.skip(f"this machine does not allow binding a unix socket: {exc}")
    try:
        draw = tools.next_draw()
        _instructions, _listed, replies = asyncio.run(
            _relay_session(str(tools.socket), str(tools.log), draw, [("callers", {"symbol": "total"})])
        )
        assert replies == [gt.callers(ix, "total")]
        assert gt._ask(str(tools.socket), "lookup", {"name": "helper"}) == gt.lookup(ix, "helper")
        assert tools.draw(draw)["calls"] == {"callers": 1}
    finally:
        tools.__exit__(None, None, None)
    assert not tools.socket.exists()  # the private folder is gone with the review


def test_a_relay_whose_review_has_gone_says_the_graph_is_unreachable(tmp_path):
    assert "The graph is not reachable" in gt._ask(str(tmp_path / "gone"), "callers", {"symbol": "total"})


def test_the_private_folder_goes_where_the_jail_says(change, tmp_path, monkeypatch):
    repo, ix, base = change
    monkeypatch.setenv(gt.DIR_ENV, str(tmp_path))
    tools = gt.GraphTools(ix, repo.path, base)
    try:
        tools.__enter__()
    except PermissionError as exc:
        pytest.skip(f"this machine does not allow binding a unix socket: {exc}")
    try:
        assert tools.socket.parent.parent == tmp_path and tools.socket.parent.name.startswith("ci-gt-")
    finally:
        tools.__exit__(None, None, None)
