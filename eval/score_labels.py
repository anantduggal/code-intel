#!/usr/bin/env python3
"""Score a built graph against the hand-labelled rows in eval/labels/.

Usage (from the repo root, after building the subject repo at the sha named in the label file):
    uv run --python 3.12 python eval/score_labels.py --db <graph.db> --repo click

Reports, for each `<repo>-dead*.tsv` (`dead` = rows the baseline tool called dead; `dead-confirmed` = the
confirmed-dead tier after the name-read rule, labelled in full):
  * precision on labelled rows the graph still calls dead (labelled dead / still dead),
  * labelled-dead rows the graph no longer calls dead (lost true positives; should be 0),
  * the current dead-symbol count, for context.
and for each `<repo>-calls-<sample>.tsv` (a labelled sample of CALLS edges: `fuzzy` = baseline name-only
edges, `receiver` = receiver-typed edges added later):
  * how many labelled edges are now resolved at each tier, or gone,
  * how many labelled-wrong edges are gone, and precision of the labelled edges that remain.
Labels are per row and fixed to the subject repo's sha; the tool under test may change.
"""

from __future__ import annotations

import argparse
import csv
import json
from collections import Counter
from pathlib import Path

import kuzu

from code_intel.db import open_database
from code_intel.freshness.revisions import resolve_graph
from code_intel.models import is_nested_def

SYMBOL_KINDS = ("Function", "Method", "Class", "Constant")
LABELS = Path(__file__).resolve().parent / "labels"


def _rows(path: Path) -> list[dict[str, str]]:
    with open(path, encoding="utf-8") as f:
        return list(csv.DictReader(f, delimiter="\t"))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--db", required=True, help="graph.db built from the subject repo at the labelled sha")
    ap.add_argument("--repo", required=True, help="label set name, e.g. click, rich, code-intel")
    ap.add_argument("--json", action="store_true", help="print one JSON object instead of text")
    args = ap.parse_args()

    # A build publishes the database under <state>/graphs/<revision>/, not at the --db path itself.
    conn = kuzu.Connection(open_database(resolve_graph(args.db), read_only=True))

    status: dict[str, str] = {}
    res = conn.execute("MATCH (n:CodeNode) RETURN n.qualified_name, n.kind, n.metadata")
    dead_now = 0
    while res.has_next():
        qn, kind, meta = res.get_next()
        st = (json.loads(meta) if meta else {}).get("dead_status", "")
        status[qn] = st
        if st == "dead" and kind in SYMBOL_KINDS:
            dead_now += 1

    edges: dict[tuple[str, str], str] = {}
    res = conn.execute(
        "MATCH (a:CodeNode)-[r:CodeRelation]->(b:CodeNode) WHERE r.type = 'CALLS' "
        "RETURN a.qualified_name, a.id, b.qualified_name, b.id, r.metadata"
    )
    # callee -> [(caller qualified name, tier)] for callers that are nested defs (``outer.inner``)
    nested_callers: dict[str, list[tuple[str, str]]] = {}
    while res.has_next():
        src, src_id, dst, dst_id, meta = res.get_next()
        tier = (json.loads(meta) if meta else {}).get("resolution_tier", "")
        # Labels name symbols by qualified name; module callers (File nodes) have none, so by node id.
        edges[(src or src_id, dst or dst_id)] = tier
        if src and is_nested_def(src_id, src_id.rsplit(":", 1)[-1]):
            nested_callers.setdefault(dst or dst_id, []).append((src, tier))

    out: dict[str, object] = {"repo": args.repo, "dead_symbols_now": dead_now}

    for sheet in sorted(LABELS.glob(f"{args.repo}-dead*.tsv")):
        dead_rows = _rows(sheet)
        missing = [r["symbol_id"] for r in dead_rows if r["symbol_id"] not in status]
        still = [r for r in dead_rows if status.get(r["symbol_id"]) == "dead"]
        tp_still = sum(r["label"] == "dead" for r in still)
        true_dead = [r for r in dead_rows if r["label"] == "dead"]
        lost = [r["symbol_id"] for r in true_dead if status.get(r["symbol_id"]) != "dead"]
        out[sheet.stem.removeprefix(args.repo + "-")] = {
            "labelled": len(dead_rows),
            "labelled_true_dead": len(true_dead),
            "baseline_precision": round(len(true_dead) / len(dead_rows), 3) if dead_rows else None,
            "still_dead": len(still),
            "precision_on_still_dead": round(tp_still / len(still), 3) if still else None,
            "lost_true_dead": lost,
            "missing_from_graph": missing,
            "fp_removed": sum(r["label"] == "alive" for r in dead_rows) - sum(r["label"] == "alive" for r in still),
            "remaining_fp_reasons": dict(Counter(r["reason"] for r in still if r["label"] == "alive")),
        }

    for sheet in sorted(LABELS.glob(f"{args.repo}-calls-*.tsv")):
        call_rows = _rows(sheet)
        fate = Counter()
        remaining = []
        wrong_gone = 0
        for r in call_rows:
            tier = edges.get((r["caller"], r["callee"]))
            if not tier and any(s.startswith(r["caller"] + ".") for s, _ in nested_callers.get(r["callee"], ())):
                # The call sits in a def nested in the labelled caller: the edge now comes from that def (since
                # 2026-12-16), so the labelled edge is kept, not gone.
                tier = "moved to its nested def"
            fate[tier or "gone"] += 1
            if tier:
                remaining.append(r)
            elif r["label"] == "wrong":
                wrong_gone += 1
        correct_remaining = sum(r["label"] == "correct" for r in remaining)
        out["calls_" + sheet.stem.removeprefix(f"{args.repo}-calls-")] = {
            "labelled": len(call_rows),
            "labelled_correct": sum(r["label"] == "correct" for r in call_rows),
            "now_by_tier": dict(fate),
            "labelled_wrong_gone": wrong_gone,
            "precision_of_remaining": round(correct_remaining / len(remaining), 3) if remaining else None,
        }

    if args.json:
        print(json.dumps(out, sort_keys=True))
        return
    print(f"[{args.repo}] dead symbols now: {dead_now}")
    for key in sorted(k for k in out if k.startswith("dead") and isinstance(out[k], dict)):
        d = out[key]
        print(f"  {key} labels: {d['labelled']} rows, {d['labelled_true_dead']} truly dead "
              f"(precision when labelled {d['baseline_precision']})")
        print(f"    still dead: {d['still_dead']}; precision on those: {d['precision_on_still_dead']}; "
              f"false positives removed: {d['fp_removed']}; lost true dead: {len(d['lost_true_dead'])} "
              f"{d['lost_true_dead']}; missing from graph: {len(d['missing_from_graph'])}")
        print(f"    remaining false-positive reasons: {d['remaining_fp_reasons']}")
    for key in sorted(k for k in out if k.startswith("calls_")):
        c = out[key]
        print(f"  {key.removeprefix('calls_')}-call labels: {c['labelled']} rows ({c['labelled_correct']} correct); "
              f"now by tier: {c['now_by_tier']}; labelled-wrong gone: {c['labelled_wrong_gone']}; "
              f"precision of remaining: {c['precision_of_remaining']}")


if __name__ == "__main__":
    main()
