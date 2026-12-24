"""eval/review/stage_ledger.py: was a missed gold ever drafted, and which stage dropped it? Model-free, counts only."""

from __future__ import annotations

import json

import pytest

from eval.review import stage_ledger as sl

pytestmark = pytest.mark.measuring

CART = "shop/cart.py"
GOLD = sl.gold_of({"gold": [CART, 40, 42], "defect": "g1", "arm": "now4f"})


def review(*, units=(), claims=(), issues=(), pre_existing=(), flags=(), stats=None):
    """One review JSON in the pin's shape: unit drafts, claims before grounding (path, line, gate), the final issues."""
    return {
        "issues": [{"path": p, "line": n} | extra for p, n, *rest in issues for extra in [rest[0] if rest else {}]],
        "pre_existing": [{"path": p, "line": n} for p, n in pre_existing],
        "graph_flags": [{"path": p, "line": n} for p, n in flags],
        "stats": {
            "units": [{"id": f"u{k}", "issues": [{"path": p, "line": n, "what": "x"}]} for k, (p, n) in enumerate(units)],
            "pre_gate_issues": [{"path": p, "line": n, "what": "x", "gate": g} for p, n, g in claims],
        }
        | (stats or {}),
    }


def stage(r, gold=GOLD, **kw):
    return sl.first_loss(r, gold, near_lines=10, top=kw.get("top", 5), gates=kw.get("gates", {}))


@pytest.mark.parametrize(
    ("r", "where"),
    [
        (review(), "never-drafted"),
        (review(units=[(CART, 120)], claims=[(CART, 120, "kept")]), "never-drafted"),  # drafts elsewhere in the file
        (review(units=[(CART, 41)]), "union"),  # a unit drafted it; no claim near it reached grounding
        (review(claims=[(CART, 41, "not grounded: not on or near a changed line")]), "grounding"),
        (review(claims=[(CART, 41, "kept")], pre_existing=[(CART, 41)]), "pre-existing"),
        (review(claims=[(CART, 41, "kept")], issues=[(CART, 90)]), "merged-away"),
        (review(claims=[(CART, 41, "kept")], flags=[(CART, 41)]), "flags-cut"),
        (review(claims=[(CART, 41, "kept")], issues=[(CART, 1), (CART, 2), (CART, 3), (CART, 4), (CART, 5), (CART, 41)]), "final-cut"),
        (review(claims=[(CART, 50, "kept")], issues=[(CART, 50)]), "kept"),  # 8 past the span: within the scorer's 10
    ],
)
def test_each_missed_gold_gets_the_first_stage_that_lost_it(r, where):
    assert stage(r) == where


def test_a_draft_near_one_of_the_golds_sites_counts():
    gold = sl.gold_of({"gold": [CART, 40, 42], "sites": [["shop/api.py", 7, 7]], "id": "g2"})
    assert (gold.id, stage(review(claims=[("shop/api.py", 9, "kept")], issues=[("shop/api.py", 9)]), gold)) == ("g2", "kept")


def test_an_address_all_risk_at_a_placed_item_is_a_draft():
    """A RISK answer to a numbered fact placed at the gold drafted it, even if its issue never reached grounding."""
    record = {
        "items": [{"n": "E7", "path": CART, "line": 41}, {"n": "C1", "path": CART, "line": 300}],
        "answers": [{"n": "E7", "verdict": "RISK", "draw": 0}, {"n": "C1", "verdict": "SAFE", "draw": 0}],
    }
    r = review(stats={"address_all": record})
    assert stage(r) == "union" and sl.drafts(r, GOLD, 10).sources == ["address-risk"]
    record["answers"][0]["verdict"] = "SAFE"
    assert stage(r) == "never-drafted"


def test_a_never_drafted_gold_says_what_could_have_hidden_a_draft():
    """A redraw that answered more replaced a draw's answer, a looped draw was asked again, a unit's numbers were
    asked again: the replaced answer's drafts are recorded nowhere."""
    stats = {"address_all": {"redraws": {"count": 2}}, "model_loops": {"redrawn": 1}}
    r = review(stats=stats)
    r["stats"]["units"] = [{"id": "u1", "issues": [], "address_redraws": ["u1"]}]
    assert sl.drafts(r, GOLD, 10).hidden == ["address-redraw", "loop-redraw", "unit-redraw"]
    assert sl.drafts(review(), GOLD, 10).hidden == []


def test_a_never_drafted_gold_says_whether_its_units_answered():
    """Every unit whose span holds the gold answered: the model was asked and said nothing near it. A unit that holds
    it and never answered (no draw answered) hides a draft. A unit with no call that fits the line has no record, so
    no span: in the gold's file it leaves open whether it held the gold; in another file it does not count."""
    answered = review()
    answered["stats"]["units"] = [{"id": f"{CART}:Cart.total:Method", "path": CART, "span": [35, 50], "verdict": "no bug", "issues": []}]
    row = sl.ledger_row(answered, GOLD, near_lines=10, top=5, gates={})
    assert (row["stage"], row["hidden"], row["units_at"]) == (
        "never-drafted",
        [],
        {"covering": 1, "verdicts": {"no bug": 1}, "silent_in_file": 0, "answer_draws": 0, "answered": {}, "unanswered": []},
    )

    failed = json.loads(json.dumps(answered))
    failed["stats"]["units_failed"] = [{"unit": f"{CART}:Cart.total:Method", "path": CART, "reason": "timeout"}]
    assert sl.drafts(failed, GOLD, 10).hidden == ["unit-unanswered"]

    over = json.loads(json.dumps(answered))
    over["stats"]["unit_review"] = {"base_over": {f"{CART}:Cart.load:Method": 900_000, "shop/api.py:<module>": 900_000}}
    over["stats"]["address_all"] = {"units": {"base_over": {f"{CART}:Cart.load:Method": 900_000}}}
    assert sl.drafts(over, GOLD, 10).hidden == ["unit-unanswered-in-file"]
    assert sl.units_at(over["stats"], GOLD)["silent_in_file"] == 1  # api.py is another file; the id is counted once

    rows = [sl.ledger_row(r, GOLD, near_lines=10, top=5, gates={}) for r in (answered, failed, over, review())]
    arm = sl.counts(rows, sl.STAGES)["now4f"]
    assert arm["never_drafted_units"] == {"units-answered": 2, "unit-silent": 1, "no-unit": 1}
    assert arm["never_drafted_hidden"] == {"none": 2, "unit-unanswered": 1, "unit-unanswered-in-file": 1}


def test_a_never_drafted_gold_says_which_unit_questions_its_units_answered():
    """The holding unit answered "callers" in both draws and left "errors" empty; another unit answered "state". The
    questions asked are every key any unit answered, so the gold's unanswered ones are errors and state. Keys and
    counts only: no answer's text reaches a row or the counts."""
    r = review()
    r["stats"]["units"] = [
        {
            "id": "u1",
            "path": CART,
            "span": [35, 50],
            "verdict": "no bug",
            "issues": [],
            "answers": [{"callers": "unchanged", "errors": " "}, {"callers": "same"}],
        },
        {"id": "u2", "path": CART, "span": [90, 99], "verdict": "no bug", "issues": [], "answers": [{"state": "fine"}]},
    ]
    row = sl.ledger_row(r, GOLD, near_lines=10, top=5, gates={})
    at = row["units_at"]
    assert (at["answer_draws"], at["answered"], at["unanswered"]) == (2, {"callers": 2}, ["errors", "state"])
    arm = sl.counts([row, sl.ledger_row(review(), GOLD, near_lines=10, top=5, gates={})], sl.STAGES)["now4f"]
    assert arm["never_drafted_answers"] == {
        "golds_with_answer_draws": 1,
        "answered": {"callers": 1},
        "unanswered": {"errors": 1, "state": 1},
    }
    assert "unchanged" not in json.dumps(row) and "same" not in json.dumps(arm)


def test_an_extra_gate_of_a_later_pin_is_read_after_grounding():
    gates = {"none-gate": "stats.none_gate"}
    r = review(claims=[(CART, 41, "kept")], stats={"none_gate": [{"path": CART, "line": 41, "kept": False}]})
    assert stage(r, gates=gates) == "none-gate"
    r["stats"]["none_gate"][0]["kept"] = True
    assert stage(r, gates=gates) == "merged-away"
    assert stage(review(claims=[(CART, 41, "kept")], issues=[(CART, 41)]), gates=gates) == "kept"  # no records: n/a


def test_a_final_cut_says_whether_the_other_family_disputed_it():
    issues = [(CART, k) for k in (1, 2, 3, 4, 5)] + [(CART, 41, {"disputed": True})]
    row = sl.ledger_row(review(claims=[(CART, 41, "kept")], issues=issues), GOLD, near_lines=10, top=5, gates={})
    assert (row["stage"], row["disputed"], row["drafted_in"]) == ("final-cut", True, ["claim"])


def test_the_command_line_prints_counts_and_keeps_no_text(tmp_path, capsys):
    reviews = {
        "a.json": review(),
        "b.json": review(units=[(CART, 41)], claims=[(CART, 41, "not grounded: no such symbol")]),
        "c.json": review(claims=[(CART, 41, "kept")], issues=[(CART, 41)]),
    }
    for name, r in reviews.items():
        (tmp_path / name).write_text(json.dumps(r))
    runs = [{"review": name, "gold": {"path": CART, "start": 40, "end": 42}, "gold_id": name[0], "arm": "now4f"} for name in reviews]
    (tmp_path / "runs.jsonl").write_text("".join(json.dumps(r) + "\n" for r in runs))
    out = tmp_path / "rows.jsonl"
    assert sl.main(["--runs", str(tmp_path / "runs.jsonl"), "--out", str(out)]) == 0
    arm = json.loads(capsys.readouterr().out)["arms"]["now4f"]
    assert (arm["golds"], arm["never_drafted"], arm["drafted_then_dropped"], arm["kept_at_gold"]) == (3, 1, 1, 1)
    assert arm["by_stage"] == {"never-drafted": 1, "grounding": 1, "kept": 1} and arm["drafted_in"] == {"unit": 1, "claim": 2}
    rows = out.read_text()
    assert "what" not in rows and CART not in rows  # stage and sources only: no text, no path


def test_a_bad_gate_spec_is_refused():
    with pytest.raises(ValueError, match=r"NAME=stats\.key"):
        sl.main(["--runs", "x.jsonl", "--gate", "none"])


def test_where_in_the_json_items_sat_near_the_gold_is_named_whatever_the_pin_calls_its_records():
    """A later pin's records under names the ledger does not know (a None gate, a fold) still show up, by key path:
    never a value, and a key that is not a plain identifier shows as <key>."""
    r = review(units=[(CART, 41)], claims=[(CART, 41, "kept")], issues=[(CART, 90)])
    r["stats"]["none_gate_v2"] = {"shop/cart.py:total": [{"path": CART, "line": 42, "kept": False}]}
    row = sl.ledger_row(r, GOLD, near_lines=10, top=5, gates={})
    assert row["near_at"] == ["stats.none_gate_v2.<key>[]", "stats.pre_gate_issues[]", "stats.units[].issues[]"]
    assert sl.counts([row], sl.STAGES)["now4f"]["near_at"]["stats.pre_gate_issues[]"] == 1


# -- NOW5.2: the verify and gates after grounding, the fold, and the split items -----------------------------------------


def grounded(**kw):
    return review(claims=[(CART, 41, "kept")], **kw)


def test_the_whole_change_verify_the_none_gate_and_the_unit_verify_are_named():
    wv = grounded(stats={"whole_verify": {"records": [{"path": CART, "line": 41, "outcome": "not-reached", "action": "demote"}]}})
    assert stage(wv) == "whole-verify"
    ng = grounded()
    ng["notes"] = [f"QUESTION (code-intel shows no None reaching {CART}:41): x"]
    assert stage(ng) == "none-gate"
    uv = grounded()
    uv["stats"]["units"] = [{"id": "u1", "issues": [], "verify": [{"path": CART, "line": 41, "kept": False}]}]
    assert stage(uv) == "unit-verify"


def test_a_fold_out_of_the_scorers_reach_is_named():
    """A grounded claim at 50 (8 past the gold) folds into a better-ranked issue at 53 (11 past it): out of reach."""
    r = review(claims=[(CART, 50, "kept")], issues=[(CART, 53)])
    assert stage(r) == "merged-away"  # the fold did not run
    r["folded"] = 1
    assert stage(r) == "fold"


def test_the_claim_that_got_furthest_names_the_loss():
    """One claim at the gold went to the bugs already there; another passed that and was demoted by the whole-change
    verify: the loss is the later stage."""
    r = review(claims=[(CART, 40, "kept"), (CART, 42, "kept")], pre_existing=[(CART, 40)])
    assert stage(r) == "pre-existing"
    r["stats"]["whole_verify"] = {"records": [{"path": CART, "line": 42, "action": "demote"}]}
    assert stage(r) == "whole-verify"


def test_the_split_items_at_a_gold_are_counted_with_their_shards_and_parts():
    """E1 (at the gold) was asked in unit u1's call, split into 3 shards: shard 2, part 1 of 2, said RISK; a whole-change
    draw said SAFE. E3 (also at the gold) was asked nowhere. E2 is elsewhere."""
    address = {
        "items": [{"n": "E1", "path": CART, "line": 41}, {"n": "E2", "path": CART, "line": 300}, {"n": "E3", "path": CART, "line": 39}],
        "asked_whole": ["E2"],
        "answers": [{"n": "E1", "verdict": "SAFE", "draw": 0}],
        "units": {
            "asked": {"u1": ["E1"]},
            "answers": [{"n": "E1", "unit": "u1", "verdict": "RISK", "shard": 2, "part": 1, "parts": 2, "draw": 0}],
            "shards": {"u1": 3},
        },
    }
    r = review(stats={"address_all": address})
    r["stats"]["units"] = [{"id": "u1", "path": CART, "span": [30, 60], "issues": []}]
    at = sl.items_at(r["stats"], GOLD, 10)
    assert at == {"items": 2, "asked_nowhere": 1, "verdicts": {"SAFE": 1, "RISK": 1}, "shards": [2], "split_parts": [1], "unit_shards": 3}
    assert stage(r) == "union"  # the unit's RISK at E1 drafted it; no claim near it reached grounding
    row = sl.ledger_row(r, GOLD, near_lines=10, top=5, gates={})
    assert sl.counts([row], sl.STAGES)["now4f"]["items_at"] == {
        "golds_with_items": 1,
        "verdicts": {"SAFE": 1, "RISK": 1},
        "asked_nowhere": 1,
        "golds_in_split_units": 1,
        "golds_answered_in_split_parts": 1,
    }


def test_an_invalid_draw_is_counted_apart_from_the_valid_ones():
    bad = sl.gold_of({"gold": [CART, 40, 42], "defect": "g9", "arm": "now5.2", "valid": False})
    good = sl.gold_of({"gold": [CART, 40, 42], "defect": "g8", "arm": "now5.2"})
    rows = [sl.ledger_row(review(), g, near_lines=10, top=5, gates={}) for g in (bad, good)]
    assert sorted(sl.counts(rows, sl.STAGES)) == ["now5.2", "now5.2 (INVALID)"]
