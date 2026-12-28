"""An answer that is not ready after the seconds that an agent waits for one: in a large project the list of what the change alters. The agent worked on without it, though it
was ready soon after, and the review took it for given: the agent paid for it, and nobody was told."""

from __future__ import annotations

import io
import json
import signal
import socket
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import Any

import pytest

from code_intel.advanced.budget import estimate_tokens
from code_intel.review import flows, one_reader
from code_intel.review import graph_tools as gt
from code_intel.review.children import current
from code_intel.review.flows import _late_questions
from code_intel.tests.test_review_flows import change, changed_shop  # noqa: F401  (their made project)
from code_intel.tests.test_review_one_reader import BUG, _run

LIST = "total (shop/cart.py:1) can raise now; relied on at shop/api.py:4\n" * 40
ROOM = gt.Clock(600, 60_000, 1_000, flows.AGAIN)


class _Slow:
    """What the change alters, which is ready when somebody says so."""

    def __init__(self) -> None:
        self.may_end, self.asked = threading.Event(), 0

    def __call__(self) -> str:
        self.asked += 1
        assert self.may_end.wait(30)
        return LIST


@pytest.fixture
def agent(change, monkeypatch) -> Callable[..., Any]:  # noqa: F811
    """An agent that asks through the socket, as the relay does for it, and waits for an answer no longer than a moment."""
    repo, report = change
    monkeypatch.setattr(gt, "ANSWER_WITHIN", 0.3)

    @contextmanager
    def of(
        changes: Callable[[], str], clock: gt.Clock = ROOM, board: gt.Board | None = None
    ) -> Iterator[tuple[gt.GraphTools, Callable[..., str]]]:
        with gt.GraphTools(report, repo.path, one_reader.OFFERED, clock, changes, board) as tools:
            draw = tools.next_draw()
            yield tools, lambda tool, **args: gt._ask(str(tools.socket), draw, tool, args)

    return of


def _ready(tools: gt.GraphTools, may_end: threading.Event) -> None:
    may_end.set()
    for question in tools._late[1]:
        question.reply.result(timeout=5)


def _left(tools: gt.GraphTools) -> int:
    return tools._left(1, 60_000)


def _whole(tools: gt.GraphTools) -> bool:
    [calls] = tools.asked.values()
    return not _late_questions([call for call in calls if call["tool"] != gt.FOUND])


def test_what_came_too_late_goes_out_with_the_next_answer_once(agent) -> None:
    slow = _Slow()
    with agent(slow) as (tools, ask):
        assert ask(gt.CHANGES).startswith("No answer within")
        before = ask("context", symbol="total")
        assert "raise ValueError('empty')" in before and LIST.strip() not in before
        _ready(tools, slow.may_end)
        after = ask("context", symbol="pay")
        assert "def pay(" in after and after.count(LIST.strip()) == 1
        assert LIST.strip() not in ask("context", symbol="total")
        assert _whole(tools) and slow.asked == 1


def test_who_asks_again_by_the_same_words_gets_it_once(agent) -> None:
    slow = _Slow()
    with agent(slow) as (tools, ask):
        assert ask(gt.CHANGES).startswith("No answer within")
        _ready(tools, slow.may_end)
        assert ask(gt.CHANGES).count(LIST.strip()) == 1
        assert LIST.strip() not in ask("context", symbol="total")
        assert _whole(tools)


def test_what_nobody_heard_is_paid_for_by_nobody(agent) -> None:
    slow, quick = _Slow(), _Slow()
    quick.may_end.set()
    with agent(quick) as (tools, ask):
        assert LIST.strip() in ask(gt.CHANGES)
        paid = _left(tools)
    with agent(slow) as (tools, ask):
        ask(gt.CHANGES)
        _ready(tools, slow.may_end)
        assert _left(tools) > paid + 500  # nothing has gone out
        ask(gt.FOUND, **BUG)
        assert paid - 60 < _left(tools) <= paid  # once, with its heading


def test_a_finding_that_is_handed_in_brings_it_too(agent) -> None:
    """For many agents that is the last call before they write."""
    slow = _Slow()
    with agent(slow) as (tools, ask):
        ask(gt.CHANGES)
        _ready(tools, slow.may_end)
        said = ask(gt.FOUND, **BUG)
        assert "Noted, 1 in all." in said and said.count(LIST.strip()) == 1 and _whole(tools)


def test_with_little_room_the_late_answer_is_no_last_round(agent, monkeypatch) -> None:
    slow = _Slow()
    monkeypatch.setattr(gt, "A_TURN", 0)
    with agent(slow, gt.Clock(600, gt._TOO_LITTLE + 1_500, 1_000, flows.AGAIN)) as (tools, ask):
        ask(gt.CHANGES)
        _ready(tools, slow.may_end)
        again = ask(gt.CHANGES)
        assert "relied on at shop/api.py:4" in again and "The next round of questions is the last one" in again


def _fills_the_room(monkeypatch) -> gt.Clock:
    """``context`` answers with more than there is room for."""
    answer = gt.answer
    monkeypatch.setattr(gt, "answer", lambda *asked, **how: "a line\n" * 9_000 if asked[2] == "context" else answer(*asked, **how))
    return gt.Clock(600, 6_000, 1_000, flows.AGAIN)


def test_beside_an_answer_that_fills_the_room_the_one_asked_for_first_has_its_share(agent, monkeypatch) -> None:
    slow = _Slow()
    with agent(slow, _fills_the_room(monkeypatch)) as (tools, ask):
        ask(gt.CHANGES)
        _ready(tools, slow.may_end)
        said = ask("context", symbol="total")
        assert said.count(LIST.strip()) == 1 and said.count(gt._CUT) == 1 and _whole(tools)
        assert sum(call["chars"] for call in tools.asked[1]) == len(said)  # each length is counted once


def test_what_there_is_no_room_for_is_told_and_not_taken_for_given(agent, monkeypatch) -> None:
    slow = _Slow()
    with agent(slow, _fills_the_room(monkeypatch)) as (tools, ask):
        ask(gt.CHANGES)
        assert gt._CUT in ask("context", symbol="total")
        _ready(tools, slow.may_end)
        assert ask(gt.FOUND, **BUG) == "Noted, 1 in all." and not _whole(tools)


def test_who_asks_again_when_there_is_no_room_is_refused_and_it_is_told(agent, monkeypatch) -> None:
    slow = _Slow()
    with agent(slow, _fills_the_room(monkeypatch)) as (tools, ask):
        ask(gt.CHANGES)
        ask("context", symbol="total")
        _ready(tools, slow.may_end)
        assert ask(gt.CHANGES) == gt._WIDE_USED
        assert "with 1 question still open; it never got the answer to changes()" in _late_questions(tools.asked[1])
        tools._ends[1] = tools._turns[1] - 1
        assert ask(gt.CHANGES) == tools.no_more  # what holds now, not when it was asked first


def test_an_answer_of_which_nothing_had_room_is_told_as_open_also_in_time(agent) -> None:
    """Of two in one turn the first can take all that is left."""
    with agent(lambda: LIST, gt.Clock(600, 6_000, 1_000, 0.0)) as (tools, ask):
        for left in (100, 10):  # tokens
            tools._given[1] = 5_000 - left
            said = ask("search", pattern="total")
            assert ("shop/cart.py" in said) == _whole(tools) == (left == 100), said
        assert said.startswith(gt._CUT)  # the agent reads what it did
        assert "shop/pay.py:1-3" in ask("context", symbol=["total", "shop/pay.py:1-3"])
        assert tools.asked[1][-1]["not_shown"] == ["total"]


def test_of_several_names_those_behind_the_cut_are_told_as_open(agent) -> None:
    names = ["total", "pay", "pay_route"]
    with agent(lambda: LIST, gt.Clock(600, 6_000, 1_000, 0.0)) as (tools, ask):
        whole = ask("context", symbol=names)
        assert _whole(tools) and "not_shown" not in tools.asked[1][-1]
        assert ask("context", symbol=["total", {}]).startswith("context could not answer")  # an answer, as before
        tools._given[1] = 5_000 - estimate_tokens(whole) // 2
        said = ask("context", symbol=names)
        assert said.startswith("=== total\n") and gt._CUT in said and "=== pay_route\n" not in said
        assert "pay_route" in tools.asked[1][-1]["not_shown"] and "total" not in tools.asked[1][-1]["not_shown"] and not _whole(tools)
        for left in range(1, estimate_tokens(whole), 5):  # wherever the cut falls: who reads a name's heading alone has nothing of it
            tools._given[1] = 5_000 - left
            said = ask("context", symbol=names).split("\n\n[")[0]
            has = [name for name in names if said.partition(f"=== {name}\n")[2].strip() not in ("", gt._CUT)]
            assert tools.asked[1][-1].get("not_shown", []) == [name for name in names if name not in has]


def test_a_name_beside_lines_is_told_when_there_was_room_for_the_lines_alone(agent, monkeypatch) -> None:
    places, may_end = gt._with_places, threading.Event()
    monkeypatch.setattr(gt, "_with_places", lambda *asked: (may_end.wait(30), places(*asked))[1])
    with agent(lambda: LIST) as (tools, ask):
        assert ask("context", symbol=["total", "shop/pay.py:1-3"]).startswith("No answer within")
        _ready(tools, may_end)
        tools._given[1] = 59_000
        said = ask(gt.FOUND, **BUG)
        assert "shop/pay.py:1-3" in said and gt._CUT in said and not _whole(tools)
        assert tools.asked[1][0]["not_shown"] == ["total"]  # so the lines count as opened, and the name does not


def test_who_asked_in_its_last_round_hears_it_though_it_may_ask_no_more(agent, monkeypatch) -> None:
    slow = _Slow()
    monkeypatch.setattr(gt, "A_TURN", 0)  # each successive question begins its own round
    with agent(slow, gt.Clock(600, gt._TOO_LITTLE + 900, 1_000, flows.AGAIN)) as (tools, ask):
        assert "The next round of questions is the last one" in ask("context", symbol="total")
        assert ask(gt.CHANGES).startswith("No answer within")
        _ready(tools, slow.may_end)
        said = ask("context", symbol="pay")
        assert said.startswith(tools.no_more) and said.count("relied on at shop/api.py:4") > 10
        assert "never got" not in _late_questions(tools.asked[1])


def test_what_the_others_found_is_not_lost_with_it(agent) -> None:
    slow, board = _Slow(), gt.Board()
    other = board.join()
    with agent(slow, board=board) as (tools, ask):
        board.add(other, BUG | {"what": "found by the other"})
        said = [ask(gt.CHANGES)]
        _ready(tools, slow.may_end)
        said += [ask("context", symbol="total"), ask("context", symbol="pay")]
        assert sum("found by the other" in one for one in said) == 1


def test_two_that_come_late_go_out_together_each_by_its_name(agent, monkeypatch) -> None:
    slow, answer = _Slow(), gt.answer

    def waits(report, repo, tool, args, *more, **how):
        if tool == "impact":
            assert slow.may_end.wait(30)
        return answer(report, repo, tool, args, *more, **how)

    monkeypatch.setattr(gt, "answer", waits)
    with agent(slow) as (tools, ask):
        assert ask(gt.CHANGES).startswith("No answer within") and ask("impact", symbol="total").startswith("No answer within")
        _ready(tools, slow.may_end)
        said = ask("context", symbol="total")
        assert "=== changes()" in said and '=== impact(symbol="total")' in said and said.count(LIST.strip()) == 1 and _whole(tools)


def test_the_same_question_twice_at_one_moment_is_answered_once(agent) -> None:
    slow = _Slow()
    with agent(slow) as (tools, ask), ThreadPoolExecutor(2) as pool:
        assert all(said.startswith("No answer within") for said in pool.map(ask, [gt.CHANGES] * 2))
        _ready(tools, slow.may_end)
        assert ask("context", symbol="total").count(LIST.strip()) == 1 and LIST.strip() not in ask("context", symbol="pay")
        assert _whole(tools)


def test_who_heard_it_once_has_it_though_it_asks_again_and_is_not_answered(agent) -> None:
    slow = _Slow()
    slow.may_end.set()
    with agent(slow) as (tools, ask):
        assert LIST.strip() in ask(gt.CHANGES)
        slow.may_end.clear()
        assert ask(gt.CHANGES).startswith("No answer within") and _whole(tools)
        assert ask("context", symbol="total") and _whole(tools)
        slow.may_end.set()


def test_a_finding_alone_does_not_start_the_time_for_questions(agent) -> None:
    with agent(lambda: LIST) as (tools, ask):
        assert ask(gt.FOUND, **BUG) == "Noted, 1 in all." and tools.left(1) is None


def test_a_review_that_ends_does_not_wait_for_a_late_answer_and_ends_its_git(changed_shop, monkeypatch, capsys) -> None:  # noqa: F811
    repo = changed_shop
    monkeypatch.setattr(gt, "ANSWER_WITHIN", 0.3)
    begun = list[subprocess.Popen[bytes]]()

    def slow(*_of: Any, **_how: Any) -> str:
        children = current.get()
        assert children is not None
        begun.append(children.git(["sleep", "60"], cwd=None, env=None, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        return str(begun[0].wait())

    def ask(_prompt: str, _model: str, *, mcp: list[str], **_more: Any) -> str:
        args = next(json.loads(v.split("=", 1)[1]) for v in mcp if ".args=" in v)
        assert gt._ask(args[args.index("--socket") + 1], 1, "impact", {"symbol": "total"}).startswith("No answer within")
        return '{"issues": []}'

    monkeypatch.setattr(gt, "answer", slow)
    began = time.monotonic()
    said = _run(repo, monkeypatch, capsys, ask)
    assert time.monotonic() - began < 30 and [one.wait(5) for one in begun] == [-signal.SIGKILL]
    assert any('impact(symbol="total")' in why for why in said["open"]), said["open"]


def test_what_no_later_answer_brought_is_told_and_no_whole_review(changed_shop, monkeypatch, capsys) -> None:  # noqa: F811
    repo = changed_shop
    monkeypatch.setattr(gt, "ANSWER_WITHIN", 0.3)
    may_end, altered, runs, made = threading.Event(), one_reader.altered, list[one_reader.Run](), one_reader._run

    def slow(*of: Any, **how: Any) -> str:
        assert may_end.wait(30)
        return altered(*of, **how)

    def ask(_prompt: str, _model: str, *, mcp: list[str], **_more: Any) -> str:
        args = next(json.loads(v.split("=", 1)[1]) for v in mcp if ".args=" in v)
        assert gt._ask(args[args.index("--socket") + 1], 1, gt.CHANGES, {}).startswith("No answer within")
        may_end.set()
        time.sleep(0.3)
        return '{"issues": []}'

    monkeypatch.setattr(one_reader, "altered", slow)
    monkeypatch.setattr(one_reader, "_run", lambda *of: (runs.append(run := made(*of)), run)[1])
    said = _run(repo, monkeypatch, capsys, ask)
    assert [run.complete for run in runs] == [False]
    assert "it never got the answer to changes(), which was not ready in time" in said["open"], said["open"]


def test_a_place_that_was_heard_of_stays_shown_when_another_answer_with_it_is_lost(agent) -> None:
    """An issue that cites a place which no answer has shown counts as unverified."""
    heard = list[str]()
    with agent(lambda: LIST) as (tools, ask):

        class _Gone(io.BytesIO):
            def write(self, _line: Any) -> int:
                heard.append(ask("context", symbol="total"))  # between the booking of the lost one and its writing
                raise BrokenPipeError

        asked = {"tool": "context", "args": {"symbol": ["total", "pay"]}, "draw": 1}
        gt.serve_one(tools, io.BytesIO(json.dumps(asked).encode() + b"\n"), _Gone())
        shown = tools.draw(1)["sites"]
    assert "shop/cart.py" in heard[0] and "def pay(" not in heard[0]
    assert shown == sorted(gt.sites(heard[0]))  # and what the lost one alone had is not


def test_who_goes_away_before_the_answer_leaves_no_traceback(agent, capfd, monkeypatch) -> None:
    slow = _Slow()
    with agent(slow) as (tools, ask):
        queued = threading.Event()
        wait_for = tools.wait_for

        def enqueue(draw, question):
            wait_for(draw, question)
            question.reply.add_done_callback(lambda _: queued.set())

        monkeypatch.setattr(tools, "wait_for", enqueue)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as gone:
            gone.connect(str(tools.socket))
            gone.sendall((json.dumps({"tool": gt.CHANGES, "args": {}, "draw": 1}) + "\n").encode())
        slow.may_end.set()
        assert queued.wait(5)
        assert LIST.strip() in ask("context", symbol="total")  # it was not given, so it still comes
    assert "Traceback" not in capfd.readouterr().err
