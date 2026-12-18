"""Unit review with several defs of one name in a file: ``@overload`` signatures fold into their implementation, and a
base def is paired with the head def it became, so adding or removing one def never makes another read as removed."""

from __future__ import annotations

from code_intel.review.engine import review
from code_intel.review.unit_review import review_units

STUB_A = "@overload\ndef total(items: list[int]) -> int: ...\n\n\n"
STUB_B = "@overload\ndef total(items: list[float]) -> float: ...\n\n\n"
IMPL = '''def total(items):
    """Sum the items."""
    s = 0
    for i in items:
        s += i
    return s
'''
CHECKOUT = "from shop.cart import total\n\n\ndef checkout(items):\n    return total(items) * 2\n"


def _shop(git_repo, base: str, head: str, name: str = "shop"):
    repo = git_repo(name)
    repo.write("shop/__init__.py", "")
    repo.write("shop/checkout.py", CHECKOUT)
    repo.write("shop/cart.py", base)
    repo.commit("base")
    repo.write("shop/cart.py", head)
    repo.commit("head")
    return repo


def _units(repo, **kw):
    return review_units(review(repo.path, "HEAD~1..HEAD", checks=()), **kw)


HEADER = "from typing import overload\n\n\n"


def test_a_stub_added_before_the_implementation_is_a_change_of_the_implementation(git_repo):
    repo = _shop(git_repo, HEADER + STUB_A + IMPL, HEADER + STUB_A + STUB_B + IMPL)
    units = _units(repo)
    assert [(u.kind, u.id) for u in units] == [("function", "shop/cart.py:total:Function")]  # the graph's id: no @line
    (u,) = units
    assert u.graph and "checkout" in u.fields()["callers"]  # the implementation's callers, not a bodiless stub's
    assert "+  def total(items: list[float]) -> float: ..." in u.diff
    assert "def total(items: list[int]) -> int: ..." in u.body and "return s" in u.body  # every signature, and the code


def test_a_stub_removed_before_the_implementation_never_reads_as_the_implementation_removed(git_repo):
    base = HEADER + STUB_A + STUB_B + IMPL
    head = HEADER + STUB_B + IMPL.replace("s += i", "s += abs(i)")
    units = _units(_shop(git_repo, base, head))
    assert [(u.kind, u.symbol) for u in units] == [("function", "total")]  # no "removed" total, no duplicate id
    (u,) = units
    assert "-  def total(items: list[int]) -> int: ..." in u.diff and "+          s += abs(i)" in u.diff
    assert "[base]" not in u.body and u.graph


def test_without_the_graph_folded_units_are_the_same_minus_items(git_repo):
    repo = _shop(git_repo, HEADER + STUB_A + IMPL, HEADER + STUB_A + STUB_B + IMPL)
    with_graph, without = _units(repo), _units(repo, graph=False)
    no_graphs = review_units(review(repo.path, "HEAD~1..HEAD", graphs=False), repo=repo.path)

    def core(units):
        return [(u.id, u.symbol, u.path, u.kind, u.start, u.end, u.diff, u.body) for u in units]

    assert core(with_graph) == core(without) == core(no_graphs)


def test_stubs_with_no_implementation_stay_their_own_units(git_repo):
    base = (
        "from typing import Protocol, overload\n\n\nclass PriceSource(Protocol):\n"
        "    @overload\n    def price(self, sku: str) -> int: ...\n\n"
        "    @overload\n    def price(self, sku: int) -> int: ...\n"
    )
    repo = _shop(git_repo, base, base.replace("sku: int) -> int", "sku: int) -> float"))
    assert [(u.kind, u.id) for u in _units(repo)] == [("method", "shop/cart.py:PriceSource.price:Method")]  # the last


def test_an_alternate_removed_before_the_last_is_the_only_removed_unit(git_repo):
    base = "import os\n\nif os.name == 'nt':\n    def fee(x):\n        return x + 1\nelse:\n    def fee(x):\n        return x + 2\n"
    head = "import os\n\nif os.name == 'nt':\n    pass\nelse:\n    def fee(x):\n        return x + 3\n"
    units = _units(_shop(git_repo, base, head))
    assert sorted((u.kind, u.id) for u in units) == [
        ("function", "shop/cart.py:fee:Function"),  # the else branch's fee: changed, and the one the graph names
        ("module", "shop/cart.py:<module>"),  # the new ``pass``
        ("removed", "shop/cart.py:fee:Function@b4"),  # the nt branch's fee: removed; the head still defines fee
    ]


def test_a_def_appended_after_the_others_is_new_and_pairs_with_nothing(git_repo):
    base = (
        "class Cart:\n    def __init__(self):\n        self._n = 0\n\n"
        "    @property\n    def size(self):\n        return self._n\n\n"
        "    @size.setter\n    def size(self, n):\n        self._n = n\n"
    )
    head = base + "\n    @size.deleter\n    def size(self):\n        self._n = 0\n"
    units = _units(_shop(git_repo, base, head))
    assert [(u.kind, u.symbol) for u in units] == [("method", "Cart.size")]
    (u,) = units
    assert u.old_body == ""  # the deleter is new: no base def (the setter) is shown as its old self
    assert all(line[7] == "+" for line in u.diff.splitlines())  # only added lines


def test_a_removed_last_def_whose_name_stays_is_not_the_graphs_def_and_takes_no_callers(git_repo):
    """The base's last ``fee`` (the one the base graph names) is removed while an earlier ``fee`` stays and changes. The
    removed one is ``@b<base line>`` with no graph items at all (no callers, callees or tests): ``checkout``'s call
    reaches the ``fee`` still there, whose unit shows it."""
    base = "import os\n\nif os.name == 'nt':\n    def fee(x):\n        return x + 1\nelse:\n    def fee(x):\n        return x + 2\n"
    head = "import os\n\nif os.name == 'nt':\n    def fee(x):\n        return x + 5\n"
    repo = git_repo("shop")
    repo.write("shop/__init__.py", "")
    repo.write("shop/checkout.py", "from shop.cart import fee\n\n\ndef checkout(x):\n    return fee(x) * 2\n")
    repo.write("shop/cart.py", base)
    repo.commit("base")
    repo.write("shop/cart.py", head)
    repo.commit("head")
    units = _units(repo)
    ids = [u.id for u in units]
    assert len(ids) == len(set(ids))  # never two units under one id
    by_kind = {u.kind: u for u in units}
    assert sorted(ids) == ["shop/cart.py:<module>", "shop/cart.py:fee:Function", "shop/cart.py:fee:Function@b7"]
    kept, gone = by_kind["function"], by_kind["removed"]
    assert kept.graph and "checkout" in kept.fields()["callers"]
    assert not gone.graph and gone.items == [] and gone.linked == []
    assert [gone.fields()[k] for k in ("callers", "callees", "tests", "linked")] == [None, None, None, None]
    assert "b8 -          return x + 2" in gone.diff and gone.body.startswith("[base] shop/cart.py")
