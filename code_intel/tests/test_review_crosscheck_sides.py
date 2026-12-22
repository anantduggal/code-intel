"""The other family's check (stage 4) of a finding on a line the change removed: the checker must be told the line is
the base's, and the function it reasons about must be the one that held that line before the change.

The change removes ``old_api`` (base lines 5-6) while ``use.py`` still calls it; the unchanged ``helper`` now sits at
head lines 5-6. code-intel's removed-still-referenced finding is anchored at base line 5 (side LEFT). Read as a head
line, line 5 is ``def helper``: other code.
"""

from __future__ import annotations

import pytest

from code_intel.review import crosscheck as cc
from code_intel.review.engine import review
from code_intel.review.issues import answer
from code_intel.review.model import Report
from code_intel.tests.conftest import GitRepo

BASE = {
    "shop/__init__.py": "",
    "shop/m.py": "def keep():\n    return 1\n\n\ndef old_api(x):\n    return x * 2\n\n\ndef helper(v):\n    return v + 1\n",
    "shop/use.py": "from shop.m import old_api\n\n\ndef use(n):\n    total = old_api(n)\n    return total\n",
}
HEAD = BASE | {"shop/m.py": "def keep():\n    return 1\n\n\ndef helper(v):\n    return v + 1\n"}


@pytest.fixture(scope="module")
def removal(tmp_path_factory) -> tuple[GitRepo, Report, object]:
    repo = GitRepo(tmp_path_factory.mktemp("xcheck") / "shop")
    for files, msg in ((BASE, "base"), (HEAD, "head")):
        for rel, text in files.items():
            repo.write(rel, text)
        repo.commit(msg)
    report = review(repo.path, "HEAD~1..HEAD")
    [issue] = [i for i in answer(report, [], model="graph only").issues if i.side == "LEFT"]
    return repo, report, issue


def test_the_fixture_has_a_base_side_finding_at_a_number_the_head_uses_for_other_code(removal):
    _, _, issue = removal
    assert (issue.path, issue.line, issue.side) == ("shop/m.py", 5, "LEFT") and "old_api" in issue.what


def test_a_base_side_candidate_is_presented_as_a_base_line(removal):
    """Its heading must not read as head line 5 (def helper): it names the base, or numbers it as the units do (b5)."""
    repo, report, issue = removal
    heading = cc._candidate(1, issue, repo.path, report, None, frozenset()).splitlines()[0]
    assert any(mark in heading.lower() for mark in ("base", "removed", ":b5")), heading


def test_a_base_side_candidate_is_reasoned_about_in_the_function_that_held_its_line(removal):
    """The caller view of an input claim comes from this function: the removed old_api, or none; never the head's helper."""
    _, report, issue = removal
    fn = cc._function_of(report, issue)
    assert fn is None or "old_api" in fn.id, fn.id
