"""tools/review_places.py: every place code-intel showed a reviewing model, one neutral row per place, for a blind
noise audit. A planted shop package: the change adds a required parameter to `total`, so its caller in another file
breaks; the real `review --format json` and `review-context --format json` outputs are read end to end."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli

_SPEC = importlib.util.spec_from_file_location("review_places", Path(__file__).parents[2] / "tools" / "review_places.py")
assert _SPEC is not None and _SPEC.loader is not None
rp = importlib.util.module_from_spec(_SPEC)
sys.modules["review_places"] = rp
_SPEC.loader.exec_module(rp)

TOTAL = 'import os\n\n\ndef total(items):\n    rate = float(os.environ.get("TAX", "0.2"))\n    return sum(items) * (1 + rate)\n'
PRICE = "from shop.models import total\n\n\ndef price(items):\n    return round(total(items), 2)\n"


@pytest.fixture
def replies(git_repo, tmp_path):
    repo = git_repo("shop")
    repo.write("pyproject.toml", '[project]\nname = "shop"\nversion = "0"\n')
    repo.write("shop/__init__.py", "")
    repo.write("shop/models.py", TOTAL)
    repo.write("shop/pricing.py", PRICE)
    repo.write("tests/test_pricing.py", "from shop.pricing import price\n\n\ndef test_price():\n    assert price([1]) > 1\n")
    base = repo.commit("shop")
    repo.write("shop/models.py", "import os\n\n\ndef total(items, rate):\n    return sum(items) * (1 + rate)\n")
    head = repo.commit("total takes the rate")
    runner = CliRunner()
    out = {}
    for name, args in {
        "review": ["review", f"{base}..{head}", "--repo", str(repo.path), "--no-model", "--format", "json"],
        "context": ["review-context", f"{base}..{head}", "--repo", str(repo.path), "--format", "json"],
        "reach": ["review", f"{base}..{head}", "--repo", str(repo.path), "--no-model", "--reach", "--format", "json"],
    }.items():
        result = runner.invoke(cli, args)
        assert result.exit_code == 0, result.output
        out[name] = tmp_path / f"{name}.json"
        out[name].write_text(result.stdout)
    return out


def _run(tmp_path, manifest_rows, gold=None):
    manifest = tmp_path / "manifest.jsonl"
    manifest.write_text("".join(json.dumps(r) + "\n" for r in manifest_rows))
    args = [str(manifest), str(tmp_path / "out")]
    if gold is not None:
        (tmp_path / "gold.json").write_text(json.dumps(gold))
        args += ["--gold", str(tmp_path / "gold.json")]
    rp.main(args)
    rows = [json.loads(line) for line in (tmp_path / "out" / "places.jsonl").read_text().splitlines()]
    return rows, json.loads((tmp_path / "out" / "STRATA.json").read_text())


def test_each_place_the_model_saw_is_one_neutral_row_with_its_strata(replies, tmp_path):
    rows, strata = _run(
        tmp_path,
        [{"case": "c001", "review": str(replies["review"]), "context": str(replies["context"]), "reach": str(replies["reach"])}],
        gold={"c001": ["shop/pricing.py"]},
    )
    at = {s for r in rows if (r["item"]["path"], r["item"]["line"]) == ("shop/models.py", 4) for s in r["key"]["strata"]}
    assert {"check/broken-call", "review_context/definition"} <= at  # where the finding sits, and its definition
    assert any("check/broken-call" in r["key"]["strata"] for r in rows if r["item"]["path"] == "shop/pricing.py")  # its site
    assert any("evidence/caller" in r["key"]["strata"] for r in rows)  # the caller fact
    assert any(s.startswith("review_context/") for r in rows for s in r["key"]["strata"])  # the flag the model reads first
    [walked] = [r for r in rows if "reach/caller" in r["key"]["strata"]]  # the code outside the diff in the prompt
    assert (walked["item"]["path"], walked["item"]["line"]) == ("shop/pricing.py", 4)
    assert walked["item"]["text"] == "`price` (Function) is a caller of `total`, 1 hop(s) from the change"
    for r in rows:
        assert set(r["item"]) == {"case", "path", "line", "side", "text"} and r["item"]["text"]
        assert not rp._LEAK.search(r["item"]["text"]) and "broken-call" not in r["item"]["text"]
    assert strata["check/broken-call"]["bug_file"] == [1, 1]


def test_neutral_text_drops_the_clauses_that_name_a_rule_the_tool_or_a_grade():
    said = "1 call of `total` no longer binds. code-intel rule broken-call; Severity: high. The caller passes one argument."
    assert rp.neutral(said, {"broken-call"}) == "1 call of `total` no longer binds. The caller passes one argument."


def _review(*findings, facts=()):
    return {"findings": list(findings), "facts": list(facts), "issues": [{"path": "m.py", "line": 9, "what": "model says"}]}


def test_one_place_in_two_draws_is_one_row_with_both_occurrences_and_the_model_s_issues_are_left_out(tmp_path):
    finding = {
        "rule": "r1",
        "title": "x changed",
        "path": "a.py",
        "line": 3,
        "side": "RIGHT",
        "evidence": [{"path": "b.py", "line": 7, "side": "LEFT", "note": "b still calls x"}],
    }
    for draw in (1, 2):
        (tmp_path / f"r{draw}.json").write_text(json.dumps(_review(finding)))
    rows, strata = _run(tmp_path, [{"case": "c002", "review": str(tmp_path / f"r{d}.json"), "draw": d} for d in (1, 2)])
    assert sorted((r["item"]["path"], r["item"]["side"]) for r in rows) == [("a.py", "RIGHT"), ("b.py", "LEFT")]
    assert all(len(r["key"]["occurrences"]) == 2 for r in rows)
    assert strata["check/r1"] == {"places_per_reply_median": 2, "duplicates_per_reply": 0, "bug_file": [0, 0]}


def test_strata_count_every_reply_and_repeats_within_one(tmp_path):
    fact = {"kind": "caller", "path": "c.py", "line": 2, "fact": "caller, 1 hop"}
    (tmp_path / "with.json").write_text(json.dumps(_review(facts=[fact, fact])))
    (tmp_path / "without.json").write_text(json.dumps(_review()))
    rows, strata = _run(
        tmp_path,
        [
            {"case": "c003", "review": str(tmp_path / "with.json"), "draw": 1},
            {"case": "c004", "review": str(tmp_path / "without.json"), "draw": 1},
        ],
        gold={"c003": ["c.py"], "c004": ["z.py"]},
    )
    assert len(rows) == 1 and len(rows[0]["key"]["occurrences"]) == 2
    assert strata["evidence/caller"] == {"places_per_reply_median": 0.5, "duplicates_per_reply": 0.5, "bug_file": [1, 2]}
