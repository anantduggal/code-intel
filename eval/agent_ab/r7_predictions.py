#!/usr/bin/env python3
"""Turn R7 batches (run.py --resolve) into SWE-bench predictions files, one per configuration and seed.

swebench keys predictions by instance id, so a file holds one run per instance: ``<agent>__<model>__<arm>__r<seed>
.jsonl``, each line ``{"instance_id", "model_name_or_path": "<agent>/<model>/<arm>#r<seed>", "model_patch"}``. A run
with a harness error has no patch to grade and is left out (listed in skipped.json); swebench then counts the
instance as not submitted, and r7_report.py as unresolved. An empty patch is submitted as it is (unresolved).

    python eval/agent_ab/r7_predictions.py <batch dir>... --tasks "eval/agent_ab/resolve/*.yaml" --out <dir>
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from proof_records import instance_ids


def config(row: dict) -> str:
    return f"{row.get('agent', 'claude')}/{row.get('model')}/{row['arm']}#r{row['seed']}"


def run_id(row: dict) -> str:
    """The predictions file's stem and swebench's --run_id, which names Docker containers: [A-Za-z0-9_.-] only."""
    return re.sub(r"[^A-Za-z0-9_.-]", "-", config(row).replace("/", "__").replace("#", "__"))


def predictions(rows: list[dict], tasks: dict[str, dict]) -> tuple[dict[str, list[dict]], list[dict]]:
    """({file stem: predictions}, skipped runs with why)."""
    files: dict[str, list[dict]] = defaultdict(list)
    skipped = []
    for r in rows:
        why = r.get("harness_error") or ("" if r.get("patch_file") else "no patch recorded (not a --resolve run)")
        if why or r["task_id"] not in tasks:
            skipped.append({"task_id": r["task_id"], "config": config(r), "why": why or "task not in --tasks"})
            continue
        patch = Path(r["patch_file"]).read_text()
        files[run_id(r)].append({"instance_id": tasks[r["task_id"]]["instance"], "model_name_or_path": config(r), "model_patch": patch})
    return files, skipped


def main() -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("batches", nargs="+", type=Path)
    ap.add_argument("--tasks", required=True)
    ap.add_argument("--out", required=True, type=Path)
    a = ap.parse_args()
    rows = [json.loads(x) for b in a.batches for x in (b / "results.jsonl").read_text().splitlines() if x.strip()]
    files, skipped = predictions(rows, instance_ids(a.tasks))
    a.out.mkdir(parents=True, exist_ok=True)
    for stem, preds in sorted(files.items()):
        (a.out / f"{stem}.jsonl").write_text("".join(json.dumps(p) + "\n" for p in preds))
    (a.out / "skipped.json").write_text(json.dumps(skipped, indent=1) + "\n")
    print(f"{sum(map(len, files.values()))} predictions in {len(files)} files -> {a.out} ({len(skipped)} skipped)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
