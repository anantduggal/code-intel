"""Score tests_for against per-test coverage; bars and results in eval/tests_for/README.md.

usage: python eval/tests_for/coverage_truth.py <graph.db> <repo_root> <.coverage> <src prefix> <out.json>

<.coverage> comes from the repository's own suite run with per-test contexts:
    pytest --cov=<package> --cov-context=test --cov-report= tests
Set DUMP=<file.jsonl> to also write every selected test with its rank features (for ranking experiments).

Truth T(f): pytest node ids (parametrization stripped) whose run executed a body line of f, nested definitions
excluded. Selection S(f) = tests_for(f). Reported per signal set (all, direct, names), with the CALLS-only 4-hop
baseline that review / pr use, precision of the first 10 listed, the safe share, latency and answer tokens.
"""

from __future__ import annotations

import json
import os
import re
import statistics
import sys
import time
from collections import deque
from pathlib import Path

from coverage import CoverageData  # pyright: ignore[reportMissingImports]  # eval-only: run with `--with coverage`

from code_intel.advanced.budget import estimate_tokens
from code_intel.advanced.resolve import node_infos
from code_intel.advanced.tests_for import (
    format_tests_for,
    is_test_case,
    runner_id,
    tests_for,
)
from code_intel.db import GraphStore

DIRECT = {"calls", "fixture", "fixture call", "is the test"}
NAMES = {"name", "file", "imports"}


def norm(ctx: str) -> str:
    return re.sub(r"\[.*\]$", "", ctx.split("|", 1)[0])


def truth_sets(a: GraphStore, root: Path, cov: Path, prefix: str) -> tuple[dict[str, set[str]], set[str]]:
    data = CoverageData(basename=str(cov))
    data.read()
    # pytest writes a context's file relative to its rootdir (rich: "test_align.py::..."); map it onto the
    # repository path the graph uses ("tests/test_align.py::...") by a unique path suffix.
    test_files = [r[0] for r in a.query("SELECT n.file_path FROM CodeNode n WHERE n.kind = 'File' AND n.is_test")]
    test_files += [r[0] for r in a.query("SELECT n.file_path FROM CodeNode n WHERE n.kind = 'File' AND instr(n.file_path, 'test') > 0")]
    fix_cache: dict[str, str] = {}

    def fix(ctx_id: str) -> str:
        path, _, rest = ctx_id.partition("::")
        if path not in fix_cache:
            hits = sorted({f for f in test_files if f == path or f.endswith("/" + path)})
            fix_cache[path] = hits[0] if len(hits) == 1 else path
        return fix_cache[path] + "::" + rest if rest else fix_cache[path]

    all_tests: set[str] = set()
    by_file: dict[str, dict[int, set[str]]] = {}
    rootr = root.resolve()
    for f in data.measured_files():
        fp = Path(f).resolve()
        try:
            rel = str(fp.relative_to(rootr))
        except ValueError:
            continue
        lines = {}
        for ln, ctxs in data.contexts_by_lineno(f).items():
            tests = {fix(norm(c)) for c in ctxs if c}
            all_tests |= tests
            if tests:
                lines[ln] = tests
        by_file[rel] = lines
    rows = a.query("SELECT n.id FROM CodeNode n WHERE n.kind IN ('Function', 'Method') AND starts_with(n.file_path, :p)", {"p": prefix})
    funcs = node_infos(a, [r[0] for r in rows])
    per_file: dict[str, list] = {}
    for f in funcs.values():
        per_file.setdefault(f.file_path, []).append(f)
    truth: dict[str, set[str]] = {}
    for f in funcs.values():
        if not f.start_line or not f.end_line:
            continue
        nested = [
            (g.start_line, g.end_line)
            for g in per_file[f.file_path]
            if g.id != f.id and g.start_line and g.end_line and f.start_line < g.start_line <= f.end_line
        ]
        lines = by_file.get(f.file_path, {})
        t: set[str] = set()
        for ln in range(f.start_line + 1, f.end_line + 1):
            if any(lo <= ln <= hi for lo, hi in nested):
                continue
            t |= lines.get(ln, set())
        if t:
            truth[f.id] = t
    return truth, all_tests


def calls_only_baseline(a: GraphStore, fid: str, infos_cache: dict, depth: int = 4) -> set[str]:
    """Reverse CALLS search to ``depth`` hops through any caller, collecting test functions (review's rule)."""
    found: set[str] = set()
    seen = {fid}
    q = deque([(fid, 0)])
    while q:
        cur, d = q.popleft()
        if d >= depth:
            continue
        callers = [
            r[0]
            for r in a.query(
                "SELECT s.id FROM Link r JOIN CodeNode s ON s.num = r.source JOIN CodeNode t ON t.num = r.target WHERE "
                "t.id = :id AND r.type = 'CALLS'",
                {"id": cur},
            )
        ]
        new = [c for c in callers if c not in seen]
        missing = [c for c in new if c not in infos_cache]
        if missing:
            infos_cache.update(node_infos(a, missing))
        for c in new:
            seen.add(c)
            n = infos_cache.get(c)
            if n is not None and is_test_case(n):
                found.add(runner_id(n))
            q.append((c, d + 1))
    return found


def main() -> None:
    db, root, cov, prefix, out = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4], Path(sys.argv[5])
    a = GraphStore(db)
    a.init_db(read_only=True)
    truth, all_tests = truth_sets(a, root, cov, prefix)
    n_suite = len(all_tests)
    roots = {"": root.resolve()}
    keys = ("all", "direct", "names", "calls4")
    agg = {k: {"tp": 0, "sel": 0, "truth": 0, "safe": 0, "sizes": [], "recalls": []} for k in keys}
    p10: list[float] = []
    lat: list[float] = []
    tokens: list[int] = []
    infos_cache: dict = {}
    dump = open(os.environ["DUMP"], "w") if os.environ.get("DUMP") else None
    for fid, t in sorted(truth.items()):
        t0 = time.perf_counter()
        res = tests_for(a, fid, roots=roots)
        lat.append((time.perf_counter() - t0) * 1000)
        tokens.append(estimate_tokens(format_tests_for(res)))
        ordered = [h.node_id for h in res.hits]
        if dump:
            dump.write(
                json.dumps(
                    {
                        "f": fid,
                        "truth": len(t),
                        "hits": [[h.node_id, h.reason, h.depth, round(h.score, 4), h.may, h.node_id in t] for h in res.hits],
                    }
                )
                + "\n"
            )
        sets = {
            "all": set(ordered),
            "direct": {h.node_id for h in res.hits if h.reason in DIRECT and not h.may},
            "names": {h.node_id for h in res.hits if h.reason in NAMES},
            "calls4": calls_only_baseline(a, fid, infos_cache),
        }
        top = ordered[:10]
        if top:
            p10.append(len(set(top) & t) / len(top))
        for k, s in sets.items():
            g = agg[k]
            g["tp"] += len(s & t)
            g["sel"] += len(s)
            g["truth"] += len(t)
            g["safe"] += t <= s
            g["sizes"].append(len(s) / n_suite if n_suite else 0)
            g["recalls"].append(len(s & t) / len(t))
    lat_sorted = sorted(lat)
    report = {
        "functions_with_tests": len(truth),
        "suite_tests": n_suite,
        "truth_size_median": statistics.median(len(t) for t in truth.values()),
        "T4_precision_at_10_macro": round(statistics.mean(p10), 3) if p10 else 0,
        "T6_latency_ms_p50": round(lat_sorted[len(lat) // 2], 1),
        "T6_latency_ms_p95": round(lat_sorted[int(len(lat) * 0.95)], 1),
        "T7_within_budget": round(sum(1 for x in tokens if x <= 1500) / len(tokens), 3),
        "tokens_max": max(tokens),
    }
    for k, g in agg.items():
        report[k] = {
            "micro_recall": round(g["tp"] / g["truth"], 3) if g["truth"] else 0,
            "micro_precision": round(g["tp"] / g["sel"], 3) if g["sel"] else 0,
            "macro_recall": round(statistics.mean(g["recalls"]), 3),
            "safe_share": round(g["safe"] / len(truth), 3),
            "mean_selection_share_of_suite": round(statistics.mean(g["sizes"]), 3),
            "zero_recall_functions": sum(1 for r in g["recalls"] if r == 0),
        }
    text = json.dumps(report, indent=1)
    print(text)
    out.write_text(text)


if __name__ == "__main__":
    main()
