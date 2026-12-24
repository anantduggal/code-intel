"""Check overview's counts against a brute-force recomputation: every node and edge in Python, plain loops.

    python eval/overview/check.py .code-intel/graph.db [MAX_TARGETS]

Targets: the repository, and every folder and file in the graph (or MAX_TARGETS of them, evenly spaced). For each,
it recomputes the counts the answer shows and compares them with ``overview``'s:
- used by and depends on: edges per outside place;
- external: importing files per package;
- tests: test uses of the area;
- entry points used from outside: outside files per symbol;
- most called: each listed symbol's caller count.

It shares only the definitions the answer is specified by (which edges count, what a test is, what an area holds),
not the code that counts.
Exit status 1 when any target differs.
"""

from __future__ import annotations

import os
import sys
from collections import Counter, defaultdict
from collections.abc import Callable

from code_intel.advanced.overview import overview
from code_intel.advanced.resolve import SYMBOL_KINDS
from code_intel.advanced.tests_for import is_test_file
from code_intel.advanced.trace import TRACE_EDGE_TYPES
from code_intel.db import GraphStore

_HELD = {*SYMBOL_KINDS, "File"}
_EVERYTHING = 10**6


def _is_test(marked: object, path: str) -> bool:
    return bool(marked) or is_test_file(path)


class Graph:
    """Every node (name, kind, file_path, is_test) and every edge overview counts, loaded once."""

    def __init__(self, adapter: GraphStore) -> None:
        rows = adapter.query("SELECT n.id, n.name, n.kind, n.file_path, n.is_test FROM CodeNode n")
        self.nodes = {r[0]: (r[1] or "", r[2] or "", r[3] or "", r[4]) for r in rows}
        types = {*TRACE_EDGE_TYPES, "MEMBER_OF"}
        rows = adapter.query(
            "SELECT x.id, r.type, y.id FROM Link r JOIN CodeNode x ON x.num = r.source JOIN CodeNode y ON y.num = r.target"
        )
        self.edges = [(x, t, y) for x, t, y in rows if t in types]
        self.paths = sorted({p for _, kind, p, _ in self.nodes.values() if kind in ("Folder", "File")})

    def area(self, target: str) -> tuple[set[str], Callable[[str], str]]:
        """The area's node ids, and how a path outside it is grouped (its folder; its file, next to a file)."""
        t = target.strip("/")
        if not t:
            return {i for i, n in self.nodes.items() if n[1] in _HELD}, _folder
        if any(kind == "File" and path == t for _, kind, path, _ in self.nodes.values()):
            return {i for i, n in self.nodes.items() if n[1] in _HELD and n[2] == t}, lambda p: p
        return {i for i, n in self.nodes.items() if n[1] in _HELD and n[2].startswith(t + "/")}, _folder

    def expected(self, target: str) -> dict[str, object]:
        """The counts for ``target``, by brute force."""
        area, place = self.area(target)
        callers: defaultdict[str, set[str]] = defaultdict(set)
        outside: defaultdict[str, set[str]] = defaultdict(set)
        external: defaultdict[str, set[str]] = defaultdict(set)
        used_by: Counter[str] = Counter()
        depends: Counter[str] = Counter()
        tests = 0
        for x, etype, y in self.edges:
            if etype == "MEMBER_OF":
                continue
            (_, _, x_path, x_mark), (y_name, y_kind, y_path, y_mark) = self.nodes[x], self.nodes[y]
            if x in area and y not in area:
                if y_kind == "ExternalModule":
                    external[y_name].add(x_path)
                elif not is_test_file(y_path):
                    depends[place(y_path)] += 1
            if y not in area:
                continue
            x_test = _is_test(x_mark, x_path)
            if etype == "CALLS" and (not x_test or y_mark):
                callers[y].add(x)
            if x in area:
                continue
            if x_test:
                tests += 1
            else:
                used_by[place(x_path)] += 1
                outside[y].add(x_path)
        code = [i for i in area if self.nodes[i][1] != "File" and not self.nodes[i][3]]
        listable = set(code) if code else {i for i in area if self.nodes[i][1] != "File"}
        return {
            "used_by": dict(used_by),
            "depends_on": dict(depends),
            "external": {k: len(v) for k, v in external.items()},
            "tests": tests,
            "entry": {i: _used_from(len(f)) for i, f in outside.items() if i in listable},
            "callers": {i: len(c) for i, c in callers.items()},
        }


def _folder(path: str) -> str:
    return os.path.dirname(path) or "."


def _used_from(files: int) -> str:
    return f"used from {files} file{'' if files == 1 else 's'} outside"


def answered(adapter: GraphStore, target: str) -> dict[str, object] | None:
    """The same counts, as ``overview`` gives them with no limit (None when the target is an error)."""
    r = overview(adapter, target, limit=_EVERYTHING)
    if r.error:
        return None
    return {
        "used_by": {p.name: p.uses for p in r.used_by},
        "depends_on": {p.name: p.uses for p in r.depends_on},
        "external": {p.name: p.files for p in r.external},
        "tests": r.tested_by.uses if r.tested_by else 0,
        "entry": {x.node.id: x.why for x in r.entry_points if x.why.startswith("used from")},
        "most": {x.node.id: int(x.why.split()[0]) for x in r.most_called},
    }


def differences(got: dict[str, object], want: dict[str, object]) -> list[str]:
    """The names of the counts that differ (most called: every listed symbol's count is its caller count)."""
    diffs = [k for k in ("used_by", "depends_on", "external", "tests", "entry") if got[k] != want[k]]
    callers = want["callers"]
    assert isinstance(callers, dict) and isinstance(got["most"], dict)
    if any(callers.get(i) != n for i, n in got["most"].items()):
        diffs.append("most")
    return diffs


def main(argv: list[str]) -> int:
    adapter = GraphStore(argv[1])
    adapter.init_db(read_only=True)
    graph = Graph(adapter)
    cap = int(argv[2]) if len(argv) > 2 else len(graph.paths)
    targets = ["", *graph.paths[:: max(1, len(graph.paths) // max(cap, 1))][:cap]]
    compared = entries = 0
    failed: list[tuple[str, list[str]]] = []
    for target in targets:
        got = answered(adapter, target)
        if got is None:
            continue
        compared += 1
        entries += sum(len(v) for v in got.values() if isinstance(v, dict))
        diffs = differences(got, graph.expected(target))
        if diffs:
            failed.append((target, diffs))
    for target, diffs in failed[:10]:
        print(f"DIFF {target!r}: {', '.join(diffs)}")
    print(
        f"{compared} of {len(targets)} targets compared ({entries} entries), {len(failed)} differ; "
        f"{len(graph.nodes)} nodes, {len(graph.edges)} edges"
    )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
