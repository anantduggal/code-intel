"""The review's facts about what a change did inside the code it edits (code_intel.review.body_facts): off unless
``CODE_INTEL_REVIEW_IN_SYMBOL=1``; on, they reach the report's facts, its findings and the evidence block."""

from __future__ import annotations

import pytest

from code_intel.review.engine import review
from code_intel.review.facts import evidence_block

CART = "def total(items):\n    return sum(items)\n"
CART_HEAD = "def total(items):\n    if not items:\n        return None\n    return sum(items)\n"


@pytest.fixture
def shop(git_repo):
    """``total`` now returns None for an empty cart: a return the base never gave (``return_changed``, line 3)."""
    repo = git_repo("shop")
    repo.write("shop/__init__.py", "")
    repo.write("shop/cart.py", CART)
    repo.commit("cart")
    repo.write("shop/cart.py", CART_HEAD)
    repo.commit("an empty cart has no total")
    return repo


def test_off_by_default_the_review_has_no_in_symbol_fact_or_finding(shop, monkeypatch):
    monkeypatch.delenv("CODE_INTEL_REVIEW_IN_SYMBOL", raising=False)
    report = review(shop.path, "HEAD~1..HEAD")
    assert [f for f in report.facts if f.kind == "body"] == []
    assert [f.rule for f in report.findings if f.rule.startswith("in-symbol-")] == []
    assert "INSIDE THE CHANGED CODE" not in evidence_block(report)


def test_on_the_fact_reaches_the_facts_the_findings_and_the_evidence_block(shop, monkeypatch):
    monkeypatch.setenv("CODE_INTEL_REVIEW_IN_SYMBOL", "1")
    report = review(shop.path, "HEAD~1..HEAD")
    assert [(f.path, f.line) for f in report.facts if f.kind == "body"] == [("shop/cart.py", 3)]
    assert [f.rule for f in report.findings if f.rule.startswith("in-symbol-")] == ["in-symbol-return-changed"]
    block = evidence_block(report)
    assert "INSIDE THE CHANGED CODE" in block
    assert "shop/cart.py:3" in block
