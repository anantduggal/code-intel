"""eval/gate: what stops a new version beside the present one. Both sides are made up here; .github/workflows/gate.yml makes them from real projects."""

from __future__ import annotations

import copy
import gzip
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


judge, runs, side = _load("judge"), _load("runs"), _load("side")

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
            f"callers {PRICE}": {"callers": [ROW], "handed_on": {"pay": [{"file_path": "pay.py", "line": 9}]}, "count": 1, "cpu": 0.6},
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
    "one question that takes twice as long": (lambda new: _whole(new).update(cpu=1.4), {("seconds", f"callers {PRICE}")}),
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
    new["updates"][judge.OVER] = {"mode": judge.NONE}
    assert judge.judged(crashed, new)[0] == []
    new["ran"]["one: diff-impact"]["end"] = "crash"
    assert [fault[:2] for fault in judge.judged(crashed, new)[0]] == [("ended", "one: diff-impact")]
    assert [fault[:2] for fault in judge.judged(crashed, crashed)[0]] == [("ended", "build")]


@pytest.mark.parametrize(
    ("why", "is_told"),
    [
        ('  File "/b/ts_parser.py", line 7\nAttributeError: no type', True),
        ('  File "/b/new/ts_calls.py", line 9\nRecursionError: depth 1001', False),
    ],
)
def test_a_build_that_fails_on_both_sides_with_another_error_is_told(why: str, is_told: bool) -> None:
    base, new = copy.deepcopy(SIDE), copy.deepcopy(SIDE)
    base["ran"]["build"] |= {"end": "crash", "why": '  File "/a/base/ts_calls.py", line 3\nRecursionError: depth 1000'}
    new["ran"]["build"] |= {"end": "crash", "why": why}
    assert [fault[:2] for fault in judge.judged(base, new)[0]] == ([("ended", "build")] if is_told else [])


def test_a_change_names_what_it_means_and_never_an_error() -> None:
    named = judge.Named.read("shop | link | CALLS pay.py:* => shop.py:price:* | * | 1")
    gone = judge.Fault("link", f"CALLS {PAY} => {PRICE}", "0.9")
    assert named.covers("shop", gone) and not named.covers("other", gone)
    by_reason = judge.Named.read("shop | answer | impact * | no more under 'lines_without_a_link* | 5067")
    assert by_reason.covers("shop", judge.Fault("answer", "impact x: a.go:7", "no more under 'lines_without_a_link, x'"))
    assert not judge.Named.read("shop | ended | pay.py:pay* | * | 1").covers("shop", judge.Fault("ended", "pay.py:pay", ""))


@pytest.mark.parametrize(("many", "ends"), [(1, 0), (2, 1)])
def test_a_change_says_how_many(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, many: int, ends: int) -> None:
    new = copy.deepcopy(SIDE)
    new["graph"]["nodes"].pop(PRICE)
    for name, made in (("base", SIDE), ("new", new)):
        (tmp_path / name).write_bytes(gzip.compress(json.dumps(made).encode()))
    (tmp_path / "named").write_text(f"# why\nshop | symbol | shop.py:price:* | * | {many}\n")
    monkeypatch.setattr(sys, "argv", ["judge", str(tmp_path / "base"), str(tmp_path / "new"), "--named", str(tmp_path / "named")])
    assert judge.main() == ends


@pytest.mark.parametrize(
    "line",
    [
        "* | link | CALLS pay.py:* => * | * | 1",
        "shop | * | CALLS pay.py:* | * | 1",
        "shop | link | * | * | 1",
        "shop | link | CALLS pay.py:* | *",
    ],
)
def test_a_line_that_covers_everything_or_has_no_number_is_refused(line: str) -> None:
    with pytest.raises(SystemExit):
        judge.Named.read(line)


def test_a_note_that_kept_the_folder_of_its_build_names_no_symbol(tmp_path: Path) -> None:
    """#845: ``frontend/src/bus.ts:..`` was the first function of an object, and no symbol of the graph has a file there, so the file is no condition."""
    ask = _load("ask")
    said = {
        "frontend/src/bus.ts:bus.on.before:Function": True,
        "98:14:src/bus.ts:bus.on:Function": False,
        "https://a.net:80:Function": False,
    }
    assert {text: (is_id := ask.ID.match(text)) is not None and is_id[3] in ask.KINDS for text in said} == said


def test_what_is_said_to_break_in_merged_code_is_false_whoever_says_it() -> None:
    side_of_a_commit = {**copy.deepcopy(SIDE), "answers": {"0123456789ab, one of the last: pr": SIDE["answers"]["one: diff-impact"]}}
    rule = side_of_a_commit["answers"]["0123456789ab, one of the last: pr"]["findings"][0]
    said = [fault[:2] for fault in judge.judged(side_of_a_commit, side_of_a_commit, set())[0]]
    where = f"0123456789ab, one of the last: pr: {PAY}"
    assert said == [("false for certain, and the present version says it, too", where)] and rule["severity"] == "info"
    silent = {**side_of_a_commit, "answers": {}}
    assert ("false for certain", where) in [fault[:2] for fault in judge.judged(silent, side_of_a_commit, set())[0]]
    assert judge.judged(side_of_a_commit, side_of_a_commit, {f"shop | 0123456789ab | {PAY}"})[0] == []


def test_what_a_repair_brings_back_is_told_and_speaks_against_nothing() -> None:
    before = copy.deepcopy(SIDE)
    _whole(before)["handed_on"].clear()
    faults, notes = judge.judged(before, SIDE)
    assert (
        faults == []
        and "said that was not, new under 'handed_on': 1, some of them" in list(notes.lines())
        and "   pay.py:9" in list(notes.lines())
    )


def test_each_loss_is_told_once_by_its_reason_and_with_its_line() -> None:
    """#988: 21,209 rows were 476 lines, in the order of the alphabet, and of the 25 that were printed none said what stood there."""
    gone = "no more under 'handed_on, {}'"
    faults = [
        judge.Fault("answer", f"impact name{n}: app.tsx:{line}", gone.format("Page"), f"app.tsx:{line}")
        for n in range(30)
        for line in range(50)
    ]
    faults += [judge.Fault("answer", "impact name1: load.ts:4", gone.format("Loader"), "load.ts:4")]
    faults += [judge.Fault("answer", "impact name1: a.ts:1", gone.format("A") + judge.STILL, "a.ts:1")]
    said = list(judge.told("answer", faults, {"load.ts:4": "bindings({ binary }).then(run)", "app.tsx:7": "<Page />"}, 12))
    assert said[:2] == ["-- answer: 1502, 52 of them different", "   no more under 'handed_on': 51"]
    assert "         load.ts:4  `bindings({ binary }).then(run)`   (in: impact name1)" in said
    assert (
        said.index("      of Page: 50")
        < said.index("      of Loader: 1")
        < said.index("   no more under 'handed_on', under another heading still: 1")
    )
    assert len(said) < 20


@pytest.mark.parametrize(
    ("rows", "seconds", "ends"),
    [  # of ten rows in 1.0 s
        (10, 1.8, "nothing"),
        (10, 1.81, "a fault"),
        (14, 2.39, "a note"),  # over what ten may take, and under what fourteen may
        (14, 2.41, "a fault"),
        (20, 60.0, "a note"),
        (3, 1.81, "a fault"),
        (0, 1.81, "a fault"),  # it crashed, and slowly
    ],
)
def test_a_question_may_take_longer_as_far_as_it_says_more(rows: int, seconds: float, ends: str) -> None:
    def side_of(many: int, cpu: float) -> dict[str, Any]:
        said = [f"a.py:f{n}:Function" for n in range(many)]
        # the same rows once more under another heading are no more of an answer
        return {"ran": {}, "answers": {"the whole project": {"callers f": {"callers": said, "again": said if cpu > 1 else [], "cpu": cpu}}}}

    notes = judge.Notes()
    new = side_of(rows, seconds)
    if not rows:
        new["answers"]["the whole project"]["callers f"] = {"crash": "KeyError", "cpu": seconds}
    new["answers"]["the whole project"]["callers g"] = {"callers": []}
    base = side_of(10, 1.0)
    base["answers"]["the whole project"]["callers g"] = {"callers": [], "cpu": 1.0}
    faults = list(judge.costs(base, new, notes))
    assert notes.many["questions without a clock"] == 1
    assert ("a fault" if faults else "a note" if notes.slowest else "nothing") == ends


def test_the_slowest_question_is_told_and_nothing_leaves_without_a_word(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def record(name: str, seconds: dict[int, float], rows: int = 1, build: float = 1.0) -> str:
        said = {f"callers f{n}": {"callers": [f"a.py:g{m}:Function" for m in range(rows)], "cpu": cpu} for n, cpu in seconds.items()}
        record = copy.deepcopy(SIDE) | {"answers": {"the whole project": said}, "updates": {}}
        record["ran"] = {"build": {"end": "ok", "wall": 1.0, "cpu": build, "mib": 100}, "impact and callers": SIDE["ran"]["build"]}
        (tmp_path / name).write_bytes(gzip.compress(json.dumps(record).encode()))
        return str(tmp_path / name)

    base, new = record("base", dict.fromkeys(range(40), 0.5)), record("new", {n: 900.0 if n == 17 else 2.0 for n in range(40)}, 3, 20.0)
    quick = record("quick", dict.fromkeys(range(40), 0.5))
    monkeypatch.setattr(sys, "argv", ["judge", base, new, "--all", str(tmp_path / "all"), "--again", base, quick])
    assert judge.main() == 0
    printed = capsys.readouterr().out
    assert "callers f17 | 0.5 -> 900.0 s" in printed and "slow or large in one of two runs only: 1" in printed
    assert (tmp_path / "all").read_text().count("only told") == 41  # the forty questions, and the build that was slow once


def test_both_programs_have_the_same_words() -> None:
    assert (judge.OVER, judge.NONE) == (side.OVER, side.NONE)


def test_each_kind_of_code_arrives_and_changes_in_a_project_of_its_own(tmp_path: Path) -> None:
    """One crash took the answers of all others with it as long as they stood in one project."""
    for language in ("python", "typescript", "go", "rust"):
        for nth, kind in enumerate(side.made.kinds(language)):
            seen = []
            for _ in side.made.commits(tmp_path / language / str(nth), language, kind):
                seen.append({path: path.read_text() for path in (tmp_path / language / str(nth)).rglob("*") if path.is_file()})
            assert len(seen) == 2 and seen[0] != seen[1], (language, kind)
            for path, text in seen[1].items():
                if path.suffix == ".py" or path.name == "tool":
                    compile(text, path, "exec")


def test_the_parts_of_a_project_are_judged_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    crashed = {"ran": {"build": {**SIDE["ran"]["build"], "end": "crash"}}, "graph": None, "updates": {}, "answers": {}}
    lost = copy.deepcopy(SIDE)
    lost["graph"]["links"] = {}
    sides = {
        "base": [{**crashed, "project": "shop: a table"}, {**SIDE, "project": "shop: names"}],
        "new": [{**crashed, "project": "shop: a table"}, {**lost, "project": "shop: names"}],
    }
    for name, said in sides.items():
        (tmp_path / name).write_bytes(gzip.compress(json.dumps(said).encode()))
    monkeypatch.setattr(sys, "argv", ["judge", str(tmp_path / "base"), str(tmp_path / "new")])
    assert judge.main() == 1
    printed = capsys.readouterr().out
    assert "== shop: names: 1 against it" in printed and "-- link: 1" in printed


def test_every_project_has_its_commit_and_a_run_has_two_full_ones() -> None:
    projects = json.loads((GATE / "projects.json").read_text())
    names = [each["name"] for each in projects]
    assert len(set(names)) == len(names) and {each["language"] for each in projects} == {"typescript", "python", "go", "rust"}
    shas = [one["sha"] for each in projects for one in each.get("repos", [each])] + [
        named["sha"] for each in projects for named in each.get("commits", ())
    ]
    assert all(len(sha) == 40 for sha in shas)
    base, new = "a" * 40, "b" * 40
    always = [each["name"] for each in projects if not each.get("drawn")]
    sets = [[run["project"] for run in runs.runs([{"base": base, "new": sha}], projects)] for sha in (new, new, "c" * 40)]
    assert sets[0] == sets[1] != sets[2] and all(each[:-2] == always and len({*each}) == len(always) + 2 for each in sets)
    (one,) = runs.runs([{"base": base, "new": new, "projects": ["hard-rust: many options"]}], projects)
    assert (one["project"], one["kept"]) == (
        "hard-rust: many options",
        "hard-rust, many options",
    )  # GitHub keeps nothing under a name with a colon
    for pair in ({"base": base, "new": "main"}, {"base": base, "new": new, "projects": ["none of them"]}):
        with pytest.raises(SystemExit):
            runs.runs([pair], projects)
