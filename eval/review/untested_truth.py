"""When review says "no test reaches this hub", is it right? Checked against per-test coverage.

``untested-hub-change`` fires on a changed hub (a function in the top decile of fan-in, with at least 5 callers)
that no test reaches. This scores that claim for every hub of a snapshot (or, with ``--min-fan-in``, for every
function with that many callers), in two arms:

| arm | "a test reaches it" means |
|---|---|
| calls4 | a test calls it within 4 reverse CALLS hops (the search review used before) |
| selection | code-intel's test selection finds a test: calls, fixtures, heritage, imports, names (``tests_for``) |

Truth T(f): the tests whose run executed a body line of f (nested definitions excluded), from a coverage file
written with per-test contexts (``pytest --cov=<package> --cov-context=test``). Per arm:

- flagged: functions the arm calls untested; precision: the share of them that no test runs;
- tested flagged: functions some test runs that the arm calls untested (each is a false alarm);
- listed hits: for tested functions, the share whose first 12 listed tests include one that runs it (the list a
  finding tells the reviewer to run).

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
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path

from code_intel.constants import NodeKind
from code_intel.models import Node
from code_intel.review.checks import Index, qual_of, span
from code_intel.review.snapshot import SnapshotBuilder

LISTED = 12
Coverage = dict[str, dict[str, set[int]]]  # absolute file path -> test id -> lines its run executed


@dataclass
class ArmScore:
    """How one arm's "no test reaches it" fares against coverage."""

    flagged: int = 0
    flagged_untested: int = 0
    tested_flagged: int = 0
    listed_hits: int = 0
    seconds: float = 0.0
    precision: float | None = None
    listed_hit_rate: float | None = None
    wrongly_flagged: list[str] = field(default_factory=list)  # the first 15 tested functions called untested

    def add(self, name: str, listed: list[str], true: set[str]) -> None:
        """Score one function: the ids the arm lists for it against the tests that run it."""
        if listed:
            self.listed_hits += bool(true) and _runs(listed, true)
            return
        self.flagged += 1
        self.flagged_untested += not true
        if true:
            self.tested_flagged += 1
            self.wrongly_flagged += [name][: 15 - len(self.wrongly_flagged)]

    def close(self, tested: int) -> None:
        """Fill the rates, once every function is scored."""
        self.precision = round(self.flagged_untested / self.flagged, 3) if self.flagged else None
        self.listed_hit_rate = round(self.listed_hits / tested, 3) if tested else None
        self.seconds = round(self.seconds, 2)


@dataclass
class Result:
    repo: str
    rev: str
    hub_threshold: int  # the fan-in a function needs to be scored
    hubs: int
    hubs_tested: int
    snapshot_build_s: float
    arms: dict[str, ArmScore]


def _numbits(blob: bytes) -> list[int]:
    """coverage.py's numbits: bit j of byte i set = line i*8 + j."""
    return [i * 8 + j for i, byte in enumerate(blob) if byte for j in range(8) if byte & (1 << j)]


def coverage_lines(cov: Path) -> Coverage:
    """{absolute file path: {test id: lines its run (setup included) executed}}, from line or arc data."""
    db = sqlite3.connect(f"file:{cov}?mode=ro", uri=True)
    files = dict(db.execute("select id, path from file"))
    contexts = {i: re.sub(r"\[.*\]$", "", c.split("|", 1)[0]) for i, c in db.execute("select id, context from context")}
    out: Coverage = {}

    def add(fid: int, cid: int, lines: list[int]) -> None:
        if contexts.get(cid):
            out.setdefault(files[fid], {}).setdefault(contexts[cid], set()).update(lines)

    for fid, cid, blob in db.execute("select file_id, context_id, numbits from line_bits"):
        add(fid, cid, _numbits(blob))
    for fid, cid, a, b in db.execute("select file_id, context_id, fromno, tono from arc"):
        add(fid, cid, [n for n in (a, b) if n > 0])
    return out


def body_lines(ix: Index, sid: str) -> set[int]:
    """The lines of a function's body, without its def line and the lines of definitions nested in it."""
    n = ix.symbols[sid]
    first, last = span(n)
    nested = [span(m) for m in ix.by_file.get(n.file_path, []) if m.id != sid and first < (m.start_line or 0) and (m.end_line or 0) <= last]
    return {ln for ln in range(first + 1, last + 1) if not any(a <= ln <= b for a, b in nested)}


def truth(ix: Index, per_test: dict[str, set[int]], sid: str) -> set[str]:
    """The tests whose run executed a body line of *sid* (*per_test*: the coverage of its file)."""
    body = body_lines(ix, sid)
    return {t for t, lines in per_test.items() if lines & body}


def _test_id(node: Node) -> str:
    """The id the old search listed: ``path::Class::test``."""
    return f"{node.file_path}::{qual_of(node.id).replace('.', '::')}"


def _is_test_function(ix: Index, node: Node) -> bool:
    return ix.is_test(node) and node.kind in (NodeKind.FUNCTION, NodeKind.METHOD) and node.name.startswith("test")


def calls4(ix: Index, sid: str, depth: int = 4, limit: int = LISTED) -> list[str]:
    """The search review used before the test selection: tests within *depth* reverse CALLS hops, nearest first."""
    found: list[str] = []
    seen = {sid}
    queue = deque([(sid, 0)])
    while queue and len(found) < limit:
        cur, d = queue.popleft()
        for src in (e.source_id for e in ix.callers(cur) if d < depth and e.source_id not in seen):
            seen.add(src)
            node = ix.nodes.get(src)
            if node is not None and _is_test_function(ix, node):
                found.append(_test_id(node))
            queue.append((src, d + 1))
    return found


ARMS: dict[str, Callable[[Index, str], list[str]]] = {
    "calls4": calls4,
    "selection": lambda ix, sid: ix.tests_reaching(sid, limit=LISTED),
}


def _runs(listed: list[str], true: set[str]) -> bool:
    """A listed id names a test that ran: ids are matched by suffix (coverage ids are relative to where pytest ran)."""
    return any(lid == t or lid.endswith("/" + t) for lid in listed for t in true)


def _scored(ix: Index, by_path: dict[str, str], min_fan_in: int) -> list[str]:
    """The non-test functions with *min_fan_in* callers whose file the coverage measured."""
    return sorted(
        sid
        for sid, n in ix.symbols.items()
        if n.kind in (NodeKind.FUNCTION, NodeKind.METHOD) and not ix.is_test(n) and n.file_path in by_path and ix.fan_in(sid) >= min_fan_in
    )


def run(repo: Path, rev: str, cov_path: Path, min_fan_in: int | None = None) -> Result:
    t0 = time.perf_counter()
    with SnapshotBuilder(repo) as builder:
        ix = Index.of(builder.at(rev))
        build_s = round(time.perf_counter() - t0, 1)
        cov = coverage_lines(cov_path)
        by_path = {p: a for p in {n.file_path for n in ix.symbols.values()} for a in cov if a.endswith("/" + p)}
        threshold = ix.hub_threshold() if min_fan_in is None else min_fan_in  # the rule's threshold, or a wider set
        scored = _scored(ix, by_path, threshold)
        res = Result(repo.name, rev, threshold, len(scored), 0, build_s, {a: ArmScore() for a in ARMS})
        for sid in scored:
            true = truth(ix, cov[by_path[ix.symbols[sid].file_path]], sid)
            res.hubs_tested += bool(true)
            for name, tests in ARMS.items():
                t = time.perf_counter()
                listed = tests(ix, sid)
                res.arms[name].seconds += time.perf_counter() - t
                res.arms[name].add(qual_of(sid), listed, true)
    for arm in res.arms.values():
        arm.close(res.hubs_tested)
    return res


def table(res: Result) -> str:
    rows = [
        f"{res.repo} at {res.rev}: {res.hubs} functions with fan-in >= {res.hub_threshold}, "
        f"{res.hubs_tested} run by a test, {res.hubs - res.hubs_tested} by none",
        "",
        "| arm | flagged untested | of which no test runs | precision | tested flagged | listed tests include one that runs it | seconds |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for name, a in res.arms.items():
        rows.append(
            f"| {name} | {a.flagged} | {a.flagged_untested} | {a.precision} | {a.tested_flagged} | "
            f"{a.listed_hits}/{res.hubs_tested} ({a.listed_hit_rate}) | {a.seconds} |"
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
        args.out.write_text(json.dumps(asdict(res), indent=2) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
