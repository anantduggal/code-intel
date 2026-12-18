"""How a unit review's claims come out of the review's answer: grounding, the merge with the graph's findings, and
the pre-existing split. A unit is asked whether its change breaks a caller; the claim that it does sits at the
caller, outside the change, so the answer must keep it as this change's issue, and must not fold it into, or retitle,
a graph finding about other code.

The change: ``old_api`` is removed while ``use.py`` still calls it (code-intel's removed-still-referenced finding,
anchored at the removed def's BASE line 5), and ``calc`` now calls the unchanged ``helper``, which sits at HEAD lines
5-6. Base line 5 and head line 5 are different code.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from code_intel.review import unit_pass
from code_intel.review.engine import review
from code_intel.review.issues import answer, from_graph
from code_intel.review.model import Report
from code_intel.tests.conftest import GitRepo

BASE = {
    "shop/__init__.py": "",
    "shop/m.py": "def keep():\n    return 1\n\n\ndef old_api(x):\n    return x * 2\n\n\ndef helper(v):\n    return v + 1\n",
    "shop/use.py": "from shop.m import old_api\n\n\ndef use(n):\n    total = old_api(n)\n    return total\n",
    "shop/calc.py": "from shop.m import helper\n\n\ndef calc(a):\n    return a\n",
}
HEAD = BASE | {
    "shop/m.py": "def keep():\n    return 1\n\n\ndef helper(v):\n    return v + 1\n",
    "shop/calc.py": "from shop.m import helper\n\n\ndef calc(a):\n    return helper(a) * 3\n",
}

CALLER_BREAKS = {
    "path": "shop/use.py",
    "line": 5,
    "what": "use() still calls old_api, which this change removed: an ImportError when use.py loads.",
    "evidence": [{"path": "shop/use.py", "line": 5, "text": "total = old_api(n)"}],
    "fix": "Call the replacement, or keep old_api.",
    "confidence": 9,
}
HELPER_CLAIM = {
    "path": "shop/m.py",
    "line": 6,
    "what": "helper(v) adds 1, so calc's new * 3 triples that offset.",
    "evidence": [{"path": "shop/m.py", "line": 6, "text": "return v + 1"}],
    "fix": "",
    "confidence": 5,
}


@pytest.fixture(scope="module")
def shop(tmp_path_factory) -> tuple[GitRepo, Report]:
    repo = GitRepo(tmp_path_factory.mktemp("ground") / "shop")
    for files, msg in ((BASE, "base"), (HEAD, "head")):
        for rel, text in files.items():
            repo.write(rel, text)
        repo.commit(msg)
    return repo, review(repo.path, "HEAD~1..HEAD")


def _fresh(shop) -> Report:
    """answer() writes to the report's stats: a test that calls it reviews the change again."""
    return review(shop[0].path, "HEAD~1..HEAD")


def _removal(issues):
    return [i for i in issues if i.source in ("graph", "model+graph") and "old_api" in str(i.symbol)]


def test_a_graph_finding_on_a_removed_line_keeps_its_base_side(shop):
    """removed-still-referenced anchors at the removed def's base line; as an issue that line must stay a base line."""
    _, report = shop
    [finding] = [f for f in report.findings if f.rule == "removed-still-referenced"]
    assert (finding.line, finding.side) == (5, "LEFT")
    issues, _ = from_graph(report, with_model=True)
    [removal] = _removal(issues)
    assert (removal.line, removal.side) == (5, "LEFT")


def test_a_claim_about_head_code_is_not_folded_into_a_graph_finding_on_a_base_line(shop):
    """The model's claim on helper (head line 6) is near the removal's base line 5 by number only."""
    res = answer(_fresh(shop), [dict(HELPER_CLAIM)], model="fake")
    [removal] = _removal(res.issues)
    assert removal.what.startswith("`")  # the graph's own title (`shop.m.old_api` was removed but ...), not the claim's
    assert "helper(v) adds 1" not in removal.what
    assert any(i.what == HELPER_CLAIM["what"] for i in res.issues + res.pre_existing)  # the claim stays its own


def test_a_units_claim_that_its_removal_breaks_a_caller_is_this_changes_issue(shop):
    """Through the unit run: the removed old_api's unit is asked alone, and says its caller in use.py now breaks."""
    repo, _ = shop
    report = _fresh(shop)
    units, _ = unit_pass.build_units(report, graph=True, repo=repo.path)
    [gone] = [u for u in units if u.kind == "removed"]
    assert ("shop/use.py", 5) in {(p, a) for p, a, _b, part in gone.spans() if part == "caller"}  # the unit showed it

    def complete(prompt: str, _model: str) -> str:
        found = [CALLER_BREAKS] if str(gone.fields()["unit"]) in prompt else []
        return json.dumps({"verdict": "bug" if found else "no bug", "issues": found})

    ran = unit_pass.run(report, complete, "m", repo=repo.path)
    res = answer(report, ran.issues, model="fake (units)")
    assert ("shop/use.py", 5) not in [(i.path, i.line) for i in res.pre_existing]
    places: list[tuple[str, Any]] = [(i.path, i.line) for i in res.issues]
    places += [(c.path, c.line) for i in res.issues if i.what == CALLER_BREAKS["what"] for c in i.evidence]
    assert ("shop/use.py", 5) in places  # its own issue, or its words on the removal finding that lists that site
