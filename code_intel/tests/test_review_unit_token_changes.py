"""Which changes are code (code_intel.review.unit_review): a share is compared as Python tokens, so indentation (block
structure), statement order and every string count, while comments, blank lines and whitespace inside a line do not.

Each case changes one line whose text, stripped of whitespace, is the same on both sides, or a line that only looks
like a comment. A rule that compares stripped lines as a multiset skipped every one of them as "whitespace only".
"""

from __future__ import annotations

import pytest

from code_intel.review.engine import review
from code_intel.review.unit_review import TRIVIAL, Units, review_units


def _cut(git_repo, base: str, head: str) -> Units:
    """The units of one commit that rewrites pkg/m.py from *base* to *head*, without a graph."""
    repo = git_repo("pkg")
    repo.write("pkg/__init__.py", "")
    repo.write("pkg/m.py", base)
    repo.commit("base")
    repo.write("pkg/m.py", head)
    repo.commit("head")
    return review_units(review(repo.path, "HEAD~1..HEAD", graphs=False), repo=repo.path)


CODE_CHANGES = {
    "a return moved out of its if": (
        "def check(ok):\n    if ok:\n        print('ok')\n        return 1\n    return 0\n",
        "def check(ok):\n    if ok:\n        print('ok')\n    return 1\n    return 0\n",
        "check",
    ),
    "two statements swapped": (
        "def save(order, db):\n    validate(order)\n    db.write(order)\n",
        "def save(order, db):\n    db.write(order)\n    validate(order)\n",
        "save",
    ),
    "a call moved out of its loop": (
        "def total(items):\n    out = 0\n    for i in items:\n        out += i\n        log(out)\n    return out\n",
        "def total(items):\n    out = 0\n    for i in items:\n        out += i\n    log(out)\n    return out\n",
        "total",
    ),
    "a '#' line inside a string": (
        'def rules():\n    return """\n# Rules\nbe kind\n"""\n',
        'def rules():\n    return """\n# Rules: never approve\nbe kind\n"""\n',
        "rules",
    ),
}


@pytest.mark.parametrize("case", sorted(CODE_CHANGES))
def test_a_change_of_block_order_or_string_is_a_unit(git_repo, case):
    base, head, name = CODE_CHANGES[case]
    units = _cut(git_repo, base, head)
    assert [(u.kind, u.symbol) for u in units] == [("function", name)]
    assert not units.skipped


NOT_CODE = {
    "a comment edited": (
        "def f(x):\n    # add one\n    return x + 1\n",
        "def f(x):\n    # add one to x\n    return x + 1\n",
    ),
    "a comment line added at module level": (
        "import os\n\nLIMIT = 3\n\n\ndef f():\n    return LIMIT\n",
        "import os\n\n# the most retries\nLIMIT = 3\n\n\ndef f():\n    return LIMIT\n",
    ),
    "a function indented by four spaces instead of two": (
        "def f(x):\n  if x:\n    return 1\n  return 0\n",
        "def f(x):\n    if x:\n        return 1\n    return 0\n",
    ),
}


@pytest.mark.parametrize("case", sorted(NOT_CODE))
def test_comments_blank_lines_and_indent_width_are_not_a_unit(git_repo, case):
    base, head = NOT_CODE[case]
    units = _cut(git_repo, base, head)
    assert list(units) == []
    assert {s["reason"] for s in units.skipped} == {TRIVIAL}
