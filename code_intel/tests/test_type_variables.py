"""A type that is written with a variable (``Reply = Order | Item``) uses the variable and the classes behind it."""

from __future__ import annotations

from collections.abc import Callable

from code_intel.constants import MAY_RUN, EdgeType
from code_intel.graph import KnowledgeGraph, places_of
from code_intel.tests.differential import Repo, run_replay
from code_intel.tests.graph_fixture import build_graph

KINDS = """import typing as t
from typing import NewType, Optional, TypeAlias, TypeVar, Union


class Order: ...


class Item: ...


Reply = Union[Order, Item, str]
One = Optional[Order]
PIPE = Order | Item
Quoted: TypeAlias = "Order | None"
Deep = t.Optional[Reply]
Same = Order
Text = Union[str, bytes]
type New = Order | Item
OrderId = NewType("OrderId", Order)
Number = NewType("Number", int)
Bound = TypeVar("Bound", bound="Order")
OneOf = TypeVar("OneOf", Order, Item)
Any_ = TypeVar("Any_")
Round = Optional["Round"]
Longer: TypeAlias = (  # both
    Reply | None
)
if t.TYPE_CHECKING:
    Checked = list[Order]
    Either = Order
else:
    Either = Item
try:
    from orjson import Encoder as Fallback
except ImportError:
    Fallback = Order
if t.TYPE_CHECKING:
    class Branch: ...
else:
    Branch = Order
number = 4
Made = make()
"""
APP = """import pkg.kinds
from pathlib import Path
from pkg import kinds as k
from pkg.kinds import (
    Any_, Bound, Branch, Checked, Deep, Either, Fallback, Longer, Made, New, Number, One, OneOf, Order, OrderId, PIPE, Quoted, Reply, Round, Same, Text, number
)

Mine = list[Order]
"""
#: What a parameter is written with -> what its function uses: the variables, and the classes behind them.
USED = {
    "Order": {"Order"},
    "Reply": {"Reply", "Order", "Item"},
    "Reply | None": {"Reply", "Order", "Item"},
    "'Reply'": {"Reply", "Order", "Item"},
    "k.Reply": {"Reply", "Order", "Item"},
    "pkg.kinds.Reply": {"Reply", "Order", "Item"},
    "list[Deep]": {"Deep", "Reply", "Order", "Item"},
    "Longer": {"Longer", "Reply", "Order", "Item"},
    "One": {"One", "Order"},
    "PIPE": {"PIPE", "Order", "Item"},
    "Quoted": {"Quoted", "Order"},
    "Same": {"Same", "Order"},
    "New": {"New", "Order", "Item"},
    "OrderId": {"OrderId", "Order"},
    "Bound": {"Bound", "Order"},
    "OneOf": {"OneOf", "Order", "Item"},
    "Checked": {"Checked", "Order"},
    "Mine": {"Mine", "Order"},
    # no class of the repository behind it
    "Text": {"Text"},
    "Number": {"Number"},
    "Any_": {"Any_"},
    "Round": {"Round"},
    "Path": {"<external>:Path"},
    # no type
    "number": set(),
    "Made": set(),
}
#: Two branches set ``Either``; ``Same`` is ``Order`` in any case. An import or a class can be what the name holds, too.
MAY_BE = {
    "Fallback": {"Fallback": 1.0, "Order": MAY_RUN},
    "Branch": {"Branch": 1.0, "Order": MAY_RUN},
    "Either": {"Either": 1.0, "Order": MAY_RUN, "Item": MAY_RUN},
    "Either | Same": {"Either": 1.0, "Same": 1.0, "Order": 1.0, "Item": MAY_RUN},
}


def _used(graph: KnowledgeGraph, source: str) -> dict[str, float]:
    """What a def is written with, without the file of the kinds; what is outside, by its whole name."""
    edges = [e for e in graph.get_edges(edge_type=EdgeType.USES_TYPE) if e.source_id == f"{source}:Function"]
    return {e.target_id.rsplit(":", 1)[0].removeprefix("pkg/kinds.py:").removeprefix("app.py:"): e.confidence for e in edges}


def test_the_classes_behind_a_variable(tmp_path):
    links = {written: dict.fromkeys(names, 1.0) for written, names in USED.items()} | MAY_BE
    uses = "".join(f"\n\ndef use{n}(x: {written}): ...\n" for n, written in enumerate(links))
    files = {
        "pkg/__init__.py": "from .kinds import Reply as Reply\n",
        "pkg/kinds.py": KINDS,
        "app.py": APP + uses,
        "passed_on.py": "from pkg import Reply\n\n\ndef use(x: Reply): ...\n",
    }
    graph = build_graph(tmp_path, files)
    assert {written: _used(graph, f"app.py:use{n}") for n, written in enumerate(links)} == links
    assert _used(graph, "passed_on.py:use") == links["Reply"]


def _write(path: str, text: str) -> Callable[[Repo], None]:
    return lambda repo: repo.write(path, text)


def test_an_update_gives_the_links_a_full_build_does(tmp_path):
    """No step edits the file with the type."""
    beside = {f"beside{n}.py": f"N = {n}\n" for n in range(9)}  # one changed file of a few would be built in full
    steps = [
        ("one class less", _write("pkg/kinds.py", KINDS.replace("Union[Order, Item, str]", "Union[Order, str]"))),
        ("no type any more", _write("pkg/kinds.py", KINDS.replace("Union[Order, Item, str]", "4"))),
        (
            "a variable of another module",
            _write("pkg/kinds.py", KINDS.replace("Reply = Union[Order, Item, str]", "from pkg.more import Reply")),
        ),
        ("which comes", _write("pkg/more.py", "class Extra: ...\n\n\nReply = Extra | None\n")),
    ]
    app = "from pkg.kinds import Reply\n\n\ndef use(x: Reply): ...\n"
    files = {"pkg/__init__.py": "", "pkg/kinds.py": KINDS, "app.py": app, **beside}
    done = run_replay(tmp_path, steps, initial_files=files)
    assert [set(_used(step.full, "app.py:use")) for step in done][:2] == [{"Reply", "Order"}, set()]
    assert set(_used(done[-1].full, "app.py:use")) == {"pkg/more.py:Reply", "pkg/more.py:Extra"}
    assert [(step.name, step.db_diff[:300]) for step in done if step.db_diff] == []


def test_a_link_to_what_is_behind_a_variable_has_the_place_of_the_variable(tmp_path):
    files = {
        "kinds.py": "class Order: ...\n\n\nReply = Order | None\n",
        "app.py": "from kinds import Order, Reply\n\n\ndef use(x: Reply, y: list[Reply]) -> Order: ...\n",
    }
    graph = build_graph(tmp_path, files)
    places = {e.target_id.split(":")[1]: [] for e in graph.get_edges(edge_type=EdgeType.USES_TYPE)}
    for e in graph.get_edges(edge_type=EdgeType.USES_TYPE):
        if e.source_id == "app.py:use:Function":
            places[e.target_id.split(":")[1]] += places_of(e.metadata)
    assert places == {"Reply": [[4, 11], [4, 26]], "Order": [[4, 11], [4, 26], [4, 37]]}
