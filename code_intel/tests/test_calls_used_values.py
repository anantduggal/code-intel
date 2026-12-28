"""A call on a value whose type nothing says leads to the classes that have everything the code uses on it, as a possible link."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.constants import MAY_RUN, EdgeType
from code_intel.db import GraphStore
from code_intel.graph import KnowledgeGraph
from code_intel.mcp.tools.callers import format_callers
from code_intel.review import code_of
from code_intel.review.engine import review
from code_intel.review.pack import pack_context
from code_intel.tests.differential import Repo, build, load, run_replay
from code_intel.tests.graph_fixture import build_python_graph, dead_status
from pipeline import call_tracer
from pipeline.call_tracer import trace_calls
from pipeline.checker import Answers, Declaration
from pipeline.symbol_table import SymbolTable
from pipeline.used_values import TIER

SHOP = """
class Cart:
    def total(self, tax=0):
        return tax

    def clear(self):
        return None


class Invoice:
    def total(self, tax=0):
        return tax


class Gift(Cart):
    def wrap(self):
        return 1
"""


def _links(graph: KnowledgeGraph, file: str = "") -> dict[str, set[str]]:
    """Caller (of one file, if it is named) -> the methods that a used value leads to."""
    found: dict[str, set[str]] = {}
    for edge in graph.get_edges(edge_type=EdgeType.CALLS):
        if (edge.metadata or {}).get("resolution_tier") == TIER and edge.source_id.startswith(file):
            assert edge.confidence == MAY_RUN and edge.metadata["why"]
            found.setdefault(edge.source_id.split(":")[1], set()).add(edge.target_id.split(":")[1])
    return found


def _built(tmp_path, ways: dict[str, str], shop: str = SHOP) -> dict[str, dict[str, set[str]]]:
    """The links of each way to call, which is a file of its own beside the shop."""
    files = {f"app{n}.py": app for n, app in enumerate(ways.values())}
    graph = build_python_graph(tmp_path, {"shop.py": shop, **files}, dead_code=False)
    return {way: _links(graph, f"{file}:") for way, file in zip(ways, files, strict=True)}


LINKED = {
    "each class that has the name": ("def pay(cart):\n    return cart.total()\n", {"pay": {"Cart.total", "Invoice.total"}}),
    "only one has both names": (
        "def pay(cart):\n    cart.clear()\n    return cart.total()\n",
        {"pay": {"Cart.total", "Cart.clear"}},
    ),
    "a name from a class above counts": (
        "def pay(cart):\n    cart.wrap()\n    return cart.total()\n",
        {"pay": {"Gift.wrap", "Cart.total"}},
    ),
    "a field set from a parameter": (
        "class Till:\n    def __init__(self, cart):\n        self.cart = cart\n\n    def empty(self):\n        self.cart.clear()\n\n"
        "    def pay(self):\n        return self.cart.total()\n",
        {"Till.empty": {"Cart.clear"}, "Till.pay": {"Cart.total"}},
    ),
    "a parameter of the function around": (
        "def pay(cart):\n    def later():\n        return cart.wrap()\n    return later\n",
        {"pay.later": {"Gift.wrap"}},
    ),
    "a default of None": (
        "def pay(cart=None):\n    if cart is None:\n        cart = None\n    return cart.wrap()\n",
        {"pay": {"Gift.wrap"}},
    ),
}


def test_a_value_leads_to_the_classes_that_have_what_is_used(tmp_path):
    found = _built(tmp_path, {way: app for way, (app, _) in LINKED.items()})
    assert found == {way: links for way, (_, links) in LINKED.items()}


def test_implicit_text_does_not_hide_calls_on_an_untyped_value(tmp_path):
    ways = {
        operation: f"def declare(entity):\n    entity.bind()\n    {operation}\n    entity.declare()\n"
        for operation in ('repr(f"{entity}")', "print(entity)", "str(entity)")
    }
    queue = """\
class Queue:
    def bind(self): pass
    def declare(self): pass
"""
    assert _built(tmp_path, ways, queue) == {operation: {"declare": {"Queue.bind", "Queue.declare"}} for operation in ways}


def test_a_checked_use_does_not_hide_other_possible_receivers(tmp_path):
    shop = """\
class A:
    def left(self): pass
    def go(self): pass

class B:
    def go(self): pass
"""
    guard_blocks = {
        "if": "    if isinstance(value, A):\n        value.left()\n",
        "while": "    while isinstance(value, A):\n        value.left()\n        break\n",
        "match": "    match value:\n        case A():\n            value.left()\n",
    }
    ways = {name: "from shop import A\n\ndef use(value):\n" + body + "    value.go()\n" for name, body in guard_blocks.items()}
    assert _built(tmp_path, ways, shop) == {name: {"use": {"A.go", "B.go"}} for name in guard_blocks}


def test_shape_guess_keeps_the_receivers_a_negative_check_does_not_exclude(tmp_path):
    shop = """\
class A:
    def left(self): pass
    def go(self): pass

class Child(A):
    def go(self): pass

class B:
    def go(self): pass
"""
    head = "from shop import A\n\ndef use(value):\n"
    ways = {
        "else": head + "    if isinstance(value, A):\n        value.left()\n    else:\n        value.go()\n",
        "return": head + "    if isinstance(value, A):\n        return None\n    value.go()\n",
        "continue": head + "    while True:\n        if isinstance(value, A):\n            continue\n        value.go()\n        break\n",
    }
    assert _built(tmp_path, ways, shop) == {name: {"use": {"B.go"}} for name in ways}


NOT_LINKED = {
    "no class has all the names": "def pay(cart):\n    cart.wrap()\n    cart.refund()\n",
    "too many arguments": "def pay(cart):\n    return cart.wrap(1, 2)\n",
    "an argument by a name that it does not take": "def pay(cart):\n    return cart.wrap(paper=1)\n",
    "a type of Python fits as well": "def pay(cart):\n    return cart.clear()\n",
    "a type of a library module that another file imports": "def pay(cart):\n    return cart.group(1)\n",
    "something else is put under the name": "def make():\n    return 1\n\n\ndef pay(cart):\n    cart = make()\n    return cart.wrap()\n",
    "a loop puts something under the name": "def pay(cart, all_):\n    for cart in all_:\n        cart.wrap()\n",
    "a comprehension has the name": "def pay(cart, all_):\n    return [cart.wrap() for cart in all_]\n",
    "a lambda has the name": "def pay(cart):\n    return lambda cart: cart.wrap()\n",
    "a lambda has the name, with a default": "def pay(cart):\n    return lambda cart=0: cart.wrap()\n",
    "an import has the name": "def pay(cart):\n    import far as cart\n    return cart.wrap()\n",
    "a case has the name": "def pay(cart, all_):\n    match all_:\n        case [cart]:\n            return cart.wrap()\n",
    "a case has the rest under the name": "def pay(cart, all_):\n    match all_:\n        case [_, *cart]:\n            return cart.wrap()\n",
    "a dictionary of arguments": "def pay(**cart):\n    return cart.wrap()\n",
    "a class and not an object, which is handed over": "class Till:\n    def pay(self, cart):\n        return cart.wrap(self)\n",
    "a type is written": "from shop import Invoice\n\n\ndef pay(cart: Invoice):\n    return cart.total()\n",
}


def test_nothing_is_linked_where_the_value_can_be_something_else(tmp_path):
    shop = "import re\n" + SHOP + "\n    def group(self, at):\n        return at\n"
    assert {way for way, links in _built(tmp_path, NOT_LINKED, shop).items() if links} == set()


#: What a method can be written to take, and what a call can hand over
TAKES = [
    "self", "self, x", "self, x=0", "self, x, y=0", "self, x, y", "self, x=0, *, currency", "self, x=0, *, currency=1", "self, x, /, y=0", "self, x=0, /, *, y",
    "self, *args", "self, x, *args, y=0", "self, **more", "self, x, /, **more", "*args", "",
]  # fmt: skip
KINDS = {"": TAKES, "@staticmethod": ["", "x", "x=0, *, y"], "@classmethod": ["cls", "cls, x, y=0"]}
GIVEN = [
    "",
    "1",
    "1, 2",
    "1, 2, 3",
    "x=1",
    "y=1",
    "1, x=1",
    "1, y=1",
    "1, currency=1",
    "currency=1",
    "x=1, y=2",
    "x=1, currency=1",
    "y=1, z=2",
]
METHODS = [(decorator, takes) for decorator, all_ in KINDS.items() for takes in all_]


def _methods(name: str) -> str:
    return "\n\n".join(
        f"class {name}{n}:\n    {decorator or '# as it is'}\n    def total{n}({takes}): ..." for n, (decorator, takes) in enumerate(METHODS)
    )


def test_a_method_is_linked_where_python_can_call_it_so(tmp_path):
    """Each kind of parameter with each kind of argument: held against Python, which makes the calls."""
    uses = [(n, k) for n in range(len(METHODS)) for k in range(len(GIVEN))]
    app = "\n\n".join(f"def use_{n}_{k}(cart):\n    return cart.total{n}({GIVEN[k]})" for n, k in uses)
    linked = _built(tmp_path, {"all": app}, shop=_methods("Cart"))["all"]
    program: dict[str, Any] = {}
    exec(f"{_methods('Cart')}\n\n{app}", program)

    def runs(n: int, k: int) -> bool:
        try:
            program[f"use_{n}_{k}"](program[f"Cart{n}"]())
        except TypeError:
            return False
        return True

    assert linked == {f"use_{n}_{k}": {f"Cart{n}.total{n}"} for n, k in uses if runs(n, k)}


#: What a method takes, what a call spreads -> whether Python can call it so.
SPREAD = [
    ("self, x, y", "*rest", True),
    ("self, x, y", "1, **rest", True),
    ("self, x, *, y", "1, *rest", False),
    ("self, x, *, y", "1, *rest, y=2", True),
    ("self", "1, *rest", False),
    ("self, x", "1, *rest, x=1", False),
    ("self, x", "*rest, z=1", False),
    ("self, x, /", "**rest, x=1", False),
    ("self, x, /, x_by_place=1", "1, x_by_place=2", True),
    ("self, x, /, **more", "*rest, x=1", True),
    ("self, x, y", "*rest, x=1", False),
    ("self, *, currency", "*rest", False),
    ("self, *, currency", "**rest", True),
    ("self, x, /", "**rest", False),
    ("self, x, **more", "1, self=2", False),
    ("self", "each for each in rest", False),
    ("self, x", "each for each in rest", True),
]


def test_what_a_spread_cannot_mend_is_no_call_of_the_method(tmp_path):
    shop = "\n\n".join(f"class Cart{n}:\n    def total{n}({takes}): ..." for n, (takes, *_) in enumerate(SPREAD))
    app = "\n\n".join(f"def pay{n}(cart, rest):\n    return cart.total{n}({given})" for n, (_, given, _) in enumerate(SPREAD))
    linked = _built(tmp_path, {"all": app}, shop)["all"]
    assert [row for n, row in enumerate(SPREAD) if row[2] != (f"pay{n}" in linked)] == []


def test_what_a_checker_knows_of_a_value_is_not_guessed_at(tmp_path):
    """Neither where it says the class at one call on it, nor where it says that the value is from outside."""
    graph = build_python_graph(
        tmp_path, {"shop.py": SHOP, "app.py": "def pay(cart):\n    cart.total()\n    return cart.total()\n"}, dead_code=False
    )
    assert _links(graph) == {"pay": {"Cart.total", "Invoice.total"}}
    invoice = Declaration("shop.py", 11, 8, "Invoice.total")
    for said in ([invoice], []):
        trace_calls(graph, SymbolTable(), tmp_path, answers=Answers({("app.py", 3, 16): said}))
        assert _links(graph) == {}


def test_a_method_of_a_class_that_nobody_makes_stays_dead(tmp_path):
    app = "def pay(cart):\n    return cart.wrap()\n\n\npay(None)\n"
    graph = build_python_graph(tmp_path, {"shop.py": SHOP, "app.py": app})
    assert _links(graph) == {"pay": {"Gift.wrap"}}
    assert dead_status(graph, "shop.py:Gift.wrap:Method") == "dead"
    made = build_python_graph(tmp_path / "made", {"shop.py": SHOP, "app.py": "from shop import Gift\n\n\n" + app + "Gift()\n"})
    assert dead_status(made, "shop.py:Gift.wrap:Method") == "alive"


def test_a_class_that_only_a_type_checker_sees_is_no_value(tmp_path):
    shop = "from typing import TYPE_CHECKING\n\n" + SHOP + "\n\nif TYPE_CHECKING:\n    class Shown:\n        def total(self): ...\n"
    pay = {"a call": "def pay(cart):\n    return cart.total()\n"}
    assert _built(tmp_path, pay, shop) == {"a call": {"pay": {"Cart.total", "Invoice.total"}}}


def test_a_program_without_an_ending_is_python_too(tmp_path):
    ship = "#!/usr/bin/env python3" + SHOP + "\n\ndef pay(cart):\n    return cart.wrap()\n"
    assert _links(build_python_graph(tmp_path, {"bin/ship": ship}, dead_code=False)) == {"pay": {"Gift.wrap"}}


def test_what_pytest_gives_is_known_by_its_fixture_and_not_guessed_at(tmp_path):
    """Also under another name for ``fixture``, and in a field that a fixture sets. What a helper keeps, its caller handed it."""
    text = (
        "import pytest\nfrom pytest import fixture as fx\n\n\n@pytest.fixture\ndef cart(gift):\n    return gift.wrap()\n\n\n"
        "@fx\ndef basket(gift):\n    return gift.wrap()\n\n\n"
        "def test_total(cart):\n    cart.total()\n\n\ndef check(cart):\n    cart.total()\n\n\n"
        "class TestTill:\n    @fx(autouse=True)\n    def ready(self, cart):\n        self.cart = cart\n\n"
        "    def test_field(self):\n        self.cart.total()\n\n\n"
        "class TestKept:\n    def keep(self, cart):\n        self.kept = cart\n\n    def test_kept(self):\n        self.kept.total()\n"
    )
    graph = build_python_graph(tmp_path, {"shop.py": SHOP, "tests/test_app.py": text}, dead_code=False)
    assert _links(graph) == {"check": {"Cart.total", "Invoice.total"}, "TestKept.test_kept": {"Cart.total", "Invoice.total"}}


def test_a_class_of_the_tests_counts_for_the_tests_alone(tmp_path):
    fake = "class Fake:\n    def wrap(self):\n        return 0\n\n\ndef helper(cart):\n    cart.wrap()\n"
    files = {"shop.py": SHOP, "app.py": "def pay(cart):\n    cart.wrap()\n", "tests/test_shop.py": fake}
    found = _links(build_python_graph(tmp_path, files, dead_code=False))
    assert found == {"pay": {"Gift.wrap"}, "helper": {"Gift.wrap", "Fake.wrap"}}


def test_what_the_class_alone_has_is_linked_beside_a_type_of_python(tmp_path):
    """``re.Match`` has a ``group`` and no ``wrap``."""
    shop = "import re\n" + SHOP + "\n    def group(self, at):\n        return at\n"
    app = "def pay(cart):\n    cart.wrap()\n    return cart.group(1)\n"
    assert _built(tmp_path, {"both": app}, shop) == {"both": {"pay": {"Gift.wrap", "Gift.group"}}}


def _write(path: str, text: str) -> Callable[[Repo], None]:
    return lambda repo: repo.write(path, text)


def test_an_update_gives_the_links_a_full_build_does(tmp_path):
    """No step edits the file that calls."""
    beside = {f"beside{n}.py": f"N = {n}\n" for n in range(9)}  # one changed file of three would be built in full
    steps = run_replay(
        tmp_path,
        [
            ("a class comes in a new file", _write("box.py", "class Box:\n    def wrap(self):\n        return 2\n")),
            ("its method takes more", _write("box.py", "class Box:\n    def wrap(self, paper):\n        return 2\n")),
            ("and takes nothing again", _write("box.py", "class Box:\n    def wrap(self):\n        return 3\n")),
            (
                "a file imports a module whose type fits as well",
                _write("text.py", "import textwrap\n\n\ndef wrap():\n    return textwrap\n"),
            ),
            ("the class goes", _write("box.py", "BOX = 1\n")),
        ],
        initial_files={"shop.py": SHOP, "app.py": "def pay(cart):\n    return cart.wrap()\n", **beside},
    )
    gift, box = {"Gift.wrap"}, {"Gift.wrap", "Box.wrap"}
    assert [_links(step.full).get("pay") for step in steps] == [box, gift, box, box, gift]
    for step in steps:
        assert step.incremental_path_taken and _links(step.incremental) == _links(step.full), step.name
        assert not step.db_diff, step.name


def test_an_update_keeps_such_a_link_beside_one_to_an_override(tmp_path):
    """``self.wrap`` may run what a class below makes of it, and ``other`` may be of that class: two reasons for one link."""
    pack = "class Pack:\n    def merge(self, other, text):\n        self.wrap(text)\n        return other.wrap(text)\n\n    def wrap(self, text):\n        return 1\n"
    box = "from mid import Mid\n\n\nclass Box(Mid):\n    def wrap(self, text):\n        return 2\n"
    steps = run_replay(
        tmp_path,
        [
            ("no type of Python fits any more", _write("text.py", "N = 1\n")),
            ("the class is not below it any more", _write("mid.py", "class Mid:\n    pass\n")),
        ],
        initial_files={"pack.py": pack, "mid.py": "from pack import Pack\n\n\nclass Mid(Pack):\n    pass\n", "box.py": box}
        | {"text.py": "import textwrap\n"}
        | {f"beside{n}.py": f"N = {n}\n" for n in range(9)},
    )
    assert [_links(step.full).get("Pack.merge", set()) for step in steps] == [
        {"Box.wrap"}
    ] * 2  # ``Pack.wrap`` is surely called: by ``self.wrap``
    for step in steps:
        assert step.incremental_path_taken and _links(step.incremental) == _links(step.full), step.name
        assert not step.db_diff, step.name


def test_an_update_does_not_read_a_caller_again_for_such_a_link(tmp_path, monkeypatch):
    """The links are looked for anew in every update anyway, from what the caller's file keeps."""
    read: list[str] = []
    real = call_tracer._extract_calls_from_file
    monkeypatch.setattr(call_tracer, "_extract_calls_from_file", lambda path, *more: read.append(path) or real(path, *more))
    repo, db = Repo(tmp_path / "repo"), tmp_path / "graph" / "graph.db"
    repo.write("shop.py", SHOP)
    for n in range(9):
        repo.write(f"app{n}.py", f"def pay{n}(cart):\n    return cart.wrap()\n")
    repo.commit("shop")
    build(repo.path, db, incremental=False)
    read.clear()
    repo.write("shop.py", SHOP + "\n\nLIMIT = 3\n")
    build(repo.path, db, incremental=True)
    assert read == ["shop.py"]
    assert _links(load(db)) == {f"pay{n}": {"Gift.wrap"} for n in range(9)}


def test_the_answer_puts_who_surely_calls_first_and_says_why_another_may(tmp_path):
    """The files stand the other way round."""
    repo = Repo(tmp_path / "repo")
    repo.write("shop.py", SHOP)
    repo.write("app.py", "def pay(cart):\n    cart.wrap()\n    cart.wrap()\n    return cart.total()\n")
    repo.write("sure.py", "from shop import Gift\n\n\ndef sure():\n    return Gift().wrap()\n")
    repo.commit("shop")
    db = tmp_path / "out" / "graph.db"
    runner = CliRunner()
    assert runner.invoke(cli, ["build", "--repo", str(repo.path), "--db", str(db)]).exit_code == 0
    said = json.loads(runner.invoke(cli, ["callers", "wrap", "--json", "--db", str(db)]).output)
    first, second = said["callers"]
    assert (first["name"], second["name"], said["count"], said["may_call"]) == ("sure", "pay", 2, 1)
    assert [at[:2] for at in second["called_at"]] == [[2, 9], [3, 9]]  # each place, not the first alone
    assert second["why"] == "nothing says what the value is; this class has all that is used on it: total, wrap"
    shown = runner.invoke(cli, ["callers", "wrap", "--db", str(db)]).output
    assert "2 callers, 1 of them only may call it" in shown and "pay may call wrap: nothing says what the value is" in shown
    adapter = GraphStore(db)
    adapter.init_db(read_only=True)
    title, first_row, _ = [line for line in format_callers("shop.py:Gift.wrap:Method", adapter).splitlines() if line]
    adapter.close()
    assert title.endswith(": 2, 1 of them only may call it") and first_row.startswith("1. sure ")


CART = "class Cart:\n    def total(self):\n        return [1]\n"
CHANGED = {
    "raises": CART.replace("return [1]", "raise ValueError(1)"),
    "returns None": CART.replace("return", "if self:\n            return None\n        return"),
    "generator": CART.replace("return [1]", "yield 1"),
    "async": CART.replace("def", "async def"),
    "removed": "class Cart:\n    pass\n",
    "one argument more": CART.replace("self", "self, tax"),
}


def test_a_review_says_what_breaks_of_a_call_that_is_sure_and_of_no_other(git_repo):
    repo = git_repo("shop")
    named = ["it_" + name.replace(" ", "_") for name in CHANGED]
    for name in named:
        repo.write(f"{name}/cart.py", CART.replace("total", name))
        repo.write(f"{name}/invoice.py", CART.replace("Cart", "Invoice").replace("total", name))
        repo.write(f"{name}/guess.py", f"def pay(bill):\n    return bill.{name}()[0]\n")
        repo.write(f"{name}/sure.py", f"from {name}.cart import Cart\n\n\ndef pay(bill: Cart):\n    return bill.{name}()[0]\n")
    repo.commit("shop")
    for name, changed in zip(named, CHANGED.values(), strict=True):
        repo.write(f"{name}/cart.py", changed.replace("total", name))
    repo.commit("change")
    told = {e.path for f in review(repo.path, "HEAD~1..HEAD").findings for e in f.evidence}
    expected = {f"{name}/sure.py" for name in named if name != "it_raises"}
    assert {path for path in told if path.endswith(("guess.py", "sure.py"))} == expected


def test_a_reviewer_is_told_that_such_a_call_only_may_be_one(git_repo):
    repo = git_repo("shop")
    repo.write("cart.py", CART)
    repo.write("invoice.py", CART.replace("Cart", "Invoice"))
    repo.write("pay.py", "def pay(bill):\n    return bill.total()\n")
    repo.write("sure.py", "from cart import Cart\n\n\ndef sure():\n    return Cart().total()\n")
    repo.commit("shop")
    repo.write("cart.py", CHANGED["raises"])
    repo.commit("change")
    report = review(repo.path, "HEAD~1..HEAD")
    assert report.context is not None
    linked, _, named = code_of.callers(report.context.hix, "Cart.total").partition("\nIts name stands in ")
    first, *rows = linked.splitlines()
    assert "pay.py" not in named and "invoice.py" in named
    assert first.endswith(": 1 callers, 1 that may call it")
    assert rows == [
        "sure.py:sure:Function  (sure.py:4)",
        "    5 |     return Cart().total()",
        "pay.py:pay:Function  (pay.py:1) may call it: nothing says what its value is",
        "    2 |     return bill.total()",
    ]
    text = pack_context(report, report.context)
    assert "caller: pay.py:2 in pay, which may call it" in text and "caller: sure.py:5 in sure" in text
    assert [c.callers for c in report.changed if c.name == "total"] == [1]


#: ``colour`` is a name that nothing of the repository has.
OTHERS = {
    "read": "print(x.colour)",
    "read alone": "x.colour",
    "called": "x.colour()",
    "set": "x.colour = 3",
    "set and read": "x.colour += 3",
    "deleted": "del x.colour",
    "read through": "x.colour.red.dark()",
    "in a text": "print(f'{x.colour}')",
    "in a comprehension": "print([x.colour for _ in 'ab'])",
    "in an annotation": "y: x.colour = 1",
    "entered": "with x.colour as c: ...",
    "set by a loop": "for x.colour in 'ab': ...",
    "in a function inside": "def inner(): return x.colour",
}


def test_what_no_class_has_rules_each_class_out_however_it_is_used(tmp_path) -> None:
    """No class of the repository has a ``colour``, so none can stand there, and what the tracer keeps of the uses makes no difference."""
    ways = {how: f"def pay(x):\n    {code}\n    return x.total(1)\n" for how, code in OTHERS.items()}
    ways["on a field"] = (
        "class Desk:\n    def __init__(self, x):\n        self.x = x\n\n    def pay(self):\n        return self.x.total(1)\n\n    def see(self):\n        return self.x.colour\n"
    )
    ways["not used"] = "def pay(x):\n    return x.total(1)\n"
    found = _built(tmp_path, ways)
    assert {how for how, links in found.items() if links} == {"not used"}
