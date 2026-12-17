"""Grade visible plan predictions against base-line hunks and touched test files.

Each input JSONL row supplies task, base_commit, issue, repo (checkout directory)
and db (graph path). A legacy frontend-only build sets mount to "frontend/"
and repo to the empty backend root. The separate gold JSONL supplies task, base_commit, hunks
(path/start/end inclusive), funcs (path:qualified), files and test_files.
Only the issue and checkout/index paths enter the CLI. Empty gold is unscored.
"""

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from code_intel.freshness.revisions import resolve_graph


def predict(row: dict) -> dict:
    """Run one cold CLI query at a verified base. Include startup and shutdown in the elapsed time."""
    db = resolve_graph(row["db"])
    base = row["base_commit"]
    manifest = json.loads((db.parent / "manifest.json").read_text())
    mount = row.get("mount", "")
    if mount not in ("", "frontend/"):
        raise ValueError("Unknown source mount")
    revision = manifest["fe_commit_sha"] if mount else manifest["be_commit_sha"]
    if not base or revision != base:
        raise ValueError(f"Wrong index for {row['task']}")
    cmd = [
        sys.executable,
        "-m",
        "code_intel.cli",
        "plan",
        "--json",
        "--limit",
        "10",
        "--repo",
        row["repo"],
        "--db",
        str(db),
        "--",
        row["issue"],
    ]
    record = {
        "task": row["task"],
        "arm": "plan",
        "mount": mount,
        "base_commit": base,
        "issue_sha256": hashlib.sha256(row["issue"].encode()).hexdigest(),
        "load": os.getloadavg()[0],
        "usd": 0,
        "llm_calls": 0,
        "tokens": 0,
    }
    start = time.perf_counter()
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=True)
        plan = json.loads(proc.stdout)
        if plan["staleness"]:
            raise ValueError("Stale graph")
        record["plan"] = plan
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        record["error"] = type(exc).__name__
    record["ms"] = (time.perf_counter() - start) * 1000
    return record


def _overlap(target: dict, hunk: dict) -> bool:
    return target["file"] == hunk["path"] and target["start"] <= hunk["end"] and hunk["start"] <= target["end"]


def _ranks(ranked: list[str], gold: list[str]) -> list[int | None]:
    return [ranked.index(item) + 1 if item in ranked else None for item in dict.fromkeys(gold)]


def _accuracy(ranks: list[int | None]) -> float | None:
    if not ranks:
        return None
    return float(sum(rank is not None and rank <= 5 for rank in ranks) == min(5, len(ranks)))


def _points(returned: list[dict], hunks: list[dict], k: int) -> dict[str, float | None]:
    hits = sum(any(_overlap(t, h) for h in hunks) for t in returned)
    covered = sum(any(_overlap(t, h) for t in returned) for h in hunks)
    return {
        f"point@{k}": float(hits > 0) if hunks else None,
        f"precision@{k}": hits / k if hunks else None,
        f"recall@{k}": covered / len(hunks) if hunks else None,
    }


def _relative(targets: list[dict], mount: str) -> list[dict]:
    return [{**t, "file": t["file"].removeprefix(mount)} for t in targets]


def score(record: dict, gold: dict) -> dict:
    """Score one task. Missing predictions count as misses, and repeated coverage of a hunk earns recall once."""
    if any(record[key] != gold[key] for key in ("task", "base_commit")):
        raise ValueError("Mismatched prediction and patch")
    plan = record.get("plan", {})
    mount = record.get("mount", "")
    targets = _relative(plan.get("targets", []), mount)
    tests = {t["file"].removeprefix(mount) for t in plan.get("tests", [])}
    expected = set(gold["test_files"])
    files = list(dict.fromkeys(t["file"] for t in targets))
    funcs = list(dict.fromkeys(f"{t['file']}:{t['name']}" for t in targets))
    ranks = {"file": _ranks(files, gold["files"]), "func": _ranks(funcs, gold["funcs"])}
    metrics = {f"{level}@5": _accuracy(values) for level, values in ranks.items()}
    metrics["test_recall"] = len(expected & tests) / len(expected) if expected else None
    for k in (1, 5, 10):
        metrics.update(_points(targets[:k], gold["hunks"], k))
    return {
        **record,
        "metrics": metrics,
        "ranks": ranks,
        "top10": {"file": files, "func": funcs},
        "test_hits": sorted(expected & tests),
        "n_tests": len(expected),
        "n_hunks": len(gold["hunks"]),
    }


def _rows(path: Path) -> dict[str, dict]:
    rows = {}
    for line in path.read_text().splitlines():
        row = json.loads(line)
        if row["task"] in rows:
            raise ValueError(f"Duplicate task in {path}")
        rows[row["task"]] = row
    return rows


def main() -> None:
    """Record predictions once or re-score them without invoking the planner."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--gold", type=Path, help="Score existing predictions. Without this flag, run the CLI.")
    args = parser.parse_args()
    rows = _rows(args.input)
    gold = _rows(args.gold) if args.gold else {}
    if not rows and not gold:
        parser.error("Empty task set")
    if args.gold and rows.keys() - gold.keys():
        parser.error("Unknown task in predictions")
    with args.output.open("x") as output:
        for key, row in (gold or rows).items():
            missing = {"task": key, "base_commit": row["base_commit"], "error": "missing"}
            result = score(rows.get(key, missing), row) if args.gold else predict(row)
            print(json.dumps(result), file=output, flush=True)


if __name__ == "__main__":
    main()
