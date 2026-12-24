"""eval/review/unit_misswalk_beside.py: the same missed golds by an earlier walk and this one, counts only."""

from __future__ import annotations

import json
from collections import Counter

import pytest

from eval.review import unit_misswalk as uw
from eval.review import unit_misswalk_beside as beside

pytestmark = pytest.mark.measuring

CART = "shop/cart.py"

# An earlier walk with the walk's own API, frozen to answers its fixes changed: every gold merged-away, read as lines.
OLD = """
STAGES = ("not-in-unit", "unit-no-bug", "grounding", "verify", "merged-away", "kept")


def coverage_rows(rows):
    return {str(r.get("gold_id", r.get("id"))): r for r in rows}


def reads(events):
    return list(events)


def walk(answer, coverage, gold, commands=None, *, near=10, top=5):
    return [g | {"where": "merged-away", "read": None if commands is None else "lines"} for g in gold]
"""


def _unit(uid, path, raised=(), verify=()):
    issues = [{"path": CART, "line": n, "what": "x"} for n in raised]
    return {"id": uid, "path": path, "span": [30, 60], "verdict": "bug", "issues": issues, "verify": list(verify)}


def _draws(tmp_path):
    """Two draws, one per arm. With the graph: g1 raised by another unit and dropped by a verify record filed there,
    g2 kept but moved to the bugs already there (the base had it). Without: g3 dropped by the diff-only grounding, and
    the model's only print of it failed."""
    graph = {
        "issues": [],
        "pre_existing": [{"path": CART, "line": 81}],
        "notes": [],
        "stats": {
            "units": [
                _unit("u1", CART),
                _unit("u2", "shop/api.py", raised=[41, 81], verify=[{"path": CART, "line": 41, "kept": False}]),
                _unit("u3", CART, verify=[{"path": CART, "line": 81, "kept": True, "at_base": "yes"}]),
            ],
            "pre_gate_issues": [{"path": CART, "line": 41, "gate": "kept"}, {"path": CART, "line": 81, "gate": "kept"}],
            "unit_review": {"graph": True},
        },
    }
    plain = {
        "issues": [],
        "notes": [f"not on the change (diff only): x ({CART}:141)"],
        "stats": {"units": [_unit("u1", CART, raised=[141])], "unit_review": {"graph": False}},
    }
    failed = {"command": "bash -lc 'cat shop/cart.py'", "aggregated_output": "", "exit_code": 1}
    files = {
        "graph.json": json.dumps(graph),
        "plain.json": json.dumps(plain),
        "cov1.jsonl": json.dumps({"gold_id": "g1", "unit": "u1"}) + "\n" + json.dumps({"gold_id": "g2", "unit": "u3"}) + "\n",
        "cov2.jsonl": json.dumps({"gold_id": "g3", "unit": "u1"}) + "\n",
        "gold1.jsonl": json.dumps({"id": "g1", "path": CART, "line": 41})
        + "\n"
        + json.dumps({"id": "g2", "path": CART, "line": 80})
        + "\n",
        "gold2.jsonl": json.dumps({"id": "g3", "path": CART, "start": 140, "end": 142}) + "\n",
        "ev/1-1.jsonl": json.dumps({"type": "item.completed", "item": {"type": "command_execution", **failed}}) + "\n",
        "old_walk.py": OLD,
    }
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(text)
    runs = [
        {"answer": "graph.json", "coverage": "cov1.jsonl", "gold": "gold1.jsonl"},
        {"answer": "plain.json", "coverage": "cov2.jsonl", "gold": "gold2.jsonl", "events": "ev"},
        {"answer": "plain.json", "coverage": "cov2.jsonl", "gold": "gold1.jsonl", "arm": "bad"},  # g1 has no row: fine
    ]
    (tmp_path / "runs.jsonl").write_text("".join(json.dumps(r) + "\n" for r in runs))
    return tmp_path


def test_each_moved_row_is_counted_per_arm_with_its_reason(tmp_path):
    folder = _draws(tmp_path)
    old = beside.load_walk(str(folder / "old_walk.py"))
    arms, refused = beside.beside(old, beside.draws(str(folder / "runs.jsonl")), near=10, top=5)
    assert sorted(arms) == ["bad", "graph=False", "graph=True"] and not refused
    on, off = arms["graph=True"].to_dict(), arms["graph=False"].to_dict()
    assert on["stage"] == {"merged-away": {"verify": 1, "pre-existing": 1}} and on["read"] == {}
    assert on["why"] == {"raised_elsewhere": 2, "verify_elsewhere": 1, "pre_existing_at_base": 1}
    assert off["stage"] == {"merged-away": {"grounding": 1}} and off["read"] == {"lines": {"file": 1}}
    assert off["why"] == {"diff_only": 1, "read_failed": 1}


def test_the_walk_beside_itself_moves_nothing_and_a_refused_draw_is_counted(tmp_path, capsys):
    folder = _draws(tmp_path)
    (folder / "cov3.jsonl").write_text(json.dumps({"gold_id": "g1", "unit": "stand-in:1", "builder": "stand-in"}) + "\n")
    with (folder / "runs.jsonl").open("a") as f:
        f.write(json.dumps({"answer": "graph.json", "coverage": "cov3.jsonl", "gold": "gold1.jsonl"}) + "\n")
    out = folder / "out" / "counts.json"
    assert beside.main(["--old", uw.__file__, "--runs", str(folder / "runs.jsonl"), "--out", str(out)]) == 0
    counts = json.loads(out.read_text())
    assert all(a == b for arm in counts["arms"].values() for a, row in arm["stage"].items() for b in row)
    assert all(arm["why"].keys() <= {"raised_elsewhere"} for arm in counts["arms"].values())
    assert counts["refused"] == {"coverage rows from the stand-in builder": 1}
    printed = capsys.readouterr().out
    assert "== graph=True: 2 gold rows" in printed and "refused draws:" in printed and CART not in printed


def test_a_read_lost_by_parsing_or_by_the_cut_is_named():
    span = ("shop/cart.py", 1500, 1502)
    search = uw.Ran("bash -lc 'rg -n total shop/cart.py | cat'", "", 0)
    assert beside._read_lost([search], span) == "read_parse"
    whole = "".join(f"{i:6}\tx\n" for i in range(1, 3001))
    assert beside._read_lost([search, uw.Ran("bash -lc 'nl -ba shop/cart.py'", whole, 0)], span) == "read_cut"


def test_a_table_puts_the_stages_in_pipeline_order():
    text = beside.table(Counter({("verify", "kept"): 2, ("merged-away", "pre-existing"): 1}), uw.STAGES)
    head, first, second = text.splitlines()
    assert head.split()[3:] == ["pre-existing", "kept"] and first.split()[0] == "verify" and second.split()[0] == "merged-away"
    assert first.split()[1:] == [".", "2"] and second.split()[1:] == ["1", "."]
