"""Unit review splits a change into units: one per changed Python function or method, one per edited module-level
block, one per deleted function. Each unit carries its own diff and body, and (with the graph) its callers, callees,
the tests that reach it, and the other changed units it calls or is called by.

These specs pin `code_intel.review.unit_review.review_units(report, *, graph=True, max_tokens=...)`: which units a
change makes, how they are named and linked, and what each carries. The fields' exact keys, the graph-off control
and the budget are specified in test_review_unit_review.py.
"""

from __future__ import annotations

from code_intel.review.engine import review
from code_intel.review.unit_review import review_units

CART = """def price_of(product):
    return product["price"]


def cart_total(items):
    return sum(price_of(p) * q for p, q in items)
"""
CHECKOUT = """from shop.cart import cart_total


def checkout(items):
    return {"total": cart_total(items)}
"""
TEST_CART = """from shop.cart import cart_total


def test_cart_total_empty():
    assert cart_total([]) == 0
"""


def _units(repo, **kwargs):
    return review_units(review(repo.path, "HEAD~1..HEAD", checks=()), **kwargs)


def _named(found, symbol: str):
    """The one unit whose qualified name is ``symbol`` (``f_17``, ``Cart.add``)."""
    [unit] = [u for u in found if u.symbol == symbol]
    return unit


def _shop(repo) -> None:
    repo.write("shop/__init__.py", "")
    repo.write("shop/cart.py", CART)
    repo.write("shop/checkout.py", CHECKOUT)
    repo.write("tests/__init__.py", "")
    repo.write("tests/test_cart.py", TEST_CART)
    repo.commit("shop")


def _change_cart_total(repo) -> None:
    repo.write("shop/cart.py", CART.replace("price_of(p) * q", "price_of(p) * max(q, 0)"))
    repo.commit("ignore negative quantities")


def test_a_one_line_change_in_a_forty_function_file_is_one_unit(git_repo):
    forty = "".join(f"def f_{i}(x):\n    return x + {i}\n\n\n" for i in range(40))  # f_i starts on line 4i + 1
    repo = git_repo()
    repo.write("shop/__init__.py", "")
    repo.write("shop/many.py", forty)
    repo.commit("forty functions")
    repo.write("shop/many.py", forty.replace("return x + 17\n", "return x - 17\n"))
    repo.commit("one line")
    [unit] = _units(repo)
    assert (unit.kind, unit.path, unit.symbol, unit.id) == ("function", "shop/many.py", "f_17", "shop/many.py:f_17:Function")
    assert unit.start <= 70 <= unit.end < 73  # the changed line, and not the next function
    parts = unit.fields()
    assert "return x - 17" in str(parts["diff"]) and "return x + 17" in str(parts["diff"])
    assert "def f_17" in str(parts["body"]) and "return x - 17" in str(parts["body"])
    assert "def f_16" not in str(parts["body"]) and "def f_18" not in str(parts["body"])


def test_a_changed_callee_and_its_changed_caller_are_two_linked_units(git_repo):
    repo = git_repo()
    repo.write("shop/__init__.py", "")
    repo.write("shop/c.py", "def price(n):\n    return n\n")
    repo.write("shop/b.py", "from shop.c import price\n\n\ndef middle(n):\n    return price(n)\n")
    repo.commit("chain")
    repo.write("shop/c.py", "def price(n):\n    return n * 2\n")
    repo.write("shop/b.py", "from shop.c import price\n\n\ndef middle(n):\n    return price(n) + 1\n")
    repo.commit("change both")
    found = _units(repo)
    assert len(found) == 2
    price, middle = _named(found, "price"), _named(found, "middle")
    assert price.id in middle.linked and middle.id in price.linked
    assert "price" in middle.fields()["linked"]


def test_an_edited_module_level_block_is_a_module_unit(git_repo):
    tax = "RATE = 0.2\n\n\ndef tax(amount):\n    return amount * RATE\n"
    repo = git_repo()
    repo.write("shop/__init__.py", "")
    repo.write("shop/tax.py", tax)
    repo.commit("tax")
    repo.write("shop/tax.py", tax.replace("RATE = 0.2", "RATE = 0.25"))
    repo.commit("raise the rate")
    [unit] = _units(repo)  # tax() reads RATE, but none of its lines changed: not a unit
    assert (unit.kind, unit.path, unit.id) == ("module", "shop/tax.py", "shop/tax.py:<module>")
    assert "RATE = 0.25" in str(unit.fields()["diff"])


def test_a_deleted_function_is_a_removed_unit_that_shows_its_base_body(git_repo):
    repo = git_repo()
    repo.write("shop/__init__.py", "")
    legacy = '\n\ndef legacy_discount(product):\n    return product.get("old_discount", 0)\n'
    repo.write("shop/cart.py", CART + legacy)
    repo.commit("with legacy")
    repo.write("shop/cart.py", CART)
    repo.commit("drop legacy_discount")
    [unit] = _units(repo)
    assert (unit.kind, unit.path, unit.symbol) == ("removed", "shop/cart.py", "legacy_discount")
    body = str(unit.fields()["body"])
    assert "def legacy_discount" in body and "old_discount" in body


def test_a_changed_method_is_a_method_unit_named_with_its_class(git_repo):
    cart = "class Cart:\n    def __init__(self):\n        self.items = []\n\n    def add(self, item):\n        self.items.append(item)\n"
    repo = git_repo()
    repo.write("shop/__init__.py", "")
    repo.write("shop/cart.py", cart)
    repo.commit("cart")
    repo.write("shop/cart.py", cart.replace("self.items.append(item)", "self.items.append(dict(item))"))
    repo.commit("copy items")
    [unit] = _units(repo)
    assert (unit.kind, unit.symbol, unit.id) == ("method", "Cart.add", "shop/cart.py:Cart.add:Method")


def test_a_unit_carries_its_callers_callees_and_the_tests_that_reach_it(git_repo):
    repo = git_repo()
    _shop(repo)
    _change_cart_total(repo)
    unit = _named(_units(repo), "cart_total")
    parts = unit.fields()
    assert "checkout" in str(parts["callers"]) and "shop/checkout.py" in str(parts["callers"])
    assert "price_of" in str(parts["callees"])
    assert "tests/test_cart.py" in str(parts["tests"])


def test_units_are_unique_and_come_in_file_then_line_order(git_repo):
    repo = git_repo()
    _shop(repo)
    repo.write("shop/cart.py", CART.replace('product["price"]', 'product["price"] * 1').replace("* q for", "* abs(q) for"))
    repo.write("shop/checkout.py", CHECKOUT.replace('{"total"', '{"currency": "EUR", "total"'))
    repo.commit("three functions in two files")
    found = _units(repo)
    assert len({u.id for u in found}) == len(found) == 3
    assert [(u.path, u.start) for u in found] == sorted((u.path, u.start) for u in found)
    assert [u.id for u in found] == [u.id for u in _units(repo)]  # the same change gives the same units


def test_a_change_with_no_python_code_has_no_units(git_repo):
    repo = git_repo()
    _shop(repo)
    repo.write("README.md", "# Shop\n")
    repo.commit("docs only")
    found = _units(repo)
    assert found == [] and any(skip["path"] == "README.md" for skip in found.skipped), found.skipped
