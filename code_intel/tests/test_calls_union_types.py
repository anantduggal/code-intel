"""A receiver declared as a union is typed by the union's one project class, and an isinstance guard removes classes.

``x: Union[str, Label]`` (also ``Optional[...]``, ``str | Label``, and a module type alias such as
``LabelType = Union[str, "Label"]``, defined in the file, imported, or re-exported by a package) calls ``Label``'s
methods: ``str`` has no methods in the repository. A union of two project classes may call the method of each, unless a
guard leaves one: in the else side of ``isinstance(x, C)`` (an ``else``, the else of an ``elif`` chain, the false side of
``a if isinstance(x, C) else b``) ``x`` is not a ``C``, as a type checker narrows it.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import MAY_RUN, EdgeType
from code_intel.tests.graph_fixture import build_python_graph, called_by

SHOP = {
    "shop/__init__.py": "from .text import LabelType\n",
    "shop/text.py": (
        "from typing import Union\n\n\n"
        "class Label:\n"
        "    @classmethod\n"
        '    def parse(cls, text: str) -> "Label":\n'
        "        return cls()\n\n"
        '    def copy(self) -> "Label":\n'
        "        return self\n\n"
        "    def pad(self, n: int) -> None:\n"
        "        pass\n\n"
        "    def split(self) -> list:\n"
        "        return []\n\n\n"
        'LabelType = Union[str, "Label"]\n'
    ),
    "shop/money.py": (
        "class Money:\n    def copy(self):\n        return self\n\n\nclass Price:\n    def copy(self):\n        return self\n"
    ),
}
COPY = "shop/text.py:Label.copy:Method"
PAD = "shop/text.py:Label.pad:Method"
SPLIT = "shop/text.py:Label.split:Method"
MONEY_COPY = "shop/money.py:Money.copy:Method"

HEADER = (
    "from typing import Optional, TypeAlias, Union\n\n"
    "from shop import LabelType as ShopLabelType\n"
    "from shop.money import Money, Price\n"
    "from shop.text import Label, LabelType\n\n"
    "Kind = Union[str, Label]\n"
    "KindAlias: TypeAlias = Union[str, Label]\n\n\n"
)


def _callees(tmp_path: Path, params: str, body: str) -> set[str]:
    app = f"{HEADER}def show({params}):\n{body}"
    graph = build_python_graph(tmp_path, {**SHOP, "app.py": app}, dead_code=False)
    return {e.target_id for e in graph.get_edges(edge_type=EdgeType.CALLS) if e.source_id == "app.py:show:Function"}


@pytest.mark.parametrize(
    "params",
    [
        "value: Union[str, Label]",
        "value: Optional[Union[str, Label]]",
        "value: str | Label",
        "value: 'str | Label | None'",
        "value: LabelType",  # a module alias, imported
        "value: Optional[LabelType]",
        "value: ShopLabelType",  # imported from the package that re-exports it
        "value: Kind",  # a module alias in this file
        "value: KindAlias",  # ``X: TypeAlias = ...``
    ],
)
def test_a_union_with_one_project_class_types_the_receiver(tmp_path: Path, params: str) -> None:
    assert COPY in _callees(tmp_path, params, "    return value.copy()\n")


@pytest.mark.parametrize(
    ("params", "body"),
    [
        ("value: LabelType", "    if isinstance(value, str):\n        return value\n    else:\n        return value.copy()\n"),
        ("value: LabelType", "    return value.lower() if isinstance(value, str) else value.copy()\n"),
        ("value: Union[Label, Money]", "    if isinstance(value, Money):\n        return value\n    else:\n        return value.copy()\n"),
        ("value: Union[Label, Money]", "    return value if isinstance(value, Money) else value.copy()\n"),
        (
            "value: Union[Label, Money, Price]",
            "    if isinstance(value, Money):\n        pass\n    elif isinstance(value, Price):\n        pass\n"
            "    else:\n        return value.copy()\n",
        ),
        (
            "value: Union[Label, Money]",
            "    if isinstance(value, Money):\n        pass\n    elif value:\n        return value.copy()\n",
        ),
    ],
)
def test_the_else_side_of_an_isinstance_guard_removes_the_class(tmp_path: Path, params: str, body: str) -> None:
    assert COPY in _callees(tmp_path, params, body)


@pytest.mark.parametrize(
    ("params", "body"),
    [
        ("value: LabelType", "    if isinstance(value, Label):\n        pass\n    else:\n        return value.split()\n"),
        ("value: LabelType", "    return value.lower() if isinstance(value, Label) else value.split()\n"),
        ("value: LabelType", "    if isinstance(value, str):\n        return value.split()\n"),
        ("value: Union[Label, Money]", "    if isinstance(value, Label):\n        pass\n    else:\n        return value.copy()\n"),
    ],
)
def test_a_class_the_guard_or_the_union_rules_out_is_not_called(tmp_path: Path, params: str, body: str) -> None:
    assert not {COPY, SPLIT} & _callees(tmp_path, params, body)


@pytest.mark.parametrize(
    ("params", "body", "called"),
    [
        ("value: Union[Label, Money]", "    return value.copy()\n", {"text.py:Label", "money.py:Money"}),
        (
            "value: Union[Label, Money, Price]",
            "    if isinstance(value, Money):\n        pass\n    else:\n        return value.copy()\n",
            {"text.py:Label", "money.py:Price"},
        ),
    ],
)
def test_each_class_that_is_left_may_be_called(tmp_path: Path, params: str, body: str, called: set[str]) -> None:
    app = f"from typing import Union\n\nfrom shop.money import Money, Price\nfrom shop.text import Label\n\n\ndef use({params}):\n{body}"
    graph = build_python_graph(tmp_path, {**SHOP, "app.py": app}, dead_code=False)
    assert called_by(graph, "app.py:use:Function") == {f"shop/{name}.copy:Method": [MAY_RUN] for name in called}


@pytest.mark.parametrize(
    "value",
    [
        "Label.parse(self.title) if isinstance(self.title, str) else self.title.copy()",
        "(\n                Label.parse(self.title)\n                if isinstance(self.title, str)\n"
        "                else self.title.copy()\n            )",  # parenthesized over several lines
    ],
)
def test_an_attribute_declared_through_an_alias_is_typed_on_the_else_side(tmp_path: Path, value: str) -> None:
    app = (
        "from typing import Optional\n\nfrom shop.text import Label, LabelType\n\n\n"
        "class Panel:\n"
        "    def __init__(self, title: Optional[LabelType] = None) -> None:\n"
        "        self.title = title\n\n"
        "    def render(self) -> None:\n"
        "        if self.title:\n"
        f"            text = {value}\n"
        "            text.pad(1)\n"
    )
    graph = build_python_graph(tmp_path, {**SHOP, "app.py": app}, dead_code=False)
    calls = {e.target_id for e in graph.get_edges(edge_type=EdgeType.CALLS) if e.source_id == "app.py:Panel.render:Method"}
    assert {COPY, PAD} <= calls


BOUND = """from typing import Callable, TypeVar


class Command:
    def make(self): ...
class Group(Command):
    def add(self): ...
class Other:
    def make(self): ...
F = TypeVar("F", bound=Callable)
CT = TypeVar("CT", bound=Command)
GT = TypeVar("GT", bound="Group")
ONE = TypeVar("ONE", Command, Other)
ANY = TypeVar("ANY")


def command(name=None, cls: type[CT] | None = None) -> Callable[[F], Command | CT]: ...
def bare(f) -> Command | CT: ...
def below(name=None) -> Callable[[F], Command | GT]: ...
def new[C: Command](name=None) -> Callable[[F], Command | C]: ...
def one(name=None) -> Callable[[F], Command | ONE]: ...
def some(name=None) -> Callable[[F], Command | ANY]: ...
def option(name) -> Callable[[F], F]: ...
"""
SURE, OPEN = {"Command.make": 0.8}, {"Command.make": MAY_RUN}
DECORATORS = {
    "@command()": SURE,
    "@command(cls=Group)": SURE,
    "@bare": SURE,
    "@option('x')\n@command()": SURE,
    "@below()": SURE,
    "@new()": SURE,
    "@one()": {**OPEN, "Other.make": MAY_RUN},
    "@some()": OPEN,
}


def test_a_type_variable_in_a_union_is_what_it_is_bound_to(tmp_path):
    """``Command | CT`` with ``CT`` bound to ``Command`` is a ``Command``, as click writes it; one bound to nothing can be anything."""
    uses = "".join(f"\n\n{written}\ndef cli{n}(): ...\n\n\ndef use{n}(): cli{n}.make()\n" for n, written in enumerate(DECORATORS))
    typed = "\n\ndef typed(x: Command | CT): x.make()\n"
    graph = build_python_graph(tmp_path, {"app.py": BOUND + uses + typed}, dead_code=False)
    found = {name: {} for name in (*DECORATORS, "typed")}
    names = {f"use{n}": written for n, written in enumerate(DECORATORS)} | {"typed": "typed"}
    for edge in graph.get_edges(edge_type=EdgeType.CALLS):
        if edge.target_id.endswith(".make:Method"):
            found[names[edge.source_id.split(":")[1]]][edge.target_id.split(":")[1]] = edge.confidence
    assert found == {**DECORATORS, "typed": SURE}
