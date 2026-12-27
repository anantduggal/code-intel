"""Which lines a text shows with their code; and that the tools say how many places had no room in their answer."""

from __future__ import annotations

import re

import pytest

from code_intel.review import flows
from code_intel.review.code_of import callers, search
from code_intel.tests.lines_shown import opened

CART = "def total(items):\n    if not items:\n        return 0\n    return sum(items)\n"


USER = "from cart import total\n\n\ndef pay_{n}(items):\n    return total(items) + {n}\n"


FILES = {"shop/pay.py", "app/(shop)/page.tsx", "b.py"}


@pytest.mark.parametrize(
    ("text", "seen"),
    [
        ("  calls: pay (shop/pay.py:4)\n    4 | def pay():\n...\n    9 |     total()", {"shop/pay.py": {4, 9}}),
        ("  uses it (this one, or another of that name): pay (shop/pay.py:4)\n    4 | def pay():", {"shop/pay.py": {4}}),
        ("x  (b.py:1), the code at shop/pay.py:4-5\n    4 | a\n    5 | b", {"shop/pay.py": {4, 5}}),
        ("Page  (app/(shop)/page.tsx:3)\n    3 | a", {"app/(shop)/page.tsx": {3}}),
        ("### shop/pay.py\n    1 | a\n    2 | b", {"shop/pay.py": {1, 2}}),
        ("  (shop/pay.py:7)  total()  [in pay]", {"shop/pay.py": {7}}),
        ("    reads it: pay  (shop/pay.py:4)  9 |     cart.paid", {"shop/pay.py": {9}}),
        ("  pay (Function)  (shop/pay.py:4-9)\n1  shop/pay.py:pay:Function  (shop/pay.py:4)", {}),
        ("  used by shop/pay.py:pay:Function  (shop/pay.py:4): total()", {}),
        ("x  (b.py:1)\nsomething else\n    4 | a", {}),
        ("x  (gone.py:1)\n    4 | a", {}),
    ],
)
def test_opened_is_what_stands_there_with_its_code(text, seen):
    assert {path: lines for path, lines in opened(text, FILES).items() if lines} == seen


def test_a_line_that_a_search_cut_is_not_opened():
    text = "  (b.py:7)  (90 more characters) … x = total(y) … (400 more characters)   [in pay]"
    assert not any(opened(text, FILES).values())


def test_callers_and_search_say_how_many_places_had_no_room(git_repo):
    repo = git_repo("shop")
    repo.write("cart.py", CART)
    for n in range(100):
        repo.write(f"pay_{n:03}.py", USER.format(n=n))
    repo.commit("before")
    repo.write("cart.py", CART.replace("return 0", "return None"))
    repo.commit("after")
    with flows.graphs(repo.path, "HEAD~1", "HEAD") as (report, _change):
        assert report.context is not None
        ix = report.context.hix
        for text in (callers(ix, "total"), search(ix, r"return total\(")):
            shown = {path for path, lines in opened(text, set(ix.snap.files)).items() if 5 in lines}
            [more] = re.findall(r"^\.\.\. (\d+) more\b", text, re.M)
            assert 0 < len(shown) < 100 and len(shown) + int(more) == 100, text
            rest = set(re.findall(r"pay_\d+\.py", text.partition(" more, by file: ")[2]))  # callers names the first twenty of them
            assert not rest & shown and len(rest) == (20 if "by file: " in text else 0), text
