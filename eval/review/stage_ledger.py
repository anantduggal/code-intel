"""Stage-loss ledger: for each gold a review missed, was it ever drafted, and which stage dropped it? Model-free.

A miss is the model's when no draft of any kind came near the gold. It is the pipeline's when a draft did and a later
stage lost it. This reads one review JSON per missed gold (the answer and its ``stats``) and names, in pipeline order:

- ``never-drafted``: no draft within ``near`` lines of the gold: no unit draft (``stats.units[].issues``), no claim
  before grounding (``stats.pre_gate_issues``: every whole-change draw and shard joined by place, the units' added
  claims, the address-all RISK answers), no address-all RISK answer at a placed item. ``hidden`` adds why a draft
  could have existed unrecorded: a redraw replaced a draw's answer (``stats.address_all.redraws``), a looped draw was
  asked again (``stats.model_loops``), or a unit's numbers were asked again (``address_redraws``);
- ``union``: a unit or address-all draft came near it, but no claim before grounding did (lost where the drafts join);
- ``grounding``: claims came near it, and grounding demoted every one (``gate`` is not ``kept``);
- each extra gate a pin records (``--gate NAME=stats.key``: a list of records with ``path``, ``line`` and ``kept``;
  the None gate and the fold of later pins): it saw claims near the gold and kept none;
- ``pre-existing``: grounded, then moved to the bugs already there (``pre_existing``);
- ``merged-away``: grounded, but not among the issues, the bugs already there or the graph flags (folded into another);
- ``flags-cut``: only among ``graph_flags`` (``--flags-last`` keeps few code-intel flags among the issues);
- ``final-cut``: among the issues, below the ``top`` the scorer reads; ``disputed`` when the other family said no;
- ``kept``: in the top at the gold: the location was there, and the judge decided.

"Near" is the scorer's rule: the same file, within ``near`` lines of the gold's span or of one of its ``sites``.

Whatever a pin names its records, each row also says WHERE in the review JSON any item with a ``path`` and ``line``
sat near the gold (``near_at``: key paths such as ``stats.units[].issues[]``, never a value; a key that is not a plain
identifier shows as ``<key>``), and the counts tally them. So the ledger reads a pin whose field names differ from the
ones above: its stages show up as key paths even before the stage list is adapted to them.

    python -m eval.review.stage_ledger --runs rows.jsonl [--near 10] [--top 5] [--gate none=stats.none_gate] [--out ledger.jsonl]

``--runs``: one line per missed gold, ``{"review": path, "gold": [path, lo, hi] | {"path", "start", "end"}, "sites"?:
[[path, lo, hi], ...], "id"? | "defect"? | "gold_id"?, "arm"?}`` (a relative path from the runs file's folder). It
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
    "pre-existing",
    "merged-away",
    "flags-cut",
    "final-cut",
    "kept",
)

Span = tuple[str, int, int]


@dataclass(frozen=True)
class Gold:
    """One missed gold: its spans (the gold and its accepted sites) and its id."""

    id: str
    spans: tuple[Span, ...]
    arm: str = ""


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
    return Gold(str(gid), tuple(dict.fromkeys(spans)), str(row.get("arm") or ""))


def near(item: Any, gold: Gold, n: int) -> bool:
    """Whether *item* (a dict with ``path`` and ``line``) is within *n* lines of one of *gold*'s spans."""
    if not isinstance(item, dict) or item.get("line") is None:
        return False
    where = str(item.get("path") or "").removeprefix("./").removeprefix("a/").removeprefix("b/")
    line = int(item["line"])
    return any(where == p and a - n <= line <= b + n for p, a, b in gold.spans)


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
    out.hidden = [name for name, count in (("address-redraw", redraws), ("loop-redraw", loops), ("unit-redraw", unit_redraws)) if count]
    return out


def _risk_near(record: dict[str, Any], gold: Gold, n: int) -> bool:
    """A RISK answer to a numbered item placed near the gold (the item's ``path`` and ``line``)."""
    items = {str(i.get("n")): i for i in record.get("items") or [] if isinstance(i, dict)}
    risks = [a for a in record.get("answers") or [] if isinstance(a, dict) and a.get("verdict") == "RISK"]
    return any(near(items.get(str(a.get("n"))), gold, n) for a in risks)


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
    for name, key in gates.items():
        seen = [r for r in _get(review, key) or [] if near(r, gold, near_lines)]
        if seen and not any(r.get("kept") for r in seen):
            return name
    return _after_gates(review, gold, near_lines, top)


def _after_gates(review: dict[str, Any], gold: Gold, n: int, top: int) -> str:
    ranks = [k for k, i in enumerate(review.get("issues") or []) if near(i, gold, n)]
    if ranks:
        return "kept" if min(ranks) < top else "final-cut"
    if any(near(i, gold, n) for i in review.get("pre_existing") or []):
        return "pre-existing"
    return "flags-cut" if any(near(i, gold, n) for i in review.get("graph_flags") or []) else "merged-away"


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
    row: dict[str, Any] = {"id": gold.id, "arm": gold.arm, "stage": stage, "drafted_in": found.sources, "hidden": found.hidden}
    row["near_at"] = near_at(review, gold, near_lines)
    if stage == "final-cut":
        row["disputed"] = disputed(review, gold, near_lines)
    return row


def counts(rows: Sequence[dict[str, Any]], stages: Sequence[str]) -> dict[str, Any]:
    """Per arm: golds by stage, drafted against never drafted, the hidden reasons among the never drafted, the draft
    sources among the drafted, and the final cuts that were disputes."""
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
            "drafted_in": dict(Counter(s for r in mine for s in r["drafted_in"])),
            "final_cut_disputed": sum(bool(r.get("disputed")) for r in mine),
            "near_at": dict(sorted(Counter(k for r in mine for k in r.get("near_at") or []).items())),
        }
    return out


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
