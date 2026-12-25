"""``x = yield y``: x is what the caller sends in, the second type of a declared ``Generator[Y, S, R]``."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.tests.graph_fixture import build_python_graph, call_pairs

LIB = """import collections.abc
import typing as t


class Reply:
    def read(self): ...


class Page:
    def read(self): ...


"""

USES = {
    "generator": ("def use() -> t.Generator[Page, Reply, None]:\n    r = yield Page()\n    r.read()", {"Reply.read"}),
    "async generator": (
        'async def use() -> "collections.abc.AsyncGenerator[Page, Reply]":\n    r = yield Page()\n    r.read()',
        {"Reply.read"},
    ),
    "in brackets": ("def use() -> t.Generator[Page, Reply, None]:\n    r = (yield Page())\n    r.read()", {"Reply.read"}),
    "without a value": ("def use() -> t.Generator[None, Reply, None]:\n    r = yield\n    r.read()", {"Reply.read"}),
    "may be none": ("def use() -> t.Generator[Page, Reply | None, None]:\n    r = yield Page()\n    r.read()", {"Reply.read"}),
    "one of two": ("def use() -> t.Generator[Page, Reply | Page, None]:\n    r = yield Page()\n    r.read()", {"Reply.read", "Page.read"}),
    "called at once": ("def use() -> t.Generator[Page, Reply, None]:\n    (yield Page()).read()", {"Reply.read"}),
    "a method": (
        "class Flow:\n    def use(self) -> t.Generator[Page, Reply, None]:\n        r = yield Page()\n        r.read()",
        {"Reply.read"},
    ),
    "a class of the class around": (
        "class Flow:\n    class Page:\n        def read(self): ...\n\n"
        "    def use(self) -> t.Generator[int, Page, None]:\n        r = yield 1\n        r.read()",
        {"Flow.Page.read"},
    ),
    "a class of the class around, at once": (
        "class Flow:\n    class Page:\n        def read(self): ...\n\n    def use(self) -> t.Generator[int, Page, None]:\n        (yield 1).read()",
        {"Flow.Page.read"},
    ),
    "yield from": ("def use(inner) -> t.Generator[Page, Reply, None]:\n    r = yield from inner()\n    r.read()", set()),
    "nothing is sent": ("def use() -> t.Iterator[Page]:\n    r = yield Page()\n    r.read()", set()),
    "nothing is declared": ("def use():\n    r = yield Page()\n    r.read()", set()),
    "one type only": ("def use() -> t.Generator[Page]:\n    r = yield Page()\n    r.read()", set()),
}


@pytest.mark.parametrize(("code", "runs"), USES.values(), ids=USES)
def test_a_call_on_what_is_sent_in(tmp_path: Path, code: str, runs: set[str]) -> None:
    pairs = call_pairs(build_python_graph(tmp_path, {"m.py": f"{LIB}{code}\n"}, dead_code=False))
    assert {t.split(":")[1] for s, t in pairs if s.split(":")[1].endswith("use") and t.endswith(":Method")} == runs
