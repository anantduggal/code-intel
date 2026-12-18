"""Edge cases a unit split must get right: which units a change yields, and that none of its changed lines is lost.

Unit review shows the model one changed function (or class block, or module block) at a time, so a changed line that
no unit shows is a line no model reviews. Every case runs two kinds of test:

- invariants, on every case: each changed code line of a non-test ``.py`` file is shown by some unit (through
  :meth:`ReviewUnit.spans`, the documented way to place a line); no unit is listed twice; every span lies inside its
  file; and the units are the same with and without the graph (the graph only attaches items), so the two arms of the
  unit-review experiment review the same units;
- the expected units of the case, per the split's rules: a nested def folds into its function; a moved or renamed
  function is one unit at its head place; a deleted one is a ``removed`` unit with its base body; class-body lines
  other than methods form a ``class`` unit; a comment-, docstring- or whitespace-only change makes no unit; changed
  tests are not units; migrations are; non-``.py`` files are not; a long body is capped around its changed lines.
"""

from __future__ import annotations

import re
from collections.abc import Callable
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
    no_unit: bool = False  # a comment-, docstring- or whitespace-only change: no unit, so no line to cover


CALLER = "from m import {name}\n\n\ndef use():\n    return {name}()\n"
BIG = "def big(x):\n" + "".join(f"    v{i} = x + {i}  # a long padding comment that makes each line cost tokens\n" for i in range(400))
BIG += "    return v399\n"

CASES = [
    Case(
        "decorator_only",
        {"m.py": "import functools\n\n\n@functools.lru_cache(maxsize=10)\ndef f(x):\n    return x\n"},
        {"m.py": "import functools\n\n\n@functools.lru_cache(maxsize=0)\ndef f(x):\n    return x\n"},
    ),
    Case(
        "property_setter",
        {
            "m.py": "class A:\n    @property\n    def x(self):\n        return self._x\n\n    @x.setter\n    def x(self, v):\n        self._x = v\n"
        },
        {
            "m.py": "class A:\n    @property\n    def x(self):\n        return self._x + 0\n\n    @x.setter\n    def x(self, v):\n        self._x = int(v)\n"
        },
    ),
    Case(
        "overload_impl",
        {
            "m.py": "from typing import overload\n\n\n@overload\ndef g(x: int) -> int: ...\n@overload\ndef g(x: str) -> str: ...\ndef g(x):\n    return x\n"
        },
        {
            "m.py": "from typing import overload\n\n\n@overload\ndef g(x: int) -> int: ...\n@overload\ndef g(x: str) -> str: ...\ndef g(x):\n    return x * 2\n"
        },
    ),
    Case(
        "conditional_alternates",
        {"m.py": "import sys\n\nif sys.version_info >= (3, 11):\n    def h():\n        return 1\nelse:\n    def h():\n        return 2\n"},
        {"m.py": "import sys\n\nif sys.version_info >= (3, 11):\n    def h():\n        return 1\nelse:\n    def h():\n        return 3\n"},
    ),
    Case(
        "redefinition_first_changed",
        {"m.py": "def k():\n    return 1\n\n\ndef k():\n    return 2\n"},
        {"m.py": "def k():\n    return 9\n\n\ndef k():\n    return 2\n"},
    ),
    Case(
        "nested_class_method",
        {"m.py": "class Outer:\n    class Inner:\n        def m(self):\n            return 1\n"},
        {"m.py": "class Outer:\n    class Inner:\n        def m(self):\n            return 2\n"},
    ),
    Case(
        "async_def",
        {"m.py": "async def fetch(c):\n    return await c.get()\n"},
        {"m.py": "async def fetch(c):\n    return await c.get(timeout=5)\n"},
    ),
    Case(
        "nested_def_only",
        {"m.py": "def outer():\n    def inner():\n        return 1\n    return inner()\n"},
        {"m.py": "def outer():\n    def inner():\n        return 2\n    return inner()\n"},
    ),
    Case(
        "deleted_function",
        {"m.py": "def keep():\n    return 1\n\n\ndef old_api():\n    return 2\n", "use.py": CALLER.format(name="old_api")},
        {"m.py": "def keep():\n    return 1\n", "use.py": CALLER.format(name="old_api")},
    ),
    Case(
        "renamed_function",
        {"m.py": "def total(xs):\n    return sum(xs)\n", "use.py": CALLER.format(name="total")},
        {"m.py": "def grand_total(xs):\n    return sum(xs)\n", "use.py": CALLER.format(name="total")},
    ),
    Case(
        "moved_function",
        {"a.py": "def keep():\n    return 0\n\n\ndef mv():\n    x = 1\n    return x\n", "b.py": "Y = 2\n"},
        {"a.py": "def keep():\n    return 0\n", "b.py": "Y = 2\n\n\ndef mv():\n    x = 1\n    return x\n"},
    ),
    Case(
        # the destination also loses a line whose base number falls inside the moved function's base span (5-7)
        "moved_function_dest_edit",
        {
            "a.py": "def keep():\n    return 0\n\n\ndef mv():\n    x = 1\n    return x\n",
            "b.py": "A = 1\nB = 2\nC = 3\nD = 4\nZ = 5\nW = 6\n",
        },
        {"a.py": "def keep():\n    return 0\n", "b.py": "A = 1\nB = 2\nC = 3\nD = 4\nW = 6\n\n\ndef mv():\n    x = 1\n    return x\n"},
    ),
    Case("signature_default_only", {"m.py": "def f(a, b=1):\n    return a + b\n"}, {"m.py": "def f(a, b=2):\n    return a + b\n"}),
    Case(
        "class_body_field",
        {
            "m.py": "from dataclasses import dataclass\n\n\n@dataclass\nclass Order:\n    total: int\n    note: str = ''\n\n    def double(self):\n        return self.total * 2\n"
        },
        {
            "m.py": "from dataclasses import dataclass\n\n\n@dataclass\nclass Order:\n    total: float\n    note: str = ''\n\n    def double(self):\n        return self.total * 2\n"
        },
    ),
    Case(
        "one_hunk_two_functions",
        {"m.py": "def g():\n    return 1\ndef h():\n    return 2\n"},
        {"m.py": "def g():\n    return 10\ndef h():\n    return 20\n"},
    ),
    Case(
        "same_name_other_class",
        {"m.py": "class A:\n    def run(self):\n        return 1\n\n\nclass B:\n    def run(self):\n        return 2\n"},
        {"m.py": "class A:\n    def run(self):\n        return 1\n\n\nclass B:\n    def run(self):\n        return 3\n"},
    ),
    Case(
        "docstring_only",
        {"m.py": 'def f():\n    """Old."""\n    return 1\n'},
        {"m.py": 'def f():\n    """New."""\n    return 1\n'},
        no_unit=True,
    ),
    Case("comment_only", {"m.py": "def f():\n    # old\n    return 1\n"}, {"m.py": "def f():\n    # new\n    return 1\n"}, no_unit=True),
    Case("whitespace_only", {"m.py": "def f():\n    return 1\n"}, {"m.py": "def f():\n    return 1   \n"}, no_unit=True),
    Case("unparsable_head", {"m.py": "def f():\n    return 1\n"}, {"m.py": "def f(:\n    return 1\n"}),
    Case("unparsable_base", {"m.py": "def f(:\n    return 1\n"}, {"m.py": "def f():\n    return 1\n"}),
    Case(
        "file_renamed_with_edit",
        {"a.py": "def f():\n    x = 1\n    y = 2\n    z = 3\n    return x + y + z\n"},
        {"b.py": "def f():\n    x = 1\n    y = 2\n    z = 4\n    return x + y + z\n"},
    ),
    Case(
        "module_level_blocks",
        {"m.py": "__all__ = ['f']\nLIMIT = 10\n\n\ndef f():\n    return LIMIT\n\n\nif __name__ == '__main__':\n    print(f())\n"},
        {
            "m.py": "__all__ = ['f', 'g']\nLIMIT = 20\n\n\ndef f():\n    return LIMIT\n\n\ndef g():\n    return 0\n\n\nif __name__ == '__main__':\n    print(f(), g())\n"
        },
    ),
    Case("new_file", {"m.py": "X = 1\n"}, {"m.py": "X = 1\n", "n.py": "def fresh():\n    return 1\n"}),
    Case("deleted_file", {"m.py": "X = 1\n", "gone.py": "def bye():\n    return 1\n"}, {"m.py": "X = 1\n"}),
    Case("crlf_endings", {"m.py": "def f():\r\n    a = 1\r\n    return a\r\n"}, {"m.py": "def f():\r\n    a = 2\r\n    return a\r\n"}),
    Case(
        "tabs_indent",
        {"m.py": "def f():\n\tif True:\n\t\treturn 1\n\treturn 0\n"},
        {"m.py": "def f():\n\tif True:\n\t\treturn 2\n\treturn 0\n"},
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
    ),
    Case("long_body", {"m.py": BIG}, {"m.py": BIG.replace("v379 = x + 379 ", "v379 = x + 3790 ")}),
]
BY_NAME = {c.name: c for c in CASES}
_ROW = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_CONTEXT_PARTS = {"caller", "callee", "test", "linked"}  # what a unit shows around it, not of its own change


@pytest.fixture(scope="module")
def cases(tmp_path_factory) -> Callable[[Case], tuple[GitRepo, Report]]:
    """Each case's repository and report, built once per module (per xdist worker): a review build is nearly all of a
    test's time, and the tests only read the report."""
    built: dict[str, tuple[GitRepo, Report]] = {}

    def get(case: Case) -> tuple[GitRepo, Report]:
        if case.name not in built:
            repo = GitRepo(tmp_path_factory.mktemp("units") / case.name)
            for rel, text in case.base.items():
                repo.write(rel, text)
            repo.commit("base")
            for rel in case.base:
                if rel not in case.head:
                    repo.remove(rel)
            for rel, text in case.head.items():
                repo.write(rel, text)
            repo.commit("head")
            built[case.name] = (repo, review(repo.path, "HEAD~1..HEAD"))
        return built[case.name]

    return get


def _units(cases, name: str, *, graph: bool = False) -> list[ReviewUnit]:
    return review_units(cases(BY_NAME[name])[1], graph=graph)


def _at(units: list[ReviewUnit], path: str, line: int, *, kind: str | None = None) -> list[ReviewUnit]:
    """The units in *path* whose span covers *line* (base lines for a removed unit, head lines otherwise)."""
    return [u for u in units if u.path == path and u.start <= line <= u.end and (kind is None or u.kind == kind)]


def _changed_code_lines(repo, case: Case) -> list[tuple[str, int, str]]:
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


# --- invariants, every case ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("case", [c for c in CASES if not c.no_unit], ids=lambda c: c.name)
def test_every_changed_code_line_is_shown_by_some_unit(cases, case):
    repo, report = cases(case)
    units = review_units(report, graph=False)
    shown = [(p, a, b) for u in units for p, a, b, part in u.spans() if part not in _CONTEXT_PARTS]
    lost = [(p, n, t) for p, n, t in _changed_code_lines(repo, case) if not any(p == q and a <= n <= b for q, a, b in shown)]
    assert lost == []


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.name)
def test_no_unit_is_listed_twice_and_every_span_lies_in_its_file(cases, case):
    units = review_units(cases(case)[1], graph=False)
    keys = [(u.kind, u.path, u.start, u.end, u.qual) for u in units]
    assert len(keys) == len(set(keys))
    for u in units:
        text = (case.base if u.kind == "removed" else case.head).get(u.path)
        assert text is not None, f"{u.path} is not a file on the unit's side"
        assert 1 <= u.start <= u.end <= len(text.splitlines()), (u.path, u.start, u.end)


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.name)
def test_the_graph_only_attaches_items_so_both_arms_review_the_same_units(cases, case):
    report = cases(case)[1]
    bare, full = review_units(report, graph=False), review_units(report, graph=True)
    assert [(u.id, u.kind, u.path, u.start, u.end, u.diff, u.body) for u in bare] == [
        (u.id, u.kind, u.path, u.start, u.end, u.diff, u.body) for u in full
    ]
    assert all(not u.items and not u.linked for u in bare)


# --- the expected units, per rule ---------------------------------------------------------------------------------


def test_a_decorator_change_is_a_change_to_its_function(cases):
    assert [u.qual for u in _at(_units(cases, "decorator_only"), "m.py", 4)] == ["f"]


@pytest.mark.parametrize(("name", "lines"), [("property_setter", (4, 8))])
def test_two_defs_with_one_name_are_two_units(cases, name, lines):
    units = _units(cases, name)
    first, second = (_at(units, "m.py", n, kind="method") for n in lines)
    assert first and second and {(u.start, u.end) for u in first}.isdisjoint({(u.start, u.end) for u in second})


@pytest.mark.parametrize(
    ("name", "line", "other"), [("overload_impl", 9, 5), ("conditional_alternates", 8, 4), ("redefinition_first_changed", 2, 5)]
)
def test_the_unit_is_the_definition_the_change_touched_not_another_of_its_name(cases, name, line, other):
    units = [u for u in _units(cases, name) if u.kind != "module"]
    assert _at(units, "m.py", line)
    assert not _at(units, "m.py", other)


def test_a_method_of_a_nested_class_and_an_async_def(cases):
    assert [(u.qual, u.kind) for u in _at(_units(cases, "nested_class_method"), "m.py", 4)] == [("Outer.Inner.m", "method")]
    assert [(u.qual, u.kind) for u in _at(_units(cases, "async_def"), "m.py", 2)] == [("fetch", "function")]


def test_a_nested_def_folds_into_its_enclosing_function(cases):
    units = _units(cases, "nested_def_only")
    assert [u.qual for u in units] == ["outer"]


def test_a_deleted_function_is_a_removed_unit_with_its_base_body(cases):
    units = _units(cases, "deleted_function")
    [gone] = _at(units, "m.py", 5, kind="removed")
    assert gone.qual == "old_api" and "return 2" in gone.body
    assert [u.qual for u in units if u.qual in ("keep", "use")] == []


def test_a_renamed_function_is_one_unit_that_still_names_the_old_name(cases):
    units = [u for u in _units(cases, "renamed_function") if u.kind != "module"]
    assert [u.qual for u in units] == ["grand_total"]
    assert "total(" in render(units[0]).replace("grand_total(", "")  # use.py still calls total()


def test_a_moved_function_is_one_unit_at_its_head_place(cases):
    units = [u for u in _units(cases, "moved_function") if u.kind != "module"]
    assert [(u.qual, u.path, u.kind) for u in units] == [("mv", "b.py", "function")]
    assert "a.py" in render(units[0])  # where it came from


def test_a_moved_unit_shows_no_line_of_another_file_that_shares_its_base_line_numbers(cases):
    """The moved function's base span (a.py 5-7) must not select b.py's removed line 5."""
    mv = [u for u in _units(cases, "moved_function_dest_edit") if u.qual == "mv"]
    assert mv and all("Z = 5" not in u.diff for u in mv)


def test_a_signature_only_change_is_a_unit(cases):
    assert [u.qual for u in _at(_units(cases, "signature_default_only"), "m.py", 1)] == ["f"]


def test_class_body_lines_form_a_class_unit_and_leave_its_methods_alone(cases):
    units = _units(cases, "class_body_field")
    assert [u.kind for u in _at(units, "m.py", 6)] == ["class"]
    assert [u for u in units if u.qual == "Order.double"] == []


def test_one_hunk_across_two_functions_is_two_units(cases):
    units = _units(cases, "one_hunk_two_functions")
    assert [u.qual for u in _at(units, "m.py", 2)] == ["g"]
    assert [u.qual for u in _at(units, "m.py", 4)] == ["h"]


def test_an_unchanged_method_of_the_same_name_is_no_unit(cases):
    assert [u.qual for u in _units(cases, "same_name_other_class")] == ["B.run"]


@pytest.mark.parametrize("name", ["docstring_only", "comment_only", "whitespace_only"])
def test_a_change_with_no_code_in_it_makes_no_unit(cases, name):
    assert _units(cases, name) == []


@pytest.mark.parametrize("name", ["unparsable_head", "unparsable_base"])
def test_a_file_that_does_not_parse_is_still_reviewed(cases, name):
    assert _at(_units(cases, name), "m.py", 1)


def test_a_renamed_file_keeps_its_function_unit(cases):
    assert [(u.qual, u.kind) for u in _at(_units(cases, "file_renamed_with_edit"), "b.py", 4)] == [("f", "function")]


def test_module_level_changes_land_in_a_module_unit_that_shows_them(cases):
    units = _units(cases, "module_level_blocks")
    for line in (1, 2, 14):
        assert [u.kind for u in _at(units, "m.py", line)] == ["module"], line
    [module] = [u for u in units if u.kind == "module"]
    assert "LIMIT = 20" in module.body
    # a module unit's start..end spans all its lines, other units' lines between them included
    assert [u.qual for u in _at(units, "m.py", 9) if u.kind != "module"] == ["g"]
    assert [u for u in units if u.qual == "f"] == []


def test_new_and_deleted_files(cases):
    assert [(u.qual, u.kind) for u in _at(_units(cases, "new_file"), "n.py", 2)] == [("fresh", "function")]
    assert [(u.qual, u.kind) for u in _at(_units(cases, "deleted_file"), "gone.py", 2)] == [("bye", "removed")]


@pytest.mark.parametrize(("name", "line"), [("crlf_endings", 2), ("tabs_indent", 3)])
def test_line_endings_and_tabs_do_not_move_a_unit(cases, name, line):
    assert [u.qual for u in _at(_units(cases, name), "m.py", line)] == ["f"]


def test_tests_are_not_units_migrations_are_and_other_files_are_skipped(cases):
    paths = {u.path for u in _units(cases, "tests_migrations_other_files")}
    assert paths == {"m.py", "app/migrations/0002_fill.py"}


def test_a_long_body_is_cut_around_its_change_and_the_cut_is_named(cases):
    [unit] = _units(cases, "long_body")
    assert "v379 = x + 3790" in unit.body
    assert "def big(x):" in unit.body and "return v399" in unit.body
    assert unit.cut
    assert unit.tokens <= UNIT_TOKENS
