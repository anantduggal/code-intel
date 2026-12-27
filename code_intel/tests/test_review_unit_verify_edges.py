"""Edge cases of unit review's verify step and run, on the real unit builder: where a finding is placed, what drops it,
what a failure does, and how places merge. The models are fakes; the rules pinned are the unit review's own:

- a finding is verified in the unit that shows its line on its side, its own diff or body before a neighbour's;
- it is dropped only on "yes, wrong at this commit" with a proof quoted from code the checker was shown (whitespace
  and case aside); anything else keeps it: "no" confirmed, an unquoted "yes", and unsure for any other answer, an
  empty or non-JSON one, or a call that raises;
- a kept finding the checker says the base already had becomes pre-existing, unless it is a blocker;
- a unit call that raises stops the whole review, loudly, never a partial result;
- two claims near each other on one path are two; which of them say one problem is asked of all issues, as in a whole-PR review.
"""

from __future__ import annotations

import json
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
from code_intel.tests.test_review_issues import FLAGGED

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


def _issue(line: int, side: str = "", proof: str = "major", path: str = "shop/m.py") -> Issue:
    return Issue(proof, path, line, f"something goes wrong at line {line}", side=side)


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


@pytest.mark.parametrize(("proof", "after"), [("major", "pre-existing"), ("minor", "pre-existing"), ("blocker", "blocker")])
def test_a_kept_finding_the_base_already_had_is_pre_existing_unless_a_blocker(shop, proof, after):
    repo, report, units = shop
    complete, _ = _answers(_said("no", "if x:", at_base="yes"))
    [issue], _ = unit_pass.verify(repo.path, report, [_issue(9, proof=proof)], units, complete, "c")
    assert issue.proof == after


def test_a_long_proof_is_cut_in_the_record_only(shop):
    repo, report, units = shop
    long = "x" * (unit_pass.ANSWER_CHARS + 50)
    complete, _ = _answers(_said("yes", long))
    kept, records = unit_pass.verify(repo.path, report, [_issue(9)], units, complete, "c")
    assert len(kept) == 1 and records[0]["outcome"] == "unquoted-yes"
    assert len(records[0]["answer"]["proof"]) == unit_pass.ANSWER_CHARS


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


def test_claims_of_two_units_a_line_or_two_apart_are_two(shop):
    _, report, units = shop
    replies = {
        "<module>": [_claim(20, "the __main__ block prints g(1)")],
        "Order.double": [_claim(18, "double now triples")],
        "g": [_claim(9, "g(0) returns 0, not None")],
    }
    ran = unit_pass.run(report, _by_unit(replies, units), "m", repo=shop[0].path)
    assert [(c["line"], c["what"], c["unit"]) for c in ran.issues] == [
        (20, "the __main__ block prints g(1)", "shop/m.py:<module>"),
        (9, "g(0) returns 0, not None", "shop/m.py:g:Function"),
        (18, "double now triples", "shop/m.py:Order.double:Method"),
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


def _units_answer(fail: Callable[[str], str | None]) -> Callable[[str, str], str]:
    """A fake model: the whole-change prompt (it has a "## Diff" section) gets one issue; a unit's prompt gets what
    *fail* says for it (an exception's text to raise, "prose" for an unreadable reply), else a bug at line 1."""

    def complete(prompt: str, _model: str) -> str:
        if "## Diff" in prompt:
            return '{"issues": [{"path": "shop/m.py", "line": 1, "what": "LIMIT doubled", "evidence": []}]}'
        why = fail(prompt)
        if why == "prose":
            return "I looked at the unit but could not finish my answer."
        if why:
            raise RuntimeError(why)
        return '{"verdict": "bug", "issues": [{"path": "shop/m.py", "line": 1, "what": "LIMIT doubled", "evidence": []}]}'

    return complete


def _units_review(repo: GitRepo, complete: Callable[[str, str], str], monkeypatch, *extra: str) -> Any:
    monkeypatch.setattr(unit_pass, "_wait", lambda _s: None)
    monkeypatch.setattr(backend, "pick", lambda _name: ("fake", complete))
    return CliRunner().invoke(
        cli, ["review", "HEAD~1..HEAD", "--repo", str(repo.path), "--no-cache", "--units", "--checker", "none", "--format", "json", *extra]
    )


@pytest.mark.parametrize("why", ["prose", "the model went away"], ids=["unreadable twice", "raises twice"])
def test_a_unit_with_no_answer_is_left_out_and_the_review_still_prints(git_repo, monkeypatch, why):
    """Never refused for one unit: that unit is listed with why; the whole-change review and the other units print."""
    repo = _shop(git_repo("shop"))
    res = _units_review(repo, _units_answer(lambda p: why if "double (" in p else None), monkeypatch)
    assert res.exit_code == 0, res.stderr
    data = json.loads(res.stdout)
    [failed] = data["stats"]["units_failed"]
    assert failed["unit"].endswith("Order.double:Method") and ("asked twice" in failed["reason"] or why in failed["reason"])
    assert data["stats"]["unit_review"]["units_failed"] == 1 and data["stats"]["unit_review"]["units"] > 1
    assert ("shop/m.py", 1) in [(i["path"], i["line"]) for i in data["issues"]]  # the rest of the review is there
    assert any(n.startswith("UNIT REVIEW: 1 unit(s) left out") for n in data["notes"])


def test_when_every_unit_fails_the_unit_review_alone_stops_with_the_reason(git_repo, monkeypatch):
    """Nothing reviewed is never a clean pass: with --units-only and no unit answered, the review stops (exit 2)."""
    repo = _shop(git_repo("shop"))
    res = _units_review(
        repo, _units_answer(lambda _p: "the model went away"), monkeypatch, "--units-only", "--out", str(repo.path / "out.json")
    )
    data = json.loads(res.stdout)
    assert (res.exit_code, data["headline"], data["verdict"], data["issues"]) == (2, "This change has no review", "incomplete", [])
    assert (
        json.loads((repo.path / "out.json").read_text())["problems"] == data["problems"] and "the unit review failed" in data["problems"][0]
    )
    assert "the unit review failed (UnitsFailed: every unit failed; the first: the call for the unit" in res.stderr


def test_a_unit_that_a_safety_check_stopped_is_not_sent_again(git_repo, monkeypatch):
    """Each was sent once more after ten seconds, by itself: what OpenAI flags counts on the user's account."""
    sent: list[str] = []

    def stops(prompt: str, _model: str) -> str:
        sent.append(prompt)
        raise backend.WasEnded("codex", FLAGGED)

    res = _units_review(_shop(git_repo("shop")), stops, monkeypatch, "--units-only")
    [problem] = json.loads(res.stdout)["problems"]
    assert res.exit_code == 2 and len(sent) == len(set(sent)) > 1, len(sent)
    assert "safety check ended the run. A second run can go through" in problem and "twice" not in problem and "WasEnded" not in problem
    assert FLAGGED in problem, problem


@pytest.mark.parametrize("stopped", ["double (", ""], ids=["one unit", "every unit"])
def test_beside_the_whole_change_review_a_stopped_unit_is_told_in_the_services_words(git_repo, monkeypatch, stopped):
    """The note ended in the middle of the sentence, before them, and spoke of a retry that a stopped unit does not get."""

    def stops(prompt: str) -> None:
        if stopped in prompt:
            raise backend.WasEnded("codex", FLAGGED)

    res = _units_review(_shop(git_repo("shop")), _units_answer(stops), monkeypatch)
    [note] = [n for n in json.loads(res.stdout)["notes"] if n.startswith("UNIT REVIEW")]
    assert res.exit_code == 0 and FLAGGED in note and "after a retry" not in note and "twice" not in note, note


@pytest.mark.parametrize("why", [FLAGGED, "the model went away"], ids=["stopped", "raises twice"])
def test_a_unit_that_was_read_fewer_times_than_asked_is_named(git_repo, monkeypatch, why):
    """One of its two readings has no answer: half of what is asked of it was missing without a word, but in the JSON's statistics."""
    asked: list[str] = []

    def second(prompt: str) -> str | None:
        asked.append(prompt)
        if "double (" not in prompt or asked.count(prompt) == 1:
            return None
        if why == FLAGGED:
            raise backend.WasEnded("codex", why)
        return why

    res = _units_review(_shop(git_repo("shop")), _units_answer(second), monkeypatch, "--units-only")
    [note] = [n for n in json.loads(res.stdout)["notes"] if n.startswith("UNIT REVIEW: 1 unit(s) read fewer times than asked")]
    assert res.exit_code == 0 and why in note and "Order.double:Method" in note, note


def test_a_finding_whose_check_was_stopped_says_so_and_a_note_says_why(git_repo, monkeypatch):
    """It said "verify failed: WasEnded" and nothing more."""

    def stops(_prompt: str, _model: str) -> str:
        raise backend.WasEnded("codex", FLAGGED)

    monkeypatch.setattr(backend, "checker", lambda _name: ("codex", stops, "codex-x"))
    monkeypatch.setattr(backend, "same_family", lambda _reviewer: None)
    res = _units_review(_shop(git_repo("shop")), _units_answer(lambda _p: None), monkeypatch, "--units-only", "--checker", "auto")
    data = json.loads(res.stdout)
    assert res.exit_code == 0 and "WasEnded" not in res.output
    assert any("verify failed: OpenAI's safety check ended the run" in issue["why"] for issue in data["issues"]), data["issues"]
    [note] = [n for n in data["notes"] if FLAGGED in n]
    assert note.startswith("UNVERIFIED: 1 finding(s) were not checked: OpenAI's safety check ended the run. "), note


def test_when_every_unit_fails_the_whole_change_review_stands_alone(git_repo, monkeypatch):
    """With --units the whole-change review covers the change by itself: a unit review that answered nothing is a
    note, and the review prints what the whole-change draws found."""
    repo = _shop(git_repo("shop"))
    res = _units_review(repo, _units_answer(lambda _p: "the model went away"), monkeypatch)
    assert res.exit_code == 0, res.stderr
    data = json.loads(res.stdout)
    assert ("shop/m.py", 1) in [(i["path"], i["line"]) for i in data["issues"]]
    assert "every unit failed" in data["stats"]["unit_review"]["error"] and data["stats"]["units_added"]["claims"] == 0
    unit_stats = data["stats"]["unit_review"]  # the calls the failed units made still count, and say which failed
    assert unit_stats["call_errors"] > 0 and unit_stats["units_failed"] == unit_stats["units"] >= 1
    assert any(n.startswith("UNIT REVIEW FAILED: no unit's claims are added") for n in data["notes"])
    assert not data["model"].endswith("+ units")


@pytest.mark.parametrize(
    "reply",
    [
        'I read `f"{name}"` and the dict {a: 1} first.\n{"verdict": "bug", "issues": []}',  # braces in the prose
        'Here is my answer:\n```json\n{"verdict": "bug", "issues": []}\n```\nI hope the {notes} help.',  # a brace after
        '{"note": "first, my notes"} and then {"verdict": "bug", "issues": []}',  # an object that is no answer, first
    ],
)
def test_a_reply_with_prose_or_another_object_before_its_json_is_read(reply):
    from code_intel.review.llm import _answer_object

    assert _answer_object(reply)["verdict"] == "bug"


def test_an_answer_that_parsed_before_parses_the_same():
    from code_intel.review.llm import _answer_object

    assert _answer_object('noise {"verdict": "no bug", "issues": [{"path": "a.py", "line": 1}]} noise')["issues"][0]["line"] == 1
    assert _answer_object("no json at all") == {}
