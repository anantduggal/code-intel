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


def test_names_that_are_set_from_each_other_ask_no_more_than_there_is_to_ask(tmp_path, monkeypatch):
    """Each call here may run what one of the others gives: when the answers of a step were not kept, a build of these lines had no end."""
    asked: list[str] = []
    callee = _ClassResolver._callee

    def counted(self, how, text, *rest):
        asked.append(text)
        assert len(asked) < 5000
        return callee(self, how, text, *rest)

    monkeypatch.setattr(_ClassResolver, "_callee", counted)
    code = (
        "b = Node\n\n\nclass Node(Base):\n    def left(self):\n        try:\n            b = b.left.go\n        except AttributeError:\n            b = b()\n"
        "        self.right = b.right()\n\n\nb = a\ntry:\n    b = b.right()()()\nexcept AttributeError:\n    pass\n"
    )
    build_python_graph(tmp_path, {"run.py": code})


RUNS = (
    "from typing import Protocol\n\n\nclass Cart:\n    def total(self): ...\n\n\nclass Runs(Protocol):\n    def __call__(self) -> Cart: ...\n\n\n"
    "def outer() -> Runs:\n    def inner(): ...\n    return inner\n\n\n"
)
BY_ITS_TYPE = {
    "called at once": f"{RUNS}def user(): outer()().total()\n",
    "kept in a name": f"{RUNS}def user():\n    run = outer()\n    run().total()\n",
    "kept in a field": f"{RUNS}class Box:\n    def __init__(self): self.run = outer()\n    def user(self): self.run().total()\n",
    "of the module": f"{RUNS}RUN = outer()\n\n\ndef user(): RUN().total()\n",
    "a fixture": f"import pytest\n{RUNS}@pytest.fixture\ndef run() -> Runs:\n    def inner(): ...\n    return inner\n\n\ndef test_user(run): run().total()\n",
}


@pytest.mark.parametrize("code", BY_ITS_TYPE.values(), ids=BY_ITS_TYPE)
def test_a_def_that_is_given_back_under_a_type_is_called_and_so_is_the_type(tmp_path, code):
    """Who changes what ``Runs.__call__`` takes has to know of it, and who changes ``inner``."""
    file = "test_app.py" if "pytest" in code else "app.py"
    user = next(name for name in ("test_user", "user") if f"def {name}(" in code)
    found = {(name.replace("run.inner", "outer.inner"), sure) for name, sure in _calls(build_python_graph(tmp_path, {file: code}), user)}
    assert found - {("outer", 1.0), ("RUN", 1.0)} == {("outer.inner", 0.8), ("Runs.__call__", 0.8), ("Cart.total", 0.8)}


@pytest.mark.parametrize("other", ["unknown(1)", "self.other", "super().pick()"])
def test_a_written_type_is_as_sure_as_it_is_whatever_else_is_given_back(tmp_path, other):
    """SQLAlchemy: ``result_processor(..) -> Optional[_ResultProcessorType]`` gives a def of a factory back, or one that comes by a module."""
    code = f"""{RUNS}class Base:
    def pick(self) -> Runs: ...


class Pick(Base):
    def pick(self) -> Runs:
        if self.early:
            return outer()
        return {other}


def user():
    run = Pick().pick()
    run()
"""
    found = _calls(build_python_graph(tmp_path, {"app.py": code}), "user")
    assert {("outer.inner", 0.6), ("Runs.__call__", 0.8)} <= found


def test_a_class_that_is_given_back_is_built_and_not_the_one_of_the_written_type(tmp_path):
    code = "class Cart:\n    def total(self): ...\n\n\ndef kind() -> type[Cart]:\n    class Big(Cart): ...\n    return Big\n\n\ndef user(): kind()()\n"
    assert _calls(build_python_graph(tmp_path, {"app.py": code}), "user") == {("kind", 1.0), ("kind.Big", 0.8)}


SESSIONS = """from typing import Any, Generic, TypeVar

_S = TypeVar("_S", bound="Session")


class Session:
    def query(self) -> "Query": ...


class Query:
    def all(self): ...


class sessionmaker(Generic[_S]):
    def __init__(self, bind=None): ...
    def __call__(self, **more: Any) -> _S: ...
"""
#: As in SQLAlchemy's examples. What ``Session()`` gives is a ``T`` that ``sessionmaker`` was made with: nobody says what that is.
SET_ANEW = {
    "in a def": (
        "from lib import Session, sessionmaker\n\n\ndef user():\n    Session = sessionmaker(1)\n    Session().query().all()\n",
        0.8,
    ),
    "at the top": (
        "from lib import Session, sessionmaker\n\nSession = sessionmaker(1)\n\n\ndef user():\n    s = Session()\n    s.query().all()\n",
        0.6,
    ),
}


@pytest.mark.parametrize(("code", "sure"), SET_ANEW.values(), ids=SET_ANEW)
def test_a_call_that_leads_nowhere_takes_no_imported_class_away(tmp_path, code, sure):
    found = _calls(build_python_graph(tmp_path, {"lib.py": SESSIONS, "app.py": code}), "user")
    assert {("Session.query", sure), ("Query.all", sure)} <= found


MAKE = "class Cart:\n    def total(self): ...\n\n\ndef make() -> Cart: ...\n"
KNOWN = "import pytest\nfrom shop import Cart, unknown\n\n\n@pytest.fixture\ndef make() -> Cart:\n    return unknown()\n\n\ndef test_it(make): make().total()\n"


@pytest.mark.parametrize(
    ("code", "links"),
    [("from shop import make\n\n\nclass Mixin:\n    def test_it(self, make): make().total()\n", {("Cart.total", 0.8)}), (KNOWN, set())],
    ids=["given by nobody that we see", "a fixture that gives a Cart"],
)
def test_the_argument_of_a_test_and_a_function_of_its_name(tmp_path, code, links):
    """SQLAlchemy's ``ResetFixture`` takes ``testing_engine`` from a class that only its subclasses have, and imports the function that it is made of."""
    found = _calls(build_python_graph(tmp_path, {"shop.py": MAKE, "test_app.py": code}))
    assert {link for link in found if link[0].startswith("Cart")} == links


MOCKS = """class Mock:
    def __call__(self, f=None): ...
    def start(self): ...
    def stop(self): ...


class Proxy(Mock):
    def stop(self): ...


def make() -> Mock: ...


def user(x):
    kind = {0}
    {1}
"""
#: Moto: ``clss = ServerModeMockAWS if .. else MockAWS``, ``clss().__call__(func=func)``. ``kind()`` makes an object, and runs no ``__call__``.
KINDS = {
    "what both have": ("Proxy if x else Mock", "kind().start()", {("Mock", 0.6), ("Proxy", 0.6), ("Mock.start", 0.8)}),
    "what each has": ("Proxy if x else Mock", "kind().stop()", {("Mock", 0.6), ("Proxy", 0.6), ("Mock.stop", 0.6), ("Proxy.stop", 0.6)}),
    "made and no more": ("Proxy if x else Mock", "kind()", {("Mock", 0.6), ("Proxy", 0.6)}),
    "called by name": ("Proxy if x else Mock", "kind().__call__(x)", {("Mock", 0.6), ("Proxy", 0.6), ("Mock.__call__", 0.8)}),
    "called at once": ("Proxy if x else Mock", "kind()(x)", {("Mock", 0.6), ("Proxy", 0.6), ("Mock.__call__", 0.8)}),
    "a class or a def": ("Proxy if x else make", "kind().start()", {("make", 0.6), ("Proxy", 0.6), ("Mock.start", 0.8)}),
    "a class or an object": ("Proxy if x else Mock()", "kind()", {("Mock", 1.0), ("Proxy", 0.6), ("Mock.__call__", 0.6)}),
}


@pytest.mark.parametrize(
    "other", ["", "from elsewhere import other\n", "from elsewhere import *\n"], ids=["set nowhere", "from outside", "by a star"]
)
def test_a_name_that_nobody_knows_takes_no_class_away(tmp_path, other):
    """Werkzeug: ``resp = Response(..)`` in one branch and ``resp = e`` in the other, then ``resp(environ, start_response)``."""
    code = MOCKS.format("Mock()\n    if x:\n        kind = other", "kind(x)")
    assert ("Mock.__call__", 0.6) in _calls(build_python_graph(tmp_path, {"app.py": other + code}), "user")


@pytest.mark.parametrize(("kind", "use", "links"), KINDS.values(), ids=KINDS)
def test_one_of_several_classes_makes_an_object(tmp_path, kind, use, links):
    assert _calls(build_python_graph(tmp_path, {"app.py": MOCKS.format(kind, use)}), "user") == links


CHECKED = """def checked(function=None, **options): ...


class Top:
    kind = 1

    @checked
    def __call__(self, value): ...
    def go(self): ...


def user():
    class Inner(Top):
        kind = 2

    each = Inner()
    each.go()
    each(1)
    return each.kind
"""


def test_an_object_of_a_class_inside_a_def_is_as_sure_as_any(tmp_path):
    """IPython, Pydantic: ``Inner()`` makes an object, and does not run the ``__call__`` whose decorator may give something else."""
    graph = build_python_graph(tmp_path, {"app.py": CHECKED})
    assert _calls(graph, "user") == {("user.Inner", 1.0), ("Top.go", 0.8), ("Top.__call__", 0.8)}
    assert [(e.target_id.split(":")[1], e.confidence) for e in graph.get_edges(edge_type=EdgeType.READS)] == [("user.Inner.kind", 1.0)]


TABLES = {
    "a dict, handed on to who knows what": "def made(name, call):\n    env = {'call': call, 'cart': Cart}\n    exec(name, env)\n    found = env[name]\n    return found\n\n\nselect = made('a', make)\n\n\ndef user(): select(1)\n",
    "a dict": "def user(name):\n    env = {'cart': Cart, 'box': Box}\n    kind = env[name]\n    kind(1).total()\n",
    "a dict of one": "def user(name):\n    env = {'cart': Cart}\n    kind = env[name]\n    kind(1).total()\n",
    "a list": "def user():\n    kinds = [Cart, Box]\n    kinds.append(make)\n    for kind in kinds: kind(1).total()\n",
    "pairs": "def user():\n    kinds = [('cart', Cart), ('box', Box)]\n    for name, kind in kinds: kind(1).total()\n",
    "under another name": "def user(name):\n    env = {'cart': Cart, 'box': Box}\n    kind = env[name]\n    other = kind if name else Box\n    kept = kind\n    kept(1).total()\n",
}


@pytest.mark.parametrize("code", TABLES.values(), ids=TABLES)
def test_what_a_table_gives_is_not_followed(tmp_path, code):
    """Which one it gives hangs on the key, and on all that is done to the table: SQLAlchemy of 2014 makes ``select`` by an ``exec`` into one."""
    code = f"{MAKE}\n\nclass Box:\n    def total(self): ...\n\n\n{code}"
    assert _calls(build_python_graph(tmp_path, {"app.py": code}), "user") <= {("made", 1.0), ("make", 1.0)}


@pytest.mark.parametrize("each", ["kind in [Cart, Box]", "name, kind in [('cart', Cart), ('box', Box)]"])
def test_a_loop_over_a_list_that_is_written_there_comes_to_each(tmp_path, each):
    code = f"{MAKE}\n\nclass Box:\n    def total(self): ...\n\n\ndef user():\n    for {each}: kind().total()\n"
    links = {("Cart", 0.6), ("Box", 0.6), ("Cart.total", 0.6), ("Box.total", 0.6)}
    assert _calls(build_python_graph(tmp_path, {"app.py": code}), "user") == links


def test_a_method_of_a_class_out_of_a_table_and_names_beside_each_other_are_followed(tmp_path):
    code = (
        "class Cart:\n    limit = 3\n\n    @classmethod\n    def make(cls): ...\n    def total(self): ...\n\n\nclass Big(Cart): ...\n\n\n"
    )
    code += "def user():\n    kinds = (Cart,)\n    for kind in kinds:\n        kind.make()\n        print(kind.total, kind.limit)\n\n\n"
    code += "def other():\n    one, two = Cart, Big\n    one().total()\n"
    graph = build_python_graph(tmp_path, {"app.py": code})
    assert _calls(graph, "user") == {("Cart.make", 0.8)}
    assert {(str(e.type), e.target_id.split(":")[1]) for e in graph.get_edges() if e.source_id.endswith(":user:Function")} >= {
        ("REFERENCES", "Cart.total"),
        ("READS", "Cart.limit"),
    }
    assert _calls(graph, "other") == {("Cart", 1.0), ("Cart.total", 0.8)}


ENGINES = """class Rows:
    def first(self): ...


class Link:
    def __enter__(self) -> "Link": ...
    def run(self) -> Rows: ...


class Engine:
    def connect(self) -> Link: ...


def engine() -> Engine: ...
"""
CONFTEST = "import pytest\nimport db\n\n\n@pytest.fixture\ndef made():\n    def gen():\n        return db.engine()\n    yield gen\n"
STEPS = "    e = {0}()\n    with e.connect() as link:\n        rows = link.run()\n        rows.first()\n"


def test_a_chain_is_followed_as_far_from_a_fixture_as_from_an_import(tmp_path):
    """SQLAlchemy: ``e = testing_engine()``, ``with e.connect() as connection:``, ``connection.execute(..).fetchall()``."""
    code = "from db import engine\n\n\ndef test_it(made):\n" + STEPS.format("made") + "\n\ndef test_other():\n" + STEPS.format("engine")
    graph = build_python_graph(tmp_path, {"db.py": ENGINES, "conftest.py": CONFTEST, "test_app.py": code})
    chain = {("Engine.connect", 0.8), ("Link.run", 0.8), ("Rows.first", 0.8)}
    assert chain <= _calls(graph, "test_other")
    assert chain <= _calls(graph)


PAIR = "class {0}:\n    def go(self): ...\n\n\nclass {1}({0}):\n    def go(self): ...\n\n\n"
GIVES = "def outer():\n    def make(){0}\n    return make\n\n\nclass K:\n    def m(self):\n        return outer()\n"


@pytest.mark.parametrize("use", ["outer()().go()", "f = outer()\n    f().go()", "y = outer()()\n    z = y\n    z.go()", "K().m()().go()"])
def test_what_is_said_of_a_def_with_two_imports_is_of_the_same_one(tmp_path, use):
    """The one makes a Cart and none below it, the other is written to give a Box, or one below that."""
    files = {
        "a.py": PAIR.format("Cart", "Big") + GIVES.format(":\n        return Cart()"),
        "b.py": PAIR.format("Box", "Small") + GIVES.format(" -> Box: ..."),
        "app.py": f"try:\n    from a import K, outer\nexcept ImportError:\n    from b import K, outer\n\n\ndef use():\n    {use}\n",
    }
    graph = build_python_graph(tmp_path, files)
    assert {e.target_id.split(":")[1] for e in graph.get_edges(edge_type=EdgeType.CALLS) if ".go:" in e.target_id} == {
        "Cart.go",
        "Box.go",
        "Small.go",
    }
