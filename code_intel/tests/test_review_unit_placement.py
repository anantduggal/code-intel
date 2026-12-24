"""Where a def sits is code (code_intel.review.unit_review): a def moved across a statement of its scope, or a statement
moved across a def, changes what runs at import time, even when every line's own code is the same on both sides. So
does a def moved below code that reads it when it runs (a statement edited in the same change, a decorator, a base
class, an annotation the module evaluates). Defs moved past each other, which read each other only in their bodies,
change nothing and stay skipped.
"""

from __future__ import annotations

from code_intel.review.engine import review
from code_intel.review.unit_review import MOVED, TRIVIAL, ReviewUnit, review_units


def _cut(git_repo, cases: dict[str, tuple[str, ...]]) -> dict[str, tuple[list[ReviewUnit], set[str]]]:
    """One commit that rewrites a module for each of the *cases* (its text before and after), without a graph: the units of
    each module, and why something of it was skipped."""
    repo = git_repo("pkg")
    paths = {case: f"pkg/m_{n}.py" for n, case in enumerate(cases)}
    repo.write("pkg/__init__.py", "")
    for side in (0, 1):
        for case, path in paths.items():
            repo.write(path, cases[case][side])
        repo.commit("change")
    units = review_units(review(repo.path, "HEAD~1..HEAD", graphs=False), repo=repo.path)
    return {
        case: ([u for u in units if u.path == path], {s["reason"] for s in units.skipped if s["path"] == path})
        for case, path in paths.items()
    }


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
    # the statement that uses the def is edited too, so it is not the same statement on both sides
    "a def moved below the statement that uses it, which the change also edits": (
        "import os\n\n\ndef f():\n    return 1\n\n\n" + TABLE,
        "import os\n\n\n" + TABLE.replace("e=f,", "e=f,\n    g=f,") + "\n\ndef f():\n    return 1\n",
    ),
    "a decorator moved below the def it decorates": (
        "def deco(fn):\n    return fn\n\n\n@deco\ndef f():\n    return 1\n",
        "@deco\ndef f():\n    return 1\n\n\ndef deco(fn):\n    return fn\n",
    ),
    "a base class moved below its subclass": (
        "class A:\n    pass\n\n\nclass B(A):\n    pass\n",
        "class B(A):\n    pass\n\n\nclass A:\n    pass\n",
    ),
    # f is read before its def on both sides (the import's f): the moved def changes which f a second reader calls
    "a def moved below a second reader of its name, which the change also edits": (
        "from os import getcwd as f\n\nX = f()\n\n\ndef f():\n    return 1\n\n\n" + TABLE,
        "from os import getcwd as f\n\nX = f()\n\n\n" + TABLE.replace("e=f,", "e=f,\n    g=f,") + "\n\ndef f():\n    return 1\n",
    ),
    # two copies of one statement: the second moved above the def
    "the second of two identical statements moved above a def": (
        "import os\n\nos.getcwd()\n\n\ndef a():\n    return 1\n\n\nos.getcwd()\n",
        "import os\n\nos.getcwd()\nos.getcwd()\n\n\ndef a():\n    return 1\n",
    ),
    "a class moved below a def whose annotation names it": (
        "class A:\n    pass\n\n\ndef f(x: A) -> A:\n    return x\n",
        "def f(x: A) -> A:\n    return x\n\n\nclass A:\n    pass\n",
    ),
}


def test_a_def_moved_across_a_statement_of_its_scope_is_a_unit(git_repo):
    for case, (units, skipped) in _cut(git_repo, PLACE_CHANGES).items():
        assert units and MOVED not in skipped, case


PLACE_KEPT = {
    "two defs swapped": (
        "def a():\n    return 1\n\n\ndef b():\n    return 2\n",
        "def b():\n    return 2\n\n\ndef a():\n    return 1\n",
    ),
    "two methods swapped": (
        "class C:\n    def a(self):\n        return 1\n\n    def b(self):\n        return 2\n",
        "class C:\n    def b(self):\n        return 2\n\n    def a(self):\n        return 1\n",
    ),
    # a body runs at a call, after the module has run
    "a def moved below the def whose body calls it": (
        "def b():\n    return 2\n\n\ndef a():\n    return b()\n",
        "def a():\n    return b()\n\n\ndef b():\n    return 2\n",
    ),
    "a class moved below a def whose annotation names it, in a module that defers annotations": (
        "from __future__ import annotations\n\n\nclass A:\n    pass\n\n\ndef f(x: A) -> A:\n    return x\n",
        "from __future__ import annotations\n\n\ndef f(x: A) -> A:\n    return x\n\n\nclass A:\n    pass\n",
    ),
}


def test_defs_moved_past_each_other_stay_skipped(git_repo):
    for case, (units, skipped) in _cut(git_repo, PLACE_KEPT).items():
        assert units == [] and skipped <= {MOVED, TRIVIAL}, case
