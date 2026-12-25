"""The review's graph tools (``code-intel review --graph-tools``): the MCP server's names and arguments, read-only
answers from the review's own report, history up to the base only, capped replies, and a relay codex starts that
serves the allowed tools and logs each draw."""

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
    "def total(items):\n    if not items:\n        raise ValueError('empty')\n    return sum(items)\n\n\n"
    "def helper():\n    return 1\n\n\ndef fresh():\n    return total([1])\n"
)
API = "from shop.cart import total\n\n\ndef checkout(items):\n    return total(items)\n"
REPORT = "from shop.cart import total\n\n\ndef summary(items):\n    return total(items) * 2\n"
WEB = "from shop.api import checkout\n\n\ndef handle(request):\n    return checkout(request)\n"
TEST = "from shop.api import checkout\n\n\ndef test_checkout():\n    assert checkout([1]) == 1\n"
OTHER_HELPER = "def helper():\n    return 2\n"


@pytest.fixture
def change(git_repo):
    """A shop whose history pairs cart.py with api.py; the change (HEAD) edits cart.py, adds fresh() and sibling.py."""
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
    repo.write("shop/cart.py", HEAD_CART)
    repo.write("shop/sibling.py", "X = 1\n")
    repo.commit("an empty cart raises")
    report = review(repo.path, "HEAD~1..HEAD")
    assert report.context is not None
    return repo, report


def test_callers_names_every_caller_with_its_file_and_line(change):
    _repo, report = change
    text = gt.callers(report.context.hix, "total")
    assert "shop/api.py:checkout:Function  (shop/api.py:4)" in text
    assert "shop/report.py:summary:Function  (shop/report.py:4)" in text
    assert text.splitlines()[0].startswith("shop/cart.py:total:Function") and ": 3 callers" in text.splitlines()[0]


def test_a_name_that_names_several_symbols_lists_them_and_asks_for_one_id(change):
    _repo, report = change
    ix = report.context.hix
    text = gt.callers(ix, "helper")
    assert "names 2 symbols" in text and "shop/cart.py:helper:Function" in text and "shop/other.py:helper:Function" in text
    assert gt.callers(ix, "shop/other.py:helper:Function").startswith("shop/other.py:helper:Function")  # an id is exact
    assert "No symbol named `nowhere`" in gt.callers(ix, "nowhere")


def test_an_owner_is_matched_as_a_whole_name_and_never_by_its_ending(git_repo):
    repo = git_repo()
    repo.write("a.py", "class WishCart:\n    def total(self):\n        return 0\n")
    repo.commit("a wish list alone")
    repo.write("b.py", "class Cart:\n    def total(self):\n        return 1\n")
    repo.commit("and a cart")
    report = review(repo.path, "HEAD~1..HEAD")
    assert gt.resolve(report.context.hix, "Cart.total") == ("b.py:Cart.total:Method", "")
    assert gt.resolve(report.context.bix, "Cart.total", "base")[0] is None  # only WishCart has one there


def test_a_name_that_is_not_a_symbol_says_to_search_the_files_for_it(change):
    repo, report = change
    ix = report.context.hix
    for tool in (gt.callers, gt.context, gt.impact):
        text = tool(ix, "user_id")  # a column, a field or a key: the graph holds no such symbol
        assert text.startswith("No symbol named `user_id` in the change's head.")
        assert "is not a symbol: search the files for it." in text
    member = gt.callers(ix, "total.items")  # the owner is known, so the reply says where to read it
    assert "`total` is shop/cart.py:total:Function  (shop/cart.py:1), and it defines no symbol named `items`." in member
    in_base = gt.why(report.context.bix, repo.path, report.base_sha, "helper")  # two in the base: not "new"
    assert "names 2 symbols" in in_base and "new in this change" not in in_base


def test_context_shows_the_code_and_the_callers_and_callees(change):
    _repo, report = change
    text = gt.context(report.context.hix, "checkout")
    assert text.splitlines()[0] == "shop/api.py:checkout:Function  (shop/api.py:4)"
    assert "    | def checkout(items):" in text
    assert "callers (2):" in text and "shop/web.py:handle:Function" in text
    assert "callees (1):" in text and "shop/cart.py:total:Function" in text


def test_impact_walks_dependents_up_and_callees_down_to_the_depth_asked(change):
    _repo, report = change
    ix = report.context.hix
    up = gt.impact(ix, "total", max_depth=1)
    assert "dependents within 1" in up and "handle" not in up
    two = gt.impact(ix, "total", max_depth=2)
    assert "2  shop/web.py:handle:Function" in two and "2  test tests/test_api.py:test_checkout:Function" in two
    assert "within 3" in gt.impact(ix, "total", max_depth=9)  # never deeper than MAX_DEPTH
    down = gt.impact(ix, "handle", max_depth=2, direction="callees")
    assert "calls 2 symbols within 2" in down
    assert "1  shop/api.py:checkout:Function" in down and "2  shop/cart.py:total:Function" in down
    assert "    | def total(items):" in down  # with code
    both = gt.impact(ix, "checkout", max_depth=1, direction="both")
    assert "dependents within 1" in both and "calls 1 symbols within 1" in both
    assert "direction is callers, callees or both" in gt.impact(ix, "total", direction="down")


def test_history_is_read_up_to_the_base_only_never_the_change_or_later(change):
    repo, report = change
    base = report.base_sha
    together = gt.coupling(repo.path, base, "shop/cart.py")
    assert "shop/api.py" in together and "changed in 2 commits" in together
    assert "sibling.py" not in together  # it changed with cart.py only in the change itself
    history = gt.why(report.context.bix, repo.path, base, "total")
    assert "cart and api" in history and "an empty cart raises" not in history
    assert "new in this change" in gt.why(report.context.bix, repo.path, base, "fresh")
    assert "No commit touched `shop/sibling.py`" in gt.coupling(repo.path, base, "shop/sibling.py")


def test_a_reply_is_capped_and_says_how_much_it_left_out():
    text = gt.capped([f"line {n}" for n in range(100)], "head")
    assert text.splitlines()[0] == "head" and text.splitlines()[-1] == f"... {100 - gt.MAX_LINES} more"
    assert len(gt.capped(["x" * 1000] * 10)) <= gt.MAX_CHARS + 20


def test_a_call_by_name_takes_the_servers_arguments_and_answers_bad_calls_with_text(change):
    repo, report = change
    assert gt.answer(report, repo.path, "callers", {"symbol": "total"}) == gt.callers(report.context.hix, "total")
    impact = gt.answer(report, repo.path, "impact", {"symbol": "total", "max_depth": 2, "include": ["all"]})
    assert impact.startswith("shop/cart.py:total:Function")
    assert "shop/api.py" in gt.answer(report, repo.path, "coupling", {"file_path": "shop/cart.py", "scope": None})
    assert gt.answer(report, repo.path, "build", {}).startswith("No tool `build`")
    assert "could not answer" in gt.answer(report, repo.path, "callers", {"name": "total"})
    assert gt.answer(report, repo.path, "review_context", {})  # the flags, or where to start without review_context


def test_every_allowed_tool_says_when_to_call_it_and_the_note_says_review_context_is_above():
    assert set(gt.DESCRIPTIONS) == set(gt.TOOLS)
    assert all("call it" in gt.DESCRIPTIONS[t].lower() for t in gt.TOOLS)
    assert "Worked example" in gt.INSTRUCTIONS and 'callers("total")' in gt.INSTRUCTIONS
    # its answer is in the prompt: no text still tells the model to fetch it first
    assert "already in this prompt" in gt.GRAPH_NOTE and "UNVERIFIED" in gt.GRAPH_NOTE
    for text in (gt.GRAPH_NOTE, gt.INSTRUCTIONS, *gt.DESCRIPTIONS.values()):
        assert "FIRST" not in text and "Call review_context first" not in text


def test_codex_gets_one_server_with_the_allow_list_and_a_draw_tag(change, tmp_path):
    repo, report = change
    tools = gt.GraphTools(report, repo.path)
    tools.folder = tmp_path  # the paths only: no server needed
    overrides = dict(o.split("=", 1) for o in tools.overrides(3))
    key = f"mcp_servers.{gt.SERVER}"
    keys = ("command", "args", "env", "enabled_tools", "default_tools_approval_mode", "required", "startup_timeout_sec", "tool_timeout_sec")
    assert set(overrides) == {f"{key}.{k}" for k in keys}
    assert json.loads(overrides[f"{key}.enabled_tools"]) == list(gt.TOOLS)
    assert json.loads(overrides[f"{key}.default_tools_approval_mode"]) == "approve"  # codex exec cannot ask: never rejected
    args = json.loads(overrides[f"{key}.args"])
    assert args[:4] == ["-P", "-m", "code_intel.review.graph_tools", "relay"] and args[args.index("--draw") + 1] == "3"
    assert json.loads(overrides[f"{key}.command"]) == sys.executable


def test_every_relay_tool_is_marked_read_only(tmp_path):
    import asyncio

    server = gt.relay(str(tmp_path / "s"), str(tmp_path / "calls.log"), 1)
    listed = asyncio.run(server.list_tools())
    assert sorted(t.name for t in listed) == sorted(gt.TOOLS)
    for tool in listed:
        hints = tool.annotations
        assert hints is not None and hints.readOnlyHint and not hints.destructiveHint and not hints.openWorldHint, tool.name


async def _relay_session(sock: str, log: str, draw: int, calls: list[tuple[str, dict]]):
    """Start the relay as codex does (a stdio MCP server), list its tools and make *calls*."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from mcp.types import TextContent

    args = ["-P", "-m", "code_intel.review.graph_tools", "relay", "--socket", sock, "--log", log, "--draw", str(draw)]
    async with stdio_client(StdioServerParameters(command=sys.executable, args=args)) as (r, w):
        async with ClientSession(r, w) as s:
            init = await s.initialize()
            listed = sorted(t.name for t in (await s.list_tools()).tools)
            results = [await s.call_tool(name, a) for name, a in calls]
            replies = [c.text for r in results for c in r.content if isinstance(c, TextContent)]
            return init.instructions, listed, replies


def test_the_relay_offers_only_the_allowed_tools_and_logs_its_start_and_each_timed_call_by_draw(change, tmp_path):
    repo, report = change
    tools = gt.GraphTools(report, repo.path)
    tools.folder = tmp_path  # no socket behind it: the relay itself, end to end
    calls = [("callers", {"symbol": "total"}), ("impact", {"symbol": "x", "direction": "callees"})]
    instructions, listed, replies = asyncio.run(_relay_session(str(tools.socket), str(tools.log), 4, calls))
    assert listed == sorted(gt.TOOLS) and "Worked example" in (instructions or "")
    assert all(r.startswith("The graph is not reachable") for r in replies)
    asyncio.run(_relay_session(str(tools.socket), str(tools.log), 5, [("context", {"symbol": "helper"})]))
    four, five = tools.draw(4), tools.draw(5)
    assert four["started"] and four["calls"] == {"callers": 1, "impact": 1} and len(four["ms"]["callers"]) == 1
    assert five["started"] and five["calls"] == {"context": 1}  # draws count apart
    assert (four["first"], five["first"]) == ("callers", "context")  # the first call, in the order made
    assert tools.draw(99) == {"started": False, "calls": {}, "ms": {}, "first": None, "sites": []}  # never came up


def test_the_stats_count_draws_that_never_called_and_draws_that_did_not_start_with_review_context(change, tmp_path):
    repo, report = change
    tools = gt.GraphTools(report, repo.path)
    tools.folder = tmp_path
    tools.log.write_text(
        "1 started\n1 call review_context 3.0\n1 call callers 1.0\n"  # as asked
        "2 started\n2 call context 2.0\n2 call review_context 4.0\n"  # review_context, but not first
        "3 started\n"  # came up, never called: not asked again, its prompt had review_context's answer
    )
    for draw in (1, 2, 3):
        tools.record(draw)
    stats = tools.stats()
    assert stats["graph_tool_first"] == ["review_context", "context", None]
    assert (stats["graph_tools_idle"], stats["graph_tools_not_first"]) == (1, 1) and "graph_tools_reprompts" not in stats


def test_the_review_side_answers_a_forwarded_call_and_keeps_the_sites_it_showed_by_draw(change):
    repo, report = change
    tools = gt.GraphTools(report, repo.path)
    out = io.BytesIO()
    gt.serve_one(tools, io.BytesIO(b'{"tool": "callers", "args": {"symbol": "total"}, "draw": 7}\n'), out)
    assert json.loads(out.getvalue()) == {"text": gt.callers(report.context.hix, "total")}
    assert {"shop/api.py:4", "shop/report.py:4", "shop/cart.py:1"} <= set(tools.draw(7)["sites"])
    assert tools.draw(8)["sites"] == []


def test_a_site_is_a_line_or_a_range_of_lines():
    text = "proof (shop/report.py:5); code (shop/api.py:1-6); not a site: f(x) (a:b) shop/web.py:4"
    assert gt.sites(text) == {"shop/report.py:5", "shop/api.py:1-6"}


def test_review_context_spends_at_most_its_cap_whatever_a_draw_asks(change, monkeypatch):
    import types

    asked = {}
    fake = types.ModuleType("code_intel.review.review_context")
    fake.build = lambda report, tokens, flag, page: asked.update(tokens=tokens) or "built"  # type: ignore[attr-defined]
    fake.markdown = lambda built: built  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "code_intel.review.review_context", fake)
    import code_intel.review

    # as when the real module was imported earlier in this process: the stand-in must still be the one used
    monkeypatch.setattr(code_intel.review, "review_context", types.ModuleType("imported earlier"), raising=False)
    repo, report = change
    assert gt.answer(report, repo.path, "review_context", {"tokens": 10**6}) == "built"
    assert asked["tokens"] == gt.MAX_REVIEW_CONTEXT_TOKENS
    gt.answer(report, repo.path, "review_context", {"tokens": 500})
    assert asked["tokens"] == 500


def test_the_cli_help_names_the_tools_the_model_gets():
    import click

    from code_intel.review.cli import review_command

    option = next(p for p in review_command.params if isinstance(p, click.Option) and p.name == "graph_tools")
    assert all(tool in (option.help or "") for tool in gt.TOOLS)


def test_through_the_review_socket_the_relay_answers_as_the_review_process_does(change):
    repo, report = change
    tools = gt.GraphTools(report, repo.path)
    try:
        tools.__enter__()
    except PermissionError as exc:  # a sandbox that forbids binding a unix socket (the gate's machine allows it)
        pytest.skip(f"this machine does not allow binding a unix socket: {exc}")
    try:
        draw = tools.next_draw()
        _instructions, _listed, replies = asyncio.run(
            _relay_session(str(tools.socket), str(tools.log), draw, [("callers", {"symbol": "total"})])
        )
        assert replies == [gt.callers(report.context.hix, "total")]
        assert tools.draw(draw)["calls"] == {"callers": 1} and "shop/api.py:4" in tools.draw(draw)["sites"]
    finally:
        tools.__exit__(None, None, None)
    assert not tools.socket.exists()  # the private folder is gone with the review


def test_the_private_folder_goes_where_the_jail_says(change, monkeypatch):
    import shutil
    import tempfile
    from pathlib import Path

    repo, report = change
    try:  # short: pytest's own tmp_path can be too long for a socket path
        jail = Path(tempfile.mkdtemp(prefix="gt", dir="/tmp"))
    except PermissionError as exc:
        pytest.skip(f"this machine does not allow writing /tmp: {exc}")
    monkeypatch.setenv(gt.DIR_ENV, str(jail))
    tools = gt.GraphTools(report, repo.path)
    try:
        try:
            tools.__enter__()
        except PermissionError as exc:
            pytest.skip(f"this machine does not allow binding a unix socket: {exc}")
        try:
            assert tools.socket.parent.parent == jail and tools.socket.parent.name.startswith("ci-gt-")
        finally:
            tools.__exit__(None, None, None)
    finally:
        shutil.rmtree(jail, ignore_errors=True)


def test_a_jail_folder_too_long_for_a_socket_is_refused_not_left(change, tmp_path, monkeypatch):
    repo, report = change
    deep = tmp_path / ("d" * 120)
    deep.mkdir()
    monkeypatch.setenv(gt.DIR_ENV, str(deep))
    with pytest.raises(ValueError, match=gt.DIR_ENV):
        gt.GraphTools(report, repo.path).__enter__()
    assert list(deep.iterdir()) == []  # nothing left behind, and no folder made outside the jail's


def test_a_relay_whose_review_has_gone_says_the_graph_is_unreachable(tmp_path):
    assert "The graph is not reachable" in gt._ask(str(tmp_path / "gone"), 1, "callers", {"symbol": "total"})
