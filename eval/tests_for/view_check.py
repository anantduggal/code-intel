"""StoreView vs MemoryView on a real repository, over the graph `code-intel review` builds in memory.

usage: python eval/tests_for/view_check.py <repo root> <hits.jsonl from coverage_truth.py with DUMP> <scratch dir> <out.json>

Builds the review-stage graph of the repository (review.snapshot.build_graph), loads it into a scratch
database, then runs select_tests for every function of the dump through both views, with the source from the
folder. Reports: identical selections (count), index build time of MemoryView, per-call latency of each view, and
leaves the scratch database for scoring the review graph with coverage_truth.py.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from code_intel.advanced.graphview import MemoryView, StoreView
from code_intel.advanced.tests_for import select_tests
from code_intel.db import GraphStore
from code_intel.review.snapshot import build_graph


def pct(xs: list[float], q: float) -> float:
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(len(xs) * q))], 1)


def key(hits) -> list[tuple]:
    return [(h.node_id, h.reason, h.depth, h.may, h.named, h.via, round(h.score, 9)) for h in hits]


def main() -> None:
    root, dump, scratch, out = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]), Path(sys.argv[4])
    fids = [json.loads(line)["f"] for line in dump.open()]
    t0 = time.perf_counter()
    graph = build_graph(root, None)
    build_s = time.perf_counter() - t0
    scratch.mkdir(parents=True, exist_ok=True)
    db = scratch / "graph.db"
    a = GraphStore(db)
    a.init_db()
    a.bulk_load(graph)
    t0 = time.perf_counter()
    mem = MemoryView(graph)
    index_ms = (time.perf_counter() - t0) * 1000
    stored = StoreView(a)
    roots = {"": root.resolve()}
    same, differ, missing = 0, [], 0
    s_ms: list[float] = []
    m_ms: list[float] = []
    for fid in fids:
        info = stored.infos([fid]).get(fid)
        if info is None:
            missing += 1  # not a node of the review graph
            continue
        t0 = time.perf_counter()
        hs = select_tests(stored, [info], roots=roots)
        s_ms.append((time.perf_counter() - t0) * 1000)
        t0 = time.perf_counter()
        hm = select_tests(mem, [info], roots=roots)
        m_ms.append((time.perf_counter() - t0) * 1000)
        if key(hs) == key(hm):
            same += 1
        else:
            differ.append(
                {
                    "f": fid,
                    "stored": len(hs),
                    "memory": len(hm),
                    "only_stored": sorted({h.node_id for h in hs} - {h.node_id for h in hm})[:5],
                    "only_memory": sorted({h.node_id for h in hm} - {h.node_id for h in hs})[:5],
                }
            )
    report = {
        "load_1min": round(os.getloadavg()[0], 1),
        "functions": len(fids),
        "not_in_review_graph": missing,
        "identical": same,
        "different": len(differ),
        "examples": differ[:10],
        "review_graph_build_s": round(build_s, 1),
        "nodes": graph.node_count,
        "edges": graph.edge_count,
        "memoryview_index_ms": round(index_ms, 1),
        "stored_ms": {"p50": pct(s_ms, 0.5), "p95": pct(s_ms, 0.95)} if s_ms else {},
        "memory_ms": {"p50": pct(m_ms, 0.5), "p95": pct(m_ms, 0.95)} if m_ms else {},
        "scratch_db": str(db),
    }
    out.write_text(json.dumps(report, indent=1))
    print(json.dumps({k: v for k, v in report.items() if k != "examples"}, indent=1))


if __name__ == "__main__":
    main()
