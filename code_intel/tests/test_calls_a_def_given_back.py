"""A def that gives back a def: the call of what it gives leads to the inner one, and what that returns has its type, in a test whose
fixture is such a factory as in plain code."""

from __future__ import annotations

import pytest

from code_intel.constants import EdgeType
from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import run_replay
from code_intel.tests.graph_fixture import build_python_graph
from pipeline.call_tracer import _ClassResolver

SHOP = """class Cart:
    def total(self): ...


class Bill:
    def total(self): ...


def build():
    return Cart()
"""
TOP = "from contextlib import contextmanager\n\nimport pytest\n\nfrom shop import Bill, Cart, build\n\n\n"
FACTORY = "@pytest.fixture\ndef make():\n    def inner():\n        return Cart()\n    return inner\n"
TEST = "\n\ndef test_it(make):\n    make().total()\n"
INNER, CART, BILL = ("make.inner", 0.8), ("Cart.total", 0.8), ("Bill.total", 0.8)


def _calls(graph: KnowledgeGraph, name: str = "test_it") -> set[tuple[str, float]]:
    """What a test calls, without the fixtures that pytest runs for it."""
    return {
        (e.target_id.split(":")[1], e.confidence)
        for e in graph.get_edges(edge_type=EdgeType.CALLS)
        if e.source_id.split(":")[1].rpartition(".")[2] == name and (e.metadata or {}).get("call_type") != "fixture"
    }


FIXTURES = {
    "called and kept": (FACTORY + TEST.replace("make().total()", "cart = make()\n    cart.total()"), {INNER, CART}),
    "with a written type": (FACTORY.replace("inner():\n        return Cart()", "inner(n=1) -> Cart: ..."), {INNER, CART}),
    "yielded": (FACTORY.replace("return inner", "yield inner"), {INNER, CART}),
    "a lambda, which has no name to link": (FACTORY.replace("return inner", "return lambda: Cart()"), {CART}),
    "a function of the file": (FACTORY.replace("return inner", "return build"), {("build", 0.8), CART}),
    "a class": (FACTORY.replace("return inner", "return Cart"), {("Cart", 0.8), CART}),
    "made by the factory of another fixture": (
        FACTORY.replace("make", "basket")
        + "\n\n@pytest.fixture\ndef make(basket):\n    def inner():\n        return basket()\n    return inner\n",
        {INNER, CART},
    ),
    "one of two": (
        FACTORY.replace("    return inner", "    def other():\n        return Bill()\n    return inner if Cart else other"),
        {("make.inner", 0.6), ("make.other", 0.6), ("Cart.total", 0.6), ("Bill.total", 0.6)},
    ),
    "entered by with": (
        FACTORY.replace("    def inner():\n        return", "    @contextmanager\n    def inner():\n        yield")
        + TEST.replace("make().total()", "with make() as cart:\n        cart.total()"),
        {INNER, CART},
    ),
}


@pytest.mark.parametrize(("code", "links"), FIXTURES.values(), ids=FIXTURES)
def test_a_fixture_that_gives_a_def(tmp_path, code, links):
    code = code if "def test_it" in code else code + TEST
    assert _calls(build_python_graph(tmp_path, {"shop.py": SHOP, "tests/test_shop.py": TOP + code}, dead_code=False)) == links


NEAR = FACTORY.replace("inner", "nearer").replace("Cart", "Bill")
MADE = "from shop import Cart\n\n\ndef outer():\n    def inner(): return Cart()\n    return inner\n\n\nmake = outer()\nbuild_one = lambda: Cart()\n"
PLAIN = {
    "called at once": (
        "def outer():\n    def inner(): return Cart()\n    return inner\n\n\ndef test_it(): outer()().total()\n",
        {("outer.inner", 0.8), CART},
    ),
    "kept in an attribute": (
        "def outer():\n    def inner(): return Cart()\n    return inner\n\n\n"
        "class Shop:\n    def __init__(self): self.make = outer()\n\n    def test_it(self): self.make().total()\n",
        {("outer.inner", 0.8), CART},
    ),
    "a name of the def around, not that of the module": (
        "def outer():\n    build = Bill()\n    def inner(): return build\n    return inner\n\n\ndef test_it(): outer()().total()\n",
        {("outer.inner", 0.8), BILL},
    ),
    "a parameter of the def around, which nobody knows": (
        "def outer(build):\n    def inner(): return build()\n    return inner\n\n\ndef test_it(): outer(Bill)().total()\n",
        {("outer.inner", 0.8)},
    ),
    "the object of the method around": (
        "class Shop:\n    def __init__(self): self.cart = Cart()\n\n    def outer(self):\n        def inner(): return self.cart\n        return inner\n\n"
        "    def test_it(self): self.outer()().total()\n",
        {("Shop.outer.inner", 0.8), CART},
    ),
    "itself, and each other": (
        "def outer(): return outer\n\n\ndef ping(): return pong\n\n\ndef pong(): return ping\n\n\ndef test_it():\n    outer()()()\n    ping()()()\n",
        {("ping", 0.8), ("pong", 0.8), ("outer", 0.8)},
    ),
    "of a name that another file sets": ("from made import make\n\n\ndef test_it(): make().total()\n", {("outer.inner", 0.8), CART}),
    "a lambda of another file": ("from made import build_one\n\n\ndef test_it(): build_one().total()\n", {CART}),
    "a name of the def around that stands for a class": (
        "def outer():\n    Cart = Bill\n    def inner(): return Cart()\n    return inner\n\n\ndef test_it(): outer()().total()\n",
        {("outer.inner", 0.8), BILL},
    ),
    "a class, by its written type": (
        "def outer() -> type[Cart] | None: ...\n\n\ndef test_it(): outer()().total()\n",
        {("Cart", 0.8), CART},
    ),
    "a class of the module that a branch replaces is asked as before": (
        "class Till(Cart): ...\n\n\nif not Bill:\n    Till = Bill\nDesk = Till\n\n\ndef test_it(): Desk().total()\n",
        {("Desk", 1.0), ("Till", 1.0), CART},
    ),
    "an async def, awaited": (
        "def outer():\n    async def inner(): return Cart()\n    return inner\n\n\nasync def test_it():\n    f = outer()\n    (await f()).total()\n    (await outer()()).total()\n",
        {("outer.inner", 0.8), CART},
    ),
    "an async def that nobody awaits gives no object": (
        "def outer():\n    async def inner(): return Cart()\n    return inner\n\n\ndef test_it():\n    f = outer()\n    f().total()\n    outer()().total()\n",
        {("outer.inner", 0.8)},
    ),
    "an object is no def": ("def outer(): return Cart()\n\n\ndef test_it(): outer()().total()\n", set()),
}


@pytest.mark.parametrize(("code", "links"), PLAIN.values(), ids=PLAIN)
def test_a_def_that_gives_back_a_def(tmp_path, code, links):
    graph = build_python_graph(tmp_path, {"shop.py": SHOP, "made.py": MADE, "app.py": TOP + code}, dead_code=False)
    assert {
        (name, sure) for name, sure in _calls(graph) if (name, sure) not in {("outer", 1.0), ("ping", 1.0), ("Shop.outer", 0.8)}
    } == links


def test_an_update_gives_the_links_a_full_build_does(tmp_path):
    """No step edits the test."""
    files = {
        "shop.py": SHOP,
        "tests/conftest.py": TOP + FACTORY,
        "tests/unit/test_shop.py": TEST.lstrip(),
        **{f"beside{n}.py": "" for n in range(9)},
    }
    steps = [
        ("the inner def makes another object", lambda repo: repo.write("tests/conftest.py", TOP + FACTORY.replace("Cart", "Bill"))),
        ("a function of another file", lambda repo: repo.write("tests/conftest.py", TOP + FACTORY.replace("return inner", "return build"))),
        ("which makes another object", lambda repo: repo.write("shop.py", SHOP.replace("return Cart()", "return Bill()"))),
        ("a nearer conftest", lambda repo: repo.write("tests/unit/conftest.py", TOP + NEAR)),
    ]
    done = run_replay(tmp_path, steps, initial_files=files)
    build = ("build", 0.8)
    assert [_calls(step.full) for step in done] == [{INNER, BILL}, {build, CART}, {build, BILL}, {("make.nearer", 0.8), BILL}]
    assert [step.name for step in done if step.db_diff or not step.incremental_path_taken] == []


def test_twice_the_users_of_a_factory_read_it_no_more_often(tmp_path, monkeypatch):
    """What a def gives back is read once a build, however many call it and however deep they stand in each other."""
    read: list[str] = []
    returned = _ClassResolver._returned_hints
    monkeypatch.setattr(_ClassResolver, "_returned_hints", lambda self, fn, **more: (read.append(fn.id), returned(self, fn, **more))[1])

    def times(users: int) -> int:
        read.clear()
        code = "".join(f"\n\ndef user{n}():\n    f = outer()\n    f().total()\n" for n in range(users))
        outer = "def outer():\n    def inner(): return Cart()\n    return inner\n"
        build_python_graph(tmp_path / str(users), {"shop.py": SHOP, "app.py": TOP + outer + code}, dead_code=False)
        return len(read)

    assert times(20) == times(40) > 0


def test_a_def_that_gives_one_of_many_is_worked_out_once_for_all_of_them(tmp_path, monkeypatch):
    """And not again for each that it may give."""
    asked: list[str] = []
    gives = _ClassResolver._gives_a_def
    monkeypatch.setattr(_ClassResolver, "_gives_a_def", lambda self, fn, owner: (asked.append(fn.id), gives(self, fn, owner))[1])
    inner = "".join(f"    def i{n}(): return Cart()\n    if n == {n}: return i{n}\n" for n in range(12))
    graph = build_python_graph(
        tmp_path, {"shop.py": SHOP, "app.py": f"{TOP}def outer(n):\n{inner}\n\ndef test_it(): outer(1)()\n"}, dead_code=False
    )
    assert _calls(graph) == {("outer", 1.0)} | {(f"outer.i{n}", 0.6) for n in range(12)}
    assert asked.count("app.py:outer:Function") == 1


STEP = "class Step:\n    def then(self): return self\n\n\n"
SET_FROM_ITS_OWN_CALL = {
    "once": "def run(x):\n    x = x().then\n    x()\n",
    "in a loop": "def run(x):\n    while x:\n        x = x().then\n",
    "a method in between": "def run(node):\n    up = node.parent\n    node = up()\n    return node\n",
    "a method in between, try and else": "def run(node):\n    try:\n        up = node.parent\n    except AttributeError:\n        up = None\n"
    "    else:\n        node = up()\n    return node\n",
    "a method in between, in a loop": "def run(node):\n    while node:\n        up = node.parent\n        node = up()\n    return node\n",
    "a method in between, in a class": "class Tree:\n    def run(self, node):\n        up = node.parent\n        node = up()\n        return node\n",
    "two names in turns": "def run(a, b):\n    for _ in range(3):\n        a = b().left\n        b = a().right\n    a()\n",
    "a field": "class Run:\n    def run(self):\n        self.f = self.f().then\n        self.f()\n",
    "a known class to begin with": f"{STEP}def run(more):\n    x = Step().then\n    while more:\n        x = x().then\n    x()\n",
    "twice": f"{STEP}def run():\n    x = Step().then\n    x = x().then\n    x = x().then\n    x()\n",
}


@pytest.mark.parametrize("code", SET_FROM_ITS_OWN_CALL.values(), ids=SET_FROM_ITS_OWN_CALL)
def test_a_name_that_is_set_from_its_own_call_ends(tmp_path, code):
    called = {name for name, _ in _calls(build_python_graph(tmp_path, {"run.py": code}), "run")}
    assert called == ({"Step", "Step.then"} if STEP in code else set())
