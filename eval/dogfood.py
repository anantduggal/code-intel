"""Dogfood: run code-intel on its own repository and report what it finds (the CI `dogfood` job).

    python eval/dogfood.py                       # full build of this repo + `code-intel check` + a markdown report
    python eval/dogfood.py --base origin/main    # also: build BASE, update it incrementally to HEAD, compare to the full build
    python eval/dogfood.py --summary report.md   # write the report to a file (CI appends it to the job summary)

Exit status: 1 if the full build or `code-intel check` fails, or (with --strict-incremental) if the incremental graph's
Layer-1 structure differs from the full build's; else 0. Dead code is reported, never enforced: the detector's verdicts
are still being tuned, so a count would fail for reasons unrelated to the change under review.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from code_intel.graph import KnowledgeGraph  # noqa: E402 (needs ROOT on sys.path)
from code_intel.graph_diff import load_graph  # noqa: E402
from pipeline.invariants import diff_layer1  # noqa: E402


def _run(args: list[str]) -> tuple[int, str, float]:
    """Run a `code-intel` command in this process (one import, not one per step); return (exit code, output, seconds)."""
    from click.testing import CliRunner

    from code_intel.cli import cli

    t = time.perf_counter()
    res = CliRunner().invoke(cli, args)
    out = res.output
    if res.exception is not None and not isinstance(res.exception, SystemExit):
        out += f"\n{type(res.exception).__name__}: {res.exception}"
    return res.exit_code, out, time.perf_counter() - t


def _build(repo: Path, db: Path, *, incremental: bool = False) -> tuple[int, str, float]:
    args = ["build", "--repo", str(repo), "--db", str(db)]
    if incremental:
        args += ["--incremental", "--verbose"]  # --verbose prints "Incremental build complete" on the incremental path
    return _run(args)


def _build_base(repo: Path, ref: str, tree: Path, db: Path, env: dict[str, str]) -> tuple[int, str, float]:
    """The graph of *ref*, from a worktree of its own at *tree*, which is gone afterwards. The command runs in a process of its own: two in
    this one would share its sys.stdout, by which :func:`_run` catches what a command says. *env* is the environment from before the other
    build: that one sets git's variables one after the other, and a git that starts between two of them refuses to run."""
    base = _base_worktree(repo, ref, tree, env)
    try:
        t = time.perf_counter()
        command = "import sys; sys.path.insert(0, sys.argv.pop(1)); from code_intel.cli import cli; cli()"
        args = [sys.executable, "-c", command, str(ROOT), "build", "--repo", str(base), "--db", str(db)]
        done = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, check=False, env=env)
        return done.returncode, done.stdout, time.perf_counter() - t
    finally:
        subprocess.run(["git", "worktree", "remove", "--force", str(base)], cwd=repo, capture_output=True, env=env)


def _load(db: Path) -> KnowledgeGraph:
    from code_intel.freshness.revisions import resolve_graph

    return load_graph(resolve_graph(db))


def _dead_rows(graph: KnowledgeGraph) -> tuple[list[tuple[str, int, str, str]], Counter[str]]:
    """Confirmed-dead symbols as (file, line, name, reason), plus a count per dead_status."""
    rows: list[tuple[str, int, str, str]] = []
    status: Counter[str] = Counter()
    for node in graph.iter_nodes():
        meta = node.metadata or {}
        st = meta.get("dead_status")
        if not st or st == "alive":
            continue
        status[st] += 1
        if st == "dead":
            rows.append((node.file_path or "?", node.start_line or 0, node.name, str(meta.get("dead_reason", ""))))
    return sorted(rows), status


def _base_worktree(repo: Path, ref: str, into: Path, env: dict[str, str]) -> Path:
    sha = subprocess.run(
        ["git", "rev-parse", "--verify", f"{ref}^{{commit}}"], cwd=repo, check=True, capture_output=True, text=True, env=env
    ).stdout.strip()
    subprocess.run(["git", "worktree", "add", "--detach", "-q", str(into), sha], cwd=repo, check=True, capture_output=True, env=env)
    return into


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0] if __doc__ else None)
    ap.add_argument("--repo", type=Path, default=ROOT, help="repository to build (default: this one)")
    ap.add_argument("--base", help="git ref to build first and update incrementally to HEAD (e.g. origin/main)")
    ap.add_argument("--summary", type=Path, help="write the markdown report here (default: stdout)")
    ap.add_argument("--strict-incremental", action="store_true", help="fail when incremental != full on Layer 1")
    ap.add_argument("--max-dead", type=int, default=40, help="list at most this many confirmed-dead symbols")
    args = ap.parse_args(argv)
    repo = args.repo.resolve()

    out: list[str] = ["## code-intel on itself", ""]
    failed = False
    with tempfile.TemporaryDirectory(prefix="dogfood-") as tmp:
        work = Path(tmp)
        full_db = work / "full" / "graph.db"
        inc_db = work / "inc" / "graph.db"
        with ThreadPoolExecutor(1) as beside:  # neither build needs the other
            base = beside.submit(_build_base, repo, args.base, work / "base", inc_db, dict(os.environ)) if args.base else None
            rc, log, secs = _build(repo, full_db)
        if rc != 0:
            out += [f"**Full build failed** (exit {rc}):", "", "```", log[-4000:], "```"]
            _emit(out, args.summary)
            return 1
        full = _load(full_db)
        out.append(f"- Full build: {secs:.1f} s, {full.node_count} nodes, {full.edge_count} edges")

        rc, log, _ = _run(["check", "--db", str(full_db), "--repo", str(repo)])
        failed |= rc != 0
        out.append(
            f"- `code-intel check`: {'PASS' if rc == 0 else 'FAIL'} ({log.strip().splitlines()[-1] if log.strip() else 'no output'})"
        )
        if rc != 0:
            out += ["", "```", log[-4000:], "```"]

        if base:
            rc_b, log_b, secs_b = base.result()
            rc_i, log_i, secs_i = _build(repo, inc_db, incremental=True) if rc_b == 0 else (rc_b, log_b, 0.0)
            if rc_i != 0:
                failed = True
                out += [f"- Incremental from `{args.base}`: **build failed** (exit {rc_i})", "", "```", log_i[-4000:], "```"]
            else:
                took = "incremental path" if "Incremental build complete" in log_i else "fell back to a full build"
                d = diff_layer1(_load(inc_db), full)
                same = d.empty
                out.append(
                    f"- Incremental from `{args.base}`: base build {secs_b:.1f} s (beside the full one), update {secs_i:.1f} s ({took}); "
                    f"Layer 1 vs full: {'IDENTICAL' if same else 'DIFFERS ' + str(d.summary())}"
                )
                failed |= args.strict_incremental and not same

        rows, status = _dead_rows(full)
        out += ["", f"### Dead code ({', '.join(f'{k} {v}' for k, v in sorted(status.items())) or 'none flagged'})", ""]
        if rows:
            out += ["| symbol | where | why |", "|---|---|---|"]
            out += [f"| `{name}` | `{fp}:{line}` | {why} |" for fp, line, name, why in rows[: args.max_dead]]
            if len(rows) > args.max_dead:
                out.append(f"| … | {len(rows) - args.max_dead} more | |")
        kinds = Counter(str(n.kind) for n in full.iter_nodes())
        edges = Counter(str(e.type) for e in full.iter_edges())
        out += [
            "",
            "### Graph",
            "",
            "- Nodes: " + ", ".join(f"{k} {v}" for k, v in kinds.most_common()),
            "- Edges: " + ", ".join(f"{k} {v}" for k, v in edges.most_common()),
        ]
    _emit(out, args.summary)
    return 1 if failed else 0


def _emit(lines: list[str], path: Path | None) -> None:
    text = "\n".join(lines) + "\n"
    if path is None:
        sys.stdout.write(text)
    else:
        path.write_text(text, encoding="utf-8")


if __name__ == "__main__":
    sys.exit(main())
