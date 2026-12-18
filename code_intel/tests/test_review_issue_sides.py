"""A finding's side through the answer: a base line and a head line of one number are different code. A graph finding
on removed code stays a base-side issue, a model claim folds into a graph issue only on the same side, and only a
head-side issue holds the head site where a fix goes."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from code_intel.review.engine import review
from code_intel.review.issues import Issue, _joined, fix_here, from_graph

BASE = "def helper(v):\n    return v + 1\n\n\ndef old_api():\n    return 1\n\n\ndef calc(x):\n    return x * 2\n"
HEAD = "def helper(v):\n    return v + 1\n\n\ndef calc(x):\n    return helper(x) * 3\n"  # head line 5 is calc
USE = "from shop.m import old_api\n\n\ndef use():\n    return old_api()\n"


def test_a_graph_finding_on_removed_code_is_a_base_side_issue(git_repo):
    repo = git_repo("shop")
    repo.write("shop/__init__.py", "")
    repo.write("shop/m.py", BASE)
    repo.write("shop/use.py", USE)
    repo.commit("base")
    repo.write("shop/m.py", HEAD)
    repo.commit("old_api goes, calc calls helper")
    report = review(repo.path, "HEAD~1..HEAD")
    left = [f for f in report.findings if f.source == "graph" and f.side == "LEFT"]
    assert left, "the removal of a still-used function is a base-side graph finding"
    issues, _ = from_graph(report, with_model=False)
    by_place = {(i.path, i.line): i for i in issues}
    for f in left:
        assert by_place[(f.path, f.line)].side == "LEFT"  # its line is the base's, not head line 5 (calc)
        assert by_place[(f.path, f.line)].to_dict()["side"] == "LEFT"


def test_a_model_claim_folds_into_a_graph_issue_only_on_the_same_side():
    def graph() -> Issue:
        return Issue("major", "shop/m.py", 5, "old_api is removed but use() still calls it", source="graph", side="LEFT")

    head_claim = Issue("minor", "shop/m.py", 6, "calc now triples helper's result", fix="Use * 2.")
    out = _joined([g := graph()], [head_claim])
    assert g.what == "old_api is removed but use() still calls it" and g.source == "graph"  # left alone
    assert out == [g, head_claim]  # the head claim stays its own issue
    base_claim = Issue("minor", "shop/m.py", 6, "use() breaks: old_api is gone", side="LEFT")
    out = _joined([g := graph()], [base_claim])
    assert out == [g] and g.what == "use() breaks: old_api is gone" and g.source == "model+graph"  # same place


def test_only_a_head_side_issue_holds_the_head_site_where_a_fix_goes():
    removal = Issue("major", "shop/m.py", 5, "old_api is removed", source="graph", side="LEFT", fix_at=["shop/use.py:5"])
    base_near = Issue("minor", "shop/use.py", 5, "a base-side claim at the same number", side="LEFT")
    report: Any = SimpleNamespace(context=None)  # no change context: every site counts as outside the diff
    made = fix_here([removal, base_near], report)
    assert [(i.path, i.line) for i in made] == [("shop/use.py", 5)]  # a base line holds no head site
    head_near = Issue("minor", "shop/use.py", 5, "use() still calls old_api")
    assert fix_here([removal, head_near], report) == []  # a head issue there already holds it
