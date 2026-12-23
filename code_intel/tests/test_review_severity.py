"""Every remark of a review says how severe it is, the worst stand first, and none is left out."""

from __future__ import annotations

import json
import re
from dataclasses import replace
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.review import backend
from code_intel.review.model import RULES
from code_intel.review.severity import KEY, SEEN_BY_RULE, SEVERITIES, UNGRADED, ask, of_rule
from code_intel.review.verify import load_findings

API = "from shop.cart import total\n\n\ndef quote(items):\n    return total(items) + 1\n"
CART = "def total(items):\n    return sum(items)\n"
#: As the model lists them, the worst neither first nor together.
SAID = [("low", "a word in the text"), ("medium", "waits long"), (None, "nobody said how bad"), ("high", "adds up wrong"), ("HIGH ", "loses an order"), ("severe", "a word we do not know")]  # fmt: skip
ORDER = ["adds up wrong", "loses an order", "waits long", "nobody said how bad", "a word we do not know", "a word in the text"]
GRADES = ["high", "high", "medium", UNGRADED, UNGRADED, "low"]


@pytest.fixture
def shop(git_repo, monkeypatch, tmp_path):
    """A shop with an open edit, and both CLIs, each answering a review with :data:`SAID`."""
    repo = git_repo("shop")
    repo.write("pyproject.toml", '[project]\nname = "shop"\nversion = "0.1"\n')
    repo.write("shop/__init__.py", "")
    repo.write("shop/api.py", API)
    repo.write("shop/cart.py", CART)
    repo.commit("shop")
    repo.write("shop/cart.py", CART.replace("sum(items)", "sum(items) or None"))
    issues = [
        {"path": "shop/cart.py", "line": 2, "symbol": "total", "what": what, "confidence": 9, "evidence": [], "fix": "Say it once."}
        | ({"severity": severity} if severity else {})
        for severity, what in SAID
    ]
    real, asked = backend.subprocess.run, []

    def fake(argv, **kw):
        if argv[0] not in ("codex", "claude"):
            return real(argv, **kw)
        asked.append(kw["input"])
        said = json.dumps({"walk": [], "issues": issues})
        if argv[0] == "codex":
            Path(argv[argv.index("-o") + 1]).write_text(said)
        return type("Proc", (), {"stdout": json.dumps({"result": said}) if argv[0] == "claude" else "", "stderr": "", "returncode": 0})()

    monkeypatch.setattr(backend.subprocess, "run", fake)
    monkeypatch.setattr(backend.shutil, "which", lambda name: f"/bin/{name}" if name in ("codex", "claude") else None)
    monkeypatch.setattr(backend, "_hands_left", lambda _env, _cwd: [])
    monkeypatch.setenv("CODEX_API_KEY", "made-up")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    repo.asked, repo.said = asked, issues
    return repo


def _run(shop, *more: str):
    return CliRunner().invoke(cli, ["review", "--repo", str(shop.path), "--no-cache", *more])


WAYS = {
    "the plain command": [],
    "codex with the graph": ["--backend", "codex", "--reach"],
    "claude": ["--backend", "claude", "--draws", "1", "--checker", "none"],
}


@pytest.mark.parametrize("way", WAYS)
def test_the_worst_come_first_and_all_are_there_in_each_output(shop, way):
    data = json.loads(_run(shop, *WAYS[way], "--format", "json").stdout)
    assert [i["what"] for i in data["issues"]] == ORDER
    assert [i["severity"] for i in data["issues"]] == GRADES
    assert data["counts"] == {"high": 2, "medium": 1, UNGRADED: 2, "low": 1}
    assert data["verdict"] == "changes-requested"
    assert all(i["proof"] in ("unranked", "major", "minor") for i in data["issues"])
    text, page = _run(shop, *WAYS[way]).stdout, _run(shop, *WAYS[way], "--format", "markdown").stdout
    for shown in (text, page.split("####", 1)[1]):
        places = [shown.index(what) for what in ORDER]
        assert places == sorted(places)
        assert re.search(r"(?m)^\W*6\W+LOW\W+shop/cart\.py:2", shown)  # with its place and all that belongs to it, as the others
        assert shown.count("Say it once.") == len(ORDER)
    assert "6 issues: 2 high, 1 medium, 2 not graded, 1 low" in text and '{"high":2,"medium":1,"not graded":2,"low":1}' in page
    assert KEY in shop.asked[0] and ask() in shop.asked[0]


@pytest.mark.parametrize(
    ("said", "fail_on", "code"),
    [
        ("high", "high", 1),
        ("medium", "high", 0),
        ("medium", "medium", 1),
        ("low", "medium", 0),
        ("low", "low", 1),
        (None, "high", 1),  # it can be as severe as any
        ("low", "minor", 1),  # the old words go by the proof, as before
        ("high", "blocker", 0),
    ],
)
def test_a_gate_can_go_by_the_severity(shop, monkeypatch, said, fail_on, code):
    issue = {"path": "shop/cart.py", "line": 2, "symbol": "total", "what": "x", "confidence": 9} | ({"severity": said} if said else {})
    monkeypatch.setattr(
        "code_intel.review.backend.pick", lambda _name: ("claude", lambda _p, _m: json.dumps({"walk": [], "issues": [issue]}))
    )
    result = _run(shop, "--backend", "claude", "--draws", "1", "--checker", "none", "--fail-on", fail_on)
    assert result.exit_code == code, result.output


@pytest.mark.parametrize("way", [["--draws", "2"], ["--draws", "2", "--units", "--units-only"], ["--draws", "1", "--units"]])
@pytest.mark.parametrize("grades", [["low", "high"], ["high", "low"], [None, "high"]])
def test_a_problem_that_is_said_twice_is_as_severe_as_the_worse_of_the_two(shop, monkeypatch, way, grades):
    asked, left = [], list(grades)

    def complete(prompt: str, _model: str) -> str:
        asked.append(prompt)
        issue = {"path": "shop/cart.py", "line": 2, "symbol": "total", "what": "x", "confidence": 9, "severity": left.pop()}
        return json.dumps({"verdict": "bug", "walk": [], "issues": [issue]})

    monkeypatch.setattr("code_intel.review.backend.pick", lambda _name: ("claude", complete))
    data = json.loads(_run(shop, "--backend", "claude", "--checker", "none", *way, "--format", "json").stdout)
    assert [i["severity"] for i in data["issues"]] == ["high"] and not left
    assert all(KEY in prompt and ask() in prompt for prompt in asked)  # the question for a unit asks it, too


def _two_answers(shop, monkeypatch, first: list[dict], second: list[dict], *how: str, code: int = 0) -> dict:
    left = [first, second]
    at = {"path": "shop/cart.py", "symbol": "total", "confidence": 9, "evidence": [], "fix": ""}

    def complete(_prompt: str, _model: str) -> str:
        return json.dumps({"walk": [], "issues": [at | issue for issue in left.pop()]})

    monkeypatch.setattr("code_intel.review.backend.pick", lambda _name: ("claude", complete))
    result = _run(shop, "--backend", "claude", "--checker", "none", "--draws", "2", *how, "--format", "json")
    assert result.exit_code == code, result.output
    return json.loads(result.stdout)


SLIP, LOSS = ({"line": n, "what": w, "severity": s} for n, w, s in ((1, "A word is wrong.", "low"), (2, "An order is lost.", "high")))


@pytest.mark.parametrize("answers", [([SLIP], [LOSS]), ([LOSS], [SLIP])])
def test_of_two_that_are_shown_as_one_the_graver_keeps_its_words_and_the_other_is_noted_with_its_grade(shop, monkeypatch, answers):
    data = _two_answers(shop, monkeypatch, *answers)
    assert [(i["severity"], i["what"], i["line"]) for i in data["issues"]] == [("high", LOSS["what"], 2)]
    assert "stands beside the issue at shop/cart.py:2: A word is wrong. (shop/cart.py:1, low)" in data["notes"]


@pytest.mark.parametrize("turn", [1, -1])
@pytest.mark.parametrize("word", ["critical", None])
def test_one_without_a_grade_that_we_know_can_be_grave_so_it_does_not_give_way_to_a_low_one(shop, monkeypatch, word, turn):
    lost = {"line": 2, "what": "Every order is lost.", "severity": word}
    first, second = ([SLIP], [lost])[::turn]
    data = _two_answers(shop, monkeypatch, first, second)
    assert [(i["severity"], i["what"]) for i in data["issues"]] == [(UNGRADED, "Every order is lost.")]
    assert any(SLIP["what"] in note and "low" in note for note in data["notes"])


@pytest.mark.parametrize("turn", [1, -1])
@pytest.mark.parametrize(("beside", "shown"), [("medium", ["medium", UNGRADED]), ("high", ["high"])])
def test_a_gate_does_not_open_because_one_without_a_grade_stands_beside_another(shop, monkeypatch, beside, shown, turn):
    """It can be as bad as any, so only a high one, which closes the gate itself, stands for it."""
    first, second = ([{"line": 1, "what": "It waits.", "severity": beside}], [{"line": 2, "what": "Every order is lost."}])[::turn]
    data = _two_answers(shop, monkeypatch, first, second, "--fail-on", "high", code=1)
    assert [i["severity"] for i in data["issues"]] == shown


def test_the_report_says_that_its_severity_means_something_else_now(shop):
    data = json.loads(_run(shop, "--format", "json").stdout)
    assert data["schema"] == "code-intel.review/2"
    for saved in (data, data | {"schema": "code-intel.review/1"}):  # one that was saved before is taken, too
        assert [f["what"] for f in load_findings(json.dumps(saved))] == ORDER


def test_what_is_shown_has_its_own_proof_place_and_fix_and_none_of_its_neighbours():
    from code_intel.review.issues import Answer, Cite, Issue, _distinct

    seen = Cite("caller", "total(items)", "shop/api.py", 5, fact="[caller:shop/api.py:5]")
    proven = Issue(
        "major",
        "shop/cart.py",
        2,
        "A caller lacks an argument.",
        [seen],
        "Give it.",
        "total",
        why="proved",
        confidence=9,
        severity="low",
        answers=frozenset({0}),
    )
    guess = Issue(
        "minor",
        "shop/cart.py",
        3,
        "It may lose data.",
        [],
        "",
        "total",
        why="no fact cited",
        confidence=4,
        severity="high",
        answers=frozenset({1}),
    )
    graver = replace(guess, proof="major", why="cites another fact")
    for two in ([proven, graver], [graver, proven]):
        said = Answer()
        [one] = _distinct([replace(i) for i in two], said)
        assert one == graver and "A caller lacks an argument. (shop/cart.py:2, low)" in said.notes[0]
    same = [seen, Cite("diff", "def total(items, rate):", "shop/cart.py", 1)]
    both = _distinct([replace(proven, evidence=same), replace(guess, evidence=list(same))], said := Answer())
    assert [(i.what, i.proof) for i in both] == [(proven.what, "major"), (guess.what, "minor")] and not said.notes  # no proof is lent


@pytest.mark.parametrize("turn", [1, -1])
def test_one_that_was_so_before_the_change_does_not_take_the_place_of_a_new_one(shop, monkeypatch, turn):
    before = LOSS | {"new": False}
    first, second = ([SLIP], [before])[::turn]
    data = _two_answers(shop, monkeypatch, first, second, "--fail-on", "high")
    assert [i["what"] for i in data["issues"]] == [SLIP["what"]] and [i["what"] for i in data["pre_existing"]] == [LOSS["what"]]


@pytest.mark.parametrize("proof", ["blocker", "major"])
@pytest.mark.parametrize(("grade", "shown"), [("low", ["proved", "a guess"]), ("medium", ["proved", "a guess"]), ("high", ["proved"])])
def test_what_is_better_proven_is_not_set_aside_for_a_guess_beside_it(grade, shown, proof):
    from code_intel.review.issues import Answer, Issue, _distinct, _joined

    def two() -> tuple[Issue, Issue]:
        return (
            Issue(proof, "shop/cart.py", 1, "proved", [], "", "total", severity=grade, answers=frozenset({0})),
            Issue("minor", "shop/cart.py", 2, "a guess", [], "", "total", severity="high", answers=frozenset({1})),
        )

    first, second = two()
    assert [i.what for i in _joined([first], [second], Answer())] == shown
    assert sorted(i.what for i in _joined([second], [first], Answer())) == sorted(shown)
    assert [i.what for i in _distinct([*two()], Answer())] == shown and [i.what for i in _distinct([*two()][::-1], Answer())] == shown


@pytest.mark.parametrize("turn", [1, -1])
def test_a_fact_that_only_one_of_two_remarks_cites_proves_only_that_one(shop, monkeypatch, turn):
    seen = [{"kind": "diff", "path": "shop/cart.py", "line": n, "text": "x"} for n in (1, 2)]
    call = {"kind": "caller", "path": "shop/api.py", "line": 5, "symbol": "quote", "text": "return total(items) + 1"}
    cents = {"line": 2, "what": "It loses the cents.", "severity": "high", "evidence": seen}
    nothing = {"line": 2, "what": "quote() adds one to nothing.", "severity": "low", "evidence": [*seen, call], "fix": "Return 0."}
    first, second = ([cents], [nothing])[::turn]
    data = _two_answers(shop, monkeypatch, first, second, "--reach")
    assert [(i["what"], i["proof"], i["fix"]) for i in data["issues"]] == [
        (cents["what"], "minor", ""),
        (nothing["what"], "major", "Return 0."),
    ]
    assert all("shop/api.py" not in str(c) for c in data["issues"][0]["evidence"])


@pytest.mark.parametrize("turn", [1, -1])
def test_the_plain_control_sets_apart_what_was_so_before_the_change(shop, monkeypatch, turn):
    before = LOSS | {"new": False}
    alone = _two_answers(shop, monkeypatch, [before], [], "--plain", "--fail-on", "high")
    assert not alone["issues"] and [i["what"] for i in alone["pre_existing"]] == [LOSS["what"]]
    first, second = ([SLIP], [before])[::turn]
    data = _two_answers(shop, monkeypatch, first, second, "--plain")
    assert [i["what"] for i in data["issues"]] == [SLIP["what"]] and [i["what"] for i in data["pre_existing"]] == [LOSS["what"]]


@pytest.mark.parametrize("turn", [1, -1])
def test_one_remark_takes_in_at_most_one_of_each_other_answer(shop, monkeypatch, turn):
    leak, order, wait = ({"line": n, "what": w, "severity": s} for n, w, s in ((1, "It leaks.", "medium"), (2, "It loses the order.", "high"), (2, "It waits.", "medium")))  # fmt: skip
    first, second = ([leak, wait], [order])[::turn]
    data = _two_answers(shop, monkeypatch, first, second)
    assert len(data["issues"]) == 2 and data["issues"][0]["what"] == "It loses the order."  # the other answer named two problems there


def test_two_problems_of_one_answer_stay_two(shop, monkeypatch):
    data = _two_answers(shop, monkeypatch, [SLIP, LOSS], [])
    assert [(i["severity"], i["what"]) for i in data["issues"]] == [("high", LOSS["what"]), ("low", SLIP["what"])]


def test_one_problem_said_twice_stands_in_the_words_of_the_graver_one(shop, monkeypatch):
    seen = [{"kind": "diff", "path": "shop/cart.py", "line": n, "text": "x"} for n in (1, 2)]
    mild, grave = ({"line": 2, "what": w, "severity": s, "evidence": seen} for w, s in (("It can be None.", "medium"), ("Each empty cart ends in a crash.", "high")))  # fmt: skip
    for answers in (([mild], [grave]), ([grave], [mild])):
        data = _two_answers(shop, monkeypatch, *answers)
        assert [(i["severity"], i["what"]) for i in data["issues"]] == [("high", "Each empty cart ends in a crash.")]
        assert data["repeats"] == 1 and any("It can be None." in note for note in data["notes"])  # nothing is dropped unseen


def test_a_finding_of_our_own_keeps_its_words_beside_slighter_ones(shop, monkeypatch):
    shop.write("shop/cart.py", "def total(items, rate):\n    return sum(items) * rate\n")
    others = [{"line": 1, "what": "A name is unclear.", "severity": "low"}, {"line": 2, "what": "A comment is old.", "severity": "low"}]
    data = _two_answers(shop, monkeypatch, others, [])
    broken = [i for i in data["issues"] if "no longer match" in i["what"]]
    assert [i["severity"] for i in broken] == ["high"]
    assert all(
        any(o["what"] in n and "low" in n for n in data["notes"]) or o["what"] in {i["what"] for i in data["issues"]} for o in others
    )


@pytest.mark.parametrize(("older", "code"), [({}, 1), ({"new": True}, 1), ({"new": False}, 0)])
def test_the_gate_of_the_plain_review_leaves_out_what_is_older_than_the_change(shop, monkeypatch, older, code):
    issue = {"path": "shop/cart.py", "line": 2, "symbol": "total", "what": "x", "confidence": 9, "severity": "high"} | older
    shop.said[:] = [issue]
    result = _run(shop, "--fail-on", "high")
    assert result.exit_code == code, result.output
    assert "## Code graph" not in shop.asked[0] and len(shop.asked) == 1  # codex alone, asked once


def test_each_rule_of_our_own_says_what_a_person_sees(shop):
    assert SEEN_BY_RULE.keys() == RULES.keys() - {"llm"}  # that pass is a model's
    assert {of_rule(rule)[0] for rule in SEEN_BY_RULE} <= set(SEVERITIES) - {UNGRADED}
    shop.write("shop/cart.py", "def total(items, rate):\n    return sum(items) * rate\n")
    data = json.loads(_run(shop, "--no-model", "--format", "json").stdout)
    [broken] = [i for i in data["issues"] if "no longer match" in i["what"]]
    assert (broken["severity"], broken["severity_why"], broken["proof"]) == ("high", "the code raises an error", "major")
    assert [i["severity"] for i in data["issues"]] == sorted((i["severity"] for i in data["issues"]), key=SEVERITIES.index)
