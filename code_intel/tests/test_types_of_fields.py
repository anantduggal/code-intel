"""Who writes a class as a type: the class of a field, the function or file of an annotated variable, a function wherever it stands."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_graph, dead_status

HEAD = "from dataclasses import dataclass, field\nfrom typing import ClassVar, Literal, Protocol\n\nfrom shop import Customer, Item\n\n\n"
WRITTEN = {
    "a field": ("@dataclass\nclass Order:\n    customer: Customer\n", {("Order", "Customer", "field")}),
    "a field with a value": (
        "@dataclass\nclass Order:\n    items: list[Item] = field(default_factory=list)\n",
        {("Order", "Item", "field")},
    ),
    "a field in quotes": ("class Order:\n    customer: 'Customer | None' = None\n", {("Order", "Customer", "field")}),
    "a field of the class itself": ("class Order:\n    seen: ClassVar[dict[str, Customer]] = {}\n", {("Order", "Customer", "field")}),
    "a field in a branch": ("class Order:\n    if DEBUG:\n        customer: Customer\n", {("Order", "Customer", "field")}),
    "a field of a class in a class": ("class Order:\n    class Row:\n        item: Item\n", {("Order.Row", "Item", "field")}),
    "an attribute": (
        "class Order:\n    def __init__(self):\n        self.last: Item | None = None\n",
        {("Order.__init__", "Item", "variable")},
    ),
    "a variable": ("def pay():\n    row: Item = load()\n    return row\n", {("pay", "Item", "variable")}),
    "a variable of the file": ("current: Customer | None = None\n", {("app.py", "Customer", "variable")}),
    "a function in a function": (
        "def outer():\n    def inner(x: Item) -> Customer: ...\n\n    return inner\n",
        {("outer.inner", "Item", "param"), ("outer.inner", "Customer", "return")},
    ),
    "a value": ("class Order:\n    kind: Literal['Item'] = 'Item'\n", set()),
    "a name without a type": ("class Order:\n    kind = Item\n", set()),
    "builtins": ("class Order:\n    total: int = 0\n    rows: list[str]\n", set()),
}


@pytest.mark.parametrize(("code", "links"), WRITTEN.values(), ids=WRITTEN)
def test_who_writes_a_class_as_a_type(tmp_path: Path, code: str, links: set[tuple[str, str, str]]) -> None:
    built = build_graph(tmp_path, {"shop.py": "class Customer: ...\n\n\nclass Item: ...\n", "app.py": HEAD + code})
    found = [e for e in built.get_edges(EdgeType.USES_TYPE) if e.source_id.startswith("app.py")]
    assert {(e.source_id.split(":")[1], e.target_id.split(":")[1], e.metadata["context"]) for e in found} == links


def test_a_private_class_that_is_only_the_type_of_a_field_is_in_use(tmp_path: Path) -> None:
    code = "class _State: ...\n\n\nclass _Old: ...\n\n\nclass Order:\n    state: '_State | None' = None\n\n\nOrder()\n"
    built = build_graph(tmp_path, {"app.py": code})
    assert [dead_status(built, f"app.py:{name}:Class") for name in ("_State", "_Old")] == ["alive", "dead"]
