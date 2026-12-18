"""``CODE_INTEL_REVIEW_CHECK_FACTS=1``: every finding of code-intel's own checks on a changed line is a fact the model
sees in the evidence block, and an issue the review JSON stores (``check_issues``), whether or not it ranked among the
issues.

The change adds a required parameter to ``keep`` (``use.py`` still calls ``keep()``: a broken-call finding on the head's
changed def line) and removes ``old_api`` (still called: a removed-still-referenced finding on base line 5, side LEFT,
where the head has other code). With ``--flags-last`` only one of code-intel's unproven findings stays among the ranked
issues, so without the switch the other reaches the model only as a flag. A finding off the changed lines stays a flag.
"""

from __future__ import annotations

import json
import re

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.review import facts
from code_intel.review.engine import review
from code_intel.tests.conftest import GitRepo

FLAG = "CODE_INTEL_REVIEW_CHECK_FACTS"
BASE = {
    "shop/__init__.py": "",
    "shop/m.py": "def keep():\n    return 1\n\n\ndef old_api(x):\n    return x * 2\n\n\ndef helper(v):\n    return v + 1\n",
    "shop/use.py": "from shop.m import keep, old_api\n\n\ndef use(n):\n    total = old_api(n) + keep()\n    return total\n",
}
HEAD = BASE | {"shop/m.py": "def keep(flag):\n    return 1 if flag else 0\n\n\ndef helper(v):\n    return v + 1\n"}
BROKEN = "[check:broken-call:shop/m.py:1] code-intel's broken-call check: 1 call(s) of `keep` no longer match its signature"
REMOVED = "[check:removed-still-referenced:shop/m.py:5:base] code-intel's removed-still-referenced check (a line the change removed"


@pytest.fixture(scope="module")
def change(tmp_path_factory) -> GitRepo:
    repo = GitRepo(tmp_path_factory.mktemp("checkfacts") / "shop")
    for files, msg in ((BASE, "base"), (HEAD, "head")):
        for rel, text in files.items():
            repo.write(rel, text)
        repo.commit(msg)
    return repo


def test_a_check_on_a_changed_line_is_a_fact_in_the_evidence_block_only_with_the_switch(change, monkeypatch):
    from code_intel.review.cli import _check_facts  # once every finding is in, as the review command runs it

    report = review(change.path, "HEAD~1..HEAD")
    _check_facts(report)
    plain, plain_stats = facts.evidence_block(report), dict(report.stats)
    monkeypatch.setenv(FLAG, "1")
    report = review(change.path, "HEAD~1..HEAD")
    _check_facts(report)
    block = facts.evidence_block(report)

    assert "[check:" not in plain and "check_facts" not in plain_stats
    assert BROKEN in block and REMOVED in block
    ids = re.findall(r"^\[([^\]]+)\]", block, re.MULTILINE)
    assert ids == ["caller:shop/use.py:5", "check:broken-call:shop/m.py:1", "check:removed-still-referenced:shop/m.py:5:base"]
    assert (
        "[caller:shop/use.py:5] caller, 1 hop, outside the diff; this call no longer binds (TypeError) (PROOF)" in block
    )  # then the checks
    assert "    >     5 | def old_api(x):" in block  # a removed line is shown from the base, at its base number
    assert report.stats["check_facts"] == {"facts": 2, "on_changed_lines": 2, "checks": 2}


def test_a_check_off_the_changed_lines_is_not_a_fact(change):
    report = review(change.path, "HEAD~1..HEAD")
    [finding] = [f for f in report.findings if f.rule == "broken-call"]
    finding.line = 4  # helper's def: a head line the change did not add
    assert facts.on_changed_lines(report.context, report.findings) == [f for f in report.findings if f.rule != "broken-call"]


def test_the_review_json_stores_every_check_on_a_changed_line_only_with_the_switch(change, monkeypatch, tmp_path):
    def run() -> dict:
        args = ["review", "HEAD~1..HEAD", "--repo", str(change.path), "--no-cache", "--no-model", "--flags-last", "--format", "json"]
        res = CliRunner().invoke(cli, args)
        assert res.exit_code == 0, res.output
        return json.loads(res.output)

    off = run()
    monkeypatch.setenv(FLAG, "1")
    on = run()

    assert "check_issues" not in off
    assert [(i["path"], i["line"]) for i in off["issues"]] == [("shop/m.py", 1)]  # the removed line's check: a flag only
    assert [(i["path"], i["line"], i.get("side", ""), i["source"]) for i in on["check_issues"]] == [
        ("shop/m.py", 1, "", "graph"),
        ("shop/m.py", 5, "LEFT", "graph"),
    ]
