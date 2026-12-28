"""A call of an object runs its class's ``__call__``; a call of a value that holds a class builds that class."""

from __future__ import annotations

from collections import Counter

import pytest

from code_intel.constants import MAY_RUN, EdgeType
from code_intel.tests.graph_fixture import build_python_graph
from pipeline import call_tracer
from pipeline._call_tracing import dispatch

LIB = """from typing import Callable, ClassVar


class Failed(Exception): ...


class Fail:
    Exception: ClassVar[type[Failed]] = Failed

    def __call__(self, message): ...


class Loud(Fail): ...


class Plain: ...


class Tools:
    fail: Loud
    kind: type[Plain]

    class Item: ...

    def go(self): ...

    @property
    def size(self): ...


def make() -> Fail: ...


def kind() -> type[Plain]: ...


def wrap(f): return f


def tools() -> Tools: ...


fail = Fail()
loud: Fail = Loud()
"""
HEAD = "import lib\nfrom lib import Callable, Fail, Loud, Plain, Tools, fail, kind, loud, make, tools, wrap\n\nmine = Loud()\n\n\n"
CALL, BUILT = "calls Fail.__call__", "calls Plain"
LINKED = {
    "imported": ("def use(): fail('x')", {CALL}),
    "of a module": ("def use(): lib.fail('x')", {CALL}),
    "of the file": ("def use(): mine('x')", {CALL}),
    "a parameter": ("def use(f: Fail): f('x')", {CALL}),
    "a local name": ("def use():\n    f = make()\n    f('x')", {CALL, "calls make"}),
    "inherited": ("def use(f: Loud): f('x')", {CALL}),
    "an attribute": ("def use(t: Tools): t.fail('x')", {CALL}),
    "its own attribute": ("class A:\n    def __init__(self): self.f = Fail()\n\n    def use(self): self.f('x')", {CALL}),
    "a class in a parameter": ("def use(k: type[Plain]): return k()", {BUILT}),
    "a class or none": ("def use(k: type[Plain] | None = None): return k()", {BUILT}),
    "a class of the project or one from outside, or an object": ("def use(k: type[int] | Plain | type[Tools]): return k()", set()),
    "a class or an object that cannot be called": ("def use(k: type[Tools] | Plain): return k()", {"calls Tools"}),
    "a class in an attribute": ("def use(t: Tools): return t.kind()", {BUILT}),
    "a class on an imported object": ("def use(): raise fail.Exception('x')", {"calls Failed"}),
    "a nested class": ("def use(t: Tools): return t.Item()", {"calls Tools.Item"}),
    "a method of a new object": ("def use():\n    go = Tools().go\n    go()", {"calls Tools", "calls Tools.go"}),
    "a method of what a call gives": ("def use():\n    go = tools().go\n    go()", {"calls tools", "calls Tools.go"}),
    "what a property gives": ("def use():\n    size = Tools().size\n    size()", {"calls Tools", "calls Tools.size"}),  # it is read
    "what a call gives": ("def use(): make()('x')", {CALL, "calls make"}),
    "a class that a call gives": ("def use(): return kind()()", {BUILT, "calls kind"}),
    "one of a list": ("def use(fs: list[Fail]): fs[0]('x')", {CALL}),
    "in parentheses": ("def use(): (fail)('x')", {CALL}),
    "what a wrapper gives": ("def use(): wrap(make)('x')", {"calls wrap"}),
    "a function in parentheses": ("def use(): return (make)()", {"calls make"}),
    "its own nested class": ("class A(Tools):\n    def use(self): return self.Item()", {"calls Tools.Item"}),
}
UNKNOWN = {
    "what a function without a type gives": "def use(g): g()('x')",
    "one of several functions": "def use(g: dict[str, Callable]): g['a']('x')",
    "a class without __call__": "def use(p: Plain): p()",
    "a class from outside or an object that cannot be called": "def use(k: type[int] | Plain): k()",
    "its own attribute of such a type": "class A:\n    k: type[int] | Plain\n\n    def use(self): self.k()",
    "a function's type": "def use(f: Callable[..., Fail]): f()",
    "a parameter that hides the object": "def use(fail): fail('x')",
    "a local name that hides it": "def use(x):\n    fail = x\n    fail('x')",
    "two objects": "def use(a: Fail, b: Plain, c):\n    f = a if c else b\n    f('x')",
}


def _called(root, body: str) -> set[str]:
    graph = build_python_graph(root / "repo", {"lib.py": LIB, "app.py": f"{HEAD}{body}\n"}, dead_code=False)
    return {
        f"calls {e.target_id.split(':')[1]}"
        for e in graph.iter_edges()
        if e.type.value == "CALLS" and e.source_id.rsplit(":", 2)[1].endswith("use") and e.confidence >= 0.7
    }


@pytest.mark.parametrize(("body", "expected"), LINKED.values(), ids=LINKED)
def test_a_called_value_is_linked(tmp_path, body, expected):
    assert _called(tmp_path, body) == expected


@pytest.mark.parametrize("body", UNKNOWN.values(), ids=UNKNOWN)
def test_a_value_that_is_no_known_object_links_nothing(tmp_path, body):
    assert _called(tmp_path, body) == set()


def test_an_object_is_found_through_its_package_and_any_number_of_re_exports(tmp_path):
    passed_on = {f"shop/m{n}.py": f"from shop.m{n + 1} import fail\n" for n in range(7)}
    app = "import shop.m7\nfrom shop.m0 import fail\n\n\ndef far(): fail('x')\n\n\ndef dotted(): shop.m7.fail('x')\n"
    files = {"lib.py": LIB, "shop/__init__.py": "", "shop/m7.py": "from lib import Fail\n\nfail = Fail()\n", **passed_on, "app.py": app}
    graph = build_python_graph(tmp_path / "repo", files, dead_code=False)
    called = {e.source_id.split(":")[1] for e in graph.iter_edges() if e.type.value == "CALLS" and "Fail.__call__" in e.target_id}
    assert called == {"far", "dotted"}


def test_a_declared_object_may_run_an_override(tmp_path):
    lib = LIB.replace("class Loud(Fail): ...", "class Loud(Fail):\n    def __call__(self, message): ...")
    graph = build_python_graph(tmp_path / "repo", {"lib.py": lib, "app.py": f"{HEAD}def use(f: Fail): f('x')\n"}, dead_code=False)
    found = {
        e.target_id.split(":")[1]: e.confidence
        for e in graph.iter_edges()
        if e.type.value == "CALLS" and e.source_id == "app.py:use:Function"
    }
    assert found["Fail.__call__"] == 0.8
    assert found["Loud.__call__"] < 0.7


@pytest.mark.parametrize(
    "body",
    [
        "def use(): Fail()('x')",
        "def use(): (Fail())('x')",
        "def use():\n    f = Fail()\n    f('x')",
        "def use(): fail('x')",
        "def use():\n    go = Fail().__call__\n    go('x')",
    ],
)
def test_an_object_that_is_made_here_runs_its_own(tmp_path, body):
    """No subclass's: it is of just that class."""
    lib = LIB.replace("class Loud(Fail): ...", "class Loud(Fail):\n    def __call__(self, message): ...")
    graph = build_python_graph(tmp_path / "repo", {"lib.py": lib, "app.py": f"{HEAD}{body}\n"}, dead_code=False)
    ran = {e.target_id.split(":")[1] for e in graph.iter_edges() if e.type.value == "CALLS" and e.source_id == "app.py:use:Function"}
    assert ran - {"Fail"} == {"Fail.__call__"}


MARKS = """from typing import TYPE_CHECKING


class Mark:
    def __call__(self, *args): ...

    def go(self): ...


if TYPE_CHECKING:

    class Skip(Mark):
        def __call__(self, reason: str) -> Mark: ...

        def go(self) -> None: ...

        def told(self) -> None: ...


    class Both(Mark):
        def go(self) -> None: ...
else:

    class Both(Mark):
        def go(self): ...


class Marks:
    if TYPE_CHECKING:
        skip: Skip

    both: Both

    def __getattr__(self, name): return Mark()


mark = Marks()
"""


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("def use(): mark.skip('x')", {"calls Mark.__call__"}),
        ("@mark.skip('why')\ndef use(): ...", {"calls Mark.__call__"}),
        ("def use(m: Marks): m.skip.go()", {"calls Mark.go"}),
        ("def use(m: Marks): m.skip.told()", {"calls Skip.told"}),  # nothing else says what runs
        ("def use(m: Marks): m.both.go()", {"calls Both.go"}),
        ("def use(m: Mark): m('x')", {"calls Mark.__call__"}),
    ],
)
@pytest.mark.parametrize("negated", [False, True], ids=["if", "if not"])
def test_a_method_that_only_a_type_checker_sees_is_not_what_runs(tmp_path, body, expected, negated):
    """No object is ever a ``Skip``: ``mark.skip`` is a ``Mark`` when Python runs."""
    marks = MARKS
    if negated:
        marks = marks.replace("if TYPE_CHECKING:\n\n    class Skip", "if not TYPE_CHECKING:\n    pass\nelse:\n\n    class Skip")
        marks = marks.replace(
            "\nelse:\n\n    class Both(Mark):\n        def go(self): ...\n",
            "\n\nif not TYPE_CHECKING:\n\n    class Both(Mark):\n        def go(self): ...\n",
        )
    app = f"from marks import Mark, Marks, mark\n\n\n{body}\n"
    graph = build_python_graph(tmp_path / "repo", {"marks.py": marks, "app.py": app}, dead_code=False)
    ran = {
        f"calls {e.target_id.split(':')[1]}"
        for e in graph.iter_edges()
        if e.type.value in ("CALLS", "REFERENCES") and e.source_id == "app.py:use:Function"
    }
    assert ran - {"calls mark"} == expected


GUARDED = """import typing
import typing as t
from typing import TYPE_CHECKING
{first}

class Base:
    def __call__(self): ...

    def go(self): ...


{guard}
    class Leaf(Base):
        def __call__(self): ...

        def go(self): ...


def use(x: "Leaf"):
    x.go()
    x()
"""


@pytest.mark.parametrize(
    ("first", "guard", "runs"),
    [
        ("", "if TYPE_CHECKING:", "Base"),
        ("", "if typing.TYPE_CHECKING:", "Base"),
        ("", "if (t.TYPE_CHECKING):", "Base"),
        ("ACTIVE = True", "if t.TYPE_CHECKING and ACTIVE:", "Base"),
        ("ACTIVE = True", "if ACTIVE and not (TYPE_CHECKING or False):", "Leaf"),
        ("ACTIVE = True", "if ACTIVE or typing.TYPE_CHECKING:", "Leaf"),
        ("", "if not typing.TYPE_CHECKING:\n    pass\nelse:", "Base"),
        ("ACTIVE = True", "if not TYPE_CHECKING:\n    pass\nelif ACTIVE:", "Base"),
        ("ACTIVE = True", "if TYPE_CHECKING:\n    pass\nelif ACTIVE:", "Leaf"),
        ("", "if TYPE_CHECKING:\n    pass\nelse:", "Leaf"),
        ("import flags", "if flags.TYPE_CHECKING:", "Leaf"),
        ("from flags import TYPE_CHECKING", "if TYPE_CHECKING:", "Leaf"),
        ("from flags import USE_TYPE_CHECKING", "if not USE_TYPE_CHECKING:\n    pass\nelse:", "Leaf"),
        ("typing = 1", "if typing.TYPE_CHECKING:", "Leaf"),
    ],
)
def test_what_a_condition_is_when_python_runs_decides_who_is_there(tmp_path, first, guard, runs):
    files = {"flags.py": "TYPE_CHECKING = USE_TYPE_CHECKING = True\n", "app.py": GUARDED.format(first=first, guard=guard)}
    graph = build_python_graph(tmp_path / "repo", files, dead_code=False)
    called = {e.target_id.split(":")[1] for e in graph.iter_edges() if e.type.value == "CALLS" and e.source_id == "app.py:use:Function"}
    assert called == {f"{runs}.__call__", f"{runs}.go"}


def test_a_flag_of_the_file_decides_nothing(tmp_path):
    """``ACTIVE = False`` in the module says nothing of ``ACTIVE = True`` in the class, where the condition reads it."""
    source = GUARDED.format(first="ACTIVE = False", guard="pass").replace(
        "    class Leaf(Base):\n", "class Leaf(Base):\n    ACTIVE = True\n    if ACTIVE:\n"
    )
    source = source.replace("pass\nclass Leaf", "class Leaf")
    graph = build_python_graph(tmp_path / "repo", {"app.py": source}, dead_code=False)
    called = {e.target_id.split(":")[1] for e in graph.iter_edges() if e.type.value == "CALLS" and e.source_id == "app.py:use:Function"}
    assert called == {"Leaf.__call__", "Leaf.go"}


def test_what_a_call_is_made_on_is_worked_out_once(tmp_path, monkeypatch):
    """``x.missing()`` has no target, and then the class of x was asked again, to see whether x holds an object that can be called so."""
    asked = Counter[str]()
    work = call_tracer._receiver_type
    monkeypatch.setattr(dispatch, "_receiver_type", lambda call, classes: (asked.update([call.call_name]), work(call, classes))[1])
    build_python_graph(tmp_path, {"lib.py": LIB, "app.py": HEAD + "def use(x: Tools):\n    x.missing(), x.go(), x.kind()\n"})
    assert (asked["missing"], asked["go"], asked["kind"]) == (1, 1, 1)


@pytest.mark.parametrize(
    ("body", "sure"),
    [
        ("def use(x: Tools): x.kind()", True),
        ("def use(c, y):\n    x = Tools() if c else y\n    x.kind()", False),
        ("def use(c):\n    x = tools() if c else Plain()\n    x.kind()", False),
        ("TOOLS = Tools()\n\n\ndef use(x=TOOLS): x.kind()", False),
    ],
    ids=["one type", "or a value that nobody can type", "of two classes", "only by its default"],
)
def test_the_doubt_goes_with_the_answer_that_is_kept(tmp_path, body, sure):
    """The second look takes what the first found out, and so whether that was certain."""
    graph = build_python_graph(tmp_path, {"lib.py": LIB, "app.py": HEAD + body + "\n"})
    (built,) = [
        e
        for e in graph.get_edges(edge_type=EdgeType.CALLS)
        if e.source_id == "app.py:use:Function" and e.target_id == "lib.py:Plain:Class" and e.confidence < 1
    ]
    assert (built.confidence > MAY_RUN) is sure
