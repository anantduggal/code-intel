"""Where a def sits is code (code_intel.review.unit_review): a def moved across a statement of its scope, or a statement
moved across a def, changes what runs at import time, even when every line's own code is the same on both sides. Defs
moved past each other change nothing and stay skipped.
"""

from __future__ import annotations

import pytest

from code_intel.review.engine import review
from code_intel.review.unit_review import MOVED, TRIVIAL, Units, review_units


def _cut(git_repo, base: str, head: str) -> Units:
    """The units of one commit that rewrites pkg/m.py from *base* to *head*, without a graph."""
    repo = git_repo("pkg")
    repo.write("pkg/__init__.py", "")
    repo.write("pkg/m.py", base)
    repo.commit("base")
    repo.write("pkg/m.py", head)
    repo.commit("head")
    return review_units(review(repo.path, "HEAD~1..HEAD", graphs=False), repo=repo.path)


TABLE = "HANDLERS = dict(\n    a=f,\n    b=f,\n    c=f,\n    d=f,\n    e=f,\n)\n"
PLACE_CHANGES = {
    # the short line moves, so the module's share carries the move
    "a module line moved above the def it uses": (
        "def f():\n    return 1\n\n\nX = f()\n",
        "X = f()\n\n\ndef f():\n    return 1\n",
    ),
    # the long statement stays, so only the def's own lines move: the def's share carries the move
    "a def moved below the statement that uses it": (
        "import os\n\n\ndef f():\n    return 1\n\n\n" + TABLE,
        "import os\n\n\n" + TABLE + "\n\ndef f():\n    return 1\n",
    ),
    "a class attribute moved above the method it names": (
        "class C:\n    def get_x(self):\n        return 1\n\n    x = property(get_x)\n",
        "class C:\n    x = property(get_x)\n\n    def get_x(self):\n        return 1\n",
    ),
}


@pytest.mark.parametrize("case", sorted(PLACE_CHANGES))
def test_a_def_moved_across_a_statement_of_its_scope_is_a_unit(git_repo, case):
    base, head = PLACE_CHANGES[case]
    units = _cut(git_repo, base, head)
    assert list(units)
    assert MOVED not in {s["reason"] for s in units.skipped}


PLACE_KEPT = {
    "two defs swapped": (
        "def a():\n    return 1\n\n\ndef b():\n    return 2\n",
        "def b():\n    return 2\n\n\ndef a():\n    return 1\n",
    ),
    "two methods swapped": (
        "class C:\n    def a(self):\n        return 1\n\n    def b(self):\n        return 2\n",
        "class C:\n    def b(self):\n        return 2\n\n    def a(self):\n        return 1\n",
    ),
}


@pytest.mark.parametrize("case", sorted(PLACE_KEPT))
def test_defs_moved_past_each_other_stay_skipped(git_repo, case):
    base, head = PLACE_KEPT[case]
    units = _cut(git_repo, base, head)
    assert list(units) == []
    assert {s["reason"] for s in units.skipped} <= {MOVED, TRIVIAL}
