"""Who uses what a change touched, in the files that it does not touch: what a review of the flows around a change begins with."""

from __future__ import annotations

import pytest

from code_intel.review.engine import review
from code_intel.review.users_outside import UsedOutside, users_outside

#: language -> its files, what the change replaces in the first of them, and what the review is to say of each changed symbol
LANGUAGES = {
    "python": (
        {
            "shop/cart.py": "LIMIT = 10\n\n\nclass Cart:\n    total: int = 0\n\n\ndef pay(cart):\n    return 1\n",
            "shop/api.py": "from shop.cart import LIMIT, Cart, pay\n\n\ndef checkout(cart: Cart):\n    cart.total = 5\n    if cart.total > LIMIT:\n"
            "        return None\n    return pay(cart)\n",
        },
        {"LIMIT = 10": "LIMIT = 20", "total: int = 0": "total: int = 2", "return 1": "return 2"},
        {"LIMIT": ("reads", "shop/api.py:6"), "Cart.total": ("reads and sets", "shop/api.py:5, 6"), "pay": ("calls", "shop/api.py:8")},
    ),
    "typescript": (
        {
            "src/cart.tsx": "export const LIMIT = 10;\n\nexport interface Cart {\n  total: number;\n}\n\nexport function pay(cart: Cart): number {\n"
            "  return 1;\n}\n\nexport function useCart(): Cart {\n  return { total: 3 };\n}\n\nexport function Badge() {\n  return <b>4</b>;\n}\n",
            "src/page.tsx": 'import { Badge, LIMIT, pay, useCart, type Cart } from "./cart";\n\nexport function checkout(cart: Cart) {\n  cart.total = 5;\n'
            "  return pay(cart) > LIMIT;\n}\n\nexport function Page() {\n  const cart = useCart();\n  return <Badge />;\n}\n",
        },
        {
            "LIMIT = 10": "LIMIT = 20",
            "total: number;": "total: number; // cents",
            "return 1": "return 2",
            "total: 3": "total: 4",
            "<b>4": "<b>5",
        },
        {
            "LIMIT": ("reads", "src/page.tsx:5"),
            "Cart.total": ("sets", "src/page.tsx:4"),
            "pay": ("calls", "src/page.tsx:5"),
            "useCart": ("uses", "src/page.tsx:9"),
            "Badge": ("renders", "src/page.tsx:10"),
        },
    ),
    "go": (
        {
            "cart.go": "package shop\n\nconst Limit = 10\n\ntype Cart struct {\n\tTotal int\n}\n\nfunc Pay(c *Cart) int {\n\treturn 1\n}\n",
            "api.go": "package shop\n\nfunc Checkout(c *Cart) bool {\n\tc.Total = 5\n\treturn Pay(c) > Limit\n}\n",
        },
        {"Limit = 10": "Limit = 20", "Total int": "Total int // cents", "return 1": "return 2"},
        {"Limit": ("reads", "api.go:5"), "Cart.Total": ("sets", "api.go:4"), "Pay": ("calls", "api.go:5")},
    ),
    "rust": (
        {
            "src/cart.rs": "pub const LIMIT: u8 = 10;\n\npub struct Cart {\n    pub total: u8,\n}\n\npub fn pay(cart: &Cart) -> u8 {\n    1\n}\n",
            "src/api.rs": "use crate::cart::{pay, Cart, LIMIT};\n\npub fn checkout(cart: &mut Cart) -> bool {\n    cart.total = 5;\n"
            "    pay(cart) > LIMIT\n}\n",
            "src/lib.rs": "mod api;\nmod cart;\n",
            "Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n',
        },
        {"= 10": "= 20", "pub total: u8,": "pub total: u8, // cents", "    1\n": "    2\n"},
        {"LIMIT": ("reads", "src/api.rs:5"), "Cart.total": ("sets", "src/api.rs:4"), "pay": ("calls", "src/api.rs:5")},
    ),
}


def _changed(repo, files: dict[str, str], replaced: dict[str, str]):
    for path, text in files.items():
        repo.write(path, text)
    repo.commit("a shop")
    path, text = next(iter(files.items()))
    for old, new in replaced.items():
        assert old in text
        text = text.replace(old, new)
    repo.write(path, text)
    repo.commit("other numbers")
    return repo


def _found(repo) -> dict[tuple[str, str], UsedOutside]:
    """By name and by what became of it."""
    return {(one.name, one.change): one for one in users_outside(review(repo.path, "HEAD~1..HEAD").context)}


@pytest.mark.parametrize("language", LANGUAGES)
def test_who_uses_what_changed_with_file_and_line_and_what_is_done_there(git_repo, language):
    files, replaced, expected = LANGUAGES[language]
    rows = {
        name: [(" and ".join(u.does), f"{u.path}:{', '.join(map(str, u.lines))}") for u in one.users]
        for (name, _), one in _found(_changed(git_repo("shop"), files, replaced)).items()
    }
    assert rows == {name: [row] for name, row in expected.items()}


def test_the_users_come_with_their_code_the_nearest_first_and_tests_last(git_repo):
    long = "".join(f"    row{n} = {n}\n" for n in range(50))
    files = {
        "shop/cart/pay.py": "def pay(cart):\n    return 1\n",
        "web/page.py": "from shop.cart.pay import pay\n\n\n@cached\ndef page(cart):\n    return pay(cart)\n",
        "shop/cart/near.py": f"from shop.cart.pay import pay\n\n\ndef near(cart):\n{long}    pay(cart)\n    return pay(cart)\n",
        "shop/cart/test_pay.py": "from shop.cart.pay import pay\n\n\ndef test_pay():\n    assert pay(None)\n",
    }
    [near, page, test] = _found(_changed(git_repo("shop"), files, {"return 1": "return 2"}))["pay", "modified"].users
    assert (near.name, near.lines, page.name, test.name, test.test) == ("near", [55, 56], "page", "test_pay", True)
    assert near.code.splitlines()[:4] == ["    4 | def near(cart):", "...", "   51 |     row46 = 46", "   52 |     row47 = 47"], near.code
    assert (
        near.code.endswith("   55 |     pay(cart)\n   56 |     return pay(cart)")
        and page.code == "    4 | @cached\n    5 | def page(cart):\n    6 |     return pay(cart)"
    )


def test_who_still_finds_what_moved_has_not_lost_it(git_repo):
    """`web/api.py` never says the class that got another name: it finds the field by the function that gives one."""
    files = {
        "shop/cart.py": "class Cart:\n    total: int = 0\n\n\ndef load() -> Cart:\n    return Cart()\n",
        "web/api.py": "from shop.cart import load\n\n\ndef checkout():\n    return load().total\n",
        "web/old.py": "from shop.cart import Cart\n\n\ndef old(cart: Cart):\n    return cart.total\n",
    }
    found = _found(_changed(git_repo("shop"), files, {"Cart": "Basket"}))
    assert [(u.path, u.lines) for u in found["Basket.total", "added"].users] == [("web/api.py", [5])]
    assert [(u.path, u.lines) for u in found["Cart.total", "removed"].users] == [("web/old.py", [5])]


def test_a_function_that_moved_has_its_users_at_the_new_place(git_repo):
    pay = "def pay(cart):\n    row = cart.rows\n    return sum(row)\n"
    repo = git_repo("shop")
    repo.write("shop/cart.py", pay)
    repo.write("web/api.py", "from shop.cart import pay\n\n\ndef checkout(cart):\n    return pay(cart)\n")
    repo.commit("a shop")
    repo.write("shop/cart.py", "from shop.till import pay\n")
    repo.write("shop/till.py", pay)
    repo.commit("a till")
    [one] = users_outside(review(repo.path, "HEAD~1..HEAD").context)
    assert (one.path, one.change, [u.path for u in one.users]) == ("shop/till.py", "moved", ["web/api.py"])


def test_what_only_may_be_a_use_says_so(git_repo):
    files = {
        "shop/cart.py": "class Cart:\n    def settle_all(self):\n        return 1\n",
        "web/api.py": "def checkout(cart):\n    return cart.settle_all()\n",
    }
    [user] = _found(_changed(git_repo("shop"), files, {"return 1": "return 2"}))["Cart.settle_all", "modified"].users
    assert user.may and user.does == ["calls"]
