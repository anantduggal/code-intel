"""Who uses a class as a type: every way to write one has its link, by name, in quotes, behind the module, inside another type."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.graph import KnowledgeGraph
from code_intel.tests.graph_fixture import build_graph, dead_status

SHOP = (
    "import typing as t\n\nT = t.TypeVar('T')\n\n\nclass Order: ...\n\n\nclass Item: ...\n\n\nclass Box(t.Generic[T]): ...\n\n\n"
    "class Dict: ...\n"
)
HEAD = (
    "import collections.abc\nimport typing as t\nfrom typing import Annotated, Callable, Literal, Optional, Union\n\n"
    "import shop\nfrom shop import Box, Item, Order\n"
)
BOTH, ONE, NONE = {"Order", "Item"}, {"Order"}, set[str]()
TYPES = {
    "Order": ONE, "'Order'": ONE, "Order | None": ONE, "'Order | None'": ONE, "Optional[Order]": ONE, "Optional['Order']": ONE,
    "t.Optional[Order]": ONE, "t.Optional['Order']": ONE, "list[Order]": ONE, "list['Order']": ONE, "'list[Order]'": ONE,
    "t.Dict[str, Order]": ONE, "Union[Order, Item]": BOTH, "t.Union['Order', Item]": BOTH, "Order | t.List['Item']": BOTH,
    "Callable[[Order], Item]": BOTH, "t.Callable[[Order], Item]": BOTH, "type[Order]": ONE, "tuple[Order, ...]": ONE,
    "collections.abc.Iterable[Order]": ONE, "t.Optional[t.List['shop.Order']]": ONE, "shop.Order": ONE, "'shop.Order'": ONE,
    "Box[Order]": {"Box", "Order"}, "shop.Box['Order']": {"Box", "Order"}, "'t.Optional[\"Order\"]'": ONE,
    "Annotated[Order, Item]": ONE, "t.Annotated['Order', 'Item']": ONE, "Literal['Order']": NONE, "t.Literal['Order', 'Item']": NONE,
    "shop.Dict": {"Dict"}, "'shop.Dict'": {"Dict"}, "t.Dict[str, shop.Dict]": {"Dict"}, "'no type at all'": NONE, "int": NONE, "t.Any": NONE,
}  # fmt: skip


@pytest.fixture(scope="module")
def graph(tmp_path_factory) -> KnowledgeGraph:
    uses = "".join(f"\n\ndef takes_{n}(x: {type_}): ...\n\n\ndef gives_{n}() -> {type_}: ...\n" for n, type_ in enumerate(TYPES))
    return build_graph(tmp_path_factory.mktemp("types"), {"shop.py": SHOP, "app.py": HEAD + uses})


@pytest.mark.parametrize("n", range(len(TYPES)), ids=TYPES)
@pytest.mark.parametrize("way", ["takes", "gives"])
def test_a_class_that_is_used_as_a_type(graph: KnowledgeGraph, n: int, way: str) -> None:
    links = graph.get_edges(EdgeType.USES_TYPE, source_id=f"app.py:{way}_{n}:Function")
    used = {e.target_id for e in links}
    assert {i.split(":")[1] for i in used if i.startswith("shop.py:")} == [*TYPES.values()][n]
    assert not {i.split(":")[1] for i in used} & {"typing", "no", "at"}


OWN = "from typing import Generic, TypeVar\n\nT = TypeVar('T')\n\n\n" + "\n\n".join(
    f"class {name}{base}: ...\n"
    for name, base in {
        "Order": "",
        "a": "",
        "Literal": "(Generic[T])",
        "Annotated": "(Generic[T])",
        "Dict": "(Generic[T])",
        "type": "",
    }.items()
)
LEADS = {
    "a class of the project like Literal": ("from shop import Literal, Order", "Literal[Order]", {"Literal", "Order"}),
    "a class of the project like Annotated": ("from shop import Annotated, Order, a", "Annotated[Order, a]", {"Annotated", "Order", "a"}),
    "a class of the project like Dict": ("from shop import Dict, Order", "Dict[Order]", {"Dict", "Order"}),
    "a class of the project like a builtin": ("from shop import type", "type", {"type"}),
    "Literal by another name": ("from typing import Literal as L\nfrom shop import a", "L['a']", set()),
    "Annotated by another name": ("from typing import Annotated as A\nfrom shop import Order, a", "A[Order, 'a']", {"Order"}),
    "Optional by another name": ("from typing import Optional as O\nfrom shop import Order", "O['Order']", {"Order"}),
    "typing by another name": ("import typing_extensions as te\nfrom shop import a", "te.Literal['a']", set()),
    "a library's class like a wrapper": ("import ast", "ast.Dict", {"ast"}),
    "a library's class in a union": ("import ast", "ast.List | None", {"ast"}),
    "a library's class of that name": ("from ast import Tuple", "Tuple", {"Tuple"}),
    "Python's own": ("from collections.abc import Iterable\nfrom typing import List", "Iterable[List[int]]", set()),
}


@pytest.mark.parametrize(("head", "type_", "named"), LEADS.values(), ids=LEADS)
def test_a_name_counts_by_where_it_leads_not_by_its_spelling(tmp_path: Path, head: str, type_: str, named: set[str]) -> None:
    built = build_graph(tmp_path, {"shop.py": OWN, "app.py": f"{head}\n\n\ndef use(x: {type_}): ...\n"})
    links = built.get_edges(EdgeType.USES_TYPE, source_id="app.py:use:Function")
    assert {e.target_id.split(":")[1] for e in links} == named


USED = ["_Client", "'_Client'", "'_Client | None'", "Optional['_Client']", "A['_Client', 'big']"]
NOT_USED = ["L['_Client']", "t.Literal['_Client']", "A[int, '_Client']", "t.Annotated[int, '_Client']"]


@pytest.mark.parametrize(("type_", "status"), [*((t, "alive") for t in USED), *((t, "dead") for t in NOT_USED)])
@pytest.mark.parametrize("checked", [False, True], ids=["plain", "under TYPE_CHECKING"])
def test_a_private_class_that_is_only_a_type_is_in_use_and_one_that_a_value_spells_is_not(
    tmp_path: Path, type_: str, status: str, checked: bool
) -> None:
    own = "class _Client:\n    def get(self): ...\n"
    if checked:
        own = "if TYPE_CHECKING:\n\n    class _Client:\n        def get(self): ...\n"
    head = "import typing as t\nfrom typing import TYPE_CHECKING, Annotated as A, Literal as L, Optional\n"
    code = f"{head}\n{own}\n\nclass Cache:\n    def __init__(self, client: {type_}): self.client = client\n"
    built = build_graph(
        tmp_path, {"shop/__init__.py": "", "shop/cache.py": code, "main.py": "from shop.cache import Cache\n\nCache(None)\n"}
    )
    assert dead_status(built, "shop/cache.py:_Client:Class") == status
