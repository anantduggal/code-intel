"""What ``asyncio`` gives back of an awaitable that it was handed: a task of it, or with ``gather`` a list of all results in order."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.tests.graph_fixture import build_python_graph, called_by

LIB = """import asyncio


class A:
    def run(self): ...


class B:
    def run(self): ...


class Client:
    async def a(self) -> A:
        return A()

    async def b(self):
        return B()


class Other:
    async def go(self) -> B:
        return B()


async def a() -> A:
    return A()


async def b():
    return B()


def plain() -> A:
    return A()


"""
A, B = "A.run", "B.run"
HEAD = "async def use(c: Client, n: list[Other]):\n    "

USES = {
    "a task": ("t = asyncio.create_task(a())\n    x = await t\n    x.run()", {A}),
    "a task at once": ("(await asyncio.create_task(b())).run()", {B}),
    "a task of a method": ("t = asyncio.create_task(c.b())\n    (await t).run()", {B}),
    "its result": ("t = asyncio.create_task(a())\n    await asyncio.wait([t])\n    t.result().run()", {A}),
    "its result without a written type": ("t = asyncio.create_task(b())\n    x = t.result()\n    x.run()", {B}),
    "a time limit": ("x = await asyncio.wait_for(c.a(), timeout=3)\n    x.run()", {A}),
    "a shield": ("x = await asyncio.shield(b())\n    x.run()", {B}),
    "a future": ("x = await asyncio.ensure_future(a())\n    x.run()", {A}),
    "a limit on a task": ("t = asyncio.create_task(a())\n    x = await asyncio.wait_for(t, 3)\n    x.run()", {A}),
    "several, the first": ("x, y = await asyncio.gather(a(), c.b())\n    x.run()", {A}),
    "several, the second": ("x, y = await asyncio.gather(a(), c.b())\n    y.run()", {B}),
    "several, kept first": ("both = await asyncio.gather(a(), b())\n    x, y = both\n    y.run()", {B}),
    "all of them": ("for x in await asyncio.gather(a(), a()):\n        x.run()", {A}),
    "any of them": ("for x in await asyncio.gather(a(), b()):\n        x.run()", {A, B}),
    "a list that is spread": ("for x in await asyncio.gather(*[a() for _ in n]):\n        x.run()", {A}),
    "a spread generator": ("rs = await asyncio.gather(*(c.b() for _ in n))\n    for x in rs:\n        x.run()", {B}),
    "a spread before another": ("*_, x = await asyncio.gather(*[a() for _ in n], b())\n    x.run()", set()),
    "a star before the target": ("*_, x = await asyncio.gather(a(), a(), b())\n    x.run()", set()),
    "a star behind the target": ("x, *_ = await asyncio.gather(a(), b(), b())\n    x.run()", {A}),
    "an element of a list": ("for x in await asyncio.gather(*[c.go() for c in n]):\n        x.run()", {B}),
    "an element that nobody knows": ("for x in await asyncio.gather(*[c.a() for c in outside()]):\n        x.run()", set()),
    "a name that is made by an element": ("for x in await asyncio.gather(*(a() for a in outside())):\n        x.run()", set()),
    "no awaitable": ("x = await asyncio.wait_for(plain(), 3)\n    x.run()", set()),
    "a task that nobody awaits": ("t = asyncio.create_task(a())\n    t.run()", set()),
    "an unknown function": ("x = await n.gather(a())\n    x.run()", set()),
}


def _runs(tmp_path: Path, files: dict[str, str]) -> dict[str, list[float]]:
    found = called_by(build_python_graph(tmp_path, files, dead_code=False), "m.py:use:Function")
    return {target.split(":")[1]: sure for target, sure in found.items() if target.endswith(".run:Method")}


@pytest.mark.parametrize(("code", "runs"), USES.values(), ids=USES)
def test_a_call_on_what_comes_back(tmp_path: Path, code: str, runs: set[str]) -> None:
    assert set(_runs(tmp_path, {"m.py": f"{LIB}{HEAD}{code}\n"})) == runs


def test_a_function_of_the_project_with_such_a_name_is_its_own(tmp_path: Path) -> None:
    own = "async def gather(x) -> B: ...\n\n\ndef create_task(x) -> B: ...\n\n\n"
    code = "x = await gather(a())\n    x.run()\n    create_task(a()).run()\n"
    assert set(_runs(tmp_path, {"m.py": f"{LIB}{own}{HEAD}{code}"})) == {B}


def test_a_parameter_with_the_name_of_the_module_is_not_the_module(tmp_path: Path) -> None:
    code = "class Own:\n    async def gather(self, *each) -> B: ...\n\n\nasync def use(asyncio: Own):\n    x = await asyncio.gather(a())\n    x.run()\n"
    assert set(_runs(tmp_path, {"m.py": f"{LIB}{code}"})) == {B}


def test_what_an_argument_is_handed_to_is_made_there_all_the_same(tmp_path: Path) -> None:
    """``await one(k)`` gives the very A that ``one`` makes, and no object of a class below it."""
    code = "class Below(A):\n    def run(self): ...\n\n\nasync def one(k=None):\n    return A()\n\n\nasync def use(k):\n    x = await one(k)\n    x.run()\n"
    assert _runs(tmp_path, {"m.py": f"{LIB}{code}"}) == {A: [0.8]}


def test_the_names_may_be_imported(tmp_path: Path) -> None:
    code = "x, y = await together(a(), b())\n    y.run()\n"
    assert set(_runs(tmp_path, {"m.py": f"from asyncio import gather as together\n{LIB}{HEAD}{code}"})) == {B}
