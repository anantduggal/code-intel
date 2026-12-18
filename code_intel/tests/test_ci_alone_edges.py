"""Edge cases of eval/review/ci_alone.py's rank step: a gold item counts as "none" only when code-intel made no finding
at it, never when the finding was there and the review's JSON did not carry it, or when the gold row names its line in
a key the rank does not read.

- The review writes at most ``--max-findings`` (50 by default) of its ranked findings, the model's included. A gold at
  a finding past that cut is ranked out, not missed (the review's JSON must say it cut: test_review_findings_cut_edges).
- A gold row may carry ``start`` and ``end`` as null with its ``line`` set (one line, written by an export that always
  writes every key): its place is its line.
"""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.tests.test_ci_alone import finding
from eval.review import ci_alone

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


def _rank(tmp_path, capsys, review: dict, gold: dict) -> tuple[dict, dict]:
    (tmp_path / "r.json").write_text(json.dumps(review))
    (tmp_path / "g.jsonl").write_text(json.dumps(gold) + "\n")
    capsys.readouterr()
    argv = ["rank", "--review", str(tmp_path / "r.json"), "--gold", str(tmp_path / "g.jsonl"), "--out", str(tmp_path / "o.jsonl")]
    assert ci_alone.main(argv) == 0
    return json.loads(capsys.readouterr().out), json.loads((tmp_path / "o.jsonl").read_text())


def test_the_review_cuts_its_findings_at_max_findings_and_says_so(git_repo):
    """Guard: the review this file's rank case reads: two findings, and with --max-findings 1 the second is cut."""
    whole = _review(git_repo, name="whole")
    cut = _review(git_repo, "--max-findings", "1", name="cut")
    assert sorted(f["path"] for f in whole["findings"]) == ["shop/a.py", "shop/b.py"]
    assert [f["path"] for f in cut["findings"]] == [whole["findings"][0]["path"]]


@pytest.mark.xfail(strict=True, reason="a finding the review's JSON cut is counted as no finding at all")
def test_a_gold_at_a_finding_the_review_cut_is_not_counted_none(git_repo, tmp_path, capsys):
    whole = _review(git_repo, name="whole")
    second = whole["findings"][1]  # the one --max-findings 1 cuts
    cut = _review(git_repo, "--max-findings", "1", name="cut")
    assert [f["path"] for f in cut["findings"]] == [whole["findings"][0]["path"]]
    gold = {"id": "g", "path": second["path"], "start": second["line"], "end": second["line"]}
    assert ci_alone.first_rank(whole, gold) == 2  # code-intel found it, at rank 2
    counts, row = _rank(tmp_path, capsys, cut, gold)
    assert counts["none"] == 0  # ranked out by the cut, not missed: never the same bucket as no finding


@pytest.mark.xfail(strict=True, reason="a null start hides the gold row's line")
def test_a_gold_row_with_null_start_and_end_is_placed_by_its_line():
    review = {"findings": [finding(n, line=100 * n) for n in range(1, 8)]}
    assert ci_alone.first_rank(review, {"path": "shop/cart.py", "start": None, "end": None, "line": 600}) == 6


def test_a_gold_row_with_start_or_line_alone_is_placed_as_before():
    """Guard: the shapes the rank step reads today."""
    review = {"findings": [finding(n, line=100 * n) for n in range(1, 8)]}
    assert ci_alone.first_rank(review, {"path": "shop/cart.py", "start": 595, "end": 598}) == 6
    assert ci_alone.first_rank(review, {"path": "shop/cart.py", "line": 600}) == 6
    assert ci_alone.first_rank(review, {"path": "shop/cart.py", "start": 700}) == 7
