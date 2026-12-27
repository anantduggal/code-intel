"""A review claims of a line that it does not fit any more only where that is so. The rest of what uses a change stands there with its question."""

from __future__ import annotations

import re

import pytest

from code_intel.review import flows
from code_intel.review.sources import WORKTREE
from code_intel.review.start import front

PRICE = (
    "package price\n\ntype Shop interface{ Fill(n int) int }\n\nfunc Take(s Shop) int { return s.Fill(1) }\n\nfunc Of(n int) int { return n }\n\n"
    "func Print(v interface{}) {}\n\nvar Limit = 1\n\nfunc Tax(n int) int { return n }\n"
)
CHANGED = [
    ("Fill(n int)", "Fill(n, rate int)"),
    ("s.Fill(1)", "s.Fill(1, 2)"),
    ("Of(n int) int { return n }", "Of(count int) int { return count }"),
    ("v interface{}", "v any"),
    ("Limit = 1", "Limit = 2"),
    ("Tax(n int)", "Tax(n, by int)"),
]
#: By its line: what the user of ``price`` does, and of what a claim speaks
USES = {
    "func takes() int { return price.Take(own{}) }": ["Shop.Fill"],
    "func hands(s price.Shop) int { return price.Take(s) }": [],
    "func of() int { return price.Of(1) }": [],
    "func prints() { price.Print(1) }": [],
    "func limits() int { return price.Limit }": [],
    "func taxes() int { return price.Tax(1) }": ["Tax"],
}
OTHER = 'package shop\n\nimport "shop/price"\n\nfunc with() int { return price.Tax(1) }\n'


@pytest.mark.parametrize("change", ["a commit", "open edits", "open edits, and a user that is hidden from git"])
def test_only_what_does_not_fit_is_claimed(git_repo, change: str) -> None:
    lines = ["package shop", "", 'import "shop/price"', "", "type own struct{}", "", "func (own) Fill(n int) int { return n }", "", *USES]
    now = PRICE
    for old, new in CHANGED:
        assert now.count(old) == 1
        now = now.replace(old, new)
    repo = git_repo("shop")
    for path, text in {
        "go.mod": "module shop\n\ngo 1.22\n",
        "price/price.go": PRICE,
        "use.go": "\n".join(lines) + "\n",
        "with.go": OTHER,
    }.items():
        repo.write(path, text)
    repo.commit("before")
    repo.write("price/price.go", now)
    repo.write("with.go", OTHER.replace("Tax(1)", "Tax(1, 2)"))
    if change == "a commit":
        repo.commit("after")
    if "hidden" in change:  # what git holds of it is what is reviewed
        repo.git("update-index", "--skip-worktree", "use.go")
        repo.write("use.go", "// my own\n" + "\n".join(lines).replace("Tax(1)", "Tax(1, 7)") + "\n")
    with flows.graphs(repo.path, *(("HEAD~1", "HEAD") if change == "a commit" else ("HEAD", WORKTREE))) as (report, _):
        assert report.context is not None
        found = front(report.context)
    assert not found.failed
    claims = {(place.path, line): place.claims for place in found.places if place.claims for line in place.lines}
    said = {
        line: [name for name in ("Shop.Fill", "Tax", "Of", "Print", "Limit") if re.search(rf"\b{name}\b", claims.get(("use.go", n), ""))]
        for n, line in enumerate(lines, 1)
        if line in USES
    }
    assert said == USES and {path for path, _ in claims} == {"use.go"}
    asked = {line for place in found.places if place.path == "use.go" and not place.claims for line in place.lines}
    assert {lines.index(line) + 1 for line, names in USES.items() if not names} - {
        lines.index("func hands(s price.Shop) int { return price.Take(s) }") + 1
    } <= asked


CART = """class Empty(Exception): ...


def total(items):
    return sum(items)


def lines(items):
    return [str(item) for item in items]


def first(items):
    raise KeyError(items)


def parts(items):
    return {"net": 1, "tax": 2}


def declared(items) -> "int | None":
    return len(items)


def chosen(items):
    return max(items) if items else None


def middle(items):
    return items[1]


def rows(items):
    return list(items)
"""
GIVES = [
    ("    return sum(items)", "    if not items:\n        return None\n    return sum(items)"),
    ("    return [str(item) for item in items]", "    for item in items:\n        yield str(item)"),
    ("raise KeyError(items)", "raise Empty(items)"),
    ('{"net": 1, "tax": 2}', '{"net": 1}'),
    ("    return len(items)", "    if not items:\n        return None\n    return len(items)"),
    ("    return max(items) if items else None", "    if not items:\n        return None\n    return max(items)"),
    ("    return items[1]", "    return items[1] if items[1:] else None"),
    ("    return list(items)", "    if not items:\n        return None\n    return list(items)"),
]
#: What a caller does, and what the claim says of it
DOES = {
    "def adds(items):\n    return cart.total(items) + 1\n": "does arithmetic on the result without a None check",
    "def looks(items):\n    due = cart.total(items)\n    return 0 if due is None else due + 1\n": "",
    "def hands_on(items):\n    return cart.total(items)\n": "",
    "def counts(items):\n    return len(cart.lines(items))\n": "takes len() of the result",
    "def walks(items):\n    return [line for line in cart.lines(items)]\n": "",
    "def handles(items):\n    try:\n        return cart.first(items)\n    except KeyError:\n        return None\n": "",  # a function that ``first`` calls can raise it
    "def reads(items):\n    return cart.parts(items)['tax']\n": "reads the key 'tax' of the result",
    "def asks(items):\n    return cart.total(items) is not None\n": "",
    "def asks_none(items):\n    return 1 if cart.total(items) is None else 2\n": "",
    "def equals(items):\n    return cart.total(items) == 3\n": "",
    "def orders(items):\n    return cart.total(items) > 3\n": "compares the result without a None check",
    "def was_told(items):\n    return cart.declared(items) + 1\n": "",
    "def had_it(items):\n    return cart.chosen(items) + 1\n": "",
    "def has_it_now(items):\n    return cart.middle(items) + 1\n": "does arithmetic on the result without a None check",
    "def seeks(items):\n    return 3 in cart.rows(items)\n": "looks for something in the result without a None check",
    "def reads_net(items):\n    return cart.parts(items)['net']\n": "",
    "def asks_for(items):\n    return cart.parts(items).get('tax', 2)\n": "may not fit `parts` any more: it no longer returns the key(s) 'tax'",
    "def keeps_it(items):\n    of = cart.parts(items)\n    return of.get('tax') or of['tax']\n": "does not fit `parts` any more: it no longer returns the key(s) 'tax'",
}


@pytest.mark.parametrize("path", ["shop.py", "shop.ts"])
def test_each_call_is_claimed_of_the_function_that_it_calls(git_repo, path) -> None:
    """Two functions of one file change, and one other calls both, each on a line of its own."""
    if path.endswith(".py"):
        lib, use = (
            "def first({}):\n    return 1\n\n\ndef second({}):\n    return 2\n",
            "import shop\n\n\ndef both():\n    a = shop.first()\n    return a + shop.second()\n",
        )
        old, new = lib.format("", ""), lib.format("n", "n")
    else:
        lib, use = (
            "export function first({}) {{ return 1; }}\nexport function second({}) {{ return 2; }}\n",
            "import { first, second } from './shop';\n\n\nexport function both() {\n  const a = first();\n  return a + second();\n}\n",
        )
        old, new = lib.format("", ""), lib.format("n: number", "n: number")
    repo = git_repo("shop")
    repo.write(path, old)
    repo.write(f"use{path[4:]}", use)
    repo.commit("before")
    repo.write(path, new)
    repo.commit("after")
    with flows.graphs(repo.path, "HEAD~1", "HEAD") as (report, _):
        assert report.context is not None
        claimed = [place for place in front(report.context).places if place.claims]
    said = {line: [name for name in ("first", "second") if f"`{name}`" in place.claims] for place in claimed for line in place.lines}
    assert said == {5: ["first"], 6: ["second"]}, claimed


def test_what_a_function_gives_back_now_is_claimed_only_of_who_cannot_take_it(git_repo) -> None:
    now = CART
    for old, new in GIVES:
        assert now.count(old) == 1
        now = now.replace(old, new)
    repo = git_repo("shop")
    names = [text[4 : text.index("(")] for text in DOES]
    for name, text in zip(names, DOES):
        repo.write(f"{name}.py", f"import cart\n\n\n{text}")
    repo.write("tests/test_cart.py", "import cart\n\n\ndef test_total():\n    assert cart.total([1]) + 1 == 2\n")
    repo.write("cart.py", CART)
    repo.commit("before")
    repo.write("cart.py", now)
    repo.commit("after")
    with flows.graphs(repo.path, "HEAD~1", "HEAD") as (report, _):
        assert report.context is not None
        claimed = [place for place in front(report.context).places if place.claims]
    said = {place.path: place.claims for place in claimed}
    wrong = {
        n: said.get(f"{n}.py", "")
        for n, says in zip(names, DOES.values())
        if says not in (what := said.get(f"{n}.py", "")) or bool(what) != bool(says)
    }
    assert not wrong and set(said) == {f"{n}.py" for n, says in zip(names, DOES.values()) if says}, (wrong, said)
