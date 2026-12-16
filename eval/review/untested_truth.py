"""When review says "no test reaches this hub", is it right? Checked against per-test coverage.

``untested-hub-change`` fires on a changed hub (a function in the top decile of fan-in, with at least 5 callers)
that no test reaches. This scores that claim for every hub of a snapshot, in two arms:

| arm | "a test reaches it" means |
|---|---|
| calls4 | a test calls it within 4 reverse CALLS hops (the search review used before) |
| selection | code-intel's test selection finds a test: calls, fixtures, heritage, imports, names (``tests_for``) |

Truth T(f): the tests whose run executed a body line of f (nested definitions excluded), from a coverage file
written with per-test contexts (``pytest --cov=<package> --cov-context=test``). Per arm:

- flagged: hubs the arm calls untested; precision: the share of flagged hubs that no test runs;
- tested hubs flagged: hubs some test runs that the arm calls untested (each is a false alarm);
- listed hits: for tested hubs, the share whose first 12 listed tests include one that runs it (the list a finding
  tells the reviewer to run).

The coverage file is read as SQLite (no coverage package needed). Its absolute paths are matched to the
snapshot's files by suffix.

    python -m eval.review.untested_truth --repo <checkout> --rev <sha the coverage was taken at> --coverage <.coverage>
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import time
from collections import deque
from pathlib import Path
from typing import Any

from code_intel.constants import NodeKind
from code_intel.review.checks import Index, test_id
from code_intel.review.snapshot import SnapshotBuilder

LISTED = 12


def _numbits(blob: bytes) -> list[int]:
    """coverage.py's numbits: bit j of byte i set = line i*8 + j."""
    return [i * 8 + j for i, byte in enumerate(blob) if byte for j in range(8) if byte & (1 << j)]


def coverage_lines(cov: Path) -> dict[str, dict[str, set[int]]]:
    """{absolute file path: {test id: lines its run (setup included) executed}}."""
    db = sqlite3.connect(f"file:{cov}?mode=ro", uri=True)
    files = dict(db.execute("select id, path from file"))
    contexts = {i: re.sub(r"\[.*\]$", "", c.split("|", 1)[0]) for i, c in db.execute("select id, context from context")}
    out: dict[str, dict[str, set[int]]] = {}
    for fid, cid, blob in db.execute("select file_id, context_id, numbits from line_bits"):
        if contexts.get(cid):
            out.setdefault(files[fid], {}).setdefault(contexts[cid], set()).update(_numbits(blob))
    for fid, cid, a, b in db.execute("select file_id, context_id, fromno, tono from arc"):
        if contexts.get(cid):
            out.setdefault(files[fid], {}).setdefault(contexts[cid], set()).update(n for n in (a, b) if n > 0)
    return out


def truth(ix: Index, cov: dict[str, dict[str, set[int]]], sid: str, by_path: dict[str, str]) -> set[str]:
    n = ix.symbols[sid]
    per_test = cov.get(by_path.get(n.file_path, ""), {})
    a, b = (n.start_line or 0) + 1, n.end_line or 0
    nested = [
        (m.start_line or 0, m.end_line or 0)
        for m in ix.by_file.get(n.file_path, [])
        if m.id != sid and a <= (m.start_line or 0) and (m.end_line or 0) <= b
    ]
    body = {ln for ln in range(a, b + 1) if not any(s <= ln <= e for s, e in nested)}
    return {t for t, lines in per_test.items() if lines & body}


def calls4(ix: Index, sid: str, depth: int = 4, limit: int = LISTED) -> list[str]:
    """The search review used before the test selection: tests within *depth* reverse CALLS hops, nearest first."""
    found: list[str] = []
    seen = {sid}
    q = deque([(sid, 0)])
    while q and len(found) < limit:
        cur, d = q.popleft()
        if d >= depth:
            continue
        for e in ix.callers(cur):
            if e.source_id in seen:
                continue
            seen.add(e.source_id)
            node = ix.nodes.get(e.source_id)
            if ix.is_test(node) and node is not None and node.kind in (NodeKind.FUNCTION, NodeKind.METHOD) and node.name.startswith("test"):
                found.append(test_id(node))
            q.append((e.source_id, d + 1))
    return found


def _runs(listed: list[str], true: set[str]) -> bool:
    """A listed id names a test that ran: ids are matched by suffix (coverage ids are relative to where pytest ran)."""
    return any(lid == t or lid.endswith("/" + t) for lid in listed for t in true)


def run(repo: Path, rev: str, cov_path: Path, min_fan_in: int | None = None) -> dict[str, Any]:
    t0 = time.perf_counter()
    with SnapshotBuilder(repo) as builder:
        snap = builder.at(rev)
    ix = Index.of(snap)
    build_s = time.perf_counter() - t0
    cov = coverage_lines(cov_path)
    by_path = {p: a for p in {n.file_path for n in ix.symbols.values()} for a in cov if a.endswith("/" + p)}
    hub_min = ix.hub_threshold() if min_fan_in is None else min_fan_in  # the rule's threshold, or a wider set
    hubs = sorted(
        sid
        for sid, n in ix.symbols.items()
        if n.kind in (NodeKind.FUNCTION, NodeKind.METHOD) and not ix.is_test(n) and n.file_path in by_path and ix.fan_in(sid) >= hub_min
    )
    arms: dict[str, dict[str, Any]] = {
        a: {"flagged": 0, "flagged_untested": 0, "tested_flagged": 0, "listed_hits": 0, "seconds": 0.0} for a in ("calls4", "selection")
    }
    tested = 0
    wrong: dict[str, list[str]] = {"calls4": [], "selection": []}
    for sid in hubs:
        true = truth(ix, cov, sid, by_path)
        tested += bool(true)
        for arm in arms:
            t = time.perf_counter()
            listed = calls4(ix, sid) if arm == "calls4" else ix.tests_reaching(sid, limit=LISTED)
            arms[arm]["seconds"] += time.perf_counter() - t
            if not listed:
                arms[arm]["flagged"] += 1
                arms[arm]["flagged_untested"] += not true
                if true:
                    arms[arm]["tested_flagged"] += 1
                    wrong[arm].append(sid)
            elif true and _runs(listed, true):
                arms[arm]["listed_hits"] += 1
    for a in arms.values():
        a["precision"] = round(a["flagged_untested"] / a["flagged"], 3) if a["flagged"] else None
        a["listed_hit_rate"] = round(a["listed_hits"] / tested, 3) if tested else None
        a["seconds"] = round(a["seconds"], 2)
    return {
        "repo": repo.name,
        "rev": rev,
        "hub_threshold": hub_min,
        "hubs": len(hubs),
        "hubs_tested": tested,
        "hubs_untested": len(hubs) - tested,
        "snapshot_build_s": round(build_s, 1),
        "arms": arms,
        "tested_but_flagged": {a: [s.split(":", 2)[1] if s.count(":") >= 2 else s for s in v][:15] for a, v in wrong.items()},
    }


def table(res: dict[str, Any]) -> str:
    rows = [
        f"{res['repo']} at {res['rev']}: {res['hubs']} functions with fan-in >= {res['hub_threshold']}, "
        f"{res['hubs_tested']} run by a test, {res['hubs_untested']} by none",
        "",
        "| arm | flagged untested | of which no test runs | precision | tested hubs flagged | listed tests include one that runs it | seconds |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for arm, a in res["arms"].items():
        rows.append(
            f"| {arm} | {a['flagged']} | {a['flagged_untested']} | {a['precision']} | {a['tested_flagged']} | "
            f"{a['listed_hits']}/{res['hubs_tested']} ({a['listed_hit_rate']}) | {a['seconds']} |"
        )
    return "\n".join(rows)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m eval.review.untested_truth", description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--repo", type=Path, required=True)
    ap.add_argument("--rev", required=True, help="the commit the coverage file was taken at")
    ap.add_argument("--coverage", type=Path, required=True)
    ap.add_argument("--min-fan-in", type=int, help="score every function with this many callers (default: the hub threshold)")
    ap.add_argument("--out", type=Path)
    args = ap.parse_args(argv)
    res = run(args.repo.resolve(), args.rev, args.coverage, args.min_fan_in)
    print(table(res))
    if args.out:
        args.out.write_text(json.dumps(res, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
