"""Assigning to a property runs its setter and ``del`` its deleter: both are calls of the property. One without that part
raises an error there, so the code that writes to it depends on it as well. A plain attribute or a ``cached_property`` runs nothing."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.differential import Repo, run_replay
from code_intel.tests.graph_fixture import build_python_graph

CLASSES = """from functools import cached_property


class Box:
    def __init__(self):
        self.plain = 0

    @property
    def size(self): ...

    @size.setter
    def size(self, value): ...

    @size.deleter
    def size(self): ...

    @property
    def fixed(self): ...

    @cached_property
    def kept(self): ...


class Renewed(Box):
    @Box.size.setter
    def size(self, value): ...


class Locked(Box):
    @property
    def size(self): ...


"""

RUNS = {
    "assigned": ("def use(b: Box): b.size = 1", {"Box.size", "Renewed.size", "Locked.size"}),
    "one of several": ("def use(b: Box): b.size, x = 1, 2", {"Box.size", "Renewed.size", "Locked.size"}),
    "annotated": ("def use(b: Box): b.size: int = 1", {"Box.size", "Renewed.size", "Locked.size"}),
    "loop target": ("def use(b: Box):\n    for b.size in (1, 2): ...", {"Box.size", "Renewed.size", "Locked.size"}),
    "with target": ("def use(b: Box):\n    with open('x') as b.size: ...", {"Box.size", "Renewed.size", "Locked.size"}),
    "deleted": ("def use(b: Box): del b.size", {"Box.size", "Renewed.size", "Locked.size"}),
    "of a made object": ("def use():\n    b = Box()\n    b.size = 1", {"Box.size"}),
    "setter of a base's property": ("def use():\n    b = Renewed()\n    b.size = 1", {"Renewed.size"}),
    "no setter": ("def use(b: Box): b.fixed = 1", {"Box.fixed"}),
    "read and set": ("def use(b: Box): b.size += 1", {"Box.size", "Renewed.size", "Locked.size"}),
    "read": ("def use(b: Box): return b.size", {"Box.size", "Renewed.size", "Locked.size"}),
}
NOTHING = {
    "plain attribute": "def use(b: Box): b.plain = 1",
    "cached property": "def use(b: Box): b.kept = 1",
    "only declared": "def use(b: Box): b.size: int",
    "on the class": "def use(): Box.size = 1",
    "on another name of the class": "def use():\n    k = Box\n    k.size = 1",
    "on a class that is handed over": "def use(k: type[Box]): k.size = 1",
    "on a class or none": "def use(k: 'type[Box] | None'): k.size = 1",
    "read from a class that is handed over": "def use(k: type[Box]): return k.size",
    "read from a class that a function gives": "def pick() -> type[Box]: ...\n\n\ndef use(): return pick().size",
}


def _calls(graph, caller: str = "use") -> set[str]:
    calls = graph.get_edges(edge_type=EdgeType.CALLS)
    return {e.target_id.split(":")[1] for e in calls if e.source_id.split(":")[1] == caller and e.target_id.endswith(":Method")}


@pytest.mark.parametrize(("code", "runs"), RUNS.values(), ids=RUNS)
def test_a_write_runs_the_part_of_the_property(tmp_path: Path, code: str, runs: set[str]) -> None:
    assert _calls(build_python_graph(tmp_path, {"m.py": f"{CLASSES}{code}\n"}, dead_code=False)) - {"Box.__init__"} == runs


@pytest.mark.parametrize("code", NOTHING.values(), ids=NOTHING)
def test_a_write_that_runs_no_code_is_no_call(tmp_path: Path, code: str) -> None:
    assert _calls(build_python_graph(tmp_path, {"m.py": f"{CLASSES}{code}\n"}, dead_code=False)) == set()


ON_A_CLASS = {name: code for name, code in NOTHING.items() if name.startswith(("on ", "read from"))}


def _used(graph, caller: str = "use") -> set[str]:
    uses = graph.get_edges(edge_type=EdgeType.REFERENCES)
    return {e.target_id.split(":")[1] for e in uses if e.source_id.split(":")[1] == caller and e.target_id.endswith(":Method")}


@pytest.mark.parametrize("code", ON_A_CLASS.values(), ids=ON_A_CLASS)
def test_a_property_of_the_class_itself_is_a_value_that_is_used(tmp_path: Path, code: str) -> None:
    """Nothing runs, and whoever renames the property has to know of the place. A ``type[Box]`` may be a class below."""
    graph = build_python_graph(tmp_path, {"m.py": f"{CLASSES}{code}\n"}, dead_code=False)
    assert _used(graph) == ({"Box.size", "Renewed.size", "Locked.size"} if "type[Box]" in code else {"Box.size"})


def test_an_update_links_what_a_class_that_came_later_has(tmp_path: Path) -> None:
    def start(repo: Repo) -> None:
        repo.write("box.py", "class Box:\n    @property\n    def size(self): ...\n")
        repo.write("use.py", "from box import Box\n\n\ndef use(k: type[Box]):\n    return k.size\n")

    below = "from box import Box\n\n\nclass Small(Box):\n    @property\n    def size(self): ...\n"
    steps = run_replay(tmp_path, [("one", start), ("a class below", lambda repo: repo.write("small.py", below))])
    assert steps[1].incremental_path_taken
    assert not {k for k in steps[1].diff.missing_edges | steps[1].diff.stale_edges if k[2] in ("CALLS", "REFERENCES")}
    assert [_used(step.incremental) for step in steps] == [{"Box.size"}, {"Box.size", "Small.size"}]


def test_an_update_links_a_write_when_the_attribute_becomes_a_property(tmp_path: Path) -> None:
    plain = "class Box:\n    size = 0\n"
    prop = "class Box:\n    @property\n    def size(self): ...\n\n    @size.setter\n    def size(self, value): ...\n"

    def start(repo: Repo) -> None:
        repo.write("box.py", plain)
        repo.write("use.py", "from box import Box\n\n\ndef use(b: Box):\n    b.size = 1\n")

    steps = run_replay(
        tmp_path,
        [
            ("an attribute", start),
            ("a property", lambda repo: repo.write("box.py", prop)),
            ("an attribute again", lambda repo: repo.write("box.py", plain)),
        ],
    )
    for step in steps[1:]:
        assert step.incremental_path_taken, step.name
        assert not {k for k in step.diff.missing_edges | step.diff.stale_edges if k[2] == "CALLS"}, step.name
    assert [_calls(step.incremental) for step in steps] == [set(), {"Box.size"}, set()]
