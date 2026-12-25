"""A def under a decorator is what the decorator gives back, by the types it is written with, as click, typer and an own ``@job`` write them:
``Callable[..., C]``, a class handed over as ``type[C]``, and through decorators that give back what they get."""

from __future__ import annotations

from code_intel.tests.graph_fixture import build_graph

LIB = """import typing as t
from functools import cached_property, wraps


class Command:
    def make_context(self): ...


class Group(Command):
    def add(self): ...


F = t.Callable[..., t.Any]
FC = t.TypeVar("FC", bound="F | Command")
P = t.ParamSpec("P")
R = t.TypeVar("R")
CmdType = t.TypeVar("CmdType", bound=Command)


@t.overload
def command(name: F) -> Command: ...
@t.overload
def command(name: str | None, cls: type[CmdType], **attrs: t.Any) -> t.Callable[[F], CmdType]: ...
@t.overload
def command(name: str | None = ..., cls: None = None, **attrs: t.Any) -> t.Callable[[F], Command]: ...
def command(name: str | F | None = None, cls: type[CmdType] | None = None, **attrs: t.Any) -> Command | t.Callable[[F], Command | CmdType]: ...


def group(cls: type[CmdType] = Group) -> t.Callable[[F], CmdType]: ...
def parts(*names: object, cls: type[CmdType] = Group) -> t.Callable[[F], CmdType]: ...
def pick() -> type[Command]: ...
def option(*names: str) -> t.Callable[[FC], FC]: ...
def marked(f: FC) -> FC: ...
def same(f: F) -> F: ...
def newer[T](f: T) -> T: ...
def passes(f: t.Callable[P, R]) -> t.Callable[P, R]: ...
def bare(f: F) -> Command: ...
def untyped(f): ...


class Type(t.Generic[R]): ...


def own_type(cls: Type[CmdType]) -> t.Callable[[F], CmdType]: ...


class Typer:
    def command(self, name: str | None = None) -> t.Callable[[FC], FC]: ...


class Celery:
    def task(self, *args, **opts): ...


typer, celery = Typer(), Celery()
"""
#: The decorators of ``def cli`` -> what ``cli.make_context()``, ``cli.add()`` and ``cli()`` below it reach.
MADE = {
    "@command()": {"Command.make_context"},
    "@command('x', help='y')": {"Command.make_context"},
    "@command": {"Command.make_context"},
    "@command(cls=Group)": {"Command.make_context", "Group.add"},
    "@command('x', Group)": {"Command.make_context", "Group.add"},
    "@command(cls=Own)": {"Command.make_context", "Own.add"},
    "@group()": {"Command.make_context", "Group.add"},
    "@group(cls=(Own))": {"Command.make_context", "Own.add"},
    "@parts(Own)": {"Command.make_context", "Group.add"},  # behind ``*names`` nothing is given by its place
    "@parts(cls=Own)": {"Command.make_context", "Own.add"},
    "@bare": {"Command.make_context"},
    "@command()\n    @option('--a')": {"Command.make_context"},
    "@option('--a')\n    @command()": {"Command.make_context"},
    "@marked\n    @option('--a')\n    @command(cls=Group)": {"Command.make_context", "Group.add"},
    "@command()\n    @passes": {"Command.make_context"},
    "@newer\n    @command()": {"Command.make_context"},
    # a class that no name says
    "@group(cls=pick())": set(),
    "@group(pick())": set(),
    "@group(**{'cls': Own})": set(),
    "@group(*[Own])": set(),
    # a function again, or nothing that is written
    "@same\n    @command()": set(),
    "@passes\n    @command()": set(),
    "@untyped\n    @command()": set(),
    "@option('--a')": set(),
    "@own_type(Group)": set(),
    "@marked": set(),
    "@untyped": set(),
    "@typer.command()": set(),
    "@celery.task": set(),
    "@celery.task(bind=True)": set(),
    "@wraps(print)": set(),
}


def test_the_name_is_what_its_decorators_give_back(tmp_path):
    uses = (
        f"\n\ndef use{n}():\n    class Own(Command):\n        def add(self): ...\n\n    {how}\n    def cli(): ...\n\n    cli.make_context()\n    cli.add()\n    cli()\n"
        for n, how in enumerate(MADE)
    )
    app = "from functools import wraps\nfrom lib import Command, Group, bare, celery, command, group, marked, newer, option, own_type, parts, passes, pick, same, typer, untyped\n"
    graph = build_graph(tmp_path, {"lib.py": LIB, "app.py": app + "".join(uses)})
    calls = {(e.source_id, e.target_id.split(":")[1]) for e in graph.iter_edges() if e.type.value == "CALLS"}
    found = {
        how: {
            name.removeprefix(f"use{n}.")
            for source, name in calls
            if source == f"app.py:use{n}:Function" and name.endswith((".make_context", ".add"))
        }
        for n, how in enumerate(MADE)
    }
    assert found == MADE
    assert all((f"app.py:use{n}:Function", f"use{n}.cli") in calls for n in range(len(MADE)))  # its body runs, whatever holds it
