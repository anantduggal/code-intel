"""The reach context's sections (``code_intel.review.context_sections``): why the changed lines exist, the files that
usually change with them, and the tests that reach them.

A synthetic shop with dated history. ``shop/cart.py``'s ``total`` was written in January, fixed in February and March,
reformatted in April; ``shop/pricing.py`` changed with it each time; ``CHANGES.rst`` changes with every commit; a
later branch commit couples ``total`` to ``shop/late.py``. Planted: the newest three commits that wrote the changed
hunk, past the formatting one; the true partner with its count; the test of the changed function. Negative controls: the
file that changes with everything ranks below the true partner; files in the diff and tests are never partners;
nothing after the base is read; a folder snapshot has no history; sections with nothing to say change nothing; a
finding in an unnamed file is still dropped.
"""

from __future__ import annotations

import dataclasses
import os
import re
from types import SimpleNamespace

import pytest

from code_intel.review import context_sections as cs
from code_intel.review.cli import _reach
from code_intel.review.engine import review
from code_intel.review.reach import reach_context
from code_intel.review.verify import verify_findings

PYPROJECT = '[project]\nname = "shop"\nversion = "0.1"\n'
PRICING = "TAX = {tax}\n{note}\n\ndef price(item):\n    return item * (1 + TAX)\n"
CHECKOUT = "from shop.cart import total\n\n\ndef checkout(items):\n    return {'due': total(items)}\n"
TEST = "from shop.cart import total\n\n\ndef test_total():\n    assert total([1]) > 0\n"
JAN = "from shop.pricing import price\n\n\ndef total(items):\n    if not items:\n        return 0\n    out=0\n    for item in items:\n        out += price(item)\n    return out\n"


def _cart(empty="0", start="out=0", ret="return out", var="item") -> str:
    text = JAN.replace("return 0\n", f"return {empty}\n").replace("out=0", start).replace("    return out\n", f"    {ret}\n")
    return text.replace("for item in items:", f"for {var} in items:").replace("price(item)", f"price({var})")


@pytest.fixture
def shop(git_repo):
    """The shop's history up to the base, the change under review, and one later commit; returns (repo, base, head)."""
    repo = git_repo("shop")
    changes: list[str] = []

    def commit(subject: str, date: str, changelog: bool = True, **files: str) -> str:
        for path, text in files.items():
            repo.write(path.replace("__", "/").replace("_DOT_", "."), text)
        if changelog:  # every commit of the history notes itself in CHANGES.rst; the change under review does not
            changes.append(subject)
            repo.write("CHANGES.rst", "\n".join(changes) + "\n")
        return repo.commit(subject, date=f"{date}T12:00:00")

    repo.write("pyproject.toml", PYPROJECT)
    repo.write("shop/__init__.py", "")
    repo.write("shop/checkout.py", CHECKOUT)
    repo.write("tests/test_cart.py", TEST)
    repo.write("README.md", "Totals.\n")
    commit("Add the cart total", "2024-01-10", shop__cart_DOT_py=_cart(), shop__pricing_DOT_py=PRICING.format(tax="0.2", note=""))
    commit(
        "Fix rounding in the cart total",
        "2024-02-10",
        shop__cart_DOT_py=_cart(ret="return round(out, 2)"),
        shop__pricing_DOT_py=PRICING.format(tax="0.21", note=""),
    )
    commit(
        "Handle empty carts in total",
        "2024-03-10",
        shop__cart_DOT_py=_cart(empty="0.0", ret="return round(out, 2)"),
        shop__pricing_DOT_py=PRICING.format(tax="0.21", note="# VAT"),
    )
    commit("style: format with black", "2024-04-10", shop__cart_DOT_py=_cart(empty="0.0", start="out = 0", ret="return round(out, 2)"))
    # the docs change together twice, apart from the code
    commit(
        "Tidy the other module",
        "2024-05-10",
        shop__other_DOT_py="X = 1\n",
        README_DOT_md="Totals, documented.\n",
        docs__index_DOT_md="Index.\n",
    )
    base = commit(
        "Tidy the other module again", "2024-06-10", shop__other_DOT_py="X = 2\n", README_DOT_md="Totals!\n", docs__index_DOT_md="Index!\n"
    )
    head = commit(
        "Count in cents in total",
        "2024-07-10",
        changelog=False,  # rewrites total's body: lines 6-10, one hunk
        shop__cart_DOT_py=_cart(empty="0", start="out = 0.0", ret="return round(out * 100) / 100", var="it"),
        README_DOT_md="Totals are in cents.\n",  # and a docs edit, whose history is not asked for
    )
    for month in ("08", "09"):  # after the head: coupled to late.py, which no review of base..head may see
        commit(
            f"Late change {month}",
            f"2024-{month}-10",
            shop__cart_DOT_py=_cart(empty="0", start="out = 0.0", ret=f"return out  # {month}"),
            shop__late_DOT_py=f"Y = {month}\n",
        )
    return repo, base, head


def _report(repo, base, head):
    return review(repo.path, f"{base}..{head}", checks=())


def test_history_names_the_newest_three_commits_that_wrote_the_hunk_past_formatting(shop):
    report = _report(*shop)
    [s] = cs.build(report.context, ("history",))
    assert s.text.startswith("#### Why these lines exist")
    [row] = [ln for ln in s.text.splitlines() if ln.startswith("- `shop/cart.py`")]
    subjects = re.findall(r'"([^"]+)"', row)
    assert subjects == ["Handle empty carts in total", "Fix rounding in the cart total", "Add the cart total"]
    assert "2024-03-10" in row and "black" not in row  # the formatting commit is looked past, never named
    assert "README.md" not in s.text  # docs are not code: no history asked for them
    assert "Late change" not in s.text and s.files == {"shop/cart.py"}


def test_cochange_ranks_the_true_partner_above_the_file_that_changes_with_everything(shop):
    report = _report(*shop)
    [s] = cs.build(report.context, ("cochange",))
    rows = [ln for ln in s.text.splitlines() if ln.startswith("- ")]
    assert re.findall(r"^- `([^`]+)`", s.text, re.M) == ["shop/pricing.py", "CHANGES.rst"]
    assert "changed together 3 times" in rows[0] and "most with `shop/cart.py`" in rows[0] and "last 2024-03-10" in rows[0]
    assert s.files == {"shop/pricing.py", "CHANGES.rst"}
    assert "late.py" not in s.text and "tests/" not in s.text  # nothing after the base; tests are not partners
    assert "docs/index.md" not in s.text  # it changes with README.md (in the change), but README.md is not code


def test_a_file_in_the_change_is_never_a_partner(shop):
    repo, base, _ = shop
    repo.git("checkout", "-q", base)
    repo.write("shop/cart.py", _cart(empty="0", start="out = 0.0"))
    repo.write("shop/pricing.py", PRICING.format(tax="0.22", note="# VAT"))
    head = repo.commit("Raise the tax with the total", date="2024-07-11T12:00:00")
    [s] = cs.build(_report(repo, base, head).context, ("cochange",))
    assert "shop/pricing.py" not in s.text and "`CHANGES.rst`" in s.text


def test_tests_names_the_tests_that_reach_each_changed_function(shop):
    report = _report(*shop)
    [s] = cs.build(report.context, ("tests",))
    assert "- `total` (shop/cart.py): tests/test_cart.py::test_total" in s.text
    assert s.files == {"tests/test_cart.py"}


def test_a_folder_snapshot_has_no_history_sections(shop):
    ctx = _report(*shop).context
    folder = dataclasses.replace(ctx, base=dataclasses.replace(ctx.base, repo=None))
    assert [s.text for s in cs.build(folder, ("history", "cochange"))] == ["", ""]


def _code(text: str) -> set[str]:
    return set(re.findall(r"^#### hop .*$", text, re.M))


def test_sections_go_first_in_one_budget_and_a_larger_budget_shows_no_less_code(shop):
    ctx = _report(*shop).context
    plain = reach_context(ctx, 8_000)
    assert plain and reach_context(ctx, 8_000, sections=[cs.Section("history")]) == plain  # nothing to say: unchanged
    sections = cs.build(ctx, cs.SECTIONS)
    full = reach_context(ctx, 8_000, sections=sections)
    assert full.index("#### Why these lines exist") < full.index("#### Files outside") < full.index("#### Tests that")
    assert full.index("#### Tests that") < full.index("#### hop") and "Before the code: history, cochange, tests." in full
    assert _code(full) == _code(plain)
    seen, squeezed = set(), False
    for tokens in range(100, 1_200, 20):
        text = reach_context(ctx, tokens, sections=sections)
        assert seen <= _code(text)  # a larger budget never shows less code
        seen = _code(text)
        squeezed |= all(s.shown for s in sections if s.text) and 0 < len(seen) < len(_code(plain))
    assert squeezed  # some budget holds every section and cuts code, never the reverse


def test_parse_orders_the_names_and_refuses_an_unknown_one():
    assert cs.parse(" tests,history ") == ("history", "tests") and cs.parse("") == ()
    with pytest.raises(ValueError, match="unknown section blame"):
        cs.parse("history,blame")


def test_verify_places_a_finding_in_a_file_the_sections_named_and_nowhere_else(shop):
    report = _report(*shop)
    findings = [
        {"path": "shop/pricing.py", "title": "also update the pricing module"},
        {"path": "shop/pricing.py", "line": 1, "title": "the tax rate must change with the total"},
        {"path": "tests/test_cart.py", "line": 5, "title": "this assertion no longer holds"},
        {"path": "shop/other.py", "line": 1, "title": "unrelated"},
    ]
    before = verify_findings(findings, report)
    assert {r["path"]: r["verify"]["reason"] for r in before["kept"]} == {"tests/test_cart.py": "in a test that names changed `total`"}
    _reach(report, 8_000, sections=("cochange", "tests"))
    assert report.stats["context_sections"]["files"] == {
        "CHANGES.rst": "co-change",
        "shop/pricing.py": "co-change",
        "tests/test_cart.py": "tests",
    }
    after = verify_findings(findings, report)
    kept = {(r["path"], r.get("line")): r["verify"]["reason"] for r in after["kept"]}
    assert kept == {
        ("shop/pricing.py", None): "in a file the review's context named (co-change)",  # "it should change too"
        ("tests/test_cart.py", 5): "in a file the review's context named (tests)",
    }
    # a line in a partner is a guess: the sections showed its name, not its code; an unnamed file is never placed
    assert sorted((r["path"], r.get("line")) for r in after["dropped"]) == [("shop/other.py", 1), ("shop/pricing.py", 1)]


def test_a_section_that_does_not_fit_is_named_and_the_code_is_not_called_cut(shop):
    ctx = _report(*shop).context
    plain = reach_context(ctx, 8_000)
    assert "did not fit" not in plain
    huge = cs.Section("history", text="#### Why these lines exist\n" + "- a commit\n" * 5_000)
    text = reach_context(ctx, 8_000, sections=[huge])
    assert not huge.shown and text.split("\n\n", 1)[1] == plain.split("\n\n", 1)[1]  # the same code, all of it
    assert "history did not fit." in text and "the rest did not fit" not in text


def test_sections_and_a_rank_work_together(shop):
    ctx = _report(*shop).context
    plain = reach_context(ctx, 8_000)
    assert _code(plain) and plain.index("of `total`: `price`") < plain.index("of `total`: `checkout`")  # nearest: callee first
    sections = cs.build(ctx, cs.SECTIONS)
    text = reach_context(ctx, 8_000, sections=sections, rank=lambda r: (0 if r.sid.endswith(":checkout:Function") else 1,))
    assert text.index("#### Tests that") < text.index("#### hop")  # the sections still go first
    assert text.index("of `total`: `checkout`") < text.index("of `total`: `price`")  # then the code in rank's order
    assert "the symbols graph findings point at first" in text and "Before the code: history, cochange, tests." in text


def test_a_slow_clock_blames_the_same_hunks_and_writes_the_same_history(shop, monkeypatch):
    report = _report(*shop)
    [plain] = cs.build(report.context, ("history",))
    now = [0.0]

    def slow() -> float:  # a loaded machine: every look at the clock, eleven seconds later
        now[0] += 11.0
        return now[0]

    monkeypatch.setattr(cs, "time", SimpleNamespace(monotonic=slow))  # this module's clock only
    [slowed] = cs.build(report.context, ("history",))
    assert plain.text.startswith("#### Why these lines exist") and slowed.text == plain.text and slowed.files == plain.files


def test_only_the_history_guard_stops_the_blame_early_and_it_says_so(shop, monkeypatch, caplog):
    report = _report(*shop)
    now = [0.0]

    def stuck() -> float:
        now[0] += cs.HISTORY_GUARD_SECONDS + 1
        return now[0]

    monkeypatch.setattr(cs, "time", SimpleNamespace(monotonic=stuck))
    with caplog.at_level("WARNING", logger=cs.__name__):
        [s] = cs.build(report.context, ("history",))
    assert s.text == "" and "safety guard stopped the blame" in caplog.text


_TIE = """
from code_intel.review.context_sections import _partners
code = {f"shop/m{k}.py" for k in range(6)}
commits = [("2026-01-02", {"docs/notes.md", *code}), ("2026-01-01", {"docs/notes.md", *code})]
print(_partners(commits, code, code)[0].with_most)
"""


def test_a_co_change_partner_names_the_same_changed_file_under_any_hash_seed():
    """Six changed files tie as the partner's most frequent companion: the row names the first by path, whatever the
    interpreter's hash seed (a set's order follows the seed)."""
    import subprocess
    import sys

    seen = set()
    for seed in range(8):
        env = {**os.environ, "PYTHONHASHSEED": str(seed)}
        out = subprocess.run([sys.executable, "-c", _TIE], env=env, capture_output=True, text=True, check=True)
        seen.add(out.stdout.strip())
    assert seen == {"shop/m0.py"}
