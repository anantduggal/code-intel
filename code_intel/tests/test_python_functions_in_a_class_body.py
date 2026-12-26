"""Which function a bare name means in the statements of a class body (Python reference, 4.2.2): the body's own from its line on, else the module's.
A scope inside the body, of a method, a lambda, a comprehension or a class, never sees the body's names."""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path

from code_intel.cli_graph.queries import callers_data
from code_intel.db import GraphStore
from code_intel.tests.graph_fixture import build_graph

# Behind each line that uses a function of this file: which.
CODE = """\
def ready(server=None):
    return "ready"


def wrap(f=None):
    return f


class Handed:
    def ready(server=None):
        return "Handed.ready"

    def put(self, value):
        return None

    static = staticmethod(ready)  # Handed.ready
    of_the_class = classmethod(ready)  # Handed.ready
    size = property(ready, put)  # Handed.put Handed.ready
    second_name = ready  # Handed.ready
    steps = {"ready": ready}  # Handed.ready
    wrapped = wrap(f=ready)  # Handed.ready wrap
    result = ready(1)  # Handed.ready
    letters = [n for n in ready()]  # Handed.ready
    default = lambda self, run=ready: run  # Handed.ready
    if wrap:  # wrap
        under_an_if = staticmethod(ready)  # Handed.ready

    def go(self, run=ready):  # Handed.ready
        return ready(run)  # ready

    element = [ready for _ in (1,)]  # ready
    condition = [n for n in (1,) if ready(n)]  # ready
    second_loop = [n for _ in (1,) for n in ready()]  # ready
    later = lambda self: ready(self)  # ready

    class Inside:
        there = [ready]  # ready


class Decorated:
    def mark(f):
        return f

    @mark  # Decorated.mark
    def go(self):
        return None

    def base():
        return object

    class Inside(base()):  # Decorated.base
        pass


class Before:
    default = staticmethod(ready)  # ready

    def ready(server=None):
        return "Before.ready"


class Anew:
    def ready(server=None):
        return "Anew.ready"

    ready = 1
    steps = [ready]
    letters = [n for n in ready]


class Deleted:
    def ready(server=None):
        return "Deleted.ready"

    del ready
    steps = [ready]  # ready


class Declared:
    ready: object
    steps = [ready]  # ready

    def go(self, run=ready):  # ready
        return run


class Branches:
    if wrap:  # wrap
        steps = [ready]  # ready

        def ready(server=None):
            return "Branches.ready"

        after = [ready]  # Branches.ready
    else:
        other = [ready]  # ready
    either = [ready]  # Branches.ready


class Tried:
    try:

        def ready(server=None):
            return "Tried.ready"

    except ValueError:
        ready = None
    steps = [ready]  # Tried.ready


class Passed:
    ready = ready  # ready
    steps = [ready]  # ready

    def go(self, run=ready):  # ready
        return run


class Given:
    ready: object = ready  # ready
    ready, limit = ready, 1  # ready
    ready = staticmethod(ready)  # ready
    if limit:
        ready = wrap(f=ready)  # ready wrap
    steps = [ready]  # ready


class Another:
    ready = ready()  # ready
    steps = [ready]


class Sum:
    ready = ready + ready  # ready
    steps = [ready]


class Named:
    def ready(server=None):
        return "Named.ready"

    other = ready  # Named.ready
    steps = [other]  # Named.ready


class Child(Handed):
    steps = [ready]  # ready


class Total:
    @property
    def total(self):
        return 1

    @total.setter
    def total(self, value):
        pass


def make():
    class Made:
        def ready(server=None):
            return "Made.ready"

        default = staticmethod(ready)  # make.Made.ready

        def go(self):
            return ready(self)  # ready

    return Made
"""


def test_a_name_in_a_class_body_means_what_python_takes_it_for(tmp_path: Path) -> None:
    build_graph(tmp_path, {"shop.py": CODE})
    found = defaultdict[int, set[str]](set)
    with GraphStore(tmp_path / "out" / "graph.db") as store:
        store.init_db(read_only=True)
        for (asked,) in store.query("SELECT id FROM CodeNode WHERE kind IN ('Function', 'Method')"):
            answer = callers_data(store, asked)
            for user in (*answer["callers"], *answer["references"], *answer["own_uses"]):
                for line, *_ in user["called_at"]:
                    found[line].add(asked.split(":")[1].split("#")[0])
    said = {n: line.partition("  # ")[2].split() for n, line in enumerate(CODE.splitlines(), 1) if "  # " in line}
    lines = {n: line.strip() for n, line in enumerate(CODE.splitlines(), 1)}
    assert {(n, lines[n]): sorted(names) for n, names in sorted(found.items())} == {(n, lines[n]): names for n, names in said.items()}
