"""Unit review's units (code_intel.review.unit_review) when code only moves, and when it is only deleted.

Order is code: a change that only reorders lines changes what runs, so it is a unit. A share is skipped as trivial
only if its owner's code lines, read in order, are the same on both sides (comment lines, blank lines and docstrings
dropped, whitespace inside lines ignored). A def moved within its file with its code unchanged is skipped under a
reason of its own. A module change that only deletes lines shows them as a removed unit does: base lines, marked as
base, and so does a deleted file's module code.

Found by replaying a repository's whole history through the splitter: it made no unit for a statement swap, and a
module unit with only deleted lines read its body from the head at base line numbers.
"""

from __future__ import annotations

from code_intel.review.engine import review
from code_intel.review.unit_review import Units, review_units

WHITESPACE = "comments, blank lines, docstrings or whitespace only"
MOVED = "moved within the file, code unchanged"


def _cut(git_repo, base: dict[str, str], head: dict[str, str | None]) -> Units:
    """The units of one commit that turns *base* into *head* (a path mapped to None is deleted), without a graph."""
    repo = git_repo("pkg")
    for path, text in {"pkg/__init__.py": "", **base}.items():
        repo.write(path, text)
    repo.commit("base")
    for path, text in head.items():
        if text is None:
            repo.remove(path)
        else:
            repo.write(path, text)
    repo.commit("head")
    return review_units(review(repo.path, "HEAD~1..HEAD", graphs=False), repo=repo.path)


def _shapes(units: Units) -> set[tuple[str, str, str]]:
    return {(u.kind, u.symbol, u.path) for u in units}


def _reasons(units: Units, path: str) -> set[str]:
    return {s["reason"] for s in units.skipped if s["path"] == path}


# --- order is code --------------------------------------------------------------------------------------------------

SMALLEST = "def smallest(items):\n    items.sort()\n    first = items[0]\n    return first\n"


def test_two_swapped_statements_are_a_function_unit(git_repo):
    swapped = "def smallest(items):\n    first = items[0]\n    items.sort()\n    return first\n"  # now the first, unsorted
    units = _cut(git_repo, {"pkg/m.py": SMALLEST}, {"pkg/m.py": swapped})
    assert _shapes(units) == {("function", "smallest", "pkg/m.py")}
    assert WHITESPACE not in _reasons(units, "pkg/m.py")


RULES = 'RULES = {\n    "first": 1,\n    "second": 2,\n}\n'


def test_reordered_dict_entries_at_module_level_are_a_module_unit(git_repo):
    swapped = 'RULES = {\n    "second": 2,\n    "first": 1,\n}\n'  # iteration order changes
    units = _cut(git_repo, {"pkg/rules.py": RULES}, {"pkg/rules.py": swapped})
    assert _shapes(units) == {("module", "<module>", "pkg/rules.py")}


CART = """class Cart:
    def add(self, item):
        self.items.append(item)

    def clear(self):
        self.items = []

    def size(self):
        return len(self.items)
"""


def test_a_method_moved_within_its_class_with_its_code_unchanged_is_skipped_as_moved(git_repo):
    moved = CART.replace("    def size(self):\n        return len(self.items)\n", "").replace(
        "class Cart:\n", "class Cart:\n    def size(self):\n        return len(self.items)\n\n"
    )
    moved = moved.rstrip("\n") + "\n"
    units = _cut(git_repo, {"pkg/cart.py": CART}, {"pkg/cart.py": moved})
    assert list(units) == []
    assert MOVED in _reasons(units, "pkg/cart.py")  # its own reason: no comment or whitespace changed


def test_a_whitespace_only_edit_is_still_skipped_as_whitespace(git_repo):
    tidy = "def tidy(a):\n    x=a\n    return x\n"
    units = _cut(git_repo, {"pkg/tidy.py": tidy}, {"pkg/tidy.py": tidy.replace("x=a", "x = a")})
    assert list(units) == []
    assert _reasons(units, "pkg/tidy.py") == {WHITESPACE}


# --- deleted module code is base code -------------------------------------------------------------------------------

SETTINGS = 'import os\nimport sys\n\nLIMIT = 10\nNAMES = ["a", "b"]\nMODE = "fast"\n\n\ndef f():\n    return LIMIT\n'


def test_module_lines_only_deleted_are_a_module_unit_of_base_lines(git_repo):
    head = SETTINGS.replace('NAMES = ["a", "b"]\nMODE = "fast"\n', "")
    units = _cut(git_repo, {"pkg/settings.py": SETTINGS}, {"pkg/settings.py": head})
    assert _shapes(units) == {("module", "<module>", "pkg/settings.py")}
    [unit] = units
    assert (unit.start, unit.end) == (5, 6)  # the deleted lines, at their base numbers
    assert unit.body.startswith("[base] pkg/settings.py")
    assert '   b5 | NAMES = ["a", "b"]' in unit.body and '   b6 | MODE = "fast"' in unit.body
    assert "def f():" not in unit.body.split("b6 |")[0]  # no head line read at a base number
    assert {part for *_, part in unit.spans()} <= {"base-diff", "base-body"}


def test_a_deleted_files_module_code_is_shown_as_base_lines(git_repo):
    units = _cut(git_repo, {"pkg/gone.py": "import json\n\nTABLE = {}\n"}, {"pkg/gone.py": None})
    assert _shapes(units) == {("module", "<module>", "pkg/gone.py")}
    [unit] = units
    assert unit.body.startswith("[base] pkg/gone.py")  # not empty: there is no head to read
    assert "   b1 | import json" in unit.body and "   b3 | TABLE = {}" in unit.body
    assert {part for *_, part in unit.spans()} <= {"base-diff", "base-body"}


def test_a_new_and_a_deleted_file_of_functions_alone_are_units(git_repo):
    largest = "def largest(values):\n    return max(values, default=None)\n"
    units = _cut(git_repo, {"pkg/gone.py": SMALLEST}, {"pkg/gone.py": None, "pkg/new.py": largest})
    assert _shapes(units) == {("removed", "smallest", "pkg/gone.py"), ("function", "largest", "pkg/new.py")}
