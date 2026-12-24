"""``await x``: what it gives is what the async def returns, so a call on it links."""

from __future__ import annotations

import pytest

from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import Repo, run_replay
from code_intel.tests.graph_fixture import build_python_graph, call_pairs

LIB = """import asyncio
import collections.abc as cabc
import typing
from collections.abc import Awaitable as Later

import jobs
from jobs import Task as Future


class Reply:
    def json(self):
        return 1

    async def follow(self) -> "Reply":
        return self


class Client:
    async def __aenter__(self) -> "Client":
        return self

    async def __aexit__(self, *exc): ...

    async def get(self) -> Reply:
        return Reply()

    async def maybe(self) -> typing.Optional[Reply]:
        return None

    async def pages(self) -> list[Reply]:
        return []

    async def pair(self) -> tuple[int, Reply]:
        return 1, Reply()

    async def built(self):
        return Reply()

    async def passed_on(self):
        return await self.get()

    async def me(self) -> typing.Self:
        return self

    def later(self) -> typing.Awaitable[Reply]:
        return self.get()

    def coroutine(self) -> "typing.Coroutine[typing.Any, typing.Any, Reply]":
        return self.get()

    def task(self) -> asyncio.Task[Reply]:
        return asyncio.create_task(self.get())

    def by_another_name(self) -> Later[Reply]:
        return self.get()

    def of_a_module(self) -> cabc.Awaitable[Reply]:
        return self.get()

    def no_task(self) -> jobs.Task[Reply]:
        return jobs.Task()

    def own_future(self) -> Future[Reply]:
        return Future()

    def plain(self) -> Reply:
        return Reply()


class Sub(Client): ...


async def fetch() -> Reply:
    return Reply()
"""
JOBS = "class Done: ...\n\n\nclass Task:\n    def __class_getitem__(cls, item): ...\n\n    def __await__(self) -> Done: ...\n"
HEAD = "import lib\nfrom lib import Client, Reply, Sub, fetch\n\n\nasync def use(c: Client, s: Sub):\n    "
LINKED = {
    "assigned": "r = await c.get()\n    r.json()",
    "in place": "(await c.get()).json()",
    "a function": "r = await fetch()\n    r.json()",
    "a function of a module": "r = await lib.fetch()\n    r.json()",
    "in both branches": "if s:\n        r = await c.get()\n    else:\n        r = await c.passed_on()\n    r.json()",
    "one after another": "r = await (await c.get()).follow()\n    r.json()",
    "Optional": "r = await c.maybe()\n    r.json()",
    "an element": "for r in await c.pages():\n        r.json()",
    "an item": "(await c.pages())[0].json()",
    "unpacked": "n, r = await c.pair()\n    r.json()",
    "no annotation": "r = await c.built()\n    r.json()",
    "Self": "d = await s.me()\n    r = await d.get()\n    r.json()",
    "the coroutine first": "pending = c.get()\n    r = await pending\n    r.json()",
    "declared Awaitable": "r = await c.later()\n    r.json()",
    "declared Awaitable by another name": "(await c.by_another_name()).json()",
    "declared Awaitable of a module": "(await c.of_a_module()).json()",
    "declared Coroutine": "r = await c.coroutine()\n    r.json()",
    "declared Task": "r = await c.task()\n    r.json()",
}
REPLY = "lib.py:Reply.json:Method"


def _called(graph: KnowledgeGraph) -> set[str]:
    return {target for source, target in call_pairs(graph) if source == "app.py:use:Function"}


@pytest.mark.parametrize("body", LINKED.values(), ids=LINKED)
def test_a_call_on_an_awaited_value_is_linked(tmp_path, body):
    graph = build_python_graph(tmp_path / "repo", {"lib.py": LIB, "jobs.py": JOBS, "app.py": f"{HEAD}{body}\n"}, dead_code=False)
    assert REPLY in _called(graph)


UNKNOWN = {
    "what it awaits is no awaitable": "r = await c.plain()\n    r.json()",
    "a project's own Task": "(await c.no_task()).json()",
    "a project's own Task called Future": "(await c.own_future()).json()",
    "two classes": "if s:\n        r = await c.get()\n    else:\n        r = await c.me()\n    r.json()",
    "a call nobody declares": "r = await other(c.get())\n    r.json()",
}


@pytest.mark.parametrize("body", UNKNOWN.values(), ids=UNKNOWN)
def test_an_awaited_value_of_no_known_class_has_no_certain_link(tmp_path, body):
    graph = build_python_graph(tmp_path / "repo", {"lib.py": LIB, "jobs.py": JOBS, "app.py": f"{HEAD}{body}\n"}, dead_code=False)
    assert not [e for e in graph.iter_edges() if e.type.value == "CALLS" and e.target_id == REPLY and e.confidence >= 0.7]


def test_an_attribute_holds_what_was_awaited(tmp_path):
    app = (
        "from lib import fetch\n\n\nclass Page:\n    async def load(self):\n        self.reply = await fetch()\n\n"
        "    def show(self):\n        return self.reply.json()\n"
    )
    graph = build_python_graph(tmp_path / "repo", {"lib.py": LIB, "jobs.py": JOBS, "app.py": app}, dead_code=False)
    assert ("app.py:Page.show:Method", REPLY) in call_pairs(graph)


def test_an_update_gives_the_links_a_full_build_does(tmp_path):
    app = "from lib import fetch\n\n\nasync def use():\n    r = await fetch()\n    r.json()\n"
    lib = "class Reply:\n    def json(self): ...\n\n\nclass Other:\n    def json(self): ...\n\n\n"

    def write(source: str):
        def step(repo: Repo) -> None:
            repo.write("app.py", app)
            repo.write("lib.py", lib + source)

        return step

    steps = run_replay(
        tmp_path,
        [
            ("a plain def", write("def fetch() -> Reply: ...\n")),
            ("it turns async", write("async def fetch() -> Reply: ...\n")),
            ("it returns another class", write("async def fetch() -> Other: ...\n")),
            ("it is plain again", write("def fetch() -> Other: ...\n")),
        ],
    )
    fetch = {"lib.py:fetch:Function"}
    assert [_called(s.full) - fetch for s in steps] == [set(), {REPLY}, {"lib.py:Other.json:Method"}, set()]
    for step in steps[1:]:
        assert step.incremental_path_taken, step.name
        assert not {k for k in step.diff.missing_edges | step.diff.stale_edges if k[2] == "CALLS"}, step.name
