"""Every remark of a review says how severe it is, the worst stand first, and none is left out."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.review import backend
from code_intel.review.model import RULES
from code_intel.review.severity import KEY, SEEN_BY_RULE, SEVERITIES, UNGRADED, ask, of_rule
from code_intel.review.verify import load_findings
from code_intel.tests.test_review_issues import plays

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

    plays(monkeypatch, fake)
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


@pytest.mark.parametrize("turn", [1, -1])
@pytest.mark.parametrize(("beside", "shown"), [("medium", ["medium", UNGRADED]), ("high", ["high", UNGRADED])])
def test_a_gate_does_not_open_because_one_without_a_grade_stands_beside_another(shop, monkeypatch, beside, shown, turn):
    """It can be as bad as any. Nobody says that the two are one failure, so both are shown."""
    first, second = ([{"line": 1, "what": "It waits.", "severity": beside}], [{"line": 2, "what": "Every order is lost."}])[::turn]
    data = _two_answers(shop, monkeypatch, first, second, "--fail-on", "high", code=1)
    assert [i["severity"] for i in data["issues"]] == shown


def test_the_report_says_that_its_severity_means_something_else_now(shop):
    data = json.loads(_run(shop, "--format", "json").stdout)
    assert data["schema"] == "code-intel.review/2"
    for saved in (data, data | {"schema": "code-intel.review/1"}):  # one that was saved before is taken, too
        assert [f["what"] for f in load_findings(json.dumps(saved))] == ORDER


@pytest.mark.parametrize("turn", [1, -1])
def test_one_that_was_so_before_the_change_does_not_take_the_place_of_a_new_one(shop, monkeypatch, turn):
    before = LOSS | {"line": 1, "new": False}  # the change writes line 2
    first, second = ([SLIP], [before])[::turn]
    data = _two_answers(shop, monkeypatch, first, second, "--fail-on", "high")
    assert [i["what"] for i in data["issues"]] == [SLIP["what"]] and [i["what"] for i in data["pre_existing"]] == [LOSS["what"]]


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
    before = LOSS | {"line": 1, "new": False}  # the change writes line 2
    alone = _two_answers(shop, monkeypatch, [before], [], "--plain", "--fail-on", "high")
    assert not alone["issues"] and [i["what"] for i in alone["pre_existing"]] == [LOSS["what"]]
    first, second = ([SLIP], [before])[::turn]
    data = _two_answers(shop, monkeypatch, first, second, "--plain")
    assert [i["what"] for i in data["issues"]] == [SLIP["what"]] and [i["what"] for i in data["pre_existing"]] == [LOSS["what"]]


@pytest.mark.parametrize(("older", "code"), [({}, 1), ({"new": True}, 1), ({"new": False, "line": 1}, 0), ({"new": False}, 1)])
def test_the_gate_of_the_plain_review_leaves_out_what_is_older_than_the_change(shop, monkeypatch, older, code):
    """Line 2 is written by the change, so what is wrong there is not older, whatever the reader says."""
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
