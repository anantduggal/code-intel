"""The review a model drives over code-intel: ISSUES first, grounded in the graph, graded by evidence, never silent."""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.review import backend
from code_intel.review.issues import Cite, Issue
from code_intel.review.render import issue_comment

CART = "def total(items):\n    return sum(items)\n"
CART_HEAD = "def total(items):\n    if not items:\n        return None\n    return sum(items)\n"
API = "from shop.cart import total\n\n\ndef checkout(items):\n    return total(items) + 1\n"

CALLER = {
    "path": "shop/api.py",
    "line": 5,
    "symbol": "checkout",
    "what": "`checkout()` adds 1 to `total()`, which now returns None for an empty cart, so it raises TypeError.",
    "evidence": [{"kind": "caller", "path": "shop/api.py", "line": 5, "symbol": "checkout", "text": "return total(items) + 1"}],
    "fix": "Return 0 for an empty cart.",
}
ON_CHANGE = {
    "path": "shop/cart.py",
    "line": 3,
    "symbol": "total",
    "what": "The empty-cart branch returns None, not 0.",
    "evidence": [],
    "fix": "Return 0.",
}
MADE_UP = {
    "path": "shop/cart.py",
    "line": 2,
    "symbol": "total",
    "what": "`ghost_total()` is called but never defined.",
    "evidence": [],
    "fix": "",
}


@pytest.fixture
def shop(git_repo):
    repo = git_repo("shop")
    repo.write("shop/cart.py", CART)
    repo.write("shop/api.py", API)
    repo.commit("cart")
    repo.write("shop/cart.py", CART_HEAD)
    repo.commit("an empty cart has no total")
    return repo


@pytest.fixture
def model(monkeypatch):
    """A fake backend: answers with the issues set on it, and keeps every prompt it was asked."""
    state = {"issues": [], "prompts": []}

    def complete(prompt, _model):
        state["prompts"].append(prompt)
        return json.dumps({"issues": state["issues"]})

    monkeypatch.setattr(backend, "pick", lambda _name: ("fake", complete))
    return state


def run(shop, *extra):
    res = CliRunner().invoke(cli, ["review", "HEAD~1..HEAD", "--repo", str(shop.path), "--no-cache", *extra])
    return res.exit_code, res.stdout, res.stderr


def test_the_count_line_comes_first_and_says_plainly_when_nothing_is_wrong(shop, model):
    code, out, _ = run(shop)
    assert code == 0 and out.splitlines()[2] == "No issues found"


def test_each_issue_shows_severity_place_sentence_evidence_and_fix_in_that_order(shop, model):
    model["issues"] = [CALLER]
    _, out, _ = run(shop)
    lines = out.splitlines()
    assert lines[2] == "1 issue: 0 blocker, 1 major, 0 minor"
    assert lines[4].split() == ["1", "MAJOR", "shop/api.py:5", "`checkout`"]
    assert lines[5].strip() == CALLER["what"]
    assert "caller" in lines[6] and "(code-intel: [caller:shop/api.py:5] caller, 1 hop, outside the diff)" in lines[6]
    assert lines[7].split()[:2] == ["fix", "Return"]


def test_the_evidence_not_the_model_decides_severity_and_made_up_claims_are_dropped(shop, model):
    model["issues"] = [MADE_UP, ON_CHANGE, CALLER]
    _, out, _ = run(shop, "--format", "json")
    data = json.loads(out)
    assert [(i["severity"], i["path"], i["line"]) for i in data["issues"]] == [
        ("major", "shop/api.py", 5),  # a caller code-intel knows breaks: cited, so major
        ("minor", "shop/cart.py", 3),  # on the change, but no code-intel fact cited
    ]
    assert (data["claims"], sum(data["dropped"].values()), data["verdict"]) == (3, 1, "changes-requested")
    assert data["headline"] == "2 issues: 0 blocker, 1 major, 1 minor" and "findings" in data and "schema" in data


def test_no_model_is_an_error_with_what_to_do_never_a_quiet_fall_back(shop, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(backend.shutil, "which", lambda _name: None)
    code, out, err = run(shop)
    assert (code, out) == (2, "")
    assert "Error: no model backend: set ANTHROPIC_API_KEY, or install the claude CLI; --no-model" in err


def test_a_model_that_fails_stops_the_review_loudly(shop, monkeypatch):
    def broken(_prompt, _model):
        raise TimeoutError("no answer")

    monkeypatch.setattr(backend, "pick", lambda _name: ("fake", broken))
    code, _, err = run(shop)
    assert code == 2 and "Error: the model review failed (TimeoutError: no answer)" in err


def test_the_plain_control_differs_from_the_review_in_code_intel_alone(shop, model):
    model["issues"] = [MADE_UP]
    _, ours, _ = run(shop, "--format", "json")
    _, plain, _ = run(shop, "--plain", "--format", "json")
    with_facts, without = model["prompts"]
    assert "code-intel" in with_facts and "code-intel" not in without and "## Code graph" not in without
    assert (
        with_facts.split("Answer with one JSON object")[1].split("Copy evidence")[0]
        == without.split("Answer with one JSON object")[1].split("Copy evidence")[0]
    )  # the same answer contract
    assert json.loads(ours)["issues"] == []  # grounded: the made-up claim is dropped
    assert [i["what"] for i in json.loads(plain)["issues"]] == [MADE_UP["what"]]  # the control keeps what it says
    assert "graphs_s" not in json.loads(plain)["stats"].get("timings", {})  # no graph is built for the control


def test_an_issue_as_a_pull_request_comment():
    issue = Issue(
        "major",
        "shop/api.py",
        5,
        "`checkout()` adds 1 to None.",
        [Cite("caller", "return total(items) + 1", "shop/api.py", 5, "checkout", "caller of `total`, 1 hop")],
        "Return 0 for an empty cart.",
        why="cites code-intel: caller of `total`, 1 hop",
    )
    assert issue_comment(issue) == (
        "**MAJOR** · `checkout()` adds 1 to None.\n\n"
        "Evidence (code-intel)\n"
        "- caller `shop/api.py:5` `checkout`: `return total(items) + 1`  (code-intel: caller of `total`, 1 hop)\n\n"
        "**Fix:** Return 0 for an empty cart.\n\n"
        "_Severity: cites code-intel: caller of `total`, 1 hop._"
    )


def test_the_prompt_lists_what_depends_on_the_change_from_the_graph_and_the_control_from_git_grep(shop, model):
    run(shop)
    run(shop, "--plain")
    ours, plain = (p.split("## Code graph")[0] for p in model["prompts"])
    assert "## CODE OUTSIDE THE DIFF THAT DEPENDS ON THIS CHANGE (code-intel" in ours
    assert "- [caller:shop/api.py:5] caller, 1 hop" in ours and ": return total(items) + 1" in ours
    assert "## CODE OUTSIDE THE DIFF THAT DEPENDS ON THIS CHANGE (git grep" in plain
    assert "- shop/api.py:5: return total(items) + 1" in plain and "code-intel" not in plain
