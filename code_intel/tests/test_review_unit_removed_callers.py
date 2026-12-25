"""A removed unit's callers (code_intel.review.unit_review): found in the BASE graph, and shown where they still call it
at the HEAD, which is where the change breaks them."""

from __future__ import annotations

import pytest

from code_intel.review.engine import review
from code_intel.review.unit_review import review_units
from code_intel.tests.conftest import GitRepo

LIB = "def keep():\n    return 0\n\n\ndef gone():\n    return keep() + 1\n"
USES = (
    "from pkg.lib import gone, keep\n"
    "from pkg.lib import keep as again\n"
    "\n\n"
    "def user():\n"
    "    return gone()\n"
    "\n\n"
    "def fixed():\n"
    "    return gone() + keep()\n"
)
OTHER = "from pkg.lib import gone\n\n\ndef other():\n    return gone()\n"


@pytest.fixture(scope="module")
def units(tmp_path_factory):
    """The units of one change that takes ``gone`` away: the tests read them, none changes them."""
    repo = GitRepo(tmp_path_factory.mktemp("callers") / "gone")
    for path, text in {"pkg/__init__.py": "", "pkg/lib.py": LIB, "pkg/uses.py": USES, "pkg/other.py": OTHER}.items():
        repo.write(path, text)
    repo.commit("base")
    repo.write("pkg/lib.py", "def keep():\n    return 0\n")
    # The change drops gone's import line (user moves up one line and still calls gone) and updates fixed.
    repo.write("pkg/uses.py", USES.replace("from pkg.lib import gone, keep\n", "").replace("gone() + keep()", "again()"))
    repo.commit("head")
    return _units(repo)


def _units(repo):
    return review_units(review(repo.path, "HEAD~1..HEAD", checks=()))


def _removed(units):
    return next(u for u in units if u.kind == "removed" and u.symbol == "gone")


def test_a_removed_units_callers_are_the_ones_still_calling_it_at_the_head(units):
    gone = _removed(units)
    callers = [i for i in gone.items if i["kind"] == "caller"]
    assert [(i["path"], i["line"], i["side"]) for i in callers] == [("pkg/other.py", 5, "head"), ("pkg/uses.py", 5, "head")]
    assert gone.fields()["callers"].splitlines() == [
        "pkg/other.py:5 in other:  return gone()",
        "pkg/uses.py:5 in user:  return gone()",
    ]


def test_a_caller_the_change_updated_is_a_linked_unit_not_a_caller(units):
    gone = _removed(units)
    fixed = next(u for u in units if u.symbol == "fixed")
    assert fixed.id in gone.linked and "fixed" not in (gone.fields()["callers"] or "")


def test_a_removed_units_own_callees_stay_base_lines(units):
    gone = _removed(units)
    callees = [i for i in gone.items if i["kind"] == "callee"]
    assert [(i["path"], i["side"]) for i in callees] == [("pkg/lib.py", "base")]  # keep, which gone called
    assert ("pkg/uses.py", 5, 5, "caller") in gone.spans()  # a head span: no "base-" prefix


@pytest.fixture
def shifted_repo(git_repo):
    """Three callers the change leaves without a unit: a comment added above the call (so the call moves down while
    the def stays), a file renamed whole (so the caller's path changes), and a whitespace edit of the call line
    itself (so the diff has no head line for it)."""
    repo = git_repo("shifted")
    caller = "from pkg.lib import gone\n\n\ndef {name}():\n    return gone()\n"
    files = {"pkg/__init__.py": "", "pkg/lib.py": LIB, "pkg/note.py": caller.format(name="noted")}
    files |= {"pkg/old.py": caller.format(name="user"), "pkg/spaced.py": caller.format(name="spaced")}
    for path, text in files.items():
        repo.write(path, text)
    repo.commit("base")
    repo.write("pkg/lib.py", "def keep():\n    return 0\n")
    repo.write("pkg/note.py", caller.format(name="noted").replace("    return", "    # still the old name\n    return"))
    repo.write("pkg/spaced.py", "from pkg.lib import gone\n\n\ndef spaced():\n    return  gone()\n")
    repo.move("pkg/old.py", "pkg/new.py")
    repo.commit("head")
    return repo


def test_a_caller_is_placed_by_the_diff_not_by_its_def(shifted_repo):
    gone = _removed(_units(shifted_repo))
    assert gone.fields()["callers"].splitlines() == [
        "pkg/new.py:5 in user:  return gone()",
        "pkg/note.py:6 in noted:  return gone()",
        "pkg/spaced.py:5 in spaced:  return  gone()",
    ]
    assert {("pkg/new.py", 5, 5, "caller"), ("pkg/note.py", 6, 6, "caller")} <= set(gone.spans())
