"""Unit review runs its unit calls, and its verify calls, several at once (:data:`unit_pass.UNIT_WORKERS`). What it
gives must not depend on that: the same claims (each place once, the first unit's wording), records, counts and
verify outcomes as one call at a time; a failed unit stops the review with the first failed unit's error in unit
order, and the calls queued behind it are cancelled. The fakes answer by prompt, never by call order."""

from __future__ import annotations

import json
import threading
from concurrent.futures import ALL_COMPLETED, wait
from typing import Any

import pytest

from code_intel.review import latency, unit_pass
from code_intel.review.engine import review
from code_intel.review.issues import Issue
from code_intel.review.latency import in_order
from code_intel.review.model import Report
from code_intel.tests.conftest import GitRepo
from code_intel.tests.test_review_unit_verify_edges import _claim, _said, _shop


@pytest.fixture(scope="module")
def change(tmp_path_factory) -> tuple[GitRepo, Report, list[Any]]:
    """Five units (a module block, a new function, a removed one, a class and a method), built once."""
    repo = _shop(GitRepo(tmp_path_factory.mktemp("parallel") / "shop"))
    report = review(repo.path, "HEAD~1..HEAD")
    units, _ = unit_pass.build_units(report, graph=True, repo=repo.path)
    return repo, report, units


def _reviewer(units: list[Any], *, last: str = "", fail: tuple[str, ...] = ()):
    """A fake reviewer keyed by each unit's own header in its prompt. Its first reply for g holds no answer, so g is
    asked again; the unit named *last* answers when all others have, and those in *fail* raise, each after the one before."""
    headers = {u.qual: str(u.fields()["unit"]) for u in units}
    replies = {
        "<module>": [_claim(20, "the __main__ block prints g(1)")],
        "Order.double": [_claim(18, "double now triples")],
        "g": [_claim(9, "g(0) returns 0, not None")],
    }
    asked: dict[str, int] = {}
    ended = {qual: threading.Event() for qual in headers}

    def complete(prompt: str, _model: str) -> str:
        qual = min((q for q, h in headers.items() if h in prompt), key=lambda q: prompt.index(headers[q]))
        asked[qual] = asked.get(qual, 0) + 1  # one unit's calls run on one thread, one after another
        if qual in fail:
            assert all(ended[q].wait(10) for q in fail[: fail.index(qual)])
            if asked[qual] == 2:  # a call that raises is made once more
                ended[qual].set()
            raise ValueError(f"model down for {qual}")
        if qual == last:
            assert all(ended[q].wait(10) for q in headers if q != last)
        if qual == "g" and asked[qual] == 1:
            return "I could not finish."
        ended[qual].set()
        found = replies.get(qual, [])
        return json.dumps({"verdict": "bug" if found else "no bug", "issues": found})

    return complete


def _checker(prompt: str, _model: str) -> str:
    """A fake verifier keyed by the finding's own words in its prompt: an unquoted yes, a no, and a call that fails."""
    if "g(0) returns 0, not None" in prompt:
        return _said("yes", "nothing the checker was shown", at_base="yes")
    if "the __main__ block prints g(1)" in prompt:
        raise TimeoutError("checker timed out")
    return _said("no", "", at_base="no")


def _review_at(change, workers: int) -> tuple[Any, list[Any], list[dict[str, Any]], list[tuple[str, str, str]]]:
    repo, report, _ = change
    # at once, the first unit answers last: put together as the calls finish, the method's would stand first
    ran = unit_pass.run(report, _reviewer(change[2], last="<module>" if workers > 1 else ""), "m", repo=repo.path, workers=workers)
    issues = [Issue("major", c["path"], c["line"], c["what"]) for c in ran.issues]
    kept, records = unit_pass.verify(repo.path, report, issues, ran.units, _checker, "c", workers=workers)
    return ran, [{k: v for k, v in r.items() if k != "seconds"} for r in ran.records], records, [(i.proof, i.what, i.why) for i in kept]


def test_units_and_verify_calls_at_once_give_what_one_at_a_time_gives(change):
    one, one_records, one_verify, one_kept = _review_at(change, workers=1)
    many, many_records, many_verify, many_kept = _review_at(change, workers=unit_pass.UNIT_WORKERS)

    assert many.issues == one.issues and many.issues[0]["what"] == "the __main__ block prints g(1)"
    assert many_records == one_records and (many.calls, many.retries) == (one.calls, one.retries) == (6, 1)
    assert many_verify == one_verify and many_kept == one_kept
    assert [r["outcome"] for r in many_verify] == ["unsure", "unquoted-yes", "confirmed"]  # a failed call keeps its finding
    assert many_kept[1][0] == "pre-existing"  # the base already had it


def test_failed_units_are_left_out_in_unit_order_and_the_others_reviewed(change, monkeypatch, capsys):
    repo, report, units = change
    monkeypatch.setattr(unit_pass, "_wait", lambda _s: None)
    # g comes before Order in unit order; Order fails first in time, g later
    complete = _reviewer(units, fail=("Order", "g"))
    ran = unit_pass.run(report, complete, "m", repo=repo.path, workers=unit_pass.UNIT_WORKERS)
    assert [f["unit"].split(":")[1] for f in ran.failed] == ["g", "Order"]  # unit order, not the order they failed in
    assert {f["reason"] for f in ran.failed} == {"the error output has the reason"} and "model down for" in capsys.readouterr().err
    verdicts = {r["id"].split(":")[1]: r["verdict"] for r in ran.records}
    assert verdicts["Order.double"] == verdicts["<module>"] == "bug" and ran.issues  # the others are reviewed


def test_after_a_failed_call_no_call_starts(monkeypatch):
    started: list[int] = []
    lock = threading.Lock()
    seen = threading.Event()

    def waits(futures, return_when=ALL_COMPLETED):  # for the running ones after the failure was seen: until then they run
        if return_when == ALL_COMPLETED:
            seen.set()
        return wait(futures, return_when=return_when)

    monkeypatch.setattr(latency, "wait_heard", waits)

    def call(n: int):
        def go() -> int:
            with lock:
                started.append(n)
            if n == 0:
                raise ValueError("first call failed")
            if not seen.wait(10):  # nobody closed the pool: the rest need not wait as well
                seen.set()
            return n

        return go

    with pytest.raises(ValueError, match="first call failed"):
        in_order([call(n) for n in range(40)], workers=2)
    assert len(started) <= 3  # the failed one, one beside it, one that took its place; the calls behind them never run


def test_calls_at_once_overlap_and_keep_their_order():
    # No clock: all six calls must be running at once to pass the barrier, and then they finish last call first.
    inside = threading.Barrier(6)
    finished = [threading.Event() for _ in range(6)]

    def call(n: int):
        def go() -> int:
            inside.wait(timeout=60)  # BrokenBarrierError unless all six run at once
            if n + 1 < len(finished):
                assert finished[n + 1].wait(timeout=60)  # the call after this one finishes first
            finished[n].set()
            return n

        return go

    assert in_order([call(n) for n in range(6)], workers=6) == list(range(6))


def test_the_run_records_how_many_calls_it_made_at_once(change):
    repo, report, units = change
    ran = unit_pass.run(report, _reviewer(units), "m", repo=repo.path)
    unit_pass.record(report, ran, [], graph=True, verify_calls=0)
    assert report.stats["unit_review"]["workers"] == unit_pass.UNIT_WORKERS
