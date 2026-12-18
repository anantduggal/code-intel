"""A review that cuts its ranked findings at ``--max-findings`` says so in its JSON.

The review keeps at most ``--max-findings`` (50 by default) of its ranked findings and writes a note,
"N lower-ranked finding(s) not shown". The JSON's notes are the answer's, built before the cut, so that note never
reaches the JSON, and ``summary.findings`` counts the findings kept: a reader of the JSON (an evaluation's rank, a
scorer) cannot tell a review that found one thing from one that found many and showed one.
"""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from code_intel.cli import cli

TWO = {  # two functions that now return None, each with a caller: two contract-change findings, in two files
    "shop/a.py": ("def fa(x):\n    return x + 1\n", "def fa(x):\n    if x is None:\n        return None\n    return x + 1\n"),
    "shop/b.py": ("def fb(x):\n    return x * 2\n", "def fb(x):\n    if x is None:\n        return None\n    return x * 2\n"),
}
USE = "from shop.a import fa\nfrom shop.b import fb\n\n\ndef use(v):\n    return fa(v) + fb(v)\n"


def _review(git_repo, *flags: str, name: str = "shop") -> dict:
    repo = git_repo(name)
    repo.write("shop/__init__.py", "")
    repo.write("shop/use.py", USE)
    for path, (base, _) in TWO.items():
        repo.write(path, base)
    repo.commit("base")
    for path, (_, head) in TWO.items():
        repo.write(path, head)
    repo.commit("head")
    args = ["review", "HEAD~1..HEAD", "--repo", str(repo.path), "--no-cache", "--no-model", "--format", "json", *flags]
    res = CliRunner().invoke(cli, args)
    assert res.exit_code == 0, res.stderr
    return json.loads(res.stdout)


@pytest.mark.xfail(strict=True, reason="the cut's note is written to the report's notes after the answer copied them")
def test_a_review_that_cut_its_findings_says_so_in_its_json(git_repo):
    whole = _review(git_repo, name="whole")
    cut = _review(git_repo, "--max-findings", "1", name="cut")
    assert (len(whole["findings"]), len(cut["findings"])) == (2, 1)
    said = "not shown" in json.dumps(cut["notes"]) or any("cut" in k or "shown" in k for k in cut["summary"])
    assert said


def test_a_review_that_cut_nothing_says_nothing_of_it(git_repo):
    """Guard: under the cap, no note and no count of a cut."""
    whole = _review(git_repo, name="whole")
    assert len(whole["findings"]) == 2 and "not shown" not in json.dumps(whole["notes"])
