"""Where a review lost each missed bug (eval.review.miss_stage): one spec per stage and per way a raised bug is lost,
on synthetic review records. The bug: shop/cart.py lines 40-42 at the head."""

from __future__ import annotations

import json
from typing import Any

import pytest

from eval.review import miss_stage as ms

pytestmark = pytest.mark.measuring

GOLD = {"id": "g1", "path": "shop/cart.py", "start": 40, "end": 42}
ELSEWHERE = [{"path": "shop/other.py", "line": n, "what": f"other {n}"} for n in range(1, 8)]
DIFF = "--- a/shop/cart.py\n+++ b/shop/cart.py\n@@ -33,9 +35,11 @@ def total(items):\n"  # base 33-41, head 35-45


def report(**parts: Any) -> dict[str, Any]:
    """A code-intel review JSON: issues (final, ranked), facts, findings (its flags), and stats records."""
    stats = {k: parts.pop(k) for k in ("pre_gate_issues", "units") if k in parts}
    return {"issues": [], "facts": [], "findings": [], "pre_existing": [], "stats": stats} | parts


def one(rep: Any, gold: dict[str, Any] = GOLD, votes: list[dict[str, Any]] | None = None, **kw: Any) -> dict[str, Any]:
    [row] = ms.stages([gold], rep, votes=votes or [], **kw)
    return row


def test_a_top_comment_in_the_window_judged_the_bug_is_caught():
    rep = report(issues=[*ELSEWHERE[:1], {"path": "shop/cart.py", "line": 49, "what": "total returns None"}])
    row = one(rep, votes=[{"gold": "g1", "rank": 2, "same": True}], diff=DIFF)
    assert row["stage"] == "CAUGHT" and row["final_in_window"] == [{"rank": 2, "line": 49, "same": True}]


def test_a_gold_without_a_line_is_a_gold_problem():
    assert one(report(), {"id": "g2", "path": "shop/cart.py"})["stage"] == "GOLD"


def test_lines_nothing_showed_and_no_draft_touched_are_lost_to_context():
    rep = report(facts=[{"path": "shop/other.py", "line": 3}])
    row = one(rep)
    assert (row["stage"], row["shown"], row["shown_by"]) == ("CONTEXT", False, [])


def test_its_function_or_a_listed_caller_shown_counts_as_shown():
    rep = report(facts=[{"path": "shop/cart.py", "line": 30}, {"path": "shop/api.py", "line": 5}])
    assert one(rep, GOLD | {"function": [28, 50]})["shown_by"] == ["fact"]
    row = one(rep, GOLD | {"sites": [["shop/api.py", 4, 6]]})
    assert (row["stage"], row["shown_by"]) == ("SHOWN-IGNORED", ["fact"])


def test_shown_with_nothing_raised_in_the_window_is_shown_ignored():
    rep = report(issues=[{"path": "shop/cart.py", "line": 60, "what": "unrelated"}])  # 18 lines past the bug
    row = one(rep, diff=DIFF)
    assert (row["stage"], row["shown_by"], row["raised_by"]) == ("SHOWN-IGNORED", ["diff"], [])


def test_with_nothing_known_of_what_was_shown_the_context_stage_is_skipped():
    row = one([{"path": "shop/other.py", "line": 1, "what": "x"}])  # a plain arm's bare list, no diff given
    assert (row["stage"], row["shown"]) == ("NOT-RAISED", None)


def test_raised_then_gone_from_the_answer_is_lost_as_merged_with_the_gate_that_took_it():
    rep = report(pre_gate_issues=[{"path": "shop/cart.py", "line": 41, "what": "None total", "gate": "demoted"}])
    row = one(rep, diff=DIFF)
    assert (row["stage"], row["reason"], row["gates"]) == ("RAISED-LOST", "merged", ["demoted"])


def test_raised_and_filed_as_already_there_is_lost_as_merged_pre_existing():
    rep = report(pre_existing=[{"path": "shop/cart.py", "line": 40, "what": "the base had it"}])
    row = one(rep, diff=DIFF)
    assert (row["stage"], row["reason"], row["gates"]) == ("RAISED-LOST", "merged", ["pre-existing"])


def test_a_drafts_claim_counts_as_raised():
    draft = {"issues": [{"path": "shop/cart.py", "line": 44, "what": "None total"}]}
    [row] = ms.stages([GOLD], report(), [report(), draft], diff=DIFF)
    assert (row["stage"], row["reason"], row["raised_by"]) == ("RAISED-LOST", "merged", ["draft2"])


def test_a_unit_shows_its_span_and_its_raised_issues_count():
    units = [{"id": "u1", "kind": "function", "path": "shop/cart.py", "span": [38, 45], "issues": [{"path": "shop/cart.py", "line": 41}]}]
    row = one(report(units=units))
    assert (row["stage"], row["shown_by"], row["raised_by"]) == ("RAISED-LOST", ["unit"], ["report:unit u1"])


def test_in_the_window_but_ranked_past_the_top_is_lost_as_rank():
    rep = report(issues=[*ELSEWHERE[:6], {"path": "shop/cart.py", "line": 42, "what": "None total"}])
    row = one(rep, diff=DIFF)
    assert (row["stage"], row["reason"], row["final_in_window"][0]["rank"]) == ("RAISED-LOST", "rank>5", 7)


def test_the_bug_said_far_from_its_lines_is_lost_as_placed():
    rep = report(issues=[{"path": "shop/cart.py", "line": 80, "what": "total returns None"}])
    row = one(rep, votes=[{"gold": "g1", "path": "shop/cart.py", "line": 80, "same": True}], diff=DIFF)
    assert (row["stage"], row["reason"], row["placed"]) == ("RAISED-LOST", "placed>10", ["shop/cart.py", 80, "final"])


def test_a_top_comment_in_the_window_judged_another_thing_is_lost_to_the_judge():
    rep = report(issues=[{"path": "shop/cart.py", "line": 41, "what": "a style remark"}])
    assert one(rep, votes=[{"gold": "g1", "rank": 1, "same": False}], diff=DIFF)["stage"] == "JUDGE"


def test_a_top_comment_in_the_window_without_a_vote_is_unjudged_and_no_miss():
    rows = ms.stages([GOLD], report(issues=[{"path": "shop/cart.py", "line": 41, "what": "?"}]), diff=DIFF)
    assert rows[0]["stage"] == "UNJUDGED" and ms.counts(rows)["missed"] == 0


def test_a_removed_line_is_matched_on_the_base_side_only():
    gold = {"id": "g3", "path": "shop/cart.py", "line": 36, "side": "LEFT"}
    head_comment = report(issues=[{"path": "shop/cart.py", "line": 36, "what": "same number, head code"}])
    row = one(head_comment, gold, votes=[{"gold": "g3", "rank": 1, "same": False}], diff=DIFF)
    assert (row["stage"], row["shown_by"], row["final_in_window"]) == ("SHOWN-IGNORED", ["diff"], [])
    base_comment = report(issues=[{"path": "shop/cart.py", "line": 36, "side": "LEFT", "what": "the removed filter"}])
    assert one(base_comment, gold, votes=[{"gold": "g3", "rank": 1, "same": True}], diff=DIFF)["stage"] == "CAUGHT"


def test_a_plain_arms_findings_are_its_comments_not_code_intels_flags():
    plain = {"findings": [{"path": "shop/cart.py", "line": 41, "body": "None total"}]}
    row = one(plain, votes=[{"gold": "g1", "rank": 1, "vote": "same"}], diff=DIFF)
    assert (row["stage"], row["shown_by"]) == ("CAUGHT", ["diff"])


def test_field_name_aliases():
    gold = {"id": "g4", "file": "shop/cart.py", "lines": [40, 42], "side": "head"}
    rep = report(issues=[{"file": "shop/cart.py", "start": 41, "title": "x"}])
    assert one(rep, gold, votes=[{"gold_id": "g4", "rank": 1, "verdict": "not same"}], diff=DIFF)["stage"] == "JUDGE"


def test_a_reach_shown_manifest_counts_what_it_showed():
    man = {"diff": [], "facts": [], "blocks": [{"path": "shop/cart.py", "start": 30, "shown_to": 39, "end": 60, "shown": True}]}
    assert one(report(), manifest=man)["shown_by"] == []  # the block shows 30-39; the bug is past its cut
    man["blocks"][0]["shown_to"] = 41
    assert one(report(), manifest=man)["shown_by"] == ["reach"]


@pytest.mark.parametrize("by", ["mcp_reply", "file_read", "review_context"])
def test_a_manifests_shown_spans_land_in_shown_by_with_what_showed_them(by):
    man = {"shown": [{"path": "shop/cart.py", "side": "head", "start": 38, "end": 41, "by": by}]}
    row = one(report(), manifest=man)
    assert (row["stage"], row["shown_by"]) == ("SHOWN-IGNORED", [by])


def test_a_shown_span_reads_its_side_and_defaults_its_end_and_label():
    gold = {"id": "g3", "path": "shop/cart.py", "line": 36, "side": "LEFT"}
    head = {"shown": [{"path": "shop/cart.py", "start": 36}]}  # no side: the head; no end: one line; no by: "manifest"
    assert one(report(), gold, manifest=head)["stage"] == "CONTEXT"
    base = {"shown": [{"path": "shop/cart.py", "side": "LEFT", "start": 36}]}
    assert one(report(), gold, manifest=base)["shown_by"] == ["manifest"]


def test_a_partial_record_that_shows_nothing_of_the_bug_is_not_raised_never_context():
    man = {"shown": [{"path": "shop/other.py", "start": 1, "end": 9, "by": "mcp_reply"}], "partial": True}
    row = one(report(), manifest=man)
    assert (row["stage"], row["shown"], row["shown_partial"]) == ("NOT-RAISED", False, True)
    assert one(report(), manifest=man | {"partial": False})["stage"] == "CONTEXT"


def test_a_partial_record_that_shows_the_bug_keeps_it_shown():
    man = {"shown": [{"path": "shop/cart.py", "start": 41, "end": 41, "by": "file_read"}], "partial": True}
    row = one(report(), manifest=man)
    assert (row["stage"], row["shown_by"]) == ("SHOWN-IGNORED", ["file_read"]) and "shown_partial" not in row


def test_the_counts_keep_a_partial_records_unshown_bug_out_of_context_and_still_a_miss():
    golds = [GOLD, {"id": "g5", "path": "shop/far.py", "line": 3}]
    man = {"shown": [{"path": "shop/cart.py", "start": 40, "end": 42, "by": "mcp_reply"}], "partial": True}
    c = ms.counts(ms.stages(golds, report(), manifest=man))
    assert (c["stages"]["SHOWN-IGNORED"], c["stages"]["NOT-RAISED"], c["stages"]["CONTEXT"], c["missed"]) == (1, 1, 0, 2)
    assert c["not_raised_partial"] == 1
    assert ms.counts(ms.stages(golds, report(), manifest=man | {"partial": False}))["not_raised_partial"] == 0


def test_a_record_partial_for_one_file_keeps_only_that_files_unshown_bug_out_of_context():
    golds = [GOLD, {"id": "g5", "path": "shop/far.py", "line": 3}]
    man = {"shown": [{"path": "shop/api.py", "start": 1, "end": 9, "by": "file_read"}], "partial": False, "partial_paths": ["shop/cart.py"]}
    rows = {r["id"]: r for r in ms.stages(golds, report(), manifest=man)}
    assert (rows["g1"]["stage"], rows["g1"]["shown_partial"], rows["g1"]["partial_scope"]) == ("NOT-RAISED", True, "path")
    assert rows["g5"]["stage"] == "CONTEXT" and "shown_partial" not in rows["g5"]  # its file's record is whole
    c = ms.counts(rows.values())
    assert (c["stages"]["NOT-RAISED"], c["stages"]["CONTEXT"], c["not_raised_partial"], c["not_raised_partial_path"]) == (1, 1, 1, 1)


def test_a_file_partial_record_that_shows_the_bug_keeps_it_shown_and_a_draw_partial_one_wins():
    shown = {"shown": [{"path": "shop/cart.py", "start": 41, "end": 41, "by": "file_read"}], "partial_paths": ["shop/cart.py"]}
    assert one(report(), manifest=shown)["stage"] == "SHOWN-IGNORED"
    both = {"shown": [], "partial": True, "partial_paths": ["shop/cart.py"]}
    row = one(report(), manifest=both)
    assert (row["stage"], row["partial_scope"]) == ("NOT-RAISED", "draw")
    assert ms.counts([row])["not_raised_partial_path"] == 0


def test_a_record_partial_for_a_listed_sites_file_keeps_the_bug_out_of_context():
    gold = GOLD | {"sites": [["shop/api.py", 4, 6]]}  # the code the bug's explanation rests on
    man = {"shown": [], "partial": False, "partial_paths": ["shop/api.py"]}  # a cut read of the site's file
    row = one(report(), gold, manifest=man)
    assert (row["stage"], row["partial_scope"]) == ("NOT-RAISED", "path")
    assert one(report(), GOLD, manifest=man)["stage"] == "CONTEXT"  # a bug with no site there is still proved unshown


@pytest.mark.parametrize(
    ("path", "stage"),
    [
        ("/private/work/repo/shop/cart.py", "NOT-RAISED"),  # this repo under another spelling, or another tree
        ("/private/work/repo/shop/api.py", "CONTEXT"),  # another file
        ("/private/work/repo/xshop/cart.py", "CONTEXT"),  # not at a folder boundary
    ],
)
def test_a_file_in_doubt_outside_the_root_keeps_only_its_own_bug_out_of_context(path, stage):
    assert one(report(), manifest={"shown": [], "partial": False, "partial_paths": [path]})["stage"] == stage


def test_a_read_outside_the_root_never_shows_the_bug_but_keeps_it_out_of_context():
    near = {"path": "/private/work/repo/shop/cart.py", "start": 30, "end": 50, "by": "file_read"}
    row = one(report(), manifest={"shown": [near], "partial": False})
    assert (row["stage"], row["shown"], row["partial_scope"]) == ("NOT-RAISED", False, "path")
    far = near | {"start": 200, "end": 260}  # meets none of its places
    assert one(report(), manifest={"shown": [far], "partial": False})["stage"] == "CONTEXT"
    site = near | {"path": "/private/work/repo/shop/api.py", "start": 1, "end": 9}
    assert one(report(), GOLD | {"sites": [["shop/api.py", 4, 6]]}, manifest={"shown": [site]})["stage"] == "NOT-RAISED"


def test_the_counts_per_stage_and_reason():
    golds = [GOLD, {"id": "g2", "path": "x.py"}, {"id": "g5", "path": "shop/far.py", "line": 3}]
    rep = report(issues=[{"path": "shop/cart.py", "line": 41, "what": "x"}], facts=[{"path": "shop/cart.py", "line": 1}])
    rows = ms.stages(golds, rep, votes=[{"gold": "g1", "rank": 1, "same": True}])
    c = ms.counts(rows)
    assert c["stages"]["CAUGHT"] == 1 and c["stages"]["GOLD"] == 1 and c["stages"]["CONTEXT"] == 1 and c["missed"] == 1
    assert set(c["stages"]) == set(ms.STAGES)


@pytest.mark.parametrize("batch", [False, True])
def test_the_command_line_writes_rows_and_prints_counts(tmp_path, capsys, batch):
    (tmp_path / "gold.jsonl").write_text(json.dumps(GOLD) + "\n")
    (tmp_path / "review.json").write_text(json.dumps(report(issues=[{"path": "shop/cart.py", "line": 41, "what": "x"}])))
    (tmp_path / "votes.jsonl").write_text(json.dumps({"gold": "g1", "rank": 1, "same": True}) + "\n")
    (tmp_path / "change.diff").write_text(DIFF)
    files = {
        k: str(tmp_path / v)
        for k, v in {"gold": "gold.jsonl", "report": "review.json", "votes": "votes.jsonl", "diff": "change.diff"}.items()
    }
    out = tmp_path / "stages.jsonl"
    if batch:
        (tmp_path / "batch.jsonl").write_text(json.dumps(files | {"case": "pr-1"}) + "\n")
        args = ["--batch", str(tmp_path / "batch.jsonl")]
    else:
        args = [a for k, v in files.items() for a in (f"--{k}", v)]
    assert ms.main([*args, "--out", str(out)]) == 0
    [row] = [json.loads(line) for line in out.read_text().splitlines()]
    assert row["stage"] == "CAUGHT" and (row.get("case") == "pr-1") is batch
    assert json.loads(capsys.readouterr().out)["stages"]["CAUGHT"] == 1


@pytest.mark.parametrize(
    "rep",
    [None, {"claimed": True, "issues": []}, {"error": "timeout", "findings": []}, {"verdict": "pending"}],
    ids=["no report", "in-flight placeholder", "error", "no comment list"],
)
def test_a_change_without_a_review_is_no_review_and_neither_reviewed_nor_missed(rep):
    rows = ms.stages([GOLD, {"id": "g2", "path": "x.py"}], rep, diff=DIFF)
    assert [r["stage"] for r in rows] == ["NO-REVIEW", "NO-REVIEW"]
    c = ms.counts(rows)
    assert (c["reviewed"], c["missed"], c["stages"]["NO-REVIEW"]) == (0, 0, 2)


def test_a_review_that_raised_nothing_is_still_a_review():
    assert ms.reviewed({"issues": []}) and ms.reviewed([]) and not ms.reviewed({"claimed": True})


def test_a_comment_on_a_range_is_near_when_any_of_its_lines_is():
    rep = report(issues=[{"path": "shop/cart.py", "start_line": 50, "line": 70, "title": "None total"}])  # 50 is in 30-52
    assert one(rep, votes=[{"gold": "g1", "rank": 1, "same": True}], diff=DIFF)["stage"] == "CAUGHT"


SIZED = (
    "--- a/shop/cart.py\n+++ b/shop/cart.py\n@@ -40,2 +40,3 @@\n-    return sum(items)\n+    if not items:\n+        return None\n"
    "\n--- a/shop/api.py\n+++ b/shop/api.py\n@@ -5 +5 @@\n-    return total(items)\n+    return total(items) + 1\n"
)


def test_each_row_has_the_bugs_kind_and_the_changes_size_and_the_counts_sum_them():
    golds = [GOLD | {"kind": "logic"}, {"id": "g6", "path": "shop/api.py", "line": 5, "kind": "config"}]
    rep = report(issues=[{"path": "shop/api.py", "line": 5, "what": "adds 1 to None"}])
    rows = ms.stages(golds, rep, votes=[{"gold": "g6", "rank": 1, "same": True}], diff=SIZED)
    assert [(r["kind"], r["stage"]) for r in rows] == [("logic", "SHOWN-IGNORED"), ("config", "CAUGHT")]
    assert rows[0]["size"] == {"lines": 5, "files": 2}  # the blank line between the files is not a changed line
    c = ms.counts(rows)
    assert c["missed_by_kind"] == {"logic": 1} and c["size_median"]["CAUGHT"] == {"lines": 5, "files": 2, "n": 1}


def test_a_batch_line_whose_review_file_does_not_exist_is_no_review(tmp_path):
    case = {"case": "pr-2", "report": str(tmp_path / "never-written.json"), "gold": [GOLD]}
    (tmp_path / "batch.jsonl").write_text(json.dumps(case) + "\n")
    out = tmp_path / "stages.jsonl"
    assert ms.main(["--batch", str(tmp_path / "batch.jsonl"), "--out", str(out)]) == 0
    assert json.loads(out.read_text())["stage"] == "NO-REVIEW"
