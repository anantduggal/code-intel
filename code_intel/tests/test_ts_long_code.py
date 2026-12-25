"""A file that is twice as long takes twice the work, and not four times: each line of ours is counted, so no clock is asked."""

from __future__ import annotations

import sys
from collections import Counter
from pathlib import Path
from types import FrameType
from typing import Any

import pytest

import pipeline
from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_graph

OURS = str(Path(pipeline.__file__).parent)
LENGTH = 80
ROW = "interface Row { id: number; run?: (x: A) => void }\nclass A { go() {} }\nclass B { go() {} }\n"
LONG = {
    "a list of objects": ("export const a = [", "  {{ id: {i}, name: 'n{i}' }},", "]"),
    "a list with a type": (ROW + "export const a: Row[] = [", "  {{ id: {i} }},", "]"),
    "a list of functions": ("export const a = [", "  (x) => x.go{i}(),", "]"),
    "a list of lists": (ROW + "export const a: Row[][] = [", "  [{{ id: {i} }}],", "]"),
    "a list of names": ("function f() {}\nexport const a = [", "  f,", "]"),
    "keys with objects": ("export const a = {", "  k{i}: {{ b: {i} }},", "}"),
    "callbacks": (
        "import { useCallback } from 'react'",
        "export function C{i}() {{ const save = useCallback(() => {i}, []); return save }}",
        "",
    ),
}


def _times_run(folder: Path, code: str) -> Counter[tuple[str, int]]:
    """How often each line of the pipeline runs while this code is built."""
    folder.mkdir()
    times: Counter[tuple[str, int]] = Counter()

    def line(frame: FrameType, event: str, _: object) -> Any:
        times[frame.f_code.co_filename[len(OURS) + 1 :], frame.f_lineno] += event == "line"
        return line

    before = sys.gettrace()
    sys.settrace(lambda frame, event, _: line if frame.f_code.co_filename.startswith(OURS) else None)
    try:
        build_graph(folder, {"a.ts": code})
    finally:
        sys.settrace(before)
    return times


@pytest.mark.parametrize("kind", LONG)
def test_no_line_runs_four_times_as_often_for_twice_the_code(tmp_path: Path, kind: str) -> None:
    first, each, last = LONG[kind]
    short, long = (
        _times_run(tmp_path / str(n), "\n".join([first, *(each.format(i=i) for i in range(n)), last, ""])) for n in (LENGTH, 2 * LENGTH)
    )
    assert {at: (short[at], times) for at, times in long.items() if short[at] > LENGTH and times > 2.6 * short[at]} == {}


@pytest.mark.parametrize(
    ("code", "called"),
    [
        ("const a: Row[] = [{ id: 1, run: (x) => x.go() }]", ["A.go"]),
        ("const a: Row[] = [...old, { id: 1, run: (x) => x.go() }]", ["A.go"]),  # each element of a list has its type, wherever it stands
        ("const a: [(x: A) => void, (x: B) => void] = [(x) => x.go(), /* 2 */ (x) => x.go()]", ["A.go", "B.go"]),
        ("const a: [(x: A) => void, (x: B) => void] = [, (x) => x.go()]", ["B.go"]),
        ("const a: [(x: A) => void, (x: B) => void] = [...old, (x) => x.go()]", []),  # which place that is, nobody knows
    ],
)
def test_the_type_of_an_element_by_its_place(tmp_path: Path, code: str, called: list[str]) -> None:
    graph = build_graph(tmp_path, {"a.ts": f"{ROW}export function f(old) {{ {code}; return a }}\n"})
    assert sorted(e.target_id.split(":")[1] for e in graph.iter_edges() if e.type == EdgeType.CALLS) == called
