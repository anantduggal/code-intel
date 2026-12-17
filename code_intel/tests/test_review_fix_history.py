"""``readds-fixed-code``: a change that re-adds code an earlier code fix removed.

Each positive case pairs with a negative control that must stay silent: a removal that was not a fix, a fix to docs,
lines that never existed before, a test file, a single line, and text the file still holds at the base.
"""

from __future__ import annotations

import subprocess

import pytest

from code_intel.review.checks import ALL_CHECKS
from code_intel.review.engine import review
from code_intel.review.fix_history import RULE, _count, check_readds_fixed_code
from code_intel.tests import test_review_checks as base

CHECKS = (*ALL_CHECKS, check_readds_fixed_code)
ANCHOR = "    if percent > 0:\n"
BUGGY = "    rate_from_percent = percent / 100.0\n    total = total - total * rate_from_percent\n"


@pytest.fixture
def shop(git_repo):
    repo = git_repo("shop")
    for path, text in (
        ("pyproject.toml", base.PYPROJECT),
        ("shop/__init__.py", base.INIT),
        ("shop/pricing.py", base.PRICING),
        ("shop/orders.py", base.ORDERS),
        ("tests/test_orders.py", base.TESTS),
    ):
        repo.write(path, text)
    repo.commit("shop")
    return repo


def _commit(repo, path: str, old: str, new: str, message: str) -> str:
    """Replace *old* by *new* in *path* and commit it with *message*: the commit's sha."""
    p = repo.path / path
    text = p.read_text()
    assert old in text, old
    p.write_text(text.replace(old, new, 1))
    for args in (["add", "-A"], ["commit", "-q", "-m", message]):
        subprocess.run(["git", *args], cwd=repo.path, check=True, capture_output=True)
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo.path, check=True, capture_output=True, text=True).stdout.strip()


def _found(repo):
    report = review(repo.path, "HEAD~1..HEAD", checks=CHECKS)
    return [f for f in report.findings if f.rule == RULE]


def _history(repo, removal_message: str, lines: str = BUGGY, path: str = "shop/pricing.py") -> str:
    """The lines added by a plain commit, then removed by a commit with *removal_message*: that commit's sha."""
    _commit(repo, path, ANCHOR, lines + ANCHOR, "Apply the discount rate up front")
    return _commit(repo, path, lines + ANCHOR, ANCHOR, removal_message)


def test_re_adding_lines_a_code_fix_removed_cites_the_fix(shop):
    fix = _history(shop, "Fix double discount on carts (#7)")
    _commit(shop, "shop/pricing.py", ANCHOR, BUGGY + ANCHOR, "Simplify the discount")
    [f] = _found(shop)
    assert (f.severity, f.path, f.side) == ("warning", "shop/pricing.py", "RIGHT")
    assert f.facts["commit"] == fix and f.facts["refs"] == ["7"]
    assert "Fix double discount on carts" in f.title
    assert sorted(e.snippet for e in f.evidence) == sorted(line.strip() for line in BUGGY.splitlines())
    head = (shop.path / "shop/pricing.py").read_text().splitlines()
    assert f.line is not None and head[f.line - 1].strip() in BUGGY


@pytest.mark.parametrize("message", ["Refactor the discount code", "Fix typo in docs for the discount"])
def test_lines_removed_by_a_refactor_or_a_docs_fix_are_quiet(shop, message):
    _history(shop, message)
    _commit(shop, "shop/pricing.py", ANCHOR, BUGGY + ANCHOR, "Simplify the discount")
    assert _found(shop) == []


def test_new_lines_a_test_file_and_a_single_line_are_quiet(shop):
    _history(shop, "Fix double discount on carts (#7)")
    new = "    discount_capped_at = min(percent, 90)\n    percent = discount_capped_at\n"
    _commit(shop, "shop/pricing.py", ANCHOR, new + ANCHOR, "Cap the discount")
    assert _found(shop) == []
    one = BUGGY.splitlines(keepends=True)[0]
    _commit(shop, "shop/pricing.py", ANCHOR, one + ANCHOR, "Keep the rate")
    assert _found(shop) == []


def test_lines_re_added_in_a_test_file_are_quiet(shop):
    tests = "tests/test_orders.py"
    text = (shop.path / tests).read_text()
    anchor = text.splitlines(keepends=True)[0]
    lines = "rate_from_percent = 10 / 100.0\nexpected_total = 100 - 100 * rate_from_percent\n"
    _commit(shop, tests, anchor, lines + anchor, "Add expectations")
    _commit(shop, tests, lines + anchor, anchor, "Fix flaky expectation (#9)")
    _commit(shop, tests, anchor, lines + anchor, "Restore expectations")
    assert _found(shop) == []


def test_text_the_file_still_holds_at_the_base_is_not_a_re_add(shop):
    _history(shop, "Fix double discount on carts (#7)")
    _commit(shop, "shop/pricing.py", "def round_price(value):\n", "def round_price(value):\n" + BUGGY, "Copy the rate")
    _commit(shop, "shop/pricing.py", ANCHOR, BUGGY + ANCHOR, "Simplify the discount")
    assert _found(shop) == []


def test_a_file_that_is_not_utf8_is_counted_not_crashed_on(shop):
    path = shop.path / "shop/legacy.py"
    path.write_bytes(b"# caf\xe9\nrate_from_percent = 10 / 100.0\n")
    for args in (["add", "-A"], ["commit", "-q", "-m", "legacy"]):
        subprocess.run(["git", *args], cwd=shop.path, check=True, capture_output=True)
    assert _count(shop.path, "HEAD", "shop/legacy.py", "rate_from_percent = 10 / 100.0") == 1
    assert _count(shop.path, "HEAD", "shop/missing.py", "anything") == 0


def test_a_fix_across_two_files_gives_each_file_its_own_finding(shop):
    other = "    discount_basis_points = percent * 100\n    total = total - total * discount_basis_points / 10000\n"
    _commit(shop, "shop/pricing.py", ANCHOR, BUGGY + ANCHOR, "Apply the discount rate up front")
    orders = (shop.path / "shop/orders.py").read_text()
    o_anchor = orders.splitlines(keepends=True)[0]
    _commit(shop, "shop/orders.py", o_anchor, o_anchor + other.replace("    ", "", 2), "Discount in orders")
    p = shop.path / "shop/pricing.py"
    p.write_text(p.read_text().replace(BUGGY + ANCHOR, ANCHOR, 1))
    o = shop.path / "shop/orders.py"
    o.write_text(o.read_text().replace(o_anchor + other.replace("    ", "", 2), o_anchor, 1))
    for args in (["add", "-A"], ["commit", "-q", "-m", "Fix double discount (#3)"]):
        subprocess.run(["git", *args], cwd=shop.path, check=True, capture_output=True)
    p.write_text(p.read_text().replace(ANCHOR, BUGGY + ANCHOR, 1))
    o.write_text(o.read_text().replace(o_anchor, o_anchor + other.replace("    ", "", 2), 1))
    for args in (["add", "-A"], ["commit", "-q", "-m", "Bring the discounts back"]):
        subprocess.run(["git", *args], cwd=shop.path, check=True, capture_output=True)
    found = {f.path: f for f in _found(shop)}
    assert set(found) == {"shop/pricing.py", "shop/orders.py"}
    for path, f in found.items():
        head = (shop.path / path).read_text().splitlines()
        assert all(e.path == path and head[e.line - 1].strip() == e.snippet for e in f.evidence if e.line)
        assert f.line is not None and head[f.line - 1].strip() in {e.snippet for e in f.evidence}


def test_re_landing_a_reverted_fix_is_quiet(shop):
    guard = "    percent_checked = max(0, min(percent, 100))\n    percent = percent_checked\n"
    _commit(shop, "shop/pricing.py", ANCHOR, guard + ANCHOR, "Fix discounts over 100 percent (#4)")
    _commit(shop, "shop/pricing.py", guard + ANCHOR, ANCHOR, 'Revert "Fix discounts over 100 percent (#4)"')
    _commit(shop, "shop/pricing.py", ANCHOR, guard + ANCHOR, "Re-land the discount check")
    assert _found(shop) == []


def test_git_errors_and_timeouts_skip_the_line_and_never_fail_the_review(shop, monkeypatch):
    from code_intel.review import fix_history

    _history(shop, "Fix double discount on carts (#7)")
    _commit(shop, "shop/pricing.py", ANCHOR, BUGGY + ANCHOR, "Simplify the discount")

    def slow(*_a, **_k):
        raise subprocess.TimeoutExpired("git", fix_history.SEARCH_TIMEOUT)

    monkeypatch.setattr(fix_history, "git", slow)
    assert _found(shop) == []


def test_lines_too_long_or_holding_nul_and_lock_files_and_binaries_are_not_searched():
    from code_intel.review.fix_history import MAX_CHARS, _distinctive, _source

    assert _distinctive("total = total - total * rate_from_percent")
    assert not _distinctive("x" * (MAX_CHARS + 1)) and not _distinctive("value = compute(a)\x00 + rest_of_line")
    assert _source("shop/pricing.py") and _source("config/settings.yaml")
    assert not any(
        _source(p) for p in ("package-lock.json", "go.sum", "web/pnpm-lock.yaml", "model.bin", "tests/test_x.py", "static/admin/forms.css")
    )


def test_files_that_existed_are_searched_before_new_files(shop, monkeypatch):
    from code_intel.review import fix_history

    _history(shop, "Fix double discount on carts (#7)")
    (shop.path / "shop/report.py").write_text(
        "def summarize_quarterly_revenue_by_region(rows):\n    return sorted_by_region_and_quarter(rows)\n"
    )
    p = shop.path / "shop/pricing.py"
    p.write_text(p.read_text().replace(ANCHOR, BUGGY + ANCHOR, 1))
    for args in (["add", "-A"], ["commit", "-q", "-m", "Report and discount"]):
        subprocess.run(["git", *args], cwd=shop.path, check=True, capture_output=True)
    monkeypatch.setattr(fix_history, "MAX_SEARCHES", 1)
    [f] = _found(shop)
    assert f.path == "shop/pricing.py"
