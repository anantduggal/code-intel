"""CLI for the impact compiler oracle.

    python -m eval.oracle --repo PATH --graph PATH/.code-intel [--via graph|impact] [--targets 120] [--seed 0]
                          [--targets-file list.json | --save-targets list.json] [--batch 10] [--out result.json]

Build the repo first (``code-intel build --repo PATH --db PATH/.code-intel/graph.db``). ``--graph`` is the
``graph.pickle`` or its directory; ``--via impact`` reads the stored graph (``--db``, default ``<graph dir>/graph.db``)
the way the ``impact`` tool does at depth 1. Use the same ``--targets-file`` for a before/after comparison.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from code_intel.graph_diff import load_graph
from eval.oracle.checkers import get_checker
from eval.oracle.core import (
    GraphView,
    candidate_targets,
    load_targets,
    run_oracle,
    save_targets,
    score,
    select_targets,
    targets_hash,
)


def _git(repo: Path, *args: str) -> str:
    p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    return p.stdout.strip() if p.returncode == 0 else ""


def _graph_predictor(view: GraphView):
    return lambda ids: {i: dict(view.callers.get(i, {})) for i in ids}


def _impact_predictor(db_path: Path):
    from code_intel.db import GraphStore
    from code_intel.mcp.tools.impact import _batch_query_callers

    adapter = GraphStore(db_path)
    adapter.init_db()

    def predict(ids: list[str]) -> dict[str, dict[str, str]]:
        out: dict[str, dict[str, str]] = {i: {} for i in ids}
        for c in _batch_query_callers(adapter, ids):
            out[c["target_id"]][c["id"]] = f"conf={float(c['confidence']):.2f}"
        return out

    return predict


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m eval.oracle", description="Score impact depth-1 callers against a type checker.")
    ap.add_argument("--repo", required=True, type=Path, help="git repository the graph was built from")
    ap.add_argument("--graph", required=True, type=Path, help="graph.pickle or the directory holding it")
    ap.add_argument("--db", type=Path, help="stored graph for --via impact (default: <graph dir>/graph.db)")
    ap.add_argument("--via", choices=("graph", "impact"), default="graph")
    ap.add_argument("--checker", default="pyright")
    ap.add_argument("--python", help="interpreter with the repo's dependencies, for the checker (default: this one)")
    ap.add_argument("--typescript", help="typescript package directory, for the tsc checker (default: $TS_ORACLE_TYPESCRIPT)")
    ap.add_argument("--tsconfig", action="append", help="tsconfig inside the repo, for the tsc checker; repeatable (default: tsconfig.json)")
    ap.add_argument("--threads", type=int, help="checker threads, if supported")
    ap.add_argument("--targets", type=int, default=120, help="number of targets to sample (default 120)")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--include-tests", action="store_true", help="also sample targets defined in test files")
    ap.add_argument("--targets-file", type=Path, help="use this fixed target list instead of sampling")
    ap.add_argument("--save-targets", type=Path, help="write the sampled target list here")
    ap.add_argument(
        "--batch",
        type=int,
        default=10,
        help="targets mutated per checker run (default 10; 0 = all at once, faster but co-mutated targets can hide "
        "callers whose receiver type comes from another mutated call; 1 = one at a time)",
    )
    ap.add_argument("--rows", action="store_true", help="include per-target rows in the output")
    ap.add_argument("--out", type=Path, help="write the JSON result here (default: stdout)")
    args = ap.parse_args(argv)

    t0 = time.time()
    repo = args.repo.resolve()
    graph_dir = args.graph if args.graph.is_dir() else args.graph.parent
    view = GraphView.from_graph(load_graph(args.graph))
    checker = get_checker(args.checker, python=args.python, threads=args.threads, typescript=args.typescript, tsconfigs=args.tsconfig)
    if not checker.available():
        print(f"checker {checker.name} is not available (needs npx / its toolchain)", file=sys.stderr)
        return 2

    if args.targets_file:
        targets = load_targets(args.targets_file)
        selection = {"source": str(args.targets_file)}
    else:
        targets = select_targets(candidate_targets(view, args.include_tests), view, args.targets, args.seed)
        selection = {"source": "sampled", "n": args.targets, "seed": args.seed, "include_tests": args.include_tests}
    sha = _git(repo, "rev-parse", "HEAD")
    if args.save_targets:
        save_targets(args.save_targets, targets, {"repo_sha": sha, "checker": checker.name, **selection})

    predict = _graph_predictor(view) if args.via == "graph" else _impact_predictor(args.db or graph_dir / "graph.db")
    with tempfile.TemporaryDirectory(prefix="code-intel-oracle-") as tmp:
        from eval.oracle.core import scratch_copy

        scratch = scratch_copy(repo, Path(tmp))
        result = run_oracle(scratch, targets, view, checker, predict, batch=args.batch, log=lambda m: print(m, file=sys.stderr))

    report: dict[str, Any] = {
        "tool": "eval.oracle",
        "schema": 1,
        "repo": {"name": repo.name, "sha": sha, "dirty": bool(_git(repo, "status", "--porcelain", "--untracked-files=no"))},
        "checker": {"name": checker.name, "version": checker.version},
        "via": args.via,
        "selection": selection,
        "label_hash": targets_hash(targets),
        "targets": len(targets),
        "batch": args.batch,
        "checker_runs": result.checker_runs,
        "metrics": score(result.rows),
        "seconds": round(time.time() - t0, 1),
    }
    if args.rows:
        report["rows"] = [r.__dict__ for r in result.rows]
    text = json.dumps(report, indent=1)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text + "\n")
    else:
        print(text)
    m = report["metrics"]
    print(f"recall {m['recall']['value']}  precision {m['precision']['value']}  targets {m['targets_scored']}  {report['seconds']}s", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
