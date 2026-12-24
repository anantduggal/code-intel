"""Field contracts (rule ``field-contract``): a data-model field a change removes, renames or retypes, and the uses
in other files that still expect it. Planted on a small shop package, with negative controls that must stay silent."""

from __future__ import annotations

import ast
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest

from code_intel.constants import NodeKind
from code_intel.review.engine import review
from code_intel.review.fields import _Side, _type

if TYPE_CHECKING:
    from code_intel.review.checks import Index
    from code_intel.review.snapshot import Snapshot

PYPROJECT = '[project]\nname = "shop"\nversion = "0"\n'

MODELS = """\
from dataclasses import dataclass
from enum import Enum
from typing import Any, ClassVar, Dict, List, NamedTuple, Optional, TypedDict, Union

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
    tags: List[str]
    extras: dict


class Parcel(NamedTuple):
    weight_grams: int
    carrier: str


class Customer(BaseModel):
    email: str
    loyalty_tier: str
    referrer: Optional[str] = None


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


def referred(c: Customer):
    return c.referrer


def tagged(item: LineItem):
    return item["tags"]


def extra(item: LineItem):
    return item["extras"]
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
    [change] = f.facts["fields"]
    assert change["change"] == "renamed" and change["new_name"] == "net_total"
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
    assert f"`{model}` removed" in f.title and f.facts["fields"][0]["change"] == "removed"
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
        # the same type spelled another way is no retype
        ("shop/models.py", [("    referrer: Optional[str] = None\n", "    referrer: str | None = None\n")]),
        ("shop/models.py", [("    referrer: Optional[str] = None\n", "    referrer: Union[None, str] = None\n")]),
        ("shop/models.py", [("    tags: List[str]\n", "    tags: list[str]\n")]),
        ("shop/models.py", [("    subtotal: int\n", '    subtotal: "int"\n')]),
        ("shop/models.py", [("    extras: dict\n", "    extras: dict[Any, Any]\n")]),  # a bare generic is all Any
        ("shop/models.py", [("    extras: dict\n", "    extras: Dict[Any, Any]\n")]),
    ],
)
def test_changes_no_other_file_depends_on_stay_silent(shop, path, edits):
    _edit(shop, path, *edits)
    assert _fields(shop) == []


def test_a_bare_generic_given_real_parameters_is_a_retype(shop):
    _edit(shop, "shop/models.py", ("    extras: dict\n", "    extras: dict[str, int]\n"))
    [f] = _fields(shop)
    assert "retyped `dict` → `dict[str, int]`" in f.title and [u[2] for u in _uses(f)] == ['item["extras"]']


IMPORTS = "import typing\nfrom typing import *\n"


def _same(before: str, after: str, imports: str = IMPORTS, now: str | None = None) -> bool:
    """Whether a field annotated *before* has the same type annotated *after*, in modules with these lines on top."""
    old, new = ast.parse(imports), ast.parse(imports if now is None else now)
    return _type(before, old) == _type(after, new)


@pytest.mark.parametrize(
    ("bare", "spelled", "same"),
    [
        ("list", "list[Any]", True),
        ("set", "typing.Set[typing.Any]", True),
        ("type", "Type[Any]", True),
        ("Mapping", "Mapping[Any, Any]", True),
        ("tuple", "tuple[Any, ...]", True),
        ("Callable", "Callable[..., Any]", True),
        ("tuple", "tuple[Any]", False),  # one element, not any number
        ("Callable", "Callable[[Any], Any]", False),  # one argument
        ("list", "list[str]", False),
    ],
)
def test_parameters_that_are_all_any_say_no_more_than_the_bare_generic(bare, spelled, same):
    assert _same(bare, spelled) is same


@pytest.mark.parametrize(
    ("before", "after", "was", "now"),
    [
        ("tp.List[int]", "list[int]", "import typing as tp", ""),  # whatever the module calls typing
        ("L[int]", "list[int]", "from typing import List as L", ""),
        ("List[int]", "list[int]", "from typing_extensions import List", ""),
        ("Mapping[str, int]", "Mapping[str, int]", "from typing import Mapping", "from collections.abc import Mapping"),
        ("Text", "str", "from typing import Text", ""),
        ("Callable[[List[int]], str]", "Callable[[list[int]], str]", "from typing import Callable, List", "from typing import Callable"),
        ("Maybe[int]", "int | None", "from typing import Optional as Maybe", ""),
        ("M", "Money", "from shop.money import Money as M", "from shop.money import Money"),
        ("Money", "Money", "from shop.money import Money", "from shop.prices import Money"),  # moved, not retyped
        ('"List[int]"', "list[int]", "from typing import List", ""),
    ],
)
def test_one_type_under_another_name_is_no_retype(before, after, was, now):
    assert _same(before, after, was, now)


@pytest.mark.parametrize(
    ("before", "after", "was", "now"),
    [
        ("t.List[int]", "list[int]", "from shop import tables as t", ""),  # `t` is the project's, not typing
        ("List[int]", "list[int]", "class List: ...", ""),
        ("list[int]", "list[int]", "class list: ...", ""),
        ("t.Optional[str]", "str | None", "from shop import tables as t", ""),
        ("Literal['List']", "Literal['list']", "from typing import List, Literal", "from typing import List, Literal"),  # values
    ],
)
def test_another_type_that_looks_the_same_is_a_retype(before, after, was, now):
    assert not _same(before, after, was, now)


def test_a_type_of_the_project_that_is_named_like_one_of_typing_is_told_apart(shop):
    _edit(
        shop, "shop/models.py", ("import attr\n", "import attr\nfrom shop import tables as t\n"), ("tags: List[str]", "tags: t.List[str]")
    )
    shop.write("shop/tables.py", "class List(dict):\n    pass\n")
    shop.commit("a table of tags")
    _edit(shop, "shop/models.py", ("tags: t.List[str]", "tags: list[str]"))
    [f] = _fields(shop)
    assert "retyped `t.List[str]` → `list[str]`" in f.title and [u[2] for u in _uses(f)] == ['item["tags"]']


def test_typing_under_another_name_brings_no_new_type(shop):
    _edit(shop, "shop/models.py", ("import attr\n", "import typing as tp\n\nimport attr\n"), ("tags: List[str]", "tags: tp.List[str]"))
    assert _fields(shop) == []


FROM_A, FROM_B = "from shop.a import Status\n", "from shop.b import Status\n"


def _order(top: str, state: str, more: str = "") -> str:
    return f"from dataclasses import dataclass\n{top}\n\n{more}@dataclass\nclass Order:\n    state: {state}\n"


@pytest.fixture
def two(git_repo):
    """Two classes of one name, both of the project, and code that reads what only the first of them has."""
    repo = git_repo("two")
    repo.write("shop/__init__.py", FROM_A)
    repo.write("shop/a.py", "class Status:\n    code = 1\n")
    repo.write("shop/b.py", 'class Status:\n    label = "x"\n')
    repo.write("shop/use.py", "from shop.order import Order\n\n\ndef code(o: Order) -> int:\n    return o.state.code\n")
    return repo


@pytest.mark.parametrize(
    ("before", "after", "said"),
    [
        (_order("import shop.a as a\n", "a.Status"), _order("import shop.b as b\n", "b.Status"), "`shop.a.Status` → `shop.b.Status`"),
        (_order(FROM_A, "Status"), _order(FROM_B, "Status"), "`shop.a.Status` → `shop.b.Status`"),
        (_order("from . import a\n", "a.Status"), _order("from . import b\n", "b.Status"), "`.a.Status` → `.b.Status`"),
        (_order("from .a import Status\n", "Status"), _order("from .b import Status\n", "Status"), "`.a.Status` → `.b.Status`"),
        (_order(FROM_A, '"list[Status]"'), _order(FROM_B, "list[Status]"), "`list[shop.a.Status]` → `list[shop.b.Status]`"),
        (_order(FROM_A, "Status | None"), _order(FROM_B, "None | Status"), "`None|shop.a.Status` → `None|shop.b.Status`"),
        (_order("from shop import Status\n", "Status"), _order(FROM_B, "Status"), "`shop.Status` → `shop.b.Status`"),  # shop has a's
        (  # one of the model's own file, which stays there
            _order("import shop.b as b\n", "Status", "class Status:\n    code = 2\n\n\n"),
            _order("import shop.b as b\n", "b.Status", "class Status:\n    code = 2\n\n\n"),
            "`Status` → `shop.b.Status`",
        ),
        (  # a class in a class
            _order("", "Cart.Status", "class Cart:\n    class Status:\n        code = 3\n\n\nclass Bill:\n    class Status: ...\n\n\n"),
            _order("", "Bill.Status", "class Cart:\n    class Status:\n        code = 3\n\n\nclass Bill:\n    class Status: ...\n\n\n"),
            "`Cart.Status` → `Bill.Status`",
        ),
        (  # which of them is the key
            _order("from shop import a, b\n", "dict[a.Status, b.Status]"),
            _order("from shop import a, b\n", "dict[b.Status, a.Status]"),
            "`dict[shop.a.Status,shop.b.Status]` → `dict[shop.b.Status,shop.a.Status]`",
        ),
    ],
)
def test_a_field_that_goes_to_another_class_of_the_same_name_is_retyped(two, before, after, said):
    two.write("shop/order.py", before)
    two.commit("base")
    two.write("shop/order.py", after)
    [f] = _fields(two)
    assert f"retyped {said}" in f.title and [u[2] for u in _uses(f)] == ["o.state"]


@pytest.mark.parametrize(
    ("before", "after", "files"),
    [
        (FROM_A, "from shop.c import Status\n", {"shop/a.py": "", "shop/__init__.py": "", "shop/c.py": "class Status:\n    code = 1\n"}),
        (FROM_A, "from shop.c import Status\n", {"shop/a.py": "from shop.c import Status\n", "shop/c.py": "class Status:\n    code = 1\n"}),
        ("from shop import Status\n", FROM_A, {}),  # shop hands on the one of shop.a
        (FROM_A, "from .a import Status\n", {}),
        ("from http import Status\n", "from http.cookies import Status\n", {}),  # how a library is built nobody here knows
        ("from http.cookies import *\n", FROM_B, {}),  # it may bring the name or not
        ("", FROM_B, {}),  # nobody binds it
        ("from shop.gen_pb2 import Status\n", FROM_B, {}),  # of the project, and not in git: a generated file
        ("try:\n    from lib9 import Status\nexcept ImportError:\n    from shop.b import Status\n", FROM_B, {}),
    ],
)
def test_a_class_that_moved_or_is_reached_another_way_is_no_retype(two, before, after, files):
    two.write("shop/order.py", _order(before, "Status"))
    two.commit("base")
    two.write("shop/order.py", _order(after, "Status"))
    for path, text in files.items():
        two.write(path, text)
    assert _fields(two) == []


@pytest.mark.parametrize("ours_goes", [False, True])
@pytest.mark.parametrize(
    ("ours", "theirs"),
    [
        (("import shop.a as a\n", "a.Status"), ("import http.cookies as h\n", "h.Status")),
        ((FROM_A, "Status"), ("from http.cookies import Status\n", "Status")),
        ((FROM_A, "Status"), ("from lib9.kit import Status\n", "Status")),
    ],
)
def test_a_class_of_the_project_and_one_of_a_library_are_two_types(two, ours, theirs, ours_goes):
    two.write("shop/order.py", _order(*ours))
    two.commit("base")
    two.write("shop/order.py", _order(*theirs))
    if ours_goes:  # as it does when a library's takes its place
        two.write("shop/a.py", "")
        two.write("shop/__init__.py", "")
    [f] = _fields(two)
    assert "`Order.state` retyped `shop.a.Status` → `" in f.title and [u[2] for u in _uses(f)] == ["o.state"]
    two.write("shop/order.py", _order(*ours))
    two.write("shop/a.py", "class Status:\n    code = 1\n")
    [f] = _fields(two)
    assert ".Status` → `shop.a.Status`" in f.title


def test_a_file_named_like_a_module_of_python_is_not_that_module(two):
    two.write("shop/order.py", _order("from http import HTTPStatus\n", "HTTPStatus"))
    two.commit("base")
    two.write("shop/http.py", "class HTTPStatus:\n    code = 1\n")
    two.write("shop/order.py", _order("from shop.http import HTTPStatus\n", "HTTPStatus"))
    [f] = _fields(two)
    assert "`http.HTTPStatus` → `shop.http.HTTPStatus`" in f.title


def test_a_field_whose_class_gives_way_to_another_that_was_there_is_retyped(two):
    two.write("shop/order.py", _order(FROM_A, "Status"))
    two.commit("base")
    two.write("shop/order.py", _order(FROM_B, "Status"))
    two.write("shop/a.py", "")
    two.write("shop/__init__.py", "")
    [f] = _fields(two)
    assert "`shop.a.Status` → `shop.b.Status`" in f.title


@pytest.mark.parametrize(
    "settings",
    [
        {"setup.py": "from setuptools import setup\nsetup(name='till', packages=['till'], package_dir={'till': 'kasse'})\n"},
        {"pyproject.toml": "[project]\nname = 'till'\n[tool.setuptools]\npackages = ['till']\npackage-dir = {till = 'kasse'}\n"},
    ],
)
def test_a_project_that_is_installed_under_another_name_is_no_library(git_repo, settings):
    repo = git_repo("till")
    for path, text in {**settings, "kasse/__init__.py": "", "kasse/a.py": "class Status:\n    code = 1\n"}.items():
        repo.write(path, text)
    repo.write("kasse/use.py", "from .order import Order\n\n\ndef code(o: Order) -> int:\n    return o.state.code\n")
    repo.write("kasse/order.py", _order("from till.a import Status\n", "Status"))
    repo.commit("base")
    repo.write("kasse/order.py", _order("from .a import Status\n", "Status"))
    assert _fields(repo) == []


def test_the_two_classes_are_found_in_a_package_under_src(git_repo):
    repo = git_repo("src")
    repo.write("src/till/__init__.py", "")
    repo.write("src/till/a/__init__.py", "class Status:\n    code = 1\n")
    repo.write("src/till/b.py", 'class Status:\n    label = "x"\n')
    repo.write("src/till/use.py", "from till.order import Order\n\n\ndef code(o: Order) -> int:\n    return o.state.code\n")
    repo.write("src/till/order.py", _order("from till.a import Status\n", "Status"))
    repo.commit("base")
    repo.write("src/till/order.py", _order("from till.b import Status\n", "Status"))
    [f] = _fields(repo)
    assert "`Order.state` retyped `till.a.Status` → `till.b.Status`" in f.title


def test_a_union_of_two_classes_of_one_name_is_the_same_in_any_order(two):
    top = "from shop import a, b\n"
    two.write("shop/order.py", _order(top, "a.Status | b.Status"))
    two.commit("base")
    two.write("shop/order.py", _order(top, "b.Status | a.Status"))
    assert _fields(two) == []


def test_a_field_that_is_named_anew_with_another_class_of_the_same_name_is_removed(two):
    two.write("shop/order.py", _order("from shop import a, b\n", "a.Status"))
    two.commit("base")
    two.write("shop/order.py", _order("from shop import a, b\n", "b.Status").replace("state:", "status:"))
    two.write("shop/make.py", "from shop.order import Order\n\n\ndef make(s):\n    return Order(state=s)\n")
    two.commit("change")
    found = {f.rule: f.title for f in review(two.path, "HEAD~1..HEAD").findings}
    assert "`Order.state` removed" in found["field-contract"] and "status" in found["required-field"]


def test_a_field_whose_type_is_only_named_like_a_class_variable_is_a_field(shop):
    _edit(shop, "shop/models.py", ("    subtotal: int\n", "    subtotal: ClassVariance\n"))
    shop.commit("another type")
    _edit(shop, "shop/models.py", ("    subtotal: ClassVariance\n", ""))
    [f] = _fields(shop)
    assert "`Order.subtotal` removed" in f.title


def test_an_optional_whose_inner_type_changes_is_a_retype(shop):
    _edit(shop, "shop/models.py", ("    referrer: Optional[str] = None\n", "    referrer: Optional[int] = None\n"))
    [f] = _fields(shop)
    assert "retyped `Optional[str]` → `Optional[int]`" in f.title and [u[2] for u in _uses(f)] == ["c.referrer"]


def test_several_fields_of_one_model_changed_at_once_make_one_finding_that_names_each(shop):
    # the review keeps one finding per (rule, symbol), and the symbol is the model: each field must be in it
    _edit(shop, "shop/models.py", ("    order_id: str\n    subtotal: int\n", "    net_total: int\n"))
    [f] = _fields(shop)
    assert "dataclass `Order`: 2 fields changed" in f.title
    assert "`order_id` removed" in f.title and "`subtotal` renamed to `net_total`" in f.title
    assert [(c["field"], c["change"]) for c in f.facts["fields"]] == [("order_id", "removed"), ("subtotal", "renamed")]
    assert {e.note.split("`")[1] for e in f.evidence} == {"order_id", "subtotal"}
    assert f.severity == "error"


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


def test_bases_named_alike_across_many_files_are_resolved_one_class_at_a_time():
    # 300 modules each define `class Base(Base)` over the one before, and none is a data model. A plain class in the
    # changed file names `Base` too, so whether it is a data model is asked of every `Base`: each must be read once,
    # down a bounded chain, never file inside file (that recursed past Python's limit on a large repository). On the
    # resolver alone: a graph build of such a chain is itself slow.
    files = {"deep/m0.py": "class Base:\n    pass\n"}
    files |= {f"deep/m{i}.py": f"from deep.m{i - 1} import Base\n\n\nclass Base(Base):\n    pass\n" for i in range(1, 300)}
    files["deep/model.py"] = (
        "from dataclasses import dataclass\n\nfrom deep.m299 import Base\n\n\nclass Helper(Base):\n    pass\n\n\n"
        "@dataclass\nclass Record:\n    shelf_code: str\n"
    )
    snap = SimpleNamespace(lines=lambda path: files.get(path, "").splitlines())
    bases = [SimpleNamespace(kind=NodeKind.CLASS, file_path=f"deep/m{i}.py", id=f"deep/m{i}.py:Base:Class") for i in range(300)]
    ix = SimpleNamespace(by_name={"Base": bases})
    models = _Side(cast("Snapshot", snap), cast("Index", ix)).models("deep/model.py")
    assert list(models) == ["Record"] and models["Record"].fields["shelf_code"].annotation == "str"
