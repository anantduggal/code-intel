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

pytestmark = pytest.mark.measuring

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


PRICING = 'def price(item):\n    """The item\'s price; None without a list price."""\n    if item.list_price is None:\n        return None\n    return item.list_price * 2\n'
CHECKOUT = "from shop.pricing import price\n\n\ndef checkout(item):\n    p = price(item)\n    return p or 0\n"
JOBS = "def fill(video, store):\n    video.thumbnail_url = store.upload(video)\n"
CART = "from shop.pricing import price\n\n\ndef total(items):\n    return sum(price(i) for i in items)\n\n\ndef thumb(video):\n    return video.thumbnail_url.lower()\n"


def test_the_peers_block_is_one_place_per_contract_other_call_and_field_site(git_repo, tmp_path):
    repo = git_repo("shop")
    for path, text in {
        "shop/__init__.py": "",
        "shop/pricing.py": PRICING,
        "shop/checkout.py": CHECKOUT,
        "shop/jobs.py": JOBS,
        "shop/cart.py": "def count(items):\n    return len(items)\n",
    }.items():
        repo.write(path, text)
    base = repo.commit("shop")
    repo.write("shop/cart.py", CART)
    head = repo.commit("cart total and thumb")
    shown = {}
    for arm, flag in (("on", "--peers"), ("off", "--no-peers")):
        result = CliRunner().invoke(
            cli, ["review", f"{base}..{head}", "--repo", str(repo.path), "--no-model", "--reach", flag, "--format", "json"]
        )
        assert result.exit_code == 0, result.output
        shown[arm] = tmp_path / f"{arm}.json"
        shown[arm].write_text(result.stdout)
    rows, strata = _run(tmp_path, [{"case": "c1", "review": str(shown["on"]), "reach": str(shown["on"])}])
    peers = {(r["item"]["path"], r["item"]["line"]): r for r in rows if any(s.startswith("peers/") for s in r["key"]["strata"])}
    contract = peers[("shop/pricing.py", 1)]
    assert contract["key"]["strata"] == ["peers/contract"]
    assert contract["item"]["text"] == (
        "`price`, which the change calls: def price(item): | doc: The item's price; None without a list price. | "
        "returns at 4: None (a value elsewhere)"
    )
    sibling = peers[("shop/checkout.py", 5)]
    assert sibling["key"]["strata"] == ["peers/sibling"] and sibling["item"]["text"] == "`checkout` also calls `price`: p = price(item)"
    field = peers[("shop/jobs.py", 2)]
    assert field["key"]["strata"] == ["peers/field"]
    assert field["item"]["text"] == "`fill` writes `.thumbnail_url`, which the change reads: video.thumbnail_url = store.upload(video)"
    assert {"peers/contract", "peers/sibling", "peers/field"} <= set(strata)
    for r in rows:
        assert not rp._LEAK.search(r["item"]["text"])
    (tmp_path / "off").mkdir()
    off, _ = _run(tmp_path / "off", [{"case": "c1", "review": str(shown["off"]), "reach": str(shown["off"])}])
    assert not any(s.startswith("peers/") for r in off for s in r["key"]["strata"])  # without --peers there is no block
