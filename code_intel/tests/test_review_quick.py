"""A review by Codex that writes only the problems: they stand there first, and how each comes about and its fix come below them.

The command is the real one, and a stand-in answers for codex: the searches, two at the same time, and the question about the fixes."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.review import accepted, after, backend, llm
from code_intel.review import cli as command
from code_intel.tests.test_review_issues import API, CART, CART_HEAD, FLAGGED, _no_shell, plays

EMPTY = {"path": "shop/cart.py", "line": 3, "what": "An empty cart gives None.", "severity": "high", "confidence": 9, "new": True}
EMPTY["evidence"] = ["caller shop/api.py:5 checkout"]
OTHER = EMPTY | {"line": 4, "what": "The sum is not rounded.", "severity": "low", "evidence": []}
UNTOUCHED = EMPTY | {"line": 1}  # the change does not write it, so it can be older than the change
SAME = EMPTY | {
    "path": "shop/api.py",
    "line": 5,
    "what": "checkout() adds 1 to None and raises TypeError.",
    "severity": "medium",
    "evidence": [],
}
QUICK = ("--backend", "codex", "--quick")


class Codex:
    """What it answers, by the question; and every question."""

    def __init__(self) -> None:
        self.finds: list[list[dict[str, Any]]] = [[EMPTY, OTHER]]  # one for each search
        self.fixes: Any = {
            "problems": [{"id": 1, "how": "checkout() at shop/api.py:5 adds 1 to it.", "fix": "Return 0."}, {"id": 2, "how": "", "fix": ""}]
        }
        self.asked: list[str] = []
        self.before_fixes = lambda: True
        self.lost = 0  # searches that get no answer
        self.ends = ""  # and what codex says of that
        self.models = ["gpt-6.3-astra", "gpt-6.2-sol"]  # what it lists for this account
        self.accepts: dict[str, str] = {}  # of a problem with these words, the author's words that accept it
        self.as_it_is = ""  # what each search is answered, word for word
        self.lock = threading.Lock()

    def answer(self, prompt: str) -> str:
        with self.lock:
            self.asked.append(prompt)
            if prompt.startswith(accepted.QUESTION.splitlines()[0]):
                rows = [re.match(r"(\d+)\. (.*)", line) for line in prompt.partition("## The problems")[2].splitlines()]
                said = [(m[1], next((words for what, words in self.accepts.items() if what in m[2]), "")) for m in rows if m]
                return json.dumps({"answers": [{"id": int(n), "named": "yes" if words else "no", "words": words} for n, words in said]})
            if not prompt.startswith(after.FIXES.splitlines()[0]):
                if self.lost:
                    self.lost -= 1
                    return ""
                if self.as_it_is:
                    return self.as_it_is
                found = self.finds[0] if len(self.finds) == 1 else self.finds.pop(0)
                return json.dumps({"issues": found})
        return json.dumps(self.fixes) if self.before_fixes() else ""


@pytest.fixture
def codex(monkeypatch) -> Codex:
    it, real_run = Codex(), subprocess.run

    def fake_run(argv, **kw):
        if argv[0] != "codex":
            return real_run(argv, **kw)
        if argv[1] == "features":
            return _no_shell(argv)
        if argv[1:] == ["debug", "models"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps({"models": [{"slug": name} for name in it.models]}), "")
        Path(argv[argv.index("-o") + 1]).write_text(said := it.answer(kw["input"]))
        ended = "" if said else it.ends
        return subprocess.CompletedProcess(
            argv, bool(ended), json.dumps({"type": "turn.failed", "error": {"message": ended}}) if ended else "", ""
        )

    plays(monkeypatch, fake_run)
    monkeypatch.setattr(backend.shutil, "which", lambda name: f"/bin/{name}" if name == "codex" else None)
    monkeypatch.setenv("CODEX_API_KEY", "made-up")
    return it


@pytest.fixture
def shop(git_repo):
    repo = git_repo("shop")
    repo.write("shop/cart.py", CART)
    repo.write("shop/api.py", API)
    repo.commit("cart")
    repo.write("shop/cart.py", CART_HEAD)
    repo.commit("an empty cart has no total")
    return repo


def _run(shop, *args: str, code: int = 0) -> str:
    done = CliRunner().invoke(cli, ["review", "HEAD~1..HEAD", "--repo", str(shop.path), *args])
    assert done.exit_code == code, done.output + str(done.exception)
    return done.stdout


def _turned(answer: Any, turned: bool) -> Any:
    """The answer with the problem at line 3 in the first asking, or in the second: the stand-in cannot say which comes first."""
    [at] = {issue.asking for issue in answer.issues if issue.line == 3}
    answer.issues.sort(key=lambda issue: (issue.asking != at) != turned)
    return answer


def test_the_quick_question_is_word_for_word_the_one_that_was_measured(shop, codex):
    """Held against the longer one on eight changes, every remark judged blind: half the seconds, as many serious problems, no more wrong
    ones. Whoever changes a word measures it again, and then puts the new sum here."""
    asked = llm.issues_prompt(None, facts=False, form="brief")
    assert hashlib.sha256(asked.encode()).hexdigest() == "26409bfab9d70ec6f925c2f4bf3265263d3cf734e2c24731e14143aa6b93dc9b"
    _run(shop, *QUICK)
    assert [q.startswith(asked) for q in codex.asked] == [True, True, False] and codex.asked[0] == codex.asked[1]


def test_the_list_beside_the_quick_question_is_the_one_it_was_measured_with(shop, codex, monkeypatch):
    """Word for word, whatever the other questions are given meanwhile: another list is another question. It knows Python alone."""
    monkeypatch.setattr(llm, "_depends", lambda *_a: "something new")
    shop.write("web/cart.ts", "export function sum(a: number) {\n  return a\n}\n")
    shop.write("web/api.ts", 'import { sum } from "./cart"\n\nexport const all = sum(1)\n')
    shop.commit("a page")
    shop.write("shop/cart.py", CART)
    shop.write("web/cart.ts", "export function sum(a: number) {\n  return a + 1\n}\n")
    shop.commit("both changed")
    _run(shop, *QUICK)
    said = (
        "```\n\n## CODE OUTSIDE THE DIFF THAT DEPENDS ON THIS CHANGE (git grep: lines that name a function the diff changes). For each "
        "listed caller, check it still holds under the new behaviour.\n- shop/api.py:1: from shop.cart import total\n"
        "- shop/api.py:5: return total(items) + 1\n\n"
    )
    assert codex.asked[0] == codex.asked[1] and said in codex.asked[0] and "something new" not in codex.asked[0]
    _run(shop, "--backend", "codex")
    assert "## something new" in codex.asked[-1] and said not in codex.asked[-1]


def test_a_program_without_an_ending_that_calls_it_stands_in_that_list(shop, codex):
    shop.write("bin/ship", "#!/usr/bin/env python3\nfrom shop.cart import total\n\nprint(total([]))\n")
    shop.write("bin/count", "#!/bin/sh\necho total\n")
    shop.commit("two programs")
    shop.write("shop/cart.py", CART)
    shop.commit("changed")
    _run(shop, *QUICK)
    assert "- bin/ship:4: print(total([]))" in codex.asked[0] and "- bin/count" not in codex.asked[0]


def test_the_problems_stand_there_before_the_fixes_are_asked_for_and_the_fixes_below_them(shop, codex, monkeypatch):
    printed, emit = threading.Event(), command._emit
    monkeypatch.setattr(command, "_emit", lambda *a: (emit(*a), printed.set()))
    codex.before_fixes = lambda: printed.wait(20)  # without that, nothing is answered
    text = _run(shop, *QUICK)
    assert text.index("1  HIGH       shop/cart.py:3  `total`") < text.index("SUMMARY") < text.index("HOW EACH COMES ABOUT, AND ITS FIX")
    below = text.partition("HOW EACH COMES ABOUT, AND ITS FIX")[2]
    assert "1  shop/cart.py:3\n   how        checkout() at shop/api.py:5 adds 1 to it.\n   fix        Return 0." in below
    assert "2  shop/cart.py:4\n   (nothing was said of this one)" in below
    question = codex.asked[2]
    assert ">5:     return total(items) + 1" in question and "+        return None" in question  # the place that decides, and the change


@pytest.mark.parametrize("fmt", ["json", "markdown"])
def test_what_is_read_as_a_whole_has_each_fix_in_its_place(shop, codex, fmt, tmp_path):
    out = _run(shop, *QUICK, "--format", fmt, "--out", str(tmp_path / "review.json"))
    said = json.loads((tmp_path / "review.json").read_text())["issues"]
    assert [(i["symbol"], i.get("how", ""), i["fix"]) for i in said] == [
        ("total", "checkout() at shop/api.py:5 adds 1 to it.", "Return 0."),
        ("total", "", ""),
    ]
    assert "**Fix:** Return 0." in out if fmt == "markdown" else json.loads(out)["issues"] == said


@pytest.mark.parametrize("both", [False, True], ids=["one answer names it", "both do"])
def test_what_the_author_accepts_is_one_and_takes_no_other_problem_out_with_it(shop, codex, tmp_path, both):
    """Two answers, two problems one line apart: as one row, both left when the text accepts the first, and a red gate was green."""
    text = "A text in the cart raises TypeError."
    codex.finds = [[EMPTY], [*([EMPTY] if both else []), EMPTY | {"line": 4, "what": text, "severity": "medium"}]]
    codex.accepts = {EMPTY["what"]: "an empty cart gives None, and that is wanted"}
    (tmp_path / "said.md").write_text("Here an empty cart gives None, and that is wanted.")
    how = (*QUICK, "--description", str(tmp_path / "said.md"), "--fail-on", "medium", "--format", "json")
    data = json.loads(_run(shop, *how, code=1))
    assert [i["what"] for i in data["issues"]] == [text] and [i["what"] for i in data["accepted"]] == [EMPTY["what"]]


def test_two_problems_accepted_in_different_words_stand_there_each_with_its_own(shop, codex, tmp_path):
    codex.finds = [[EMPTY], [EMPTY | {"line": 4, "what": "The sum is not rounded."}]]
    codex.accepts = {EMPTY["what"]: "an empty cart gives None", "The sum is not rounded.": "nobody rounds the sum"}
    (tmp_path / "said.md").write_text("Here an empty cart gives None, and nobody rounds the sum.")
    data = json.loads(_run(shop, *QUICK, "--description", str(tmp_path / "said.md"), "--format", "json"))
    assert {i["what"]: i["words"] for i in data["accepted"]} == codex.accepts and not data["issues"]


def test_the_file_is_there_before_the_fixes_are_and_says_that_they_are_missing(shop, codex, tmp_path, monkeypatch):
    """Whoever stopped the review while the fixes were written, or read only its first lines, had no file."""
    kept, early, printed, emit = tmp_path / "review.json", [], threading.Event(), command._emit
    monkeypatch.setattr(command, "_emit", lambda *a: (emit(*a), printed.set()))

    def before() -> bool:
        assert printed.wait(20)
        early.append(json.loads(kept.read_text()))
        return True

    codex.before_fixes = before
    _run(shop, *QUICK, "--out", str(kept))
    [first], last = early, json.loads(kept.read_text())
    assert [i["line"] for i in first["issues"]] == [i["line"] for i in last["issues"]] == [3, 4]
    assert not first["issues"][0]["fix"] and last["issues"][0]["fix"] == "Return 0."
    said = "the review ended before it was said how each comes about and its fix"
    assert said in first["notes"] and said not in last["notes"]


@pytest.mark.parametrize("gate", ["never", "low"])
@pytest.mark.parametrize("how", [QUICK, (*QUICK, "--format", "json"), QUICK[:2]], ids=["text", "json", "the longer form"])
def test_a_reader_who_has_left_costs_neither_the_file_nor_the_status_of_the_gate(shop, codex, tmp_path, monkeypatch, how, gate):
    """``| head -3``: the status was 1 without a gate, and the file had no fixes. The pipe is a real one that nobody reads."""
    read, write = os.pipe()
    os.close(read)
    monkeypatch.setattr(sys, "stdout", os.fdopen(write, "w"))
    kept = tmp_path / "review.json"
    with pytest.raises(SystemExit) as ended:
        cli.main(["review", "HEAD~1..HEAD", "--repo", str(shop.path), *how, "--fail-on", gate, "--out", str(kept)])
    assert ended.value.code == (gate == "low")
    data = json.loads(kept.read_text())
    assert [i["line"] for i in data["issues"]] == [3, 4] and data["issues"][0]["fix"] == ("Return 0." if "--quick" in how else "")
    assert not [note for note in data["notes"] if "the review ended before" in note]


def test_a_fix_whose_number_is_a_text_is_the_fix_of_that_problem(shop, codex):
    codex.finds = [[EMPTY, OTHER], [SAME]]
    codex.fixes = {"problems": [{"id": "1", "how": "", "fix": "Return 0."}, {"id": "2", "how": "", "fix": "", "same_as": "1"}]}
    text = _run(shop, *QUICK)
    assert "   fix        Return 0." in text and "   is         the same as 1" in text


def test_the_summary_says_how_often_it_was_asked_and_names_no_option_that_is_refused_here(shop, codex):
    assert "one model, asked twice: another run can say other things; without --quick, --checker claude has" in _run(shop, *QUICK)


def test_a_place_written_from_here_is_that_place(shop, codex):
    codex.finds = [[EMPTY | {"path": "./shop/cart.py", "evidence": ["caller ./shop/api.py:5"]}], [EMPTY]]
    [issue] = json.loads(_run(shop, *QUICK, "--format", "json"))["issues"]
    assert (issue["path"], issue["symbol"]) == ("shop/cart.py", "total")
    assert {(e["path"], e["text"]) for e in issue["evidence"]} == {("shop/api.py", "return total(items) + 1")}


def test_a_row_that_stays_its_own_has_its_own_words_or_those_of_the_first_that_has_some(shop, codex):
    """An old problem is no row with a new one. What was said of it was replaced by nothing, when the other one had nothing."""
    codex.finds = [[EMPTY, EMPTY | {"line": 9, "what": "Again."}, EMPTY | {"line": 14, "what": "Before.", "new": False}], []]
    codex.fixes = {
        "problems": [{"id": 1, "how": "By an empty cart.", "fix": "Return 0."}, {"id": 2, "same_as": 1}, {"id": 3, "same_as": 2}]
    }
    by = {i["what"]: i for i in json.loads(_run(shop, *QUICK, "--format", "json"))["issues"]}
    assert by.keys() == {EMPTY["what"], "Before."} and by["Before."]["fix"] == "Return 0."
    codex.finds = [[EMPTY, EMPTY | {"line": 14, "what": "Before.", "new": False}], []]
    codex.fixes = {"problems": [{"id": 1, "how": "", "fix": ""}, {"id": 2, "how": "Its own.", "fix": "", "same_as": 1}]}
    assert "   how        Its own." in _run(shop, *QUICK)


@pytest.mark.parametrize(
    "answer", ["", {"problems": "none"}, {"problems": [{"id": 9, "fix": "x"}]}], ids=["cut off", "another form", "another number"]
)
def test_without_the_fixes_the_problems_stand_and_a_gate_is_the_same(shop, codex, answer):
    codex.fixes = answer
    text = _run(shop, *QUICK, "--fail-on", "high", code=1)
    assert "1  HIGH       shop/cart.py:3" in text and ("No fixes are suggested" in text) == (
        answer != {"problems": [{"id": 9, "fix": "x"}]}
    )
    data = json.loads(_run(shop, *QUICK, "--format", "json"))
    assert len(data["issues"]) == 2


def test_what_the_service_says_of_fixes_that_did_not_come_is_for_the_error_output_alone(shop, codex):
    codex.before_fixes, codex.ends = lambda: False, "401 Incorrect API key provided: made-up"
    done = CliRunner().invoke(cli, ["review", "HEAD~1..HEAD", "--repo", str(shop.path), *QUICK])
    assert "No fixes are suggested" in done.stdout and "made-up" in done.stderr and "made-up" not in done.stdout, done.output


@pytest.mark.parametrize("turned", [False, True])
def test_two_answers_about_one_place_are_one_problem_with_the_words_of_both(shop, codex, monkeypatch, turned):
    """Two lines apart is one place, three are two; what one answer names twice are two, however near. The nearest are one, whichever answer
    came first."""
    monkeypatch.setattr(after, "one_list", lambda answer, one_list=after.one_list: one_list(_turned(answer, turned)))
    codex.finds = [
        [EMPTY, OTHER],
        [EMPTY | {"line": 5, "what": "None goes out.", "severity": "medium"}, EMPTY | {"line": 7, "what": "Far."}],
    ]
    data = json.loads(_run(shop, *QUICK, "--format", "json"))
    said = {i["what"]: i.get("also", []) for i in data["issues"]}
    assert (
        said == {EMPTY["what"]: [], "Far.": [], "None goes out.": ["The sum is not rounded. (shop/cart.py:4, low)"]}
        and data["repeats"] == 1
    )


@pytest.mark.parametrize("quick", [False, True])
def test_a_limit_hides_no_problem_from_the_gate(shop, codex, quick):
    """What was more than ``--max-issues`` was cut before the gate counted, and an old problem had the place of a new one: a red gate was
    green. The limit is for each answer, as it is for each part of a long change."""
    old, new = EMPTY | {"new": False}, EMPTY | {"line": 9, "what": "A new one."}
    codex.finds = [[old], [new]] if quick else [[old, new]]
    how = QUICK if quick else QUICK[:2]
    text = _run(shop, *how, "--max-issues", "1", "--fail-on", "high", code=1)
    assert "shop/cart.py:3" in text and "shop/cart.py:9" in text and "not shown" not in text


def test_the_same_failure_at_two_places_is_named_by_the_question_about_the_fixes(shop, codex):
    codex.finds = [[EMPTY, OTHER], [SAME]]
    codex.fixes = {"problems": [{"id": 1, "how": "By an empty cart.", "fix": "Return 0."}, {"id": 2, "how": "", "fix": "", "same_as": 1}]}
    text = _run(shop, *QUICK)
    assert "2  MEDIUM     shop/api.py:5" in text and "2  shop/api.py:5\n   is         the same as 1" in text
    codex.finds = [[EMPTY, OTHER], [SAME]]
    data = json.loads(_run(shop, *QUICK, "--format", "json"))
    assert [i["what"] for i in data["issues"]] == [EMPTY["what"], OTHER["what"]] and data["repeats"] == 1
    assert data["issues"][0]["also"] == ["checkout() adds 1 to None and raises TypeError. (shop/api.py:5, medium)"]


@pytest.mark.parametrize("same_as", [2, 7, 0, "one", True, None])
def test_a_number_that_cannot_be_right_joins_nothing(shop, codex, same_as):
    codex.finds, codex.fixes = [[EMPTY, OTHER]], {"problems": [{"id": 2, "how": "x", "fix": "y", "same_as": same_as}]}
    assert len(json.loads(_run(shop, *QUICK, "--format", "json"))["issues"]) == 2


@pytest.mark.parametrize("at", [UNTOUCHED, SAME], ids=["one place", "two places"])
@pytest.mark.parametrize(
    ("first", "second", "code"),
    [
        (("high", False), ("low", True), 0),
        (("low", True), ("high", False), 0),
        (("high", True), ("low", False), 1),
        (("high", False), ("high", True), 1),
        (("high", True), ("low", True), 1),
        (("high", False), ("low", False), 0),
        (("medium", True), ("", True), 1),  # nobody graded it, so it counts at every gate
    ],
)
def test_a_gate_counts_what_the_answers_say_and_not_how_it_is_shown(shop, codex, at, first, second, code):
    """An old high and a new low were one row, a new high, and only because the question about the fixes said that they are the same."""
    codex.fixes = {"problems": [{"id": 1, "how": "x", "fix": "y"}, {"id": 2, "how": "", "fix": "", "same_as": 1}]}
    for fmt in ("text", "json"):
        codex.finds = [
            [UNTOUCHED | {"severity": first[0], "new": first[1]}],
            [at | {"severity": second[0], "new": second[1], "what": "None."}],
        ]
        out = _run(shop, *QUICK, "--fail-on", "high", "--format", fmt, code=code)
    rows = json.loads(out)["issues"]
    apart = first[1] != second[1] or (first[0] == "") != (second[0] == "")
    assert len(rows) == 1 + apart and all((i["how"], i["fix"]) == ("x", "y") for i in rows)


def test_who_edits_while_the_model_reads_is_told_of_the_code_that_was_read(shop, codex):
    """The second question read the files again: the fixes were for code that nobody had looked at."""
    shop.write("shop/cart.py", CART_HEAD.replace("return None", "return READ"))
    first = threading.Lock()

    def edited() -> None:
        shop.write("shop/cart.py", "# one more line\n" * 5 + CART_HEAD.replace("return None", "return SAVED"))
        shop.write("shop/api.py", "# all else\n")

    answer = codex.answer
    codex.answer = lambda prompt: (answer(prompt), first.acquire(blocking=False) and edited())[0]
    done = CliRunner().invoke(cli, ["review", "--repo", str(shop.path), *QUICK, "--format", "json"])
    assert done.exit_code == 0, done.output
    data, question = json.loads(done.stdout), codex.asked[2]
    assert "+        return READ" in codex.asked[0] and "+        return READ" in question and ">5:     return total(items) + 1" in question
    assert "SAVED" not in done.stdout + question and "all else" not in done.stdout + question
    assert data["issues"][0]["symbol"] == "total"


@pytest.mark.parametrize("fix", ["", "Return 0."])
def test_the_second_question_goes_by_the_form_that_was_asked(shop, codex, fix):
    """An answer in the longer form that has no fix bought a second question; one fix in the short form kept it from the others."""
    codex.finds = [[EMPTY | {"fix": fix}, OTHER]]
    _run(shop, "--backend", "codex")
    assert len(codex.asked) == 1
    _run(shop, *QUICK)
    assert len(codex.asked) == 4


@pytest.mark.parametrize("more", [("--backend", "claude"), ("--backend", "codex", "--reach"), ("--backend", "codex", "--draws", "2")])
def test_quick_is_a_review_by_codex_alone(shop, codex, monkeypatch, more):
    monkeypatch.setattr(backend, "ready", lambda _name: None)
    done = CliRunner().invoke(cli, ["review", "HEAD~1..HEAD", "--repo", str(shop.path), "--quick", *more])
    assert done.exit_code == 2 and "Codex alone" in done.stderr and not codex.asked


def test_a_review_that_nobody_asked_to_be_quick_is_as_before(shop, codex):
    codex.finds = [[EMPTY | {"symbol": "total", "fix": "Return 0."}]]
    text = _run(shop, "--backend", "codex")
    assert len(codex.asked) == 1 and codex.asked[0].startswith(llm.issues_prompt(None, facts=False, form="places"))
    assert "   fix        Return 0." in text and "HOW EACH COMES ABOUT" not in text


def test_nothing_is_asked_about_no_problems(shop, codex):
    codex.finds = [[]]
    assert "No issues found" in _run(shop, *QUICK) and len(codex.asked) == 2


@pytest.mark.parametrize("ends", ["", FLAGGED], ids=["no word", "a safety check"])
def test_a_reader_is_told_when_only_one_of_the_two_answers_came(shop, codex, ends):
    """It was left out without a word: half of the review was missing, and it looked whole. And of why, only the first words were told."""
    codex.lost, codex.ends = 1, ends
    text = _run(shop, *QUICK)
    assert "1  HIGH       shop/cart.py:3" in text and "1 of 2 answers did not come, so some problems may be missing here" in text
    assert ends in text and len(codex.asked) == 3, text


GUARDED = (
    "\n".join([f"N{n} = {n}" for n in range(12)])
    + """

def guarded(items):
    if not items:
        return 0
    return sum(items)


def after(items):
    first = items[0]
    second = items[1]
    third = items[2]
    fourth = items[3]
    fifth = items[4]
    return first + second + third + fourth + fifth
"""
)


@pytest.mark.parametrize("line", [15, "b15"], ids=["plain", "marked"])
def test_a_problem_on_a_line_that_is_gone_has_the_code_of_the_old_file_and_its_name_where_it_is_marked(shop, codex, line):
    """Line 15 of the new file is in another function, and that one's name and code alone stood beside a guard that was taken out. A number that is not marked can
    mean either line: both are shown, and none is named."""
    shop.write("shop/cart.py", GUARDED)
    shop.commit("a guard")
    shop.write(
        "shop/cart.py",
        GUARDED.partition("N2 =")[0] + "\n" + GUARDED.partition("N11 = 11\n")[2].replace("    if not items:\n        return 0\n", ""),
    )
    shop.commit("no guard, and fewer names")
    codex.finds = [[EMPTY | {"line": line, "what": "The guard is gone.", "evidence": []}]]
    data = json.loads(_run(shop, *QUICK, "--format", "json"))
    marked = line == "b15"
    assert [(i["symbol"], i.get("side", ""), i["line"]) for i in data["issues"]] == [("guarded", "LEFT", 15) if marked else ("", "", 15)]
    assert ">15:     if not items:" in codex.asked[2] and ("or, before the change:" in codex.asked[2]) is not marked
    assert ("shop/cart.py:15 (before)" in _run(shop, *QUICK)) is marked


def test_a_marked_line_without_quotes_does_not_cost_the_whole_answer(shop, codex):
    """The question asks for ``b3``, and ``"line": b3`` is no JSON: all that the answer said was thrown away."""
    row = json.dumps(EMPTY | {"line": 0, "what": 'It says "line": b7 here.', "evidence": []}).replace('"line": 0', '"line": b3')
    codex.as_it_is = f'{{"issues": [{row}]}}'
    data = json.loads(_run(shop, *QUICK, "--format", "json"))
    assert [(i["line"], i["side"], i["what"]) for i in data["issues"]] == [(3, "LEFT", 'It says "line": b7 here.')]


def test_a_number_that_fits_both_files_has_a_name_only_when_both_say_the_same(shop, codex):
    one = "def one(a):\n    b = a\n    return b\n"
    shop.write("shop/two.py", one + "\n\ndef two(a):\n    return a\n")
    shop.commit("two")
    shop.write("shop/two.py", "\n\ndef two(a):\n    return a\n")  # what was line 4 to 7 is 1 to 4
    shop.commit("one is gone")
    codex.finds = [[EMPTY | {"path": "shop/two.py", "line": 3, "evidence": []}]]
    data = json.loads(_run(shop, *QUICK, "--format", "json"))
    assert [(i["symbol"], i.get("side", "")) for i in data["issues"]] == [("", "")]
    assert ">3: def two(a):" in codex.asked[2] and "or, before the change:" in codex.asked[2] and ">3:     return b" in codex.asked[2]


def test_a_number_of_a_removed_and_of_an_added_line_can_be_either(shop, codex):
    """The question asks for the old file's line where code is gone. The name and the code of what stands there now were shown as sure."""
    shop.write("shop/two.py", "def one(a):\n    b = a\n    return b\n\n\ndef two(a):\n    return a\n")
    shop.commit("two")
    shop.write("shop/two.py", "def two(a):\n    c = a\n    return c + 1\n")
    shop.commit("one is gone, and two says more")
    codex.finds = [[EMPTY | {"path": "shop/two.py", "line": 3, "evidence": []}]]
    [issue] = json.loads(_run(shop, *QUICK, "--format", "json"))["issues"]
    assert (issue["symbol"], issue.get("side", "")) == ("", "")
    assert ">3:     return c + 1" in codex.asked[2] and "or, before the change:" in codex.asked[2] and ">3:     return b" in codex.asked[2]


def test_a_line_of_a_file_by_its_old_name_is_of_the_old_file(shop, codex):
    shop.write("shop/old.py", GUARDED)
    shop.commit("a guard")
    (shop.path / "shop/old.py").unlink()
    shop.write("shop/new.py", GUARDED.replace("    if not items:\n        return 0\n", ""))
    shop.commit("another name, and no guard")
    codex.finds = [[EMPTY | {"path": "shop/old.py", "line": 15, "evidence": []}]]
    [issue] = json.loads(_run(shop, *QUICK, "--format", "json"))["issues"]
    assert (issue["symbol"], issue["side"]) == ("guarded", "LEFT") and ">15:     if not items:" in codex.asked[2]
