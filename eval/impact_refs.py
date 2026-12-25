#!/usr/bin/env python3
"""Grade `impact` against Jedi references: does impact name the files that use a symbol?

For every class and function outside the tests, Jedi's project-wide ``get_references`` (static; it never
runs the subject code) gives the files that reference the symbol, other than its own file. That set is
the truth. Impact's ranked file list (``rank_impact_files``, seed's own file excluded) is graded at a
fixed k. Unranked set-F1 punishes longer lists and hides ranking gains, so it is not used.

Arms:
  calls_only  the old impact: reverse CALLS only, no class members, no callees
  dependents  reverse CALLS + EXTENDS + IMPLEMENTS + IMPORTS + USES_TYPE, class members
  with_callees dependents first, then downstream callees. impact ranks callees in only for test seeds,
              which this oracle leaves out; the arm shows why source seeds don't get them

Reports the blind rate (symbols with references for which impact names no file), recall over the
whole list, and P/R/F1 at k, with a paired bootstrap 95% CI for each arm's F1@k against calls_only.

Usage (from the repo root; checkout at the sha the graph was built from):
    uv run --extra dev python eval/impact_refs.py --db <graph.db> --src <checkout> [--k 5] [--depth 3]
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import random
import re
import sys
from functools import lru_cache
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from code_intel.db import GraphStore
from code_intel.mcp.tools import impact

logger = logging.getLogger(__name__)


def _truth(src: Path, symbols: list[tuple[str, str, str, int]]) -> dict[str, set[str]]:
    import jedi

    jedi.settings.cache_directory = os.path.join(os.environ.get("TMPDIR", "/tmp"), "code-intel-jedi-cache")
    paths = [str(src)] + ([str(src / "src")] if (src / "src").is_dir() else [])
    stdlib = [p for p in sys.path if p and "site-packages" not in p]
    project = jedi.Project(path=str(src), sys_path=paths + stdlib, smart_sys_path=False)
    out: dict[str, set[str]] = {}

    @lru_cache(maxsize=1)  # a Script holds every module it has looked into, and the symbols come file by file
    def read(file_path: str) -> tuple[jedi.Script, list[str]]:
        text = (src / file_path).read_text(encoding="utf-8", errors="replace")
        return jedi.Script(text, path=str(src / file_path), project=project), text.splitlines()

    for nid, name, file_path, start in symbols:
        script, lines = read(file_path)
        hit = None
        for ln in range(max(start, 1), min(start + 30, len(lines)) + 1):  # skip decorator lines
            m = re.search(rf"\b(?:def|class)\s+({re.escape(name)})\b", lines[ln - 1])
            if m:
                hit = (ln, m.start(1))
                break
        if hit is None:
            continue
        try:
            refs = script.get_references(*hit, scope="project")
        except Exception:  # noqa: BLE001 - Jedi raises internal errors on unusual code; skip that symbol
            logger.debug("Jedi references failed for %s in %s", name, file_path, exc_info=True)
            continue
        files = set()
        for r in refs:
            if r.module_path is None:
                continue
            rel = os.path.relpath(str(r.module_path), str(src))
            if not rel.startswith("..") and rel != file_path:
                files.add(rel)
        out[nid] = files
    return out


def _predict(adapter: GraphStore, nid: str, file_path: str, depth: int, arm: str) -> list[str]:
    if arm == "calls_only":
        weights, members = impact.DEPENDENT_EDGE_WEIGHTS, impact._seed_members
        impact.DEPENDENT_EDGE_WEIGHTS, impact._seed_members = {"CALLS": 1.0}, (lambda *_a: [])
        try:
            tiers = impact._batch_bfs(adapter, nid, depth)
        finally:
            impact.DEPENDENT_EDGE_WEIGHTS, impact._seed_members = weights, members
        return impact.rank_impact_files(tiers, [], exclude_files={file_path})
    tiers = impact._batch_bfs(adapter, nid, depth)
    callees = impact._batch_callees(adapter, nid) if arm == "with_callees" else []
    return impact.rank_impact_files(tiers, callees, exclude_files={file_path})


def _prf(pred: list[str], truth: set[str], k: int) -> tuple[float, float, float]:
    top = pred[:k]
    tp = len(set(top) & truth)
    p = tp / len(top) if top else 0.0
    r = tp / min(len(truth), k)  # R@k against what k slots can hold
    return p, r, (2 * p * r / (p + r) if p + r else 0.0)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--db", required=True)
    ap.add_argument("--src", required=True)
    ap.add_argument("--k", type=int, default=5)
    ap.add_argument("--depth", type=int, default=3)
    ap.add_argument("--out", help="write one JSON line per symbol")
    args = ap.parse_args()
    src = Path(args.src).resolve()

    adapter = GraphStore(args.db)
    adapter.init_db(read_only=True)
    rows = adapter.query(
        "SELECT n.id, n.name, n.file_path, n.start_line, n.kind FROM CodeNode n WHERE n.kind IN ('Class', 'Function') "
        "AND n.is_test = false ORDER BY n.id"
    )
    symbols = [(r[0], r[1], r[2], r[3] or 1) for r in rows
               if not impact._is_test_path(r[2]) and r[2].endswith(".py")]
    truth = _truth(src, symbols)
    graded = [(nid, fp) for nid, _n, fp, _s in symbols if truth.get(nid)]

    arms = ("calls_only", "dependents", "with_callees")
    per: dict[str, list[tuple[float, float, float, float, bool]]] = {a: [] for a in arms}
    out = open(args.out, "w", encoding="utf-8") if args.out else None
    for nid, fp in graded:
        rec = {"symbol": nid, "truth": sorted(truth[nid])}
        for arm in arms:
            pred = _predict(adapter, nid, fp, args.depth, arm)
            p, r, f = _prf(pred, truth[nid], args.k)
            recall_all = len(set(pred) & truth[nid]) / len(truth[nid])
            per[arm].append((p, r, f, recall_all, not pred))
            rec[arm] = pred[: args.k]
        if out:
            out.write(json.dumps(rec) + "\n")
    if out:
        out.close()

    n = len(graded)
    kinds = {r[0]: r[4] for r in rows}
    n_cls = sum(kinds[nid] == "Class" for nid, _ in graded)
    print(f"impact vs Jedi references: {args.db}")
    print(f"  symbols with >=1 referencing file outside their own: {n} ({n_cls} classes) of {len(symbols)}")
    rng = random.Random(0)
    base_f = [x[2] for x in per["calls_only"]]
    for arm in arms:
        vals = per[arm]
        mean = [sum(v[i] for v in vals) / n for i in range(4)]
        blind = sum(v[4] for v in vals)
        blind_cls = sum(v[4] for v, (nid, _) in zip(vals, graded) if kinds[nid] == "Class")
        line = (f"  {arm:12s} blind {blind}/{n} (classes {blind_cls}/{n_cls})  recall(all) {mean[3]:.3f}  "
                f"P@{args.k} {mean[0]:.3f}  R@{args.k} {mean[1]:.3f}  F1@{args.k} {mean[2]:.3f}")
        if arm != "calls_only":
            diffs = [v[2] - b for v, b in zip(vals, base_f)]
            boots = sorted(sum(rng.choice(diffs) for _ in range(n)) / n for _ in range(1000))
            line += f"  dF1 {sum(diffs) / n:+.3f} [{boots[25]:+.3f}, {boots[974]:+.3f}]"
        print(line)


if __name__ == "__main__":
    main()
