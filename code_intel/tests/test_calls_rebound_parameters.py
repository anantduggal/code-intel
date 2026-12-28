"""A parameter that is assigned again has the type of the assignment that reaches the place of the call.

``def fetch(url: URL | str): url = URL(url); url.join("x")``: the written type holds until the assignment. Where only some
runs come through one, both are possible; so are all in a loop, and in a def or a lambda that runs later. A value that
nobody can type leaves the written type, as a type checker does.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import pytest

from code_intel.constants import MAY_RUN, EdgeType
from code_intel.tests.differential import Repo, run_replay
from code_intel.tests.graph_fixture import build_python_graph, called_by
from pipeline import call_tracer
from pipeline._call_tracing import bindings, callee_syntax, expressions, resolver_names, resolver_returns, scope_syntax, walk
from pipeline.call_tracer import _ClassResolver

LIB = """import typing

import outside


class Marker: ...


class A:
    def __init__(self, x=None): ...

    def run(self): ...

    def itself(self) -> "A": ...

    def b(self) -> "B": ...

    def parts(self) -> "list[B]": ...


class B:
    def __init__(self, x=None): ...

    def run(self): ...


class C:
    def run(self): ...


class Root:
    def up(self) -> "Root": ...


class Leaf(Root):
    def run(self): ...


def text(x) -> str: ...


def items(x):
    return {}


Written = typing.Union[None, float, "A"]


class Holder:
    held: A


"""
SURE = 0.8
A, B = "A.run", "B.run"

USES = {
    "after it": ("def use(x: B):\n    x = A(x)\n    x.run()", {A: SURE}),
    "before it": ("def use(x: B):\n    x.run()\n    x = A(x)", {B: SURE}),
    "before and after": ("def use(x: B):\n    x.run()\n    x = A(x)\n    x.run()", {A: SURE, B: SURE}),
    "a type that is no class": ("def use(x: Marker | float):\n    x = A(x)\n    x.run()", {A: SURE}),
    "an alias of a union": (
        "def use(h: Holder, x: Written | Marker = Marker()):\n    x = h.held if isinstance(x, Marker) else A(x)\n    x.run()",
        {A: SURE},
    ),
    "in one branch": ("def use(x: B, c):\n    if c:\n        x = A(x)\n    x.run()", {A: MAY_RUN, B: MAY_RUN}),
    "inside the branch": ("def use(x: B, c):\n    if c:\n        x = A(x)\n        x.run()", {A: SURE}),
    "in both branches": (
        "def use(x: Marker, c):\n    if c:\n        x = A(x)\n    else:\n        x = B(x)\n    x.run()",
        {A: MAY_RUN, B: MAY_RUN},
    ),
    "one class in both": ("def use(x: B, c):\n    if c:\n        x = A(1)\n    else:\n        x = A(2)\n    x.run()", {A: SURE}),
    "a branch that leaves": ("def use(x: B, c):\n    if c:\n        x = A(x)\n        return x\n    x.run()", {B: SURE}),
    "only where it is none": ("def use(x: A | None = None):\n    if x is None:\n        x = A()\n    x.run()", {A: SURE}),
    "only where it is another": ("def use(x: A | B):\n    if isinstance(x, B):\n        x = A(x)\n    x.run()", {A: SURE}),
    "in a loop, after the call": ("def use(x: B, n):\n    for _ in n:\n        x.run()\n        x = A(x)", {A: MAY_RUN, B: MAY_RUN}),
    "in a loop, before the call": ("def use(x: B, n):\n    for _ in n:\n        x = A(x)\n        x.run()", {A: SURE}),
    "after a loop": ("def use(x: B, n):\n    while n:\n        x = A(x)\n    x.run()", {A: MAY_RUN, B: MAY_RUN}),
    "in a def that runs later": ("def use(x: B):\n    def later():\n        x.run()\n    x = A(x)\n    return later", {}),
    "in a lambda": ("def use(x: B):\n    later = lambda: x.run()\n    x = A(x)\n    return later", {A: MAY_RUN, B: MAY_RUN}),
    "in a try": ("def use(x: B):\n    try:\n        x = A(x)\n    except ValueError:\n        x.run()", {A: MAY_RUN, B: MAY_RUN}),
    "after a try that leaves": (
        "def use(x: B):\n    try:\n        x = A(x)\n    except ValueError:\n        return\n    x.run()",
        {A: SURE},
    ),
    # ``__exit__`` may swallow an exception, as ``contextlib.suppress`` does
    "in a with": ("def use(x: B, lock):\n    with lock:\n        x = A(x)\n    x.run()", {A: MAY_RUN, B: MAY_RUN}),
    "in a with, inside": ("def use(x: B, lock):\n    with lock:\n        x = A(x)\n        x.run()", {A: SURE}),
    "in a with that leaves": (
        "def use(x: B, lock, c):\n    if c:\n        with lock:\n            x = A(x)\n            return x\n    x.run()",
        {B: SURE},
    ),
    "a guard inside a branch": (
        "def use(x: A | B, c):\n    if c:\n        if isinstance(x, B):\n            x = A(x)\n    x.run()",
        {A: MAY_RUN, B: MAY_RUN},
    ),
    "a guard inside a branch that leaves": (
        "def use(x: A | B, c):\n    if c:\n        if isinstance(x, B):\n            return\n    x.run()\n    x = A(x)",
        {A: MAY_RUN, B: MAY_RUN},
    ),
    "a guard on what is assigned": (
        "def use(x: A | B):\n    x = C()\n    if isinstance(x, B):\n        return\n    x.run()",
        {"C.run": SURE},
    ),
    "a dict": ("def use(x: B):\n    x = dict(x)\n    x.run()", {}),
    "a text that a function gives": ("def use(x: B):\n    x = text(x)\n    x.run()", {}),
    "a dict that a function gives": ("def use(x: B):\n    x = items(x)\n    x.run()", {}),
    "a list of the same": ("def use(x: list[A]):\n    x = list(x)\n    for y in x:\n        y.run()", {A: SURE}),
    "with a type of its own": ("def use(x: B):\n    x.run()\n    x: A = A(x)\n    x.run()", {A: SURE, B: SURE}),
    "two that change places": ("def use(x: A, y: B):\n    x, y = y, x\n    x.run()", {B: SURE}),
    "earlier in the line": ("def use(x: B):\n    return (x := A(x)) and x.run()", {A: SURE}),
    "perhaps earlier in the line": ("def use(x: B, c):\n    return c and (x := A(x)), x.run()", {A: MAY_RUN, B: MAY_RUN}),
    "in the condition": ("def use(x: B):\n    if (x := A(x)):\n        x.run()", {A: SURE}),
    "in the condition of a loop": ("def use(x: B):\n    while (x := A(x)):\n        x.run()", {A: SURE}),
    "earlier in a with": ("def use(x: B, m: typing.ContextManager[A]):\n    with m as x, x.run():\n        pass", {A: SURE}),
    "a default that is read behind it": ("def use(x: B):\n    x = A(x)\n\n    def inner(y=x.run()): ...", {A: SURE}),
    "from itself": ("def use(x: A | str):\n    x = A(x)\n    x = x.itself()\n    x.run()", {A: SURE}),
    "from itself to another": ("def use(x: A):\n    x = x.b()\n    x.run()", {B: SURE}),
    "of a value nobody knows": ("def use(x: A):\n    x = outside.make(x)\n    x.run()", {A: SURE}),
    "of a method of a base outside": ("def use(x: A):\n    x = x.copied()\n    x.run()", {A: SURE}),
    "or itself": ("def use(x: A | None):\n    x = x or A()\n    x.run()", {A: SURE}),
    "a text": ("def use(x: A):\n    x = 'none'\n    x.run()", {}),
    "in a chain": ("def use(x: Marker):\n    x = Holder()\n    x.held.run()", {A: SURE}),
    "one of several names": ("def use(x: B, y):\n    x, y = A(x), 1\n    x.run()", {A: SURE}),
    "a comprehension after it": ("def use(x: B, n):\n    x = A(x)\n    return [x.run() for _ in n]", {A: SURE}),
    "more is added": ("def use(x: A):\n    x += 1\n    x.run()", {A: SURE}),
    # what another name took before the assignment, and after it
    "another name before it": ("def use(x: B):\n    y = x\n    x = A()\n    y.run()", {B: SURE}),
    "another name after it": ("def use(x: B):\n    x = A()\n    y = x\n    y.run()", {A: SURE}),
    "a call before it": ("def use(x: A):\n    y = x.b()\n    x = B()\n    y.run()", {B: SURE}),
    "an attribute before it": ("def use(x: Holder):\n    y = x.held\n    x = B()\n    y.run()", {A: SURE}),
    "an element before it": ("def use(x: list[A]):\n    for y in x:\n        y.run()\n    x = [B()]", {A: SURE}),
    "an item before it": ("def use(x: tuple[A, int]):\n    y, z = x\n    x = B()\n    y.run()", {A: SURE}),
    "entered before it": ("def use(x: typing.ContextManager[A]):\n    with x as y:\n        y.run()\n    x = B()", {A: SURE}),
    "another name of another": ("def use(x: B):\n    y = x\n    x = A()\n    z = y\n    y = x\n    z.run()", {A: MAY_RUN, B: MAY_RUN}),
    "another parameter before it": ("def use(x: B, y: A):\n    y = x\n    x = A()\n    y.run()", {B: SURE}),
    "a value of a class above": ("def use(x: Leaf):\n    x = x.up()\n    x.run()", {"Leaf.run": SURE}),
    "a value of a class above, by another name": (
        "def use(x: Leaf, n):\n    for _ in n:\n        x.run()\n        y = x.up()\n        x = y",
        {"Leaf.run": SURE},
    ),
    "a loop over itself": ("def use(x: A):\n    for x in x.parts():\n        x.run()", {B: SURE}),
    "each from the other": (
        "def use(x: A, y: A, n):\n    for _ in n:\n        y = x.itself()\n        x = y.itself()\n    x.run()",
        {A: SURE},
    ),
    "from itself, eight times": ("def use(x: A):\n" + "    x = x.itself()\n" * 8 + "    x.run()", {A: SURE}),
    "from itself in one branch": ("def use(x: A, c):\n    if c:\n        x = x.b()\n    x.run()", {A: MAY_RUN, B: MAY_RUN}),
    # each may follow each of those before it: 2 ** 40 ways
    "from itself in forty branches": (
        "def use(x: A, y: A, c):\n" + "".join(f"    if c == {i}:\n        x = x.itself()\n" for i in range(40)) + "    x.run()",
        {A: SURE},
    ),
    "from itself in forty branches of a loop": (
        "def use(x: A, n):\n    for c in n:\n"
        + "".join(f"        if c == {i}:\n            x = x.itself()\n" for i in range(40))
        + "    x.run()",
        {A: SURE},
    ),
    "from each other in forty branches": (
        "def use(x: A, y: A, c):\n"
        + "".join(f"    if c == {i}:\n        x = y.itself()\n    if c == -{i}:\n        y = x.itself()\n" for i in range(40))
        + "    x.run()",
        {A: SURE},
    ),
    "a method that is taken before": ("def use(x: A):\n    go = x.run\n    x = B()\n    go()\n", {"A.run": SURE}),
    "a method that is taken after": ("def use(x: A):\n    x = B()\n    go = x.run\n    go()\n", {"B.run": SURE}),
    "a method that is taken on both sides": (
        "def use(x: A, k):\n    go = x.run\n    x = B()\n    if k:\n        go = x.run\n    go()\n",
        {"A.run": MAY_RUN, "B.run": MAY_RUN},
    ),
    "a method that is taken in a loop": (
        "def use(x: A):\n    for _ in items(x):\n        go = x.run\n        x = B()\n        go()\n",
        {"A.run": MAY_RUN, "B.run": MAY_RUN},
    ),
}


def _runs(graph, user: str = "use", kind: str = "Function") -> dict[str, float]:
    found = called_by(graph, f"m.py:{user}:{kind}")
    return {target.split(":")[1]: sure[-1] for target, sure in found.items() if target.endswith(".run:Method")}


EACH = "\n    for x in xs:\n        x.run()"
#: A list, a set, a dict or a tuple made for a parameter with a written type: what the code puts into it, and the type's piece for the rest.
MADE = {
    "of another class": ("def use(xs: list[A]):\n    xs = [B()]" + EACH, {B: SURE}),
    "of values nobody knows": ("def use(xs: list[A]):\n    xs = [outside.make()]" + EACH, {A: SURE}),
    "of both": ("def use(xs: list[A]):\n    xs = [outside.make(), B()]" + EACH, {A: MAY_RUN, B: MAY_RUN}),
    "by its place": ("def use(xs: typing.Sequence[A]):\n    xs = [outside.make()]\n    xs[0].run()", {A: SURE}),
    "of itself": ("def use(xs: list[A] | A):\n    if isinstance(xs, A):\n        xs = [xs]" + EACH, {A: MAY_RUN}),
    "of itself and more": ("def use(xs: list[A]):\n    xs = [*xs, B()]" + EACH, {A: MAY_RUN, B: MAY_RUN}),
    "of itself, twice": ("def use(xs: list[A]):\n    xs = [B()]\n    xs = [*xs, C()]" + EACH, {B: MAY_RUN, "C.run": MAY_RUN}),
    "of what it held then": ("def use(xs: list[A]):\n    xs = [B()]\n    xs = [x for x in xs]" + EACH, {B: SURE}),
    "empty": ("def use(xs: list[A]):\n    xs = []\n    outside.fill(xs)" + EACH, {A: SURE}),
    "empty, and something put in": ("def use(xs: list[A]):\n    xs = []\n    xs.append(B())" + EACH, {B: SURE}),
    "empty, and a value put in": ("def use(xs: list[A]):\n    xs = []\n    xs.append(outside.make())" + EACH, {A: SURE}),
    "a list in a list": (
        "def use(rows: list[list[A]]):\n    rows = [[outside.make()]]\n    for xs in rows:\n        for x in xs:\n            x.run()",
        {A: SURE},
    ),
    "a dict": ("def use(d: dict[str, A]):\n    d = {'a': outside.make()}\n    d['a'].run()", {A: SURE}),
    "a dict and more": (
        "def use(d: dict[str, A]):\n    d = {**d, 'b': B()}\n    for x in d.values():\n        x.run()",
        {A: MAY_RUN, B: MAY_RUN},
    ),
    "the keys of a dict": ("def use(xs: typing.Mapping[A, int]):\n    xs = {outside.make(): 1}" + EACH, {A: SURE}),
    "a tuple": ("def use(t: tuple[A, B]):\n    t = (outside.make(), outside.make())\n    a, b = t\n    b.run()", {B: SURE}),
    "a tuple for a sequence": ("def use(xs: typing.Iterable[A]):\n    xs = (outside.make(), outside.make())" + EACH, {A: SURE}),
    "no list any more": ("def use(x: A | tuple):\n    x = (outside.make()(), 1)\n    x.run()", {}),
}


@pytest.mark.parametrize(("code", "runs"), [*USES.values(), *MADE.values()], ids=[*USES, *(f"made {name}" for name in MADE)])
def test_a_parameter_that_is_assigned_again(tmp_path: Path, code: str, runs: dict[str, float]) -> None:
    graph = build_python_graph(tmp_path, {"m.py": f"{LIB}{code}\n"}, dead_code=False)
    assert _runs(graph) == runs
    if "def later" in code:
        assert _runs(graph, "use.later") == {A: MAY_RUN, B: MAY_RUN}


KEPT = """class Keeps:
    def __init__(self, x: B, y: Marker | float, z: B, w: A | B):
        self.before = x
        x = A(x)
        self.after = x
        self.of_none = A(y)
        y = B(y)
        self.y = y
        if z:
            z = A(z)
        self.z = z
        if isinstance(w, B):
            w = A(w)
        self.w = w


def gives(x: B):
    if not x:
        return A()
    x = A(x)
    return x


def use(k: Keeps):
    k.{}.run()


def used():
    gives(1).run()
"""


@pytest.mark.parametrize(
    ("name", "runs"),
    [
        ("before", {B: SURE}),
        ("after", {A: SURE}),
        ("of_none", {A: SURE}),
        ("y", {B: SURE}),
        ("z", {A: MAY_RUN, B: MAY_RUN}),
        ("w", {A: SURE}),
    ],
)
def test_an_attribute_and_a_result_take_the_value_of_that_place(tmp_path: Path, name: str, runs: dict[str, float]) -> None:
    graph = build_python_graph(tmp_path, {"m.py": LIB + KEPT.replace("{}", name)}, dead_code=False)
    assert _runs(graph) == runs
    assert _runs(graph, "used") == {A: SURE}


FAMILY = """from contextlib import contextmanager


class Answer:
    def run(self): ...


class Json(Answer):
    def run(self): ...


class Other:
    def run(self): ...


def answer() -> Answer: ...


@contextmanager
def opened():
    yield Other()


"""
ANSWER, JSON, OTHER = "Answer.run", "Json.run", "Other.run"
OF_A_FAMILY = {
    "the class above is made": (
        "def use(x: Answer | Json | None = None):\n    if x is None:\n        x = Answer()\n        x.run()",
        {ANSWER: SURE},
    ),
    "made for a type that names the class below alone": ("def use(x: Json):\n    x = Answer()\n    x.run()", {ANSWER: SURE}),
    "a result of the class above": ("def use(x: Answer | Json):\n    x = answer()\n    x.run()", {ANSWER: SURE, JSON: MAY_RUN}),
    "a result, where the type names the class below alone": ("def use(x: Json):\n    x = answer()\n    x.run()", {JSON: SURE}),
}
GUARD = "    if not isinstance(x, Json):\n        return\n"
AFTER_A_GUARD = {
    "set in a branch": (f"def use(x: Other | Json, c):\n{GUARD}    if c:\n        x = Other()\n        x.run()", {OTHER: SURE}),
    "after that branch": (
        f"def use(x: Other | Json, c):\n{GUARD}    if c:\n        x = Other()\n    x.run()",
        {OTHER: MAY_RUN, JSON: MAY_RUN},
    ),
    "set by with": (f"def use(x: Other | Json):\n{GUARD}    with opened() as x:\n        x.run()", {OTHER: SURE}),
    "set by a loop": (f"def use(x: Other | Json, n: list[Other]):\n{GUARD}    for x in n:\n        x.run()", {OTHER: SURE}),
    "set by a condition": (f"def use(x: Other | Json, c):\n{GUARD}    if x := Other():\n        x.run()", {OTHER: SURE}),
    "set further down in a loop": (
        f"def use(x: Other | Json, n):\n{GUARD}    for _ in n:\n        x.run()\n        x = Other()",
        {OTHER: MAY_RUN, JSON: MAY_RUN},
    ),
    "after an assert": (
        "def use(x: Other | Json, c):\n    assert isinstance(x, Json)\n    if c:\n        x = Other()\n        x.run()",
        {OTHER: SURE},
    ),
    "set in a branch that leaves": (
        f"def use(x: Other | Json, c):\n{GUARD}    if c:\n        x = Other()\n        return\n    x.run()",
        {JSON: SURE},
    ),
    "not set": (f"def use(x: Other | Json, c):\n{GUARD}    if c:\n        x.run()", {JSON: SURE}),
    "set in the other branch": (
        f"def use(x: Other | Json, c):\n{GUARD}    if c:\n        x = Other()\n    else:\n        x.run()",
        {JSON: SURE},
    ),
}


@pytest.mark.parametrize(("code", "runs"), [*OF_A_FAMILY.values(), *AFTER_A_GUARD.values()], ids=[*OF_A_FAMILY, *AFTER_A_GUARD])
def test_a_class_and_the_one_below_it(tmp_path: Path, code: str, runs: dict[str, float]) -> None:
    assert _runs(build_python_graph(tmp_path, {"m.py": FAMILY + code + "\n"}, dead_code=False)) == runs


HELD = "class Holds:\n    part: Other | Json\n\n    def use(self, c):\n        if not isinstance(self.part, Json):\n            return\n"


@pytest.mark.parametrize(
    ("between", "runs"),
    [
        ("            self.done = True\n", {JSON: SURE}),  # sets an attribute of self, not self
        ("            self.done, c.part = True, 1\n", {JSON: SURE}),
        ("            c[self.part] = 1\n", {JSON: SURE}),
        ("            c, self.part = 1, Other()\n", {OTHER: MAY_RUN, JSON: MAY_RUN}),
        ("            self = c\n", {OTHER: MAY_RUN, JSON: MAY_RUN}),
    ],
)
def test_a_guard_holds_for_an_attribute_until_it_or_its_object_is_set(tmp_path: Path, between: str, runs: dict[str, float]) -> None:
    code = f"{HELD}        if c:\n{between}            self.part.run()\n"
    assert _runs(build_python_graph(tmp_path, {"m.py": FAMILY + code}, dead_code=False), "Holds.use", "Method") == runs


STATES = """class Idle:
    def next(self) -> "Busy": ...

    def same(self) -> "Idle": ...

    def run(self): ...


class Busy:
    def next(self) -> "Done": ...

    def same(self) -> "Busy": ...

    def run(self): ...


class Done:
    def next(self) -> "Idle": ...

    def same(self) -> "Done": ...

    def run(self): ...


def use(c, s: Idle | Busy | Done, t: str | Idle, u: Idle | Busy | Done):
"""
IDLE, BUSY, DONE = "Idle.run", "Busy.run", "Done.run"
EACH = dict.fromkeys((IDLE, BUSY, DONE), MAY_RUN)
TWO_ON = dict.fromkeys((BUSY, DONE), MAY_RUN)
STEPS = {
    "step by step in a loop": ("s = Idle()\nwhile c:\n    s = s.next()\n    s.run()", EACH),
    "read before the step": ("s = Idle()\nwhile c:\n    s.run()\n    s = s.next()", EACH),
    "as it came, in a loop": ("while c:\n    s = s.next()\n    s.run()", EACH),
    "one that may be left out, then another": ("s = Idle()\nif c:\n    s = s.next()\ns = s.next()\ns.run()", EACH),
    "two that may be left out": ("s = Idle()\nif c:\n    s = s.next()\nif c:\n    s = s.next()\ns.run()", EACH),
    "one after the other": ("s = Idle()\ns = s.next()\ns = s.next()\ns.run()", {DONE: SURE}),
    "one that stays, in a loop": ("s = Idle()\nfor _ in c:\n    s = s.same()\ns.run()", {IDLE: SURE}),
    "of a text or an object": ("t = Idle()\nif c:\n    t = t.same()\nif c:\n    t = t.same()\nt.run()", {IDLE: SURE}),
    # both values reach the last step past the test, and one of them through it, too: what is ruled out on one way is not on the other
    "a test on one of two ways": (
        "s = Idle()\nif c:\n    s = Busy()\nif isinstance(s, Idle):\n    s = s.same()\ns = s.next()\ns.run()",
        TWO_ON,
    ),
    "a test for the other": ("s = Idle()\nif c:\n    s = Busy()\nif isinstance(s, Busy):\n    s = s.same()\ns = s.next()\ns.run()", TWO_ON),
    "a step that nobody can type": ("s = Idle()\nfor _ in c:\n    s = s.gone()\ns.run()", EACH),
}


@pytest.mark.parametrize(("code", "runs"), STEPS.values(), ids=STEPS)
def test_a_name_that_is_set_from_itself_step_by_step(tmp_path: Path, code: str, runs: dict[str, float]) -> None:
    body = "".join(f"    {line}\n" for line in code.splitlines())
    assert _runs(build_python_graph(tmp_path, {"m.py": STATES + body}, dead_code=False)) == runs


def test_two_parameters_that_change_places_in_a_loop_come_to_an_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each has its value from the other, in the round before."""
    asked, inner = 0, _ClassResolver.from_hint

    def counted(*args, **more):
        nonlocal asked
        asked += 1
        assert asked < 10_000, "the questions go round"
        return inner(*args, **more)

    monkeypatch.setattr(_ClassResolver, "from_hint", counted)
    swap = "    for _ in n:\n        x = x.itself()\n        y = y.itself()\n        x, y = y, x\n"
    graph = build_python_graph(tmp_path, {"m.py": f"{LIB}def use(x: A, y: A, n):\n{swap * 3}    x.run()\n"}, dead_code=False)
    assert _runs(graph).keys() == {A}


def test_an_update_follows_a_new_assignment(tmp_path: Path) -> None:
    use = "from lib import A, B\n\n\ndef use(x: B):\n{}    x.run()\n"
    lib = "class A:\n    def __init__(self, x): ...\n\n    def run(self): ...\n\n\nclass B:\n    def run(self): ...\n"

    def start(repo: Repo) -> None:
        repo.write("lib.py", lib)
        repo.write("m.py", use.format(""))

    steps = run_replay(tmp_path, [("as written", start), ("assigned", lambda repo: repo.write("m.py", use.format("    x = A(x)\n")))])
    assert steps[1].incremental_path_taken
    assert not {k for k in steps[1].diff.missing_edges | steps[1].diff.stale_edges if k[2] == "CALLS"}
    assert [_runs(step.incremental) for step in steps] == [{B: SURE}, {A: SURE}]


LONG = {
    "asks for no class": lambda n: "y",
    "asks for the same class": lambda n: "isinstance(x, B)",
    "asks for another class each time": lambda n: f"isinstance(x, K{n})",
}


@pytest.mark.parametrize("asks", LONG)
def test_a_long_function_that_assigns_it_again_and_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, asks: str) -> None:
    """Every place in it has all the assignments before it. What it has to work out for each must not grow with their number, too: a condition
    is asked once, and of a value that comes by many ways the classes are told that all of them rule out."""
    work: Counter[str] = Counter()
    asked, joined = call_tracer._isinstance_classes, call_tracer._one_of

    def counted(condition: Any, name: bytes) -> list[str]:
        work["conditions"] += 1
        return asked(condition, name)

    def seen(hints: Iterable[tuple[str, str] | None]) -> tuple[str, str] | None:
        found = list(hints)
        work["values"] += sum(1 + hint[1].count(",") for hint in found if hint is not None)
        return joined(found)

    monkeypatch.setattr(bindings, "_isinstance_classes", counted)
    monkeypatch.setattr(callee_syntax, "_isinstance_classes", counted)
    monkeypatch.setattr(scope_syntax, "_isinstance_classes", counted)
    monkeypatch.setattr(bindings, "_one_of", seen)
    monkeypatch.setattr(callee_syntax, "_one_of", seen)
    monkeypatch.setattr(expressions, "_one_of", seen)
    monkeypatch.setattr(resolver_names, "_one_of", seen)
    monkeypatch.setattr(resolver_returns, "_one_of", seen)
    monkeypatch.setattr(scope_syntax, "_one_of", seen)
    monkeypatch.setattr(walk, "_one_of", seen)
    done = []
    for times in (15, 30):
        work.clear()
        classes = "".join(f"class {name}:\n    def go(self): ...\n\n\n" for name in ("A", "B", "C", *(f"K{n}" for n in range(times))))
        body = "".join(f"    if {LONG[asks](n)}:\n        x = C()\n    x.go()\n" for n in range(times))
        graph = build_python_graph(tmp_path / str(times), {"many.py": f"{classes}def f(x: A, y):\n{body}"}, dead_code=False)
        done.append(dict(work))
        reached = {e.target_id for e in graph.get_edges(edge_type=EdgeType.CALLS) if e.source_id == "many.py:f:Function"}
        assert {"many.py:A.go:Method", "many.py:C.go:Method"} <= reached
    assert done[1]["conditions"] <= 2.2 * done[0]["conditions"]
    assert done[1]["values"] <= 4.4 * done[0]["values"]  # so many places, each with so many classes: not once more for each way
