"""Arm DR: the agent as shipped (arm D) with a retrieval pipeline's ranked candidates in its prompt.

Why: a diagnosis of the A11 localization batch found that in every arm, with code-intel or without, about half of the
misses had enough gold on screen and the agent still left it out of its top 5. DR tests a ranked list to check and
re-rank, rather than one to build. D on the same tasks is its pair; the pipeline alone (arm R) is the other reference.

The candidates come from a frozen file made from an audited pipeline batch (``build``), so every run of a task sees the
same list and a job needs nothing but the harness. ``python candidates.py RESULTS --source TEXT --out FILE`` makes one.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

CANDIDATE_ARMS = ("DR",)
TOP = 10
NOTE = (
    "\n\nA code search ranked these candidates for this issue, the most likely first. It can be wrong and it can "
    "miss functions: check them against the code, then rank your own answer.\n{lines}\n"
)


def load_candidates(path: Path) -> dict[str, list[str]]:
    """{task id: ranked candidates} from a file ``build`` made."""
    return {t: list(c) for t, c in json.loads(Path(path).read_text())["tasks"].items()}


def candidate_note(arm: str, task_id: str, cands: dict[str, list[str]]) -> str:
    """What arm DR adds to the prompt ('' for every other arm)."""
    if arm not in CANDIDATE_ARMS:
        return ""
    return NOTE.format(lines="\n".join(f"{i}. {c}" for i, c in enumerate(cands[task_id], 1)))


def build(results: Path, source: str) -> dict:
    """The candidates file of a pipeline batch: each task's ranked answer (its first TOP items), with provenance.
    A task with runs that disagree is refused: the pipeline is meant to be deterministic."""
    tasks: dict[str, list[str]] = {}
    for line in results.read_text().splitlines():
        r = json.loads(line) if line.strip() else {}
        if not r or r.get("harness_error"):
            continue
        ranked = list(r.get("answer") or [])[:TOP]
        if tasks.setdefault(r["task_id"], ranked) != ranked:
            raise SystemExit(f"{r['task_id']}: the pipeline's runs disagree; a candidates file needs one ranking")
    digest = hashlib.sha256(results.read_bytes()).hexdigest()
    return {"source": source, "results_sha256": digest, "top": TOP, "tasks": dict(sorted(tasks.items()))}


def main() -> int:
    ap = argparse.ArgumentParser(description="Make arm DR's candidates file from a pipeline batch's results.")
    ap.add_argument("results", type=Path, help="the pipeline batch's results(.rescored).jsonl")
    ap.add_argument("--source", required=True, help="what made it: batch, pipeline sha, split")
    ap.add_argument("--out", type=Path, required=True)
    a = ap.parse_args()
    doc = build(a.results, a.source)
    a.out.write_text(json.dumps(doc, indent=1) + "\n")
    print(f"{len(doc['tasks'])} tasks -> {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
