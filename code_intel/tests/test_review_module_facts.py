"""The review's facts about module statements (code_intel.review.body_facts.MODULE_KINDS): off unless
``CODE_INTEL_REVIEW_MODULE_FACTS=1``, independent of ``CODE_INTEL_REVIEW_IN_SYMBOL``; on, each is stated with the
files that import the module."""

from __future__ import annotations

import pytest

from code_intel.review.engine import review
from code_intel.review.facts import evidence_block

SETTINGS = "import logging\n\nTIMEOUT = 30\n\n\ndef get(x):\n    if x is None:\n        raise ValueError\n    return x\n"
SETTINGS_HEAD = "import logging\n\nTIMEOUT = 30\nlogging.basicConfig(level=logging.DEBUG)\n\n\ndef get(x):\n    return x\n"
API = "from shop.settings import TIMEOUT\n\n\ndef timeout():\n    return TIMEOUT\n"


@pytest.fixture
def shop(git_repo):
    """settings.py now configures logging at import (``import_time_effect``, line 4) and drops a guard in ``get``
    (``guard_removed``, a body kind); api.py imports the module."""
    repo = git_repo("shop")
    repo.write("shop/__init__.py", "")
    repo.write("shop/settings.py", SETTINGS)
    repo.write("shop/api.py", API)
    repo.commit("settings")
    repo.write("shop/settings.py", SETTINGS_HEAD)
    repo.commit("debug logging at import")
    return repo


def _kinds(report) -> list[str]:
    return sorted(f.rule for f in report.findings if f.rule.startswith("in-symbol-"))


def test_off_by_default_no_module_fact(shop, monkeypatch):
    monkeypatch.delenv("CODE_INTEL_REVIEW_MODULE_FACTS", raising=False)
    monkeypatch.delenv("CODE_INTEL_REVIEW_IN_SYMBOL", raising=False)
    report = review(shop.path, "HEAD~1..HEAD")
    assert _kinds(report) == []
    assert [f for f in report.facts if f.kind == "body"] == []


def test_the_module_switch_alone_states_module_statements_with_their_readers(shop, monkeypatch):
    monkeypatch.setenv("CODE_INTEL_REVIEW_MODULE_FACTS", "1")
    monkeypatch.delenv("CODE_INTEL_REVIEW_IN_SYMBOL", raising=False)
    report = review(shop.path, "HEAD~1..HEAD")
    assert _kinds(report) == ["in-symbol-import-time-effect"]  # the guard removed in get() is the other switch's
    (fact,) = [f for f in report.facts if f.kind == "body"]
    assert (fact.path, fact.line) == ("shop/settings.py", 4)
    assert "read by 1 file(s): shop/api.py" in fact.fact
    assert "shop/settings.py:4" in evidence_block(report)


def test_both_switches_state_both_kinds(shop, monkeypatch):
    monkeypatch.setenv("CODE_INTEL_REVIEW_MODULE_FACTS", "1")
    monkeypatch.setenv("CODE_INTEL_REVIEW_IN_SYMBOL", "1")
    report = review(shop.path, "HEAD~1..HEAD")
    assert _kinds(report) == ["in-symbol-guard-removed", "in-symbol-import-time-effect"]
