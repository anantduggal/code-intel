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
