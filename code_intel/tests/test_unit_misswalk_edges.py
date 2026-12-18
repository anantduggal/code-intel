"""eval/review/unit_misswalk.py at the edges of what a unit review writes.

Each spec was a strict xfail first: a gold the walk filed under the wrong first loss, or a read it credited that the
model never saw. Its premise comes from the review's own code, named in the test. The guards pin what the fix keeps.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from code_intel.review import issues as review_issues
from code_intel.review.linemap import parse_unified
from eval.review import unit_misswalk as uw

CART = "shop/cart.py"
GOLD = {"id": "g", "path": CART, "start": 40, "end": 42}


def unit(uid, path, span, *, raised=(), verify=()):
    """One ``stats.units`` record as ``unit_pass._fold`` and ``unit_pass.record`` write it."""
    found = [{"path": p, "line": n, "what": "x"} for p, n in raised]
    return {
        "id": uid,
        "kind": "function",
        "path": path,
        "span": list(span),
        "tokens": 500,
        "verdict": "bug" if found else "no bug",
        "issues": found,
        "verify": list(verify),
        "seconds": 1.0,
    }


def checked(path, line, *, kept=True, at_base=""):
    """One verify record as ``unit_pass._judge`` writes it."""
    said = "no" if kept else "yes"
    outcome = "confirmed" if kept else "dropped"
    return {
        "path": path,
        "line": line,
        "outcome": outcome,
        "kept": kept,
        "at_base": at_base,
        "answer": {"wrong_at_this_commit": said, "proof": "", "at_base": at_base},
    }


def draw(units, *, gated=(), final=(), pre_existing=(), graph=True, unplaced=()):
    """One draw's review JSON: ``Answer.to_dict`` with the unit review's stats. *gated*: ``(path, line, gate)``."""
    stats = {
        "units": units,
        "pre_gate_issues": [{"path": p, "line": n, "gate": g} for p, n, g in gated],
        "unit_review": {"graph": graph, "units": len(units)},
    }
    if unplaced:
        stats["unit_review_unplaced_verify"] = list(unplaced)
    return {
        "issues": [{"path": p, "line": n} for p, n in final],
        "pre_existing": [{"path": p, "line": n} for p, n in pre_existing],
        "dropped": {},
        "notes": [],
        "stats": stats,
    }


def where(answer, unit_id, gold=GOLD):
    (row,) = uw.walk(answer, {gold["id"]: {"gold_id": gold["id"], "unit": unit_id}}, [gold])
    return row["where"]


# -- the unit the coverage names is not the unit that raised it, or the unit its verify record is filed under ------


def test_a_gold_another_unit_raised_is_not_read_as_no_bug():
    """A coverage row names ONE unit per gold: the smallest view among the units that show it at its best part. A caller
    unit (u2) that shows cart.py 30-60 as a callee raised the bug there. It was grounded, verified, and kept first,
    so the scorer or its judge decided. The walk reads only u1's issues and says the model raised nothing."""
    u1 = unit("u1", CART, (30, 60), verify=[checked(CART, 41)])  # its diff holds 41: unit_pass._unit_of files it here
    u2 = unit("u2", "shop/api.py", (1, 20), raised=[(CART, 41)])
    answer = draw([u1, u2], gated=[(CART, 41, "kept")], final=[(CART, 41)])
    assert where(answer, "u1") == "kept"


def test_a_gold_no_unit_raised_stays_unit_no_bug_or_other_line():
    """Guard: when no unit raised at its lines, the unit stage keeps the loss, whatever another unit raised elsewhere."""
    u1 = unit("u1", CART, (30, 60))
    u2 = unit("u2", "shop/api.py", (1, 20), raised=[("shop/api.py", 5)])
    answer = draw([u1, u2], gated=[("shop/api.py", 5, "kept")], final=[("shop/api.py", 5)])
    assert where(answer, "u1") == "unit-no-bug"
    u1["issues"] = [{"path": CART, "line": 90, "what": "x"}]
    assert where(answer, "u1") == "unit-other-line"


def test_a_verify_drop_filed_under_another_unit_is_read_as_verify():
    """The gold is in an unchanged helper (util.py 100-110). u1 shows it as a callee (util.py 95-130) and u2 as a
    caller (util.py 100-120). The coverage row names u1: callee comes before caller in its part order (diff, body,
    callee, caller, test, linked). But unit_pass._unit_of files the verify record under u2: both are neighbour spans
    (tier 2), and the narrowest wins. u1 raised it, grounding kept it, the verify call dropped it, so the first loss
    is verify, not merged-away."""
    gold = {"id": "g", "path": "shop/util.py", "start": 100, "end": 110}
    u1 = unit("u1", CART, (30, 60), raised=[("shop/util.py", 105)])
    u2 = unit("u2", "shop/api.py", (1, 20), verify=[checked("shop/util.py", 105, kept=False)])
    answer = draw([u1, u2], gated=[("shop/util.py", 105, "kept")])
    assert where(answer, "u1", gold) == "verify"


# -- kept by the verify call or by grounding, but moved to the bugs already there ------------------------------------


@pytest.mark.parametrize(
    "verify",
    [
        # cli._unit_answer: a kept finding whose verify answer says the base had it (at_base "yes") goes to
        # result.pre_existing, never to result.issues
        [checked(CART, 41, at_base="yes")],
        # issues._ranked: a claim grounding graded pre-existing goes to pre_existing before the verify calls, which
        # are asked about result.issues only, so it has no verify record
        [],
    ],
    ids=["verify-at-base", "grounding-graded"],
)
def test_a_finding_moved_to_the_bugs_already_there_is_not_merged_away(verify):
    u1 = unit("u1", CART, (30, 60), raised=[(CART, 41)], verify=verify)
    answer = draw([u1], gated=[(CART, 41, "kept")], pre_existing=[(CART, 41)])
    assert where(answer, "u1") != "merged-away"


def test_a_finding_folded_into_another_stays_merged_away():
    """Guard: verified, not among the issues, not among the bugs already there: folded into another issue."""
    u1 = unit("u1", CART, (30, 60), raised=[(CART, 41)], verify=[checked(CART, 41)])
    answer = draw([u1], gated=[(CART, 41, "kept")], final=[(CART, 90)])
    assert where(answer, "u1") == "merged-away"


# -- the no-graph arm: its grounding writes no gate records --------------------------------------------------------

_DIFF = """diff --git a/shop/cart.py b/shop/cart.py
--- a/shop/cart.py
+++ b/shop/cart.py
@@ -10,1 +10,1 @@
-    a = 1
+    a = 2
"""


def test_premise_the_no_graph_answer_drops_off_diff_claims_and_records_no_gate():
    """Guard on the review (issues._plain_answer, the --units --no-graph arm): a claim far from the diff is dropped
    and counted, and stats.pre_gate_issues is never written."""
    report: Any = SimpleNamespace(notes=[], stats={}, context=None)  # the fields the no-graph answer reads
    claim = {"path": CART, "line": 41, "what": "x", "severity": "major", "confidence": 8}
    out = review_issues.answer(report, [claim], model="m", plain=True, diff=parse_unified(_DIFF))
    assert out.issues == [] and dict(out.dropped) == {"not on or near a changed line": 1}
    assert "pre_gate_issues" not in report.stats


def test_the_no_graph_arms_diff_only_drop_is_read_as_grounding():
    """The same draw as the review writes it: no pre_gate_issues, the drop counted and noted. The first loss is the
    no-graph arm's grounding (on or near a changed line), so the two arms' grounding counts compare."""
    u1 = unit("u1", CART, (30, 60), raised=[(CART, 41)])
    answer = draw([u1], graph=False)
    del answer["stats"]["pre_gate_issues"]
    answer["dropped"] = {"not on or near a changed line": 1}
    answer["notes"] = [f"not on the change (diff only): x ({CART}:41)"]
    assert where(answer, "u1") == "grounding"


# -- read: what the model saw of the gold's lines ---------------------------------------------------------------------


def event(command, output="", exit_code=0):
    """One ``codex exec --json`` event of a finished command."""
    item = {
        "type": "command_execution",
        "command": command,
        "aggregated_output": output,
        "exit_code": exit_code,
        "status": "completed" if exit_code == 0 else "failed",
    }
    return json.dumps({"type": "item.completed", "item": item})


def numbered(path, n):
    return "".join(f"{i:6}\t# {path} line {i}\n" for i in range(1, n + 1))


@pytest.mark.parametrize(
    "command",
    [
        "bash -lc 'rg -n total shop/cart.py | cat'",  # cat as a pipe's sink prints rg's rows, not the file
        "bash -lc 'sed -n 1,400p shop/api.py && rg -n total shop/cart.py'",  # the range is api.py's
    ],
    ids=["cat-sink", "other-files-range"],
)
def test_a_command_that_only_searched_the_file_is_a_file_read(command):
    assert uw.read_level(uw.reads([event(command)]), uw.gold_span(GOLD)) == "file"


@pytest.mark.parametrize(
    ("command", "output", "exit_code", "gold"),
    [
        # Codex cuts a long output to a head and a tail before the model sees it (a byte budget split between the
        # two, at most 256 lines): line 1500 of a 3000-line file is never shown
        ("bash -lc 'nl -ba shop/cart.py'", numbered(CART, 3000), 0, {"id": "g", "path": CART, "start": 1500, "end": 1502}),
        ("bash -lc 'cat src/shop/cart.py'", "cat: src/shop/cart.py: No such file or directory\n", 1, GOLD),
    ],
    ids=["codex-cut", "failed"],
)
def test_a_print_the_model_did_not_see_is_not_a_lines_read(command, output, exit_code, gold):
    assert uw.read_level(uw.reads([event(command, output, exit_code)]), uw.gold_span(gold)) != "lines"


@pytest.mark.parametrize(
    ("command", "output", "level"),
    [
        ("bash -lc 'sed -n 30,60p shop/cart.py'", numbered(CART, 31), "lines"),
        ("bash -lc 'nl -ba shop/cart.py'", numbered(CART, 120), "lines"),  # a short file, printed whole and not cut
        ("bash -lc 'cat shop/cart.py | head -n 20'", numbered(CART, 20), "file"),
        ("bash -lc 'rg -n total shop/max.py'", "", "none"),
    ],
)
def test_reads_a_fix_must_keep(command, output, level):
    """Guard: a printed range or a short whole file is a lines read; a print that stops before the gold, or another
    file of the same tail name, is not."""
    assert uw.read_level(uw.reads([event(command, output)]), uw.gold_span(GOLD)) == level


# -- robustness: inputs the walk must survive ------------------------------------------------------------------------


def test_an_events_folder_with_partial_and_odd_lines_is_read(tmp_path):
    """A stream cut mid-line (a killed call), blank lines, a JSON scalar, a command of None: skipped, never a crash."""
    folder = tmp_path / "ev"
    folder.mkdir()
    lines = [
        "",
        "3",
        "null",
        json.dumps({"item": {"type": "command_execution", "command": None}}),
        event("bash -lc 'sed -n 35,45p shop/cart.py'", numbered(CART, 11)),
        '{"type": "item.completed", "item": {"type": "comm',
    ]
    (folder / "001-1.jsonl").write_text("\n".join(lines))
    (folder / "002-1.jsonl").write_text("")
    commands = uw.reads(uw._event_lines(str(folder)))
    assert uw.read_level(commands, uw.gold_span(GOLD)) == "lines"


def test_coverage_rows_as_the_builder_writes_them_are_checked_against_the_review():
    """Guard (the coverage builder writes ``review-units graph=<bool>``): rows of the review's own setting pass; rows of
    the other setting, or of both mixed, are refused."""
    answer = draw([unit("u1", CART, (30, 60))], graph=False)

    def rows(*settings):
        return {f"g{i}": {"gold_id": f"g{i}", "unit": "u1", "builder": f"review-units graph={s}"} for i, s in enumerate(settings)}

    assert uw.walk(answer, rows(False), [GOLD | {"id": "g0"}])[0]["where"] == "unit-no-bug"
    for bad in (rows(True), rows(False, True)):
        with pytest.raises(ValueError, match="graph"):
            uw.walk(answer, bad, [GOLD | {"id": "g0"}])


# -- second pass, on the fixed walk ------------------------------------------------------------------------------------


def test_a_no_graph_gold_with_one_claim_through_grounding_is_not_grounding():
    """The no-graph arm's grounding drops each claim on its own: here the claim at 31 is near a changed line and goes
    on (verified, ranked first), the one at 50 is not and is noted. Both are at the gold (40-42, ten lines either
    side). The graph arm's rule is "every claim at the gold dropped"; the no-graph arm's must be the same."""
    u1 = unit("u1", CART, (30, 60), raised=[(CART, 31), (CART, 50)], verify=[checked(CART, 31)])
    answer = draw([u1], graph=False, final=[(CART, 31)])
    del answer["stats"]["pre_gate_issues"]
    answer["notes"] = [f"not on the change (diff only): x ({CART}:50)"]
    assert where(answer, "u1") == "kept"


@pytest.mark.parametrize(
    ("command", "output", "exit_code"),
    [
        ("bash -lc 'cat shop/cart.py > /tmp/copy.py'", "", 0),  # stdout went to the file: the model saw nothing
        ("bash -lc 'sed -n 30,60p shop/cart.py > /tmp/snip'", "bash: /tmp/snip: Read-only file system\n", 1),
    ],
    ids=["redirect", "failed-redirect"],
)
def test_a_print_redirected_away_is_not_a_lines_read(command, output, exit_code):
    assert uw.read_level(uw.reads([event(command, output, exit_code)]), uw.gold_span(GOLD)) != "lines"


def test_a_missing_file_whose_name_ends_in_the_golds_does_not_fail_its_print():
    """cart.py is missing; art.py printed whole (59 lines, not cut)."""
    out = "cat: cart.py: No such file or directory\n" + "".join(f"l{i}\n" for i in range(1, 60))
    assert uw.read_level(uw.reads([event("bash -lc 'cat cart.py art.py'", out, 1)]), ("art.py", 40, 42)) == "lines"


# -- third pass ----------------------------------------------------------------------------------------------------------


@pytest.mark.xfail(strict=True, reason="a raised place the review folded into a near one never went to grounding, so it has no note")
def test_a_near_duplicate_raised_by_another_unit_does_not_hide_the_grounding_drop():
    """u1 raised 50 and u2 raised 51. unit_pass._fold passes a claim on only when no earlier one is within
    llm.NEAR_LINES (2) on the same file, so only 50 went to grounding, and the no-graph filter dropped it. Nothing at
    the gold went on: the first loss is grounding."""
    u1 = unit("u1", CART, (30, 60), raised=[(CART, 50)])
    u2 = unit("u2", "shop/api.py", (1, 20), raised=[(CART, 51)])
    answer = draw([u1, u2], graph=False)
    del answer["stats"]["pre_gate_issues"]
    answer["notes"] = [f"not on the change (diff only): x ({CART}:50)"]
    assert where(answer, "u1") == "grounding"


@pytest.mark.xfail(strict=True, reason="'No such file' is read only on a nonzero exit, which a pipe's last stage hides")
def test_a_print_that_failed_behind_a_pipe_is_not_a_lines_read():
    out = "nl: /repo/shop/cart.py: No such file or directory\n"
    ran = uw.reads([event("bash -lc 'nl -ba /repo/shop/cart.py | sed -n 30,60p'", out, 0)])
    assert uw.read_level(ran, uw.gold_span(GOLD)) != "lines"


@pytest.mark.xfail(strict=True, reason="a recorded empty output reads as lines")
def test_a_print_with_an_empty_recorded_output_is_not_a_lines_read():
    """The event recorded what the command printed: nothing. (An event with no output recorded still counts.)"""
    assert uw.read_level(uw.reads([event("bash -lc 'sed -n 35,45p shop/cart.py'", "", 0)]), uw.gold_span(GOLD)) != "lines"


def test_a_print_with_no_output_recorded_counts_as_seen():
    """Guard: an older stream records no output; the print counts."""
    item = {"type": "command_execution", "command": "bash -lc 'sed -n 35,45p shop/cart.py'", "exit_code": 0}
    ran = uw.reads([json.dumps({"type": "item.completed", "item": item})])
    assert uw.read_level(ran, uw.gold_span(GOLD)) == "lines"
