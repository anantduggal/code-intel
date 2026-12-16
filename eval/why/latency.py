"""M7: latency of why() on a saved eval sample, at normal priority (how an MCP server or a CLI call runs).

usage: python eval/why/latency.py <graph.db> <git dir> <out.sample.json from oracle.py> <out.json>

Two passes over the sample. Pass 1 is the cold process: the repository facts (branch ref, ignore-revs, merge style)
are read on the first call. Pass 2 is a warm server, where those facts are cached. Reports p50 / p95 / max per pass.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from code_intel.advanced import why as W
from code_intel.db import KuzuAdapter


def pct(xs: list[float], q: float) -> float:
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(len(xs) * q))], 1)


def main() -> None:
    db, gd, sample_path, out = sys.argv[1:5]
    a = KuzuAdapter(Path(db))
    a.init_db(read_only=True)
    sample = json.loads(Path(sample_path).read_text())
    passes = {}
    for name in ("pass1", "pass2"):
        ms = []
        for it in sample:
            t0 = time.perf_counter()
            W.why(a, it["id"], {"": Path(".")}, git_dir=Path(gd), rev="HEAD")
            ms.append((time.perf_counter() - t0) * 1000)
        passes[name] = {"p50": pct(ms, 0.5), "p95": pct(ms, 0.95), "max": round(max(ms), 1), "n": len(ms)}
    report = {"load_1min": round(os.getloadavg()[0], 1), **passes}
    Path(out).write_text(json.dumps(report, indent=1))
    print(json.dumps(report, indent=1))


if __name__ == "__main__":
    main()
