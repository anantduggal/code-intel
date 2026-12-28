"""The review's graph tools (``code-intel review --graph-tools``): the MCP server's names and arguments, read-only
answers from the review's own report, history up to the base only, capped replies, and a relay codex starts that
serves the allowed tools and logs each draw."""

from __future__ import annotations

import asyncio
import io
import itertools
import json
import re
import socket
import socketserver
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from code_intel.review import code_of
from code_intel.review import graph_tools as gt
from code_intel.review.engine import review
from code_intel.review.flows import _late_questions, _opened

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
def change(committed_repo):
    """A shop whose history pairs cart.py with api.py; the change (HEAD) edits cart.py, adds fresh() and sibling.py."""
    additions = {"shop/report.py": REPORT, "shop/web.py": WEB, "shop/other.py": OTHER_HELPER, "tests/test_api.py": TEST}
    repo = committed_repo(
        "shop",
        ("cart and api", {"shop/__init__.py": "", "shop/cart.py": BASE_CART, "shop/api.py": API}),
        ("cart and api again", {"shop/cart.py": BASE_CART + "\n", "shop/api.py": API + "\n"}),
        ("report, web, other and a test", additions),
        ("an empty cart raises", {"shop/cart.py": HEAD_CART, "shop/sibling.py": "X = 1\n"}),
    )
    report = review(repo.path, "HEAD~1..HEAD")
    assert report.context is not None
    return repo, report


def test_callers_names_every_caller_with_its_file_and_line(change):
    _repo, report = change
    text = code_of.callers(report.context.hix, "total")
    assert "shop/api.py:checkout:Function  (shop/api.py:4)" in text
    assert "shop/report.py:summary:Function  (shop/report.py:4)" in text
    assert text.splitlines()[0].startswith("shop/cart.py:total:Function") and ": 3 callers" in text.splitlines()[0]


def test_a_name_that_names_several_symbols_lists_them_and_asks_for_one_id(change):
    _repo, report = change
    ix = report.context.hix
    text = code_of.callers(ix, "helper")
    assert "names 2 symbols" in text and "shop/cart.py:helper:Function" in text and "shop/other.py:helper:Function" in text
    assert code_of.callers(ix, "shop/other.py:helper:Function").startswith("shop/other.py:helper:Function")  # an id is exact
    assert "No symbol named `nowhere`" in code_of.callers(ix, "nowhere")


def test_an_owner_is_matched_as_a_whole_name_and_never_by_its_ending(git_repo):
    repo = git_repo()
    repo.write("a.py", "class WishCart:\n    def total(self):\n        return 0\n")
    repo.commit("a wish list alone")
    repo.write("b.py", "class Cart:\n    def total(self):\n        return 1\n")
    repo.commit("and a cart")
    report = review(repo.path, "HEAD~1..HEAD")
    assert gt.resolve(report.context.hix, "Cart.total") == ("b.py:Cart.total:Method", "")
    assert gt.resolve(report.context.bix, "Cart.total", "base")[0] is None  # only WishCart has one there


def test_a_name_that_is_no_symbol_gets_the_lines_where_it_stands(change):
    repo, report = change
    ix = report.context.hix
    for tool in (code_of.callers, code_of.context, gt.impact):
        text = tool(ix, "items")  # a parameter, as a field, a column or a key: the graph holds no such symbol
        assert text.startswith("No symbol named `items` in the change's head.")
        assert "(shop/cart.py:4)  return sum(items)   [in total]" in text
    assert "stands in no line of the project" in code_of.context(ix, "user_id")
    member = code_of.callers(ix, "total.items")  # the owner is known, so the reply says where it is
    assert "`total` is shop/cart.py:total:Function  (shop/cart.py:1), and it defines no symbol named `items`." in member
    in_base = gt.why(report.context.bix, repo.path, report.base_sha, "helper")  # two in the base: not "new"
    assert "names 2 symbols" in in_base and "new in this change" not in in_base


def test_one_call_gives_the_code_of_the_name_and_a_line_for_each_thing_around_it(change):
    _repo, report = change
    text = code_of.context(report.context.hix, "checkout")
    lines = [
        "    5 |     return total(items)",
        "  uses shop/cart.py:total:Function  (shop/cart.py:1), 2 others use it: def total(items):",
        "  used by shop/web.py:handle:Function  (shop/web.py:4): return checkout(request)",
    ]
    assert [text.index(line) for line in lines] == sorted(text.index(line) for line in lines), text
    assert "tests that call it (1):\n  tests/test_api.py:test_checkout:Function" in text
    assert "raise ValueError" not in text and {"shop/api.py:4", "shop/api.py:4-5", "shop/cart.py:1", "shop/web.py:4"} <= gt.sites(text)


def test_callers_come_with_the_text_of_each_call(change):
    _repo, report = change
    assert "    5 |     return total(items) * 2" in code_of.callers(report.context.hix, "total")


@pytest.fixture
def long_code(git_repo):
    """One function of 900 lines, that calls 60 others of 30 lines each."""
    repo = git_repo("shop")
    calls = "".join(f"    step_{n}(order)  # step {n}\n" for n in range(60))
    steps = "".join(f"def step_{n}(order):\n" + f"    order.append({n})  # one more\n" * 28 + "    return order\n\n\n" for n in range(60))
    repo.write("shop.py", f"def close(order):\n{calls}" + "    order.sort()  # and again\n" * 840 + f"    return order\n\n\n{steps}")
    repo.commit("a shop")
    repo.write("shop.py", (repo.path / "shop.py").read_text() + "X = 1\n")
    repo.commit("one value more")
    return review(repo.path, "HEAD~1..HEAD").context.hix


def test_what_did_not_fit_is_named_with_the_call_that_gives_it(long_code):
    text = code_of.context(long_code, "close")
    rest = re.search(r'more lines: ask context\("(shop\.py:\d+-902)"\)', text)
    assert (
        rest and "AROUND IT, nearest first (60)" in text and "  uses shop.py:step_0:Function  (shop.py:" in text and "... 30 more" in text
    ), text[:3000]
    assert "    return order" in code_of.context(long_code, "shop.py:900-902")
    assert "order.append(59)" in code_of.context(long_code, "step_59") and "step_59 (Function)" in code_of.context(long_code, "shop.py")
    assert len(text) < 32_000


def test_impact_walks_dependents_up_and_callees_down_to_the_depth_asked(change):
    _repo, report = change
    ix = report.context.hix
    up = gt.impact(ix, "total", max_depth=1)
    assert "dependents within 1" in up and "handle" not in up
    two = gt.impact(ix, "total", max_depth=2)
    assert "2  shop/web.py:handle:Function" in two and "2  test tests/test_api.py:test_checkout:Function" in two
    assert "within 3" in gt.impact(ix, "total", max_depth=9)  # never deeper than MAX_DEPTH
    down = gt.impact(ix, "handle", max_depth=2, direction="callees")
    assert "calls or renders 2 symbols within 2" in down
    assert "1  shop/api.py:checkout:Function" in down and "2  shop/cart.py:total:Function" in down
    assert "    | def total(items):" in down  # with code
    both = gt.impact(ix, "checkout", max_depth=1, direction="both")
    assert "dependents within 1" in both and "calls or renders 1 symbols within 1" in both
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


def test_a_commit_that_touches_half_the_project_says_nothing_of_two_files_in_it(git_repo):
    repo = git_repo("moved")
    for n in range(gt.COUPLING_MAX_FILES + 1):
        repo.write(f"shop/part_{n}.py", "x = 1\n")
    repo.commit("a new form for all files")
    repo.write("shop/part_1.py", "x = 2\n")
    repo.write("shop/desk.py", "y = 2\n")
    repo.commit("a desk")
    together = gt.coupling(repo.path, "HEAD", "shop/part_1.py")
    assert "shop/desk.py" in together and "part_2.py" not in together, together


def test_a_reply_is_capped_and_says_how_much_it_left_out():
    text = gt.capped([f"line {n}" for n in range(100)], "head")
    assert text.splitlines()[0] == "head" and text.splitlines()[-1] == f"... {100 - gt.MAX_LINES} more"
    assert len(gt.capped(["x" * 1000] * 10)) <= gt.MAX_CHARS + 20


def test_a_call_by_name_takes_the_servers_arguments_and_answers_bad_calls_with_text(change):
    repo, report = change
    assert gt.answer(report, repo.path, "callers", {"symbol": "total"}) == code_of.callers(report.context.hix, "total")
    impact = gt.answer(report, repo.path, "impact", {"symbol": "total", "max_depth": 2, "include": ["all"]})
    assert impact.startswith("shop/cart.py:total:Function")
    assert "shop/api.py" in gt.answer(report, repo.path, "coupling", {"file_path": "shop/cart.py", "scope": None})
    assert gt.answer(report, repo.path, "build", {}).startswith("No tool `build`")
    assert "could not answer" in gt.answer(report, repo.path, "callers", {"name": "total"})
    assert gt.answer(report, repo.path, "review_context", {})  # the flags, or where to start without review_context


def test_a_question_that_ends_with_an_error_of_ours_does_not_say_that_there_is_no_graph(change, monkeypatch):
    repo, report = change
    monkeypatch.setattr(code_of, "callers", lambda *_a, **_k: [][0])
    with gt.GraphTools(report, repo.path) as tools:
        said = [gt._ask(str(tools.socket), 1, tool, {"symbol": "total"}) for tool in ("callers", "context")]
    assert said[0].startswith("callers could not answer: IndexError: list index out of range") and "total" in said[1], said


def test_every_allowed_tool_says_when_to_call_it_and_the_note_says_review_context_is_above():
    assert set(gt.DESCRIPTIONS) == {*gt.TOOLS, gt.CHANGES, gt.FOUND, gt.FILES}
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
    assert sorted(t.name for t in listed) == sorted(
        [*gt.TOOLS, gt.CHANGES, gt.FILES, gt.FOUND]
    )  # which of them codex offers, its settings say
    for tool in listed:
        hints = tool.annotations
        assert hints is not None and hints.readOnlyHint and not hints.destructiveHint and not hints.openWorldHint, tool.name


async def _relay_session(sock: str, log: str, draw: int, calls: list[tuple[str, dict]]):
    """Start the relay as codex does (a stdio MCP server), list its tools and make *calls*."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from mcp.types import TextContent

    args = ["-P", "-m", "code_intel.review.graph_tools", "relay", "--socket", sock, "--log", log, "--draw", str(draw)]
    env = {
        "PYTHONPATH": str(Path(gt.__file__).resolve().parents[2])
    }  # as the overrides give it, else the relay is that of the installation
    async with stdio_client(StdioServerParameters(command=sys.executable, args=args, env=env)) as (r, w):
        async with ClientSession(r, w) as s:
            init = await s.initialize()
            listed = sorted(t.name for t in (await s.list_tools()).tools)
            results = [await s.call_tool(name, a) for name, a in calls]
            replies = [c.text for r in results for c in r.content if isinstance(c, TextContent)]
            return init.instructions, listed, replies


def test_as_many_calls_as_the_relay_makes_at_once_all_get_their_answer(change):
    """The socket kept five that wait, and the system refused the others: half of fifty calls that were asked side by side heard that the graph is not there."""
    repo, report = change
    with gt.GraphTools(report, repo.path) as tools, ThreadPoolExecutor(40) as pool:
        draw, begin = tools.next_draw(), threading.Barrier(40)

        def ask(_n: int) -> str:
            begin.wait(30)
            return gt._ask(str(tools.socket), draw, "context", {"symbol": "fresh"})

        alone = gt._ask(str(tools.socket), draw, "context", {"symbol": "fresh"})
        assert "return total([1])" in alone and set(pool.map(ask, range(120))) == {alone}


def test_who_waits_too_long_hears_so_before_codex_gives_the_call_up(monkeypatch):
    """Both waited 60 seconds. The answer and the word that nobody waits for it met, and one time in nine that ended all tools of the run."""
    assert gt.ANSWER_WITHIN < gt.ANSWER_WITHIN + gt.RELAY_WAITS_MORE < gt.TOOL_TIMEOUT_S
    monkeypatch.setattr(gt, "ANSWER_WITHIN", 0.1)
    monkeypatch.setattr(gt, "RELAY_WAITS_MORE", 0.1)
    with tempfile.TemporaryDirectory(prefix="ci-gt-", dir="/tmp") as folder, socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as silent:
        silent.bind(f"{folder}/s")
        silent.listen()
        begun = time.monotonic()
        assert gt._ask(f"{folder}/s", 1, "callers", {"symbol": "total"}) == gt.LATE
        assert gt.ANSWER_WITHIN + gt.RELAY_WAITS_MORE <= time.monotonic() - begun < 10


def test_a_call_that_takes_long_holds_up_no_other_and_one_that_is_given_up_ends_nothing(tmp_path):
    """codex gives a call 60 seconds. The relay answered one after the other, and ended when it heard that a call was given up: the rest of the review had no tools."""
    from mcp import ClientSession, StdioServerParameters, types
    from mcp.client.stdio import stdio_client

    ready, came = threading.Event(), threading.Event()

    class Handler(socketserver.StreamRequestHandler):
        def handle(self) -> None:
            tool = json.loads(self.rfile.readline())["tool"]
            if tool == "impact":
                came.set()
                ready.wait(60)
            self.wfile.write((json.dumps({"text": f"of {tool}"}) + "\n").encode())

    async def asks(sock: str) -> list[str]:
        args = ["-P", "-m", "code_intel.review.graph_tools", "relay", "--socket", sock, "--log", str(tmp_path / "log"), "--draw", "1"]
        env = {"PYTHONPATH": str(Path(gt.__file__).resolve().parents[2])}
        async with stdio_client(StdioServerParameters(command=sys.executable, args=args, env=env)) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            number, long = s._request_id, asyncio.ensure_future(s.call_tool("impact", {"symbol": "x"}))
            await asyncio.to_thread(came.wait, 30)
            beside = await asyncio.wait_for(s.call_tool("callers", {"symbol": "a"}), 15)
            gone = types.CancelledNotification(method="notifications/cancelled", params=types.CancelledNotificationParams(requestId=number))
            await s.send_notification(types.ClientNotification(gone))
            after = [await asyncio.wait_for(s.call_tool("callers", {"symbol": name}), 15) for name in "bc"]
            long.cancel()
            return [said.text for one in (beside, *after) for said in one.content if isinstance(said, types.TextContent)]

    with tempfile.TemporaryDirectory(prefix="ci-gt-", dir="/tmp") as folder:  # a socket's path is short
        with socketserver.ThreadingUnixStreamServer(f"{folder}/s", Handler) as server:
            server.daemon_threads = True
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                assert asyncio.run(asks(f"{folder}/s")) == ["of callers"] * 3
            finally:
                ready.set()
                server.shutdown()


def test_the_relay_offers_only_the_allowed_tools_and_logs_its_start_and_each_timed_call_by_draw(change, tmp_path):
    repo, report = change
    tools = gt.GraphTools(report, repo.path)
    tools.folder = tmp_path  # no socket behind it: the relay itself, end to end
    calls = [("callers", {"symbol": "total"}), ("impact", {"symbol": "x", "direction": "callees"})]
    instructions, listed, replies = asyncio.run(_relay_session(str(tools.socket), str(tools.log), 4, calls))
    assert listed == sorted([*gt.TOOLS, gt.CHANGES, gt.FILES, gt.FOUND]) and "Worked example" in (instructions or "")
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
    assert json.loads(out.getvalue()) == {"text": code_of.callers(report.context.hix, "total")}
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
        assert replies == [code_of.callers(report.context.hix, "total")]
        assert tools.draw(draw)["calls"] == {"callers": 1} and "shop/api.py:4" in tools.draw(draw)["sites"]
    finally:
        tools.__exit__(None, None, None)
    assert not tools.socket.exists()  # the private folder is gone with the review


def test_the_private_folder_goes_where_the_jail_says(change, monkeypatch):
    import shutil
    import tempfile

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


def test_a_jail_folder_is_measured_as_the_system_does_in_bytes(change, monkeypatch):
    """45 letters of two bytes each: short enough by its characters, and the socket could not be made."""
    repo, report = change
    with tempfile.TemporaryDirectory(prefix="gt", dir="/tmp") as short:
        jail = Path(short) / ("ü" * 45)
        jail.mkdir()
        monkeypatch.setenv(gt.DIR_ENV, str(jail))
        with pytest.raises(ValueError, match=gt.DIR_ENV):
            gt.GraphTools(report, repo.path).__enter__()
        assert list(jail.iterdir()) == []


def test_where_the_socket_cannot_be_made_no_folder_is_left(change, tmp_path, monkeypatch):
    repo, report = change

    def refused(*_args: object) -> None:
        raise OSError("no socket here")

    made = tmp_path / "made"
    monkeypatch.setattr(gt.tempfile, "mkdtemp", lambda **_: made.mkdir() or str(made))
    monkeypatch.setattr(gt, "_Server", refused)
    with pytest.raises(OSError, match="no socket here"):
        gt.GraphTools(report, repo.path).__enter__()
    assert not made.exists()


def test_a_relay_whose_review_has_gone_says_the_graph_is_unreachable(tmp_path):
    assert "The graph is not reachable" in gt._ask(str(tmp_path / "gone"), 1, "callers", {"symbol": "total"})


def test_a_few_words_find_what_the_model_cannot_name(change):
    _repo, report = change
    text = code_of.context(report.context.hix, "the handler of a web request")
    assert text.index("shop/web.py:handle:Function") < text.index("return checkout(request)"), text


@pytest.mark.parametrize("name", ["shop.cart.total", "cart.total", "shop/cart.py:total", "cart.py:total"])
def test_a_name_with_its_module_in_front_is_that_symbol(change, name):
    _repo, report = change
    assert code_of.context(report.context.hix, name).startswith("shop/cart.py:total:Function")


def test_a_method_is_not_that_of_another_class(git_repo):
    repo = git_repo("shop")
    repo.write("shop.py", "class WishCart:\n    def total(self):\n        return 1\n\n\nclass Cart:\n    size = 1\n")
    repo.commit("a shop")
    repo.write("shop.py", (repo.path / "shop.py").read_text() + "X = 1\n")
    repo.commit("one value more")
    text = code_of.context(review(repo.path, "HEAD~1..HEAD").context.hix, "Cart.total")
    assert text.startswith("No symbol named `Cart.total`") and "it defines no symbol named `total`" in text, text


def test_a_function_that_lives_in_a_constant_is_found_and_printed(git_repo):
    repo = git_repo("shop")
    store = "export function save(ctx, body) {\n  return ctx.put(body)\n}\n"
    ops = (
        "import { save } from './store'\n\nexport const updateSection = defineOp({\n  access: 'owner',\n  run: (ctx, { body }) => {\n"
        "    return save(ctx, body)\n  },\n})\n\nexport const other = 1\n"
    )
    for path, text in {"store.ts": store, "ops.ts": ops, "package.json": "{}\n"}.items():
        repo.write(path, text)
    repo.commit("a shop")
    repo.write("store.ts", store.replace("ctx.put(body)", "ctx.put(body, true)"))
    repo.commit("another way to save")
    report = review(repo.path, "HEAD~1..HEAD")
    ix = report.context.hix
    assert "ops.ts:updateSection:Constant" in code_of.callers(ix, "save")
    assert "ops.ts:updateSection:Constant  (ops.ts:3): return save(ctx, body)" in code_of.context(ix, "save")
    text = code_of.context(ix, "updateSection")
    assert "    6 |     return save(ctx, body)" in text and "export const other" not in text, text


def test_a_function_that_is_handed_on_and_a_text_with_its_name_are_shown(git_repo):
    repo = git_repo("shop")
    repo.write("shop.py", "import threading\n\nfrom other import run\n\n\ndef load(path):\n    return path\n")
    repo.write("other.py", "def run(what, *args):\n    return what(*args)\n")
    repo.write(
        "start.py",
        "from other import run\nfrom shop import load\n\n\ndef start():\n    return run(load, 'a')\n\n\nHELP = 'shop: load reads a file'\n",
    )
    repo.commit("a shop")
    repo.write("shop.py", (repo.path / "shop.py").read_text() + "X = 1\n")
    repo.commit("one value more")
    text = code_of.callers(review(repo.path, "HEAD~1..HEAD").context.hix, "load")
    linked, _, named = text.partition("\nIts name stands in ")
    assert "start.py:start:Function  (start.py:5)  hands it on or reads it\n    6 |     return run(load, 'a')" in linked, text
    assert "(start.py:9)  HELP = 'shop: load reads a file'" in named and "start.py:6" not in named, text


def test_who_renders_a_component_and_who_uses_a_hook_is_named_by_its_link(git_repo):
    repo = git_repo("shop")
    repo.write("kit/Row.tsx", "export function Row({ name }: { name: string }) {\n  return <li>{name}</li>;\n}\n")
    repo.write("kit/useCart.ts", "export function useCart() {\n  return ['a'];\n}\n")
    repo.write("kit/index.ts", 'export * from "./Row";\nexport * from "./useCart";\n')
    repo.write(
        "page.tsx",
        'import { Row, useCart } from "./kit";\n\nexport function Page() {\n  const cart = useCart();\n  return <Row name={cart[0]} />;\n}\n',
    )
    repo.commit("a shop")
    repo.write("kit/Row.tsx", (repo.path / "kit/Row.tsx").read_text().replace("<li>{name}</li>", "<b>{name}</b>"))
    repo.commit("a row is bold")
    report = review(repo.path, "HEAD~1..HEAD")
    ix = report.context.hix
    for name, how, line in (
        ("Row", "renders it", "    5 |   return <Row name={cart[0]} />;"),
        ("useCart", "uses it", "    4 |   const cart = useCart();"),
    ):
        text = code_of.callers(ix, name)
        assert f"page.tsx:Page:Component  (page.tsx:3)  {how}\n{line}" in text and "no link for" not in text, text
        assert "Page:Component" in gt.impact(ix, name), name
    assert "used by page.tsx:Page:Component" in code_of.context(ix, "Row") and "uses kit/Row.tsx:Row" in code_of.context(ix, "Page")


def test_when_the_time_for_calls_is_over_the_model_is_told_to_decide(change, monkeypatch):
    repo, report = change
    now = [100.0]
    monkeypatch.setattr(gt.time, "monotonic", lambda: now[0])
    with gt.GraphTools(report, repo.path) as tools:
        first, other = tools.next_draw(), tools.next_draw()

        def ask(draw: int) -> str:
            return gt._ask(str(tools.socket), draw, "callers", {"symbol": "total"})

        assert all(": 3 callers" in ask(first) for _ in range(60))  # however many
        now[0] += gt.ASKING_SECONDS + 1
        assert ask(first) == gt.NO_MORE and ": 3 callers" in ask(other)  # the time of another draw begins with its own first call


def test_a_budget_of_text_is_told_with_each_answer_and_kept(change, monkeypatch):
    """What a review costs is what it reads."""
    repo, report = change
    now = [100.0]
    monkeypatch.setattr(gt.time, "monotonic", lambda: now[0])
    tools = gt.GraphTools(report, repo.path, clock=gt.Clock(500, tokens=9_000))
    draw = tools.next_draw()

    def ask() -> str:
        return _forwarded(tools, draw, "callers", "total")

    first, beside = ask(), ask()  # one turn: nothing lies between them
    left = [int(more) for more in re.findall(r"\n\n\[Tokens of answers left: 8,(\d+)\.\]$", first + "\n\n" + beside, re.M)]
    assert len(left) == 2 and left[1] < left[0], (first, beside)

    tools = gt.GraphTools(report, repo.path, clock=gt.Clock(500, tokens=20))
    draw = tools.next_draw()
    short = ask()
    assert "[cut here: there is no room for more]" in short and gt.estimate_tokens(tools.answers[draw][0]) <= 20 + 12
    assert short.endswith(" The next round of questions is the last one: ask all that is still open, and then write your answer.]")
    assert "The lines at shop/cart.py:1-2" in _forwarded(tools, draw, "context", "shop/cart.py:1-2")
    now[0] += gt.A_TURN
    assert _forwarded(tools, draw, "context", "shop/cart.py:1-2").endswith("[This was the last round: write your answer now.]")
    now[0] += gt.A_TURN
    assert ask() == gt.NO_MORE


def test_one_call_answers_several_names(change):
    repo, report = change
    several = gt.answer(report, repo.path, "context", {"symbol": ["total", "shop/web.py:1-2", "no_such_name", "total"]})
    parts = several.split("=== ")[1:]
    assert [part.split("\n", 1)[0] for part in parts] == ["total", "shop/web.py:1-2", "no_such_name"]  # each once
    assert "raise ValueError('empty')" in parts[0] and parts[1].startswith("shop/web.py:1-2\nThe lines at shop/web.py:1-2\n")
    assert "No symbol named `no_such_name`" in parts[2]
    assert gt.answer(report, repo.path, "callers", {"symbol": ["total", "checkout"]}).count(" callers\n") == 2
    many = gt.answer(report, repo.path, "context", {"symbol": [f"shop/web.py:{n}" for n in range(1, 12)]})
    assert many.count("=== ") == gt.MOST_AT_ONCE and many.endswith("ask again: shop/web.py:9, shop/web.py:10, shop/web.py:11")


def test_a_long_answer_is_whole_and_the_lines_that_are_asked_for_after_it_come(change, monkeypatch):
    """It took all the room, and the next call, for the very lines that decide, was refused. A share for each round to come cut the answer instead."""
    repo, report = change
    now = [100.0]
    monkeypatch.setattr(gt.time, "monotonic", lambda: now[0])
    broad = "one more caller and its source line\n" * 1_100  # 9,900 tokens of the 11,000 that are left
    exact = "The lines at shop/web.py:2-4\n    2 | \n    3 | \n    4 | def handle(request):"
    monkeypatch.setattr(gt, "answer", lambda _report, _repo, _tool, _args, **_options: broad)
    tools = gt.GraphTools(report, repo.path, clock=gt.Clock(500, tokens=16_000, question=5_000, again=0.04))
    draw = tools.next_draw()

    def ask(tool, symbol="shop/web.py:2-4"):
        return _forwarded(tools, draw, tool, symbol)

    first = ask("callers")
    assert first.startswith(broad) and "The next round of questions is the last one" in first
    now[0] += gt.A_TURN
    assert ask("context").startswith(exact)
    now[0] += gt.A_TURN
    assert ask("context") == gt.NO_MORE


def test_the_lines_of_before_the_change_are_there_in_the_form_in_which_an_issue_names_them(change):
    repo, report = change
    tools = gt.GraphTools(report, repo.path)
    draw = tools.next_draw()
    said = _forwarded(tools, draw, "context", ["shop/cart.py:b1-2", "shop/cart.py:b5", "shop/cart.py:1-2"])
    assert (
        "The lines at shop/cart.py:b1-2, as they were before the change\n    1 | def total(items):\n    2 |     return sum(items)\n" in said
    )
    assert "The lines at shop/cart.py:b5-5, as they were before the change\n    5 | def helper():" in said
    assert "The lines at shop/cart.py:1-2\n    1 | def total(items):\n    2 |     if not items:" in said


@pytest.mark.parametrize("tokens", [12_000, 0])
def test_exact_ranges_keep_their_lines_and_share_room_for_the_surrounding_code(change, tokens):
    repo, report = change
    tools = gt.GraphTools(report, repo.path, clock=gt.Clock(tokens=tokens))
    draw = tools.next_draw()

    reply = _forwarded(tools, draw, "context", ["shop/cart.py:1-2", "shop/api.py:4-5", "shop/cart.py:b1"])

    assert "The lines at shop/cart.py:1-2\n    1 | def total(items):\n    2 |     if not items:" in reply
    assert "The lines at shop/api.py:4-5\n    4 | def checkout(items):\n    5 |     return total(items)" in reply
    assert "The lines at shop/cart.py:b1-1, as they were before the change\n    1 | def total(items):" in reply
    if tokens:
        assert "    3 |         raise ValueError('empty')" in reply
        assert "shop/cart.py  total :1 (line 5)" in reply
        assert "shop/cart.py:b2-2" in reply and "    2 |     return sum(items)" in reply
        assert 0 < tools._given[draw] < gt.estimate_tokens(tools.answers[draw][0])
    else:
        assert "raise ValueError" not in reply and "WHERE WHAT THEY USE IS DEFINED" not in reply
        assert "return sum(items)" not in reply
        assert "More context for `shop/api.py` (lines 4-5) was left out" in reply
        assert tools._given[draw] == 0


def test_a_path_that_names_no_file_is_said_to_be_none_and_no_word_that_stands_somewhere(change):
    """The ending of ``docs/conf.yml`` stood in 142 lines: the answer was these, and the model wrote that the file is no longer read."""
    ix = change[1].context.hix
    assert (
        code_of.context(ix, "docs/api.py:12")
        == "There is no file `docs/api.py` in the project after the change. Files called so: shop/api.py."
    )
    for path in ("docs/py.py", "docs/items.yaml", "conf.py"):  # with a folder also where no file of the project ends so
        assert code_of.callers(ix, path) == f"There is no file `{path}` in the project after the change."
    assert "No symbol named `items.yaml`" in code_of.context(ix, "items.yaml") and "No symbol named `cart.items`" in code_of.context(
        ix, "cart.items"
    )
    assert "No symbol named `shop/cart.total`" in (said := code_of.context(ix, "shop/cart.total")) and "shop/cart.py:total:Function" in said
    assert "shop/api.py" in code_of.context(ix, "shop/api.py") and "No symbol named `shop/nothing`" in code_of.context(ix, "shop/nothing")


def test_a_place_in_a_file_that_is_there_is_never_said_to_be_in_none(change):
    """Only a path without a line was looked up as a file: of a range, or of a line outside of each function, callers said that there is no such file."""
    ix = change[1].context.hix
    assert code_of.callers(ix, "shop/cart.py:2").startswith("shop/cart.py:total:Function")  # a line of a function asks for that function
    for place in (
        "shop/cart.py",
        "shop/cart.py:1-4",
        "cart.py:1-4",
        "shop/cart.py:900",
        "./shop/cart.py:1-4",
        "shop//cart.py",
        "shop/../shop/cart.py:900",
    ):
        path = place.partition(":")[0]
        assert code_of.callers(ix, place).startswith(f"`{path}` is a file, and no function or class: ask for something in it."), place
        assert "There is no file" not in code_of.context(ix, place), place
    assert code_of.context(ix, "./shop/cart.py:1-2") == code_of.context(ix, "shop/cart.py:1-2")
    assert code_of.callers(ix, "docs/api.py:12").startswith("There is no file `docs/api.py`")


def _forwarded(tools: gt.GraphTools, draw: int, tool: str, symbol: str | list[str]) -> str:
    request = {"draw": draw, "tool": tool, "args": {"symbol": symbol}}
    out = io.BytesIO()
    gt.serve_one(tools, io.BytesIO(json.dumps(request).encode()), out)
    return json.loads(out.getvalue())["text"]


def test_context_says_a_removed_reference_is_in_the_base(git_repo):
    repo = git_repo("old-reference")
    old = "docs/configurations-ref.rst"
    repo.write(old, "Old name\n========\n\nSee the previous options.\n")
    repo.commit("the previous reference")
    (repo.path / old).unlink()
    repo.write(f"archive/{old}", "The new reference.\n")
    repo.commit("move the reference")
    tools = gt.GraphTools(review(repo.path, "HEAD~1..HEAD"), repo.path, clock=gt.Clock(tokens=0))
    draw = tools.next_draw()

    for tool, request in (("context", old), ("callers", old), ("context", f"{old}:4")):
        reply = _forwarded(tools, draw, tool, request)
        assert f"`{old}` exists before the change only." in reply
        assert f'context("{old}:b1-200")' in reply
    assert "See the previous options." in _forwarded(tools, draw, "context", f"{old}:b4")


def test_exact_places_are_whole_until_the_last_round_even_with_no_wide_room(git_repo, monkeypatch):
    repo = git_repo("range-budget")
    rows = [f"line_{n} = {n}" for n in range(1, 241)]
    rows[205] = "ending = " + "x" * 1100
    repo.write("range.py", "\n".join(rows) + "\n")
    repo.write("extra.py", "def extra():\n    return 1\n")
    repo.commit("one long file")
    repo.write("changed.py", "changed = 1\n")
    repo.commit("add one file")
    report = review(repo.path, "HEAD~1..HEAD")
    now = [100.0]
    monkeypatch.setattr(gt.time, "monotonic", lambda: now[0])
    tools = gt.GraphTools(report, repo.path, clock=gt.Clock(500, tokens=100, question=100, again=0.04))
    draw = tools.next_draw()

    reply = _forwarded(tools, draw, "context", "range.py:6-205")
    assert "The lines at range.py:6-205" in reply and "  205 | line_205 = 205" in reply
    assert reply.count(" | ") == gt.MAX_PLACE_LINES
    assert reply.endswith(" The next round of questions is the last one: ask all that is still open, and then write your answer.]")
    now[0] += gt.A_TURN

    mixed = _forwarded(tools, draw, "context", ["extra", "range.py:191-240"])
    assert "The lines at range.py:191-240" in mixed and mixed.count(gt._WIDE_USED) == 1
    assert "  240 | line_240 = 240" in mixed
    [call] = tools.asked[draw][-1:]
    assert _opened(report, [call]) == [("range.py:191-240", "range.py", 191, 240)]
    assert "Not shown: extra." in mixed
    assert call["not_shown"] == ["extra"]
    assert call["in_time"] is False and call["used_up"] == gt.ROOM
    assert _late_questions([call]) == f"{gt.ROOM} was used up, with 1 question still open"
    second = _forwarded(tools, draw, "context", "range.py:6-240")
    assert 'ask context("range.py:206-240")' in second
    assert _opened(report, tools.asked[draw][-1:]) == [("range.py:6-240", "range.py", 6, 205)]  # what was given, not what was asked for
    assert "line_205 = 205" in second and "line_206 = 206" not in second
    past_its_end = _forwarded(tools, draw, "context", ["range.py:220-340", "range.py:250-260"])
    assert "The lines at range.py:220-240" in past_its_end and "range.py has 240 lines." in past_its_end
    assert _opened(report, tools.asked[draw][-1:]) == [("range.py:220-340", "range.py", 220, 240)]  # and nothing where the file has no line
    clipped = _forwarded(tools, draw, "context", "range.py:206")
    assert "  206 | ending = " in clipped and "x" * 1100 not in clipped
    assert tools._given[draw] == 0
    many = _forwarded(tools, draw, "context", [f"range.py:{n}" for n in range(1, 251)])
    assert many.count("The lines at range.py:") == gt.MOST_AT_ONCE
    assert "=== range.py:9\n" not in many
    assert "Not answered, for 8 fit in one call; ask again: range.py:9, range.py:10, " in many and "range.py:250" in many
    now[0] += gt.A_TURN
    assert _forwarded(tools, draw, "context", "range.py:206") == gt.NO_MORE


def test_lines_asked_for_by_their_numbers_count_and_none_is_refused_before_the_last_round(git_repo, monkeypatch):
    """They were free: a review of four cases read 750,000 characters that way and went on to its eighth round each time."""
    repo = git_repo("paid-ranges")
    repo.write("range.py", "".join(f"line_{n} = '{'x' * 45}'\n" for n in range(1, 201)))  # 3,200 tokens, as the tools show it
    repo.write("shop.py", "def total():\n    return 1\n\n\ndef pay():\n    return total()\n")
    repo.commit("one long file")
    repo.write("changed.py", "changed = 1\n")
    repo.commit("add one file")
    now = [100.0]
    monkeypatch.setattr(gt.time, "monotonic", lambda: now[0])
    clock = gt.Clock(500, tokens=14_000, question=2_000, again=0.04)
    tools = gt.GraphTools(review(repo.path, "HEAD~1..HEAD"), repo.path, clock=clock)
    draw, left = tools.next_draw(), []
    for _ in range(3):
        reply = _forwarded(tools, draw, "context", "range.py:1-200")
        left.append(int(re.findall(r"Tokens of answers left: ([\d,]+)", reply)[0].replace(",", "")))
        now[0] += gt.A_TURN
    assert 14_000 - 2_000 > left[0] > left[1] > gt._TOO_LITTLE > left[2]  # what the model hears is what is left
    assert "The next round of questions is the last one" in reply

    assert _forwarded(tools, draw, gt.FOUND, "total") == "Noted, 1 in all."  # it asks nothing: the round is still there
    now[0] += gt.A_TURN
    reply, beside = _forwarded(tools, draw, "context", "range.py:1-200"), _forwarded(tools, draw, "callers", "total")
    assert reply.count(" | ") == 200 and "shop.py:pay" in beside
    assert reply.endswith("[This was the last round: write your answer now.]") and beside.endswith("write your answer now.]")
    monkeypatch.setattr(gt, "answer", lambda *_args, **_options: "one more line that uses it\n" * 5_000)
    wide = _forwarded(tools, draw, "callers", "total")
    assert gt._CUT in wide and gt.estimate_tokens(wide) > 1_000  # as in each round: lines come whole, a wide answer as far as there is room
    now[0] += gt.A_TURN
    assert _forwarded(tools, draw, "context", "range.py:1-2") == gt.NO_MORE
    questions = [call for call in tools.asked[draw] if call["tool"] != gt.FOUND]
    assert _late_questions(questions) == "what a review may cost was used up, with 1 question still open"


def test_without_a_number_of_rounds_what_may_be_read_is_the_end(git_repo, monkeypatch):
    """Lines asked for by number are never refused for want of room, so only a last round ends a review that has no number of rounds."""
    repo = git_repo("no-rounds")
    repo.write("range.py", "".join(f"line_{n} = '{'x' * 45}'\n" for n in range(1, 201)))  # 3,200 tokens
    repo.commit("one long file")
    repo.write("changed.py", "changed = 1\n")
    repo.commit("add one file")
    now = [100.0]
    monkeypatch.setattr(gt.time, "monotonic", lambda: now[0])
    tools = gt.GraphTools(review(repo.path, "HEAD~1..HEAD"), repo.path, clock=gt.Clock(500, tokens=14_000, question=2_000, again=0.04))
    draw, said = tools.next_draw(), []
    for _ in range(9):
        reply = _forwarded(tools, draw, "context", "range.py:1-200")
        said.append(
            "no more"
            if reply == gt.NO_MORE
            else "last"
            if "This was the last round" in reply
            else "next is last"
            if "is the last one" in reply
            else "left"
        )
        now[0] += gt.A_TURN
    assert said == ["left", "left", "next is last", "last", *["no more"] * 5]


def test_a_round_is_what_one_script_of_the_model_asks_however_soon_the_next_one_comes(git_repo, monkeypatch, tmp_path):
    """A quick model asked again within a second: its rounds counted as one, so the last one never came."""
    repo = git_repo("quick-rounds")
    repo.write("range.py", "".join(f"line_{n} = '{'x' * 45}'\n" for n in range(1, 201)))
    repo.commit("one long file")
    repo.write("changed.py", "changed = 1\n")
    repo.commit("add one file")
    now, events = [100.0], tmp_path / "events.jsonl"
    monkeypatch.setattr(gt.time, "monotonic", lambda: now[0])
    tools = gt.GraphTools(review(repo.path, "HEAD~1..HEAD"), repo.path, clock=gt.Clock(500, tokens=14_000, question=2_000, again=0.04))
    draw, said = tools.next_draw(), []
    tools.listen(draw, events)

    def writes(how: str, kind: str = "tool_call", end: str = "\n") -> None:
        with events.open("a") as out:
            out.write(json.dumps({"type": f"item.{how}", "item": {"id": "item_1", "type": kind, "tool": "exec"}}) + end)

    writes("completed", "agent_message")
    for _ in range(6):
        writes("started")
        _forwarded(tools, draw, "callers", "line_1")
        now[0] += 5 * gt.A_TURN  # a script that takes its time asks in the same round
        reply = _forwarded(tools, draw, "context", "range.py:1-200")
        said.append(next((words for words in ("This was the last round", "is the last one", "No more calls") if words in reply), "left"))
        writes("completed", end="")  # half written: it is read when it is whole
        with events.open("a") as out:
            out.write("\n")
    assert said == ["left", "left", "is the last one", "This was the last round", "No more calls", "No more calls"]


def test_an_answer_that_has_no_room_says_so_and_is_never_empty(git_repo, monkeypatch):
    """The one before it was cut a few characters below the end of the room. An empty answer reads as if nothing had been found."""
    repo = git_repo("little-room")
    repo.write("shop.py", "def total():\n    return 1\n\n\ndef pay():\n    return total()\n")
    repo.commit("a shop")
    repo.write("changed.py", "changed = 1\n")
    repo.commit("add one file")
    report, replies = review(repo.path, "HEAD~1..HEAD"), {}
    for width in range(20, 100, 4):
        long = ("x" * (width - 1) + "\n") * 4_000
        monkeypatch.setattr(gt, "answer", lambda *_args, long=long, **_options: long)
        tools = gt.GraphTools(report, repo.path, clock=gt.Clock(500, tokens=3_000, question=1_000))
        draw = tools.next_draw()
        assert gt._CUT in _forwarded(tools, draw, "callers", "total")
        replies[width] = _forwarded(tools, draw, "callers", "pay")
    assert {width: reply for width, reply in replies.items() if not reply.startswith((gt._CUT, gt._WIDE_USED))} == {}


def test_names_beside_lines_asked_for_by_number_share_the_room_of_one_call(git_repo):
    """As many share it as are asked for in one call, whether or not lines are among them: else one call reads as much as three."""
    repo = git_repo("shared-room")
    uses = "".join(f"def use_{n}():\n    return {n}\n\n\n" for n in range(40))
    calls = "".join(f"    use_{n}()\n" for n in range(40))
    steps = "".join(f"    step_{n} = 'an ordinary line, number {n}, with somewhat more text in it than others have'\n" for n in range(400))
    repo.write("uses.py", uses)
    repo.write("long.py", "from uses import *\n\n\ndef many():\n" + calls + "\n\ndef long():\n" + steps)
    repo.write("large.py", "from uses import *\n" + "".join(f"\n\ndef large_{n}():\n{calls}{steps}" for n in range(7)))
    repo.commit("a long function")
    repo.write("changed.py", "changed = 1\n")
    repo.commit("add one file")
    report = review(repo.path, "HEAD~1..HEAD")
    assert report.context is not None
    ix, tools = report.context.hix, gt.GraphTools(report, repo.path, clock=gt.Clock(tokens=200_000))
    asked = ["many", "long.py:50-60", "use_1"]
    many, _place, one = (part.split("\n", 1)[1] for part in _forwarded(tools, tools.next_draw(), "context", asked).split("=== ")[1:])
    assert many.strip() == code_of.context(ix, "many", of=3).strip() and one.startswith(code_of.context(ix, "use_1", of=3))

    def shown(text: str) -> set[int]:
        return {int(n) for n in re.findall(r"(?m)^ *(\d+) \| ", text)}

    for of, (first, last) in itertools.product((1, 2, 3, 8), ((48, 48), (50, 60), (50, 249), (300, 330), (400, 447), (430, 460))):
        place = f"long.py:{first}-{last}"
        text = _forwarded(tools, tools.next_draw(), "context", [place, *(f"use_{n}" for n in range(1, of))]).split("=== ")[1]
        assert shown(text) == shown(code_of.context(ix, place, of=of)) | set(range(first, min(last, 447) + 1)), (of, place)
    assert 'ask context("long.py:250-447")' in _forwarded(tools, tools.next_draw(), "context", ["many", "long.py:50-249", "use_1"])

    large = [f"large_{n}" for n in range(7)]
    parts = _forwarded(tools, tools.next_draw(), "context", ["long.py:50-60", *large]).rpartition("\n\n[")[0].split("=== ")[2:]
    assert [part.strip() for part in parts] == [f"{name}\n{code_of.context(ix, name, of=8)}".strip() for name in large]  # none of it is cut
    four = _forwarded(tools, tools.next_draw(), "context", [f"large.py:{n}-{n + 199}" for n in (1, 301, 601, 901)])
    assert four.count(" | ") >= 800 and gt._CUT not in four


def test_the_relay_hands_a_list_of_names_on(change):
    repo, report = change
    with gt.GraphTools(report, repo.path) as tools:
        _said, _listed, replies = asyncio.run(
            _relay_session(
                str(tools.socket), str(tools.log), 1, [("context", {"symbol": ["total", "checkout"]}), ("callers", {"symbol": "total"})]
            )
        )
    assert replies[0].count("=== ") == 2 and ": 3 callers" in replies[1]
