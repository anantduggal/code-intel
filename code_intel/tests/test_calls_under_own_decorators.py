"""What a decorator of the project may give in place of a def's own result is not certain any more."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import MAY_RUN
from code_intel.tests.differential import Repo, run_replay
from code_intel.tests.graph_fixture import build_python_graph, called_by

LIB = """import contextlib
import functools
import typing
from functools import wraps
from typing import Callable, TypeVar, cast

import outside

F = TypeVar("F")


class A:
    def run(self): ...


class B:
    def run(self): ...


"""
SURE = 0.8
SWAP = "class Swap:\n    def __call__(self, f): return lambda *a: B()\n    def swap(self, f): return lambda *a: B()\n\n\n"
OTHER = "def d(f):\n    def made(*a):\n        return B()\n    return made\n\n\n"
MADE = "@d\ndef make() -> A: ...\n\n\ndef use():\n    make().run()\n"

MAY_GIVE_ANOTHER = {
    "a def": OTHER + MADE,
    "a method": OTHER + "class K:\n    @d\n    def make(self) -> A: ...\n\n\ndef use():\n    K().make().run()\n",
    "a method without a written type": OTHER
    + "class K:\n    @d\n    def make(self):\n        return A()\n\n\ndef use():\n    K().make().run()\n",
    "what entering gives": OTHER
    + "class K:\n    @d\n    def __enter__(self) -> A: ...\n\n\ndef use():\n    with K() as x:\n        x.run()\n",
    "entering without a written type": OTHER
    + "class K:\n    @d\n    def __enter__(self):\n        return A()\n\n\ndef use():\n    with K() as x:\n        x.run()\n",
    "over a manager": OTHER
    + "@d\n@contextlib.contextmanager\ndef make():\n    yield A()\n\n\ndef use():\n    with make() as x:\n        x.run()\n",
    "called": "def d(n):\n    def around(f):\n        def made(*a):\n            return B()\n        return made\n    return around\n\n\n"
    + MADE.replace("@d", "@d(1)"),
    "sometimes": "def d(f):\n    def made(*a):\n        return f(*a) if a else B()\n    return made\n\n\n" + MADE,
    "on one way": "def d(f):\n    def made(*a):\n        if a:\n            return B()\n        return f(*a)\n    return made\n\n\n" + MADE,
    "a list of it": "def d(f):\n    def made(*a):\n        return [f(*a)]\n    return made\n\n\n" + MADE,
    "through a name that is set again": "def d(f):\n    def made(*a):\n        x = f(*a)\n        x = B()\n        return x\n    return made\n\n\n"
    + MADE,
    "a class": "class d:\n    def __init__(self, f): ...\n    def __call__(self): return B()\n\n\n" + MADE,
    "an object that is called": "class d:\n    def __init__(self, n=1): ...\n    def __call__(self, f):\n        def made(*a):\n            return B()\n        return made\n\n\n"
    + MADE.replace("@d", "@d(n=2)"),
    "a manager without its brackets": "@contextlib.contextmanager\ndef d(f):\n    yield\n\n\n" + MADE,
    "an object that the file holds": SWAP + "d = Swap()\n\n\n" + MADE,
    "its method": SWAP + "held = Swap()\n\n\n" + MADE.replace("@d", "@held.swap"),
    "what a call gave": "def factory(n):\n    def d(f):\n        return lambda *a: B()\n    return d\n\n\nd = factory(1)\n\n\n" + MADE,
    "another name for it": OTHER.replace("def d", "def first") + "d = first\n\n\n" + MADE,
    "under a decorator that gives another": OTHER.replace("def d", "def other") + "@other\ndef d(f):\n    return f\n\n\n" + MADE,
    "in one half of an if": "if outside.new:\n    def d(f): return lambda *a: B()\nelse:\n    def d(f): return f\n\n\n" + MADE,
    "f is another": "def d(f):\n    f = B\n    def made(*a):\n        return f(*a)\n    return made\n\n\n" + MADE,
    "a def takes the name of f": "def d(f):\n    old = f\n    def f(*a):\n        return B()\n    return f\n\n\n" + MADE,
    "a class takes it": "def d(f):\n    class f(B): ...\n    return f\n\n\n" + MADE,
    "an import takes it": "def d(f):\n    from outside import g as f\n    return f\n\n\n" + MADE,
    "a def in the inner one takes it": "def d(f):\n    def made(*a):\n        def f(*b): return B()\n        return f(*a)\n    return made\n\n\n"
    + MADE,
    "set to f, then a def": "def d(f):\n    made = f\n    def made(*a): return B()\n    return made\n\n\n" + MADE,
    "one of two": OTHER.replace("def d", "def other") + "def d(f):\n    return f\n\n\n" + MADE.replace("@d", "@d\n@other"),
}
KEEP = {
    "gives it back": "def d(f):\n    ALL.append(f)\n    return f\n\n\n",
    "wraps it": "def d(f):\n    @functools.wraps(f)\n    def made(*a, **k):\n        return f(*a, **k)\n    return made\n\n\n",
    "wraps under another name": "def d(f):\n    @wraps(f)\n    def made(*a, **k):\n        with lock:\n            return f(*a, **k)\n    return cast(F, made)\n\n\n",
    "through a name": "def d(f):\n    def made(*a):\n        x = None\n        try:\n            x = f(*a)\n        finally:\n            print(x)\n        return x\n    return made\n\n\n",
    "none on one way": "def d(f):\n    def made(*a):\n        if not a:\n            return None\n        return f(*a)\n    return made\n\n\n",
    "a type variable": "def d(f: F) -> F:\n    return outside.wrap(f)\n\n\n",
    "an object that the file holds": "class Keep:\n    def __call__(self, f): return f\n\n\nd = Keep()\n\n\n",
    "what a call gave": "def factory(n):\n    def d(f):\n        return f\n    return d\n\n\nd = factory(1)\n\n\n",
    "a manager that the file holds": "@contextlib.contextmanager\ndef timer():\n    yield\n\n\nd = timer()\n\n\n",
    "under a decorator that keeps it": "def keep(f):\n    return f\n\n\n@keep\ndef d(f):\n    return f\n\n\n",
    "in both halves of an if": "if outside.new:\n    def d(f): return f\nelse:\n    def d(f): return lambda *a: f(*a)\n\n\n",
    "with overloads": "@typing.overload\ndef d(f: F) -> F: ...\n@typing.overload\ndef d(f: None) -> None: ...\ndef d(f):\n    return f\n\n\n",
    "a value from outside": "d = outside.Limit(3)\n\n\n",
    "a lambda": "def d(f):\n    return lambda *a: f(*a)\n\n\n",
    "update_wrapper": "def d(f):\n    def made(*a):\n        return f(*a)\n    return functools.update_wrapper(made, f)\n\n\n",
    "wraps as a call": "def d(f):\n    def made(*a):\n        return f(*a)\n    return wraps(f)(made)\n\n\n",
}
CALLED = {
    "a manager": "@contextlib.contextmanager\ndef d(n):\n    yield n\n\n\n",  # is a ``contextlib.ContextDecorator``
    "a class of managers": "class d(contextlib.ContextDecorator):\n    def __init__(self, n): ...\n    def __enter__(self): ...\n    def __exit__(self, *e): ...\n\n\n",
    "one below it": "class Up(contextlib.ContextDecorator): ...\n\n\nclass d(Up):\n    def __init__(self, n): ...\n\n\n",
    "an object that is called": "class d:\n    def __init__(self, n): ...\n    def __call__(self, f):\n        def made(*a):\n            return f(*a)\n        return made\n\n\n",
    "two deep": "def d(n):\n    def around(f):\n        @wraps(f)\n        def made(*a):\n            return f(*a)\n        return made\n    return around\n\n\n",
    "gives it back": "def d(n):\n    def around(f):\n        return f\n    return around\n\n\n",
    "with and without a call": "def d(f=None, *, n=1):\n    def around(g):\n        def made(*a):\n            return g(*a)\n        return made\n    return around if f is None else around(f)\n\n\n",
    "partial of itself": "def d(f=None, *, n=1):\n    if f is None:\n        return functools.partial(d, n=n)\n    def made(*a):\n        return f(*a)\n    return made\n\n\n",
}


def _runs(tmp_path: Path, code: str) -> dict[str, list[float]]:
    found = called_by(build_python_graph(tmp_path, {"m.py": LIB + code}, dead_code=False), "m.py:use:Function")
    return {target.split(":")[1]: sure for target, sure in found.items() if target.endswith(".run:Method")}


@pytest.mark.parametrize("code", MAY_GIVE_ANOTHER.values(), ids=MAY_GIVE_ANOTHER)
def test_what_may_give_another_leaves_nothing_certain(tmp_path: Path, code: str) -> None:
    assert _runs(tmp_path, code) == {"A.run": [MAY_RUN]}


@pytest.mark.parametrize("code", KEEP.values(), ids=KEEP)
def test_a_decorator_that_hands_on_what_it_gets_changes_nothing(tmp_path: Path, code: str) -> None:
    assert _runs(tmp_path, code + MADE) == {"A.run": [SURE]}


@pytest.mark.parametrize("code", CALLED.values(), ids=CALLED)
def test_one_that_is_called_first(tmp_path: Path, code: str) -> None:
    assert _runs(tmp_path, code + MADE.replace("@d", "@d(n=2)")) == {"A.run": [SURE]}


@pytest.mark.parametrize("name", ["with and without a call", "partial of itself"])
def test_one_that_can_be_used_without_a_call_too(tmp_path: Path, name: str) -> None:
    assert _runs(tmp_path, CALLED[name] + MADE) == {"A.run": [SURE]}
    assert _runs(tmp_path / "2", CALLED[name].replace("(*a)\n", "(*a) or B()\n") + MADE) == {"A.run": [MAY_RUN]}


@pytest.mark.parametrize(
    ("line", "sure"),
    [("@swapper", MAY_RUN), ("@held.swap", MAY_RUN), ("@reg.held.swap", MAY_RUN), ("@held.keep", SURE), ("@app.route('/')", SURE)],
)
@pytest.mark.parametrize(
    "how", ["import reg\nfrom reg import app, held, swapper", "import reg\nfrom reg import *"], ids=["by name", "all of it"]
)
def test_what_another_file_holds(tmp_path: Path, how: str, line: str, sure: float) -> None:
    reg = f"{SWAP}class More(Swap):\n    def keep(self, f): return f\n\n\nswapper = Swap()\nheld = More()\napp = outside.App()\n"
    files = {"reg.py": LIB + reg.replace("class B", "class Other"), "m.py": f"{how}\n{LIB}{MADE.replace('@d', line)}"}
    found = called_by(build_python_graph(tmp_path, files, dead_code=False), "m.py:use:Function")
    assert found["m.py:A.run:Method"] == [sure]


@pytest.mark.parametrize("line", ["@outside.d", "@outside.d(1)", "@functools.lru_cache", "@functools.lru_cache(maxsize=1)"])
def test_one_from_outside_is_taken_to_hand_it_on(tmp_path: Path, line: str) -> None:
    assert _runs(tmp_path, MADE.replace("@d", line)) == {"A.run": [SURE]}


@pytest.mark.parametrize(("over", "sure"), [("", SURE), ("@d\n", MAY_RUN)])
@pytest.mark.parametrize("line", ["@fixture", "@fixture(scope='module')", "@mine.fixture"])
def test_the_decorator_that_makes_a_fixture_changes_nothing_a_test_gets(tmp_path: Path, line: str, over: str, sure: float) -> None:
    """In pytest's own repository ``fixture`` is a def of the project: a test gets what the def gives, and calls nothing."""
    files = {
        "mine.py": "class Made:\n    def __init__(self, f): ...\n\n\ndef fixture(f=None, *, scope=''):\n    return Made(f) if f else Made\n",
        "test_m.py": f"import mine\nfrom mine import fixture\n{LIB}{OTHER}{line}\n{over}def made() -> A: ...\n\n\ndef test_use(made):\n    made.run()\n",
    }
    found = called_by(build_python_graph(tmp_path, files, dead_code=False), "test_m.py:test_use:Function")
    assert found["test_m.py:A.run:Method"] == [sure]


def test_generators_and_coroutines(tmp_path: Path) -> None:
    code = """def d(f):
    async def made(*a):
        return await f(*a)
    return made


def each(f):
    def made(*a):
        for x in f(*a):
            yield x
    return made


@d
async def make() -> A: ...


@each
def items() -> list[A]: ...


async def use():
    x = await make()
    x.run()


def loop():
    for x in items():
        x.run()
"""
    graph = build_python_graph(tmp_path, {"m.py": LIB + code}, dead_code=False)
    assert [called_by(graph, f"m.py:{name}:Function")["m.py:A.run:Method"] for name in ("use", "loop")] == [[SURE], [SURE]]


def test_an_update_follows_the_decorator(tmp_path: Path) -> None:
    keeps, other = KEEP["wraps it"], OTHER

    def start(repo: Repo) -> None:
        repo.write("deco.py", LIB + keeps)
        repo.write("lib.py", LIB + "from deco import d\n\n\n@d\ndef make() -> A: ...\n")
        repo.write("m.py", "from lib import make\n\n\ndef use():\n    make().run()\n")

    steps = run_replay(tmp_path, [("hands it on", start), ("gives another", lambda repo: repo.write("deco.py", LIB + other))])
    assert steps[1].incremental_path_taken
    assert not {k for k in steps[1].diff.missing_edges | steps[1].diff.stale_edges if k[2] == "CALLS"}
    assert [called_by(step.incremental, "m.py:use:Function")["lib.py:A.run:Method"] for step in steps] == [[SURE], [MAY_RUN]]
