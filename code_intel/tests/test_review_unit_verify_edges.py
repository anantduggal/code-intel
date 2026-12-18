"""Edge cases of unit review's verify step and run, on the real unit builder: where a finding is placed, what drops it,
what a failure does, and how places merge. The models are fakes; the rules pinned are the unit review's own:

- a finding is verified in the unit that shows its line on its side, its own diff or body before a neighbour's;
- it is dropped only on "yes, wrong at this commit" with a proof quoted from code the checker was shown (whitespace
  and case aside); anything else keeps it: "no" confirmed, an unquoted "yes", and unsure for any other answer, an
  empty or non-JSON one, or a call that raises;
- a kept finding the checker says the base already had becomes pre-existing, unless it is a blocker;
- a unit call that raises stops the whole review, loudly, never a partial result;
- two claims within NEAR_LINES on one path are one place (the first unit's wording), as in a whole-PR review.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from typing import Any

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.review import backend, unit_pass
from code_intel.review.engine import review
from code_intel.review.issues import Issue
from code_intel.review.model import Report
from code_intel.tests.conftest import GitRepo

# head lines: 1 LIMIT, 8-11 g (new), 14-15 class Order and its field, 17-18 double, 19-20 the __main__ block.
# base lines: 8-9 old_api (removed), 12-13 class Order and its field, 15-16 double, 17-18 the __main__ block.
BASE = """LIMIT = 10


def f():
    return LIMIT


def old_api():
    return {"a": 1, "b": 2, "c": 3}


class Order:
    total: int

    def double(self):
        return self.total * 2
if __name__ == "__main__":
    print(f())
"""
HEAD = """LIMIT = 20


def f():
    return LIMIT


def g(x):
    if x:
        return 1
    return 0


class Order:
    total: float

    def double(self):
        return self.total * 3
if __name__ == "__main__":
    print(f(), g(1))
"""


def _shop(repo: GitRepo) -> GitRepo:
    repo.write("shop/__init__.py", "")
    repo.write("shop/other.py", "def keep():\n    return 1\n")
    repo.write("shop/m.py", BASE)
    repo.commit("base")
    repo.write("shop/m.py", HEAD)
    repo.commit("head")
    return repo


@pytest.fixture(scope="module")
def shop(tmp_path_factory) -> tuple[GitRepo, Report, list[Any]]:
    """The change, its report and its units with the graph, built once: the tests that use it only read them."""
    repo = _shop(GitRepo(tmp_path_factory.mktemp("verify") / "shop"))
    report = review(repo.path, "HEAD~1..HEAD")
    units, _ = unit_pass.build_units(report, graph=True, repo=repo.path)
    return repo, report, units


def _issue(line: int, side: str = "", severity: str = "major", path: str = "shop/m.py") -> Issue:
    return Issue(severity, path, line, f"something goes wrong at line {line}", side=side)


def _answers(*replies: str | Exception) -> tuple[Callable[[str, str], str], list[str]]:
    """A fake model that gives *replies* in turn (an exception is raised) and keeps every prompt it was asked."""
    asked: list[str] = []
    todo = list(replies)

    def complete(prompt: str, _model: str) -> str:
        asked.append(prompt)
        reply = todo.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    return complete, asked


def _said(wrong: str, proof: str = "", at_base: str = "") -> str:
    return json.dumps({"wrong_at_this_commit": wrong, "proof": proof} | ({"at_base": at_base} if at_base else {}))


# --- where a finding is verified ------------------------------------------------------------------------------------


def test_the_units_of_the_fixture_are_what_the_placement_cases_assume(shop):
    _, _, units = shop
    assert [(u.qual, u.kind) for u in units] == [
        ("<module>", "module"),
        ("g", "function"),
        ("old_api", "removed"),
        ("Order", "class"),
        ("Order.double", "method"),
    ]


@pytest.mark.parametrize(
    ("line", "side", "qual"),
    [
        (9, "", "g"),  # head line 9 is g's; base line 9 (old_api's) is another line
        (9, "LEFT", "old_api"),  # a removed line: the removed unit
        (1, "", "<module>"),
        (20, "", "<module>"),
        (15, "", "Order"),  # a class field line: the class unit
        (13, "LEFT", "Order"),  # the field as it was
        (16, "LEFT", "Order.double"),  # double's removed line
        (17, "", "Order.double"),
        (18, "", "Order.double"),  # double's own changed line, though the module unit shows it as context
    ],
)
def test_a_finding_is_verified_in_the_unit_whose_own_change_holds_its_line(shop, line, side, qual):
    _, _, units = shop
    unit = unit_pass._unit_of(units, _issue(line, side))
    assert unit is not None and unit.qual == qual


def test_a_finding_outside_every_unit_is_verified_in_none_and_recorded_apart(git_repo):
    repo = _shop(git_repo("shop"))
    report = review(repo.path, "HEAD~1..HEAD")
    ran = unit_pass.run(report, lambda _p, _m: '{"verdict": "no bug", "issues": []}', "m", repo=repo.path)
    complete, _ = _answers(_said("no", "return 1"), _said("no", "if x:"))
    _, records = unit_pass.verify(repo.path, report, [_issue(1, path="shop/other.py"), _issue(9)], ran.units, complete, "c")
    unit_pass.record(report, ran, records, graph=True, verify_calls=len(records))
    assert [r["unit"] for r in records] == ["", "shop/m.py:g:Function"]
    assert [(v["path"], v["line"]) for v in report.stats["unit_review_unplaced_verify"]] == [("shop/other.py", 1)]
    by_id = {r["id"]: r["verify"] for r in report.stats["units"]}
    assert [(v["line"], v["outcome"]) for v in by_id["shop/m.py:g:Function"]] == [(9, "confirmed")]
    assert all(not v for k, v in by_id.items() if k != "shop/m.py:g:Function")


# --- what drops a finding -------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("reply", "outcome", "proof"),
    [
        (_said("yes", "if x:"), "dropped", "if x:"),
        (_said("YES", "if x:"), "dropped", "if x:"),  # case aside
        (_said(" yes ", "   if    x:  "), "dropped", "if x:"),  # whitespace aside
        ('Checked it. {"wrong_at_this_commit": "yes", "proof": "return 0"} Done.', "dropped", "return 0"),  # prose around
        (_said("yes", ""), "unquoted-yes", ""),  # a yes with no proof drops nothing
        (_said("yes", "if y:"), "unquoted-yes", "if y:"),  # nor one quoting code it was not shown
        (_said("no", "if x:"), "confirmed", "if x:"),
        (_said("unsure"), "unsure", ""),
        ("", "unsure", ""),  # an empty answer
        ("the finding looks wrong to me", "unsure", ""),  # no JSON at all
        ('{"wrong_at_this_commit": ', "unsure", ""),  # broken JSON
        (RuntimeError("rate limited"), "unsure", "verify failed: RuntimeError"),  # the call raised
    ],
)
def test_a_finding_is_dropped_only_by_a_yes_quoting_shown_code(shop, reply, outcome, proof):
    repo, report, units = shop
    complete, asked = _answers(reply)
    kept, records = unit_pass.verify(repo.path, report, [_issue(9)], units, complete, "checker-x")
    assert len(asked) == 1
    assert [(r["outcome"], r["kept"], r["answer"]["proof"]) for r in records] == [(outcome, outcome != "dropped", proof)]
    assert len(kept) == (0 if outcome == "dropped" else 1)


def test_a_dropped_finding_stays_dropped_whatever_it_says_of_the_base(shop):
    repo, report, units = shop
    complete, _ = _answers(_said("yes", "if x:", at_base="yes"))
    kept, records = unit_pass.verify(repo.path, report, [_issue(9)], units, complete, "c")
    assert kept == [] and records[0]["outcome"] == "dropped"


@pytest.mark.parametrize(("severity", "after"), [("major", "pre-existing"), ("minor", "pre-existing"), ("blocker", "blocker")])
def test_a_kept_finding_the_base_already_had_is_pre_existing_unless_a_blocker(shop, severity, after):
    repo, report, units = shop
    complete, _ = _answers(_said("no", "if x:", at_base="yes"))
    [issue], _ = unit_pass.verify(repo.path, report, [_issue(9, severity=severity)], units, complete, "c")
    assert issue.severity == after


def test_a_long_proof_is_cut_in_the_record_only(shop):
    repo, report, units = shop
    long = "x" * (unit_pass.ANSWER_CHARS + 50)
    complete, _ = _answers(_said("yes", long))
    kept, records = unit_pass.verify(repo.path, report, [_issue(9)], units, complete, "c")
    assert len(kept) == 1 and records[0]["outcome"] == "unquoted-yes"
    assert len(records[0]["answer"]["proof"]) == unit_pass.ANSWER_CHARS


@pytest.mark.xfail(strict=True, reason="known gap the owner deferred (17:2x): the diff's removed rows count as quotable")
def test_a_yes_quoting_only_code_the_change_removed_drops_nothing(shop):
    """'total: int' is base code, shown only as the class unit's removed diff row: not code at this commit."""
    repo, report, units = shop
    complete, _ = _answers(_said("yes", "total: int"))
    _, records = unit_pass.verify(repo.path, report, [_issue(15)], units, complete, "c")
    assert records[0]["outcome"] == "unquoted-yes"


# --- calls, order, failures -----------------------------------------------------------------------------------------


def test_one_verify_call_per_finding_in_order_each_asked_about_its_own_place(shop):
    repo, report, units = shop
    issues = [_issue(18), _issue(9), _issue(9, "LEFT"), _issue(15)]
    complete, asked = _answers(*[_said("no", "if x:")] * len(issues))
    _, records = unit_pass.verify(repo.path, report, issues, units, complete, "c", workers=1)  # asked in call order
    assert len(asked) == len(issues) == len(records)
    assert [(r["line"], r["unit"].split(":")[1]) for r in records] == [(18, "Order.double"), (9, "g"), (9, "old_api"), (15, "Order")]
    assert all(f"shop/m.py:{i.line}: something goes wrong at line {i.line}" in p for i, p in zip(issues, asked))


def _by_unit(replies: dict[str, list[dict[str, Any]]], units: list[Any]) -> Callable[[str, str], str]:
    """A fake reviewer that answers each unit's prompt with the issues *replies* gives for its symbol."""
    headers = {u.qual: str(u.fields()["unit"]) for u in units}

    def complete(prompt: str, _model: str) -> str:
        qual = min((q for q, h in headers.items() if h in prompt), key=lambda q: prompt.index(headers[q]))  # its own, first
        found = replies.get(qual, [])
        return json.dumps({"verdict": "bug" if found else "no bug", "issues": found})

    return complete


def _claim(line: int, what: str) -> dict[str, Any]:
    return {"path": "shop/m.py", "line": line, "what": what, "evidence": [], "fix": "", "confidence": 7}


def test_claims_of_two_units_within_near_lines_are_one_place_with_the_first_units_wording(shop):
    _, report, units = shop
    replies = {
        "<module>": [_claim(20, "the __main__ block prints g(1)")],
        "Order.double": [_claim(18, "double now triples")],  # |18 - 20| <= NEAR_LINES: the module's place
        "g": [_claim(9, "g(0) returns 0, not None")],
    }
    ran = unit_pass.run(report, _by_unit(replies, units), "m", repo=shop[0].path)
    assert [(c["line"], c["what"], c["unit"]) for c in ran.issues] == [
        (20, "the __main__ block prints g(1)", "shop/m.py:<module>"),
        (9, "g(0) returns 0, not None", "shop/m.py:g:Function"),
    ]
    assert ran.calls == len(units)


def test_a_unit_review_is_the_same_twice(shop):
    repo, report, units = shop
    replies = {"g": [_claim(9, "g(0) returns 0")], "Order": [_claim(15, "total is a float now")]}

    def once() -> tuple[list[Any], list[Any]]:
        ran = unit_pass.run(report, _by_unit(replies, units), "m", repo=repo.path)
        issues = [_issue(c["line"]) for c in ran.issues]
        complete, _ = _answers(*[_said("no", "if x:")] * len(issues))
        return [(c["unit"], c["line"]) for c in ran.issues], unit_pass.verify(repo.path, report, issues, ran.units, complete, "c")[1]

    assert once() == once()


def test_past_max_units_the_largest_diffs_are_reviewed_and_the_rest_recorded_as_cut(shop):
    repo, report, units = shop
    ran = unit_pass.run(report, lambda _p, _m: '{"verdict": "no bug", "issues": []}', "m", repo=repo.path, max_units=2)
    size = {u.id: len(str(u.fields()["diff"]).splitlines()) for u in units}
    cut = [s["unit"] for s in ran.skipped if "unit" in s]
    assert len(ran.units) == 2 and ran.calls == 2 and len(cut) == len(units) - 2
    assert all(s["reason"] == "past 2 units" for s in ran.skipped if "unit" in s)
    assert min(size[u.id] for u in ran.units) >= max(size[c] for c in cut)
    assert [u.id for u in ran.units] == [u.id for u in units if u.id not in cut]  # the builder's order kept


def test_a_unit_call_that_fails_stops_the_whole_review_with_no_partial_result(git_repo, monkeypatch):
    repo = _shop(git_repo("shop"))
    calls: list[str] = []
    lock = threading.Lock()  # unit calls run several at once: exactly one of them is the second

    def complete(prompt: str, _model: str) -> str:
        with lock:
            calls.append(prompt)
            second = len(calls) == 2
        if second:
            raise RuntimeError("the model went away")
        return '{"verdict": "bug", "issues": [{"path": "shop/m.py", "line": 1, "what": "LIMIT doubled", "evidence": []}]}'

    monkeypatch.setattr(backend, "pick", lambda _name: ("fake", complete))
    monkeypatch.setattr(backend, "checker", lambda _name: pytest.fail("no verify after a failed unit"))
    res = CliRunner().invoke(cli, ["review", "HEAD~1..HEAD", "--repo", str(repo.path), "--no-cache", "--units", "--format", "json"])
    assert res.exit_code == 2
    assert "the unit review failed (RuntimeError: the model went away)" in res.stderr
    assert res.stdout.strip() == ""  # nothing of the first unit's finding is printed as if the review had run
