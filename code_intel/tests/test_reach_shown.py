"""eval/review/reach_shown.py: where a gold line sat in what review put in front of the model, model-free, checked
against the product's own reach text."""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.review.engine import review
from code_intel.review.reach import reach_context
from code_intel.tests.conftest import GitRepo
from eval.review import reach_shown

pytestmark = pytest.mark.measuring

# _add sits far above total, so the diff's 3 context lines do not show it; checkout is 400 lines long, so its block is
# cut after about 100 of them.
CART = "def _add(items):\n    return sum(items)\n" + "\n\nLIMIT = 1\n" * 4 + "\n\ndef total(items):\n    return _add(items)\n"
CART_HEAD = CART.replace("    return _add(items)\n", "    if not items:\n        return None\n    return _add(items)\n")
API = "from shop.cart import total\n\n\ndef checkout(items):\n    n = total(items) + 1\n" + "    n += 1\n" * 400 + "    return n\n"


@pytest.fixture(scope="module")
def shop(tmp_path_factory):
    """``total`` now returns None: the graph's contract-change finding points at its caller ``checkout`` (another
    file), so ``--reach-order facts`` lists checkout, then the callee ``_add``."""
    repo = GitRepo(tmp_path_factory.mktemp("shop"))
    for path, text in (("shop/__init__.py", ""), ("shop/cart.py", CART), ("shop/api.py", API)):
        repo.write(path, text)
    repo.commit("cart")
    repo.write("shop/cart.py", CART_HEAD)
    repo.commit("an empty cart has no total")
    return repo


def run(shop, *extra):
    res = CliRunner().invoke(
        cli,
        [
            "review",
            "HEAD~1..HEAD",
            "--repo",
            str(shop.path),
            "--no-cache",
            "--no-model",
            "--reach",
            "--reach-order",
            "facts",
            "--format",
            "json",
            *extra,
        ],
    )
    assert res.exit_code == 0, res.stderr
    return json.loads(res.stdout)


def diff(shop) -> str:
    return shop.git("diff", "--no-color", "--no-ext-diff", "-U3", "-M", "HEAD~1", "HEAD")


@pytest.fixture(scope="module")
def full(shop):
    return run(shop, "--reach-tokens", "10000000")


@pytest.fixture(scope="module")
def budget(full) -> int:
    """Room for checkout alone."""
    return reach_shown.needs_tokens(reach_shown.split_blocks(full["reach"]))[0]


@pytest.fixture(scope="module")
def arm(shop, budget):
    return run(shop, "--reach-tokens", str(budget))


def test_the_budget_each_block_needs_is_the_one_the_product_shows_it_at(shop, full):
    listed = reach_shown.split_blocks(full["reach"])
    assert [reach_shown.parse_block(b)["symbol"] for b in listed] == ["checkout", "_add"]
    needs = reach_shown.needs_tokens(listed)
    report = review(shop.path, "HEAD~1..HEAD")
    from code_intel.review.slices import fact_rank

    rank = fact_rank(report)
    for i, tokens in enumerate(needs):  # at the budget it needs the block shows; one token less it does not
        assert len(reach_shown.split_blocks(reach_context(report.context, tokens, rank=rank))) == i + 1
        assert len(reach_shown.split_blocks(reach_context(report.context, tokens - 1, rank=rank))) == i
    assert needs[0] < needs[1]


def test_the_manifest_lists_every_reached_block_and_which_the_model_got(shop, full, budget, arm):
    man = reach_shown.manifest([arm, arm], full, diff(shop), budget)
    assert (man["order"], man["replay_ok"], man["draws_agree"], man["listed"], man["shown"]) == ("facts", True, True, 2, 1)
    checkout, add = man["blocks"]
    assert (checkout["symbol"], checkout["path"], checkout["start"], checkout["end"], checkout["shown"]) == (
        "checkout",
        "shop/api.py",
        4,
        406,
        True,
    )
    assert checkout["shown_to"] < 300 < checkout["end"]  # cut after its share (about 200 of these short lines)
    assert (add["symbol"], add["start"], add["shown"], add["needs_tokens"] > budget) == ("_add", 1, False, True)
    assert man["diff"] == [{"path": "shop/cart.py", "start": 15, "end": 20}]  # 3 context lines, 2 added, 1 kept
    keys = {"rank", "symbol", "kind", "hop", "direction", "via", "path", "start", "shown_to", "end", "shown", "needs_tokens"}
    assert {k for b in man["blocks"] for k in b} == keys  # spans only: no code leaves the change's machine


@pytest.mark.parametrize(
    ("gold", "place"),
    [
        ({"path": "shop/cart.py", "start": 18, "end": 19}, "diff"),  # the change itself
        ({"path": "shop/api.py", "line": 5}, "fact"),  # the contract-change fact names the call to total
        ({"path": "shop/api.py", "line": 10}, "reach"),  # in checkout's block
        ({"gold": ["fix", "shop/api.py", 300, 302]}, "cut-in-symbol"),  # checkout's lines past its cut
        ({"path": "shop/cart.py", "line": 2}, "reached"),  # _add: reached, past the budget
        ({"path": "shop/other.py", "line": 1}, "absent"),
    ],
)
def test_each_gold_item_gets_the_first_place_that_held_it(shop, full, budget, arm, gold, place):
    man = reach_shown.manifest([arm], full, diff(shop), budget)
    out = reach_shown.where(man, gold | {"id": "g"})
    assert out["where"] == place and out["id"] == "g"
    if place == "reached":
        assert out["places"]["reached"]["symbol"] == "_add" and out["places"]["reached"]["needs_tokens"] > budget


def test_a_fact_on_a_gold_line_counts_and_a_draw_with_other_context_is_flagged():
    reach = "head\n\n#### hop 1, caller of `a`: `b` (function) at x.py:1-2\n    1 | def b():\n    2 |     a()\n"
    arm = {"reach": reach, "facts": [{"id": "f1", "kind": "caller", "path": "y.py", "line": 7}], "stats": {}}
    man = reach_shown.manifest([arm, arm | {"facts": []}], None, None, 8_000)
    assert (man["order"], man["replay_ok"], man["draws_agree"], man["shown"]) == ("nearest", None, False, 1)
    assert reach_shown.where(man, {"path": "y.py", "start": 6, "end": 8})["where"] == "fact"
    assert reach_shown.where(man, {"path": "x.py", "line": 2})["where"] == "reach"


def test_without_the_arms_reach_text_the_shown_blocks_are_replayed_from_the_full_run(shop, full):
    arm = {k: v for k, v in run(shop).items() if k != "reach"}  # an arm run without --reach
    man = reach_shown.manifest([arm], full, None, 8_000)
    assert (man["reach_recorded"], man["replay_ok"], man["shown"], man["diff"]) == (False, None, 2, None)


def test_diff_spans_read_the_head_side_of_each_hunk():
    text = (
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1,3 +1,4 @@\n x\n+y\n z\n w\n"
        "diff --git a/gone.py b/gone.py\n--- a/gone.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-x\n"
        "diff --git a/new.py b/new.py\n--- /dev/null\n+++ b/new.py\n@@ -0,0 +1 @@\n+x\n"
    )
    assert reach_shown.diff_spans(text) == [{"path": "a.py", "start": 1, "end": 4}, {"path": "new.py", "start": 1, "end": 1}]


def test_the_two_steps_run_from_the_command_line(shop, full, tmp_path):
    files = {"arm.json": run(shop), "full.json": full}
    for name, data in files.items():
        (tmp_path / name).write_text(json.dumps(data))
    (tmp_path / "change.diff").write_text(diff(shop))
    (tmp_path / "gold.jsonl").write_text(json.dumps({"id": "g", "path": "shop/cart.py", "line": 2}) + "\n")
    p = {name: str(tmp_path / name) for name in ("arm.json", "full.json", "change.diff", "gold.jsonl", "m.json", "w.jsonl")}
    assert (
        reach_shown.main(["manifest", "--arm", p["arm.json"], "--full", p["full.json"], "--diff", p["change.diff"], "--out", p["m.json"]])
        == 0
    )
    assert reach_shown.main(["where", "--manifest", p["m.json"], "--gold", p["gold.jsonl"], "--out", p["w.jsonl"]]) == 0
    (row,) = [json.loads(line) for line in (tmp_path / "w.jsonl").read_text().splitlines()]
    assert (row["where"], json.loads((tmp_path / "m.json").read_text())["replay_ok"]) == ("reach", True)


def test_a_missing_input_names_its_flag_and_out_gets_its_folder(tmp_path, capsys):
    """A wrapper that hands over a path that is not there gets one line naming the flag and path, not a traceback;
    ``--out`` in a folder that does not exist yet is written."""
    (tmp_path / "arm.json").write_text(json.dumps({"findings": []}))
    gone = str(tmp_path / "nowhere" / "change.diff")
    out = tmp_path / "pr7" / "m.json"
    assert reach_shown.main(["manifest", "--arm", str(tmp_path / "arm.json"), "--diff", gone, "--out", str(out)]) == 2
    err = capsys.readouterr().err
    assert f"reach_shown manifest: no such file: --diff: {gone}" in err and "Traceback" not in err and not out.exists()
    assert reach_shown.main(["manifest", "--arm", str(tmp_path / "arm.json"), "--out", str(out)]) == 0
    assert json.loads(out.read_text())["diff"] is None
    assert reach_shown.main(["where", "--manifest", str(out), "--gold", str(tmp_path / "g.jsonl"), "--out", str(tmp_path / "w")]) == 2
    assert "reach_shown where: no such file: --gold: " in capsys.readouterr().err
