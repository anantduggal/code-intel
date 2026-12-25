"""Required fields (rule ``required-field``): a data model that now requires a field, and the calls that build it
without one. Planted on a small shop package: every kind that is constructed with its fields, positional and keyword
calls, a factory, a subclass, and the controls that must stay silent. A Django model's new NOT NULL column is a
migration risk instead."""

from __future__ import annotations

import pytest

from code_intel.review.engine import review

PYPROJECT = '[project]\nname = "shop"\nversion = "0"\n'

MODELS = """\
from dataclasses import dataclass, field
from enum import Enum
from typing import NamedTuple, Optional, TypedDict

import attr
from attrs import define
from pydantic import BaseModel, Field


@dataclass
class Order:
    order_id: str
    subtotal: int
    currency: str = "EUR"

    @classmethod
    def from_row(cls, row):
        return cls(order_id=row["id"], subtotal=row["subtotal"])


@dataclass
class GiftOrder(Order):
    message: str = ""


@define
class Cart:
    owner: str


@attr.s
class Coupon:
    code = attr.ib()


class Customer(BaseModel):
    email: str


class Parcel(NamedTuple):
    weight_grams: int
    carrier: str


class LineItem(TypedDict):
    sku: str


class Status(Enum):
    OPEN = "open"


@dataclass
class Receipt:
    number: str

    def __init__(self, number):
        self.number = number
"""

USES = """\
from shop.models import Cart, Coupon, Customer, GiftOrder, Order, Parcel, Receipt
from shop.models import Order as O


def new_order():
    return Order(order_id="a1", subtotal=3)


def quick_order():
    return O("a2", 4)


def gift():
    return GiftOrder(order_id="g1", subtotal=5)


def from_payload(data):
    return Order(**data)


def cart():
    return Cart("ann")


def coupon():
    return Coupon(code="X")


def customer():
    return Customer(email="a@example.com")


def parcel():
    return Parcel(1200, "ups")


def receipt():
    return Receipt("r1")
"""

# Its own `Order`, and no reference to the shop's: its calls build that class, never the model.
UNRELATED = """\
class Order:
    def __init__(self, ref):
        self.ref = ref


def legacy():
    return Order("r9")
"""

TESTS = """\
from shop.models import Order


def test_order():
    assert Order(order_id="x", subtotal=1).subtotal == 1
"""

SHIPMENTS = """\
from django.db import models


class Shipment(models.Model):
    tracking = models.CharField(max_length=20)
"""


@pytest.fixture
def shop(git_repo):
    repo = git_repo("shop")
    repo.write("pyproject.toml", PYPROJECT)
    repo.write("shop/__init__.py", "")
    repo.write("shop/models.py", MODELS)
    repo.write("shop/uses.py", USES)
    repo.write("other/legacy.py", UNRELATED)
    repo.write("tests/test_models.py", TESTS)
    repo.write("orders/__init__.py", "")
    repo.write("orders/models.py", SHIPMENTS)
    repo.write("orders/migrations/__init__.py", "")
    repo.write("orders/migrations/0001_initial.py", "operations = []\n")
    repo.write("archive/__init__.py", "")
    repo.write("archive/models.py", SHIPMENTS)  # an app without migrations
    repo.commit("shop")
    return repo


def _edit(repo, path: str, *pairs: tuple[str, str]) -> None:
    p = repo.path / path
    text = p.read_text()
    for old, new in pairs:
        assert old in text, old
        text = text.replace(old, new, 1)
    p.write_text(text)


def _required(repo):
    repo.commit("change")
    return [f for f in review(repo.path, "HEAD~1..HEAD").findings if f.rule == "required-field"]


def _at(repo, path: str, text: str) -> tuple[str, int]:
    """(path, line) of the first line of *path* at the head that contains *text*."""
    lines = (repo.path / path).read_text().splitlines()
    return path, next(i for i, line in enumerate(lines, 1) if text in line)


def _sites(finding) -> list[tuple[str, int]]:
    return [(e.path, e.line) for e in finding.evidence]


def test_a_field_added_without_a_default_names_every_call_that_does_not_pass_it(shop):
    # inserted before `subtotal`: a call by position now fills `channel` and leaves `subtotal` out
    _edit(shop, "shop/models.py", ("    order_id: str\n", "    order_id: str\n    channel: str\n"))
    [f] = _required(shop)
    assert f.severity == "error" and f.rule == "required-field"
    assert "dataclass `Order` now requires `channel`" in f.title
    assert _sites(f) == [
        _at(shop, "shop/models.py", "return cls("),  # the factory in the model's own body
        _at(shop, "shop/uses.py", 'Order(order_id="a1"'),
        _at(shop, "shop/uses.py", 'O("a2", 4)'),  # an alias, by position: 4 now lands in `channel`
        _at(shop, "shop/uses.py", "GiftOrder("),  # a subclass inherits the requirement
        _at(shop, "tests/test_models.py", "Order("),  # tests last
    ]  # never `Order(**data)` (cannot be told), never other/legacy.py's own `Order`
    notes = [e.note for e in f.evidence]
    assert notes[1] == "builds `Order` without `channel`" and notes[2] == "builds `Order` without `subtotal`"
    assert f.facts["fields"] == [{"field": "channel", "change": "added", "line": _at(shop, "shop/models.py", "channel: str")[1]}]
    assert (f.path, f.line, f.side) == (*_at(shop, "shop/models.py", "channel: str"), "RIGHT")


def test_a_default_taken_away_is_a_new_requirement(shop):
    _edit(shop, "shop/models.py", ('    currency: str = "EUR"\n', "    currency: str\n"))
    [f] = _required(shop)
    assert f.facts["fields"][0]["change"] == "default removed"
    assert _at(shop, "shop/uses.py", 'O("a2", 4)') in _sites(f) and len(_sites(f)) == 5


#: The field that is new, whose it is, and the call that lacks it.
KINDS = [
    ("    owner: str\n", "    region: str\n", "attrs `Cart`", 'Cart("ann")'),
    ("    code = attr.ib()\n", "    discount = attr.ib()\n", "attrs `Coupon`", 'Coupon(code="X")'),
    ("    email: str\n", "    region: str\n", "pydantic model `Customer`", "Customer(email="),
    ("    carrier: str\n", "    service: str\n", "NamedTuple `Parcel`", "Parcel(1200"),
]
WITHOUT_A_DEFAULT = [("    email: str\n", "    region: str = Field(...)\n", "pydantic model `Customer`", "Customer(email=")]


@pytest.mark.parametrize("kinds", [KINDS, WITHOUT_A_DEFAULT], ids=["each kind", "Field(...)"])
def test_each_kind_built_from_its_fields_is_checked(shop, kinds):
    _edit(shop, "shop/models.py", *((after, after + new) for after, new, _, _ in kinds))
    found = {f.title.partition(" now requires")[0]: _sites(f) for f in _required(shop)}
    assert found == {kind: [_at(shop, "shop/uses.py", call)] for _, _, kind, call in kinds}


#: Changes that leave every call working, all at once; and the one that needs a line of them for itself.
HARMLESS = [
    # a default, however it is given; and no parameter of __init__
    (
        "    subtotal: int\n",
        '    subtotal: int\n    channel: str = ""\n    tags: list = field(default_factory=list)\n    audit: str = field(init=False)\n',
    ),
    ("    code = attr.ib()\n", "    code = attr.ib()\n    discount = attr.ib(default=0)\n"),
    # pydantic 1 defaults an Optional field to None
    ("    email: str\n", "    email: str\n    nickname: str = Field(default=None)\n    title: Optional[str]\n"),
    # a class that writes its own __init__
    ("    number: str\n", "    number: str\n    total: int\n"),
    # nothing is constructed from these fields
    ("    sku: str\n", "    sku: str\n    quantity: int\n"),
    ('    OPEN = "open"\n', '    OPEN = "open"\n    SHIPPED = "shipped"\n'),
]
RENAMED = [("    subtotal: int\n", "    net_total: int\n")]  # `field-contract` reports the calls that still pass the old name


@pytest.mark.parametrize("edits", [HARMLESS, RENAMED], ids=["harmless", "renamed"])
def test_changes_that_leave_every_call_working_stay_silent(shop, edits):
    _edit(shop, "shop/models.py", *edits)
    assert _required(shop) == []


def test_a_change_that_updates_every_call_stays_silent(shop):
    _edit(
        shop,
        "shop/models.py",
        ("    subtotal: int\n", "    subtotal: int\n    channel: str\n"),
        ('subtotal=row["subtotal"])', 'subtotal=row["subtotal"], channel="web")'),
    )
    _edit(
        shop,
        "shop/uses.py",
        ("subtotal=3)", 'subtotal=3, channel="web")'),
        ('O("a2", 4)', 'O("a2", "web", 4)'),
        ("subtotal=5)", 'subtotal=5, channel="web")'),
    )
    _edit(shop, "tests/test_models.py", ("subtotal=1)", 'subtotal=1, channel="web")'))
    assert _required(shop) == []


def test_a_django_column_without_a_default_and_without_a_migration_is_a_migration_risk(shop):
    _edit(shop, "orders/models.py", ("max_length=20)\n", "max_length=20)\n    carrier = models.CharField(max_length=10)\n"))
    [f] = _required(shop)
    assert f.severity == "warning" and f.facts["risk"] == "migration" and f.facts["model_kind"] == "Django model"
    assert "Django model `Shipment` gains NOT NULL column(s) `carrier`" in f.title
    assert (f.path, f.line) == _at(shop, "orders/models.py", "carrier =")


def test_django_columns_old_rows_can_do_without_stay_silent(shop):
    columns = (
        "carrier = models.CharField(max_length=10, null=True)",
        'service = models.CharField(max_length=10, default="ups")',
        "tags = models.ManyToManyField('Tag')",  # no column on the table
    )
    _edit(shop, "orders/models.py", ("max_length=20)\n", "max_length=20)\n" + "".join(f"    {column}\n" for column in columns)))
    assert _required(shop) == []


def test_a_django_column_the_change_migrates_stays_silent(shop):
    _edit(shop, "orders/models.py", ("max_length=20)\n", "max_length=20)\n    carrier = models.CharField(max_length=10)\n"))
    shop.write("orders/migrations/0002_carrier.py", 'operations = [AddField("shipment", "carrier", default="ups")]\n')
    assert _required(shop) == []


def test_a_django_models_package_finds_its_app_s_migrations(shop):
    shop.write("orders/models/__init__.py", "")
    shop.write("orders/models/parcels.py", SHIPMENTS.replace("Shipment", "Crate"))
    shop.commit("a models package")
    _edit(shop, "orders/models/parcels.py", ("max_length=20)\n", "max_length=20)\n    carrier = models.CharField(max_length=10)\n"))
    [f] = _required(shop)
    assert "Django model `Crate` gains NOT NULL column(s) `carrier`" in f.title


def test_a_django_app_without_migrations_stays_silent(shop):
    _edit(shop, "archive/models.py", ("max_length=20)\n", "max_length=20)\n    carrier = models.CharField(max_length=10)\n"))
    assert _required(shop) == []
