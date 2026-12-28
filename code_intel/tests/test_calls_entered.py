"""``with x as y``: y is what entering x gives (``__enter__``, ``__aenter__``, or what a ``@contextmanager`` yields)."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.tests.differential import Repo, run_replay
from code_intel.tests.graph_fixture import build_python_graph, call_pairs, called_by

LIB = """import contextlib
import typing
from contextlib import asynccontextmanager, contextmanager as managed
from typing import AsyncIterator, ContextManager as Entered, Iterator, TypeVar

import tools

T = TypeVar("T", bound="Session")


class Reply:
    def read(self):
        return 1


class Page:
    def read(self):
        return 2


@managed
def stream() -> Iterator[Reply]:
    yield Reply()


@contextlib.contextmanager
def unwritten():
    reply = Reply()
    try:
        yield reply
    finally:
        reply.read()


@managed
def generated() -> "typing.Generator[Reply, None, None]":
    yield Reply()


@managed
def nothing() -> Iterator[None]:
    yield


@asynccontextmanager
async def astream() -> AsyncIterator[Reply]:
    yield Reply()


@tools.contextmanager
def by_another_tool() -> Iterator[Reply]:
    yield Reply()


def declared() -> Entered[Reply]:
    return stream()


class Session:
    def __enter__(self: T) -> T:
        return self

    def __exit__(self, *exc): ...

    @managed
    def stream(self) -> Iterator[Reply]:
        yield Reply()

    def run(self): ...


class Special(Session):
    def only(self): ...


class Opens:
    def __enter__(self) -> Reply:
        return Reply()

    def __exit__(self, *exc): ...

    async def __aenter__(self) -> Page:
        return Page()

    async def __aexit__(self, *exc): ...

    def read(self): ...


class Unwritten:
    def __enter__(self):
        return self

    def __exit__(self, *exc): ...

    def read(self): ...


class Outside(tools.Base):
    def read(self): ...


class ByTheBase(Unwritten):
    def __enter__(self):
        return super().__enter__()

    async def __aenter__(self):
        return self

    def read(self): ...


class BelowByTheBase(ByTheBase):
    async def __aenter__(self):
        entered = await super().__aenter__()
        return entered

    def read(self): ...


class GivesAReply:
    def __enter__(self) -> Reply:
        return Reply()


class ByItsName(GivesAReply, Unwritten):
    def __enter__(self):
        return Unwritten.__enter__(self)

    def read(self): ...


class ByItsNameOutside(tools.Base[int]):
    def __enter__(self):
        return tools.Base.__enter__(self)

    def read(self): ...


class ByABaseOutside(tools.Base):
    def __enter__(self):
        return super().__enter__()

    async def __aenter__(self):
        return await super().__aenter__()

    def read(self): ...


class WrittenAsAny:
    def __enter__(self) -> typing.Any:
        return self

    async def __aenter__(self) -> object:
        return self

    def read(self): ...


class WrittenAsItself:
    def __enter__(self) -> "WrittenAsItself":
        return self

    def read(self): ...


class BelowWrittenAsItself(WrittenAsItself):
    def read(self): ...


class AnyOfAnother:
    def __enter__(self) -> typing.Any:
        return tools.make()

    def read(self): ...
"""

USES = """import typing

import lib


def of_a_function():
    with lib.stream() as r:
        r.read()


def without_a_written_type():
    with lib.unwritten() as r:
        r.read()


def of_a_generator():
    with lib.generated() as r:
        r.read()


def of_nothing():
    with lib.nothing() as r:
        r.read()


async def of_an_async_function():
    async with lib.astream() as r:
        r.read()


def of_another_tool():
    with lib.by_another_tool() as r:
        r.read()


def of_a_declared_one():
    with lib.declared() as r:
        r.read()


def of_a_parameter(manager: "typing.ContextManager[lib.Reply]"):
    with manager as r:
        r.read()


def of_a_method():
    with lib.Session() as s, s.stream() as r:
        s.run()
        r.read()


def of_a_class_below():
    with lib.Special() as s:
        s.only()


def what_entering_gives():
    with lib.Opens() as r:
        r.read()


async def what_entering_gives_async():
    async with lib.Opens() as p:
        p.read()


def itself():
    with lib.Unwritten() as u:
        u.read()


def of_a_name():
    session = lib.Opens()
    with session as r:
        r.read()


def of_a_class_with_an_outside_base():
    with lib.Outside() as o:
        o.read()


def by_the_base():
    with lib.ByTheBase() as x:
        x.read()


def below_by_the_base():
    with lib.BelowByTheBase() as x:
        x.read()


def by_its_name():
    with lib.ByItsName() as x:
        x.read()


def by_its_name_outside():
    with lib.ByItsNameOutside() as x:
        x.read()


def by_a_base_outside():
    with lib.ByABaseOutside() as x:
        x.read()


def written_as_any():
    with lib.WrittenAsAny() as x:
        x.read()


def below_written_as_itself():
    with lib.BelowWrittenAsItself() as x:
        x.read()


def any_of_another():
    with lib.AnyOfAnother() as x:
        x.read()


async def by_the_base_async():
    async with lib.BelowByTheBase() as x:
        x.read()


async def by_a_base_outside_async():
    async with lib.ByABaseOutside() as x:
        x.read()


async def written_as_object():
    async with lib.WrittenAsAny() as x:
        x.read()


def used_after_it():
    with lib.stream() as r:
        pass
    r.read()
"""


@pytest.fixture(scope="module")
def pairs(tmp_path_factory: pytest.TempPathFactory) -> set[tuple[str, str]]:
    pairs = call_pairs(build_python_graph(tmp_path_factory.mktemp("entered"), {"lib.py": LIB, "uses.py": USES}))
    return {(source.split(":")[1], target.split(":")[1]) for source, target in pairs}


@pytest.mark.parametrize(
    ("user", "method"),
    [
        ("of_a_function", "Reply.read"),
        ("without_a_written_type", "Reply.read"),
        ("of_a_generator", "Reply.read"),
        ("of_nothing", None),
        ("of_an_async_function", "Reply.read"),
        ("of_another_tool", None),
        ("of_a_declared_one", "Reply.read"),
        ("of_a_parameter", "Reply.read"),
        ("of_a_method", "Reply.read"),
        ("what_entering_gives", "Reply.read"),
        ("what_entering_gives_async", "Page.read"),
        ("itself", "Unwritten.read"),
        ("of_a_name", "Reply.read"),
        ("of_a_class_with_an_outside_base", "Outside.read"),
        ("by_the_base", "ByTheBase.read"),
        ("below_by_the_base", "BelowByTheBase.read"),
        ("by_its_name", "ByItsName.read"),
        ("by_its_name_outside", "ByItsNameOutside.read"),
        ("by_a_base_outside", "ByABaseOutside.read"),
        ("written_as_any", "WrittenAsAny.read"),
        ("below_written_as_itself", "BelowWrittenAsItself.read"),
        ("any_of_another", None),
        ("by_the_base_async", "BelowByTheBase.read"),
        ("by_a_base_outside_async", "ByABaseOutside.read"),
        ("written_as_object", "WrittenAsAny.read"),
        ("used_after_it", "Reply.read"),
    ],
)
def test_a_call_on_what_a_with_statement_gives(pairs: set[tuple[str, str]], user: str, method: str | None) -> None:
    assert {target for caller, target in pairs if caller == user and target.endswith(".read")} == ({method} if method else set())


def test_a_class_whose_enter_gives_its_own_type(pairs: set[tuple[str, str]]) -> None:
    """``def __enter__(self: T) -> T`` (PEP 484, "Annotating instance and class methods")."""
    assert {("of_a_method", "Session.run"), ("of_a_class_below", "Special.only")} <= pairs


def test_an_object_that_enters_as_itself_is_of_its_very_class(tmp_path: Path) -> None:
    """``with Cart() as c: c.read()`` never runs the ``read`` of a class below ``Cart``, whatever ``__enter__`` is written to give."""
    use = "import lib\n\n\ndef use():\n    with lib.WrittenAsItself() as x:\n        x.read()\n"
    graph = build_python_graph(tmp_path, {"lib.py": LIB, "uses.py": use})
    found = {t.split(":")[1]: sure[-1] for t, sure in called_by(graph, "uses.py:use:Function").items() if t.endswith(".read:Method")}
    assert found == {"WrittenAsItself.read": 0.8}


@pytest.mark.parametrize("again", ["    with x.part() as x:\n        pass\n", "    x = await x.next()\n"])
def test_a_name_that_is_set_from_itself_keeps_a_certain_class(tmp_path: Path, again: str) -> None:
    lib = "class Row:\n    def run(self): ...\n    def part(self): return Row()\n    async def next(self): return Row()\n    def __enter__(self): return self\n"
    graph = build_python_graph(tmp_path, {"m.py": f"{lib}\n\nasync def use():\n    x = Row()\n{again * 3}    x.run()\n"})
    assert called_by(graph, "m.py:use:Function")["m.py:Row.run:Method"] == [0.8]


def test_a_static_method_with_a_type_variable_gives_what_it_takes(tmp_path: Path) -> None:
    lib = "from typing import TypeVar\n\nT = TypeVar('T')\n\n\nclass Tools:\n    @staticmethod\n    def same(x: T) -> T: ...\n\n    def run(self): ...\n"
    pairs = call_pairs(build_python_graph(tmp_path, {"m.py": f"{lib}\n\ndef use(x):\n    Tools.same(x).run()\n"}))
    assert not {t for s, t in pairs if t.endswith("Tools.run:Method")}


def test_an_update_follows_what_entering_gives(tmp_path: Path) -> None:
    lib = "class A:\n    def run(self): ...\n\n\nclass B:\n    def run(self): ...\n\n\nclass Opens:\n    def __enter__(self) -> {}: ...\n"

    def start(repo: Repo) -> None:
        repo.write("lib.py", lib.format("A"))
        repo.write("use.py", "from lib import Opens\n\n\ndef use():\n    with Opens() as x:\n        x.run()\n")

    steps = run_replay(tmp_path, [("gives an A", start), ("gives a B", lambda repo: repo.write("lib.py", lib.format("B")))])
    assert steps[1].incremental_path_taken
    assert not {k for k in steps[1].diff.missing_edges | steps[1].diff.stale_edges if k[2] == "CALLS"}
    found = [
        {t.split(":")[1] for s, t in call_pairs(step.incremental) if s.split(":")[1] == "use" and t.endswith(":Method")} for step in steps
    ]
    assert found == [{"A.run", "Opens.__enter__"}, {"B.run", "Opens.__enter__"}]


def test_context_manager_protocol_methods_have_callers(tmp_path: Path) -> None:
    source = """\
class Manager:
    def __enter__(self): return self
    def __exit__(self, typ, value, trace): pass
    async def __aenter__(self): return self
    async def __aexit__(self, typ, value, trace): pass

def factory() -> Manager:
    return Manager()

with factory():
    pass

def use():
    manager = factory()
    with manager as same:
        pass

async def use_async():
    async with factory():
        pass
"""
    graph = build_python_graph(tmp_path, {"item.py": source})
    calls = {(source.split(":")[1], target.split(":")[1]) for source, target in call_pairs(graph)}
    assert {
        ("item.py", "Manager.__enter__"),
        ("item.py", "Manager.__exit__"),
        ("use", "Manager.__enter__"),
        ("use", "Manager.__exit__"),
        ("use_async", "Manager.__aenter__"),
        ("use_async", "Manager.__aexit__"),
    } <= calls
    assert ("use", "Manager.__aenter__") not in calls
    assert ("use_async", "Manager.__enter__") not in calls


@pytest.mark.parametrize(
    ("header", "statement"),
    [
        ("from lib import shared", "with shared: pass"),
        ("import lib", "with lib.shared: pass"),
        ("from lib import Manager", "with Manager() if flag else Manager(): pass"),
        ("from lib import Manager", "with Manager() or Manager(): pass"),
        ("from lib import Manager", "if isinstance(value, Manager):\n        with value: pass"),
    ],
    ids=["imported", "qualified", "conditional", "or", "guard"],
)
def test_context_manager_uses_the_same_receiver_as_a_written_call(
    tmp_path: Path,
    header: str,
    statement: str,
) -> None:
    files = {
        "lib.py": """\
class Manager:
    def __enter__(self): return self
    def __exit__(self, typ, value, trace): pass

shared = Manager()
""",
        "use.py": f"{header}\n\ndef use(flag, value):\n    {statement}\n",
    }
    calls = call_pairs(build_python_graph(tmp_path, files))
    assert ("use.py:use:Function", "lib.py:Manager.__enter__:Method") in calls
    assert ("use.py:use:Function", "lib.py:Manager.__exit__:Method") in calls


@pytest.mark.parametrize(
    ("statement", "enter", "exit_"),
    [
        ("with", "__enter__", "__exit__"),
        ("async with", "__aenter__", "__aexit__"),
    ],
)
def test_context_management_uses_a_parameter_after_it_is_reassigned(tmp_path: Path, statement: str, enter: str, exit_: str) -> None:
    prefix = "async " if statement == "async with" else ""
    source = f"""\
class Item:
    {prefix}def {enter}(self): return self
    {prefix}def {exit_}(self, typ, value, trace): pass

class Other:
    {prefix}def {enter}(self): return self
    {prefix}def {exit_}(self, typ, value, trace): pass

{prefix}def use(manager: Item):
    manager = Other()
    {statement} manager: pass
"""
    calls = call_pairs(build_python_graph(tmp_path, {"app.py": source}))
    assert {target for caller, target in calls if caller == "app.py:use:Function" and target.endswith(":Method")} == {
        f"app.py:Other.{enter}:Method",
        f"app.py:Other.{exit_}:Method",
    }
