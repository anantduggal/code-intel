"""A value that may be of one of several classes: a possible link to the method of each."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import MAY_RUN, EdgeType
from code_intel.tests.differential import Repo, run_replay
from code_intel.tests.graph_fixture import build_python_graph, call_pairs
from pipeline.call_tracer import _ClassResolver

THINGS = """class A:
    def go(self): ...


class B:
    def go(self): ...


def pick(y):
    if y:
        return A()
    return B()


class Holder:
    fixed: A
    inside = A()
    plain = 0

    def __init__(self, y, a: A, lines: list[A]):
        self.either = A() if y else B()
        self.later = A()
        self.fixed = y
        self.plain = A()
        self.lines = lines or []
        self.given = a

    def set(self, later):
        self.later = later
        self.inside = B()
"""


PARAMETERS = (
    "y, holder: Holder, lists: list[A] | list[B], of_two: A | B, given: B, either: list[A | B], by_name: dict[str, A | B], "
    "maybe: dict[str, A | None], texts: list[str | A], *rest: A, **named: A"
)


def _called(root: Path, body: str) -> dict[str, float]:
    app = f"from things import A, B, Holder, pick\n\n\ndef use({PARAMETERS}):\n    {body}\n"
    graph = build_python_graph(root, {"things.py": THINGS, "app.py": app}, dead_code=False)
    calls = graph.get_edges(edge_type=EdgeType.CALLS, source_id="app.py:use:Function")
    return {name: e.confidence for e in calls if (name := e.target_id.split(":")[1]).endswith(".go")}


@pytest.mark.parametrize(
    "body",
    [
        "(A() if y else B()).go()",
        "x = A() if y else B()\n    x.go()",
        "if y: x = A()\n    else: x = B()\n    x.go()",
        "x = A() or B()\n    w = y and x\n    w.go()",
        "pick(y).go()",
        "for x in lists: x.go()",
        "holder.either.go()",
        "holder.inside.go()",
        "of_two.go()",
        "for x in either: x.go()",
        "by_name['x'].go()",
        "for x in rest or either: x.go()",
        "(given or A()).go()",
        "(given and A()).go()",  # an object of a class below B may be falsy
    ],
)
def test_each_class_is_possible(tmp_path: Path, body: str) -> None:
    assert _called(tmp_path, body) == {"A.go": MAY_RUN, "B.go": MAY_RUN}


@pytest.mark.parametrize(
    "body",
    [
        "(y and A()).go()",
        "x = A() if y else y.other()\n    x.go()",
        "x = A()\n    if y: x = y\n    x.go()",
        "holder.later.go()",
    ],
)
def test_next_to_an_unknown_value_the_known_class_is_possible(tmp_path: Path, body: str) -> None:
    assert _called(tmp_path, body) == {"A.go": MAY_RUN}


@pytest.mark.parametrize(
    "body",
    [
        "x = None\n    if y: x = A()\n    x.go()",
        "(B() and A()).go()",  # a B is never falsy
        "(x := A()).go()",
        "holder.given.go()",
        "holder.fixed.go()",
        "holder.plain.go()",
        "for x in holder.lines: x.go()",
        "for x in rest: x.go()",
        "for x in rest or holder.lines: x.go()",
        "named['x'].go()",
        "maybe['x'].go()",
        "for x in texts: x.go()",
        "if (x := A()): x.go()",
        "(None or A()).go()",
    ],
)
def test_one_class_stays_sure(tmp_path: Path, body: str) -> None:
    """A declared attribute has its declared type whatever is assigned to it."""
    assert _called(tmp_path, body) == {"A.go": 0.8}


LOOPS = """class Url:
    def go(self): ...
    def copy(self) -> "Url": ...


class Tree:
    def __init__(self, other: "Tree | None" = None):
        if other is None:
            self.url = Url()
        else:
            self.url = other.url.copy()
        self.lost = other.lost
        self.named = self.make()
        self.named["x"] = other

    def make(self) -> Url: ...


class Table:
    def __init__(self, *rows: str | Url):
        self.rows = rows or first()


def first() -> tuple[Url, ...]: ...


def even(n):
    return odd(n) if n else Url()


def odd(n):
    return even(n) if n else Url()


def use(tree: Tree, table: Table, given: Tree):
    {body}
"""


@pytest.mark.parametrize(
    "body",
    [
        "tree.url.go()",
        "even(3).go()",
        "odd(3).go()",
        "url = Url()\n    url = url.copy()\n    url = given.url.copy()\n    url.go()",
        "tree.named.go()",
        "for row in table.rows:\n        if not isinstance(row, str): row.go()",
    ],
)
def test_a_value_that_leads_back_to_itself_adds_no_doubt(tmp_path: Path, body: str) -> None:
    graph = build_python_graph(tmp_path, {"app.py": LOOPS.replace("{body}", body)}, dead_code=False)
    calls = graph.get_edges(edge_type=EdgeType.CALLS, source_id="app.py:use:Function")
    assert [e.confidence for e in calls if e.target_id == "app.py:Url.go:Method"] == [0.8]


def test_an_attribute_that_is_only_copied_from_itself_is_unknown(tmp_path: Path) -> None:
    graph = build_python_graph(tmp_path, {"app.py": LOOPS.replace("{body}", "tree.lost.go()")}, dead_code=False)
    assert graph.get_edges(edge_type=EdgeType.CALLS, source_id="app.py:use:Function") == []


def test_an_unknown_value_alone_gives_nothing(tmp_path: Path) -> None:
    assert _called(tmp_path, "x = y if y else y.other()\n    x.go()") == {}


def test_an_update_gives_the_links_a_full_build_does(tmp_path: Path) -> None:
    app = "from things import Holder, pick\n\n\ndef use(y, holder: Holder):\n    pick(y).go()\n    holder.later.go()\n"
    one = THINGS.replace("    return B()", "    return A()").replace("self.later = later", "pass")

    def first(repo: Repo) -> None:
        repo.write("things.py", THINGS)
        repo.write("use.py", app)

    steps = run_replay(
        tmp_path,
        [
            ("several", first),
            ("one", lambda repo: repo.write("things.py", one)),
            ("several again", lambda repo: repo.write("things.py", THINGS)),
        ],
    )
    got = [{t.split(":")[1] for s, t in call_pairs(step.full) if s == "use.py:use:Function" and t.endswith("Method")} for step in steps]
    assert got == [{"A.go", "B.go"}, {"A.go"}, {"A.go", "B.go"}]
    for step in steps[1:]:
        assert step.incremental_path_taken, step.name
        assert call_pairs(step.incremental) == call_pairs(step.full), step.name


TEXTS = """class Text:
    def split(self): ...
    def append(self, value): ...
    def total(self): ...


class Shelf:
    def __init__(self, y):
        self.text = ""
        if y:
            self.text = Text()


def made(y):
    if y:
        return ""
    return Text()
"""
BESIDE = {
    "a text here or there": "x = 'a b' if y else Text()",
    "a text first": "x = ''\n    if y: x = Text()",
    "a declared union": "x = given",
    "an attribute": "x = shelf.text",
    "returned": "x = made(y)",
}


def _sure(root: Path, body: str) -> dict[str, float]:
    app = (
        "import typing as t\nfrom requests import Session\nfrom texts import Shelf, Text, made\n\n\n"
        "def use(y, given: str | Text, shelf: Shelf, session: Session | Text, any: t.Any | Text, many: t.List[int] | Text):\n"
        f"    {body}\n"
    )
    graph = build_python_graph(root, {"texts.py": TEXTS, "app.py": app}, dead_code=False)
    calls = graph.get_edges(edge_type=EdgeType.CALLS, source_id="app.py:use:Function")
    return {name.removeprefix("Text."): e.confidence for e in calls if (name := e.target_id.split(":")[1]).startswith("Text.")}


@pytest.mark.parametrize("value", BESIDE.values(), ids=BESIDE)
def test_a_text_beside_an_object_makes_the_methods_that_a_text_has_possible(tmp_path: Path, value: str) -> None:
    """``x.split()`` may be the text's own; ``x.total()`` can only be ours."""
    assert _sure(tmp_path, f"{value}\n    x.split()\n    x.total()") == {"split": MAY_RUN, "total": 0.8}


@pytest.mark.parametrize(
    ("body", "sure"),
    [
        ("x = y and Text() or []\n    x.append(1)\n    x.total()", {"append": MAY_RUN, "total": 0.8}),
        ("x = [1] if y else Text()\n    x.append(1)\n    x.split()", {"append": MAY_RUN, "split": 0.8}),
        ("many.append(1)\n    many.total()", {"append": MAY_RUN, "total": 0.8}),
        ("session.total()", {"total": MAY_RUN}),  # nobody here knows what a class from outside has
        ("any.total()", {"total": MAY_RUN}),
        ("if isinstance(given, str): return\n    given.split()", {"split": 0.8}),
        ("if isinstance(given, Text): given.split()", {"split": 0.8}),
        ("if not isinstance(given, Text): raise ValueError\n    given.split()", {"split": 0.8}),
        ("if isinstance(given, (int, str)): return\n    if y: given.split()", {"split": 0.8}),
        ("if isinstance(given, str): y = 1\n    given.split()", {"split": MAY_RUN}),  # goes on
        ("if isinstance(given, str): return\n    given = given or ''\n    given.split()", {"split": MAY_RUN}),
        ("if isinstance(session, Session): pass\n    else: session.total()", {"total": 0.8}),
    ],
)
def test_what_else_the_value_may_be_decides(tmp_path: Path, body: str, sure: dict[str, float]) -> None:
    assert _sure(tmp_path, body) == sure


FALSY = """from abc import ABC
from enum import Enum
from outside import Model


class Card:
    def charge(self): ...

    def copy(self): ...


class Cash:
    def charge(self): ...

    def __bool__(self): ...


class Many(Cash): ...


class Plain(ABC):
    def charge(self): ...


class Kind(Enum):
    ONE = 1

    def charge(self): ...


class Loaded(Model):
    def charge(self): ...


class Sized:
    if FULL:
        def __len__(self): ...

    def charge(self): ...



def use(items: list, count: int, wallet: Cash, many: Many, plain: Plain, kind: Kind, loaded: Loaded, maybe: Card | None, sized: Sized):
    {body}
"""


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("x = items and Card()\n    x.copy()", {"Card.copy": MAY_RUN}),  # an empty list has a copy
        ("x = items and Card()\n    x.charge()", {"Card.charge": 0.8}),
        ("(count and Card()).charge()", {"Card.charge": 0.8}),
        ("(wallet and Card()).charge()", {"Card.charge": MAY_RUN, "Cash.charge": MAY_RUN}),
        ("x = wallet and Card()\n    x.charge()", {"Card.charge": MAY_RUN, "Cash.charge": MAY_RUN}),
        ("(many and Card()).charge()", {"Card.charge": MAY_RUN, "Cash.charge": MAY_RUN}),
        ("(Plain() and Card()).charge()", {"Card.charge": 0.8}),  # always truthy
        ("x = Plain()\n    (x and Card()).charge()", {"Card.charge": 0.8}),
        ("(Kind(1) and Card()).charge()", {"Card.charge": 0.8}),
        ("(Kind.ONE and Card()).charge()", {"Card.charge": MAY_RUN}),
        ("(plain and Card()).charge()", {"Card.charge": MAY_RUN, "Plain.charge": MAY_RUN}),  # an object of a subclass may be falsy
        ("(loaded and Card()).charge()", {"Card.charge": MAY_RUN, "Loaded.charge": MAY_RUN}),  # nobody here knows Model
        ("(maybe and Card()).charge()", {"Card.charge": 0.8}),
        ("(sized and Card()).charge()", {"Sized.charge": MAY_RUN, "Card.charge": MAY_RUN}),
        ("(wallet and count and Card()).charge()", {"Card.charge": MAY_RUN, "Cash.charge": MAY_RUN}),
        ("(wallet and Card() or plain).charge()", {"Card.charge": MAY_RUN, "Plain.charge": MAY_RUN}),  # a falsy one is not kept
        ("for one in items and [Card()]: one.charge()", {"Card.charge": 0.8}),  # of an empty list no item is charged
    ],
)
def test_the_left_side_of_and_counts_where_it_can_be_falsy(tmp_path: Path, body: str, expected: dict[str, float]) -> None:
    graph = build_python_graph(tmp_path, {"app.py": FALSY.replace("{body}", body)}, dead_code=False)
    calls = graph.get_edges(edge_type=EdgeType.CALLS, source_id="app.py:use:Function")
    assert {name: e.confidence for e in calls if "." in (name := e.target_id.split(":")[1]) and "__" not in name} == expected


GIVEN_A_TRUTH = """class Card:
    def charge(self): ...


class Account:
    {inside}

    def charge(self): ...


def empty(self): return False


{behind}
"""


@pytest.mark.parametrize(
    ("inside", "behind", "falsy"),
    [
        ("name = 1", "", False),
        ("__bool__ = lambda self: False", "", True),
        ("__len__: object = empty", "", True),
        ("name = 1", "Account.__bool__ = empty", True),
        ("name = 1", "Account.__bool__: object = empty", True),
        ("name = 1", "Account.__bool__, other = empty, 1", True),
        ("name = 1", 'setattr(Account, "__len__", empty)', True),
        ("name = 1", "class Other:\n    def __bool__(self): ...", False),
    ],
)
def test_however_a_class_gets_its_truth(tmp_path: Path, inside: str, behind: str, falsy: bool) -> None:
    app = "from shop import Account, Card\n\n\ndef use():\n    return (Account() and Card()).charge()\n"
    graph = build_python_graph(tmp_path, {"shop.py": GIVEN_A_TRUTH.format(inside=inside, behind=behind), "app.py": app}, dead_code=False)
    calls = graph.get_edges(edge_type=EdgeType.CALLS, source_id="app.py:use:Function")
    found = {name: e.confidence for e in calls if (name := e.target_id.split(":")[1]).endswith(".charge")}
    assert found == ({"Account.charge": MAY_RUN, "Card.charge": MAY_RUN} if falsy else {"Card.charge": 0.8})


def test_an_object_of_a_subclass_may_be_falsy(tmp_path: Path) -> None:
    app = """class Card:
    def charge(self): ...


class Base:
    def charge(self): ...


class Zero(Base):
    def __bool__(self): return False

    def charge(self): ...


def use(b: Base):
    return (b and Card()).charge()
"""
    graph = build_python_graph(tmp_path, {"app.py": app}, dead_code=False)
    calls = graph.get_edges(edge_type=EdgeType.CALLS, source_id="app.py:use:Function")
    found = {name: e.confidence for e in calls if (name := e.target_id.split(":")[1]).endswith(".charge")}
    assert found == dict.fromkeys(("Card.charge", "Base.charge", "Zero.charge"), MAY_RUN)


def test_a_decorated_def_is_one_of_several_values(tmp_path):
    """What the decorators of a def make, beside another class: in a variable, kept by a method, returned, and where it is falsy."""
    lib = """from typing import Callable, TypeVar

class Command:
    def go(self): ...
class Item:
    def go(self): ...
F = TypeVar("F", bound=Callable)
C = TypeVar("C", bound=Command)
def group(cls: type[C] = Command) -> Callable[[F], C]: ...
def option(*names: str) -> Callable[[F], F]: ...
"""
    app = """from lib import Item, group, option


@option("-x")
@group()
def top(): ...


def variable(flag):
    x = top if flag else Item()
    x.go()


def either(given=None):
    x = given or top
    x.go()


class Shop:
    def __init__(self, flag):
        @option("-x")
        @group()
        def one(): ...

        self.kept = one if flag else Item()

    def field(self): self.kept.go()


def gives(flag):
    @option("-x")
    @group()
    def many(): ...

    return many if flag else Item()


def returned(): gives(1).go()
"""
    graph = build_python_graph(tmp_path, {"lib.py": lib, "app.py": app}, dead_code=False)
    calls = [e for e in graph.get_edges(edge_type=EdgeType.CALLS) if e.target_id.endswith(".go:Method")]
    found = {(e.source_id.split(":")[1], e.target_id.split(":")[1].partition(".")[0]): e.confidence for e in calls}
    each = {(use, cls): MAY_RUN for use in ("variable", "Shop.field", "returned") for cls in ("Command", "Item")}
    assert found == {**each, ("either", "Command"): MAY_RUN}


SHARED = """from typing import Optional, Union


class Base:
    def go(self): ...
class A(Base):
    def own(self): ...
class B(Base):
    def own(self): ...
class C:
    def go(self): ...
class Rows:
    def all(self) -> list[A | B]: ...
Both = Union[A, B]


"""
ONE, EITHER = {"Base.go": 0.8}, {"Base.go": MAY_RUN}
SHARED_USES = {
    "an element": ("def use(r: Rows):\n    for x in r.all(): x.go()\n", ONE),
    "a union": ("def use(x: A | B): x.go()\n", ONE),
    "an alias": ("def use(x: Both): x.go()\n", ONE),
    "or None": ("def use(x: Optional[A | B]): x.go()\n", ONE),
    "a branch": ("def use(c):\n    x = A() if c else B()\n    x.go()\n", ONE),
    "two statements": ("def use(c):\n    x = A()\n    if c:\n        x = B()\n    x.go()\n", ONE),
    "returned": ("def make(c): return A() if c else B()\n\n\ndef use(c): make(c).go()\n", ONE),
    "kept": ("class K:\n    def __init__(self, c): self.x = A() if c else B()\n    def use(self): self.x.go()\n", ONE),
    "what a guard leaves": ("def use(x: A | B | C):\n    if isinstance(x, C): pass\n    else: x.go()\n", ONE),
    "a method of each": ("def use(x: A | B): x.own()\n", {"A.own": MAY_RUN, "B.own": MAY_RUN}),
    "another beside them": ("def use(x: A | B | C): x.go()\n", {**EITHER, "C.go": MAY_RUN}),
    "one that nobody knows": ("def use(c, y):\n    x = A() if c else y\n    x.go()\n", EITHER),
    "one that lacks it": ("def use(x: A | Rows): x.go()\n", EITHER),
}


def test_where_each_of_several_classes_has_the_same_method_it_is_the_one(tmp_path):
    files = {f"app{n}.py": SHARED + use for n, (use, _) in enumerate(SHARED_USES.values())}
    graph = build_python_graph(tmp_path, files, dead_code=False)
    found = {name: {} for name in SHARED_USES}
    for edge in graph.get_edges(edge_type=EdgeType.CALLS):
        path, user, _ = edge.source_id.split(":")
        if user in ("use", "K.use") and edge.target_id.endswith((".go:Method", ".own:Method")):
            found[[*SHARED_USES][int(path.removeprefix("app").removesuffix(".py"))]][edge.target_id.split(":")[1]] = edge.confidence
    assert found == {name: links for name, (_, links) in SHARED_USES.items()}


ANEW = """from typing import Any, overload


class A:
    def __init__(self, x): ...
    def strip(self): ...
    def keys(self): ...


@overload
def over(x: int) -> A: ...
@overload
def over(x: str) -> A: ...
def over(x) -> A | Any: ...
def wide(x) -> A | Any: ...


"""
STRIP = {"A.strip": 0.8}
ANEW_USES = {
    "set anew": ("def use(x: str | A):\n    x = A(x)\n    x.strip()\n", STRIP),
    "set anew where it is a text": ("def use(x: str | A):\n    if isinstance(x, str):\n        x = A(x)\n    x.strip()\n", STRIP),
    "a dict or ours": ("def use(x: dict | A):\n    x = A(x)\n    x.keys()\n", {"A.keys": 0.8}),
    "set anew, then from itself": ("def use(x: str | A):\n    x = A(x)\n    x = x.strip()\n    return x\n", STRIP),
    "from itself alone": ("def use(x: str | A):\n    x = x.strip()\n    return x\n", {"A.strip": MAY_RUN}),
    "a text again": ("def use(x: str | A):\n    x = str(x)\n    x.strip()\n", {}),
    "not set anew": ("def use(x: str | A): x.strip()\n", {"A.strip": MAY_RUN}),
    "overloads": ("def use(): over(1).strip()\n", STRIP),
    "none": ("def use(): wide(1).strip()\n", {"A.strip": MAY_RUN}),
}


def test_what_a_name_was_declared_to_be_does_not_count_after_it_is_set_anew(tmp_path):
    """Nor does the wide type of a body behind ``@overload``: who calls it sees the overloads."""
    files = {f"app{n}.py": ANEW + use for n, (use, _) in enumerate(ANEW_USES.values())}
    graph = build_python_graph(tmp_path, files, dead_code=False)
    found = {name: {} for name in ANEW_USES}
    for edge in graph.get_edges(edge_type=EdgeType.CALLS):
        path, user, _ = edge.source_id.split(":")
        if user == "use" and edge.target_id.endswith((".strip:Method", ".keys:Method")):
            found[[*ANEW_USES][int(path.removeprefix("app").removesuffix(".py"))]][edge.target_id.split(":")[1]] = edge.confidence
    assert found == {name: links for name, (_, links) in ANEW_USES.items()}


def _one_of(n: int) -> str:
    """A name that ``n`` ways through a function each give an object of another class."""
    classes = "".join(f"class C{i}:\n    def go(self): ...\n\n\ndef make{i}() -> C{i}: ...\n\n\n" for i in range(n))
    ways = "".join(f"    {'if' if i == 0 else 'elif'} x == {i}:\n        y = make{i}()\n" for i in range(n))
    return f"{classes}def user(x):\n{ways}    y.go()\n"


def test_each_way_to_set_a_name_is_followed_once(tmp_path, monkeypatch):
    """Not once again for each class that the others give."""
    followed: list[int] = []
    looping = _ClassResolver._looping
    monkeypatch.setattr(_ClassResolver, "_looping", lambda self, work: followed.append(1) or looping(self, work))
    counts = []
    for n in (20, 40):
        followed.clear()
        graph = build_python_graph(tmp_path / str(n), {"app.py": _one_of(n)})
        assert len([e for e in graph.get_edges(edge_type=EdgeType.CALLS) if e.target_id.split(":")[1].endswith(".go")]) == n
        counts.append(len(followed))
    assert counts[1] < 2.5 * counts[0], counts


@pytest.mark.parametrize("use", ["y = make()\n    y.go()", "make().go()"])
def test_a_name_with_two_imports_is_one_of_them_in_all_that_is_said_of_it(tmp_path, use):
    """The one gives a Cart and none below it, the other is written to give a Box, or one below that."""
    pair = "class {0}:\n    def go(self): ...\n\n\nclass {1}({0}):\n    def go(self): ...\n\n\n"
    files = {
        "a.py": pair.format("Cart", "Big") + "def make():\n    return Cart()\n",
        "b.py": pair.format("Box", "Small") + "def make() -> Box: ...\n",
        "app.py": f"try:\n    from a import make\nexcept ImportError:\n    from b import make\n\n\ndef use():\n    {use}\n",
    }
    graph = build_python_graph(tmp_path, files)
    assert {e.target_id.split(":")[1] for e in graph.get_edges(edge_type=EdgeType.CALLS) if ".go:" in e.target_id} == {
        "Cart.go",
        "Box.go",
        "Small.go",
    }
