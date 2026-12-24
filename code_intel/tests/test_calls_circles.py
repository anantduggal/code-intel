"""Functions, methods and attributes that take their values from each other: each class that can come out is linked, no
link is certain when there are several, and the work does not grow with the number of ways around the circle."""

from __future__ import annotations

import random
from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_python_graph

CLASSES = "\n\n".join(f"class {name}:\n    def go(self): ...\n" for name in "TUV")


def _gone(root: Path, files: dict[str, str]) -> dict[str, dict[str, float]]:
    """``file:function`` -> the classes whose ``go`` it calls."""
    found: dict[str, dict[str, float]] = {}
    for edge in build_python_graph(root, files, dead_code=False).get_edges(edge_type=EdgeType.CALLS):
        target = edge.target_id.split(":")[1]
        if target.endswith(".go"):
            found.setdefault(edge.source_id.rsplit(":", 1)[0], {})[target.removesuffix(".go")] = edge.confidence
    return found


def _program(rnd: random.Random, functions: int) -> tuple[str, dict[str, set[str]]]:
    """Functions that return an object or what another one returns, and for each ``use<n>`` the classes it can get."""
    returns = {i: [rnd.choice(["T()", "U()", "V()", *(f"f{rnd.randrange(functions)}(k)" for _ in range(8))]) for _ in range(3)]
               for i in range(functions)}  # fmt: skip
    text = [CLASSES]
    can_get: dict[str, set[str]] = {}
    for i, (first, second, last) in returns.items():
        text.append(f"def f{i}(k):\n    if k == 1:\n        return {first}\n    if k == 2:\n        return ({second})\n    return {last}\n")
        text.append(f"def use{i}():\n    f{i}(1).go()\n")
        reached, todo = {i}, [i]
        while todo:
            for value in returns[todo.pop()]:
                if value[0] == "f" and int(value[1:-3]) not in reached:
                    reached.add(int(value[1:-3]))
                    todo.append(int(value[1:-3]))
        can_get[f"use{i}"] = {value[0] for n in reached for value in returns[n] if value[0] != "f"}
    return "\n\n".join(text), can_get


def test_what_comes_out_of_random_circles(tmp_path: Path) -> None:
    rnd = random.Random(7)
    programs = {f"m{n}.py": _program(rnd, rnd.randint(2, 14)) for n in range(60)}
    found = _gone(tmp_path, {path: text for path, (text, _) in programs.items()})
    for path, (_, can_get) in programs.items():
        for use, classes in can_get.items():
            linked = found.get(f"{path}:{use}", {})
            assert set(linked) == classes, (path, use)
            assert len(classes) == 1 or all(confidence == 0.6 for confidence in linked.values()), (path, use)


COUNT = range(14)
PAIRS = [(i, j) for i in COUNT for j in COUNT if i != j]
MESHES = {
    "functions": "\n\n".join(
        f"def f{i}(k):\n" + "".join(f"    if k == {j}:\n        return f{j}(k)\n" for j in COUNT if j != i) + "    return T()\n"
        for i in COUNT
    )
    + "\n\ndef use():\n    f0(1).go()\n",
    "attributes": "class A:\n    def __init__(self):\n        self.a0 = T()\n\n    def mix(self):\n"
    + "".join(f"        self.a{i} = self.a{j}\n" for i, j in PAIRS)
    + "\n    def use(self):\n        self.a1.go()\n",
    "locals": "def use(k):\n    x0 = T()\n    while k:\n"
    + "".join(f"        if k == {i * 14 + j}:\n            x{i} = x{j}\n" for i, j in PAIRS)
    + "    x1.go()\n",
}


@pytest.mark.parametrize("mesh", MESHES.values(), ids=MESHES)
def test_each_leads_to_each_other(tmp_path: Path, mesh: str) -> None:
    assert [set(classes) for classes in _gone(tmp_path, {"m.py": f"{CLASSES}\n\n{mesh}"}).values()] == [{"T"}]
