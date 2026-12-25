"""Unit review's units (code_intel.review.unit_review): boundaries from the diff and the syntax trees, graph items on
top, the prompt's field text, the budget and the spans shown."""

from __future__ import annotations

import pytest

from code_intel.review.engine import review
from code_intel.review.unit_review import FIELDS, GRAPH_FIELDS, review_units
from code_intel.tests.conftest import GitRepo

PRICING = 'TAX = 0.1\n\n\ndef price_of(item):\n    return item["price"]\n'
CART = '''from shop.pricing import price_of, TAX


def helper(x):
    return x


def total(items):
    """Sum the items."""
    s = 0
    for i in items:
        s += price_of(i)
    return s


class Cart:
    size = 0

    def add(self, item):
        self.size += 1
        return total([item])


def outer():
    def inner():
        return 1
    return inner()


def move_me(v):
    return v + 1


def tidy(a):
    x=a
    return x


def legacy():
    return 1
'''
CHECKOUT = "from shop.cart import total\n\n\ndef checkout(items):\n    amount = total(items)\n    return amount * 2\n"
TEST = 'from shop.cart import total\n\n\ndef test_total():\n    assert total([{"price": 1}]) == 1\n'


def _head_cart() -> str:
    text = CART.replace("s += price_of(i)", "s += price_of(i) * (1 + TAX)").replace("self.size += 1", "self.size += 2")
    text = text.replace("    size = 0\n", "    size = 1\n").replace(
        "        return 1\n    return inner()", "        return 2\n    return inner()"
    )
    text = text.replace("def helper(x):\n    return x", 'def helper(x):\n    """Return x."""\n    return x').replace(
        "    x=a\n", "    x = a\n"
    )
    text = text.replace("\n\ndef move_me(v):\n    return v + 1\n", "")
    return text.replace("\n\ndef legacy():\n    return 1\n", "")


@pytest.fixture(scope="module")
def shop(tmp_path_factory):
    repo = GitRepo(tmp_path_factory.mktemp("units") / "shop")
    files = {
        "shop/__init__.py": "",
        "shop/pricing.py": PRICING,
        "shop/cart.py": CART,
        "shop/checkout.py": CHECKOUT,
        "tests/__init__.py": "",
        "tests/test_cart.py": TEST,
        "README.md": "shop\n",
    }
    for path, text in files.items():
        repo.write(path, text)
    repo.commit("base")
    repo.write("shop/cart.py", _head_cart())
    repo.write("shop/pricing.py", PRICING.replace("0.1", "0.2") + "\n\ndef move_me(v):\n    return v + 1\n")
    repo.write("README.md", "shop, the package\n")
    repo.commit("head")
    return repo


@pytest.fixture(scope="module")
def report(shop):
    """The review of that one change: the tests read it, none changes it."""
    return review(shop.path, "HEAD~1..HEAD", checks=())


def _by_symbol(units):
    return {u.symbol: u for u in units}


def test_one_unit_per_changed_definition_and_the_rest_skipped(report):
    units = review_units(report)
    got = {(u.kind, u.symbol, u.path) for u in units}
    assert got == {
        ("function", "total", "shop/cart.py"),
        ("method", "Cart.add", "shop/cart.py"),
        ("class", "Cart", "shop/cart.py"),  # the field line outside its methods
        ("function", "outer", "shop/cart.py"),  # the nested def folds into it
        ("removed", "legacy", "shop/cart.py"),
        ("function", "move_me", "shop/pricing.py"),  # moved from cart.py: one unit at its new place
        ("module", "<module>", "shop/pricing.py"),  # TAX
    }
    reasons = {(s["path"], s["reason"].split(" ")[0]) for s in units.skipped}
    assert ("README.md", "not") in reasons  # not a Python file
    assert ("shop/cart.py", "comments,") in reasons  # helper's new docstring, tidy's whitespace
    assert [u.symbol for u in units] == [u.symbol for u in sorted(units, key=lambda u: (u.path, u.start, u.id))]


def test_a_unit_shows_its_own_lines_and_its_body(report):
    u = _by_symbol(review_units(report))
    total = u["total"]
    assert "   b12 -          s += price_of(i)" in total.diff and "    13 +          s += price_of(i) * (1 + TAX)" in total.diff
    assert "self.size" not in total.diff  # Cart.add's line is Cart.add's
    assert total.body.splitlines()[1].startswith("    9 | def total(items):") and total.body.rstrip().endswith("return s")
    assert u["legacy"].body.startswith("[base] shop/cart.py") and "  b40 |     return 1" in u["legacy"].body
    assert "@@ shop/cart.py" in u["move_me"].diff and "@@ shop/pricing.py" in u["move_me"].diff
    assert "return 2" in u["outer"].diff and "   b26 -          return 1" in u["outer"].diff
    assert "size = 1" in u["Cart"].body and "self.size" not in u["Cart"].body  # the class header and fields, not its methods
    assert "def price_of" not in u["<module>"].body and "TAX = 0.2" in u["<module>"].body


def test_the_graph_attaches_items_in_the_prompts_format(report):
    u = _by_symbol(review_units(report))
    f = u["total"].fields()
    assert f["unit"] == "total (shop/cart.py:9-14)"
    assert f["callers"].splitlines() == ["shop/checkout.py:5 in checkout:  amount = total(items)", "        return amount * 2"]
    assert f["callees"].endswith("shop/pricing.py:4:  def price_of(item):") and "shop/cart.py:13:" in f["callees"]
    assert "tests/test_cart.py" in f["tests"]
    assert f["linked"] == "called_by Cart.add (shop/cart.py:20)"  # a changed caller is a linked unit, not a caller
    assert u["Cart.add"].linked == [u["total"].id]
    assert ("shop/checkout.py", 5, 6, "caller") in u["total"].spans()
    assert ("shop/cart.py", 12, 12, "base-diff") in u["total"].spans() and ("shop/cart.py", 13, 13, "diff") in u["total"].spans()
    assert {part for *_, part in u["legacy"].spans()} <= {"base-diff", "base-body", "base-caller", "base-callee", "linked", "base-linked"}


def test_without_the_graph_the_units_are_the_same_minus_items(shop, report):
    with_graph = review_units(report)
    without = review_units(report, graph=False)
    no_graphs = review_units(review(shop.path, "HEAD~1..HEAD", graphs=False), repo=shop.path)

    def core(units):
        return [(u.id, u.symbol, u.path, u.kind, u.start, u.end, u.diff, u.body) for u in units]

    assert core(with_graph) == core(without) == core(no_graphs)
    for unit in without:
        assert not unit.items and unit.linked == []
        assert [unit.fields()[k] for k in GRAPH_FIELDS] == [None, None, None, None]  # nothing outside the unit shown
        assert unit.fields()["contracts"] is None  # not asked for
    assert review_units(review(shop.path, "HEAD~1..HEAD", graphs=False)) == []  # no context and no repo: nothing


def test_the_budget_keeps_diff_and_body_and_names_the_cut(report):
    full = _by_symbol(review_units(report))["total"]
    assert not full.cut
    tight = _by_symbol(review_units(report, max_tokens=40))["total"]
    assert tight.diff == full.diff and tight.body == full.body
    assert tight.cut and all(c.split(":")[0] in FIELDS[3:] for c in tight.cut)
    assert any(line.endswith("more)") for v in tight.fields().values() if v for line in v.splitlines())


def test_fields_are_exactly_the_prompts(report):
    for unit in review_units(report):
        assert tuple(unit.fields()) == FIELDS
        assert unit.tokens > 0


def test_a_huge_body_keeps_signature_changes_and_exits(git_repo):
    repo = git_repo("big")
    body = "".join(f"    v{i} = {i}\n" for i in range(1500))
    repo.write("big/__init__.py", "")
    repo.write("big/core.py", f'def huge(a):\n    """Do many things."""\n{body}    if a:\n        raise ValueError(a)\n    return v0\n')
    repo.commit("base")
    repo.write(
        "big/core.py",
        f'def huge(a):\n    """Do many things."""\n{body.replace("v300 = 300", "v300 = -300")}    if a:\n        raise ValueError(a)\n    return v0\n',
    )
    repo.commit("head")
    [u] = review_units(review(repo.path, "HEAD~1..HEAD", checks=()))
    text = u.body
    assert "    1 | def huge(a):" in text and "v300 = -300" in text and "raise ValueError(a)" in text and "return v0" in text
    assert "v100 = 100" not in text and "lines …" in text
    shown = [(a, b) for _, a, b, part in u.spans() if part == "body"]
    assert any(a <= 303 <= b for a, b in shown) and not any(a <= 103 <= b for a, b in shown)


def test_a_side_that_does_not_parse_makes_one_module_unit(git_repo):
    repo = git_repo("broken")
    repo.write("broken/__init__.py", "")
    repo.write("broken/core.py", "def keep(a):\n    return a\n\n\ndef also(b):\n    return b\n")
    repo.commit("base")
    repo.write("broken/core.py", "def keep(a):\n    return a +\n\n\ndef also(b):\n    return b\n")
    repo.commit("head")
    units = review_units(review(repo.path, "HEAD~1..HEAD", checks=()))
    assert [(u.kind, u.symbol) for u in units] == [("module", "<module>")]  # no def reads as removed
