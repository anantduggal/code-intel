"""Score a code-intel graph's TS/JS call edges against a compiler call-edge truth table.

The truth is a TSV, one row per call site the TypeScript checker binds:

    caller_file  caller_name  caller_line  callee_file  callee_name  callee_line  kind  site_line

Paths are relative to the analysed repository. Lines are 1-based. ``caller_name`` is ``<module>`` for top-level
code, and ``kind`` is call / new / jsx / ref / iface / impl / extends / get / decorator / tagged.
``ts_calls_oracle.mjs`` next to this file writes it: one walk of a ``ts.createProgram`` per tsconfig, binding each
site with ``checker.getSymbolAtLocation`` and following aliases. It needs Node and the JS compiler API (typescript
5.x or 6.x, not 7), and never loads TypeScript from the analysed repository:

    node eval/oracle/ts_calls_oracle.mjs REPO --tsconfig packages/a/tsconfig.json --typescript TS_DIR --out truth.tsv

Mapping: an endpoint (file, line) maps to the innermost graph symbol in that file whose [start_line, end_line]
holds the line. A ``<module>`` caller maps to the File node. Graph call-like edges are CALLS, RENDERS and USES_HOOK.

Metrics:
  def_recall    truth callee declarations that map to some graph symbol
  fn_recall     truth (caller function, callee) pairs present as a graph call-like edge between the mapped nodes
  fn_precision  graph call-like edges from a function-like symbol, between files the truth covers, that the
                truth confirms
  zero_caller   truth callees with an in-repo caller that have no graph call-like in-edge (impact misses)

With --tests, per test file instead (most test calls sit in anonymous describe/it callbacks, so per function says
little; impact lists test FILES):
  test_recall       truth (test file, src callee) pairs reached by a graph call-like edge from any node in the file
  test_precision    graph (test file, src symbol) pairs, for test files the truth covers, that the truth confirms
  test_zero_caller  src callees a test calls that have no graph call-like in-edge at all

    python -m eval.oracle.ts_truth --graph <dir> --truth truth.tsv [--prefix frontend/] [--kinds call,new,jsx] [--tests]
"""

from __future__ import annotations

import argparse
import bisect
import csv
import json
import math
import re
import sys
from collections import defaultdict
from pathlib import Path

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph_diff import load_graph

FN_KINDS = {NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.COMPONENT, NodeKind.HOOK, NodeKind.CLASS, NodeKind.CONSTANT}
CALL_LIKE = {EdgeType.CALLS, EdgeType.RENDERS, EdgeType.USES_HOOK}
_TEST_PATH = re.compile(r"(^|/)(__tests__|tests?|__mocks__)/|\.(test|spec|test-d)\.[cm]?[jt]sx?$")


def is_test_path(path: str) -> bool:
    return bool(_TEST_PATH.search(path))


def wilson(k: int, n: int, z: float = 1.96) -> list[float]:
    if n == 0:
        return [float("nan")] * 2
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return [round(c - h, 4), round(c + h, 4)]


def _ratio(k: int, n: int) -> dict:
    return {"hit": k, "n": n, "rate": round(k / n, 4) if n else None, "ci95": wilson(k, n)}


class SymbolIndex:
    """Innermost graph symbol by (file, line)."""

    def __init__(self, graph, prefix: str) -> None:
        self.prefix = prefix
        self.by_file: dict[str, list[tuple[int, int, str]]] = defaultdict(list)
        self.file_node: dict[str, str] = {}
        self.kind: dict[str, str] = {}
        for n in graph.iter_nodes():
            if not n.file_path.startswith(prefix):
                continue
            rel = n.file_path[len(prefix):]
            self.kind[n.id] = n.kind
            if n.kind == NodeKind.FILE:
                self.file_node[rel] = n.id
            elif n.kind in FN_KINDS and n.start_line:
                self.by_file[rel].append((n.start_line, n.end_line or n.start_line, n.id))
        self._starts = {}
        for rel, spans in self.by_file.items():
            spans.sort()
            self._starts[rel] = [s for s, _e, _i in spans]

    def at(self, rel: str, line: int) -> str | None:
        spans = self.by_file.get(rel)
        if not spans:
            return None
        best = None
        for k in range(bisect.bisect_right(self._starts[rel], line) - 1, -1, -1):
            s, e, nid = spans[k]
            if s <= line <= e and (best is None or (s >= best[0] and e <= best[1])):
                best = (s, e, nid)
        return best[2] if best else None


def load_truth(path: Path, kinds: set[str], scope) -> list[dict]:
    with open(path, newline="") as f:
        rows = [r for r in csv.DictReader(f, delimiter="\t") if r["kind"] in kinds]
    return [r for r in rows if scope(r["caller_file"]) and not r["callee_file"].endswith(".d.ts")]


def score(graph, rows: list[dict], prefix: str, caller_scope=lambda path: True) -> dict:
    idx = SymbolIndex(graph, prefix)
    covered = {r["caller_file"] for r in rows} | {r["callee_file"] for r in rows}

    callees: set[tuple[str, int]] = set()
    pairs: set[tuple[str, str]] = set()
    unmapped_pairs = 0
    truth_callee_nodes: set[str] = set()
    for r in rows:
        callee = idx.at(r["callee_file"], int(r["callee_line"]))
        callees.add((r["callee_file"], int(r["callee_line"])))
        if r["caller_name"] == "<module>":
            caller = None
        else:
            caller = idx.at(r["caller_file"], int(r["caller_line"]))
        if callee is not None:
            truth_callee_nodes.add(callee)
        if r["caller_name"] == "<module>":
            continue
        if caller is None or callee is None:
            unmapped_pairs += 1
            pairs.add((f"?{r['caller_file']}:{r['caller_line']}", f"?{r['callee_file']}:{r['callee_line']}"))
            continue
        if caller != callee:
            pairs.add((caller, callee))

    edges: set[tuple[str, str]] = set()
    in_edges: dict[str, int] = defaultdict(int)
    for e in graph.iter_edges():
        if e.type in CALL_LIKE:
            edges.add((e.source_id, e.target_id))
            in_edges[e.target_id] += 1

    def_hit = sum(1 for f, line in callees if idx.at(f, line) is not None)
    fn_hit = [p for p in pairs if p in edges]
    rel = lambda nid: nid.split(":", 1)[0][len(prefix):]  # noqa: E731
    # A predicted edge is judged only if the truth enumerated its caller's calls: the caller passes the same scope
    # as the truth rows. Without this, `--under` judged every edge between two callee-side files too: on the
    # held-out TanStack packages, query-core -> query-core edges counted as false positives (precision 0.35).
    pred = [
        (s, t) for s, t in edges
        if idx.kind.get(s) in FN_KINDS and idx.kind.get(t) is not None
        and rel(s) in covered and rel(t) in covered and caller_scope(rel(s))
    ]
    confirmed = [p for p in pred if p in pairs]
    zero = [n for n in truth_callee_nodes if not in_edges.get(n)]
    return {
        "rows": len(rows),
        "def_recall": _ratio(def_hit, len(callees)),
        "fn_recall": _ratio(len(fn_hit), len(pairs)),
        "fn_precision": _ratio(len(confirmed), len(pred)),
        "zero_caller": _ratio(len(zero), len(truth_callee_nodes)),
        "unmapped_pairs": unmapped_pairs,
        "missed": sorted(p for p in pairs if p not in edges),
        "extra": sorted(p for p in pred if p not in pairs),
    }


def score_tests(graph, rows: list[dict], prefix: str) -> dict:
    """Test -> src coverage per test file (see the module docstring)."""
    idx = SymbolIndex(graph, prefix)
    pairs: set[tuple[str, str]] = set()
    test_files: set[str] = set()
    for r in rows:
        if not is_test_path(r["caller_file"]) or is_test_path(r["callee_file"]):
            continue
        test_files.add(r["caller_file"])
        callee = idx.at(r["callee_file"], int(r["callee_line"]))
        if callee is not None:
            pairs.add((r["caller_file"], callee))
    reached: set[tuple[str, str]] = set()
    in_edges: dict[str, int] = defaultdict(int)
    for e in graph.iter_edges():
        if e.type not in CALL_LIKE:
            continue
        in_edges[e.target_id] += 1
        src, dst = graph.get_node(e.source_id), graph.get_node(e.target_id)
        if src is None or dst is None or not src.file_path.startswith(prefix):
            continue
        rel_src, rel_dst = src.file_path[len(prefix):], dst.file_path[len(prefix):]
        if rel_src in test_files and not is_test_path(rel_dst) and dst.kind in FN_KINDS:
            reached.add((rel_src, e.target_id))
    callees = {c for _f, c in pairs}
    return {
        "test_rows": len(rows),
        "test_recall": _ratio(len(pairs & reached), len(pairs)),
        "test_precision": _ratio(len(pairs & reached), len(reached)),
        "test_zero_caller": _ratio(sum(1 for c in callees if not in_edges.get(c)), len(callees)),
        "test_missed": sorted(pairs - reached),
        "test_extra": sorted(reached - pairs),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--graph", required=True, help="graph directory (holding graph.pickle) or the pickle itself")
    ap.add_argument("--truth", required=True, type=Path)
    ap.add_argument("--prefix", default="frontend/", help="graph path prefix of the analysed repo (default frontend/)")
    ap.add_argument("--kinds", default="call,new,jsx")
    ap.add_argument("--scope", choices=("src", "all"), default="src", help="src: callers outside test files")
    ap.add_argument("--under", action="append", default=[], help="only callers under this path (repeatable)")
    ap.add_argument("--samples", type=int, default=0)
    ap.add_argument("--tests", action="store_true", help="score test-file callers per file (test_recall, ...)")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)

    def scope(path: str) -> bool:
        if a.scope == "src" and is_test_path(path):
            return False
        return not a.under or any(path.startswith(u.rstrip("/") + "/") for u in a.under)

    if a.tests:
        under = lambda p: not a.under or any(p.startswith(u.rstrip("/") + "/") for u in a.under)  # noqa: E731
        trep = score_tests(load_graph(a.graph), load_truth(a.truth, set(a.kinds.split(",")), under), a.prefix)
        print(f"truth rows {trep['test_rows']} ({a.kinds}, test callers per file)")
        for k in ("test_recall", "test_precision", "test_zero_caller"):
            m = trep[k]
            print(f"  {k:16} {m['rate']}  ({m['hit']}/{m['n']})  ci95 {m['ci95']}")
        for label in ("test_missed", "test_extra"):
            for p in trep[label][: a.samples]:
                print(f"  {label}: {p[0]} -> {p[1]}")
        return 0
    rows = load_truth(a.truth, set(a.kinds.split(",")), scope)
    rep = score(load_graph(a.graph), rows, a.prefix, caller_scope=scope)
    if a.json:
        out = {k: v for k, v in rep.items() if k not in ("missed", "extra")}
        out["missed"] = rep["missed"][: a.samples]
        out["extra"] = rep["extra"][: a.samples]
        json.dump(out, sys.stdout, indent=1)
        print()
        return 0
    print(f"truth rows {rep['rows']} ({a.kinds}, scope {a.scope}{', under ' + ','.join(a.under) if a.under else ''})")
    for k in ("def_recall", "fn_recall", "fn_precision", "zero_caller"):
        m = rep[k]
        print(f"  {k:13} {m['rate']}  ({m['hit']}/{m['n']})  ci95 {m['ci95']}")
    for label in ("missed", "extra"):
        for p in rep[label][: a.samples]:
            print(f"  {label}: {p[0]} -> {p[1]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
