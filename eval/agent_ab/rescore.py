#!/usr/bin/env python3
"""Score a finished batch again with THIS checkout's scorer, so that every side of a comparison is scored alike.

A batch keeps the scores of the harness that ran it. When the scorer changes later (87bcefc: a Java constructor is not
its class), batches run before and after it would differ in scoring alone: A17's paired test must compare arms
under one scorer. Each run's answer is scored again exactly as run.py scores it (score_answer, with the file list of
the run's own export), into ``results.rescored.jsonl`` beside ``results.jsonl``, which is never changed. Each row
records the commit that scored it; the runs whose scores moved are listed.

    python eval/agent_ab/rescore.py <batch dir>... --tasks "<task glob the batch ran>" --fixtures <yaml> --cache <dir>
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from run import load_tasks, repo_files, score_answer

SCORED = ("metric", "f1", "precision", "recall", "f1_set", "f1_strict", "score", "loc")  # what score_answer writes
# `score` holds the matched items' keys: their spelling can change with no number moving, so it is rewritten, not listed
NUMBERS = tuple(k for k in SCORED if k != "score")


def scorer_commit() -> str:
    """The checkout's commit, ``-dirty`` when the scoring code differs from it (no user git config: it may be unreadable)."""
    here = Path(__file__).resolve().parent

    def git(*cmd: str) -> str:
        env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull}
        return subprocess.run(["git", "-C", str(here), *cmd], capture_output=True, text=True, env=env).stdout.strip()

    dirty = git("status", "--porcelain", "--", "score.py", "run.py", "rescore.py")
    return (git("rev-parse", "--short=12", "HEAD") or "unknown") + ("-dirty" if dirty else "")


def rescore(rows: list[dict], tasks: dict[str, dict], files_of) -> tuple[list[dict], list[str]]:
    """(the rows with fresh scores, one line per run whose scores moved)."""
    out, moved = [], []
    for r in rows:
        task = tasks[r["task_id"]]
        fresh = {k: v for k, v in score_answer(task, r.get("answer"), files_of(task["repo"])).items() if k in SCORED}
        changed = sorted(k for k in NUMBERS if k in fresh and fresh[k] != r.get(k))
        if changed:
            moved.append(f"{r['task_id']} {r['arm']} s{r['seed']}: {', '.join(changed)}")
        out.append({**r, **fresh})
    return out, moved


def main() -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("batches", nargs="+", type=Path)
    ap.add_argument("--tasks", required=True, nargs="+")
    ap.add_argument("--fixtures", required=True, type=Path)
    ap.add_argument("--cache", required=True, type=Path)
    a = ap.parse_args()
    tasks = {t["id"]: t for t in load_tasks(a.tasks)}
    fx = yaml.safe_load(a.fixtures.read_text())
    cache: dict[str, set[str]] = {}

    def files_of(repo: str) -> set[str]:
        if repo not in cache:
            cache[repo] = repo_files(a.cache / "export" / f"{repo}@{fx[repo]['sha'][:7]}")
        return cache[repo]

    commit = scorer_commit()
    for b in a.batches:
        rows = [json.loads(x) for x in (b / "results.jsonl").read_text().splitlines() if x.strip()]
        out, moved = rescore(rows, tasks, files_of)
        (b / "results.rescored.jsonl").write_text("".join(json.dumps({**r, "scored_by": commit}) + "\n" for r in out))
        print(f"{b.name}: {len(out)} runs scored again by {commit}, {len(moved)} moved", *moved, sep="\n  ")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
