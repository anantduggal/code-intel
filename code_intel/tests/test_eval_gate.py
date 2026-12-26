"""eval/gate: what stops a new version beside the present one. Both sides are made up here; .github/workflows/gate.yml makes them from real projects."""

from __future__ import annotations

import copy
import gzip
import importlib.util
import json
import re
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import click
import pytest

from code_intel.advanced.resolve import NodeInfo
from code_intel.advanced.tests_for import SelectedTest

GATE = Path(__file__).resolve().parents[2] / "eval" / "gate"


def _load(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(f"gate_{name}", GATE / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


judge, runs, side, spread = _load("judge"), _load("runs"), _load("side"), _load("spread")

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
    "updates": {
        "20 commits": {"mode": "incremental", "gone": ["old fault"], "new": [], "says something else": [], "symbols": []},
        judge.ONE: {"mode": "incremental", "gone": [], "new": [], "says something else": [], "symbols": []},
    },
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
    "an update over one commit that is a build now": (lambda new: new["updates"][judge.ONE].update(mode="full"), {("update", judge.ONE)}),
    "an update over one commit that is not what a build is": (
        lambda new: new["updates"][judge.ONE].update(gone=[CALL]),
        {("update", f"{judge.ONE}, gone")},
    ),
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


def test_it_says_that_all_answers_are_the_same_and_what_both_sides_have_wrong() -> None:
    base, new = copy.deepcopy(SIDE), copy.deepcopy(SIDE)
    base["graph"]["nowhere"] = new["graph"]["nowhere"] = [f"{PAY}\tfrontend/shop.ts:price:Function"]
    _whole(new)["cpu"] = 0.7
    faults, notes = judge.judged(base, new)
    said = list(notes.lines())
    assert faults == [] and any(line.startswith("answers compared: ") and line.endswith("all the same") for line in said)
    assert "a note names no symbol, on both sides: 1, some of them" in said
    _whole(new)["callers"].append({"id": TOTAL, "file_path": "pay.py"})
    assert any(line.endswith("1 of them say something else") for line in judge.judged(base, new)[1].lines())


def test_a_version_that_repairs_the_build_passes_and_is_judged_by_itself() -> None:
    crashed = {"project": "shop", "ran": {"build": {**SIDE["ran"]["build"], "end": "crash"}}, "graph": None, "updates": {}, "answers": {}}
    new = copy.deepcopy(SIDE)
    new["updates"]["20 commits"]["gone"] = []
    new["updates"][judge.OVER] = {"mode": judge.NONE}
    assert judge.judged(crashed, new)[0] == []
    new["ran"]["one: diff-impact"]["end"] = "crash"
    assert [fault[:2] for fault in judge.judged(crashed, new)[0]] == [("ended", "one: diff-impact")]
    assert [fault[:2] for fault in judge.judged(crashed, crashed)[0]] == [("ended", "build")]


def test_questions_that_nobody_could_ask_are_no_good_word() -> None:
    """In sympy and werkzeug the gate's own program fell over on both sides, and "nothing against it" stood there."""
    side_of_it = copy.deepcopy(SIDE)
    side_of_it["ran"][judge.QUESTIONS] |= {"end": "crash", "why": "json.decoder.JSONDecodeError: Extra data"}
    side_of_it["answers"]["the whole project"] = None
    assert [fault[:2] for fault in judge.judged(side_of_it, side_of_it)[0]] == [("ended", judge.QUESTIONS)]


@pytest.mark.parametrize(
    ("before", "after", "is_told"), [(6, 242, True), (20, 40, False), (20, 41, True), (3, 23, False), (3, 24, True), (0, 21, True)]
)
def test_an_answer_that_names_far_more_than_before_has_to_be_meant(before: int, after: int, is_told: bool) -> None:
    """``status_code = property(_get)`` was linked at its class: impact of a constant of werkzeug named 242 symbols in place of 6, each as a gain. They
    may all be true: somebody has to read them."""

    def side_of(many: int) -> dict[str, Any]:
        side_of_it = copy.deepcopy(SIDE)
        rows = [{"id": f"a.py:f{n}:Function", "file_path": "a.py"} for n in range(many)]
        side_of_it["answers"]["the whole project"] = {"impact x": {"tiers": {"uses_it": rows[:1], "likely_affected": rows[1:]}}}
        return side_of_it

    faults = judge.judged(side_of(before), side_of(after))[0]
    assert [fault[:3] for fault in faults] == [("wider", "impact x", f"{before} -> {after} symbols in the answer")] * is_told


def test_what_neither_side_can_do_is_told_by_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    side_of_it = copy.deepcopy(SIDE)
    side_of_it["ran"]["one: diff-impact"] |= {"end": "crash", "why": "Traceback\nKeyError: 'a'"}
    side_of_it["answers"]["the whole project"][f"impact {PRICE}"] = {"crash": "Traceback\nValueError: b\n"}
    (tmp_path / "side").write_bytes(gzip.compress(json.dumps(side_of_it).encode()))
    monkeypatch.setattr(sys, "argv", ["judge", str(tmp_path / "side"), str(tmp_path / "side"), "--all", str(tmp_path / "all")])
    assert judge.main() == 0
    assert (tmp_path / "all").read_text().splitlines() == [
        "shop | on neither side | one: diff-impact | crash: KeyError: 'a'",
        f"shop | on neither side | impact {PRICE} | ValueError: b",
    ]


@pytest.mark.parametrize(
    ("loses", "told"),
    [
        ("nothing", []),
        ("the finding", ["broken-call pay.py:pay:Function", "pay.py:5", "till.py:9"]),
        ("nothing, and there is more before it", []),
        ("a line of it", ["till.py:9"]),
        ("how bad it is", [""]),
        ("the code around it", []),
    ],
)
def test_what_a_model_is_handed_is_compared(loses: str, told: list[str]) -> None:
    """A finding with six thousand places had no room there any more, and every other answer still had it."""

    def handed(lines: tuple[str, ...], code: str = "price(1)", severity: str = "error") -> dict[str, Any]:
        def flag(who: str, lines: tuple[str, ...], severity: str) -> dict[str, Any]:
            proof = [{"path": path, "line": int(line), "note": "one less"} for path, line in (each.split(":") for each in lines)]
            row = {"rule": "broken-call", "symbol": who, "path": "pay.py", "line": 5, "severity": severity, "proof": proof}
            return row | {"context": [{"path": "a.py", "code": code}]}

        # the second one stands on the same lines
        flags = [flag(PAY, lines, severity), flag(TOTAL, both, "info")][not lines :]
        return {"budget": {"used": len(code)}, "omitted": {"flags": 0, "context_items": len(code)}, "flags": flags}

    both = ("pay.py:5", "till.py:9")
    after = {
        "nothing": handed(both),
        "nothing, and there is more before it": handed(both),
        "the finding": handed(()),
        "a line of it": handed(both[:1]),
        "how bad it is": handed(both, severity="info"),
        "the code around it": handed(both, code=""),
    }
    # words that go from one list have no symbol and stand on one line, and which of them comes first is by chance
    proof = [{"path": "till.py", "line": 9}]
    words = [
        {"rule": "text-link", "symbol": "", "path": "pay.py", "line": line, "title": f"`{word}` goes", "proof": proof}
        for line, word in ((3, "cash"), (5, "card"), (5, "cash"))
    ]
    after[loses]["flags"] += words if loses.endswith("before it") else words[2:]
    sides = [copy.deepcopy(SIDE) for _ in range(2)]
    for each, answer in zip(sides, (handed(both), after[loses]), strict=True):
        if each is sides[0]:
            answer["flags"] += words[2:]
        name = f"one: {judge.HANDED}"
        each["answers"], each["ran"][name] = {name: answer}, each["ran"]["build"]
    assert sorted(fault.thing for fault in judge.judged(*sides)[0]) == told


@pytest.mark.parametrize(
    ("fails", "ends", "is_told"), [("both", 0, True), ("new", 1, False), ("base", 0, False), ("both, and a line is gone", 1, True)]
)
def test_a_pr_whose_checks_failed_did_not_end_well(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], fails: str, ends: int, is_told: bool
) -> None:
    """Its error stood in the answer with the name of a temporary folder, another one on each side: red for that alone, and the error itself was not told."""
    for name in ("base", "new"):
        one = side.Side({"name": "shop", "language": "python"}, tmp_path, {}, None, Path(tempfile.mkdtemp(dir=tmp_path)))
        said: dict[str, Any] = {"checks": {"schema": 1}, "removed": [{"path": "till.py", "line": 9}], "findings": MORE["findings"]}
        if fails == name or fails.startswith("both"):  # what the other side finds is no fault of it
            said |= {"checks": {"error": f"OSError: [Errno 36] File name too long: '{one.work}/<svg/a.json'"}, "findings": []}
        if fails.endswith("gone") and name == "new":
            said["removed"] = []

        def json_of(step: str, *_: Any, one: Any = one, said: dict[str, Any] = said) -> dict[str, Any]:
            one.ran[step] = {"end": "ok", "wall": 1.0, "cpu": 1.0, "mib": 9}
            return said

        monkeypatch.setattr(one, "json", json_of)
        record = copy.deepcopy(SIDE) | {"texts": {}}
        one.said(record, "one: pr", tmp_path, "0" * 40, "pr")
        record["ran"] |= one.ran
        (tmp_path / f"{name}.gz").write_bytes(gzip.compress(json.dumps(record).encode()))
    monkeypatch.setattr(sys, "argv", ["judge", str(tmp_path / "base.gz"), str(tmp_path / "new.gz"), "--all", str(tmp_path / "all")])
    assert judge.main() == ends
    assert ("on neither side | one: pr | no checks: OSError" in (tmp_path / "all").read_text()) == is_told
    assert ("File name too long" in capsys.readouterr().out) == (fails != "base")


def test_an_answer_is_read_without_the_warnings_beside_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Python warns on stderr of an ``"\\*"`` in the project that is read."""
    ask = _load("ask")

    @click.command(context_settings={"ignore_unknown_options": True})
    @click.argument("words", nargs=-1)
    def cli(words: tuple[str, ...]) -> None:
        click.echo(json.dumps({"asked": words[1]}))
        click.echo("<unknown>:9: SyntaxWarning: invalid escape sequence", err=True)

    monkeypatch.setattr(ask, "cli", cli)
    monkeypatch.setattr(ask, "drawn", lambda db, many: [])
    monkeypatch.setattr(ask, "create_mcp_server", lambda db, repo_path: None)
    said = ask.names(tmp_path, tmp_path, 1, ["pay"])
    assert said["impact pay"]["asked"] == said["callers pay"]["asked"] == "pay"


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


LOGO, META, SET, PAGE = "logo.ts:Logo:Class", "a.ts:meta:Constant", "sets.ts:set:Constant", "b.ts:page:Function"


@pytest.mark.parametrize(
    ("case", "links", "is_lost"),
    [
        ("the file itself, as in the text above", {(PAGE, META): [5], (META, LOGO): [2]}, False),
        ("another file gives it on", {(PAGE, SET): [5], (SET, META): [1], (META, LOGO): [2]}, False),
        ("one of two lines leads nowhere", {(PAGE, META): [], (META, LOGO): [2]}, True),
        ("the new one does not lead there", {(PAGE, META): [5]}, True),
        ("one that was there leads there", {(PAGE, PAY): [5], (PAY, LOGO): [2]}, True),
        ("the line names it", {(PAGE, META): [5], (META, LOGO): [2]}, True),
        ("the line names another", {(PAGE, META): [5], (META, LOGO): [2]}, False),
        ("another user in the line", {("b.ts:page.show:Function", LOGO): [5]}, False),
    ],
)
@pytest.mark.parametrize("is_a_line", [False, True], ids=["the link", "a line of it"])
def test_a_line_that_leads_there_by_a_new_symbol_is_there_still(
    case: str, links: dict[tuple[str, str], list[int]], is_lost: bool, is_a_line: bool
) -> None:
    """``const meta = { component: Logo }``, and ``show(meta)`` in line 5 of a page: the page was said to use ``Logo``, and now it uses ``meta``."""
    base, new = copy.deepcopy(SIDE), copy.deepcopy(SIDE)
    for side_of_it in (base, new):
        side_of_it["graph"]["nodes"] |= {LOGO: ["Class", 1, 9, "n", None], PAGE: ["Function", 1, 9, "n", None]}
        side_of_it["texts"] = {
            "b.ts:5": {"the line names it": "show(meta, Logo)", "the line names another": "show(meta, LogoOf)"}.get(case, "")
        }
    new["graph"]["nodes"] |= {META: ["Constant", 2, 3, "n", None], SET: ["APICall", None, None, "n", None]}
    base["graph"]["links"][f"REFERENCES\t{PAGE}\t{LOGO}"] = [1.0, [5, 7] if is_a_line else [5], "x"]
    if is_a_line:
        new["graph"]["links"][f"REFERENCES\t{PAGE}\t{LOGO}"] = [1.0, [7], "x"]
    new["graph"]["links"] |= {f"REFERENCES\t{user}\t{target}": [1.0, lines, "x"] for (user, target), lines in links.items()}
    lost = {fault.what for fault in judge.judged(base, new)[0]} & {"link", "line of a link"}
    assert lost == ({"line of a link" if is_a_line else "link"} if is_lost else set())


OF_TOTAL = f"CALLS\t{TOTAL}\t{PRICE}"


@pytest.mark.parametrize(
    ("case", "was", "now", "told"),
    [
        ("the line falls", {CALL: {5: 0.9, 7: 0.9}}, {CALL: {5: 0.9, 7: 0.6}}, ["less sure"]),
        ("both fall, which is one thing to read", {CALL: {5: 0.9, 7: 0.9}}, {CALL: {5: 0.6, 7: 0.6}}, ["less sure"]),
        ("it falls, and another user has it", {CALL: {5: 0.9, 7: 0.9}}, {CALL: {5: 0.9, 7: 0.6}, OF_TOTAL: {7: 0.9}}, []),
        ("it was unsure and is with another user", {CALL: {5: 0.9, 7: 0.6}}, {CALL: {5: 0.9}, OF_TOTAL: {7: 0.6}}, []),
        ("both are with another user", {CALL: {5: 0.9, 7: 0.6}}, {OF_TOTAL: {5: 0.9, 7: 0.6}}, []),
        ("it was unsure and is gone", {CALL: {5: 0.9, 7: 0.6}}, {CALL: {5: 0.9}}, ["line of a link"]),
        ("a sure line more", {CALL: {5: 0.9}}, {CALL: {5: 0.9, 7: 0.9}}, ["new line of a link"]),
        ("an unsure one is sure", {CALL: {5: 0.9, 7: 0.6}}, {CALL: {5: 0.9, 7: 0.9}}, ["new line of a link"]),
        ("an unsure line more", {CALL: {5: 0.9}}, {CALL: {5: 0.9, 7: 0.6}}, []),
        ("the first sure line beside an unsure one", {CALL: {7: 0.6}}, {CALL: {5: 0.9, 7: 0.6}}, ["surer"]),
    ],
)
def test_each_line_of_a_link_is_as_sure_as_it_says(
    case: str, was: dict[str, dict[int, float]], now: dict[str, dict[int, float]], told: list[str]
) -> None:
    """The link has the certainty of its surest line. A list of ``A | B`` writes ``A.name`` perhaps, and the constant of ``A`` below it surely."""

    def side_of(links: dict[str, dict[int, float]]) -> dict[str, Any]:
        graph = {
            "links": {link: [max(at.values()), sorted(at), "x"] for link, at in links.items()},
            "less_sure": {link: {str(line): sure for line, sure in at.items() if sure < max(at.values())} for link, at in links.items()},
        }
        return {**SIDE, "graph": {**SIDE["graph"], **graph}}

    assert [fault.what for fault in judge.judged(side_of(was), side_of(now))[0]] == told, case


@pytest.mark.parametrize(
    ("case", "users", "not_looked_at", "is_lost"),
    [
        ("a nearer one has its place", [PAY, PRICE, META], ["far", "total"], False),
        ("it looks for fewer", [PAY, PRICE], ["far", "total"], True),
        ("it does not say so", [PAY, PRICE, META], ["far"], True),
    ],
)
def test_an_answer_looks_for_so_many_names_and_the_nearest_first(
    case: str, users: list[str], not_looked_at: list[str], is_lost: bool
) -> None:
    def answer(users: list[str], not_looked_at: list[str], lines: dict[str, Any]) -> dict[str, Any]:
        rows = [{"id": user, "file_path": user.partition(":")[0]} for user in users]
        return {"tiers": {"uses_it": rows}, "not_looked_at": not_looked_at, "lines_without_a_link": lines}

    base, new = copy.deepcopy(SIDE), copy.deepcopy(SIDE)
    base["answers"]["the whole project"] |= {"impact x": answer([PAY, PRICE], ["far"], {"total": [["a.py", 3, "total()"]]})}
    new["answers"]["the whole project"] |= {"impact x": answer(users, not_looked_at, {})}
    for side_of_it, text in ((base, "- `total`: a.py:3, [b].py:4"), (new, "- `meta`, [b].py:4")):
        side_of_it["answers"]["the whole project"]["mcp impact x"] = {"text": text}
    lost = {(fault.where, fault.said) for fault in judge.judged(base, new)[0] if fault.thing == "a.py:3"}
    assert len(lost) == 2 * is_lost


HERE, THERE = "a.py:total:Constant", "a.py:Cart.total:Method"


@pytest.mark.parametrize(
    ("target", "leads_to", "is_lost"),
    [
        (THERE, None, False),
        (PRICE, None, True),
        (HERE, None, True),  # ``const Bar = load(() => import("./bar"))``, and ``<Bar/>``: a new name, and nobody knows what is behind it
        (HERE, PRICE, True),
        (HERE, THERE, False),
    ],
)
@pytest.mark.parametrize("is_by_name", [True, False], ids=["a line of each name", "lines of the symbol asked for"])
def test_a_line_that_has_its_link_now_needs_no_mention(target: str, leads_to: str | None, is_lost: bool, is_by_name: bool) -> None:
    base, new = copy.deepcopy(SIDE), copy.deepcopy(SIDE)
    for side_of_it in (base, new):
        side_of_it["graph"]["nodes"][THERE] = ["Method", 8, 9, "n", None]
    new["graph"]["nodes"][HERE] = ["Constant", 1, 1, "n", None]
    if leads_to:
        new["graph"]["links"][f"REFERENCES\t{HERE}\t{leads_to}"] = [0.9, [1], "x"]
    _whole(base)["symbol"] = _whole(new)["symbol"] = {"name": "other" if is_by_name else "total"}
    _whole(base)["lines_without_a_link"] = {"total": [["a.py", 3, "total()"]]} if is_by_name else [["a.py", 3, "total()"]]
    new["graph"]["links"][f"CALLS\t{PAY}\t{target}"] = [0.9, [3], "x"]
    new["graph"]["links"][f"CALLS\ta.py:run:Function\t{target}"] = [0.9, [3], "x"]
    assert ("a.py:3" in {fault.thing for fault in judge.judged(base, new)[0]}) == is_lost


@pytest.mark.parametrize(
    ("case", "told"),
    [("no line of the name is left", set()), ("one is", {THERE, "`total`"}), ("the symbol is no caller any more", {THERE})],
)
def test_the_id_of_a_name_goes_with_the_last_line_of_that_name(case: str, told: set[str]) -> None:
    """``one_of_several`` says by which id to ask about a line that only has the name."""
    base, new = copy.deepcopy(SIDE), copy.deepcopy(SIDE)
    for side_of_it, has_id in ((base, True), (new, False)):
        _whole(side_of_it).update(
            lines_without_a_link={"total": [["a.py", 3, "total()"]]}, one_of_several={"total": THERE} if has_id else {}
        )
        text = side_of_it["answers"]["the whole project"][f"mcp callers {PRICE}"]
        text["text"] += "\n- `total` is one of several" if has_id else ""
        side_of_it["answers"]["the whole project"][f"mcp callers {PRICE}"] = {"text": text["text"].replace("- `total` (", "- (")}
        side_of_it["graph"]["nodes"][THERE] = ["Method", 8, 9, "n", None]
    if case == "the symbol is no caller any more":
        _whole(base)["callers"].append({"id": THERE})
    if case != "one is":
        _whole(new)["lines_without_a_link"] = {}
        new["graph"]["links"][f"CALLS\ta.py:run:Function\t{THERE}"] = [0.9, [3], "x"]
    assert {fault.thing for fault in judge.judged(base, new)[0] if fault.what == "answer"} == told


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


def test_a_line_is_less_sure_where_all_its_places_are() -> None:
    """``places``: a line, its column, and how sure it is where that is less than the link."""
    places = [[4, None, 0.6], [7], [9, 3, 0.6], [9, 8], [12, 1, 0.8], [12, 5, 0.6]]
    assert _load("ask")._less_sure(1.0, {"places": places}) == {"4": 0.6, "12": 0.8}


def test_what_is_said_to_break_in_merged_code_is_false_whoever_says_it() -> None:
    side_of_a_commit = {**copy.deepcopy(SIDE), "answers": {"0123456789ab, one of the last: pr": SIDE["answers"]["one: diff-impact"]}}
    rule = side_of_a_commit["answers"]["0123456789ab, one of the last: pr"]["findings"][0]
    said = [fault[:2] for fault in judge.judged(side_of_a_commit, side_of_a_commit, {})[0]]
    where = f"0123456789ab, one of the last: pr: {PAY}"
    assert said == [("false for certain, and the present version says it, too", where)] and rule["severity"] == "info"
    silent = {**side_of_a_commit, "answers": {}}
    assert ("false for certain", where) in [fault[:2] for fault in judge.judged(silent, side_of_a_commit, {})[0]]
    # it can be true, too: in a test that is skipped, say. Then a version that says it no more has lost it
    known = {f"shop | 0123456789ab | {PAY}": "true"}
    assert judge.judged(side_of_a_commit, side_of_a_commit, known)[0] == []
    lost = copy.deepcopy(side_of_a_commit)
    lost["answers"]["0123456789ab, one of the last: pr"]["tiers"]["will_break"] = []
    assert ("answer", where) in [fault[:2] for fault in judge.judged(side_of_a_commit, lost, known)[0]]
    assert set(judge._known().values()) == {"true", "false"}


@pytest.mark.parametrize("read", ["ture", "", "True"])
def test_a_line_of_what_was_read_says_true_or_false_and_not_both(read: str) -> None:
    """With another word in its place it covered what nobody had read."""
    line = "shop | 0123456789ab | {} | pay.py:pay:Function"
    assert judge._known([line.format("true"), "", "# why"]) == {f"shop | 0123456789ab | {PAY}": "true"}
    for lines in ([line.format(read)], [line.format("true"), line.format("false")], [line.format("true").replace("0123456789ab", "0123")]):
        with pytest.raises(SystemExit):
            judge._known(lines)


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
    ("rows", "seconds", "alone", "together"),
    [  # of ten rows in 0.5 s
        (10, 1.04, "nothing", "nothing"),
        (10, 1.06, "a note", "a note"),
        (10, 1.49, "a note", "a note"),
        (10, 1.51, "a note", "a fault"),
        (10, 2.51, "a fault", "a fault"),
        (20, 2.99, "a note", "a note"),  # twice as many rows
        (20, 3.01, "a fault", "a fault"),
        (3, 1.51, "a note", "a fault"),
        (0, 1.51, "a note", "a fault"),  # it crashed, and slowly
    ],
)
@pytest.mark.parametrize("other", ["mcp impact a.py:Cart.f", "impact Cart.g"], ids=["the same symbol", "another"])
def test_a_question_may_take_longer_as_far_as_it_says_more(rows: int, seconds: float, alone: str, together: str, other: str) -> None:
    """One alone takes 0.5 s in place of 0.03 by chance, in ollama, pylint and tokio, and in both of two runs."""
    asked = "callers a.py:Cart.f:Method"

    def side_of(many: int, cpu: float) -> dict[str, Any]:
        said = [f"a.py:f{n}:Function" for n in range(many)]
        # the same rows once more under another heading are no more of an answer
        answer = {"callers": said, "again": said if cpu > 1 else [], "cpu": cpu} if many else {"crash": "KeyError", "cpu": cpu}
        return {"ran": {}, "graph": {"nodes": {"a.py:Cart.f:Method": []}}, "answers": {"the whole project": {asked: answer, other: answer}}}

    notes = judge.Notes()
    base, new = side_of(10, 0.5), side_of(rows, seconds)
    base["answers"]["the whole project"]["callers g"] = {"callers": [], "cpu": 1.0}
    new["answers"]["the whole project"]["callers g"] = {"callers": []}
    faults = list(judge.costs(base, new, notes))
    assert notes.many["questions without a clock"] == 1
    assert ("a fault" if faults else "a note" if notes.slowest else "nothing") == (alone if other == "impact Cart.g" else together)
    assert not any(fault.is_measured for fault in faults)  # no second run is asked for it


@pytest.mark.parametrize(
    ("many", "before", "times", "is_told"), [(10, 0.3, 1.16, True), (10, 0.3, 1.14, False), (9, 0.3, 1.4, False), (10, 0.29, 1.4, False)]
)
def test_the_middle_of_all_questions_is_judged(many: int, before: float, times: float, is_told: bool) -> None:
    def side_of(cpu: float) -> dict[str, Any]:
        return {"ran": {}, "answers": {"the whole project": {f"callers f{n}": {"callers": [], "cpu": cpu} for n in range(many)}}}

    faults = list(judge.costs(side_of(before), side_of(before * times), judge.Notes()))
    assert [(fault.where, fault.is_measured) for fault in faults] == [("the middle of all questions", True)] * is_told


def test_the_slowest_question_is_told_and_nothing_leaves_without_a_word(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def record(name: str, seconds: dict[int, float], rows: int = 1, build: float = 1.0) -> str:
        said = {f"callers f{n}": {"callers": [f"a.py:g{m}:Function" for m in range(rows)], "cpu": cpu} for n, cpu in seconds.items()}
        record = copy.deepcopy(SIDE) | {"answers": {"the whole project": said}, "updates": {}}
        record["ran"] = {"build": {"end": "ok", "wall": 1.0, "cpu": build, "mib": 100}, "impact and callers": SIDE["ran"]["build"]}
        (tmp_path / name).write_bytes(gzip.compress(json.dumps(record).encode()))
        return str(tmp_path / name)

    base, new = record("base", dict.fromkeys(range(40), 0.5)), record("new", {n: 2.4 if n == 17 else 2.0 for n in range(40)}, 3, 20.0)
    quick = record("quick", dict.fromkeys(range(40), 0.5))
    monkeypatch.setattr(sys, "argv", ["judge", base, new, "--all", str(tmp_path / "all"), "--again", base, quick])
    assert judge.main() == 0
    printed = capsys.readouterr().out
    assert "callers f17 | 0.5 -> 2.4 s" in printed and "slow or large in one of two runs only: 2" in printed
    assert (tmp_path / "all").read_text().count(
        "only told"
    ) == 42  # the forty questions, the middle of them, and the build that was slow once


def test_one_commit_that_needs_a_whole_build_on_both_sides_is_no_fault() -> None:
    both = copy.deepcopy(SIDE)
    both["updates"][judge.ONE] = {"mode": "full"}
    assert judge.judged(both, copy.deepcopy(both))[0] == []


@pytest.mark.parametrize("mode", ["incremental", "full"])
def test_what_one_commit_costs_begins_with_the_graph_of_the_one_before_and_no_other(
    git_repo: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """A review and a ``pr`` keep the graphs of both sides: the next one would find its answer ready, and look as if it cost nothing. The update, these
    two and the review with nothing run side by side: one after the other, the largest projects took longer than a job may."""
    made = git_repo("shop")
    files = [("shop.py", "price = 1\n"), ("shop.py", "price = 2\n"), ("notes.txt", "no code\n")]
    before, commit, pinned = [(made.write(*file), made.commit(f"commit {n}"))[1] for n, file in enumerate(files)]
    one = side.Side({"name": "shop", "language": "python", "sha": pinned}, tmp_path, {}, None, tmp_path)
    one.repo = made.path
    seen, without_a_graph, finds_it = [], set(), set()
    warm, cold = f"{commit[:12]}, {judge.ONE}", f"{commit[:12]}, one of the last"
    side_by_side, meets = {f"{judge.ONE}: before", f"{warm}: build", f"{cold}: review"}, threading.Barrier(3)

    def graph_of(sha: str) -> dict[str, Any]:
        return {"links": {f"CALLS\tshop.py\t{sha}": [0.9, [1], "a"]}, "nodes": {}}

    def run(name: str, *args: str, tree: Path | None = None) -> str:
        if args[0].endswith("ask.py"):
            Path(args[3]).write_text(json.dumps(graph_of(Path(args[1]).read_text()) if args[4] == "graph" else {}))
            return ""
        if name in side_by_side:
            meets.wait(10)
        repo = Path(args[args.index("--repo") + 1])
        state, now = repo / ".code-intel", one.git("rev-parse", "HEAD", at=repo).strip()
        seen.append((name, now, sorted(path.name for path in state.iterdir()) if state.exists() else []))
        if args[2] == "build":
            graph = Path(args[args.index("--db") + 1])
            graph.parent.mkdir(exist_ok=True)
            graph.write_text(now)
            return json.dumps({"mode": mode if "--incremental" in args else "full"})
        without_a_graph.update({name} if "--no-cache" in args else ())
        finds_it.update({name} if str(state / "graph.db") in args else ())
        state.mkdir(exist_ok=True)
        (state / f"by {args[2]}").touch()
        return json.dumps({"findings": [{"rule": "broken-call", "symbol": "pay", "severity": "error", "path": "shop.py", "line": 1}]})

    monkeypatch.setattr(one, "run", run)
    monkeypatch.setattr(one, "fetch", lambda: None)
    out = one.all()
    assert [step for step in seen if step[0].startswith(judge.ONE)] == [
        (f"{judge.ONE}, whole: build", commit, []),
        (f"{judge.ONE}: before", before, []),
        (f"{judge.ONE}: update", commit, []),
    ]
    assert [step for step in seen if step[0].startswith(warm)] == [
        (f"{warm}: build", before, []),
        (f"{warm}: review", commit, ["graph.db"]),
        (f"{warm}: {judge.HANDED}", commit, ["graph.db"]),
        (f"{warm}: pr", commit, ["graph.db"]),
    ]
    assert without_a_graph == {f"{cold}: review", f"{cold}: review, for a person"}
    assert finds_it == {f"{warm}: pr"}  # it looks below the folder it is started in, and that is another one
    assert out["updates"][judge.ONE] == {"mode": mode, "gone": [], "new": [], "says something else": [], "symbols": []}
    # merged code compiles, so an error that a warm answer tells is false, too
    told = {fault.where.rpartition(": ")[0] for fault in judge.certain({"answers": {}}, out, {}, judge.Notes())}
    assert told == {
        f"{warm}: review",
        f"{warm}: {judge.HANDED}",
        f"{warm}: pr",
        *(f"{cold}: {command}" for command in ("diff-impact", "pr", "review")),
    }
    assert out["texts"][f"{commit[:12]}:shop.py:1"] == "price = 2"


def test_both_versions_are_asked_where_the_links_moved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Python: 459 tests of a function that a class holds in a field became one. No link was lost that was not another one now, and a draw from all
    symbols of the project had asked for the tests of none of the four."""
    others = {f"CALLS\ta.py:f{n}:Function\ta.py:g{n}:Function": [1.0, [n], "a"] for n in range(500)}
    holder, held, field, page = "f.py:DateTime:Class", "u.py:from_time:Function", "f.py:DateTime.FUNCS:Field", "endpoint:GET:/users"
    before = others | {f"REFERENCES\t{holder}\t{held}": [1.0, [7], "a"]}
    after = others | {f"REFERENCES\t{field}\t{held}": [1.0, [7], "a"], f"HANDLES\t{page}\t{held}": [1.0, [7], "a"]}
    ends = {end for link in before | after for end in link.split("\t")[1:]}
    nodes = {each: ["Endpoint" if each == page else each.rpartition(":")[2], 1, 2, "a", None] for each in sorted(ends)}
    was, now = ({"links": links, "nodes": nodes, "nowhere": []} for links in (before, after))
    present = tmp_path / "present"

    def of(name: str, **how: Any) -> dict[str, Any]:
        """A row of ``tests-for --json`` as the command itself makes it: its file stands under another word than in all other answers."""
        node = NodeInfo(f"t.py:{name}:Function", name, "Function", "t.py", 3, 5, True)
        return SelectedTest(node, 0.9, **{"reason": "calls", **how}).as_dict()

    def told(
        tests: list[dict[str, Any]],
        tests_now: list[dict[str, Any]],
        *,
        fails: str = "",
        says: tuple[str, ...] = (),
        now: dict[str, Any] = now,
    ) -> tuple[list[str], set[str], set[tuple[str, str]]]:
        """The steps, the questions, and what speaks against the new version."""
        with tempfile.TemporaryDirectory(dir=tmp_path) as work:
            one = side.Side({"name": "shop", "language": "python"}, tmp_path, {"graph": was}, present, Path(work))

            def run(name: str, *args: str, tree: Path | None = None) -> str | None:
                one.ran[name] = {"end": "crash" if name == fails else "ok", "wall": 1.0, "cpu": 1.0, "mib": 9, "why": "it fails"}
                one.ran[name] |= {"by": judge.PRESENT} if tree == present else {}
                one.ran[name] |= {"complaints": ["a.py could not be read"]} if name in says else {}
                if args[0].endswith("ask.py"):
                    said = {"tests": tests if tree == present else tests_now}
                    Path(args[3]).write_text(json.dumps({" ".join(each): said for each in json.loads(Path(args[5]).read_text())}))
                return None if name == fails else json.dumps({"mode": "full"})

            monkeypatch.setattr(one, "run", run)
            out: dict[str, Any] = {"graph": now, "answers": {}, "texts": {}, "updates": {}}
            one.where_it_moved(out)
        asked_well = {judge.QUESTIONS: {"end": "ok", "wall": 1.0, "cpu": 1.0, "mib": 9}}
        faults = judge.judged({"ran": asked_well, "graph": was, "answers": {}, "updates": {}}, out | {"ran": asked_well | one.ran})[0]
        found = {(f.what, f.where) for f in faults if "tests-for" in f.where or judge.MOVED in f.where}
        return list(one.ran), {*out.get("moved", {}).get("new", {})}, found

    test, other = of("test_it"), of("test_other")
    moved = (holder, held, field, page)
    steps, asked, found = told([test], [])
    assert {each for each in asked if each.startswith("tests-for")} == {
        f"tests-for {each}" for each in moved
    }  # none of the thousand others
    assert {each for each in asked if each.startswith("where")} == {
        f"where {name}" for name in ("DateTime", "Date", "from_time", "from", "FUNCS")
    }
    assert found == {("answer", f"tests-for {each}: {what}") for each in moved for what in (test["id"], "t.py:3")}
    for less in (of("test_it", may=True), of("test_it", reason="name")):
        assert told([test, other], [other, less])[2] == {("said otherwise", f"tests-for {each}: {test['id']}") for each in moved}
        assert told([less, other], [other, test])[2] == set()  # surer than before
    assert told([of("test_it", reason="name")], [of("test_it", may=True)])[2] == set()  # that is surer, too
    build, ask, asks_itself = steps
    assert not any(spread.kind(step) for step in steps)  # the present version builds there, and that is no build of the new one
    assert told([test], [test], says=(build, ask, asks_itself))[2] == set()
    assert told([test], [test], says=(asks_itself,))[2] == {("complaint", asks_itself)}
    assert told([test], [], fails=asks_itself)[2] == {("ended", asks_itself)}
    assert told([test], [], fails=build)[2] == told([test], [], fails=ask)[2] == set()  # that is held against nobody here
    assert told([test], [], now=was) == ([], set(), set())


def test_the_questions_that_one_side_alone_is_asked_run_beside_nothing_that_is_timed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The present version has no such step: beside the others it made the new one look slower wherever links had moved."""
    one = side.Side({"name": "shop", "language": "python", "repos": []}, tmp_path, {}, None, tmp_path)
    is_asked, seen = threading.Event(), []
    monkeypatch.setattr(one, "fetch", lambda: None)
    monkeypatch.setattr(one, "build", lambda *args: "full")
    monkeypatch.setattr(one, "read", lambda *args: {"links": {}, "nodes": {}})
    monkeypatch.setattr(one, "whole", lambda out: seen.append(is_asked.wait(0.2)))
    monkeypatch.setattr(one, "where_it_moved", lambda out: is_asked.set())
    one.all()
    assert (seen, is_asked.is_set()) == ([False], True)


@pytest.mark.parametrize(
    ("step", "complained", "is_told"),
    [
        (f"{judge.OVER}: update", "build", False),
        (f"{judge.OVER}: update", f"{judge.OVER}: before", False),
        (f"{judge.OVER}: update", judge.MOVED_BEFORE, True),
        (judge.MOVED_NOW, judge.MOVED_BEFORE, False),
        (judge.MOVED_NOW, f"{judge.OVER}: before", True),
        ("impact and callers", "build", True),
    ],
)
def test_a_complaint_is_known_where_the_present_version_did_the_like(step: str, complained: str, is_told: bool) -> None:
    """What it said of another step excuses nothing: only one step asks ``tests-for``, and nobody else would tell of it."""
    base, new = copy.deepcopy(SIDE), copy.deepcopy(SIDE)
    said = SIDE["ran"]["build"] | {"complaints": ["a.py could not be read"]}
    if complained in base["ran"]:
        base["ran"][complained] = new["ran"][complained] = said
    else:
        new["ran"][complained] = said | {"by": judge.PRESENT}
    new["ran"][step] = said
    assert {(f.what, f.where) for f in judge.complaints(base, new)} == ({("complaint", step)} if is_told else set())


def test_what_a_command_costs_is_told_in_whole_builds() -> None:
    steps = {"build": 10.0, "a, one of the last: build": 14.0, "a, one of the last: pr": 24.0, f"{judge.ONE}: before": 12.0}
    steps |= {
        f"{judge.ONE}: update": 6.0,
        f"a, {judge.ONE}: review": 3.0,
        f"a, {judge.ONE}: pr": 4.2,
    }
    record = {"ran": {step: {"end": "ok", "cpu": cpu} for step, cpu in steps.items()}}
    quick = copy.deepcopy(record)
    quick["ran"][f"{judge.ONE}: update"]["cpu"] = 1.2
    quick["ran"][f"a, {judge.ONE}: pr"]["end"] = "crash"
    builds = [spread.in_builds(record), spread.in_builds(quick)]
    assert spread.costs([{"language": "go", "builds": builds}, {"language": "go", "builds": []}])[1:] == [
        "go, present (1) | 0.50 | - | - | 0.25 | - | 0.35 | 2.00",
        "go, new (1) | 0.10 | - | - | 0.25 | - | - | 2.00",
    ]


def test_both_programs_have_the_same_words() -> None:
    assert (judge.OVER, judge.NONE) == (side.OVER, side.NONE)


def test_seconds_are_measured_again_whatever_else_there_is(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    slow = copy.deepcopy(SIDE)
    slow["ran"]["build"]["cpu"] = 40.0
    slow["graph"]["links"] = {}
    for name, made in (("base", SIDE), ("new", slow)):
        (tmp_path / name).write_bytes(gzip.compress(json.dumps(made).encode()))
    both = [str(tmp_path / "base"), str(tmp_path / "new")]
    for again, ends in (([], 3), (["--again", *both], 1), (["--again", both[0], both[0]], 1)):
        monkeypatch.setattr(sys, "argv", ["judge", *both, *again])
        assert judge.main() == ends


def test_the_second_run_is_of_what_was_slow_and_clears_only_what_it_measured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A command that was slow and then crashes in the second run was taken for one that is slow by chance."""
    ok = SIDE["ran"]["build"]
    base = copy.deepcopy(SIDE)
    base["ran"] |= {"one: review": dict(ok), "one: pr": dict(ok)}
    slow = copy.deepcopy(base)
    for name in ("one: review", "impact and callers"):
        slow["ran"][name]["cpu"] = 40.0
    first, second = (
        {"ran": {"one: review": ok, "impact and callers": ok}, "answers": {}},
        {"one: review": ok | {"end": "crash"}, "impact and callers": ok},
    )
    sides = {"base": base, "new": slow, "again": base | first, "quick": base | first, "crash": base | first | {"ran": second}}
    for name, record in sides.items():
        (tmp_path / name).write_bytes(gzip.compress(json.dumps(record).encode()))
    both, steps = [str(tmp_path / "base"), str(tmp_path / "new")], tmp_path / "slow"
    for again, ends in (([], 3), (["again", "quick"], 0), (["again", "crash"], 1)):
        more = ["--again", *(str(tmp_path / each) for each in again)] if again else ["--slow", str(steps)]
        monkeypatch.setattr(sys, "argv", ["judge", *both, *more])
        assert judge.main() == ends, again
    assert json.loads(steps.read_text()) == {"shop": ["impact and callers", "one: review"]}


def test_a_second_run_makes_the_slow_steps_and_the_builds_they_stand_on(
    git_repo: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The whole project was measured once more for one command: half an hour for sympy, an hour for deno."""
    made = git_repo("shop")
    shas = [(made.write("shop.py", f"price = {n}\n"), made.commit(f"commit {n}"))[1] for n in range(4)]
    pinned, before = f"{shas[3][:12]}, one of the last", f"{shas[2][:12]}, one of the last"
    warm, over, one_whole = f"{shas[3][:12]}, {judge.ONE}", "the last 2 commits", f"{judge.ONE}, whole"

    def ran(only: set[str] | None, than: dict[str, Any]) -> list[str]:
        with tempfile.TemporaryDirectory(dir=tmp_path) as work:
            one = side.Side({"name": "shop", "language": "python", "sha": shas[3]}, tmp_path, than, None, Path(work), only)
            one.repo, asks_git, steps = made.path, one.git, []

            def checkout(name: str, _: str) -> Path:  # no command runs, so nothing has to lie there
                (at := Path(work) / re.sub(r"\W+", "-", name)).mkdir()
                return at

            def run(name: str, *args: str, tree: Path | None = None) -> str:
                steps.append(name)
                if args[0].endswith("ask.py"):
                    Path(args[3]).write_text(json.dumps({"links": {}, "nodes": {}} if args[4] == "graph" else {}))
                elif args[2] == "build":
                    (Path(args[args.index("--repo") + 1]) / ".code-intel").mkdir(exist_ok=True)
                return json.dumps({"mode": "incremental"})

            monkeypatch.setattr(one, "run", run)
            monkeypatch.setattr(one, "fetch", lambda: None)
            monkeypatch.setattr(one, "checkout", checkout)
            monkeypatch.setattr(one, "git", lambda *args, at=None: "" if args[0] == "checkout" else asks_git(*args))
            one.all()
            assert len(steps) == len(set(steps))
            return steps

    first = set(ran(None, {}))
    than = {"updates": {over: {}, judge.ONE: {}}}
    stands_on = {
        "build": set(),
        judge.QUESTIONS: {"build"},
        "dead, for a person": {"build", "dead"},
        f"{pinned}: review": set(),
        # it finds what the ``pr`` before it kept: without that one both sides built it again, and a version that keeps nothing looked as fast
        f"{pinned}: pr, for a person": {"build", *(f"{pinned}: {each}" for each in ("diff-impact", "diff-impact, for a person", "pr"))},
        f"{before}: pr": {f"{before}: build", f"{before}: diff-impact"},
        f"{over}: update": {f"{over}: before"},
        f"{over}: read": {f"{over}: before", f"{over}: update"},
        f"{judge.ONE}: update": {f"{judge.ONE}: before"},
        f"{warm}: pr": {f"{warm}: build"},
    }
    assert first >= stands_on.keys() and f"{one_whole}: build" not in first  # the pinned commit is the one that is asked about
    for step in first:
        steps = ran({step}, than)
        assert step in steps and (step not in stands_on or (steps[-1], set(steps[:-1])) == (step, stands_on[step])), step


@pytest.mark.parametrize(
    ("does", "ends"), [("print('said')", "ok"), ("import sys; sys.exit(3)", "crash"), ("import time; time.sleep(60)", "no end")]
)
def test_a_command_is_measured_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, does: str, ends: str) -> None:
    """On Linux a program begins with the largest memory of the process that starts it: "dead" had 477 MiB for the size of a record that was read."""
    monkeypatch.setattr(side, "OF_WHAT_IS_MADE", 1)
    held = bytearray(400 * 2**20)
    held[::4096] = b"x" * len(held[::4096])
    one = side.Side({"name": "shop: a kind", "language": "python", "made": True}, tmp_path, {}, None, tmp_path)
    said = one.run("a command", "-c", does)
    took = one.ran["a command"]
    assert (took["end"], said) == (ends, "said\n" if ends == "ok" else None) and took["mib"] < 100 and took["wall"] < 20
    one.run("of the present version", "-c", "pass", tree=tmp_path / "present")
    assert "by" not in took and one.ran["of the present version"]["by"] == judge.PRESENT


@pytest.mark.parametrize("back", [0, 5], ids=["the pinned commit", "one before it"])
def test_a_commit_that_is_named_leaves_the_history_of_the_pinned_one_whole(tmp_path: Path, back: int) -> None:
    """It was fetched last, with its parent alone: git took the history to end there, and the update over 20 commits went over 5."""
    there, work = tmp_path / "there", tmp_path / "work"
    work.mkdir()
    made = "".join(
        f"commit refs/heads/main\ncommitter a <a@example.com> {n} +0000\ndata 0\nM 644 inline a.py\ndata 2\n{n % 10}\n\n"
        for n in range(1, 31)
    )
    subprocess.run(["git", "init", "-q", "--bare", str(there)], check=True)
    subprocess.run(["git", "-C", str(there), "fast-import", "--quiet"], input=made, text=True, check=True)
    of = subprocess.run(["git", "-C", str(there), "rev-list", "main"], capture_output=True, text=True, check=True).stdout.split()
    project = {
        "name": "shop",
        "language": "python",
        "url": f"file://{there}",
        "sha": of[0],
        "commits": [{"sha": of[back], "why": "it is named"}],
    }
    one = side.Side(project, tmp_path, {}, None, work)
    one.fetch()
    assert one.git("rev-list", "HEAD").split() == of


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


@pytest.mark.parametrize(
    ("case", "times", "named", "is_told"),
    [
        ("each a little slower", [1.06] * 8, "", True),
        ("two are far slower", [1.4, 1.4] + [1.0] * 6, "", False),
        ("too few of them", [1.3] * 7, "", False),
        ("as far as chance goes", [1.04] * 8, "", False),
        ("the change says why", [1.06] * 8, "go | spread | build | *middle* | 1", False),
        ("it says so of another work", [1.06] * 8, "go | spread | review | *middle* | 1", True),
    ],
)
def test_what_is_a_little_slower_in_every_project_is_told(case: str, times: list[float], named: str, is_told: bool) -> None:
    """A group made each update of TypeScript 18 of 100 slower and each build 5, and every project alone was green."""
    records = [
        {"language": "go", "project": f"p{n}", "took": {"build": each}, "named": [named] if named else []} for n, each in enumerate(times)
    ]
    faults, said = spread.judged([*records, {"language": "rust", "project": "r", "took": {"build": 3.0}, "named": []}])
    assert [fault.where for fault in faults] == ["go, build"] * is_told, case
    assert len(said) == 2 and said[1].endswith("(too few to judge)")


def test_seconds_are_compared_where_both_sides_do_the_same_work() -> None:
    def side_of(**cpu: float) -> dict[str, Any]:
        names = {
            "whole": "build",
            "commit": "0a1: build",
            "old": f"{judge.OVER}: update",
            "person": "0a1: pr, for a person",
            "small": "0a2: pr",
        }
        return {"ran": {names[key]: {"end": "ok", "cpu": each} for key, each in cpu.items()}}

    base, new = side_of(whole=10, commit=10, old=10, person=10, small=1), side_of(whole=11, commit=13, old=90, person=12, small=9)
    assert spread.of("shop", base, new) == {"build": pytest.approx(1.2), "review": 1.2}


def test_one_kind_of_code_alone_has_no_seconds_and_a_run_without_any_is_not_good(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    record = {"project": "hard-python: names", "ran": {"build": {"end": "ok", "cpu": 9.0}}}
    (tmp_path / "side.json.gz").write_bytes(gzip.compress(json.dumps([record]).encode()))
    assert spread.main(["--of", record["project"], *[str(tmp_path / "side.json.gz")] * 2, "--named"]) == 0
    said = json.loads(capsys.readouterr().out)
    assert (said["language"], said["took"]) == ("python", {})
    for ends in (1, 0):  # nothing there, and the record of that project
        assert spread.main([str(tmp_path)]) == ends
        assert capsys.readouterr().out.startswith("-- no project" if ends else "== a group: 0 against it")
        (tmp_path / "seconds-hard-python, names-a group").mkdir(exist_ok=True)
        (tmp_path / "seconds-hard-python, names-a group" / "seconds.json").write_text(json.dumps(said))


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
