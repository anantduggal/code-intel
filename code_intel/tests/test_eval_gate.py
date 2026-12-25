"""eval/gate: what stops a new version beside the present one. Both sides are made up here; .github/workflows/gate.yml makes them from real projects."""

from __future__ import annotations

import copy
import importlib.util
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

GATE = Path(__file__).resolve().parents[2] / "eval" / "gate"


def _load(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(f"gate_{name}", GATE / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


judge, runs = _load("judge"), _load("runs")

PAY, TOTAL, PRICE = "pay.py:pay:Function", "pay.py:pay.total:Function", "shop.py:price:Function"
CALL = f"CALLS\t{PAY}\t{PRICE}"
ROW = {"id": PAY, "file_path": "pay.py", "called_at": [[5, 8]], "also_at": {"uses_it": [[7, 1]]}}
MORE = {
    "findings": [{"rule": "broken-call", "symbol": PAY, "severity": "info", "path": "pay.py", "line": 5}],
    "test_commands": {"run": ["pytest test_pay.py"], "left_out": 0},
}
SIDE: dict[str, Any] = {
    "project": "shop",
    "ran": {name: {"end": "ok", "wall": 9.0, "cpu": 10.0, "mib": 500} for name in ("build", "impact and callers", "one: diff-impact")},
    "graph": {
        "links": {CALL: [0.9, [5, 7], "a"]},
        "nodes": {PAY: ["Function", 4, 8, "b", None], PRICE: ["Function", 1, 2, "c", "alive"]},
        "nowhere": [],
    },
    "updates": {"20 commits": {"mode": "incremental", "gone": ["old fault"], "new": [], "says something else": [], "symbols": []}},
    "answers": {
        "one: diff-impact": {"tiers": {"will_break": [ROW], "uses_it": []}, "elapsed_ms": 7, **MORE},
        "the whole project": {
            f"callers {PRICE}": {"callers": [ROW], "handed_on": {"pay": [{"file_path": "pay.py", "line": 9}]}, "count": 1},
            f"impact {PRICE}": {"tiers": {}, "handed_on": {"pay": [["pay.py", 12, "run(price)"]]}},
            f"mcp callers {PRICE}": {"text": "- `pay` (pay.py:5)\n- `total` (pay.py:7)"},
        },
    },
}


def _found(change: Callable[[dict[str, Any]], object]) -> set[tuple[str, str]]:
    new = copy.deepcopy(SIDE)
    change(new)
    return {(fault.what, fault.where) for fault in judge.judged(SIDE, new)[0]}


def _whole(side: dict[str, Any]) -> dict[str, Any]:
    return side["answers"]["the whole project"][f"callers {PRICE}"]


STOPPED: dict[str, tuple[Callable[[dict[str, Any]], object], set[tuple[str, str]]]] = {
    "a crash is no answer without users": (
        lambda new: new["ran"]["one: diff-impact"].update(end="crash") or new["answers"].update({"one: diff-impact": None}),
        {("ended", "one: diff-impact")},
    ),
    "a command that does not end": (lambda new: new["ran"]["build"].update(end="no end"), {("ended", "build")}),
    "a command that was not run": (lambda new: new["ran"].pop("one: diff-impact"), {("ended", "one: diff-impact")}),
    "a link that is gone, and a wrong one that is new": (
        lambda new: new["graph"].update(links={f"CALLS\t{PRICE}\t{PAY}": [0.9, [2], "a"]}),
        {("link", f"CALLS {PAY} => {PRICE}"), ("new link", f"CALLS {PRICE} => {PAY}")},
    ),
    "a note of a symbol that is not there": (
        lambda new: new["graph"].update(nowhere=[f"{PAY}\tshop.py:prise:Function"]),
        {("a note names no symbol", f"{PAY} shop.py:prise:Function")},
    ),
    "an error on the way of a command that ends well": (
        lambda new: new["ran"]["build"].update(complaints=["shop.py: could not be read"]),
        {("complaint", "build")},
    ),
    "a caller that is said to break": (
        lambda new: new["answers"]["one: diff-impact"]["tiers"]["will_break"].append({**ROW, "id": TOTAL}),
        {("harsher", f"one: diff-impact: {TOTAL}")},
    ),
    "a link that is less sure": (
        lambda new: new["graph"]["links"].update({CALL: [0.5, [5, 7], "a"]}),
        {("less sure", f"CALLS {PAY} => {PRICE}")},
    ),
    "one line of a link": (
        lambda new: new["graph"]["links"].update({CALL: [0.9, [5], "a"]}),
        {("line of a link", f"CALLS {PAY} => {PRICE}")},
    ),
    "a symbol": (lambda new: new["graph"]["nodes"].pop(PRICE), {("symbol", PRICE)}),
    "an update that is not what a build is": (
        lambda new: new["updates"]["20 commits"].update(new=["old fault", CALL]),
        {("update", "20 commits, new"), ("update", "20 commits, new")},
    ),
    "an update that was a build": (lambda new: new["updates"]["20 commits"].update(mode="full"), {("update", "20 commits")}),
    "a milder tier": (
        lambda new: new["answers"]["one: diff-impact"].update(tiers={"will_break": [], "uses_it": [ROW]}),
        {("tier", f"one: diff-impact: {PAY}")},
    ),
    "a line of an answer": (lambda new: _whole(new)["handed_on"].clear(), {("answer", f"callers {PRICE}: pay.py:9")}),
    "a symbol of an answer": (
        lambda new: _whole(new)["callers"].clear(),
        {("answer", f"callers {PRICE}: {what}") for what in (PAY, "pay.py:5", "pay.py:7")},
    ),
    "an update of the graph that people have": (
        lambda new: new["updates"].update(
            {judge.OVER: {"mode": "full", "gone": [CALL], "new": [], "says something else": [], "symbols": []}}
        ),
        {("update", f"{judge.OVER}, gone")},
    ),
    "a line that an agent is told": (
        lambda new: new["answers"]["the whole project"].update({f"mcp callers {PRICE}": {"text": "- `pay` (pay.py:5)"}}),
        {("answer", f"mcp callers {PRICE}: {what}") for what in ("`total`", "pay.py:7")},
    ),
    "a line that is handed on, as impact writes it": (
        lambda new: new["answers"]["the whole project"][f"impact {PRICE}"]["handed_on"]["pay"].pop(),
        {("answer", f"impact {PRICE}: pay.py:12")},
    ),
    "a false reason of a break": (
        lambda new: new["answers"]["one: diff-impact"]["tiers"]["will_break"][0].update(why="it is gone"),
        {("said otherwise", f"one: diff-impact: {PAY}")},
    ),
    "a finding that is an error now": (
        lambda new: new["answers"]["one: diff-impact"]["findings"][0].update(severity="error"),
        {("said otherwise", f"one: diff-impact: broken-call {PAY}")},
    ),
    "a symbol that is called dead": (
        lambda new: new["graph"]["nodes"].update({PRICE: ["Function", 1, 2, "c", "confirmed"]}),
        {("said otherwise", PRICE)},
    ),
    "a test that is told no more": (
        lambda new: new["answers"]["one: diff-impact"]["test_commands"]["run"].clear(),
        {("answer", "one: diff-impact: pytest test_pay.py")},
    ),
    "a count that its rows do not have": (lambda new: _whole(new).update(count=3), {("count", f"callers {PRICE}: count")}),
    "a symbol that is not found any more": (
        lambda new: new["answers"]["the whole project"].update({f"callers {PRICE}": {"none": "No symbol"}}),
        {("answer", f"callers {PRICE}")},
    ),
    "a crash at a question that only the new version is asked": (
        lambda new: new["answers"]["the whole project"].update({f"impact {TOTAL}": {"crash": "KeyError"}}),
        {("ended", f"impact {TOTAL}")},
    ),
    "seconds": (lambda new: new["ran"]["build"].update(cpu=20.0), {("seconds", "build")}),
    "memory": (lambda new: new["ran"]["build"].update(mib=900), {("memory", "build")}),
}


@pytest.mark.parametrize("case", STOPPED)
def test_what_worked_and_does_no_more_stops_a_version(case: str) -> None:
    change, expected = STOPPED[case]
    assert _found(change) == expected


PASSED: dict[str, Callable[[dict[str, Any]], object]] = {
    "the same": lambda new: None,
    "an uncertain link more, and a sure one that is surer": lambda new: new["graph"]["links"].update(
        {CALL: [1.0, [5, 7], "x"], f"CALLS\t{PRICE}\t{PAY}": [0.5, [2], "a"]}
    ),
    "a function in the function has the calls now": lambda new: new["graph"].update(links={f"CALLS\t{TOTAL}\t{PRICE}": [0.9, [5, 7], "a"]}),
    "a sterner tier, with the lines under another word": lambda new: new["answers"]["one: diff-impact"].update(
        tiers={"will_break": [{**ROW, "called_at": [[5, 8], [7, 1]], "also_at": {}}], "uses_it": []}
    ),
    "what a machine makes of the same work": lambda new: new["ran"]["build"].update(cpu=13.0, mib=600),
    "a fault of the present version that is no more": lambda new: new["updates"]["20 commits"].update(gone=[]),
}


@pytest.mark.parametrize("case", PASSED)
def test_what_is_as_good_or_better_passes(case: str) -> None:
    assert _found(PASSED[case]) == set()


def test_a_version_that_repairs_the_build_passes_and_is_judged_by_itself() -> None:
    crashed = {"project": "shop", "ran": {"build": {**SIDE["ran"]["build"], "end": "crash"}}, "graph": None, "updates": {}, "answers": {}}
    new = copy.deepcopy(SIDE)
    new["updates"]["20 commits"]["gone"] = []
    assert judge.judged(crashed, new)[0] == []
    new["ran"]["one: diff-impact"]["end"] = "crash"
    assert [fault[:2] for fault in judge.judged(crashed, new)[0]] == [("ended", "one: diff-impact")]
    assert [fault[:2] for fault in judge.judged(crashed, crashed)[0]] == [("ended", "build")]


def test_a_change_names_what_it_means_and_never_an_error() -> None:
    named = judge.Named.read("shop | link | CALLS pay.py:* => shop.py:price:*")
    gone = judge.Fault("link", f"CALLS {PAY} => {PRICE}", "")
    assert named.covers("shop", gone) and not named.covers("other", gone)
    assert not judge.Named.read("shop | ended | pay.py:pay*").covers("shop", judge.Fault("ended", "pay.py:pay", ""))


@pytest.mark.parametrize(
    "line", ["* | link | CALLS pay.py:* => *", "shop | * | CALLS pay.py:* => *", "shop | link | *", "shop | link | CALLS * => *"]
)
def test_a_line_that_covers_everything_is_refused(line: str) -> None:
    with pytest.raises(SystemExit):
        judge.Named.read(line)


def test_every_project_has_its_commit_and_a_run_has_two_full_ones() -> None:
    projects = json.loads((GATE / "projects.json").read_text())
    names = [each["name"] for each in projects]
    assert len(set(names)) == len(names) and {each["language"] for each in projects} == {"typescript", "python", "go", "rust"}
    shas = [one["sha"] for each in projects for one in each.get("repos", [each])] + [
        named["sha"] for each in projects for named in each.get("commits", ())
    ]
    assert all(len(sha) == 40 for sha in shas)
    base, new = "a" * 40, "b" * 40
    assert [run["project"] for run in runs.runs([{"base": base, "new": new}], names)] == names
    for pair in ({"base": base, "new": "main"}, {"base": base, "new": new, "projects": ["none of them"]}):
        with pytest.raises(SystemExit):
            runs.runs([pair], names)
