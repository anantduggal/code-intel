"""Stage-loss ledger: for each gold a review missed, was it ever drafted, and which stage dropped it? Model-free.

A miss is the model's when no draft of any kind came near the gold. It is the pipeline's when a draft did and a later
stage lost it. This reads one review JSON per missed gold (the answer and its ``stats``) and names, in pipeline order:

- ``never-drafted``: no draft within ``near`` lines of the gold: no unit draft (``stats.units[].issues``), no claim
  before grounding (``stats.pre_gate_issues``: every whole-change draw and shard joined by place, the units' added
  claims, the address-all RISK answers), no address-all RISK answer at a placed item. ``hidden`` adds why a draft
  could have existed unrecorded: a redraw replaced a draw's answer (``stats.address_all.redraws``), a looped draw was
  asked again (``stats.model_loops``), a unit's numbers were asked again (``address_redraws``), a unit whose span
  holds the gold never answered (``unit-unanswered``), or a unit that never answered sits in the gold's file with no
  span in the report, so whether it held the gold is open (``unit-unanswered-in-file``). A unit never answers when no
  call of it fits the line (``base_over``: no call made, and no record) or when no draw of it answered
  (``stats.units_failed``). ``units_at`` says how many units' spans hold the gold and their verdicts (``silent``: never
  answered), so a gold every covering unit answered "no bug" is told from one no unit was asked about;
- ``union``: a unit or address-all draft came near it, but no claim before grounding did (lost where the drafts join);
- ``grounding``: claims came near it, and grounding demoted every one (``gate`` is not ``kept``);
- then the grounded claims' fate, read from the last stage back (the claim that got furthest names the loss; a stage
  a review does not record never matches):
  - ``merged-away``: none of the below (folded into another claim when the answer was assembled);
  - ``pre-existing``: moved to the bugs already there (``pre_existing``);
  - ``unit-verify``: the unit review's own verify calls dropped it (``stats.units[].verify``, ``kept`` false);
  - ``whole-verify``: the whole-change verify demoted it to a question (``stats.whole_verify.records``, ``action``);
  - each extra gate a pin records (``--gate NAME=stats.key``: records with ``path``, ``line`` and ``kept`` or
    ``action``);
  - ``flags-cut``: only among ``graph_flags`` (``--flags-last`` keeps few code-intel flags among the issues);
  - ``none-gate``: the None gate moved it to a question (its note: "QUESTION (code-intel shows no None reaching
    path:line)");
  - ``fold``: the fold (``folded``) merged it into a final issue within :data:`FOLD_LINES` lines, out of the
    scorer's reach;
  - ``final-cut``: among the issues, below the ``top`` the scorer reads; ``disputed`` when the other family said no;
- ``kept``: in the top at the gold: the location was there, and the judge decided.

"Near" is the scorer's rule: the same file, within ``near`` lines of the gold's span or of one of its ``sites``.

Whatever a pin names its records, each row also says WHERE in the review JSON any item with a ``path`` and ``line``
sat near the gold (``near_at``: key paths such as ``stats.units[].issues[]``, never a value; a key that is not a plain
identifier shows as ``<key>``), and the counts tally them. So the ledger reads a pin whose field names differ from the
ones above: its stages show up as key paths even before the stage list is adapted to them.

``items_at`` reads a split review (address-all with numbered items, its calls cut into shards and its rows into
parts): for the numbered facts and flags placed at the gold, how many there were, how many were asked nowhere, the
verdicts their answers gave (RISK, SAFE, unanswered), the shards and split parts those answers came from, and how many
shards the units holding the gold were split into. A gold with facts at it that came back SAFE is the model's miss
with the evidence in front of it; one whose facts were asked nowhere or left unanswered is the pipeline's.

    python -m eval.review.stage_ledger --runs rows.jsonl [--near 10] [--top 5] [--gate none=stats.none_gate] [--out ledger.jsonl]

``--runs``: one line per missed gold, ``{"review": path, "gold": [path, lo, hi] | {"path", "start", "end"}, "sites"?:
[[path, lo, hi], ...], "id"? | "defect"? | "gold_id"?, "arm"?, "valid"?}`` (``"valid": false``: an INVALID draw, counted
under its arm with " (INVALID)", never mixed with the valid ones) (a relative path from the runs file's folder). It
prints counts only: per arm, golds by stage, drafted against never drafted, and the hidden reasons among the never
drafted. ``--out`` (rows with the stage and the draft sources, no text) stays next to the data.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

STAGES = (
    "never-drafted",
    "union",
    "grounding",
    "merged-away",
    "pre-existing",
    "unit-verify",
    "whole-verify",
    "flags-cut",
    "none-gate",
    "fold",
    "final-cut",
    "kept",
)
FOLD_LINES = 3  # code_intel.review.fold.LINES: a ranked issue this close to a better-ranked one folds into it
_NONE_NOTE = re.compile(r"^QUESTION \(code-intel shows no None reaching (?P<path>.+):(?P<line>\d+)\)")

Span = tuple[str, int, int]


@dataclass(frozen=True)
class Gold:
    """One missed gold: its spans (the gold and its accepted sites) and its id."""

    id: str
    spans: tuple[Span, ...]
    arm: str = ""
    valid: bool = True  # False: the draw was INVALID (counted apart, never mixed with the valid ones)


def _span(value: Any) -> Span:
    if isinstance(value, dict):
        start = value.get("start", value.get("lo", value.get("line")))
        if start is None:
            raise ValueError(f"a gold span needs path and start/end, lo/hi or line: {sorted(value)}")
        end = value.get("end", value.get("hi"))
        return str(value["path"]), int(start), int(end if end is not None else start)
    path, lo, hi = value
    return str(path), int(lo), int(hi or lo)


def gold_of(row: dict[str, Any]) -> Gold:
    """A runs row's gold: ``gold`` and its ``sites``, the id from ``id``, ``defect`` or ``gold_id``."""
    spans = (_span(row["gold"]), *(_span(s) for s in row.get("sites") or []))
    gid = row.get("id", row.get("defect", row.get("gold_id", "")))
    return Gold(str(gid), tuple(dict.fromkeys(spans)), str(row.get("arm") or ""), row.get("valid", True) is not False)


def near(item: Any, gold: Gold, n: int) -> bool:
    """Whether *item* (a dict with ``path`` and ``line``) is within *n* lines of one of *gold*'s spans."""
    if not isinstance(item, dict) or item.get("line") is None:
        return False
    where = _clean(item.get("path"))
    line = int(item["line"])
    return any(where == p and a - n <= line <= b + n for p, a, b in gold.spans)


def _clean(path: Any) -> str:
    return str(path or "").removeprefix("./").removeprefix("a/").removeprefix("b/")


def _units(stats: dict[str, Any]) -> list[dict[str, Any]]:
    units = stats.get("units") or []
    return list(units.values()) if isinstance(units, dict) else [u for u in units if isinstance(u, dict)]


def _get(node: Any, dotted: str) -> Any:
    for part in dotted.split("."):
        node = node.get(part) if isinstance(node, dict) else None
    return node


@dataclass
class Draft:
    """Where drafts came near one gold, and what could have hidden one."""

    sources: list[str] = field(default_factory=list)
    hidden: list[str] = field(default_factory=list)


def drafts(review: dict[str, Any], gold: Gold, n: int) -> Draft:
    """The draft sources near *gold* (unit, claim, address-RISK), and the hidden reasons a draft may be unrecorded."""
    stats = review.get("stats") or {}
    out = Draft()
    if any(near(i, gold, n) for u in _units(stats) for i in u.get("issues") or []):
        out.sources.append("unit")
    if any(near(c, gold, n) for c in stats.get("pre_gate_issues") or []):
        out.sources.append("claim")
    if _risk_near(stats.get("address_all") or {}, gold, n):
        out.sources.append("address-risk")
    redraws = ((stats.get("address_all") or {}).get("redraws") or {}).get("count") or 0
    loops = (stats.get("model_loops") or {}).get("redrawn") or 0
    unit_redraws = sum(len(u.get("address_redraws") or []) for u in _units(stats))
    cover = units_at(stats, gold)
    out.hidden = [
        name
        for name, count in (
            ("address-redraw", redraws),
            ("loop-redraw", loops),
            ("unit-redraw", unit_redraws),
            ("unit-unanswered", cover["verdicts"].get("silent", 0)),
            ("unit-unanswered-in-file", cover["silent_in_file"]),
        )
        if count
    ]
    return out


def _ids(value: Any) -> list[str]:
    """Unit ids from a map keyed by id (``base_over``: id -> prompt size) or a list of ids or of records."""
    if isinstance(value, dict):
        return [str(k) for k in value]
    return [str(v.get("unit") or v.get("id")) if isinstance(v, dict) else str(v) for v in value or []]


def silent_units(stats: dict[str, Any]) -> dict[str, str]:
    """The units that never answered, id -> file: ``base_over`` (no call of it fits the line, so none was made; the
    report keeps no record of it) and ``units_failed`` (no draw answered). The graph's unit id starts with the file
    (``path:qual:Kind``, ``path:<module>``)."""
    over = [*_ids(_get(stats, "unit_review.base_over")), *_ids(_get(stats, "address_all.units.base_over"))]
    out = {uid: uid.split(":", 1)[0] for uid in over}
    for failed in stats.get("units_failed") or []:
        if isinstance(failed, dict) and failed.get("unit"):
            out[str(failed["unit"])] = str(failed.get("path") or str(failed["unit"]).split(":", 1)[0])
    return out


def units_at(stats: dict[str, Any], gold: Gold) -> dict[str, Any]:
    """The units around *gold*: how many units' spans hold it, their verdicts (``silent``: never answered), how many
    units that never answered sit in the gold's file with no span in the report, and how the holding units answered
    the unit questions (:func:`answered_at`). Counts and question keys only, never an answer's text."""
    silent = silent_units(stats)
    holding = [u for u in _units(stats) if _holds(u, gold)]
    spanned = {str(u.get("id")) for u in _units(stats) if u.get("span")}
    files = {p for p, _, _ in gold.spans}
    return {
        "covering": len(holding),
        "verdicts": dict(Counter("silent" if str(u.get("id")) in silent else str(u.get("verdict") or "none") for u in holding)),
        "silent_in_file": sum(1 for uid, path in silent.items() if uid not in spanned and _clean(path) in files),
    } | answered_at(stats, holding)


def _draws(unit: dict[str, Any]) -> list[dict[str, Any]]:
    """A unit record's per-draw answers to the unit questions (``answers``: one {question key: line} per answered
    draw)."""
    return [d for d in unit.get("answers") or [] if isinstance(d, dict)]


def answered_at(stats: dict[str, Any], holding: list[dict[str, Any]]) -> dict[str, Any]:
    """How the units holding the gold answered the unit questions: the draws recorded, each question key by the draws
    that answered it (a non-empty line), and the keys no such draw answered. The questions asked are the keys any unit
    of the review answered (every unit gets the same question set). Empty when the review records no answers."""
    asked = {str(k) for u in _units(stats) for d in _draws(u) for k in d}
    draws = [d for u in holding for d in _draws(u)]
    answered = Counter(str(k) for d in draws for k, v in d.items() if str(v or "").strip())
    return {
        "answer_draws": len(draws),
        "answered": dict(sorted(answered.items())),
        "unanswered": sorted(asked - set(answered)) if draws else [],
    }


def _answers(record: dict[str, Any]) -> list[dict[str, Any]]:
    """Every answer to a numbered item: the whole-change draws' and the units' (``address_all.units.answers``)."""
    units = record.get("units") or {}
    return [a for a in [*(record.get("answers") or []), *(units.get("answers") or [])] if isinstance(a, dict)]


def _risk_near(record: dict[str, Any], gold: Gold, n: int) -> bool:
    """A RISK answer to a numbered item placed near the gold (the item's ``path`` and ``line``)."""
    items = {str(i.get("n")): i for i in record.get("items") or [] if isinstance(i, dict)}
    return any(a.get("verdict") == "RISK" and near(items.get(str(a.get("n"))), gold, n) for a in _answers(record))


def items_at(stats: dict[str, Any], gold: Gold, n: int) -> dict[str, Any]:
    """The numbered items (address-all facts and flags) placed near *gold*, and what became of them: how many, how
    many were asked nowhere (in no whole-change call and no unit's), the verdicts their answers gave (unanswered:
    none), the shards and split parts those answers came from, and how many shards the units holding the gold were
    split into. Counts only."""
    record = stats.get("address_all") or {}
    units = record.get("units") or {}
    ns = {str(i.get("n")) for i in record.get("items") or [] if isinstance(i, dict) and near(i, gold, n)}
    asked = {str(x) for x in record.get("asked_whole") or []} | {str(x) for xs in (units.get("asked") or {}).values() for x in xs}
    mine = [a for a in _answers(record) if str(a.get("n")) in ns]
    holding = [str(u.get("id")) for u in _units(stats) if _holds(u, gold)]
    return {
        "items": len(ns),
        "asked_nowhere": len(ns - asked) if asked else None,
        "verdicts": dict(Counter(str(a.get("verdict") or "unanswered") for a in mine)),
        "shards": sorted({int(a["shard"]) for a in mine if isinstance(a.get("shard"), int)}),
        "split_parts": sorted({int(a["part"]) for a in mine if isinstance(a.get("part"), int)}),
        "unit_shards": max([int((units.get("shards") or {}).get(u, 1)) for u in holding] or [0]),
    }


def _holds(unit: dict[str, Any], gold: Gold) -> bool:
    lo, hi = [*(unit.get("span") or []), 0, -1][:2]
    return any(_clean(unit.get("path")) == p and lo <= b and a <= hi for p, a, b in gold.spans)


def first_loss(review: dict[str, Any], gold: Gold, *, near_lines: int, top: int, gates: dict[str, str]) -> str:
    """The first stage that lost *gold* in this review (:data:`STAGES`, with the extra *gates* after grounding)."""
    stats = review.get("stats") or {}
    found = drafts(review, gold, near_lines)
    claims = [c for c in stats.get("pre_gate_issues") or [] if near(c, gold, near_lines)]
    if not found.sources:
        return "never-drafted"
    if not claims:
        return "union"
    if not any(c.get("gate") == "kept" for c in claims):
        return "grounding"
    return _fate(review, gold, [c for c in claims if c.get("gate") == "kept"], near_lines, top, gates)


def _fate(review: dict[str, Any], gold: Gold, grounded: list[dict[str, Any]], n: int, top: int, gates: dict[str, str]) -> str:
    """Where the grounded claims near *gold* ended, read from the last stage back, so the stage that removed the claim
    that got furthest names the loss. A stage a review does not record never matches (n/a)."""
    ranks = [k for k, i in enumerate(review.get("issues") or []) if near(i, gold, n)]
    if ranks:
        return "kept" if min(ranks) < top else "final-cut"
    late = (
        ("fold", lambda: _folded(review, grounded)),
        ("none-gate", lambda: _noted(review, gold, n)),
        ("flags-cut", lambda: any(near(i, gold, n) for i in review.get("graph_flags") or [])),
        ("whole-verify", lambda: _dropped(((review.get("stats") or {}).get("whole_verify") or {}).get("records"), gold, n)),
        ("unit-verify", lambda: _dropped(_verify_records(review), gold, n)),
        ("pre-existing", lambda: any(near(i, gold, n) for i in review.get("pre_existing") or [])),
        *((name, lambda key=key: _dropped(_get(review, key), gold, n)) for name, key in gates.items()),
    )
    return next((name for name, removed in late if removed()), "merged-away")


def _kept(record: dict[str, Any]) -> bool:
    return bool(record.get("kept")) or record.get("action") == "keep"


def _dropped(records: Any, gold: Gold, n: int) -> bool:
    """Records (path, line, and ``kept`` or ``action``) near *gold*, none of which kept it."""
    seen = [r for r in records or [] if isinstance(r, dict) and near(r, gold, n)]
    return bool(seen) and not any(_kept(r) for r in seen)


def _verify_records(review: dict[str, Any]) -> list[dict[str, Any]]:
    stats = review.get("stats") or {}
    return [v for u in _units(stats) for v in u.get("verify") or []] + list(stats.get("unit_review_unplaced_verify") or [])


def _noted(review: dict[str, Any], gold: Gold, n: int) -> bool:
    """The None gate moved an issue near *gold* to the notes as a question."""
    hits = (_NONE_NOTE.match(str(note)) for note in review.get("notes") or [])
    return any(m is not None and near({"path": m.group("path"), "line": int(m.group("line"))}, gold, n) for m in hits)


def _folded(review: dict[str, Any], grounded: list[dict[str, Any]]) -> bool:
    """The fold ran (``folded``) and a final issue sits within :data:`FOLD_LINES` of a grounded claim near the gold:
    the claim was merged into it, a place the scorer may not count as the gold's."""
    if not review.get("folded"):
        return False
    final = review.get("issues") or []
    return any(
        i.get("path") == c.get("path") and abs(int(i.get("line") or 0) - int(c.get("line") or 0)) <= FOLD_LINES
        for c in grounded
        for i in final
    )


def disputed(review: dict[str, Any], gold: Gold, n: int) -> bool:
    """Whether the best-ranked issue near *gold* is one the other family said no to (ranked after the others)."""
    at = [i for i in review.get("issues") or [] if near(i, gold, n)]
    return bool(at) and bool(at[0].get("disputed") or (at[0].get("check") or {}).get("verdict") == "no")


_PLAIN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,40}$")


def _placed(node: Any, path: str = "") -> Iterator[tuple[str, dict[str, Any]]]:
    """Every dict with a ``path`` and a ``line`` in *node*, with its key path (``[]`` for a list item, ``<key>`` for a
    key that is not a plain identifier)."""
    if isinstance(node, dict):
        if "path" in node and "line" in node:
            yield path, node
        for k, v in node.items():
            key = str(k) if _PLAIN.match(str(k)) else "<key>"
            yield from _placed(v, f"{path}.{key}" if path else key)
    elif isinstance(node, list):
        for v in node:
            yield from _placed(v, f"{path}[]")


def near_at(review: dict[str, Any], gold: Gold, n: int) -> list[str]:
    """The key paths of the review JSON where an item sat near *gold*: every stage that held it, by its own name."""
    return sorted({where for where, item in _placed(review) if near(item, gold, n)})


def ledger_row(review: dict[str, Any], gold: Gold, *, near_lines: int, top: int, gates: dict[str, str]) -> dict[str, Any]:
    """One gold's row: its stage, its draft sources, the hidden reasons, where in the JSON items sat near it, and
    whether a final cut was a dispute."""
    stage = first_loss(review, gold, near_lines=near_lines, top=top, gates=gates)
    found = drafts(review, gold, near_lines)
    arm = gold.arm if gold.valid else f"{gold.arm or '-'} (INVALID)"
    row: dict[str, Any] = {"id": gold.id, "arm": arm, "stage": stage, "drafted_in": found.sources, "hidden": found.hidden}
    row["near_at"] = near_at(review, gold, near_lines)
    row["items_at"] = items_at(review.get("stats") or {}, gold, near_lines)
    row["units_at"] = units_at(review.get("stats") or {}, gold)
    if stage == "final-cut":
        row["disputed"] = disputed(review, gold, near_lines)
    return row


def counts(rows: Sequence[dict[str, Any]], stages: Sequence[str]) -> dict[str, Any]:
    """Per arm: golds by stage, drafted against never drafted, the hidden reasons among the never drafted and their
    units (:func:`_cover`), the draft sources among the drafted, and the final cuts that were disputes."""
    out: dict[str, Any] = {}
    by_arm: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        by_arm[r["arm"] or "-"].append(r)
    for arm, mine in sorted(by_arm.items()):
        stage = Counter(r["stage"] for r in mine)
        never = [r for r in mine if r["stage"] == "never-drafted"]
        out[arm] = {
            "golds": len(mine),
            "never_drafted": len(never),
            "drafted_then_dropped": sum(stage[s] for s in stages if s not in ("never-drafted", "kept")),
            "kept_at_gold": stage["kept"],
            "by_stage": {s: stage[s] for s in stages if stage[s]},
            "never_drafted_hidden": dict(Counter(h for r in never for h in r["hidden"] or ["none"])),
            "never_drafted_units": dict(Counter(_cover(r.get("units_at") or {}) for r in never)),
            "never_drafted_answers": _answer_counts(never),
            "drafted_in": dict(Counter(s for r in mine for s in r["drafted_in"])),
            "final_cut_disputed": sum(bool(r.get("disputed")) for r in mine),
            "near_at": dict(sorted(Counter(k for r in mine for k in r.get("near_at") or []).items())),
            "items_at": _items_counts(mine),
        }
    return out


def _answer_counts(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Over the never-drafted golds whose holding units recorded answers: how many, and per question key, how many
    golds had it answered by some draw and how many had it answered by none."""
    at = [r.get("units_at") or {} for r in rows]
    with_draws = [a for a in at if a.get("answer_draws")]
    return {
        "golds_with_answer_draws": len(with_draws),
        "answered": dict(sorted(Counter(k for a in with_draws for k in a.get("answered") or {}).items())),
        "unanswered": dict(sorted(Counter(k for a in with_draws for k in a.get("unanswered") or []).items())),
    }


def _cover(at: dict[str, Any]) -> str:
    """A never-drafted gold's units: none held it (``no-unit``), one that held it never answered (``unit-silent``),
    or every one that held it answered (``units-answered``: the model was asked about the gold's code and said nothing
    near it)."""
    if not at.get("covering"):
        return "no-unit"
    return "unit-silent" if (at.get("verdicts") or {}).get("silent") else "units-answered"


def _items_counts(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Over the golds: how many had numbered items placed at them, the verdicts of those items' answers, how many
    items were asked nowhere, and how many golds sat in a unit split into shards or were answered in a split part."""
    at = [r["items_at"] for r in rows if r.get("items_at")]
    return {
        "golds_with_items": sum(bool(a["items"]) for a in at),
        "verdicts": dict(sum((Counter(a["verdicts"]) for a in at), Counter())),
        "asked_nowhere": sum(a["asked_nowhere"] or 0 for a in at),
        "golds_in_split_units": sum(a["unit_shards"] > 1 for a in at),
        "golds_answered_in_split_parts": sum(bool(a["split_parts"]) for a in at),
    }


def _gates(specs: Sequence[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for spec in specs:
        name, _, key = spec.partition("=")
        if not name or not key:
            raise ValueError(f"--gate NAME=stats.key, not {spec!r}")
        out[name] = key
    return out


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m eval.review.stage_ledger", description="Was each missed gold ever drafted, and which stage dropped it? Counts only."
    )
    parser.add_argument("--runs", required=True, help="JSON lines, one per missed gold: {review, gold, sites?, id?, arm?}")
    parser.add_argument("--near", type=int, default=10, help="the scorer's location window, in lines (default 10)")
    parser.add_argument("--top", type=int, default=5, help="how many issues the scorer reads (default 5)")
    parser.add_argument(
        "--gate", action="append", default=[], help="an extra gate after grounding: NAME=dotted.key (records with path, line, kept)"
    )
    parser.add_argument("--out", help="the per-gold rows (stage and sources, no text): keep it next to the data")
    args = parser.parse_args(argv)
    gates = _gates(args.gate)
    base = Path(args.runs).parent
    rows = []
    for line in Path(args.runs).read_text().splitlines():
        if line.strip():
            row = json.loads(line)
            review = json.loads((base / row["review"]).read_text())
            rows.append(ledger_row(review, gold_of(row), near_lines=args.near, top=args.top, gates=gates))
    if args.out:
        Path(args.out).write_text("".join(json.dumps(r) + "\n" for r in rows))
    stages = [*STAGES[:3], *gates, *STAGES[3:]]
    print(json.dumps({"stages": stages, "arms": counts(rows, stages)}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
