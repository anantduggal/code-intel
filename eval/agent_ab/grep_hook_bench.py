#!/usr/bin/env python3
"""Replay real agent Grep calls through the grep hook: latency per call and what it adds.

Every Grep call in a batch's transcripts (the tool input and the tool result Claude Code recorded) is fed to
``code_intel/agent/grep_hook.py``, one fresh process per call, exactly as Claude Code runs it. The hook's index for
each repo is built from the batch's cached graph.

Paths in old results are relative to the old run's work dir, which was a copy of the same export, so they resolve
against the export unchanged. Absolute paths under the old work dir are rewritten to the export.

The report gives:
- latency: wall ms per call, including interpreter start, p50 / p95 / max;
- the share of calls that got an annotation, a resolved callee, or an identifier block;
- the added characters (≈ tokens = chars / 4).

    python eval/agent_ab/grep_hook_bench.py --runs runs/full1 --cache cache --ci bdc870b6f44e [--limit 300]
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import statistics
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
HOOK = ROOT / "code_intel" / "agent" / "grep_hook.py"


def greps(raw_dir: Path):
    """(repo dir name, old cwd, tool_input, tool_response) for every Grep call with a recorded result."""
    for f in sorted(glob.glob(str(raw_dir / "*.jsonl"))):
        cwd, pending = None, {}
        with open(f, errors="replace") as fh:
            lines = fh.readlines()
        for ln in lines:
            try:
                e = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if not isinstance(e, dict):
                continue
            if e.get("type") == "system" and e.get("subtype") == "init":
                cwd = e.get("cwd")
            msg = e.get("message")
            if isinstance(msg, dict):
                for c in msg.get("content") or []:
                    if isinstance(c, dict) and c.get("type") == "tool_use" and c.get("name") == "Grep":
                        pending[c["id"]] = c.get("input") or {}
                    if isinstance(c, dict) and c.get("type") == "tool_result" and c.get("tool_use_id") in pending:
                        r = e.get("tool_use_result")
                        if isinstance(r, dict) and cwd:
                            yield Path(f).name, cwd, pending.pop(c["tool_use_id"]), r


def pct(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, round(p / 100 * (len(xs) - 1)))] if xs else float("nan")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--runs", required=True, help="a batch dir with raw/*.jsonl transcripts")
    ap.add_argument("--cache", required=True, help="the harness cache (export/ and graphs/)")
    ap.add_argument("--ci", required=True, help="code-intel version label of the graphs to use, e.g. bdc870b6f44e")
    ap.add_argument("--python", default=sys.executable, help="interpreter for the index build (needs code_intel)")
    ap.add_argument("--hook-python", default=sys.executable, help="interpreter the hook runs with (-I -S)")
    ap.add_argument("--work", default=None, help="where to put the indexes (default: a temp dir)")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--out", default=None, help="write per-call rows (jsonl) and the summary (json) here")
    a = ap.parse_args()
    cache = Path(a.cache)
    work = Path(a.work or os.environ.get("TMPDIR", "/tmp")) / "grep-hook-bench"
    work.mkdir(parents=True, exist_ok=True)
    exports = {p.name.split("@")[0]: p for p in (cache / "export").iterdir() if (p / ".complete").exists()}
    index, builds = {}, {}
    rows = []
    load = os.getloadavg()[0]
    n = 0
    for tname, cwd, ti, tr in greps(Path(a.runs) / "raw"):
        repo = next((r for r in sorted(exports, key=len, reverse=True) if tname.startswith(r + "-")), None)
        if repo is None:
            continue
        exp = exports[repo]
        if repo not in index:
            gd = next(iter(sorted(cache.glob(f"graphs/{exp.name}__ci-{a.ci}"))), None)
            if gd is None:
                print(f"[bench] no graph for {exp.name} at ci {a.ci}; skipping {repo}", file=sys.stderr)
                index[repo] = None
                continue
            out = work / f"{exp.name}__{a.ci}.sqlite"
            p = subprocess.run(
                [a.python, "-P", "-m", "code_intel.agent.grep_index", "--db", str(gd / "graph.db"), "--repo", str(exp), "--out", str(out)],
                capture_output=True,
                text=True,
                env={**os.environ, "PYTHONPATH": str(ROOT)},
                check=False,
            )
            if p.returncode != 0:
                raise SystemExit(f"index build failed for {repo}: {p.stderr[-600:]}")
            builds[repo] = json.loads(p.stdout.strip().splitlines()[-1])
            index[repo] = out
        if index[repo] is None:
            continue
        tr = dict(tr)
        if isinstance(tr.get("content"), str):
            tr["content"] = tr["content"].replace(cwd.rstrip("/") + "/", str(exp) + "/")
        payload = json.dumps(
            {"tool_name": "Grep", "cwd": str(exp), "tool_input": ti, "tool_response": tr, "hook_event_name": "PostToolUse"}
        )
        log = work / "hook.log"
        log.unlink(missing_ok=True)
        t0 = time.perf_counter()
        p = subprocess.run(
            [a.hook_python, "-I", "-S", str(HOOK), "--index", str(index[repo])],
            input=payload,
            capture_output=True,
            text=True,
            env={**os.environ, "CODE_INTEL_HOOK_LOG": str(log), "CLAUDE_PROJECT_DIR": str(exp)},
            check=False,
        )
        wall = (time.perf_counter() - t0) * 1000
        st = json.loads(log.read_text().splitlines()[-1]) if log.exists() else {}
        text = json.loads(p.stdout)["hookSpecificOutput"]["additionalContext"] if p.stdout.strip() else ""
        rows.append(
            {
                "repo": repo,
                "transcript": tname,
                "pattern": ti.get("pattern"),
                "mode": st.get("mode"),
                "wall_ms": round(wall, 2),
                "hook_ms": st.get("ms"),
                "chars": len(text),
                "hits": st.get("hits", 0),
                "annotated": st.get("annotated", 0),
                "resolved": st.get("resolved", 0),
                "idents": st.get("idents", 0),
                "stale_files": st.get("stale_files", 0),
                "error": st.get("error"),
                "rc": p.returncode,
                "stderr": p.stderr[-200:],
                "text": text,
            }
        )
        n += 1
        if a.limit and n >= a.limit:
            break
    if not rows:
        raise SystemExit("no Grep calls found")
    w = [r["wall_ms"] for r in rows]
    inner = [r["hook_ms"] for r in rows if r["hook_ms"] is not None]
    ch = [r["chars"] for r in rows]
    summ = {
        "calls": len(rows),
        "load_1min_at_start": round(load, 1),
        "builds": builds,
        "wall_ms": {"p50": pct(w, 50), "p95": pct(w, 95), "max": max(w), "mean": round(statistics.mean(w), 2)},
        "in_process_ms": {"p50": pct(inner, 50), "p95": pct(inner, 95), "max": max(inner) if inner else None},
        "annotated_share": round(sum(1 for r in rows if r["chars"]) / len(rows), 3),
        "resolved_callee_share": round(sum(1 for r in rows if r["resolved"]) / len(rows), 3),
        "ident_block_share": round(sum(1 for r in rows if r["idents"]) / len(rows), 3),
        "chars": {"mean": round(statistics.mean(ch), 1), "p50": pct(ch, 50), "p95": pct(ch, 95), "max": max(ch)},
        "tokens_est_mean": round(statistics.mean(ch) / 4, 1),
        "errors": sum(1 for r in rows if r["error"] or r["rc"]),
        "by_repo": {
            repo: {
                "calls": sum(1 for r in rows if r["repo"] == repo),
                "wall_p50": pct([r["wall_ms"] for r in rows if r["repo"] == repo], 50),
                "wall_p95": pct([r["wall_ms"] for r in rows if r["repo"] == repo], 95),
            }
            for repo in sorted({r["repo"] for r in rows})
        },
    }
    if a.out:
        o = Path(a.out)
        o.mkdir(parents=True, exist_ok=True)
        (o / "grep_hook_calls.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        (o / "grep_hook_summary.json").write_text(json.dumps(summ, indent=2))
    print(json.dumps(summ, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
