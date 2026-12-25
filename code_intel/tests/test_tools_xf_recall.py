"""tools/xf_recall.py: where a fix lands outside the reviewed change, whether the review's evidence names it, and how
the graph reaches it. A planted shop package: the reviewed change edits `total`; the fix then edits a caller of it
(reached by a caller hop), a module-level line of a file that changes with it (co-change), a function that reads the
same environment key (config key), an unrelated function (the control) and a test. A hunk in the reviewed file is not
a cross-file target."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

from code_intel.tests.conftest import GitRepo

pytestmark = pytest.mark.measuring

_SPEC = importlib.util.spec_from_file_location("xf_recall", Path(__file__).parents[2] / "tools" / "xf_recall.py")
assert _SPEC is not None and _SPEC.loader is not None
xf = importlib.util.module_from_spec(_SPEC)
sys.modules["xf_recall"] = xf
_SPEC.loader.exec_module(xf)

FILES = {
    "pyproject.toml": '[project]\nname = "shop"\nversion = "0"\n',
    "shop/__init__.py": "",
    "shop/models.py": (
        "import os\n\nfrom shop.rates import DEFAULT_RATE\n\n\n"
        "def total(items):\n"
        '    rate = float(os.environ.get("SHOP_TAX_RATE", "0.2"))\n'
        "    return sum(items) * (1 + rate)\n\n\n"
        "def describe(items):\n"
        '    return f"{len(items)} items"\n'
    ),
    "shop/pricing.py": "from shop.models import total\n\n\ndef price(items):\n    return round(total(items), 2)\n",
    "shop/settings_reader.py": 'import os\n\n\ndef tax_rate():\n    return os.environ.get("SHOP_TAX_RATE", "0.2")\n',
    "shop/legacy.py": "LEGACY_ROUNDING = 2\n\n\ndef legacy_total(items):\n    return sum(items)\n",
    "shop/report.py": 'def unrelated():\n    return "report"\n',
    "shop/rates.py": 'DEFAULT_RATE = "0.2"\n',
    "tests/test_pricing.py": "from shop.pricing import price\n\n\ndef test_price():\n    assert price([1, 2]) > 3\n",
}


def _edit(repo, path: str, old: str, new: str) -> None:
    p = repo.path / path
    text = p.read_text()
    assert old in text, old
    p.write_text(text.replace(old, new, 1))


@pytest.fixture(scope="module")
def case(tmp_path_factory):
    repo = GitRepo(tmp_path_factory.mktemp("shop"))
    for path, text in FILES.items():
        repo.write(path, text)
    repo.commit("shop")
    # models.py and legacy.py change together three times in all (with the first commit): coupled by co-change
    for n, (models, legacy) in enumerate(
        [(('items"', 'items (1)"'), ("sum(items)", "sum(items) + 0")), (("(1)", "(2)"), ("+ 0", "+ 0 * 1"))]
    ):
        _edit(repo, "shop/models.py", *models)
        _edit(repo, "shop/legacy.py", *legacy)
        repo.commit(f"models and legacy, {n}")
    base = repo.git("rev-parse", "HEAD").strip()
    _edit(repo, "shop/models.py", '"0.2"', '"0.25"')  # the reviewed change
    head = repo.commit("total: a new default rate")
    _edit(repo, "shop/pricing.py", "2)", "3)")
    _edit(repo, "shop/legacy.py", "LEGACY_ROUNDING = 2", "LEGACY_ROUNDING = 3")
    _edit(repo, "shop/settings_reader.py", '"0.2"', '"0.25"')
    _edit(repo, "shop/report.py", '"report"', '"a report"')
    _edit(repo, "shop/rates.py", '"0.2"', '"0.25"')  # a module the changed file imports: a module-level line
    _edit(repo, "tests/test_pricing.py", "> 3", "> 3.5")
    _edit(repo, "shop/models.py", "items (2)", "items (3)")  # in the reviewed file: not a cross-file target
    fix = repo.commit("fix: rounding and rates")
    return {"id": "planted", "repo": str(repo.path), "base": base, "head": head, "fix": fix}


@pytest.fixture(scope="module")
def row(case, tmp_path_factory) -> dict:
    """The one case, run once: each test reads another part of what it says."""
    return xf.run_case(case, tmp_path_factory.mktemp("cache"))


def _by_target(row) -> dict[tuple[str, str | None], dict]:
    return {(t["detail"]["file"], t["detail"]["qual"]): t for t in row["targets"]}


def test_each_cross_file_place_the_fix_touches_is_a_target_and_the_reviewed_file_is_not(row):
    assert row["status"] == "ok"
    assert set(_by_target(row)) == {
        ("shop/pricing.py", "price"),
        ("shop/legacy.py", None),  # a module-level line: file level
        ("shop/settings_reader.py", "tax_rate"),
        ("shop/report.py", "unrelated"),
        ("shop/rates.py", None),
        ("tests/test_pricing.py", "test_price"),
    }
    assert row["same_file_hunks"] == 1
    assert [t["test"] for t in row["targets"] if t["detail"]["file"].startswith("tests/")] == [True]


def test_a_caller_of_the_changed_code_is_one_caller_hop_away_and_the_evidence_names_it(row):
    price = _by_target(row)[("shop/pricing.py", "price")]
    assert (price["b_hops"], price["b_path"]) == (1, ["caller"])
    assert price["b_by_type"]["caller"] == 1 and price["b_by_type"]["call"] is None
    assert (price["b_ref_hops"], price["b_ref_path"]) == (1, ["caller"])  # a walk over the review index finds it too
    assert price["a_file_named"] and price["a_symbol_named"]
    assert {(s["section"], s["fact_kind"], s["level"]) for s in price["c_sections"]} == {("graph", "caller", "symbol")}


@pytest.mark.parametrize(
    ("target", "hop"),
    [(("shop/legacy.py", None), "co_change"), (("shop/settings_reader.py", "tax_rate"), "config_key")],
)
def test_links_the_graph_does_not_store_are_hops_of_their_own(row, target, hop):
    t = _by_target(row)[target]
    assert t["b_by_type"][hop] == 1 and (t["b_hops"], t["b_path"]) == (1, [hop])
    assert not t["a_file_named"]  # the evidence block lists callers and callees, not these links


def test_a_module_the_changed_file_imports_is_reached_through_its_file_and_the_import(row):
    # total -> models.py (it defines total) -> DEFAULT_RATE (models.py imports it) -> rates.py (it defines it)
    t = _by_target(row)[("shop/rates.py", None)]
    assert t["found_at_head"] and t["b_hops"] is not None and "import" in t["b_path"]
    assert t["b_by_type"]["import"] is None  # imports alone never leave the changed function
    assert t["b_ref_hops"] is None  # nor do the index's reference edges: the file is reached through containment


def test_each_reach_carries_the_size_of_the_neighbourhood_it_was_found_in(row):
    near, by_target = row["within"], _by_target(row)
    assert row["starts"] == 1 and set(near) == {"all", "ref", *xf.HOP_TYPES}
    assert near["caller"] == [1, 2, 2]  # total <- price <- test_price, and nothing calls the test
    assert all(a >= r for a, r in zip(near["all"], near["ref"], strict=True))
    price = by_target[("shop/pricing.py", "price")]
    assert (price["b_within"], price["b_ref_within"]) == (near["all"][0], near["ref"][0])
    assert by_target[("shop/report.py", "unrelated")]["b_within"] is None


def test_an_unrelated_function_is_unreachable_and_unnamed(row):
    t = _by_target(row)[("shop/report.py", "unrelated")]
    assert t["b_hops"] is None and set(t["b_by_type"].values()) == {None}
    assert not (t["a_file_named"] or t["a_symbol_named"] or t["c_sections"])


def test_counts_only_rows_carry_no_names_and_the_summary_counts_the_non_test_targets(case, tmp_path):
    cases = tmp_path / "cases.jsonl"
    cases.write_text(json.dumps(case) + "\n")
    out, summary = tmp_path / "out.jsonl", tmp_path / "summary.json"
    xf.main([str(cases), str(out), "--cache", str(tmp_path / "cache"), "--counts-only", "--summary", str(summary)])
    text = out.read_text()
    assert "shop/" not in text and "price" not in text and '"detail"' not in text
    assert '"within"' in text and '"b_within"' in text  # neighbourhood sizes are counts: they stay
    s = json.loads(summary.read_text())
    assert (s["cases_ok"], s["primary"]["n"], s["test_targets"]["n"]) == (1, 5, 1)
    assert s["primary"]["b_hops"]["1"] == 3 and s["primary"]["b_hops"]["none"] == 1
    assert s["primary"]["a_file_named"] == 1
    assert s["primary"]["b_by_type_hops"]["caller"]["1"] == 1 and s["primary"]["b_by_type_hops"]["co_change"]["1"] == 1
    assert s["within_cases"] == 1 and s["within_median"]["caller"] == [1, 2, 2]


class _Star:
    """Twenty starts, each one call from the goal: every start ends an equally short path."""

    def neighbors(self, node: str, hop: str) -> list[str]:
        return ["goal"] if hop == "call" and node.startswith("s") else []


def test_equally_short_paths_break_ties_the_same_way_in_every_process():
    starts = {f"s{i:02}" for i in range(20)}  # a set: its order changes with the hash seed, the answer must not
    assert xf.shortest(_Star(), starts, {"goal"}, ("caller", "call")) == (1, ["call"], ["s00", "goal"])


def test_a_failing_case_is_reported_not_raised(tmp_path):
    row = xf.run_case({"id": "x", "repo": str(tmp_path), "base": "a", "head": "b", "fix": "c"}, None)
    assert row["id"] == "x" and row["status"].startswith("error: ")


def test_fix_hunks_read_the_old_side_of_each_file():
    diff = (
        "diff --git a/shop/a.py b/shop/a.py\n--- a/shop/a.py\n+++ b/shop/a.py\n@@ -4,2 +4,3 @@ def f():\n"
        "diff --git a/shop/new.py b/shop/new.py\nnew file mode 100644\n--- /dev/null\n+++ b/shop/new.py\n@@ -0,0 +1,2 @@\n"
        "diff --git a/shop/b.py b/shop/b.py\n--- a/shop/b.py\n+++ b/shop/b.py\n@@ -9,0 +10 @@ def g():\n"
    )
    assert xf.fix_hunks(diff) == [
        xf.Hunk("shop/a.py", 4, 2),
        xf.Hunk("shop/new.py", 0, 0, added_file=True),
        xf.Hunk("shop/b.py", 9, 0),  # a pure insertion after line 9
    ]


def test_a_hunk_maps_to_the_innermost_def_that_holds_it():
    source = "class Cart:\n    def add(self):\n        def inner():\n            return 1\n        return inner\n\nX = 1\n"
    hunks = [xf.Hunk("shop/cart.py", 4, 1), xf.Hunk("shop/cart.py", 5, 1), xf.Hunk("shop/cart.py", 7, 1)]
    assert xf.targets_of(hunks, lambda _p: source) == [
        xf.Target("shop/cart.py", "Cart.add.inner"),
        xf.Target("shop/cart.py", "Cart.add"),
        xf.Target("shop/cart.py", None),
    ]
