"""Edge cases a unit split must get right: which units a change yields, and that none of its changed lines is lost.

Unit review shows the model one changed function (or class block, or module block) at a time, so a changed line that
no unit shows is a line no model reviews. All cases are one change of one repository, each in a folder of its own.
Where a move or a rename is looked for by name and body, a case has a name and a body of its own, too.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import pytest

from code_intel.review.checks import is_test_path
from code_intel.review.engine import review
from code_intel.review.model import Report
from code_intel.review.unit_review import UNIT_TOKENS, ReviewUnit, render, review_units
from code_intel.tests.conftest import GitRepo


@dataclass(frozen=True)
class Case:
    name: str
    base: dict[str, str]
    head: dict[str, str]
    units: list[str]  # kind, place and name of each, in order; none: only a comment, a docstring or white space changes


CALLER = "from m import {name}\n\n\ndef use():\n    return {name}()\n"
BIG = "def big(x):\n" + "".join(f"    v{i} = x + {i}  # a long padding comment that makes each line cost tokens\n" for i in range(400))
BIG += "    return v399\n"

CASES = [
    Case(
        "decorator_only",
        {"m.py": "import functools\n\n\n@functools.lru_cache(maxsize=10)\ndef f(x):\n    return x\n"},
        {"m.py": "import functools\n\n\n@functools.lru_cache(maxsize=0)\ndef f(x):\n    return x\n"},
        ["function m.py:4-6 f"],
    ),
    Case(
        "property_setter",
        {
            "m.py": "class A:\n    @property\n    def x(self):\n        return self._x\n\n    @x.setter\n    def x(self, v):\n        self._x = v\n"
        },
        {
            "m.py": "class A:\n    @property\n    def x(self):\n        return self._x + 0\n\n    @x.setter\n    def x(self, v):\n        self._x = int(v)\n"
        },
        ["method m.py:2-4 A.x", "method m.py:6-8 A.x"],
    ),
    Case(
        "overload_impl",
        {
            "m.py": "from typing import overload\n\n\n@overload\ndef g(x: int) -> int: ...\n@overload\ndef g(x: str) -> str: ...\ndef g(x):\n    return x\n"
        },
        {
            "m.py": "from typing import overload\n\n\n@overload\ndef g(x: int) -> int: ...\n@overload\ndef g(x: str) -> str: ...\ndef g(x):\n    return x * 2\n"
        },
        ["function m.py:8-9 g"],
    ),
    Case(
        "conditional_alternates",
        {"m.py": "import sys\n\nif sys.version_info >= (3, 11):\n    def h():\n        return 1\nelse:\n    def h():\n        return 2\n"},
        {"m.py": "import sys\n\nif sys.version_info >= (3, 11):\n    def h():\n        return 1\nelse:\n    def h():\n        return 3\n"},
        ["function m.py:7-8 h"],
    ),
    Case(
        "redefinition_first_changed",
        {"m.py": "def k():\n    return 1\n\n\ndef k():\n    return 2\n"},
        {"m.py": "def k():\n    return 9\n\n\ndef k():\n    return 2\n"},
        ["function m.py:1-2 k"],
    ),
    Case(
        "nested_class_method",
        {"m.py": "class Outer:\n    class Inner:\n        def m(self):\n            return 1\n"},
        {"m.py": "class Outer:\n    class Inner:\n        def m(self):\n            return 2\n"},
        ["method m.py:3-4 Outer.Inner.m"],
    ),
    Case(
        "async_def",
        {"m.py": "async def fetch(c):\n    return await c.get()\n"},
        {"m.py": "async def fetch(c):\n    return await c.get(timeout=5)\n"},
        ["function m.py:1-2 fetch"],
    ),
    Case(
        "nested_def_only",
        {"m.py": "def outer():\n    def inner():\n        return 1\n    return inner()\n"},
        {"m.py": "def outer():\n    def inner():\n        return 2\n    return inner()\n"},
        ["function m.py:1-4 outer"],
    ),
    Case(
        "deleted_function",
        {"m.py": "def keep():\n    return 1\n\n\ndef old_api():\n    return 2\n", "use.py": CALLER.format(name="old_api")},
        {"m.py": "def keep():\n    return 1\n", "use.py": CALLER.format(name="old_api")},
        ["removed m.py:5-6 old_api"],
    ),
    Case(
        "renamed_function",
        {"m.py": "def total(xs):\n    return sum(xs)\n", "use.py": CALLER.format(name="total")},
        {"m.py": "def grand_total(xs):\n    return sum(xs)\n", "use.py": CALLER.format(name="total")},
        ["function m.py:1-2 grand_total"],
    ),
    Case(
        "moved_function",
        {"a.py": "def keep():\n    return 0\n\n\ndef mv():\n    x = 1\n    return x\n", "b.py": "Y = 2\n"},
        {"a.py": "def keep():\n    return 0\n", "b.py": "Y = 2\n\n\ndef mv():\n    x = 1\n    return x\n"},
        ["function b.py:4-6 mv"],
    ),
    Case(
        # the destination also loses a line whose base number falls inside the moved function's base span (5-7)
        "moved_function_dest_edit",
        {
            "a.py": "def keep():\n    return 0\n\n\ndef goes():\n    z = 3\n    return z\n",
            "b.py": "A = 1\nB = 2\nC = 3\nD = 4\nZ = 5\nW = 6\n",
        },
        {"a.py": "def keep():\n    return 0\n", "b.py": "A = 1\nB = 2\nC = 3\nD = 4\nW = 6\n\n\ndef goes():\n    z = 3\n    return z\n"},
        ["module b.py:6-7 <module>", "function b.py:8-10 goes"],
    ),
    Case(
        "signature_default_only",
        {"m.py": "def f(a, b=1):\n    return a + b\n"},
        {"m.py": "def f(a, b=2):\n    return a + b\n"},
        ["function m.py:1-2 f"],
    ),
    Case(
        "class_body_field",
        {
            "m.py": "from dataclasses import dataclass\n\n\n@dataclass\nclass Order:\n    total: int\n    note: str = ''\n\n    def double(self):\n        return self.total * 2\n"
        },
        {
            "m.py": "from dataclasses import dataclass\n\n\n@dataclass\nclass Order:\n    total: float\n    note: str = ''\n\n    def double(self):\n        return self.total * 2\n"
        },
        ["class m.py:4-10 Order"],
    ),
    Case(
        "one_hunk_two_functions",
        {"m.py": "def g():\n    return 1\ndef h():\n    return 2\n"},
        {"m.py": "def g():\n    return 10\ndef h():\n    return 20\n"},
        ["function m.py:1-2 g", "function m.py:3-4 h"],
    ),
    Case(
        "same_name_other_class",
        {"m.py": "class A:\n    def run(self):\n        return 1\n\n\nclass B:\n    def run(self):\n        return 2\n"},
        {"m.py": "class A:\n    def run(self):\n        return 1\n\n\nclass B:\n    def run(self):\n        return 3\n"},
        ["method m.py:7-8 B.run"],
    ),
    Case(
        "docstring_only",
        {"m.py": 'def f():\n    """Old."""\n    return 1\n'},
        {"m.py": 'def f():\n    """New."""\n    return 1\n'},
        [],
    ),
    Case("comment_only", {"m.py": "def f():\n    # old\n    return 1\n"}, {"m.py": "def f():\n    # new\n    return 1\n"}, []),
    Case("whitespace_only", {"m.py": "def f():\n    return 1\n"}, {"m.py": "def f():\n    return 1   \n"}, []),
    Case("unparsable_head", {"m.py": "def f():\n    return 1\n"}, {"m.py": "def f(:\n    return 1\n"}, ["module m.py:1-1 <module>"]),
    Case("unparsable_base", {"m.py": "def f(:\n    return 1\n"}, {"m.py": "def f():\n    return 1\n"}, ["module m.py:1-1 <module>"]),
    Case(
        "file_renamed_with_edit",
        {"a.py": "def f():\n    x = 1\n    y = 2\n    z = 3\n    return x + y + z\n"},
        {"b.py": "def f():\n    x = 1\n    y = 2\n    z = 4\n    return x + y + z\n"},
        ["function b.py:1-5 f"],
    ),
    Case(
        "module_level_blocks",
        {"m.py": "__all__ = ['f']\nLIMIT = 10\n\n\ndef f():\n    return LIMIT\n\n\nif __name__ == '__main__':\n    print(f())\n"},
        {
            "m.py": "__all__ = ['f', 'g']\nLIMIT = 20\n\n\ndef f():\n    return LIMIT\n\n\ndef g():\n    return 0\n\n\nif __name__ == '__main__':\n    print(f(), g())\n"
        },
        ["module m.py:1-14 <module>", "function m.py:9-10 g"],
    ),
    Case("new_file", {"m.py": "X = 1\n"}, {"m.py": "X = 1\n", "n.py": "def fresh():\n    return 1\n"}, ["function n.py:1-2 fresh"]),
    Case("deleted_file", {"m.py": "X = 1\n", "gone.py": "def bye():\n    return 7\n"}, {"m.py": "X = 1\n"}, ["removed gone.py:1-2 bye"]),
    Case(
        "crlf_endings",
        {"m.py": "def f():\r\n    a = 1\r\n    return a\r\n"},
        {"m.py": "def f():\r\n    a = 2\r\n    return a\r\n"},
        ["function m.py:1-3 f"],
    ),
    Case(
        "tabs_indent",
        {"m.py": "def f():\n\tif True:\n\t\treturn 1\n\treturn 0\n"},
        {"m.py": "def f():\n\tif True:\n\t\treturn 2\n\treturn 0\n"},
        ["function m.py:1-4 f"],
    ),
    Case(
        "tests_migrations_other_files",
        {
            "m.py": "def f():\n    return 1\n",
            "tests/test_m.py": "from m import f\n\n\ndef test_f():\n    assert f() == 1\n",
            "app/migrations/0002_fill.py": "def forwards(apps, schema_editor):\n    return 1\n",
            "config.yaml": "limit: 1\n",
        },
        {
            "m.py": "def f():\n    return 2\n",
            "tests/test_m.py": "from m import f\n\n\ndef test_f():\n    assert f() == 2\n",
            "app/migrations/0002_fill.py": "def forwards(apps, schema_editor):\n    return 2\n",
            "config.yaml": "limit: 2\n",
        },
        ["function app/migrations/0002_fill.py:1-2 forwards", "function m.py:1-2 f"],
    ),
    Case("long_body", {"m.py": BIG}, {"m.py": BIG.replace("v379 = x + 379 ", "v379 = x + 3790 ")}, ["function m.py:1-402 big"]),
]
_ROW = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_CONTEXT_PARTS = {"caller", "callee", "test", "linked"}  # what a unit shows around it, not of its own change


@pytest.fixture(scope="module")
def change(tmp_path_factory) -> tuple[GitRepo, Report]:
    repo = GitRepo(tmp_path_factory.mktemp("units") / "repo")
    for side in ("base", "head"):
        for case in CASES:
            files = getattr(case, side)
            for path in case.base.keys() - files.keys():
                repo.remove(f"{case.name}/{path}")
            for path, text in files.items():
                repo.write(f"{case.name}/{path}", text.replace("from m import", f"from {case.name}.m import"))
        repo.commit(side)
    return repo, review(repo.path, "HEAD~1..HEAD")


def _of(units: list[ReviewUnit], name: str) -> list[ReviewUnit]:
    return [u for u in units if u.path.startswith(f"{name}/")]


def _changed_code_lines(repo: GitRepo) -> list[tuple[str, int, str]]:
    """(path, line, text) of each changed line that holds code, in non-test .py files: removed lines at their base
    path and number, added lines at their head path and number. Read from git directly, not from code-intel."""
    out: list[tuple[str, int, str]] = []
    old = new = ""
    for row in repo.git("diff", "-U0", "-M", "--no-color", "--no-ext-diff", "HEAD~1", "HEAD").splitlines():
        if row.startswith("--- "):
            old = "" if row == "--- /dev/null" else row[6:]
        elif row.startswith("+++ "):
            new = "" if row == "+++ /dev/null" else row[6:]
        elif m := _ROW.match(row):
            b, h = int(m[1]), int(m[3])
        elif row[:1] in "-+" and (path := old if row[0] == "-" else new):
            n = b if row[0] == "-" else h
            if row[0] == "-":
                b += 1
            else:
                h += 1
            text = row[1:].strip()
            if path.endswith(".py") and not is_test_path(path) and text and not text.startswith("#"):
                out.append((path, n, text))
    return out


def test_a_change_is_cut_into_the_functions_classes_and_module_lines_that_it_touches(change):
    units = review_units(change[1], graph=False)
    cut = {c.name: [f"{u.kind} {u.path.removeprefix(c.name + '/')}:{u.start}-{u.end} {u.qual}" for u in _of(units, c.name)] for c in CASES}
    assert cut == {c.name: c.units for c in CASES}


def test_every_changed_code_line_is_shown_by_some_unit(change):
    repo, report = change
    shown = [(p, a, b) for u in review_units(report, graph=False) for p, a, b, part in u.spans() if part not in _CONTEXT_PARTS]
    no_code = tuple(f"{c.name}/" for c in CASES if not c.units)
    lines = [line for line in _changed_code_lines(repo) if not line[0].startswith(no_code)]
    assert len({path.split("/")[0] for path, _, _ in lines}) == len(CASES) - len(no_code)  # git shows a line of each
    assert [(p, n, t) for p, n, t in lines if not any(p == q and a <= n <= b for q, a, b in shown)] == []


def test_the_graph_only_attaches_items_so_both_arms_review_the_same_units(change):
    bare, full = (review_units(change[1], graph=graph) for graph in (False, True))
    assert [(u.id, u.kind, u.path, u.start, u.end, u.diff, u.body) for u in bare] == [
        (u.id, u.kind, u.path, u.start, u.end, u.diff, u.body) for u in full
    ]
    assert all(not u.items and not u.linked for u in bare) and any(u.items for u in full)


def test_a_unit_shows_what_became_of_a_function_that_went_was_renamed_or_moved(change):
    units = review_units(change[1])
    [gone], [renamed], [moved] = (_of(units, name) for name in ("deleted_function", "renamed_function", "moved_function"))
    assert "return 2" in gone.body  # the body it had
    assert "total(" in render(renamed).replace("grand_total(", "")  # use.py still calls total()
    assert "moved_function/a.py" in render(moved)  # where it came from
    # b.py loses its line 5, and the function that comes to b.py stood on the lines 5 to 7 of a.py
    [_, goes] = _of(units, "moved_function_dest_edit")
    assert "Z = 5" not in goes.diff
    [module, _] = _of(units, "module_level_blocks")
    assert "LIMIT = 20" in module.body


def test_a_long_body_is_cut_around_its_change_and_the_cut_is_named(change):
    [unit] = _of(review_units(change[1]), "long_body")
    assert "v379 = x + 3790" in unit.body
    assert "def big(x):" in unit.body and "return v399" in unit.body
    assert unit.cut
    assert unit.tokens <= UNIT_TOKENS
