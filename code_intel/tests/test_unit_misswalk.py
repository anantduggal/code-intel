"""eval/review/unit_misswalk.py: the first stage at which a unit review lost each gold it missed, model-free."""

from __future__ import annotations

import json

import pytest

from eval.review import unit_misswalk as uw

GOLD = {"id": "g", "path": "shop/cart.py", "start": 40, "end": 42}


def answer(*, raised=(), gate="kept", verified=True, final=(), verdict="bug"):
    """One draw's review JSON in the review's own shape: unit u1 (shop/cart.py lines 30-60) raised *raised*,
    grounding gave each *gate*, the verify call kept each when *verified*, and *final* is the ranked issues' lines."""
    issues = [{"path": "shop/cart.py", "line": n, "what": "x"} for n in raised]
    outcome = "confirmed" if verified else "dropped"
    unit = {
        "id": "u1",
        "kind": "function",
        "path": "shop/cart.py",
        "span": [30, 60],
        "tokens": 900,
        "verdict": verdict,
        "issues": issues,
        "verify": [i | {"outcome": outcome, "kept": verified} for i in issues],
        "seconds": 4.2,
    }
    return {
        "issues": [{"path": "shop/cart.py", "line": n} for n in final],
        "stats": {"units": [unit], "pre_gate_issues": [i | {"gate": gate} for i in issues], "unit_review": {"units": 1}},
    }


@pytest.mark.parametrize(
    ("draw", "unit", "stage"),
    [
        (answer(), None, "not-in-unit"),
        (answer(), "u9", "unit-skipped"),  # the coverage names a unit the review never asked about
        (answer(verdict="no bug"), "u1", "unit-no-bug"),
        (answer(raised=[90]), "u1", "unit-other-line"),
        (answer(raised=[41], gate="not grounded: not on or near a changed line"), "u1", "grounding"),
        (answer(raised=[41], verified=False), "u1", "verify"),
        (answer(raised=[41]), "u1", "merged-away"),
        (answer(raised=[41], final=[1, 2, 3, 4, 5, 41]), "u1", "ranked-out"),
        (answer(raised=[50], final=[50]), "u1", "kept"),  # 8 lines past the span: inside the scorer's 10
    ],
)
def test_each_miss_gets_the_first_stage_that_lost_it(draw, unit, stage):
    (row,) = uw.walk(draw, {"g": {"unit": unit}}, [GOLD])
    assert (row["where"], row["unit"], row["read"], row["id"], row["unit_from"]) == (stage, unit, None, "g", "coverage")


def test_the_location_window_and_the_top_are_the_scorers():
    span = uw.gold_span(GOLD)
    assert uw.at({"path": "./shop/cart.py", "line": 30}, span, 10) and not uw.at({"path": "shop/cart.py", "line": 29}, span, 10)
    assert not uw.at({"path": "shop/other.py", "line": 41}, span, 10) and not uw.at({"path": "shop/cart.py"}, span, 10)
    draw = answer(raised=[41], final=[1, 41])
    assert uw.walk(draw, {"g": {"unit": "u1"}}, [GOLD], top=1)[0]["where"] == "ranked-out"
    assert uw.walk(draw, {"g": {"unit": "u1"}}, [GOLD], top=2)[0]["where"] == "kept"


def test_a_finding_in_a_shown_caller_is_verified_among_the_unplaced_records():
    """The gold sits in a caller the unit showed, outside every unit's span: the review keeps that finding's verify
    record apart, and the walk still finds it."""
    gold = {"id": "g", "path": "shop/api.py", "line": 7}
    draw = answer()
    draw["stats"]["units"][0]["issues"] = [{"path": "shop/api.py", "line": 7, "what": "x"}]
    draw["stats"]["pre_gate_issues"] = [{"path": "shop/api.py", "line": 7, "gate": "kept"}]
    draw["stats"]["unit_review_unplaced_verify"] = [{"path": "shop/api.py", "line": 7, "outcome": "dropped", "kept": False}]
    assert uw.walk(draw, {"g": {"unit": "u1"}}, [gold])[0]["where"] == "verify"


def test_without_a_coverage_row_the_unit_whose_span_holds_the_gold_is_used():
    rows = uw.walk(answer(verdict="no bug"), {}, [GOLD, {"id": "h", "path": "shop/cart.py", "line": 61}])
    assert [(r["where"], r["unit"], r["unit_from"]) for r in rows] == [("unit-no-bug", "u1", "span"), ("not-in-unit", None, None)]


def test_units_may_come_as_a_list_or_by_id():
    by_id = {"stats": {"units": {"u1": {"issues": []}}}}
    assert uw.unit_records(by_id) == {"u1": {"issues": []}} and uw.unit_records({}) == {}


def test_codex_events_say_whether_the_model_read_the_gold_itself():
    events = [
        json.dumps({"type": "item.completed", "item": {"type": "command_execution", "command": "bash -lc 'sed -n 30,60p shop/cart.py'"}}),
        json.dumps({"type": "item.completed", "item": {"type": "command_execution", "command": ["bash", "-lc", "cat shop/api.py"]}}),
        json.dumps({"type": "item.completed", "item": {"type": "mcp_tool_call", "arguments": {"path": "shop/util.py", "line": 3}}}),
        json.dumps({"type": "item.completed", "item": {"type": "command_execution", "command": "rg -n total /work/shop/max.py"}}),
        "not json",
    ]
    commands = uw.reads(events)
    assert len(commands) == 4
    assert uw.read_level(commands, ("shop/cart.py", 40, 42)) == "lines"  # the sed range covers it
    assert uw.read_level(commands, ("shop/cart.py", 70, 72)) == "file"  # the file, not those lines
    assert uw.read_level(commands, ("shop/api.py", 500, 501)) == "lines"  # the whole file was printed
    assert uw.read_level(commands, ("shop/util.py", 3, 3)) == "file"  # a tool call named it
    assert uw.read_level(commands, ("x.py", 1, 1)) == "none"  # max.py is another file
    (row,) = uw.walk(answer(verdict="no bug"), {"g": {"unit": "u1"}}, [GOLD], commands)
    assert (row["where"], row["read"]) == ("unit-no-bug", "lines")


def test_the_command_line_writes_one_row_per_gold_and_prints_the_counts(tmp_path, capsys):
    (tmp_path / "a.json").write_text(json.dumps(answer(raised=[90])))
    cov = [
        {"gold_id": "g", "unit": "u1", "part": "body", "class": "unit", "units_holding": 1, "builder": "dump"},
        {"gold_id": "h", "unit": None, "part": None, "class": "neither", "units_holding": 0, "builder": "dump"},
    ]
    (tmp_path / "cov.jsonl").write_text("".join(json.dumps(r) + "\n" for r in cov))
    other = {"id": "h", "path": "shop/api.py", "line": 7}
    (tmp_path / "gold.jsonl").write_text(json.dumps(GOLD) + "\n" + json.dumps(other) + "\n")
    (tmp_path / "ev").mkdir()
    (tmp_path / "ev" / "1-1.jsonl").write_text(json.dumps({"item": {"type": "command_execution", "command": "nl -ba shop/api.py"}}) + "\n")
    p = {k: str(tmp_path / k) for k in ("a.json", "cov.jsonl", "gold.jsonl", "ev", "w.jsonl")}
    argv = ["--answer", p["a.json"], "--coverage", p["cov.jsonl"], "--gold", p["gold.jsonl"], "--events", p["ev"], "--out", p["w.jsonl"]]
    assert uw.main(argv) == 0
    rows = [json.loads(line) for line in (tmp_path / "w.jsonl").read_text().splitlines()]
    assert [(r["id"], r["where"], r["read"], r["part"], r["class"]) for r in rows] == [
        ("g", "unit-other-line", "none", "body", "unit"),
        ("h", "not-in-unit", "lines", None, "neither"),
    ]
    counts = json.loads(capsys.readouterr().out)
    assert counts["unit-other-line"] == 1 and counts["not-in-unit"] == 1 and sum(counts.values()) == 2


def test_coverage_rows_from_the_stand_in_builder_are_refused():
    """Their unit ids match no unit of the review, so every gold item would read as a skipped unit."""
    with pytest.raises(ValueError, match="stand-in"):
        uw.coverage_rows([{"gold_id": "g", "unit": "stand-in:3", "builder": "stand-in"}])
    assert uw.coverage_rows([{"id": "g", "unit": "u1"}]) == {"g": {"id": "g", "unit": "u1"}}


def test_coverage_built_with_the_other_graph_setting_is_refused():
    """Unit ids match either way, but a gold in a caller is shown only with the graph: mixing the two would read it
    as not-in-unit."""
    draw = answer(verdict="no bug")
    draw["stats"]["unit_review"]["graph"] = True
    off = {"g": {"gold_id": "g", "unit": "u1", "builder": "review-units graph=False"}}
    with pytest.raises(ValueError, match="graph"):
        uw.walk(draw, off, [GOLD])
    on = {"g": {"gold_id": "g", "unit": "u1", "builder": "review-units graph=True"}}
    assert uw.walk(draw, on, [GOLD])[0]["where"] == "unit-no-bug"
