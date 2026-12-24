"""eval/review/noise_split.py: each judged comment traced back to the review item it came from, counted by verdict."""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from eval.review import noise_split

pytestmark = pytest.mark.measuring

CART = "def _add(items):\n    return sum(items)\n\n\ndef total(items):\n    return _add(items)\n"
CART_HEAD = CART.replace("    return _add(items)\n", "    if not items:\n        return None\n    return _add(items)\n")
API = "from shop.cart import total\n\n\ndef checkout(items):\n    return total(items) + 1\n"


def issue(path, line, source="model", severity="minor", what="", fact=""):
    return {"severity": severity, "path": path, "line": line, "what": what or f"{path}:{line} breaks", "source": source,
            "evidence": [{"kind": "check" if source == "graph" else "caller", "text": "t", "fact": fact}]}  # fmt: skip


def review():
    """A model issue at a.py:10 raised by a function unit (verify confirmed it), a graph issue at a.py:20 where the
    broken-call check fired, and a pre-existing model issue at b.py:7."""
    return {
        "issues": [issue("a.py", 10), issue("./a.py", 20, source="graph", severity="major", fact="CALLS edge")],
        "pre_existing": [issue("b.py", 7, severity="pre-existing")],
        "findings": [{"rule": "broken-call", "path": "a.py", "line": 20, "source": "graph", "severity": "error"},
                     {"rule": "llm", "path": "a.py", "line": 10, "source": "llm", "severity": "info"}],
        "stats": {"units": [{"id": "a.py:f:Function", "kind": "function", "issues": [{"path": "a.py", "line": 10}],
                             "verify": [{"path": "a.py", "line": 10, "outcome": "confirmed", "kept": True}]}],
                  "unit_review_unplaced_verify": [{"path": "b.py", "line": 7, "outcome": "dropped", "kept": False}]},
    }  # fmt: skip


def test_each_judged_comment_is_counted_by_where_it_came_from():
    judged = [
        {"pr": 1, "path": "a.py", "line": 10, "verdict": "not-real"},
        {"pr": 1, "path": "a.py", "line": 20, "verdict": "REAL"},
        {"pr": 1, "path": "b.py", "line": 7, "verdict": "NOT-REAL"},
        {"pr": 1, "path": "c.py", "line": 1, "verdict": "NOT-REAL"},
    ]
    counts, rows = noise_split.split(judged, {"1": [review()]})
    assert counts["judged"] == 4 and counts["verdicts"] == {"NOT-REAL": 3, "REAL": 1}
    assert counts["unmatched"] == {"NOT-REAL": 1} and counts["ambiguous"] == 0
    assert counts["by_kind"] == {"issues": {"NOT-REAL": 1, "REAL": 1}, "pre_existing": {"NOT-REAL": 1}}
    assert counts["by_source"] == {"graph": {"REAL": 1}, "model": {"NOT-REAL": 2}}
    assert counts["by_severity"] == {"major": {"REAL": 1}, "minor": {"NOT-REAL": 1}, "pre-existing": {"NOT-REAL": 1}}
    assert counts["by_cites_fact"] == {"False": {"NOT-REAL": 2}, "True": {"REAL": 1}}
    assert counts["by_rule"] == {"-": {"NOT-REAL": 2}, "broken-call": {"REAL": 1}}
    assert counts["by_unit"] == {"-": {"REAL": 1, "NOT-REAL": 1}, "function": {"NOT-REAL": 1}}
    assert counts["by_verify"] == {"-": {"REAL": 1}, "confirmed": {"NOT-REAL": 1}, "dropped": {"NOT-REAL": 1}}
    assert [r["traced"] and r["traced"]["kind"] for r in rows] == ["issues", "issues", "pre_existing", None]


def test_an_issue_is_preferred_to_the_finding_at_its_place_and_a_finding_alone_is_traced():
    """The llm finding at a.py:10 is the same claim as the issue there: the issue is what the review posts. A graph
    finding no issue carries (a second draw's) is still traced, as a graph check."""
    second = {"findings": [{"rule": "contract-change", "path": "c.py", "line": 3, "source": "graph", "severity": "warning"}]}
    counts, rows = noise_split.split([{"pr": "x", "path": "a.py", "line": 10, "verdict": "REAL"},
                                      {"pr": "x", "path": "c.py", "line": 3, "verdict": "NOT-REAL"}], {"x": [review(), second]})  # fmt: skip
    assert [(r["traced"]["kind"], r["traced"]["draw"]) for r in rows] == [("issues", 1), ("findings", 2)]
    assert counts["by_rule"]["contract-change"] == {"NOT-REAL": 1} and counts["by_cites_fact"]["True"] == {"NOT-REAL": 1}
    assert counts["ambiguous"] == 0


def test_two_sources_at_one_place_are_told_apart_by_the_text_else_counted_ambiguous():
    one = {"issues": [issue("a.py", 5, what="Off by one in the loop bound")]}
    two = {"issues": [issue("a.py", 5, source="graph", what="The call no longer binds")]}
    pool = [it for n, r in enumerate((one, two), 1) for it in noise_split.items(r, n)]
    found, unsure = noise_split.trace({"path": "a.py", "line": 5}, pool)
    assert found is not None and found["draw"] == 1 and unsure
    found, unsure = noise_split.trace({"path": "a.py", "line": 5, "text": "the call no longer binds."}, pool)
    assert found is not None and found["draw"] == 2 and not unsure
    assert noise_split.trace({"path": "a.py", "line": None}, pool) == (None, False)


def test_near_widens_the_place_and_takes_the_nearest_line():
    pool = noise_split.items({"issues": [issue("a.py", 9, what="far"), issue("a.py", 11, what="near")]}, 1)
    assert noise_split.trace({"path": "a.py", "line": 12}, pool)[0] is None
    found, _ = noise_split.trace({"path": "a.py", "line": 12}, pool, near=3)
    assert found is not None and found["line"] == 11


def test_a_real_review_is_traced_from_the_command_line(git_repo, tmp_path, capsys):
    """``total`` now returns None. Without a model the graph's warnings are the issues: a comment at the first issue's
    place traces to a graph issue backed by a fact, with the contract-change rule that fired there."""
    repo = git_repo("shop")
    for path, text in (("shop/__init__.py", ""), ("shop/cart.py", CART), ("shop/api.py", API)):
        repo.write(path, text)
    repo.commit("cart")
    repo.write("shop/cart.py", CART_HEAD)
    repo.commit("an empty cart has no total")
    res = CliRunner().invoke(cli, ["review", "HEAD~1..HEAD", "--repo", str(repo.path), "--no-cache", "--no-model", "--format", "json"])
    assert res.exit_code == 0, res.stderr
    first = json.loads(res.stdout)["issues"][0]
    (tmp_path / "r.json").write_text(res.stdout)
    (tmp_path / "reviews.json").write_text(json.dumps({"7": [str(tmp_path / "r.json")]}))
    (tmp_path / "judged.jsonl").write_text(json.dumps({"pr": 7, "path": first["path"], "line": first["line"], "verdict": "REAL"}) + "\n")
    args = ["--judged", str(tmp_path / "judged.jsonl"), "--reviews", str(tmp_path / "reviews.json"), "--out", str(tmp_path / "rows.jsonl")]
    assert noise_split.main(args) == 0
    counts = json.loads(capsys.readouterr().out)
    assert counts["by_source"] == {"graph": {"REAL": 1}} and counts["by_cites_fact"] == {"True": {"REAL": 1}}
    assert counts["by_rule"] == {"contract-change": {"REAL": 1}}
    assert json.loads((tmp_path / "rows.jsonl").read_text())["traced"]["path"] == "shop/cart.py"
