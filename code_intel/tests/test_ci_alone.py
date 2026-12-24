"""eval/review/ci_alone.py: code-intel's own graph findings as one reviewer's arm file, and the rank of its first
finding at each gold item."""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from eval.review import ci_alone

pytestmark = pytest.mark.measuring

CART = "def _add(items):\n    return sum(items)\n\n\ndef total(items):\n    return _add(items)\n"
CART_HEAD = CART.replace("    return _add(items)\n", "    if not items:\n        return None\n    return _add(items)\n")
API = "from shop.cart import total\n\n\ndef checkout(items):\n    return total(items) + 1\n"


def finding(n, path="shop/cart.py", line=10, source="graph", **extra):
    return {
        "rule": f"r{n}",
        "severity": "warning",
        "confidence": 0.8,
        "title": f"title {n}",
        "message": f"message {n}",
        "path": path,
        "line": line,
        "source": source,
        "evidence": [],
        "suggestion": "",
        **extra,
    }


def test_the_arm_file_is_the_graph_findings_in_code_intels_own_rank():
    review = {
        "findings": [finding(1), finding(2, source="llm"), finding(3), finding(4), finding(5), finding(6), finding(7)],
        "problems": [],
    }
    out = ci_alone.arm(review)
    assert out["arm"] == "ci_alone" and out["error"] is None
    assert [f["title"] for f in out["findings"]] == ["title 1", "title 3", "title 4", "title 5", "title 6"]  # no model finding
    assert set(out["findings"][0]) == {"path", "line", "severity", "title", "body", "rule"}
    assert len(ci_alone.arm(review, top=0)["findings"]) == 6


def test_the_body_is_what_a_reader_sees():
    f = finding(
        1,
        suggestion="Pass a default.",
        evidence=[
            {"path": "shop/api.py", "line": 5, "note": "caller adds 1 to the total"},
            {"path": "shop/b.py", "line": None, "note": "imports it"},
            {"path": "c.py", "line": 1, "note": "x"},
            {"path": "d.py", "line": 2, "note": "not shown"},
        ],
    )
    assert ci_alone.body(f) == (
        "message 1\nSuggestion: Pass a default.\nEvidence: shop/api.py:5 caller adds 1 to the total\n"
        "Evidence: shop/b.py imports it\nEvidence: c.py:1 x"
    )


def test_an_incomplete_or_empty_review_says_so():
    assert ci_alone.arm({"findings": [], "problems": ["head graph failed"]})["error"] == "head graph failed"
    assert ci_alone.arm({"issues": []})["error"] == "no findings in the review JSON"
    assert ci_alone.arm({"findings": []})["error"] is None


def test_the_first_finding_at_the_gold_is_ranked_over_all_findings():
    review = {"findings": [finding(n, line=100 * n) for n in range(1, 13)]}
    gold = {"path": "shop/cart.py", "start": 595, "end": 598}  # finding 6 (line 600) is within 10 lines
    assert ci_alone.first_rank(review, gold) == 6
    assert ci_alone.first_rank(review, gold, near=1) is None
    assert ci_alone.first_rank(review, {"path": "shop/cart.py", "line": 1200}) == 12
    assert ci_alone.first_rank(review, {"path": "other.py", "line": 100}) is None
    assert ci_alone.counts([1, 3, 5, 7, 12, None]) == {
        "golds": 6,
        "rank_1": 1,
        "rank_2_5": 2,
        "rank_6_10": 1,
        "rank_past_10": 1,
        "cut": 0,
        "none": 1,
        "top5": 3,
    }


def test_a_real_review_becomes_an_arm_file_in_its_own_order(git_repo, tmp_path, capsys):
    """``total`` now returns None: code-intel's contract-change finding names it; the arm file keeps the review's
    ranked order and the judge's keys, and the rank step finds it at its line."""
    repo = git_repo("shop")
    for path, text in (("shop/__init__.py", ""), ("shop/cart.py", CART), ("shop/api.py", API)):
        repo.write(path, text)
    repo.commit("cart")
    repo.write("shop/cart.py", CART_HEAD)
    repo.commit("an empty cart has no total")
    res = CliRunner().invoke(cli, ["review", "HEAD~1..HEAD", "--repo", str(repo.path), "--no-cache", "--no-model", "--format", "json"])
    assert res.exit_code == 0, res.stderr
    review = json.loads(res.stdout)
    (tmp_path / "r.json").write_text(res.stdout)
    assert ci_alone.main(["arm", "--review", str(tmp_path / "r.json"), "--out", str(tmp_path / "arm.json")]) == 0
    out = json.loads((tmp_path / "arm.json").read_text())
    assert [f["title"] for f in out["findings"]] == [f["title"] for f in review["findings"]][:5]
    first = out["findings"][0]
    assert first["rule"] == "contract-change" and first["path"] == "shop/cart.py" and "Evidence: shop/api.py:5" in first["body"]
    (tmp_path / "gold.jsonl").write_text(
        json.dumps({"id": "g", "path": "shop/cart.py", "start": first["line"], "end": first["line"]}) + "\n"
    )
    capsys.readouterr()
    assert ci_alone.main(["rank", "--review", str(tmp_path / "r.json"), "--gold", str(tmp_path / "gold.jsonl")]) == 0
    assert json.loads(capsys.readouterr().out)["rank_1"] == 1


# -- a review that cut its findings, the side of a line, and the gold shapes an export writes -------------------------


def test_a_gold_with_no_finding_at_it_is_none_only_when_the_review_cut_nothing():
    """The review keeps at most --max-findings (50 by default). It cut when it says so (summary.findings_cut, or its
    note), and it may have when it holds the cap: then a gold with no finding at it is "cut", its rank unknown. Fewer
    findings than the cap means nothing was cut, so "none" is proven."""
    few = {"findings": [finding(n, line=100 * n) for n in range(1, 4)]}
    full = {"findings": [finding(n, line=100 * n) for n in range(1, 51)]}
    said = few | {"summary": {"findings_cut": 7}}
    noted = few | {"notes": ["code-intel: 12 lower-ranked finding(s) not shown"]}
    assert [ci_alone.cut(r) for r in (few, full, said, noted)] == [0, None, 7, 12]
    assert ci_alone.cut(full, cap=60) == 0  # a review run with a higher cap cut nothing at 50
    assert (ci_alone.counts([1, None], 0)["none"], ci_alone.counts([1, None], 12)["cut"], ci_alone.counts([1, None], None)["cut"]) == (
        1,
        1,
        1,
    )


def test_the_rank_step_reads_the_reviews_cut_and_says_so_per_gold(tmp_path, capsys):
    review = {"findings": [finding(n, line=100 * n) for n in range(1, 4)], "notes": ["2 lower-ranked finding(s) not shown"]}
    (tmp_path / "r.json").write_text(json.dumps(review))
    golds = [{"id": "a", "path": "shop/cart.py", "line": 200}, {"id": "b", "path": "shop/cart.py", "line": 900}]
    (tmp_path / "g.jsonl").write_text("".join(json.dumps(g) + "\n" for g in golds))
    argv = ["rank", "--review", str(tmp_path / "r.json"), "--gold", str(tmp_path / "g.jsonl"), "--out", str(tmp_path / "o.jsonl")]
    assert ci_alone.main(argv) == 0
    got = json.loads(capsys.readouterr().out)
    assert (got["rank_2_5"], got["cut"], got["none"]) == (1, 1, 0)
    rows = [json.loads(x) for x in (tmp_path / "o.jsonl").read_text().splitlines()]
    assert [r.get("review_cut") for r in rows] == [None, 2]


def test_a_base_line_finding_is_never_at_a_head_line_gold():
    """A LEFT finding's line is a base line: the same number on the head is another line."""
    review = {"findings": [finding(1, line=600) | {"side": "LEFT"}, finding(2, line=605)]}
    assert ci_alone.first_rank(review, {"path": "shop/cart.py", "line": 600}) == 2
    assert ci_alone.first_rank(review, {"path": "shop/cart.py", "line": 600, "side": "LEFT"}) == 1


def test_a_gold_path_with_a_leading_dot_slash_is_the_same_file():
    review = {"findings": [finding(1, line=600)]}
    assert ci_alone.first_rank(review, {"path": "./shop/cart.py", "line": 600}) == 1


def test_the_arm_file_counts_the_changed_files_the_graphs_lack_and_prints_no_missing_path(tmp_path):
    f = finding(1, line=10) | {"evidence": [{"path": None, "line": None, "note": "a caller elsewhere"}]}
    out = ci_alone.arm({"findings": [f], "not_in_graph": ["shop/new.py: syntax newer than the parser"]})
    assert (out["error"], out["not_in_graph"]) == (None, 1)  # code-intel alone has no check there; the arm stays valid
    assert "None" not in out["findings"][0]["body"] and "Evidence: a caller elsewhere" in out["findings"][0]["body"]


def test_a_negative_top_is_refused(tmp_path):
    (tmp_path / "r.json").write_text(json.dumps({"findings": [finding(1, line=10), finding(2, line=20)]}))
    with pytest.raises(SystemExit):
        ci_alone.main(["arm", "--review", str(tmp_path / "r.json"), "--top", "-1", "--out", str(tmp_path / "a.json")])
