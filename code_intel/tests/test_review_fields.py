"""Field contracts (rule ``field-contract``): a data-model field a change removes, renames or retypes, and the uses
in other files that still expect it. Planted on a small shop package, with negative controls that must stay silent."""

from __future__ import annotations

import pytest

from code_intel.review.engine import review

PYPROJECT = '[project]\nname = "shop"\nversion = "0"\n'

MODELS = """\
from dataclasses import dataclass
from enum import Enum
from typing import ClassVar, NamedTuple, TypedDict

import attr
from pydantic import BaseModel


class Status(Enum):
    OPEN = "open"
    SHIPPED = "shipped"


@dataclass
class Order:
    order_id: str
    subtotal: int
    currency: str = "EUR"
    limit: ClassVar[int] = 10


class LineItem(TypedDict):
    sku: str
    quantity: int


class Parcel(NamedTuple):
    weight_grams: int
    carrier: str


class Customer(BaseModel):
    email: str
    loyalty_tier: str


class Shopper(Customer):
    basket_size: int


@attr.s
class Coupon:
    discount_pct = attr.ib()


class Plain:
    shelf_code: str
"""

USES = """\
from shop.models import Coupon, Customer, LineItem, Order, Parcel, Shopper, Status
from shop.models import Order as O


def describe(order: Order) -> str:
    return f"{order.order_id}: {order.subtotal}"


def make() -> Order:
    return O(order_id="a1", subtotal=3)


def shipped(orders):
    return [o for o in orders if o.status is Status.SHIPPED]


def units(item: LineItem) -> int:
    return item["quantity"]


def heavy(p: Parcel) -> bool:
    return p.weight_grams > 1000


def tier(c: Customer) -> str:
    return c.loyalty_tier


def basket(s: Shopper) -> int:
    return s.basket_size


def off(c: Coupon) -> int:
    return c.discount_pct
"""

# Reads `.subtotal` on its own objects: it never references the Order class, so its uses are not the field's.
UNRELATED = """\
class Invoice:
    def __init__(self):
        self.subtotal = 0


def bill(inv: Invoice) -> int:
    return inv.subtotal
"""

TESTS = """\
from shop.models import Order


def test_order():
    assert Order(order_id="x", subtotal=1).subtotal == 1
"""


@pytest.fixture
def shop(git_repo):
    repo = git_repo("shop")
    repo.write("pyproject.toml", PYPROJECT)
    repo.write("shop/__init__.py", "")
    repo.write("shop/models.py", MODELS)
    repo.write("shop/uses.py", USES)
    repo.write("shop/invoices.py", UNRELATED)
    repo.write("tests/test_models.py", TESTS)
    repo.commit("shop")
    return repo


def _edit(repo, path: str, *pairs: tuple[str, str]) -> None:
    p = repo.path / path
    text = p.read_text()
    for old, new in pairs:
        assert old in text, old
        text = text.replace(old, new, 1)
    p.write_text(text)


def _fields(repo, message: str = "change"):
    repo.commit(message)
    return [f for f in review(repo.path, "HEAD~1..HEAD").findings if f.rule == "field-contract"]


def _uses(finding) -> list[tuple[str, int, str]]:
    return [(e.path, e.line, e.note.split(" as ", 1)[1]) for e in finding.evidence]


def test_a_renamed_dataclass_field_lists_every_use_in_other_files_by_how_it_is_used(shop):
    _edit(shop, "shop/models.py", ("    subtotal: int\n", "    net_total: int\n"))
    [f] = _fields(shop)
    assert f.severity == "error" and f.confidence >= 0.9
    assert "dataclass field `Order.subtotal` renamed to `net_total`" in f.title
    assert _uses(f) == [
        ("shop/uses.py", 6, "order.subtotal"),
        ("shop/uses.py", 10, "O(subtotal=…)"),
        ("tests/test_models.py", 5, "Order(subtotal=…)"),
    ]  # an alias names the class too; tests last
    assert f.facts["change"] == "renamed" and f.facts["new_name"] == "net_total"
    assert {e.path for e in f.evidence} == {"shop/uses.py", "tests/test_models.py"}  # never shop/invoices.py
    assert (f.path, f.side) == ("shop/models.py", "RIGHT")


@pytest.mark.parametrize(
    ("old", "new", "model", "form"),
    [
        ('    SHIPPED = "shipped"\n', "", "Status.SHIPPED", "Status.SHIPPED"),
        ("    quantity: int\n", "", "LineItem.quantity", 'item["quantity"]'),
        ("    weight_grams: int\n", "", "Parcel.weight_grams", "p.weight_grams"),
        ("    loyalty_tier: str\n", "", "Customer.loyalty_tier", "c.loyalty_tier"),
        ("    basket_size: int\n", "    pass\n", "Shopper.basket_size", "s.basket_size"),  # a subclass of a model
        ("    discount_pct = attr.ib()\n", "    pass\n", "Coupon.discount_pct", "c.discount_pct"),
    ],
)
def test_a_removed_field_of_each_kind_of_data_model_is_found_through_its_readers(shop, old, new, model, form):
    _edit(shop, "shop/models.py", (old, new))
    [f] = _fields(shop)
    assert f"`{model}` removed" in f.title and f.facts["change"] == "removed"
    assert [u[2] for u in _uses(f)] == [form]  # on the class, or on a variable the file types as the class
    assert f.severity == "error" and f.side == "LEFT"  # anchored on the removed line


def test_an_untyped_use_counts_only_while_no_other_class_binds_the_name(shop):
    shop.write("shop/ship.py", "from shop.models import Parcel\n\n\ndef weigh(parcel):\n    return parcel.weight_grams\n")
    shop.commit("an untyped reader")
    _edit(shop, "shop/models.py", ("    weight_grams: int\n", ""))
    [f] = _fields(shop, "drop weight_grams")
    assert _uses(f) == [("shop/ship.py", 5, ".weight_grams"), ("shop/uses.py", 22, "p.weight_grams")]
    assert f.evidence[0].fact == "field use by a distinctive name"
    # once another class has a `weight_grams` too, the untyped `parcel.weight_grams` may be that class's: dropped
    shop.path.joinpath("shop/models.py").write_text(MODELS)
    shop.write("shop/scale.py", "class Scale:\n    def __init__(self):\n        self.weight_grams = 0\n")
    shop.commit("restore, and a scale")
    _edit(shop, "shop/models.py", ("    weight_grams: int\n", ""))
    [f] = _fields(shop, "drop weight_grams again")
    assert _uses(f) == [("shop/uses.py", 22, "p.weight_grams")]


def test_a_retyped_field_lists_only_the_uses_the_change_left_as_they_were(shop):
    _edit(shop, "shop/models.py", ("    subtotal: int\n", "    subtotal: Decimal\n"))
    _edit(shop, "tests/test_models.py", ("subtotal=1).subtotal == 1", "subtotal=Decimal(1)).subtotal == 1"))
    [f] = _fields(shop)
    assert f.severity == "warning" and "retyped `int` → `Decimal`" in f.title
    assert {u[0] for u in _uses(f)} == {"shop/uses.py"}  # the test's line was rewritten with the type


@pytest.mark.parametrize(
    ("path", "edits"),
    [
        # the field stays readable through a property of the same name
        (
            "shop/models.py",
            [("    subtotal: int\n", "    net_total: int\n\n    @property\n    def subtotal(self):\n        return self.net_total\n")],
        ),
        # a class variable and a plain class's annotation are not fields
        ("shop/models.py", [("    limit: ClassVar[int] = 10\n", "")]),
        ("shop/models.py", [("    shelf_code: str\n", "    pass\n")]),
        # an Enum member's value changes: every `Status.SHIPPED` still works
        ("shop/models.py", [('SHIPPED = "shipped"', 'SHIPPED = "sent"')]),
        # a field nobody else reads
        ("shop/models.py", [('    currency: str = "EUR"\n', "")]),
        # a field added
        ("shop/models.py", [("    carrier: str\n", "    carrier: str\n    tracking: str = ''\n")]),
    ],
)
def test_changes_no_other_file_depends_on_stay_silent(shop, path, edits):
    _edit(shop, path, *edits)
    assert _fields(shop) == []


def test_a_rename_that_updates_every_reader_stays_silent(shop):
    _edit(shop, "shop/models.py", ("    loyalty_tier: str\n", "    tier: str\n"))
    _edit(shop, "shop/uses.py", ("return c.loyalty_tier", "return c.tier"))
    assert _fields(shop) == []


def test_a_common_field_name_counts_only_where_the_use_names_the_class(git_repo):
    # `.name` is read everywhere: an untyped `t.name` says nothing, `Tag(name=...)` is certainly this field
    repo = git_repo("tags")
    repo.write("pyproject.toml", PYPROJECT)
    repo.write("tags/__init__.py", "")
    repo.write("tags/model.py", "from dataclasses import dataclass\n\n\n@dataclass\nclass Tag:\n    name: str\n")
    repo.write(
        "tags/use.py", "from tags.model import Tag\n\n\ndef label(t):\n    return t.name\n\n\ndef make():\n    return Tag(name='x')\n"
    )
    repo.commit("tags")
    _edit(repo, "tags/model.py", ("    name: str\n", "    title: str\n"))
    [f] = _fields(repo)
    assert _uses(f) == [("tags/use.py", 9, "Tag(name=…)")]
