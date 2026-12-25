"""Two remarks that report one failure are shown as one: the checker says which, since it has read them all; not where they stand."""

from __future__ import annotations

import json
import re

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.review import backend
from code_intel.review.crosscheck import Verdict, _put_together, _verdicts
from code_intel.review.issues import Issue

CART = "def total(items):\n    return sum(items)\n"
SLIP, LOSS, CASES = (
    {"path": "shop/cart.py", "symbol": "total", "confidence": 9, "evidence": [], "fix": ""}
    | {"line": line, "what": what, "severity": grade}
    for line, what, grade in (
        (1, "An empty cart gives None.", "low"),
        (2, "The sum of an empty cart is lost, and quote() ends in a TypeError.", "high"),
        (2, "An empty cart gives None, also for a tuple and a generator.", "medium"),
    )
)


@pytest.fixture
def review(git_repo, monkeypatch):
    """The answer to an open edit where Claude reviews twice, with these *answers*, and the checker says that *same* pairs are one."""
    repo = git_repo("shop")
    repo.write("shop/__init__.py", "")
    repo.write("shop/api.py", "from shop.cart import total\n\n\ndef quote(items):\n    return total(items) + 1\n")
    repo.write("shop/cart.py", CART)
    repo.commit("shop")
    repo.write("shop/cart.py", CART.replace("sum(items)", "sum(items) or None"))

    def run(*answers, same=(), how=(), form="json", real=None, grade=None):
        left = [json.dumps({"verdict": "bug", "walk": [], "issues": list(issues)}) for issues in answers]
        pairs = [{a["what"], b["what"]} for a, b in same]

        def check(prompt: str, _model: str) -> str:
            claims = [(int(n), what) for n, what in re.findall(r"### candidate (\d+):.*\nclaim: (.*)", prompt)]
            rows = [
                {"id": n, "real": (real or {}).get(what, "yes"), "severity": (grade or {}).get(what, "major"), "new": "yes"}
                | {"reachable": "unknown", "proof": what}
                | {"same_as": next((m for m, other in claims if m < n and {what, other} in pairs), None)}
                for n, what in claims
            ]
            return json.dumps({"verdicts": rows})

        monkeypatch.setattr(backend, "pick", lambda _name: ("claude", lambda _p, _m: left.pop(0)))
        monkeypatch.setattr(backend, "checker", lambda _name: ("codex", check, "checker"))
        words = [
            "review",
            "--repo",
            str(repo.path),
            "--no-cache",
            "--backend",
            "claude",
            "--draws",
            str(len(answers)),
            "--format",
            form,
            *how,
        ]
        result = CliRunner().invoke(cli, words)
        assert result.exit_code == 0, result.output
        return json.loads(result.stdout) if form == "json" else result.stdout

    review_of = run
    review_of.repo = repo  # type: ignore[attr-defined]
    return review_of


def _said(data: dict, section: str = "issues") -> list[tuple[str, str, list[str]]]:
    return [(i["severity"], i["what"], i.get("also", [])) for i in data[section]]


@pytest.mark.parametrize("answers", [([SLIP], [LOSS]), ([LOSS], [SLIP])])
def test_the_graver_one_speaks_and_the_other_stands_in_it(review, answers):
    data = review(*answers, same=[(SLIP, LOSS)])
    assert _said(data) == [("high", LOSS["what"], ["An empty cart gives None. (shop/cart.py:1, low)"])]
    assert data["repeats"] == 1 and not any(SLIP["what"] in note for note in data["notes"])  # said once, and there
    for form in ("text", "markdown"):
        shown = review(*answers, same=[(SLIP, LOSS)], form=form)
        assert re.search(r"(?m)^\W*also:?\W+An empty cart gives None\. \(shop/cart\.py:1, low\)", shown, re.IGNORECASE)
        assert "1 shown with another one that reports the same failure" in shown


@pytest.mark.parametrize("answers", [([LOSS], [CASES]), ([CASES], [LOSS])])
def test_the_one_that_goes_can_name_more_cases_and_none_is_lost(review, answers):
    """Seen in one of the 77 pairs that were counted: the graver, the earlier one, said less."""
    [(grade, what, also)] = _said(review(*answers, same=[(LOSS, CASES)]))
    assert (grade, what) == ("high", LOSS["what"]) and "also for a tuple and a generator" in also[0]


def test_where_they_stand_says_nothing(review):
    """One line, one symbol, the same evidence: two failures, as long as the checker does not say otherwise."""
    seen = [{"kind": "diff", "path": "shop/cart.py", "line": n, "text": "x"} for n in (1, 2)]
    one, other = (issue | {"line": 2, "evidence": seen} for issue in (LOSS, CASES))
    assert {what for _, what, _ in _said(review([one], [other]))} == {LOSS["what"], CASES["what"]}
    far = LOSS | {"line": 1}
    assert len(_said(review([far], [CASES], same=[(far, CASES)]))) == 1
    assert len(_said(review([LOSS, CASES], [], same=[(LOSS, CASES)]))) == 1  # of one answer, too


def test_three_that_are_one_are_one(review):
    [(_, what, also)] = _said(review([SLIP], [LOSS], [CASES], same=[(SLIP, LOSS), (SLIP, CASES)]))
    assert what == LOSS["what"] and sorted(said.partition(" (")[0] for said in also) == sorted((SLIP["what"], CASES["what"]))


def test_two_that_the_checker_judges_differently_stay_two(review):
    data = review([SLIP], [LOSS], same=[(SLIP, LOSS)], real={SLIP["what"]: "no"})
    assert len(data["issues"]) == 2 and data["repeats"] == 0 and any("DISPUTED" in i["why"] for i in data["issues"])


def test_without_a_checker_all_stay(review):
    assert len(_said(review([SLIP], [LOSS], same=[(SLIP, LOSS)], how=["--checker", "none"]))) == 2


@pytest.mark.parametrize("how", [[], ["--checker", "none"], ["--plain", "--checker", "none"]])
def test_the_same_words_of_the_same_place_are_said_once(review, how):
    """Two answers that say it alike need nobody to say so; one word more, or another line, is another remark."""
    data = review([LOSS], [LOSS | {"severity": "medium"}], how=how)
    assert _said(data) == [("high", LOSS["what"], [])] and data["repeats"] == 1
    assert len(review([LOSS], [LOSS | {"line": 1}, LOSS | {"what": LOSS["what"] + "!"}], how=how)["issues"]) == 3


def test_the_fix_of_the_other_one_is_not_lost(review):
    slip, loss = SLIP | {"fix": "Return 0."}, LOSS | {"fix": "Refuse an empty cart."}
    [one] = review([slip], [loss], same=[(SLIP, LOSS)])["issues"]
    assert (one["fix"], one["also"]) == ("Refuse an empty cart.", ["An empty cart gives None. (shop/cart.py:1, low; fix: Return 0.)"])


@pytest.mark.parametrize("unsure", [SLIP, LOSS], ids=["the first", "the second"])
def test_a_failure_that_is_confirmed_in_one_of_its_two_words_is_confirmed(review, unsure):
    """The checker reads them by their place in the file, whoever said them first: so each is the unsure one once."""
    data = review([SLIP], [LOSS], same=[(SLIP, LOSS)], real={unsure["what"]: "unsure"})
    assert data["unverified"] == 0 and "confirmed by checker" in data["issues"][0]["why"] and "UNVERIFIED" not in data["issues"][0]["why"]


def test_a_failure_that_is_confirmed_in_neither_of_its_words_is_not(review):
    data = review([SLIP], [LOSS], same=[(SLIP, LOSS)], real={LOSS["what"]: "unsure", SLIP["what"]: "unsure"})
    assert data["unverified"] == 1 and "UNVERIFIED" in data["issues"][0]["why"]


CALL = {"kind": "caller", "path": "shop/api.py", "line": 5, "symbol": "quote", "text": "return total(items) + 1"}


@pytest.mark.parametrize("minor", [(SLIP,), (LOSS,), (SLIP, LOSS)], ids=["the first", "the second", "both"])
def test_a_failure_is_as_severe_as_the_graver_of_its_two_verdicts(review, minor):
    slip, loss = (issue | {"evidence": [CALL]} for issue in (SLIP, LOSS))
    [one] = review([slip], [loss], same=[(SLIP, LOSS)], how=["--reach"], grade={issue["what"]: "minor" for issue in minor})["issues"]
    assert (one["proof"], "minor, by checker" in one["why"]) == (("minor", True) if len(minor) == 2 else ("major", False))


def test_the_better_proof_and_the_evidence_of_both_stay(review):
    proven = SLIP | {"line": 2, "evidence": [CALL], "fix": "Return 0."}
    [one] = review([proven], [LOSS], same=[(SLIP, LOSS)], how=["--reach"])["issues"]
    assert (one["what"], one["severity"], one["proof"], one["fix"]) == (LOSS["what"], "high", "major", "Return 0.")
    assert "shop/api.py" in str(one["evidence"])


def test_a_finding_of_our_own_is_one_with_a_remark_about_it(review):
    review.repo.write("shop/cart.py", "def total(items, rate):\n    return sum(items) * rate\n")
    found = next(i for i in review([])["issues"] if "no longer match" in i["what"])
    remark = LOSS | {"line": 1, "what": "quote() ends in a TypeError.", "severity": "medium"}
    [one] = [i for i in review([remark], same=[(found, remark)])["issues"] if "no longer match" in i["what"]]
    assert one["source"] == "model+graph" and one["also"] == ["quote() ends in a TypeError. (shop/cart.py:1, medium)"]


@pytest.mark.parametrize("how", [[], ["--flags-last"]])
def test_all_that_was_said_is_shown_wherever_the_issue_stands(review, how):
    """``--flags-last`` lists the findings of code-intel's own checks apart."""
    names = ["net", "tax", "fee", "duty", "toll"]
    review.repo.write("shop/rate.py", "".join(f"def {name}(x):\n    return x\n\n\n" for name in names))
    uses = "".join(f"\n\ndef use_{name}(x):\n    return {name}(x)\n" for name in names)
    review.repo.write("shop/use.py", f"from shop.rate import {', '.join(names)}\n{uses}")
    review.repo.commit("rates")
    review.repo.write("shop/rate.py", "")
    own = [i for i in review([])["issues"] if i["source"] == "graph"]
    pairs = [(own[-1], own[-2]), (own[-3], own[-2])]
    data = review([], same=pairs, how=how)
    apart = [i for i in data["graph_flags"] if i.get("also")]
    assert data["repeats"] == 2 and len(apart) == (1 if how else 0)
    texts = [review([], same=pairs, how=how, form=form) for form in ("text", "markdown")]
    for finding in own:
        assert all(finding["what"] in " ".join(text.split()) for text in texts), finding["what"]


@pytest.mark.parametrize("word", [2, 3, 0, -1, 99, "1", True, 1.0, None, [1]])
def test_only_the_number_of_an_earlier_one_counts(word):
    rows = [{"id": n, "real": "yes", "severity": "major", "new": "yes", "reachable": "unknown", "proof": "x"} for n in (1, 2)]
    said = json.dumps({"verdicts": [rows[0], rows[1] | {"same_as": word}]})
    read = _verdicts(said)
    assert read[2] == Verdict("yes", "x", "major", "yes", "unknown", word if type(word) is int else None)
    two = [Issue("major", "shop/cart.py", 2, what) for what in (SLIP["what"], LOSS["what"])]
    assert len(_put_together(two, [read[1], read[2]], [None, None])) == 2
    assert len(_put_together(two, [read[1], read[2]._replace(same_as=1)], [None, None])) == 1


PRIVATE = "def _rate(rows):\n    return {row}\n\n\ndef _total(items):\n    return _rate(items) + {one}\n\n\ndef quote():\n    return _total([1, 2])\n"
NO_ROWS = SLIP | {"line": 2, "symbol": "_rate", "what": "No rows end in an IndexError."}
NO_ITEMS = SLIP | {"line": 6, "symbol": "_total", "what": "An empty cart ends in an IndexError."}


@pytest.fixture
def private(git_repo, monkeypatch):
    """The answer to a change of two private functions, each with its one caller, and a remark on each: how the checker judges the two."""
    repo = git_repo("shop")
    repo.write("shop/__init__.py", "")
    repo.write("shop/cart.py", PRIVATE.format(row="sum(rows)", one=1))
    repo.commit("shop")
    repo.write("shop/cart.py", PRIVATE.format(row="rows[0]", one=2))

    def run(grades, real, joined, reachable=("no", "no")) -> tuple[dict, dict[str, str]]:
        left = [json.dumps({"issues": [issue | {"severity": grade}]}) for issue, grade in zip((NO_ROWS, NO_ITEMS), grades, strict=True)]
        quotes = ("return _rate(items) + 2", "return _total([1, 2])")
        said = dict(zip((NO_ROWS["what"], NO_ITEMS["what"]), zip(real, reachable, quotes, strict=True), strict=True))

        def check(prompt: str, _model: str) -> str:
            rows = [
                {"id": int(n), "severity": "major", "new": "yes"} | dict(zip(("real", "reachable", "proof"), said[what], strict=True))
                for n, what in re.findall(r"### candidate (\d+):.*\nclaim: (.*)", prompt)
            ]
            return json.dumps({"verdicts": [row | {"same_as": 1 if joined and row["id"] == 2 else None} for row in rows]})

        monkeypatch.setattr(backend, "pick", lambda _name: ("claude", lambda _p, _m: left.pop(0)))
        monkeypatch.setattr(backend, "checker", lambda _name: ("codex", check, "checker"))
        ask = ["review", "--repo", str(repo.path), "--no-cache", "--backend", "claude", "--draws", "2", "--format", "json"]
        data = json.loads(CliRunner().invoke(cli, ask, catch_exceptions=False).stdout)
        return data, {i["what"]: i["why"] for i in data["issues"] if "IndexError" in i["what"]}

    return run


@pytest.mark.parametrize(
    ("grades", "real", "joined"),
    [
        (("low", "high"), ("yes", "yes"), False),
        (("low", "high"), ("unsure", "yes"), False),  # joined, the "yes" stays and nobody sees what an "unsure" one becomes
        (("high", "low"), ("yes", "yes"), True),
        (("low", "high"), ("unsure", "yes"), True),
        (("high", "low"), ("yes", "unsure"), True),
        (("low", "high"), ("yes", "unsure"), True),
    ],
)
def test_what_no_caller_reaches_stays_so_when_it_is_put_together(private, grades, real, joined):
    """The verdict that stays is held against the call sites that it speaks of."""
    data, why = private(grades, real, joined)
    assert len(why) == data["unreachable"] == (1 if joined else 2) and all("UNREACHABLE INPUT" in w for w in why.values()), why


@pytest.mark.parametrize("reachable", [("yes", "no"), ("no", "yes")], ids=["the first", "the second"])
def test_what_a_caller_reaches_does_not_go_into_what_none_reaches(private, reachable):
    data, why = private(("high", "high"), ("yes", "yes"), joined=True, reachable=reachable)
    assert data["repeats"] == 0 and data["unreachable"] == 1
    assert ["UNREACHABLE INPUT" in why[issue["what"]] for issue in (NO_ROWS, NO_ITEMS)] == [said == "no" for said in reachable]
