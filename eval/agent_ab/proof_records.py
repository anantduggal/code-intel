#!/usr/bin/env python3
"""Export a batch's rows as records for the LOC lane's PROOF.md generator (BEAT_SOTA A16).

The generator re-scores every record itself against the frozen gold and strata, so it gets answers, not numbers:
one JSON line per task per run, ``{"task": <instance id>, "arm": "<agent>/<model>/<arm>#r<seed>", "top10": {"file":
[...], "func": [...]}, "ms", "cost_usd", "tokens"}`` (R7 adds ``resolved``). A sidecar ``<out>.meta.json`` names the
batch, the code-intel sha, each model's training cutoff (A20(c)) and the runs left out: a harness error is no answer
and is listed there, never exported as one (the generator counts a task without a record as a miss).

    python eval/agent_ab/proof_records.py <batch dir> --tasks "eval/agent_ab/tasks/a11-*.yaml" --out <records.jsonl>
"""

from __future__ import annotations

import argparse
import glob
import json
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from report import load, reprice
from run import FRONTEND_LANGS, FRONTEND_MOUNT  # the TS/JS mount score_answer strips
from score import parse_item


def instance_ids(task_glob: str) -> dict[str, dict]:
    """{task id: {"instance": the record's id (the last word of the task's source), "language", "gold_files"}}"""
    out = {}
    for f in sorted(glob.glob(task_glob)):
        t = yaml.safe_load(Path(f).read_text())
        out[t["id"]] = {
            "instance": str(t.get("source", t["id"])).split()[-1],
            "language": t.get("language"),
            "gold_files": (t.get("truth") or {}).get("files") or [],
        }
    return out


def _unmounted(item: str, task: dict) -> str:
    """As score_answer does, a TS/JS answer loses the frontend/ mount. score_answer keeps it when the REPO has a
    frontend/ of its own; rows do not carry the repo's files, so this keeps it when the GOLD lives under frontend/.
    The two differ only for a repo with its own frontend/ whose gold lies outside it."""
    mounted = task["language"] in FRONTEND_LANGS and not any(f.startswith(FRONTEND_MOUNT) for f in task["gold_files"])
    return item.removeprefix(FRONTEND_MOUNT) if mounted else item


def record(row: dict, task: dict) -> dict:
    """One run as a generator record: the first 10 answer items, and their files in first-seen order."""
    funcs = [_unmounted(str(a), task) for a in (row.get("answer") or [])[:10]]
    files = list(dict.fromkeys(p.path for p in map(parse_item, funcs) if p is not None))
    tokens = row.get("tokens") or {}
    return {
        "task": task["instance"],
        "arm": f"{row.get('agent', 'claude')}/{row.get('model')}/{row['arm']}#r{row['seed']}",
        "top10": {"file": files, "func": funcs},
        "ms": round(1000 * float(row.get("wall_s") or 0)),
        "cost_usd": row.get("cost_usd"),
        "tokens": tokens.get("total"),
    }


def export(rows: list[dict], tasks: dict[str, dict]) -> tuple[list[dict], list[dict]]:
    """(records, left out): a harness error or a task outside the glob is left out, with why."""
    recs, out = [], []
    for r in rows:
        why = r.get("harness_error") or ("" if r["task_id"] in tasks else "task not in --tasks")
        if why:
            out.append({"task_id": r["task_id"], "arm": r["arm"], "seed": r["seed"], "why": why})
        else:
            recs.append(record(r, tasks[r["task_id"]]))
    return recs, out


def main() -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("batch", type=Path)
    ap.add_argument("--tasks", required=True, help="the task yaml glob the batch ran")
    ap.add_argument("--out", required=True, type=Path)
    a = ap.parse_args()
    rows = reprice(load([str(a.batch)]))  # the report's rows: deduplicated, Codex priced from tokens
    recs, left = export(rows, instance_ids(a.tasks))
    a.out.write_text("".join(json.dumps(r) + "\n" for r in recs))
    cutoffs = {m: c for r in rows for m, c in (r.get("model_cutoffs") or {}).items()}
    meta = {
        "batch": str(a.batch.resolve()),
        "records": len(recs),
        "left_out": left,
        "model_cutoffs": cutoffs,
        "ci_versions": sorted({str(r.get("ci_version")) for r in rows}),
        "tasks": a.tasks,
    }
    a.out.with_suffix(".meta.json").write_text(json.dumps(meta, indent=1) + "\n")
    print(f"{len(recs)} records -> {a.out} ({len(left)} left out)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
