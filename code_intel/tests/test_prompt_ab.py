"""eval/review/prompt_ab.py: did a unit-draft lever change the unit prompts only by its own insertions? Model-free."""

from __future__ import annotations

import hashlib
import json

import pytest

from eval.review import prompt_ab as ab

pytestmark = pytest.mark.measuring

FRAME = 'You are reviewing ONE unit.\n\n## diff\n    41 +  return None\n\nAnswer each question for this unit, from the code shown:\n1. ...\n{"answers": [], "issues": []}\n'
BLOCK = "First, name one input whose RESULT differs between base and head.\n\n"
KEY = '"behaviour_diff": "<one line>", '
LEVER = FRAME.replace("Answer each question", BLOCK + "Answer each question").replace('{"answers"', "{" + KEY + '"answers"')


def test_each_pair_of_prompts_is_explained_by_the_levers_insertions_or_not():
    """Both insertions (a block at a line boundary, a schema key inside a line): exact. One of them: partial. The
    same prompt: identical. Anything else, even one character more: other."""
    assert ab.label(FRAME, LEVER, [BLOCK, KEY]) == "exact"
    assert ab.label(FRAME, FRAME.replace("Answer each question", BLOCK + "Answer each question"), [BLOCK, KEY]) == "partial"
    assert ab.label(FRAME, FRAME, [BLOCK, KEY]) == "identical"
    assert ab.label(FRAME, LEVER + "x", [BLOCK, KEY]) == "other"
    assert ab.label(FRAME, LEVER.replace("1. ...", "1. .."), [BLOCK, KEY]) == "other"  # a removal is never explained


def test_an_insertion_whose_text_also_sits_elsewhere_is_still_placed():
    """A has the block's text once already; B has it twice: one occurrence is the insertion."""
    a = BLOCK + FRAME
    assert ab.label(a, BLOCK + LEVER, [BLOCK, KEY]) == "exact"


def _arm(tmp_path, name, units):
    """One arm's PROMPT-AT outputs: a --private row for gold g1 and its prompt files."""
    folder = tmp_path / name
    folder.mkdir()
    listed = []
    for uid, holds, parts in units:
        shas = []
        for text in parts:
            sha = hashlib.sha256(text.encode()).hexdigest()
            (folder / f"{sha}.txt").write_text(text)
            shas.append(sha)
        listed.append({"unit": uid, "holds": holds, "sent": bool(parts), "prompts": shas})
    return [{"id": "g1", "arm": name, "units": listed}], folder


def test_units_are_paired_by_gold_unit_and_part_and_odd_units_are_counted_apart(tmp_path):
    """u1 (holds the gold) got both insertions; u2 (no peers) is identical; u3 split into 2 calls in A and 3 in B; u4
    got no call in B; u5 is only in A; u6's second part has an extra change. u3 is compared repaged, as a whole."""
    a_rows, a_dir = _arm(
        tmp_path,
        "a",
        [
            ("u1", True, [FRAME]),
            ("u2", False, [FRAME]),
            ("u3", False, [FRAME, FRAME]),
            ("u4", False, [FRAME]),
            ("u5", False, [FRAME]),
            ("u6", False, [FRAME, FRAME]),
        ],
    )
    b_rows, b_dir = _arm(
        tmp_path,
        "b",
        [
            ("u1", True, [LEVER]),
            ("u2", False, [FRAME]),
            ("u3", False, [LEVER, LEVER, LEVER]),
            ("u4", False, []),
            ("u6", False, [LEVER, LEVER + "!"]),
        ],
    )
    rows = ab.compare(a_rows, b_rows, (a_dir, b_dir), [BLOCK, KEY])
    got = ab.counts(rows)
    assert got["parts"] == {"identical": 1, "exact": 3, "partial": 0, "other": 1}
    assert got["units"] == {"exact": 1, "exact (holds)": 1, "identical": 1, "missing": 1, "not_sent": 1, "other": 1}
    assert (got["clean"], got["unchecked_units"], got["repaged_units"]) == (False, 2, 1)
    assert all("u1" not in json.dumps(r) and "Answer" not in json.dumps(r) for r in rows)  # no unit id, no text


def test_a_lever_that_must_apply_everywhere_fails_on_an_identical_part(tmp_path):
    """A peers lever leaves a unit with no peers identical, and that is clean. A lever that adds a step before the
    questions must change every prompt it sends."""
    a_rows, a_dir = _arm(tmp_path, "a", [("u1", True, [FRAME]), ("u2", False, [FRAME])])
    b_rows, b_dir = _arm(tmp_path, "b", [("u1", True, [LEVER]), ("u2", False, [FRAME])])
    rows = ab.compare(a_rows, b_rows, (a_dir, b_dir), [BLOCK, KEY])
    assert (ab.counts(rows)["clean"], ab.counts(rows, must_apply=True)["clean"]) == (True, False)


def test_the_insertions_file_is_checked_against_its_hashes(tmp_path):
    good = [{"text": t, "sha256": hashlib.sha256(t.encode()).hexdigest()} for t in (BLOCK, KEY)]
    (tmp_path / "list.json").write_text(json.dumps(good))
    (tmp_path / "keyed.json").write_text(json.dumps({"inserts": good}))
    assert ab.load_inserts(tmp_path / "list.json") == ab.load_inserts(tmp_path / "keyed.json") == [BLOCK, KEY]
    (tmp_path / "bad.json").write_text(json.dumps([{"text": BLOCK, "sha256": "0" * 64}]))
    with pytest.raises(ValueError, match="does not match its sha256"):
        ab.load_inserts(tmp_path / "bad.json")


def test_the_command_line_prints_counts_and_refuses_a_bad_insertions_file(tmp_path, capsys):
    a_rows, a_dir = _arm(tmp_path, "a", [("u1", True, [FRAME])])
    b_rows, b_dir = _arm(tmp_path, "b", [("u1", True, [LEVER])])
    for name, rows in (("a.jsonl", a_rows), ("b.jsonl", b_rows)):
        (tmp_path / name).write_text("".join(json.dumps(r) + "\n" for r in rows))
    good = [{"text": t, "sha256": hashlib.sha256(t.encode()).hexdigest()} for t in (BLOCK, KEY)]
    (tmp_path / "ins.json").write_text(json.dumps(good))
    argv = ["--a", str(tmp_path / "a.jsonl"), "--a-prompts", str(a_dir), "--b", str(tmp_path / "b.jsonl"), "--b-prompts", str(b_dir)]
    assert ab.main([*argv, "--inserts", str(tmp_path / "ins.json"), "--must-apply"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert (out["clean"], out["parts"]["exact"], out["must_apply"]) == (True, 1, True)
    (tmp_path / "bad.json").write_text(json.dumps([{"text": KEY, "sha256": "f" * 64}]))
    assert ab.main([*argv, "--inserts", str(tmp_path / "bad.json")]) == 2


PAGE = "UNIT CONTEXT PART {k}/{n} (other rows are reviewed separately):\n"
RANGE = "ADDRESS EVERY NUMBERED CODE-INTEL ITEM: {r}. Before your JSON answer, write one line per number:\n"


def test_a_unit_paged_differently_is_compared_as_a_whole():
    """A's context went out in 2 calls, B's in 1 (the lever's text made the frame longer). Part headers and the item
    shards' number ranges only say how it was paged. B's call, with its insertions taken out, shows the same lines: exact.
    A changed row is other; a B call without the insertions is partial; no insertions at all is identical."""
    a = [
        FRAME + PAGE.format(k=1, n=2) + "row one\n" + RANGE.format(r="E1..E8 (8 in all)"),
        FRAME + PAGE.format(k=2, n=2) + "row two\n" + RANGE.format(r="E9..E12 (4 in all)"),
    ]
    b = [LEVER + PAGE.format(k=1, n=1) + "row one\nrow two\n" + RANGE.format(r="E1..E12 (12 in all)")]
    assert ab.repaged(a, b, [BLOCK, KEY]) == "exact"
    assert ab.repaged(a, [b[0].replace("row two", "row 2")], [BLOCK, KEY]) == "other"
    assert ab.repaged(a, [b[0], FRAME + PAGE.format(k=2, n=2)], [BLOCK, KEY]) == "partial"
    assert ab.repaged(a, [FRAME + "row one\nrow two\n"], [BLOCK, KEY]) == "identical"
    one_each = [LEVER + PAGE.format(k=k, n=2) + row + RANGE.format(r=f"E{k} (1 in all)") for k, row in ((1, "row one\n"), (2, "row two\n"))]
    assert ab.repaged(a, one_each, [BLOCK, KEY]) == "exact"  # a shard of one item says "E1 (1 in all)"
