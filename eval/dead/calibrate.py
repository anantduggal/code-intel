"""Calibrate the deletion oracle on the hand labels (eval/labels/<repo>-dead*.tsv; two blind labellers, kappa 1.00).

The oracle is only worth its precision numbers if it agrees with careful humans. Mapping:
    human dead   <-> oracle dead
    human alive  <-> oracle alive | test_only | unused_export   (all "do not delete")
    oracle unsure counts as neither: reported, and it is the conservative miss
The dangerous disagreement is oracle=dead where a human found a use (it would inflate a tool's precision); it is
listed row by row.

    PYTHONPATH=. ../venvs/oracle/bin/python -m eval.dead.calibrate --repo click
"""

from __future__ import annotations

import argparse
import csv
import json
from collections import Counter
from pathlib import Path

from eval.dead.deletion import grade_keys
from eval.dead.fixtures import FIXTURES, WORK

LABELS = Path(__file__).resolve().parents[1] / "labels"
NOT_DEAD = {"alive", "test_only", "unused_export"}


def label_rows(repo: str) -> list[dict]:
    rows: dict[str, dict] = {}
    for sheet in sorted(LABELS.glob(f"{repo}-dead*.tsv")):
        with open(sheet, encoding="utf-8") as f:
            for r in csv.DictReader(f, delimiter="\t"):
                qual = r["symbol_id"].split(":", 1)[1]
                key = f"{r['file_path']}::{qual}"
                rows.setdefault(
                    key, {"key": key, "label": r["label"], "reason": r["reason"], "evidence": r["evidence"], "sheet": sheet.stem}
                )
    return list(rows.values())


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", required=True, choices=sorted(FIXTURES))
    args = ap.parse_args()
    fx = FIXTURES[args.repo]
    rows = label_rows(args.repo)
    verdicts = grade_keys(fx, [r["key"] for r in rows], WORK / "deletion" / f"{fx.name}.jsonl")
    table: Counter = Counter()
    dangerous, conservative = [], []
    for r in rows:
        v = verdicts.get(r["key"])
        ov = v.verdict if v else "missing"
        table[(r["label"], ov)] += 1
        if r["label"] == "alive" and ov == "dead":
            dangerous.append({"key": r["key"], "human_reason": r["reason"], "human_evidence": r["evidence"]})
        if r["label"] == "dead" and ov != "dead":
            conservative.append({"key": r["key"], "oracle": ov, "why": v.reason if v else ""})
    agree = sum(n for (h, o), n in table.items() if (h == "dead" and o == "dead") or (h == "alive" and o in NOT_DEAD))
    out = {
        "repo": args.repo,
        "rows": len(rows),
        "agree": agree,
        "table": {f"human={h} oracle={o}": n for (h, o), n in sorted(table.items())},
        "dangerous_oracle_dead_human_alive": dangerous,
        "conservative_human_dead_oracle_not": conservative,
    }
    path = WORK / "results" / f"calibrate-{args.repo}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(out, indent=1))
    print(json.dumps(out, indent=1))


if __name__ == "__main__":
    main()
