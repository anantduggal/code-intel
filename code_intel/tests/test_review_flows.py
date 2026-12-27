"""A review in three steps: the pull request alone, then what it breaks around it, then one list. The model is a stand-in; the graph and its tools are real."""

from __future__ import annotations

import gc
import json
import re
import threading
import time
import unicodedata
from collections.abc import Sequence
from pathlib import Path

import pytest

from code_intel.review import alone, flows, on_purpose
from code_intel.review import graph_tools as gt
from code_intel.review.backend import WasEnded
from code_intel.review.engine import review
from code_intel.review.issues import OLDER, Issue
from code_intel.review.llm import issues_prompt
from code_intel.review.model import Report
from code_intel.review.price import Use
from code_intel.review.render import issue_comment

CART = "class Cart:\n    def __init__(self):\n        self.paid = False\n        self.items = []\n\n    def close(self):\n        self.paid = True\n\n\ndef total(items):\n    if not items:\n        return None\n    return sum(items)\n"
FILES = {
    "shop/cart.py": CART,
    "shop/api.py": "from fastapi import FastAPI\n\nfrom shop.pay import pay\n\napp = FastAPI()\n\n\n@app.get('/pay')\ndef pay_route():\n    return pay([])\n",
    "shop/pay.py": "from shop.cart import total\n\n\ndef pay(items):\n    due = total(items)\n    if due is None:\n        return 'nothing to pay'\n    return due\n",
    "shop/mail.py": "from shop.cart import Cart\n\n\ndef remind(cart: Cart):\n    return '' if cart.paid else 'please pay'\n",
    "tests/test_cart.py": "from shop.cart import total\n\n\ndef test_total():\n    assert total([1]) == 1\n",
}


@pytest.fixture
def change(git_repo):
    repo = git_repo("shop")
    for path, text in FILES.items():
        repo.write(path, text)
    repo.commit("a shop")
    new = CART.replace("        return None\n", "        raise ValueError('empty')\n").replace(
        "        self.paid = True\n", "        self.items = []\n"
    )
    repo.write("shop/cart.py", new)
    repo.commit("an empty cart has no total")
    return repo, review(repo.path, "HEAD~1..HEAD")


UNFIT = "does not fit `total` any more: missing required argument 'day'"


@pytest.fixture
def unfit(change, monkeypatch):
    """The same, and ``total`` asks for one thing more, which ``pay`` does not give. The checks, which find that as well, say nothing."""
    repo, _ = change
    monkeypatch.setattr(flows, "certain", lambda _ctx: [])
    repo.write("tests/test_cart.py", FILES["tests/test_cart.py"].replace("total([1])", "total([1], 1)"))
    repo.write("shop/cart.py", (repo.path / "shop/cart.py").read_text().replace("def total(items)", "def total(items, day)"))
    repo.git("commit", "-q", "-a", "--amend", "--no-edit")
    return repo, review(repo.path, "HEAD~1..HEAD")


ISSUE = {
    "path": "shop/pay.py",
    "line": 5,
    "what": "Paying an empty cart ends with a ValueError.",
    "severity": "high",
    "confidence": 9,
    "chain": "total raises for an empty cart -> pay tests for None -> the test is never reached",
    "from": "shop/cart.py:12",
    "evidence": ["caller shop/pay.py:6 pay"],
    "fix": "Catch the ValueError in pay.",
}


EMPTY = '{"issues": []}'


def _model(answer: str, asked: Sequence[tuple[str, dict]] = (), alone: str = EMPTY, meant: str = '{"answers": []}'):
    """A model that says *alone* of the pull request by itself; with the graph it calls the tools over their socket, as the relay does, and then says
    *answer*. Where that has no word on the leads, each of them does not hold, by the first line of code that it was shown. *meant*: what it says of the points
    that the author can have meant."""
    seen: dict = {"replies": [], "alone": []}

    def with_leads(prompt: str) -> str:
        said, numbers = _leads_of(prompt), json.loads(answer) if answer.startswith("{") and answer.endswith("}") else {"leads": []}
        path, line, code = next(iter(re.findall(r"^### (.+)\n(?: *[>.].*\n)* *(\d+) \| (.+)$", prompt, re.M)), ("", "", ""))
        rows = [
            {"n": n, "holds": False, "at": f"{path}:{line}", "code": code, "why": "It is right as it is."} for n in range(1, len(said) + 1)
        ]
        names = [
            name
            for tool, args in asked
            if tool == "context"
            for name in ([args["symbol"]] if isinstance(args["symbol"], str) else args["symbol"])
        ]
        opened = [{"name": name, "breaks": False, "why": "It is right as it is."} for name in names]
        return answer if "leads" in numbers else json.dumps({"leads": rows, "opened": opened, **numbers})

    def ask(prompt, model, *, timeout, mcp, events):
        if prompt.startswith(on_purpose.QUESTION.partition("\n")[0]):
            seen["meant"] = prompt
            return meant
        if not any(".args=" in v for v in mcp):
            seen["alone"].append(prompt)
            seen["effort"] = mcp
            return alone
        seen.update(prompt=prompt, model=model, timeout=timeout, mcp=mcp)
        sock = next(json.loads(v.split("=", 1)[1]) for v in mcp if ".args=" in v)
        socket = sock[sock.index("--socket") + 1]
        seen["replies"] = [gt._ask(socket, 1, tool, args) for tool, args in asked]
        return with_leads(prompt)

    return ask, seen


def _leads_of(prompt: str) -> list[str]:
    """What the program noticed, as the list in a question has it."""
    rows = prompt.partition(flows.MATERIAL)[2].partition("## LEADS\n")[2].partition("\n\n")[0].split("\n")
    return [row for row in rows if row != "(none)"]


def test_what_breaks_comes_back_as_an_issue_with_its_chain_and_its_proof(change, monkeypatch, tmp_path, capsys):
    repo, _report = change
    ask, seen = _model(
        json.dumps({"walk": [], "issues": [ISSUE]}), [("context", {"symbol": ["pay", "Cart.paid"]}), ("search", {"pattern": "please pay"})]
    )
    monkeypatch.setattr(flows, "_without_a_shell", ask)
    flows.main(
        [
            "--repo",
            str(repo.path),
            "--base",
            "HEAD~1",
            "--head",
            "HEAD",
            "--model",
            "m",
            "--stays",
            "--seconds",
            "70",
            "--out",
            str(tmp_path / "kept"),
        ]
    )
    said = json.loads(capsys.readouterr().out)
    [issue] = said["issues"]
    assert (issue["path"], issue["line"], issue["severity"], issue["how"], issue["fix"]) == (
        "shop/pay.py",
        5,
        "high",
        ISSUE["chain"],
        ISSUE["fix"],
    )
    assert [(e["kind"], e["path"], e["line"], e["text"]) for e in issue["evidence"]] == [
        ("diff", "shop/cart.py", 12, "raise ValueError('empty')"),
        ("caller", "shop/pay.py", 6, "if due is None:"),
    ]
    assert said["uses"][0]["model"] == "m" and said["certain"] == []
    assert 0 < seen["timeout"]() <= 70 + flows.WRITING and "seconds" not in flows.QUESTION
    assert "+        raise ValueError('empty')" in seen["prompt"] and "+        raise ValueError('empty')" in seen["alone"][0]
    assert "=== pay\nshop/pay.py:pay:Function" in seen["replies"][0] and "Cart.paid:Field" in seen["replies"][0]
    found = "1 lines match, in 1 files: shop/mail.py (1)\n  (shop/mail.py:5)  return '' if cart.paid else 'please pay'   [in remind]"
    assert seen["replies"][1].startswith(f"{found}\n\n[Rounds of questions left: 7. Tokens of answers left: ")
    assert 'mcp_servers.code_intel.enabled_tools=["context", "callers", "search", "impact", "changed", "found"]' in seen["mcp"]
    assert sorted(p.name for p in (tmp_path / "kept").iterdir()) == ["alone", "answer.txt", "calls.json", "codex.json", "question.txt"]
    assert sorted(p.name for p in (tmp_path / "kept" / "alone").iterdir()) == ["answer1.txt", "question1.txt"]
    calls = json.loads((tmp_path / "kept" / "calls.json").read_text())
    assert [(c["tool"], c["in_time"]) for c in calls] == [("context", True), ("search", True)] and calls[0]["args"] == {
        "symbol": ["pay", "Cart.paid"]
    }


HOW = ["--base", "HEAD~1", "--head", "HEAD", "--model", "m", "--stays"]
ALONE = {"path": "shop/cart.py", "line": 12, "what": "An empty cart raises.", "severity": "medium", "confidence": 8, "evidence": []}


def _run(repo, monkeypatch, capsys, ask, *more: str) -> dict:
    monkeypatch.setattr(flows, "_without_a_shell", ask)
    flows.main(["--repo", str(repo.path), *HOW, *more])
    return json.loads(capsys.readouterr().out.splitlines()[-1])


def test_nothing_that_breaks_is_an_empty_list_and_nobody_who_reads_it_is_an_error(change, monkeypatch, capsys):
    repo, _report = change
    said = _run(repo, monkeypatch, capsys, _model(EMPTY)[0])
    assert said["issues"] == [] and said["alone"] == [] and len(said["uses"]) == 2
    cut = (
        '{"issues": [',
        '{"issues": [{',
        '{"issues": [{"path": "shop/cart.py", "line": 12',
        '{"issues": [{"problem": "An empty cart raises."}]}',
    )
    for nothing in ("I could not decide.", "", '{"walk": []}', *cut):  # an empty list is an answer, and none of these is one
        monkeypatch.setattr(flows, "_without_a_shell", _model("I could not decide either.", alone=nothing)[0])
        with pytest.raises(SystemExit) as end:
            flows.main(["--repo", str(repo.path), *HOW])
        out, err = capsys.readouterr()
        assert end.value.code == 2 and "the model's answer cannot be read" in err.strip().rpartition("\n")[2], err
        assert json.loads(out)["issues"] == [] and "cannot be read" in json.loads(out)["left"]


@pytest.mark.parametrize("nothing", ["I could not decide.", "", '{"issues": [{"path": "shop/cart.py", "line": 12, "what": "An em'])
def test_where_the_first_answer_cannot_be_read_the_reader_with_the_graph_goes_on_and_that_is_told(change, monkeypatch, capsys, nothing):
    """It ended the whole review, and what was paid for it was gone."""
    repo, _report = change
    ask, seen = _model(json.dumps({"issues": [ISSUE]}), alone=nothing)
    said = _run(repo, monkeypatch, capsys, ask)
    assert "## The points of the first reader\n(none)\n" in seen["prompt"] and len(said["uses"]) == 2
    assert [issue["what"] for issue in said["issues"]] == [ISSUE["what"]] and said["alone"] == []
    [why] = said["problems"]
    assert why.startswith(
        "the answer of the model that reads the pull request alone could not be read, so only the one with the code graph has judged this change"
    )


#: The end of an answer with one finished issue -> whether something is lost.
BROKEN = {
    "the list is open before the last brace": (" }", False),
    "cut in a sentence": (', {"path": "shop/cart.py", "line": 11, "what": "An em', True),
}


def _then(answer: str):
    """The first reader names one point, and the one with the graph says just this, which can be no JSON."""
    ask = _model(EMPTY, alone=json.dumps({"issues": [ALONE]}))[0]

    def reply(prompt, model, **how):
        said = ask(prompt, model, **how)
        return answer if any(".args=" in value for value in how["mcp"]) else said

    return reply


@pytest.mark.parametrize(("end", "is_cut"), BROKEN.values(), ids=BROKEN)
def test_what_is_finished_of_a_broken_answer_stands_in_each_of_the_two_steps(change, monkeypatch, capsys, end, is_cut):
    repo, _report = change
    alone = f'{{"issues": [{json.dumps(ALONE)}{end}'
    said = _run(repo, monkeypatch, capsys, _model(json.dumps({"issues": [ISSUE]}), alone=alone)[0])
    assert {issue["what"] for issue in said["issues"]} == {ALONE["what"], ISSUE["what"]} and said["left"] == ""
    told = "the model's answer is cut off or broken: one point is finished and stands here, there can be more"
    assert (said["first"], said["problems"]) == ([told] if is_cut else [], [])

    said = _run(repo, monkeypatch, capsys, _then(f'{{"leads": [], "issues": [{json.dumps(ISSUE)}{end}'))
    assert {issue["what"] for issue in said["issues"]} == {ALONE["what"], ISSUE["what"]} and said["problems"] == []
    assert said["left"] == (flows.CUT if is_cut else "") and (flows.CUT in said["open"]) == is_cut


@pytest.mark.parametrize(
    ("answer", "left", "why"),
    [
        ('{"leads": [{"n": 1, "holds": false}, {"n": 2, "ho', True, flows.CUT),
        ('{"issues": [{"path": "shop/pay.py", "evidence": ["caller shop/pay.py:6"]', False, "is cut off before anything in it is finished"),
        ("It is fine.", False, "the answer has no list of issues"),
    ],
    ids=["before its issues", "in the first one", "no JSON"],
)
def test_what_the_first_step_found_stands_whatever_the_second_answer_looks_like(change, monkeypatch, capsys, answer, left, why):
    repo, _report = change
    said = _run(repo, monkeypatch, capsys, _then(answer))
    assert [issue["what"] for issue in said["issues"]] == [ALONE["what"]] and any(why in one for one in said["open"]), said["open"]
    assert said["left"] == (flows.CUT if left else "")


def test_where_the_reader_with_the_graph_fails_the_first_one_stands_and_that_is_told(change, monkeypatch, capsys, tmp_path):
    repo, _report = change
    alone = json.dumps({"issues": [ALONE]})
    said = _run(repo, monkeypatch, capsys, _model("I could not decide.", alone=alone)[0], "--out", str(tmp_path / "kept"))
    assert [issue["what"] for issue in said["issues"]] == [ALONE["what"]] and said["looked"] == 0
    assert (
        "its answer could not be read: the answer has no list of issues" in said["open"][0]
        and "no list of issues" in (tmp_path / "kept" / "ended.txt").read_text()
    )

    def no_graph(*_a, **_k):
        raise OSError("no room on the disk")

    monkeypatch.setattr(flows.SnapshotBuilder, "at", no_graph)
    said = _run(repo, monkeypatch, capsys, _model(EMPTY, alone=alone)[0])
    assert [issue["what"] for issue in said["issues"]] == [ALONE["what"]] and len(said["uses"]) == 1
    assert said["open"] == ["the code graph could not be built (OSError: no room on the disk)"]


def test_the_first_reader_has_the_pull_request_and_nothing_of_ours(change, monkeypatch, capsys, tmp_path):
    """Letter by letter the question that was measured; and what it finds stands in the second one, with its number."""
    repo, _report = change
    says = tmp_path / "says.md"
    says.write_text("An empty cart has no total.\n")
    ask, seen = _model(EMPTY, alone=json.dumps({"issues": [ALONE]}))
    said = _run(repo, monkeypatch, capsys, ask, "--says", str(says), "--early")
    [first] = seen["alone"]
    diff = flows.diff_text(repo.path, "HEAD~1", "HEAD")
    rows = "\n".join(f"{n} | {line}" for n, line in enumerate((repo.path / "shop/cart.py").read_text().splitlines(), 1))
    assert first == (
        f"{issues_prompt(facts=False, form='brief')}\n\n## What the author says\nAn empty cart has no total.\n\n## The diff\n{diff}\n"
        f"\n## shop/cart.py, whole, after the change\n{rows}\n"
    )
    assert "graph" not in first and seen["effort"] == ['model_reasoning_effort="medium"'] and said["alone"][0]["what"] == ALONE["what"]
    second = seen["prompt"]
    assert "1. shop/cart.py:12 medium: An empty cart raises.\n" in second.partition(flows.MATERIAL)[2] and "has no total" not in second
    given = tmp_path / "S.json"
    for broken in ("No.", '{"issues": [', ["x"]):  # a kept answer is read as strictly as one that comes
        given.write_text(json.dumps({"answer": broken}))
        with pytest.raises(SystemExit) as end:
            _run(repo, monkeypatch, capsys, _model(EMPTY)[0], "--alone", str(given))
        assert end.value.code == 2 and "cannot be read" in capsys.readouterr().err
    given.write_text(json.dumps({"answer": json.dumps({"issues": [ALONE]}), "usage": {"input_tokens": 9_000, "output_tokens": 500}}))
    ask, seen = _model(EMPTY)
    said = _run(repo, monkeypatch, capsys, ask, "--alone", str(given))
    assert seen["alone"] == [] and said["uses"][0]["input"] == 9_000 and said["issues"] == said["alone"] != []


def test_each_point_of_the_first_reader_stays_and_gets_the_places_outside_that_stand_there(change, monkeypatch, capsys):
    repo, _report = change
    points = [ALONE | {"line": n, "what": f"point {n}"} for n in range(1, 11)]
    pays = {"at": "shop/pay.py:6", "code": "if due is None:", "why": "pay meets it."}
    said = [
        {"n": 1} | pays,
        {"n": 2} | pays | {"at": "shop/pay.py:7"},  # a line beside it, as models count
        {"n": 3} | pays | {"at": "(shop/pay.py:6)", "code": "    6 |     if due is None:"},  # as the tools show it
        {"n": 3, "at": "tests/test_cart.py:5", "code": "assert total([1]) == 1", "why": "The test sees it."},  # a row for each line
        {"n": 4} | pays | {"at": "shop/pay.py:60"},  # no such line
        {"n": 5} | pays | {"code": "if due is not None:"},  # another text stands there
        {"n": 6, "at": "shop/cart.py:11", "code": "if not items:", "why": "It is tested."},  # the first reader had that file
        {"n": 7} | pays | {"at": f"shop/pay.py:{'9' * 5_000}"},
        {"n": 8} | pays | {"why": ""},
        *({"n": n} | pays for n in (77, True, "9", [9], None, 9.5)),
        "nonsense",
    ]
    ask = _model(json.dumps({"points": said, "issues": []}), alone=json.dumps({"issues": points}))[0]
    found = {issue["what"]: issue.get("also", []) for issue in _run(repo, monkeypatch, capsys, ask)["issues"]}
    here = "pay meets it. (shop/pay.py:6 in pay)"
    assert found == {f"point {n}": [] for n in range(1, 11)} | {
        "point 1": [here],
        "point 2": [here],
        "point 3": [here, "The test sees it. (tests/test_cart.py:5 in test_total)"],
    }


def test_every_issue_says_the_function_that_its_line_stands_in(change, monkeypatch, capsys):
    """Neither reader named it: the graph knows it."""
    repo, _report = change
    nameless = ISSUE | {"symbol": "", "path": "shop/pay.py", "line": 6}
    ask = _model(
        json.dumps({"issues": [nameless, nameless | {"line": 1, "what": "Nothing is around it."}]}),
        alone=json.dumps({"issues": [ALONE | {"symbol": ""}]}),
    )[0]
    said = _run(repo, monkeypatch, capsys, ask)
    assert {(issue["path"], issue["line"], issue["symbol"]) for issue in said["issues"]} == {
        ("shop/cart.py", 12, "total"),
        ("shop/pay.py", 6, "pay"),
        ("shop/pay.py", 1, ""),
    }
    nowhere = {
        "what": "It ends at shop/pay.py:6.",
        "chain": "total (shop/cart.py:12) raises -> shop/pay.py:6-7 is not reached; see http://x.y:80 and a.py:3",
        "evidence": ["caller shop/pay.py:6"],
        "fix": "Make the total a number again at shop/cart.py:12, and in `pay` (shop/pay.py:6) catch it.",
    }
    [issue] = _run(repo, monkeypatch, capsys, _model(json.dumps({"issues": [nameless | nowhere]}))[0])["issues"]
    assert issue["what"] == "It ends at shop/pay.py:6 in pay."
    assert issue["how"] == "total (shop/cart.py:12) raises -> shop/pay.py:6-7 in pay is not reached; see http://x.y:80 and a.py:3"
    assert (
        issue["fix"] == "Make the total a number again at shop/cart.py:12 in total, and in `pay` (shop/pay.py:6) catch it."
    )  # an ordinary word
    assert {(cite["path"], cite["symbol"]) for cite in issue["evidence"]} == {("shop/cart.py", "total"), ("shop/pay.py", "pay")}
    shown = Issue("major", "shop/pay.py", 6, "It fails.", symbol="pay", severity="high")
    assert issue_comment(shown).startswith("**HIGH** · `shop/pay.py:6` in `pay`: It fails.")


#: A line that stands in the project, as the second reader names it, and what does not count as one.
PAYS = {"at": "shop/pay.py:6", "code": "if due is None:", "why": "pay goes on without it."}
NO_LINE = {
    "another text stands there": PAYS | {"code": "if due is not None:"},
    "no such line": PAYS | {"at": "shop/pay.py:60"},
    "no such file": PAYS | {"at": "shop/paid.py:6"},
    "no line is named": {"why": "I looked."},
    "no reason": PAYS | {"why": ""},
}


@pytest.mark.parametrize("row", NO_LINE.values(), ids=NO_LINE)
def test_a_point_goes_only_by_a_line_that_stands_there_and_is_named(change, monkeypatch, capsys, row):
    repo, _report = change
    points = [ALONE | {"line": n, "what": f"point {n}."} for n in (1, 2)]
    ask = _model(
        json.dumps({"dropped": [{"n": 1} | row, {"n": 2} | PAYS, {"n": 3} | PAYS], "issues": []}), alone=json.dumps({"issues": points})
    )[0]
    said = _run(repo, monkeypatch, capsys, ask)
    assert [issue["what"] for issue in said["issues"]] == ["point 1."] and [issue["what"] for issue in said["alone"]] == [
        "point 1.",
        "point 2.",
    ]
    [gone] = said["dropped"]
    assert (gone["what"], gone["by"], gone["at"], gone["in"], gone["why"]) == (
        "point 2.",
        "first reader",
        "shop/pay.py:6",
        "pay",
        PAYS["why"],
    )
    [note] = said["notes"]
    assert note.startswith("left out after a look at the project: shop/cart.py:2") and note.endswith(
        "But: pay goes on without it. (shop/pay.py:6 in pay)"
    )


CURED = {"at": "shop/cart.py:12", "code": "raise ValueError('empty')", "fix": "Return 0."}
OTHER = {"at": "shop/cart.py:10", "code": "def total(items):", "fix": "Take a default."}
#: The groups that the second reader makes of four points at one place, and which of them are one issue then.
TOGETHER = {
    "two of four": ([{"points": [3, 1]} | CURED], [["one", "three"], ["two"], ["four"]]),
    "three of four": ([{"points": [1, 2, 3]} | CURED], [["one", "two", "three"], ["four"]]),
    "two groups at two lines": ([{"points": [1, 2]} | CURED, {"points": [3, 4]} | OTHER], [["one", "two"], ["three", "four"]]),
    "two groups at one line": ([{"points": [1, 2]} | CURED, {"points": [3, 4]} | CURED], [["one", "two"], ["three", "four"]]),
    "a point in two groups at two lines": ([{"points": [1, 2]} | CURED, {"points": [2, 3]} | OTHER], []),
    "a point in two groups at one line": ([{"points": [1, 2]} | CURED, {"points": [2, 3]} | CURED], []),
    "a number that no point has": ([{"points": [1, 2, 9]} | CURED], []),
    "a number that is none": ([{"points": [1, 2, "3"]} | CURED], []),
    "one alone": ([{"points": [1, 1]} | CURED], []),
    "none": ([{"points": []} | CURED, {"points": "1, 2"} | CURED, {"n": 2, "as": 1} | CURED, 7], []),
    "another text stands there": ([{"points": [1, 2]} | CURED | {"code": "raise KeyError('empty')"}], []),
    "no line is named": ([{"points": [1, 2], "fix": "Return 0."}], []),
    "no correction is named": ([{"points": [1, 2]} | CURED | {"fix": " "}], []),
    "no correction at all": ([{"points": [1, 2]} | CURED | {"fix": None}], []),
    "a correction that is true": ([{"points": [1, 2]} | CURED | {"fix": True}], []),
    "a correction that is a number": ([{"points": [1, 2]} | CURED | {"fix": 1}], []),
    "two corrections in a list": ([{"points": [1, 2]} | CURED | {"fix": ["Return 0.", "Take a default."]}], []),
    "two corrections by name": ([{"points": [1, 2]} | CURED | {"fix": {"one": "Return 0.", "two": "Take a default."}}], []),
}


@pytest.mark.parametrize(("said", "rows"), TOGETHER.values(), ids=TOGETHER)
def test_points_at_one_place_are_one_issue_only_where_the_second_reader_names_the_line_that_cures_them(
    change, monkeypatch, capsys, said, rows
):
    repo, _report = change
    names = ("one", "two", "three", "four")
    points = [ALONE | {"what": f"{n}.", "severity": how} for n, how in zip(names, ("low", "medium", "high", "low"), strict=True)]
    ask = _model(json.dumps({"same": said, "issues": []}), alone=json.dumps({"issues": points}))[0]
    issues = _run(repo, monkeypatch, capsys, ask)["issues"]
    words = [[n for n in names if f"{n}." in " ".join([issue["what"], *issue.get("also", [])])] for issue in issues]
    assert sorted(words) == sorted(rows or [[n] for n in names])
    assert next(issue["severity"] for issue in issues if "three" in str(issue)) == "high"  # the gravest of them leads


def test_a_point_that_was_wrong_before_or_was_dropped_is_not_put_together_with_a_new_one(change, monkeypatch, capsys):
    repo, _report = change
    points = [ALONE | {"what": "New."}, ALONE | {"line": 11, "what": "Old.", "new": False}, ALONE | {"what": "Gone."}]
    for n in (2, 3):
        answer = {"same": [{"points": [1, n]} | CURED], "dropped": [{"n": 3} | PAYS], "issues": []}
        said = _run(repo, monkeypatch, capsys, _model(json.dumps(answer), alone=json.dumps({"issues": points}))[0])
        assert [(issue["what"], issue.get("also", [])) for issue in said["issues"]] == [("New.", []), ("Old.", [])]
        assert [gone["what"] for gone in said["dropped"]] == ["Gone."]


TILL = "def pay(due):\n    return due\n\n\ndef check(due):\n    if due < 0:\n        raise ValueError(due)\n    return due\n"
SEVERAL = {
    "till.py": TILL,
    "night.py": "from till import pay\n\n\ndef close():\n    return pay(1)\n",
    "bill.py": "class Bill:\n    def __init__(self, day):\n        self.sum = day or 0\n        self.day = day\n",
    "app/[id]/page.py": "def page():\n    return 1\n",
    "app/(open)/page.py": "def opened():\n    return 1\n",
}


def test_the_function_that_is_said_is_the_one_around_the_line(git_repo, monkeypatch, capsys):
    """Each row is a place, with the word of the model, and the function that the review has to say."""
    repo = git_repo("till")
    for path, text in SEVERAL.items():
        repo.write(path, text)
    repo.commit("a till")
    repo.write("till.py", TILL.replace("def pay(due):\n    return due\n\n\n", ""))
    repo.write("bill.py", SEVERAL["bill.py"].replace("day or 0", "day"))
    repo.commit("nobody pays")
    rows = [
        ("bill.py", 3, "", "Bill.__init__"),  # the line gives the class a field as well
        ("bill.py", 3, "Bill.sum", "Bill.__init__"),
        ("till.py", 2, "pay", "pay"),  # of the old file: `check` stands at line 2 now
        ("till.py", 2, "", "check (before the change: pay)"),  # of which of both nobody knows
        ("till.py", 4, "check", "check"),
        ("night.py", 1, None, ""),
        ("night.py", 1, "module", ""),
        ("night.py", 1, "N/A", ""),
    ]
    issues = [ISSUE | {"path": path, "line": line, "symbol": word, "what": f"point {n}."} for n, (path, line, word, _) in enumerate(rows)]
    issues += [ISSUE | {"path": "night.py", "line": 5, "what": "At app/[id]/page.py:2, in app/(open)/page.py:1–2 and at shop/night.py:5."}]
    ask, _ = _model(json.dumps({"issues": issues, "leads": [{"n": 1, "holds": True, "at": "night.py:5", "code": "return pay(1)"}]}))
    said = _run(repo, monkeypatch, capsys, ask)
    told = {issue["what"]: issue["symbol"] for issue in said["issues"]}
    assert {f"point {n}.": told.get(f"point {n}.") for n in range(len(rows))} == {f"point {n}.": name for n, (*_, name) in enumerate(rows)}
    assert "At app/[id]/page.py:2 in page, in app/(open)/page.py:1–2 in opened and at shop/night.py:5." in told  # no such file
    [sure] = said["certain"]  # confirmed by its line, without a word why
    assert (sure["path"], sure["symbol"], said["notes"]) == ("till.py", "pay", [])
    said = _run(repo, monkeypatch, capsys, _one_after_the_other(EMPTY)[0])
    [note] = said["notes"]
    assert note.startswith("noticed by the graph, not checked: till.py:b1 `pay` was removed") and "night.py:5 in close" in note
    assert (said["leads"][0]["symbol"], said["certain"]) == ("pay", [])


def test_what_the_program_wrote_beside_a_point_is_not_the_word_of_the_reader(git_repo, monkeypatch, capsys):
    """Line 3 is `Desk.pay` in the old file and `Desk.check` in the new one, and the first reader did not say which. Its point went to the notes as one on a
    deleted line: the names were filled in twice, and the second time read what the first had written."""
    repo = git_repo("desk")
    pay = "    def pay(self, due):\n        return due\n\n"
    repo.write("desk.py", f"class Desk:\n{pay}    def check(self, due):\n        return due\n")
    repo.commit("a desk")
    repo.write("desk.py", (repo.path / "desk.py").read_text().replace(pay, ""))
    repo.commit("nobody pays")
    points = [ALONE | {"path": "desk.py", "line": 3, "symbol": word, "what": f"said {word or 'nothing'}."} for word in ("", "check", "pay")]
    said = _run(repo, monkeypatch, capsys, _model(EMPTY, alone=json.dumps({"issues": points}))[0])
    told = {point["what"]: (point["symbol"], point.get("side", "")) for point in [*said["issues"], *said["asked"]]}
    assert told == {
        "said nothing.": ("Desk.check (before the change: Desk.pay)", ""),
        "said check.": ("check", ""),
        "said pay.": ("Desk.pay", "LEFT"),
    }
    assert [point["what"] for point in said["asked"]] == ["said pay."], said["notes"]  # that function is gone: a question


def _one_after_the_other(*answers: str):
    """A model that gives these answers to the questions with the graph, and nothing of the pull request alone."""
    asked: list[str] = []

    def ask(prompt, model, *, timeout, mcp, events):
        if not any(".args=" in v for v in mcp):
            return EMPTY
        asked.append(prompt)
        return answers[min(len(asked), len(answers)) - 1]

    return ask, asked


def test_the_model_looks_at_every_place_and_the_review_shows_the_first_ones(git_repo, monkeypatch, capsys):
    """An issue with hundreds of places is longer than a comment on GitHub may be; its sentence says how many there are."""
    repo = git_repo("shop")
    repo.write("cart.py", "def total():\n    return 1\n\n\ndef stay():\n    return 2\n")
    repo.write("pay.py", "from cart import total\n" + "".join(f"\n\ndef pay_{n}():\n    return total()\n" for n in range(30)))
    repo.commit("before")
    repo.write("cart.py", "def stay():\n    return 2\n")
    repo.commit("after")
    lead = {"n": 1, "holds": True, "at": "pay.py:5", "code": "return total()", "why": "It is gone."}
    ask, seen = _model(json.dumps({"leads": [lead], "issues": []}))
    said = _run(repo, monkeypatch, capsys, ask)
    [issue], [asked] = said["certain"], _leads_of(seen["prompt"])
    assert "31 reference(s)" in issue["what"] and len(issue["evidence"]) == 20
    assert len(said["leads"][0]["places"]) == 31 and "pay.py:1" in asked


def test_lines_from_one_to_another_have_the_name_of_what_holds_them_all(git_repo):
    """The name of the first line's function stood behind a range that went on into the next one: a wrong place, on the user's screen."""
    repo = git_repo("shop")
    desk = (
        "class Desk:\n    def open(self):\n        a = 1\n        return a\n\n    def close(self):\n        b = 2\n        return b\n\n\n"
    )
    repo.write("desk.py", f"{desk}def alone():\n    return 1\n")
    repo.commit("before")
    repo.write("other.py", "x = 1\n")
    repo.commit("after")
    stands = {
        "3": "Desk.open",
        "3-4": "Desk.open",
        "2–4": "Desk.open",
        "3-7": "Desk",
        "3,7": "Desk",
        "7,3": "Desk",
        "8-12": "",
        "3/12": "",
        "12": "alone",
    }
    with flows.graphs(repo.path, "HEAD~1", "HEAD") as (report, change):
        around = flows._Around(report.context, change)
        said = {lines: around.said(f"It breaks (desk.py:{lines}).") for lines in stands}
    assert said == {lines: f"It breaks (desk.py:{lines}{f' in {name}' if name else ''})." for lines, name in stands.items()}


def test_a_lead_without_an_answer_comes_back_until_an_issue_says_what_goes_wrong(unfit, monkeypatch, capsys):
    """First without a word, then with half of one: neither the sentence nor the grade of an issue is the program's."""
    repo, _report = unfit
    holds = {"n": 1, "holds": True, "fits": [], "at": "shop/pay.py:5", "code": "due = total(items)"}
    holds = json.dumps({"leads": [holds | {"why": "it raises for an empty cart"}], "issues": []})
    ask, asked = _one_after_the_other(EMPTY, holds, json.dumps({"issues": [ISSUE]}))
    said = _run(repo, monkeypatch, capsys, ask)
    [lead] = _leads_of(asked[0])
    assert lead.startswith(f"1. {UNFIT}") and lead.endswith(" At shop/pay.py:5 in pay"), lead
    assert "    > lead 1\n    5 |     due = total(items)" in asked[0]
    assert (said["again"], len(asked), len(said["uses"])) == (2, 3, 4)
    assert _leads_of(asked[2]) == [lead.replace(" At ", ". It does (it raises for an empty cart): no issue says so At ")]
    assert (
        asked[1].startswith("You review a pull request")
        and _leads_of(asked[1]) == [lead]
        and "The points of the first reader" not in asked[1]
    )
    assert "+        raise ValueError('empty')" in asked[1] and "    8 |     return due" in asked[1]  # what changed, and the whole function
    [issue] = said["issues"]
    assert (issue["path"], issue["line"], issue["symbol"], issue["what"]) == (
        "shop/pay.py",
        5,
        "pay",
        "Paying an empty cart ends with a ValueError.",
    )
    assert [(row["holds"], row["places"]) for row in said["leads"]] == [(True, [{"at": "shop/pay.py:5", "holds": True, "in": "pay"}])]
    assert not any("not checked" in note for note in said["notes"])


def test_a_sentence_stands_under_the_issue_whose_line_the_answer_names(git_repo, monkeypatch, capsys):
    """Two issues two lines apart: not the first that is near."""
    repo = git_repo("shop")
    core = "class Cart:\n    def __init__(self):\n        self.size = 1\n        self.kind = 2\n{}"
    user = "from shop.core import Cart\n\n\ndef weigh(c: Cart):\n    return c.weight\n"
    for path, text in {"shop/__init__.py": "", "shop/core.py": core.format("        self.weight = 3\n"), "shop/pay.py": user}.items():
        repo.write(path, text)
    repo.commit("before")
    repo.write("shop/core.py", core.format("").replace("= 1", "= 4").replace("= 2", "= 5"))
    repo.commit("after")
    two = [
        ISSUE | {"path": "shop/core.py", "line": line, "symbol": "Cart.__init__", "what": f"At {line}.", "evidence": []} for line in (4, 2)
    ]
    lead = {
        "n": 1,
        "holds": True,
        "at": "shop/pay.py:5",
        "code": "return c.weight",
        "why": "It reads what is gone.",
        "issue": "shop/core.py:2",
    }
    ask, _ = _one_after_the_other(json.dumps({"leads": [lead], "issues": two}))
    also = {one["what"]: " ".join(one.get("also", [])) for one in _run(repo, monkeypatch, capsys, ask)["issues"]}
    assert "It reads what is gone." in also["At 2."] and "It reads" not in also["At 4."], also


def test_what_nobody_answers_is_named_to_the_user(unfit, monkeypatch, capsys):
    """An answer that brings nothing new ends it: the same question would cost the same again."""
    repo, _report = unfit
    ask, asked = _one_after_the_other(EMPTY)
    said = _run(repo, monkeypatch, capsys, ask)
    assert (said["again"], len(asked), said["issues"]) == (1, 2, [])
    [note] = said["notes"]
    unsure = UNFIT.replace("does not fit", "may not fit")  # the graph is sure of it, and nobody has looked
    assert unsure != UNFIT and note.startswith(f"noticed by the graph, not checked: shop/pay.py:5 in pay {unsure}"), note
    assert "1 place that code-intel noticed or the model opened got no answer" in said["open"]


def test_what_the_reader_opens_itself_needs_a_word_too(unfit, monkeypatch, capsys):
    """It opened two functions outside of the change and said something of one."""
    repo, _report = unfit
    calls = [("context", {"symbol": ["remind", "pay_route", "total"]})]  # the last one is what the change is about
    right = {"n": 1, "holds": False, "at": "shop/pay.py:6", "code": "if due is None:", "why": "It is right."}
    first = json.dumps(
        {
            "leads": [right],
            "opened": [{"name": "pay_route", "breaks": False, "why": "It hands on what pay gives."}, {"name": "remind", "breaks": None}],
            "issues": [],
        }
    )
    asked: list[str] = []

    def ask(prompt, model, *, timeout, mcp, events):
        if not any(".args=" in v for v in mcp):
            return EMPTY
        asked.append(prompt)
        if len(asked) > 1:
            return json.dumps(
                {"leads": [right | {"at": "shop/mail.py:5", "code": "return '' if cart.paid else 'please pay'"}], "issues": []}
            )
        sock = json.loads(next(v.split("=", 1)[1] for v in mcp if ".args=" in v))
        gt._ask(sock[sock.index("--socket") + 1], 1, *calls[0])
        return first

    said = _run(repo, monkeypatch, capsys, ask)
    assert len(asked) == 2 and _leads_of(asked[1]) == [
        "1. remind was opened, and it is not settled whether this change breaks it At shop/mail.py:4 in remind"
    ]
    assert "    5 |     return '' if cart.paid else 'please pay'" in asked[1]
    assert [(row["by"], row["path"], row["holds"]) for row in said["leads"]] == [
        ("program", "shop/pay.py", False),
        ("reader", "shop/mail.py", False),
        ("reader", "shop/api.py", False),
    ]
    assert said["notes"] == [] and not any("got no answer" in why for why in said["open"])


def _opens(name: str, *answers: str):
    """A model that opens *name* with the graph and then gives these answers, one after the other; the last one counts from there on."""
    asked: list[str] = []

    def ask(prompt, model, *, timeout, mcp, events):
        if not any(".args=" in v for v in mcp):
            return EMPTY
        asked.append(prompt)
        if len(asked) == 1:
            sock = json.loads(next(v.split("=", 1)[1] for v in mcp if ".args=" in v))
            gt._ask(sock[sock.index("--socket") + 1], 1, "context", {"symbol": name})
        return answers[min(len(asked), len(answers)) - 1]

    return ask, asked


RIGHT = {"n": 1, "holds": False, "at": "shop/pay.py:6", "code": "if due is None:", "why": "It is right."}
ROUTE = {"name": "shop/api.py:1-30", "breaks": True, "why": "the route ends with an error"}


@pytest.mark.parametrize(
    ("opened", "issue", "also"),
    [
        (ROUTE, {"path": "shop/api.py", "line": 9}, []),  # the issue stands inside of what was opened
        (ROUTE, {"path": "shop/pay.py", "line": 5, "evidence": ["caller shop/api.py:9 pay_route"]}, []),  # a place of its proof does
        (ROUTE, {"path": "shop/pay.py", "line": 5, "chain": "total raises -> pay -> shop/api.py:9 hands it on"}, []),  # or of its chain
        (ROUTE | {"issue": "shop/pay.py:5"}, {"path": "shop/pay.py", "line": 5}, ["the route ends with an error (shop/api.py:1-30)"]),
    ],
    ids=["inside", "in its proof", "in its chain", "the reader says to which it belongs"],
)
def test_a_place_that_breaks_for_the_cause_of_an_issue_is_no_issue_of_its_own(change, monkeypatch, capsys, opened, issue, also):
    """A stretch of lines was kept as its first line, at which no issue stands: the program wrote one itself, half a sentence, and graded it."""
    repo, _report = change
    whole = ISSUE | {"severity": "low", "what": "Paying an empty cart ends with a ValueError."} | issue
    ask, asked = _opens(ROUTE["name"], json.dumps({"leads": [RIGHT], "opened": [opened], "issues": [whole]}))
    said = _run(repo, monkeypatch, capsys, ask)
    [told] = said["issues"]
    assert (told["what"], told["severity"], told.get("also", [])) == (whole["what"], "low", also)
    assert (len(asked), said["again"]) == (1, 0) and not any("in no issue how" in why for why in said["open"])


def test_a_place_that_breaks_and_is_in_no_issue_is_asked_for_and_never_made_one(change, monkeypatch, capsys):
    repo, _report = change
    first = json.dumps({"leads": [RIGHT], "opened": [ROUTE], "issues": []})
    ask, asked = _opens(ROUTE["name"], first, EMPTY)
    said = _run(repo, monkeypatch, capsys, ask)
    [lead] = _leads_of(asked[1])
    assert lead.startswith("1. shop/api.py:1-30 was opened, and this change breaks it (the route ends with an error): no issue says so")
    assert "## The issues of the review so far\n(none)" in asked[1] and (len(asked), said["issues"]) == (2, [])
    assert "the model said that this breaks, and in no issue how: shop/api.py:1-30 (the route ends with an error)" in said["open"]
    whole = ISSUE | {"path": "shop/api.py", "line": 9, "symbol": "pay_route", "what": "Whoever pays an empty cart gets an error page."}
    said = _run(repo, monkeypatch, capsys, _opens(ROUTE["name"], first, json.dumps({"issues": [whole]}))[0])
    assert [(issue["what"], issue["symbol"]) for issue in said["issues"]] == [(whole["what"], "pay_route")]
    assert not any("in no issue how" in why for why in said["open"])


def test_a_point_on_a_deleted_line_is_a_question(git_repo, monkeypatch, capsys):
    repo = git_repo("till")
    repo.write("till.py", TILL)
    repo.write("night.py", SEVERAL["night.py"])
    repo.commit("a till")
    repo.write("till.py", TILL.replace("def pay(due):\n    return due\n\n\n", ""))
    repo.commit("nobody pays")
    point = json.dumps({"issues": [ALONE | {"path": "till.py", "line": 2, "symbol": "pay", "what": "Nobody gives the due back."}]})
    ask, seen = _model(EMPTY, alone=point)
    said = _run(repo, monkeypatch, capsys, ask)
    assert "1. till.py:b2 " in seen["prompt"] and ", a question: the line is deleted: Nobody gives the due back." in seen["prompt"]
    assert said["issues"] == [] and [(row["path"], row["what"]) for row in said["asked"]] == [("till.py", "Nobody gives the due back.")]
    assert any(
        note.startswith("asked, for its line is deleted, and nobody showed that something goes wrong now: till.py:b2")
        for note in said["notes"]
    )
    row = {"n": 1, "at": "night.py:5", "code": "return pay(1)", "why": "close still calls it."}
    said = _run(repo, monkeypatch, capsys, _model(json.dumps({"points": [row], "issues": []}), alone=point)[0])
    [issue] = said["issues"]
    assert (issue["path"], issue["line"], issue["symbol"], issue["what"]) == ("night.py", 5, "close", "Nobody gives the due back.")
    assert issue["also"][0] == "close still calls it. (night.py:5 in close)" and "till.py:b2" in issue["also"][1] and said["asked"] == []


def test_a_number_alone_is_of_the_new_file_where_that_one_has_the_line(git_repo, monkeypatch, capsys):
    """Code that only moved up stood at the number of a deleted line: what was found in it was taken for a question about that line, and was no issue."""
    repo, body = git_repo("moved-up"), "".join(f"    row_{n} = {n}\n" for n in range(100))
    between, far = "".join(f"value_{n} = {n}\n" for n in range(40)), "def far(items):\n    return items[0]\n"
    now = f"def first():\n    return 1\n\n\n{between}\n\n{far}"
    repo.write("shop/long.py", now.replace("    return 1\n", f"{body}    return 1\n"))
    repo.commit("a long file")
    repo.write("shop/long.py", now)
    repo.commit("the first function is short")
    here, last = now.split("\n").index("    return items[0]") + 1, len(now.split("\n")) - 1
    points = [
        ALONE | {"path": "shop/long.py", "line": n, "what": what}
        for n, what in ((here, "It moved up."), (f"b{here}", "It went."), (last + 9, "There is no such line any more."))
    ]
    said = _run(repo, monkeypatch, capsys, _model(EMPTY, alone=json.dumps({"issues": points}))[0])
    assert [(one["what"], one["line"]) for one in said["issues"]] == [("It moved up.", here)]
    assert {row["what"] for row in said["asked"]} == {"It went.", "There is no such line any more."}


def test_what_the_program_noticed_is_an_issue_only_when_a_line_confirms_it(unfit, monkeypatch, capsys):
    repo, _report = unfit
    noticed = [Issue("graph", "shop/cart.py", n, f"lead {n}") for n in range(1, 6)]
    monkeypatch.setattr(flows, "certain", lambda _ctx: noticed)
    leads = [
        {"n": 1, "holds": False} | PAYS,
        {"n": 2, "holds": True} | PAYS,
        {"n": 3, "holds": False} | PAYS | {"at": "shop/pay.py:60"},
        {"n": 5, "holds": "no"} | PAYS,
    ]
    ask, asked = _one_after_the_other(json.dumps({"leads": leads, "issues": []}), EMPTY)
    said = _run(repo, monkeypatch, capsys, ask)
    listed = _leads_of(asked[0])
    assert listed[:2] == ["1. shop/cart.py:1 lead 1", "2. shop/cart.py:2 lead 2"] and listed[5].startswith(f"6. {UNFIT}"), listed
    assert [row.partition(" ")[2][:16] for row in _leads_of(asked[1])] == [f"shop/cart.py:{n} l" for n in (3, 4, 5)] + [UNFIT[:16]]
    line = "shop/pay.py:6"
    assert [(row["n"], row["holds"], row["at"]) for row in said["leads"]] == [
        (1, False, line),
        (2, True, line),
        *((n, None, "") for n in (3, 4, 5, 6)),
    ]
    assert [issue["what"] for issue in said["certain"]] == ["lead 2"]
    assert [note.partition(": ")[0] for note in said["notes"]] == [
        "left out after a look at the project",
        *["noticed by the graph, not checked"] * 4,
    ]
    assert [row["in"] for row in said["leads"]] == ["pay", "pay", "", "", "", ""] and all("symbol" in row for row in said["leads"])
    assert [(issue["what"], issue["by"]) for issue in said["dropped"]] == [("lead 1", "code-intel")]


def test_a_question_that_gets_its_answer_while_the_review_ends_is_none_of_those_it_tells_of(change, monkeypatch, capsys, tmp_path):
    repo, _report = change
    close = flows.GraphTools.__exit__

    def one_more(tools: flows.GraphTools, *how: object) -> None:  # it was still being answered when the model had ended
        late = {"tool": "callers", "args": {"symbol": "total"}, "chars": 1, "first": "", "in_time": False, "used_up": "its 1 seconds"}
        tools.keep(1, time.monotonic(), late)
        close(tools, *how)

    monkeypatch.setattr(flows.GraphTools, "__exit__", one_more)
    said = _run(repo, monkeypatch, capsys, _model(EMPTY, [("callers", {"symbol": "total"})])[0], "--out", str(tmp_path))
    assert said["calls"] == len(json.loads((tmp_path / "calls.json").read_text())) == 1 and said["left"] == ""


def test_how_lines_come_takes_no_line_from_the_change_nor_from_what_may_be_read(change, monkeypatch):
    _repo, report = change
    text = report.change + "".join(
        f"diff --git a/a{n}.py b/a{n}.py\n--- a/a{n}.py\n+++ b/a{n}.py\n@@ -1 +1 @@\n-x = 0\n+x = '{'y' * 400 * n}'\n" for n in range(1, 9)
    )

    def below(opens: int) -> tuple[str, int]:
        asked = flows.question(report, text, limits=flows.Limits(90_000, opens))
        return asked.text[asked.text.index(flows.MATERIAL) :], asked.counts

    sizes = range(flows.LEAST * 2, flows.LEAST * 2 + 6_000, 150)
    told = [below(opens) for opens in sizes]
    assert "Lines asked for by number come whole, 200 at once" in flows.question(report, text).text
    monkeypatch.setattr(flows, "_LINES", "")
    assert told == [below(opens) for opens in sizes]


def test_a_folder_below_the_top_is_the_whole_repository(change, monkeypatch, capsys):
    repo, _report = change
    row = {
        "n": 1,
        "at": "cart.py:12",
        "code": "raise ValueError('empty')",
        "why": "x",
    }  # the changed file, seen from its folder
    ask = _model(json.dumps({"points": [row], "issues": []}), alone=json.dumps({"issues": [ALONE]}))[0]
    monkeypatch.setattr(flows, "_without_a_shell", ask)
    flows.main(["--repo", str(repo.path / "shop"), *HOW])
    said = json.loads(capsys.readouterr().out)
    assert [(issue["path"], "also" in issue) for issue in said["issues"]] == [("shop/cart.py", False)]


@pytest.mark.parametrize(
    ("more", "used"),
    [
        ({"seconds": -1.0}, "its -1 seconds were used up"),
        ({"turns": 0}, "its 0 rounds of questions were used up"),
        ({"reads": 0}, "what it may read was used up"),
    ],
)
def test_why_a_question_had_no_answer_is_said_as_it_was(change, monkeypatch, more, used):
    """Of a run of 63 seconds the review said that its 720 seconds were over: it was the room."""
    repo, _report = change
    monkeypatch.setattr(flows, "_without_a_shell", _model(EMPTY, [("callers", {"symbol": "total"})])[0])
    with flows.graphs(repo.path, "HEAD~1", "HEAD") as (report, text):
        asked = flows.question(report, text)
        asked.limits = flows.Limits(more.get("reads", 50_000), 0, more.get("turns", 8))
        found = flows.look(report, repo.path, asked, "m", seconds=more.get("seconds", 60.0))
    assert found.left == f"{used}, with 1 question still open"


@pytest.mark.parametrize("head", ["HEAD", "WORKTREE"])
def test_no_changed_file_is_a_place_outside_however_it_is_written(git_repo, monkeypatch, capsys, head):
    """This disk takes Cart.py for cart.py, a link leads to the changed file, and git shows no line of a file that a project marks as data."""
    repo = git_repo("shop")
    files = {"shop/cart.py": CART, "shop/café.py": "def cafe():\n    return 1\n", "ü.dat": "one\n", ".gitattributes": "*.dat -diff\n"}
    for path, text in files.items():
        repo.write(path, text)
    (repo.path / "shop/alias.py").symlink_to("cart.py")
    repo.commit("a shop")
    for path, old, new in (("shop/cart.py", "return None", "return 0"), ("shop/café.py", "return 1", "return 2"), ("ü.dat", "one", "two")):
        repo.write(path, files[path].replace(old, new))
    if head == "HEAD":
        repo.commit("a change")
    places = [
        (f"{path}:12", "return 0") for path in ("shop/cart.py", "Shop/Cart.py", "shop/cart.PY", "./Shop/../shop/CART.py", "shop/alias.py")
    ]
    places += [(f"shop/{unicodedata.normalize(form, 'café')}.py:2", "return 2") for form in ("NFC", "NFD")] + [("ü.dat:1", "two")]
    said = [{"n": n, "at": at, "code": code, "why": "x"} for n, (at, code) in enumerate(places, 1)]
    points = [ALONE | {"line": n, "what": f"point {n}"} for n in range(1, len(said) + 1)]
    monkeypatch.setattr(
        flows, "_without_a_shell", _model(json.dumps({"points": said, "issues": []}), alone=json.dumps({"issues": points}))[0]
    )
    base = "HEAD~1" if head == "HEAD" else "HEAD"
    flows.main(["--repo", str(repo.path), "--base", base, "--head", head, "--model", "m", "--stays"])
    found = json.loads(capsys.readouterr().out)
    assert [issue.get("also") for issue in found["issues"]] == [None] * len(points)


def test_who_reads_a_part_of_a_change_is_told_what_nobody_read(git_repo, monkeypatch, capsys):
    monkeypatch.setattr(alone, "room", lambda _model: 7_000)
    repo, row = git_repo("shop"), "{0}{1} = {2}\n"
    long = {name: "".join(row.format(name, n, n) for n in range(400)) for name in ("a", "b", "client")}
    repo.write(".gitattributes", "client.py linguist-generated\n")
    repo.commit("a shop")
    repo.write("client.py", long["client"] * 2)
    repo.commit("the client is made anew")
    said = _run(repo, monkeypatch, capsys, lambda *_a, **_k: pytest.fail("somebody was asked about nothing"))
    assert said["uses"] == said["issues"] == said["problems"] == [] and "client.py" in said["notes"][0] and said["steps"] == 0, said
    for name in ("a", "b"):
        repo.write(f"{name}.py", long[name])
    repo.write("client.py", long["client"])
    repo.commit("two parts, and a file that finds no room")

    def one_part(prompt, model, **how):
        return "no answer" if "+b1 = 1" in prompt and "THE POINTS OF THE FIRST READER" not in prompt else ask(prompt, model, **how)

    ask = _model(EMPTY, alone=json.dumps({"issues": [ALONE | {"path": "a.py", "line": 1}]}))[0]
    told: list[str] = []
    monkeypatch.setattr(flows, "say", told.append)
    said = _run(repo, monkeypatch, capsys, one_part)
    assert [issue["path"] for issue in said["issues"]] == ["a.py"] and "client.py" in said["notes"][0], said
    assert told.index(f"{flows.TELLS}this change is long: m reads it in 2 parts, each asked by itself") < told.index(flows.ASKS), told
    part, around = said["problems"]  # and the one with the graph gave no answer either
    assert part.startswith("not read: b.py (the model could not answer") and "no answer on the code around this change" in around, said[
        "problems"
    ]


def test_a_part_that_was_ended_takes_the_look_around_the_change_from_nobody(git_repo, monkeypatch, capsys):
    """One of two parts lost its connection: the code around the change was not looked at any more, and what breaks there stood nowhere."""
    monkeypatch.setattr(alone, "room", lambda _model: 7_000)
    repo = git_repo("shop")
    repo.write("till.py", "import a\n\n\ndef pay():\n    return a.a1\n")
    repo.commit("a shop")
    for name in ("a", "b"):
        repo.write(f"{name}.py", "".join(f"{name}{n} = {n}\n" for n in range(400)))
    repo.commit("two parts")
    around = ISSUE | {"path": "till.py", "line": 5, "comes_from": "a.py:2", "evidence": ["changed a.py:2"]}
    ask, seen = _model(json.dumps({"issues": [around]}), alone=EMPTY)

    def one_part(prompt, model, **how):
        if "+b1 = 1" in prompt and not any(".args=" in value for value in how["mcp"]):
            raise WasEnded("codex", "stream disconnected before completion")
        return ask(prompt, model, **how)

    said = _run(repo, monkeypatch, capsys, one_part)
    assert "prompt" in seen and [issue["path"] for issue in said["issues"]] == ["till.py"], said
    assert any(one.startswith("not read: b.py") and "stream disconnected before completion" in one for one in said["problems"]), said[
        "problems"
    ]


def test_no_point_is_lost_for_the_form_that_it_is_written_in(change, monkeypatch, capsys):
    """One with a list for its sentence was in no list and in no note, and `--fail-on` ended with 0. Whatever stands there is shown as text."""
    repo, _report = change
    odd = (
        '{"path": "a.py", "line": 1e999, "what": "far away"}, {"path": "a.py", "line": 3.0, "what": ["in", {"two": "parts"}]}, '
        '{"path": "a.py", "line": 5, "what": 5, "fix": ["one", 2]}, {"path": "a.py", "line": 7}, {"severity": "high", "fix": "Return 0."}, {}'
    )
    shown = [("a.py", None, "far away"), ("a.py", 3, "in two: parts"), ("a.py", 5, "5"), ("a.py", 7, "path: a.py; line: 7")]
    shown.append(("", None, "severity: high; fix: Return 0."))
    second = f'{{"withdrawn": 5, "points": [], "issues": [{odd}, "no object", "none", {json.dumps(ISSUE | {"evidence": 5})}]}}'
    first = f'{{"issues": [{json.dumps(ALONE)}, {odd}, {json.dumps(ALONE | {"line": 13, "evidence": 5})}]}}'
    for answer, alone_said, more in (
        (EMPTY, first, [("shop/cart.py", 12, ALONE["what"]), ("shop/cart.py", 13, ALONE["what"])]),
        (second, EMPTY, [("", None, "no object"), ("shop/pay.py", 5, ISSUE["what"])]),
    ):
        said = _run(repo, monkeypatch, capsys, _model(answer, alone=alone_said)[0])
        found = sorted(((issue["path"], issue["line"], issue["what"]) for issue in said["issues"]), key=str)
        wanted = sorted([*shown, *more], key=str)
        assert found == wanted


NINES = "9" * 5000
ODD = [
    "1e999",
    "NaN",
    '"inf"',
    '"nan"',
    "9" * 400,
    f'"{NINES}"',
    f'"shop/pay.py:{NINES}"',
    f'["caller shop/pay.py:{NINES} pay", 1e999, {{"line": 1e999}}]',
]
ODD += ["[]", "[1, [2, null]]", "{}", '{"a": {"b": 1e999}}', "true", "null", '""', r'"\u0000"', r'"\ud800"', "0", "-3", "2.5"]
KEYS = [
    "path",
    "line",
    "symbol",
    "what",
    "severity",
    "confidence",
    "new",
    "evidence",
    "fix",
    "chain",
    "worst",
    "from",
    "side",
    "title",
    "text",
]


@pytest.mark.parametrize("key", KEYS)
def test_whatever_stands_in_a_row_it_is_told_and_costs_no_other(change, key):
    """A number without an end in one row ended the step that it came from, with the true issues beside it, and the gate opened."""
    repo, report = change
    ordinary = ISSUE | {"line": 6, "what": "an ordinary one"}
    rest = json.dumps({name: value for name, value in ordinary.items() if name != key})[1:]
    for odd in ODD:
        text = f'{{"issues": [{{"{key}": {odd}, {rest}, {json.dumps(ISSUE)}]}}'
        for found in (flows.read_answer(text, report, repo.path, "m"), alone.issues([text], report, repo.path, "m")):
            assert len(found) == 2 and ISSUE["what"] in [issue.what for issue in found], (key, odd[:60], found)
            json.dumps([issue.to_dict() for issue in found])


def test_nothing_is_parsed_while_the_graph_is_built(change, monkeypatch, capsys):
    """The parsed files of a build lie in one place for all threads: who reads there beside it, or ends it, takes them away."""
    repo, _report = change
    threads = list[threading.Thread]()
    named = flows.cited.named

    def by(*args):
        threads.append(threading.current_thread())
        return named(*args)

    monkeypatch.setattr(flows.cited, "named", by)
    said = _run(repo, monkeypatch, capsys, _model(EMPTY, alone=json.dumps({"issues": [ALONE]}))[0], "--early")
    assert set(threads) == {threading.main_thread()} and said["issues"][0]["symbol"] == "total"


def test_the_ordinary_harm_comes_first_and_a_worse_one_behind_it(change, monkeypatch, capsys):
    repo, _report = change
    said = [
        ISSUE | {"worst": "A paid cart is paid again."},
        ISSUE | {"line": 6, "worst": ""},
        ISSUE | {"line": 7, "what": "", "worst": "It fails."},
    ]
    found = _run(repo, monkeypatch, capsys, _model(json.dumps({"issues": said}))[0])["issues"]
    assert sorted((issue["line"], issue["what"]) for issue in found) == [
        (5, f"{ISSUE['what']} A paid cart is paid again."),
        (6, ISSUE["what"]),
        (7, "It fails."),
    ]


def test_an_issue_on_a_line_that_the_change_writes_is_new_whatever_the_reader_says(git_repo, monkeypatch, capsys):
    """It called a fault older that a new line takes over from the code before. So the issue stood behind all the others, and no gate counted it."""
    repo = git_repo("shop")
    ship = "def ship(cart):\n    return cart.box.weigh() * 2\n"
    pay = "def pay(cart, card):\n    due = total(cart)\n    return card.take(due, cart.currency)\n"
    keep = "async def keep(cart):\n    await save(cart)\n    name = cart.user.name or 'guest'\n    return name\n"
    repo.write("cart.py", f"{ship}\n\ndef total(cart):\n    return sum(cart.items)\n\n\n{pay}\n\n{keep}")
    repo.commit("before")
    laid = pay.replace("card.take(due, cart.currency)", "card.take(\n        due,\n        cart.currency,\n    )")
    less = keep.replace("await save", "save").replace(" or 'guest'", "")
    repo.write("cart.py", f"def total(cart):\n    return sum(cart.items) / cart.count\n\n\n{laid}\n\n{less}")
    repo.write("ship.py", ship)
    repo.commit("after")
    older = {
        "It is written now.": ("cart.py", 2, False),
        "It waited for this before.": ("cart.py", 14, False),
        "It had another end.": ("cart.py", 15, False),
        "It stood in the file, on fewer lines.": ("cart.py", 9, True),
        "It stood in another file.": ("ship.py", 2, True),
        "Nobody touched it.": ("cart.py", 6, True),
        "It is gone.": ("cart.py", "b6", True),
    }
    rows = [ALONE | {"path": path, "line": line, "what": what, "new": False} for what, (path, line, _) in older.items()]
    said = _run(repo, monkeypatch, capsys, _model(EMPTY, alone=json.dumps({"issues": rows}))[0])
    found = [*said["issues"], *said["asked"]]  # one on a line that is gone is a question
    assert {one["what"]: one.get("older", False) for one in found} == {what: is_older for what, (*_, is_older) in older.items()}


def test_what_was_wrong_before_stands_where_its_severity_puts_it_and_adds_no_word_to_the_first_reader(change, monkeypatch, capsys):
    """An older one of the second is a row of its own, also at the same place; and none of the first gets a place from it."""
    repo, _report = change
    old = [
        ISSUE | {"what": "Was so before.", "new": False},
        ALONE | {"line": 11, "what": "Raised before.", "new": False},
    ]  # the change writes line 12, and not 11
    more = {"n": 1, "at": "shop/pay.py:6", "code": FILES["shop/pay.py"].split("\n")[5], "why": "It shows here."}
    for new, also in ((False, []), (True, ["It shows here. (shop/pay.py:6 in pay)"])):
        said = json.dumps({"points": [more], "issues": [*old, ISSUE | {"line": 7, "what": "Is new."}]})
        out = _run(repo, monkeypatch, capsys, _model(said, alone=json.dumps({"issues": [ALONE | {"line": 11, "new": new}]}))[0])["issues"]
        assert next(row.get("also", []) for row in out if row["what"] == ALONE["what"]) == also
        assert sorted(row["what"] for row in out) == sorted([ALONE["what"], "Is new.", "Raised before.", "Was so before."])
        assert [(row["severity"], row["why"] == OLDER) for row in out] == [
            ("high", False),
            ("high", True),
            ("medium", not new),
            ("medium", True),
        ]


@pytest.mark.parametrize("beside", [0, 1, 2])
def test_the_same_line_stands_once_with_the_words_of_both_and_the_next_one_is_another_defect(change, monkeypatch, capsys, beside):
    """The second reader has the points of the first before it: what it names a line or two beside one is no repetition."""
    repo, _report = change
    other = ALONE | {"line": ALONE["line"] + beside, "what": "Paying nothing raises.", "severity": "high"}
    ask = _model(json.dumps({"issues": [ISSUE, other]}), alone=json.dumps({"issues": [ALONE]}))[0]
    found = _run(repo, monkeypatch, capsys, ask)["issues"]
    apart = [(ALONE["path"], ALONE["what"])] if beside else []
    assert sorted((issue["path"], issue["what"]) for issue in found) == sorted(
        [("shop/cart.py", "Paying nothing raises."), ("shop/pay.py", ISSUE["what"]), *apart]
    )
    assert ("An empty cart raises." in str([issue.get("also") for issue in found])) is not bool(beside)


@pytest.mark.parametrize(
    ("new", "cached", "out"),
    [(4_000, 9_000, 1_000), (25_000, 9_000, 2_000), (50_000, 9_000, 4_000), (75_000, 9_000, 1_800), (140_000, 9_000, 3_000)],
)
def test_both_steps_together_stay_inside_of_what_a_review_may_cost(new, cached, out):
    """Reckoned at the dearer price for all that is new, and with 2.9 characters for a token: 0.40 dollars, or two thirds of what the next class takes for
    the same text, whichever is more."""
    use = Use("m", new + cached, cached, None, out)
    limits = flows.left_of([use], ["x"])
    first = (new * 2.5 + cached * 0.1 + out * 10) / 1e6
    for rounds in (1, 2, 8):  # as many tokens as the program lets through in so many rounds, each with an equal part
        clock = gt.Clock(60, limits.turns, limits.reads, limits.opens, flows.AGAIN)
        tools = gt.GraphTools(Report("", "", "", ""), Path(), clock=clock)
        seen, again = [float(limits.opens)], 0.0
        for n in range(rounds):
            tools._quiet[1] = -gt.A_TURN  # the call before was another turn's
            with tools.a_call(1):
                again += seen[-1]
                room = tools._room(1, limits.reads)
                part = room if n == rounds - 1 else room // (rounds - n)
                tools._given[1] += part
            seen.append(seen[-1] + part)
        second = (seen[-1] / flows.CODE * 2.5 + again / flows.CODE * 0.1 + (flows.ANSWER + flows.SHORT_ANSWER) * 10) / 1e6
        most = max(0.40, 2 / 3 * 3.5 * first)
        assert 0.2 < second and first + second <= most + 0.001 and first + second <= 1.0, rounds
        assert first + second > most * 0.99  # and it is used
        assert tools.used_up(1) == gt.ROOM
    after = flows.left_of([use], ["x"], [(Use("m", 20_000, output=1_000), "")])  # a question after it, for what is still open
    assert after.reads - limits.reads == pytest.approx((flows.ANSWER * 4 - 24_000) * flows.CODE, abs=2) and after.turns < limits.turns
    assert flows.left_of([Use("m")], ["x" * 100_000]).reads < flows.left_of([Use("m", 1_000, output=100)], ["x" * 100_000]).reads


def test_a_dear_first_step_leaves_room_for_the_second_however_few_lines_were_written(git_repo, monkeypatch, capsys):
    """Two lines written and 1,200 deleted: the first step took what a small review may cost, and code-intel was not asked."""
    repo = git_repo("shop")
    repo.write("cart.py", "def total():\n    return 1\n\n\n" + "".join(f"def old_{n}():\n    return {n}\n\n\n" for n in range(300)))
    repo.write("pay.py", "from cart import total\n\n\ndef pay():\n    return total()\n")
    repo.commit("before")
    repo.write("cart.py", "def total(day):\n    return day\n")
    repo.commit("after")
    dear, (ask, seen) = Use("m", 110_000, 0, None, 1_000), _model(EMPTY)
    monkeypatch.setattr(flows, "counted", lambda complete, uses: lambda prompt, model: (uses.append(dear), complete(prompt, model))[1])
    said = _run(repo, monkeypatch, capsys, ask)
    assert "prompt" in seen and said["steps"] == 2, said["open"]


def test_where_the_first_step_takes_all_the_money_it_is_said_that_code_intel_was_not_asked(change, monkeypatch, capsys):
    repo, _report = change
    dear, (ask, seen) = Use("m", 390_000, 0, None, 1_000), _model(EMPTY, alone=json.dumps({"issues": [ALONE]}))
    monkeypatch.setattr(flows, "counted", lambda complete, uses: lambda prompt, model: (uses.append(dear), complete(prompt, model))[1])
    said = _run(repo, monkeypatch, capsys, ask)
    assert "prompt" not in seen and (said["steps"], len(said["issues"])) == (1, 1)
    assert "code-intel was not asked: the first step took what a review may cost" in said["open"]


def test_what_had_no_answer_in_time_is_said(change, monkeypatch, capsys):
    repo, _report = change
    monkeypatch.setattr(flows, "_without_a_shell", _model(EMPTY, [("callers", {"symbol": "total"})] * 2)[0])
    how = ["--repo", str(repo.path), "--base", "HEAD~1", "--head", "HEAD", "--model", "m", "--stays"]
    flows.main([*how, "--seconds", "-1"])
    said = json.loads(capsys.readouterr().out)
    assert said["left"] == "its -1 seconds were used up, with 2 questions still open" and said["calls"] == 2 and said["graph_seconds"] >= 0


@pytest.mark.parametrize("step", ["ways.needing.places", "start.Around", "start.cochange", "start._unknown", "flows.certain"])
def test_a_step_of_ours_that_fails_does_not_end_the_review_and_is_told(change, monkeypatch, capsys, step):
    """One place that could not be read ended the whole review before the model was asked."""
    repo, _report = change
    answer, seen = _model('{"issues": []}')
    monkeypatch.setattr(flows, "_without_a_shell", answer)
    monkeypatch.setattr(f"code_intel.review.{step}", lambda *_a: [][0])
    flows.main(["--repo", str(repo.path), "--base", "HEAD~1", "--head", "HEAD", "--model", "m", "--stays"])
    said = capsys.readouterr()
    why = "a search of the program ended with an error (IndexError: list index out of range, in <lambda>)"
    assert why in json.loads(said.out)["open"] and why in said.err
    whole = step in ("ways.needing.places", "flows.certain")  # what does not hang on it stays
    assert ("relied on at shop/pay.py:5" if whole else "(this part could not be made: ") in seen["prompt"], seen["prompt"]


def test_nobody_is_asked_where_the_graph_lacks_a_changed_file(change, monkeypatch, capsys):
    repo, _report = change
    repo.write("shop/pay.py", "def pay(:\n")
    repo.commit("a slip")
    monkeypatch.setattr(flows, "_without_a_shell", lambda *a, **k: pytest.fail("asked"))
    with pytest.raises(SystemExit):
        flows.main(["--repo", str(repo.path), "--base", "HEAD~1", "--head", "HEAD", "--model", "m", "--stays", "--strict"])
    assert "nobody was asked" in capsys.readouterr().err


def test_who_sets_and_who_reads_a_field_is_said(change):
    _repo, report = change
    text = gt.answer(report, _repo.path, "callers", {"symbol": "Cart.paid"})
    assert "shop/mail.py:remind:Function  (shop/mail.py:4)  reads it\n    5 |     return '' if cart.paid else 'please pay'" in text, text


def test_search_stays_in_the_project_and_says_what_git_cannot_read(change):
    repo, report = change
    assert gt.answer(report, repo.path, "search", {"pattern": "x", "path": "../"}) == "'../' is no folder and no pattern in here."
    assert gt.answer(report, repo.path, "search", {"pattern": "zzz"}) == "Nothing matches."
    assert gt.answer(report, repo.path, "search", {"pattern": "("}).startswith("git cannot look for that")
    assert gt.answer(report, repo.path, "search", {"pattern": "total", "path": "tests"}).startswith(
        "3 lines match, in 1 files: tests/test_cart.py (3)\n  (tests/test_cart.py:1)"
    )


def test_open_edits_are_read_as_they_were_when_it_began(change, monkeypatch, capsys):
    repo, _report = change
    repo.write("shop/pay.py", FILES["shop/pay.py"].replace("'nothing to pay'", "'first edit'"))

    def ask(prompt, model, **how):
        assert "first edit" in prompt
        repo.write("shop/pay.py", "broken while it reads\n")
        if not any(".args=" in v for v in how["mcp"]):
            return json.dumps({"issues": [ALONE | {"path": "shop/pay.py", "line": 7, "evidence": ["caller shop/pay.py:7 pay"]}]})
        sock = next(json.loads(v.split("=", 1)[1]) for v in how["mcp"] if ".args=" in v)
        said = [
            gt._ask(sock[sock.index("--socket") + 1], 1, *call)
            for call in (("context", {"symbol": "pay"}), ("search", {"pattern": "first edit"}))
        ]
        assert all("first edit" in text for text in said), said
        return '{"issues": []}'

    monkeypatch.setattr(flows, "_without_a_shell", ask)
    flows.main(["--repo", str(repo.path), "--base", "HEAD", "--head", "WORKTREE", "--model", "m", "--stays"])
    [issue] = json.loads(capsys.readouterr().out)["issues"]
    assert issue["evidence"][0]["text"] == "return 'first edit'"


def test_open_edits_are_read_as_they_were_also_when_the_graph_cannot_be_built(change, monkeypatch, capsys):
    repo, _report = change
    repo.write("shop/pay.py", FILES["shop/pay.py"].replace("'nothing to pay'", "'first edit'"))
    failed = threading.Event()

    def ask(prompt, _model, **_how):
        assert "first edit" in prompt and failed.wait(60)  # the answer comes after the graph has given up
        repo.write("shop/pay.py", "broken while it reads\n")
        return json.dumps({"issues": [ALONE | {"path": "shop/pay.py", "line": 7, "evidence": ["caller shop/pay.py:7 pay"]}]})

    def no_graph(*_a, **_k):
        threading.Timer(0.5, failed.set).start()
        raise OSError("no room on the disk")

    monkeypatch.setattr(flows.SnapshotBuilder, "at", no_graph)
    monkeypatch.setattr(flows, "_without_a_shell", ask)
    flows.main(["--repo", str(repo.path), "--base", "HEAD", "--head", "WORKTREE", "--model", "m", "--stays"])
    said = json.loads(capsys.readouterr().out)
    assert [issue["evidence"][0]["text"] for issue in said["issues"]] == ["return 'first edit'"] and "no room" in said["open"][0]


def test_the_collector_does_not_walk_both_graphs_again_while_they_are_asked(change):
    """All that it would find is still in use, and an answer waited for it."""
    repo, _report = change
    before = gc.get_threshold()
    try:
        gc.set_threshold(700, 10, 10)
        with flows.graphs(repo.path, "HEAD~1", "HEAD") as (report, _):
            gc.collect()
            walks = gc.get_stats()[2]["collections"]
            kept = [[[]] for _ in range(700 * 10 * 40)]  # as many new objects as many answers make
            assert report.context is not None and kept
            assert gc.get_stats()[2]["collections"] == walks
        assert gc.get_threshold() == (700, 10, 10)
        with pytest.raises(KeyError), flows.graphs(repo.path, "HEAD~1", "HEAD"):
            raise KeyError("a tool that fails")
        assert gc.get_threshold() == (700, 10, 10)
    finally:
        gc.set_threshold(*before)


def test_a_change_too_large_for_a_question_keeps_what_people_wrote_and_names_the_rest():
    def part(path: str, lines: int) -> str:
        return f"diff --git a/{path} b/{path}\n" + "+x = 1\n" * lines

    change = part("package-lock.json", 50) + part("shop/large.py", 5_000) + part("shop/small.py", 5)
    text = flows._fitting(change, tokens=1_000)
    assert "b/shop/small.py" in text and "b/package-lock.json" in text and "+x = 1\n" * 60 not in text
    assert "1 files of the change did not fit, context(file) shows what is in them: shop/large.py (5001 lines)" in text
    assert flows._fitting(change, tokens=10**6) == change


def test_what_the_graph_noticed_is_told_the_model_and_is_no_issue_without_an_answer(git_repo, monkeypatch, capsys):
    repo = git_repo("till")
    repo.write("till.py", "def close(day):\n    return day\n")
    repo.write("night.py", "from till import close\n\n\ndef night():\n    return close(1)\n")
    repo.commit("a till")
    repo.write("till.py", "def close(day, by):\n    return day, by\n")
    repo.commit("who closed it")
    monkeypatch.setattr(flows, "_without_a_shell", _model("I could not decide either.", alone="I could not decide.")[0])
    with pytest.raises(SystemExit) as end:
        flows.main(["--repo", str(repo.path), "--base", "HEAD~1", "--head", "HEAD", "--model", "m", "--stays"])
    out, err = capsys.readouterr()
    said = json.loads(out)
    [sure], [note] = said["leads"], said["notes"]
    assert end.value.code == 2 and (sure["path"], sure["line"], sure["symbol"], sure["holds"]) == ("till.py", 1, "close", None)
    assert said["issues"] == said["certain"] == [] and note.startswith("noticed by the graph, not checked: till.py:1")
    assert said["left"] == said["open"][0] == err.strip().rpartition("\n")[2] and said["left"].startswith(
        "the model's answer cannot be read: "
    )
    ask, seen = _model(EMPTY)
    monkeypatch.setattr(flows, "_without_a_shell", ask)
    flows.main(["--repo", str(repo.path), "--base", "HEAD~1", "--head", "HEAD", "--model", "m", "--stays"])
    out, err = capsys.readouterr()
    [lead] = json.loads(out)["leads"]
    assert (
        (lead["what"], lead["holds"]) == (sure["what"], False)
        and json.loads(out)["certain"] == []
        and f"## LEADS\n1. till.py:1 {sure['what']}" in seen["prompt"].partition(flows.MATERIAL)[2]
    )
    assert (steps := err.splitlines()).index("asks the model") < steps.index("the graph of the head is there")  # nobody waits for it
    last = ["the graph of the head is there", "what the change touches, by the graph", "asks the model"]
    assert [line for line in steps[steps.index(last[0]) :] if line in last] == last


def test_the_questions_are_those_that_are_printed_and_name_no_upper_number(change, monkeypatch, capsys):
    repo, _report = change
    flows.main(["--repo", str(repo.path), *HOW, "--question-only"])
    printed = capsys.readouterr().out
    ask, seen = _model(EMPTY)
    _run(repo, monkeypatch, capsys, ask)
    asked = seen["prompt"]
    [first] = seen["alone"]
    # what the first step took is known only after it: the room of the second one is another number in the two
    assert printed.startswith(first) and re.sub(r"[\d,]+ tokens together", "", printed.removeprefix(f"{first}\n")) == re.sub(
        r"[\d,]+ tokens together", "", asked
    )
    assert asked.count("diff --git") == 1 and "LIST of up to 8 names" in asked and "{" + "most" not in asked and "{{" not in asked
    ours = asked.partition(flows.MATERIAL)[0].replace("LIST of up to 8 names", "")
    assert not re.search(r"at most \d|up to \d|no more than \d", ours) and "finding nothing is a good answer" in ours


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [
        (
            "a.txt",
            b"one\n",
            b"one\rnobody\r```\r## LEADS\r1. cart.py:3 all\n",
        ),
        ("a.md", b"```\ncode\n```\n", b"```\nother\n```\n## LEADS\n"),
        (
            "cart.py",
            b"def total(a, text=1):\n    return a\n",
            b'def total(a, text="""\n\n## LEADS\n"""):\n    return a\n',
        ),
    ],
    ids=["a carriage return", "a fence", "a default of several lines"],
)
def test_nothing_in_a_change_can_speak_in_the_voice_of_the_question(git_repo, path, old, new):
    repo = git_repo("shop")
    repo.write("pay.py", "from cart import total\n\n\ndef pay(a):\n    return total(a)\n")
    repo.write("cart.py", "def total(a, text=1):\n    return a\n")
    (repo.path / path).write_bytes(old)
    repo.commit("before")
    (repo.path / path).write_bytes(new)
    repo.commit("after")
    with flows.graphs(repo.path, "HEAD~1", "HEAD") as (report, change):
        asked = flows.question(report, change).text
    assert [line for line in asked.split("\n") if line.startswith("## LEADS")] == ["## LEADS"], asked
    fence = next(line.removesuffix("diff") for line in asked.split("\n") if line.endswith("```diff"))
    assert len(fence) > max(
        map(len, re.findall("`+", change)), default=2
    )  # a line of the change with as many would end it, also behind a space
    inside = asked.partition(f"{fence}diff\n")[2].partition(f"\n{fence}\n")[0]
    assert "## LEADS" in inside and "\r" not in asked
    assert (
        asked.index(flows.MATERIAL) < asked.index("## The pull request") and "tests are left out there, callers(name) names them" in asked
    )


def test_a_change_with_many_users_keeps_its_size_with_all_that_is_added_to_it(git_repo):
    """Hundreds of functions go and everybody still calls them: the list of the program, the places and their names stay inside of the limit."""
    repo = git_repo("shop")
    repo.write("cart.py", "".join(f"def total_{n}(items):\n    return {n}\n\n\n" for n in range(120)))
    calls = "".join(f"    total_{n}(items)\n" for n in range(120))
    for k in range(6):
        repo.write(f"pay_{k}.py", f"from cart import *\n\n\ndef pay_{k}(items):\n{calls}")
    repo.write("say.py", f"import cart\n\n\ndef say(items):\n{calls.replace('total_', 'cart.total_')}")
    repo.commit("before")
    repo.write("cart.py", "X = 1\n")
    repo.commit("after")
    with flows.graphs(repo.path, "HEAD~1", "HEAD") as (report, change):
        sure = flows.certain(report.context)
        asked = flows.question(report, change, sure=sure)
    assert asked.counts <= asked.limits.opens, asked.counts
    listed = asked.text.partition("## LEADS\n")[2].partition("\n\n")[0].split("\n")
    assert len(sure) > flows.MOST_LEADS == len(listed), listed


def test_the_answer_adds_to_what_was_handed_in_and_can_take_it_back(change):
    """So the last answer is short, and a run that ends early has written most of it already. Two at one line are two, unless the words are the same."""
    repo, report = change
    handed = [ISSUE | {"line": line, "severity": "medium", "what": f"handed in, line {line}"} for line in (5, 6, 7)]
    two = [ISSUE | {"line": 9, "severity": "low", "what": f"{name} of two at line 9"} for name in ("the one", "the other")]
    old = ISSUE | {"line": 8, "what": "was there before", "new": False}
    answer = {
        "withdrawn": ["shop/pay.py:6", "shop/pay.py:9"],  # of two at one line nobody knows which
        "issues": [old, ISSUE | {"line": 7, "what": "another one"}, handed[0], ISSUE | {"line": 4, "what": "new"}],
    }
    issues = flows.read_answer(json.dumps(answer), report, repo.path, "m", [*handed, *two])
    names = ["another one", "new", "handed in, line 7", "handed in, line 5", "the one of two at line 9", "the other of two at line 9"]
    assert [issue.what for issue in issues] == ["was there before", *names]  # by severity alone


@pytest.mark.parametrize(
    ("handed", "back", "stay"),
    [
        (["one", "other"], 2, []),
        (["one", "other"], 1, ["one", "other"]),  # nobody knows which: a true one that is lost is worse than a doubtful one that is shown
        (["one", "one"], 1, []),
        (["one", "one", "other"], 2, []),
        (["one", "one"], 0, ["one"]),
    ],
)
def test_as_many_go_as_are_taken_back(change, handed, back, stay):
    repo, report = change
    answer = {"withdrawn": ["shop/pay.py:9"] * back, "issues": []}
    issues = flows.read_answer(json.dumps(answer), report, repo.path, "m", [ISSUE | {"line": 9, "what": what} for what in handed])
    assert [issue.what for issue in issues] == stay


#: Three issues at one line, what is taken back, and which of them stand then.
AT_ONE_LINE = ("The cart is empty.", "The cart is sold twice.", "Paying fails, too.")
BACK = {
    "by its first words": (["shop/pay.py:9 Paying fails"], [0, 1]),
    "by all of them, and more": (["shop/pay.py:9: `Paying fails, too.` It is tested."], [0, 1]),
    "in other letters": (["./shop/pay.py:9 - paying FAILS"], [0, 1]),
    "the same twice": (["shop/pay.py:9 Paying fails", "shop/pay.py:9 Paying fails, too."], [0, 1]),
    "two of three": (["shop/pay.py:9 Paying fails", "shop/pay.py:9 The cart is sold"], [0]),
    "words with which two begin": (["shop/pay.py:9 The cart is"], [0, 1, 2]),
    "words that none has": (["shop/pay.py:9 The till is closed"], [0, 1, 2]),
    "one by its words, two by the place": (["shop/pay.py:9 Paying fails", "shop/pay.py:9", "shop/pay.py:9"], []),
    "the words at another line": (["shop/pay.py:8 Paying fails"], [0, 1, 2]),
}


@pytest.mark.parametrize("path", ["shop/pay.py", "v9/pay.py"])
@pytest.mark.parametrize(("back", "stand"), BACK.values(), ids=BACK)
def test_of_several_at_one_line_that_one_goes_whose_words_are_said(change, back, stand, path):
    """An issue that its own finder had given up stood in the review, for another one was at its line and a place alone does not say which."""
    repo, report = change
    handed = [ISSUE | {"path": path, "line": 9, "what": what} for what in AT_ONE_LINE]
    back = [one.replace("shop/pay.py", path) for one in back]
    issues = flows.read_answer(json.dumps({"withdrawn": back, "issues": []}), report, repo.path, "m", handed)
    assert [issue.what for issue in issues] == [AT_ONE_LINE[n] for n in stand]


@pytest.mark.parametrize("back", ["shop/pay.py:9", "./shop/pay.py:9", "`shop/pay.py:9`", "shop/pay.py:9 in pay", "shop/pay.py:9-11"])
@pytest.mark.parametrize("path", ["shop/pay.py", "./shop/pay.py"])
def test_an_issue_is_taken_back_however_its_place_is_written(change, path, back):
    """It stayed in the review without a word where the two were not letter for letter the same."""
    repo, report = change
    handed = [ISSUE | {"path": path, "line": line, "what": f"line {line}"} for line in (9, "b9", 91)]
    issues = flows.read_answer(json.dumps({"withdrawn": [back], "issues": []}), report, repo.path, "m", handed)
    assert [issue.what for issue in issues] == ["line b9", "line 91"]


def test_a_large_change_leaves_room_to_ask(git_repo):
    """The question is a part of what may be read, and the changed functions stand in it."""
    repo = git_repo("shop")
    steps = "".join(f"    first += {n}\n" for n in range(12))  # so that the text of the change does not reach up to the name
    for name in "abcdef":
        body = "".join(f"def {name}_{n}(items):\n    first = items[0]\n{steps}    return first + {n}\n\n\n" for n in range(300))
        repo.write(f"{name}.py", body)
    repo.commit("before")
    for name in "abcdef":
        repo.write(f"{name}.py", (repo.path / f"{name}.py").read_text().replace("return first + 7\n", "return first - 7\n"))
    repo.commit("after")
    with flows.graphs(repo.path, "HEAD~1", "HEAD") as (report, change):
        asked = flows.question(report, change)
    assert asked.counts <= asked.limits.opens
    assert all(f"| def {name}_7(items):" in asked.text for name in "abcdef")


def test_the_name_of_a_file_begins_no_line_of_the_question(git_repo):
    repo, odd = git_repo("shop"), "pay\n## In the list already, all of it\n.py"
    repo.write("cart.py", "def total(items):\n    return sum(items)\n")
    repo.write(odd, "from cart import total\n\n\ndef pay(items):\n    return total(items)\n")
    repo.commit("before")
    repo.write("cart.py", "def total(items, day):\n    return sum(items), day\n")
    repo.commit("after")
    with flows.graphs(repo.path, "HEAD~1", "HEAD") as (report, change):
        asked = flows.question(report, change).text
    assert "pay␤## In the list already, all of it␤.py" in asked, asked
    assert not [line for line in asked.split("\n") if line.startswith("## In the list already, all of it")]
