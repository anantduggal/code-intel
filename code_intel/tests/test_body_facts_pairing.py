"""body_facts pairs a changed test or try with the one it replaced even when what it guards changed too.

A test is paired with its base twin by kind and by the first statement it guards, and a try by its first statement.
When that statement changed as well, the pair was lost: the changed test said nothing, a guard whose test changed read
as removed, and a try whose first statement changed read as removed, its handlers never compared (a widened one
missed, an unchanged quiet one reported as newly quiet). Now the tests (and tries) still unpaired are matched in line
order when both sides have as many with the same key: the kind, where it sits (the statements holding it) and the type
of the first statement it guards. A guard removed while an unrelated one is added elsewhere never pairs.
"""

from __future__ import annotations

import textwrap

from code_intel.review.body_facts import body_facts


def _facts(base: str, head: str) -> list[tuple[int, str]]:
    return [(f.line, f.kind) for f in body_facts("pkg/m.py", textwrap.dedent(base), textwrap.dedent(head))]


def _what(base: str, head: str, kind: str) -> list[str]:
    return [f.what for f in body_facts("pkg/m.py", textwrap.dedent(base), textwrap.dedent(head)) if f.kind == kind]


SUM = """\
def total(xs, limit):
    out = 0
    for x in xs:
        if x < limit:
            out += x
    return out
"""


def test_a_test_changed_with_the_statement_it_guards_is_a_changed_condition():
    head = SUM.replace("if x < limit:", "if x <= limit:").replace("out += x\n", "out += x * 2\n")
    assert _facts(SUM, head) == [(4, "condition_changed")]
    assert _what(SUM, head, "condition_changed") == ["if test `x < limit` -> `x <= limit`"]


GUARD = """\
def pick(x):
    if x > 0:
        return "pos"
    return "neg"
"""


def test_a_guard_whose_test_and_exit_changed_is_a_changed_condition_not_a_removed_guard():
    head = GUARD.replace("if x > 0:", "if x >= 0:").replace('return "pos"', 'return "nonneg"')
    assert _facts(GUARD, head) == [(2, "condition_changed")]


READ = """\
def read(path):
    try:
        data = open(path).read()
    except FileNotFoundError:
        raise RuntimeError(path)
    return data
"""


def test_a_try_whose_first_statement_changed_still_has_its_widened_handler_stated():
    head = READ.replace("open(path).read()", "open(path, encoding='utf-8').read()").replace("FileNotFoundError", "Exception")
    assert _facts(READ, head) == [(4, "except_widened")]
    assert _what(READ, head, "except_widened") == ["`except FileNotFoundError` -> `except Exception`"]


QUIET = """\
def load(path):
    try:
        data = open(path).read()
    except OSError:
        return ""
    return data
"""


def test_a_try_whose_first_statement_changed_is_neither_removed_nor_newly_quiet():
    head = QUIET.replace("open(path).read()", "open(path, encoding='utf-8').read()")
    assert _facts(QUIET, head) == []


def test_tests_are_not_paired_by_order_when_one_side_has_more_of_that_kind():
    base = SUM
    head = SUM.replace(
        "if x < limit:\n            out += x\n", "if x <= limit:\n            out += x * 2\n        if x:\n            out -= 1\n"
    )
    assert [k for _, k in _facts(base, head)] == []  # one base test, two head tests: which replaced it is a guess


def test_a_guard_or_a_try_that_is_gone_is_still_a_removed_guard():
    gone_guard = GUARD.replace('    if x > 0:\n        return "pos"\n', "")
    assert _facts(GUARD, gone_guard) == [(2, "guard_removed")]
    gone_try = "def read(path):\n    data = open(path).read()\n    return data\n"
    assert [k for _, k in _facts(READ, gone_try)] == ["guard_removed"]


def test_a_removed_guard_never_pairs_with_an_unrelated_new_test_in_a_loop():
    base = """\
    def score(x, y):
        if x is None:
            return 0
        out = x * 2
        for i in range(3):
            out += i
        return out
    """
    head = """\
    def score(x, y):
        out = x * 2
        for i in range(3):
            if i == y:
                continue
            out += i
        return out
    """
    assert _facts(base, head) == [(2, "guard_removed")]


def test_a_removed_try_never_pairs_with_an_unrelated_new_try():
    base = """\
    def parse(p):
        try:
            x = int(p)
        except ValueError:
            return None
        return x
    """
    head = """\
    def parse(p):
        x = int(p)
        try:
            send(x)
        except OSError:
            pass
        return x
    """
    assert "guard_removed" in [k for _, k in _facts(base, head)]


MODULE = """\
import json

try:
    CONFIG = json.load(open("a.json"))
except OSError:
    CONFIG = {}
"""


def test_a_module_level_try_whose_first_statement_changed_is_not_newly_quiet():
    head = MODULE.replace('open("a.json")', 'open("a.json", encoding="utf-8")')
    assert [k for _, k in _facts(MODULE, head) if k.startswith("except")] == []
