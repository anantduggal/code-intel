"""One label for every call place of a repository, judged by the language's own compiler.

  linked    the graph has a call link from the code around the place to a definition the compiler names; ``possible``
            when the only such link is one ``impact`` does not call certain (confidence below 0.7)
  outside   every definition is outside the repository: the standard library, a dependency, a builtin
  runtime   the compiler names no definition: a function value held in a parameter, a field or a variable
  MISSING   the compiler names a definition in the repository and the graph has no such link
  unread    the compiler gives no answer: code this build leaves out (a feature or a platform that is off), or a name
            it cannot resolve (a dependency that is not installed)

The compiler's side is a JSON-lines file, one row per call place (file, 1-based line, 0-based col, name, shape,
targets [[file, line, name]], why there is no target). It never sees the graph. Its writers:

  TypeScript  node eval/oracle/ts_calls_oracle.mjs REPO --typescript TS_DIR --out edges.tsv --sites sites.jsonl
  Go          go run . REPO > sites.jsonl                 (in eval/oracle/go_sites)
  Rust        python -m eval.oracle.rust_sites --index index.scip --repo REPO --out sites.jsonl

Links are judged by the same rows: a certain link is ``wrong`` when the compiler read the code of its source symbol and
binds no call there to the link's target.

    python -m eval.oracle.call_places --sites sites.jsonl --graph GRAPH_DIR [--out places.jsonl] [--samples 10]
"""

from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from collections.abc import Iterable
from pathlib import Path
from typing import Any

CERTAIN = 0.7  # impact's own line for WILL BREAK (code_intel/mcp/tools/impact.py)
CALL_LINKS = frozenset({"CALLS", "RENDERS", "USES_HOOK"})
# From a class to the constructor it runs, from a test to the fixture that pytest runs: links for which no call is written anywhere
NO_CALL_WRITTEN = frozenset({"constructor_init", "fixture"})
_RUNS_LATER = frozenset({"Function", "Method", "Class", "Component", "Hook"})  # code in one is not the file's own
_CONTAINERS = frozenset({"File", "Folder", "ExternalModule", "Community", "Process", "Endpoint"})


class GraphIndex:
    """Symbols by place and call links by (source, target), from a built graph."""

    def __init__(self, graph: Any) -> None:
        self.spans: dict[str, list[tuple[int, int, str, str]]] = defaultdict(list)  # file -> (start, end, id, name)
        self.file_node: dict[str, str] = {}
        self.file_of: dict[str, str] = {}
        self.span_of: dict[str, tuple[int, int]] = {}
        for n in graph.iter_nodes():
            kind = str(n.kind)
            self.file_of[n.id] = n.file_path
            if kind == "File":
                self.file_node[n.file_path] = n.id
            elif kind not in _CONTAINERS and n.start_line:
                self.span_of[n.id] = (n.start_line, n.end_line or n.start_line)
                self.spans[n.file_path].append((n.start_line, n.end_line or n.start_line, n.id, n.name.rsplit(".", 1)[-1].rstrip("!")))
        self.kind = {n.id: str(n.kind) for n in graph.iter_nodes()}
        self.links: dict[tuple[str, str], float] = {}
        # stored as a call of the file, but made from an import statement: true only when the file's own code calls it
        self.import_links: set[tuple[str, str]] = set()
        for e in graph.iter_edges():
            if (e.metadata or {}).get("resolution_tier") in NO_CALL_WRITTEN:
                continue
            if str(e.type) in CALL_LINKS and self.kind.get(e.target_id, "File") not in _CONTAINERS:
                key = (e.source_id, e.target_id)
                if "source_specifier" in (e.metadata or {}):
                    self.import_links.add(key)
                self.links[key] = max(self.links.get(key, 0.0), e.confidence)

    def around(self, file: str, line: int) -> list[str]:
        """Whoever the graph may call the caller: the symbols whose span holds the line, or the file for top-level code."""
        ids = [nid for start, end, nid, _ in self.spans.get(file, ()) if start <= line <= end]
        if file in self.file_node and not any(self.kind[nid] in _RUNS_LATER for nid in ids):
            ids.append(self.file_node[file])
        return ids

    def innermost(self, file: str, line: int) -> str | None:
        """The smallest symbol whose span holds the line, else the file."""
        held = [(end - start, nid) for start, end, nid, _ in self.spans.get(file, ()) if start <= line <= end]
        return min(held)[1] if held else self.file_node.get(file)

    def defined_at(self, file: str, line: int, name: str) -> list[str]:
        """The innermost symbol of that name whose span holds the line (twins of one span all count)."""
        found = [(end - start, nid) for start, end, nid, n in self.spans.get(file, ()) if start <= line <= end and n == name]
        return [nid for size, nid in found if size == min(found)[0]]


def label(place: dict, index: GraphIndex) -> dict:
    """The place with its label, and for a MISSING one what the graph lacks."""
    if not place["targets"]:
        why = place.get("why")
        return {**place, "label": "outside" if why == "outside" else "unread" if why in ("unread", "unresolved") else "runtime"}
    callers = index.around(place["file"], place["line"])
    nodes = [nid for file, line, name in place["targets"] for nid in index.defined_at(file, line, name)]
    best = max((index.links.get((c, t), 0.0) for c in callers for t in nodes), default=0.0)
    inner = index.innermost(place["file"], place["line"])
    if best or inner in nodes:  # a function calling itself is no link: the graph records none on purpose
        return {**place, "label": "linked", **({} if best >= CERTAIN or not best else {"possible": True})}
    if not callers:
        lacks = "the file is not in the graph"
    elif nodes:
        lacks = "no link"
    elif place.get("note") == "interface member":
        lacks = "an interface member is not a symbol"
    elif any(index.innermost(file, line) == inner for file, line, _ in place["targets"]):
        lacks = "the target is nested in the caller's own symbol"
    else:
        lacks = "the target is not a symbol"
    return {**place, "label": "MISSING", "lacks": lacks}


def judge_links(places: Iterable[dict], index: GraphIndex) -> tuple[Counter, list[dict]]:
    """Every link against the compiler: right when some place inside the source symbol binds to the target. A link is
    not judged when the compiler read no call in the source symbol, or left out one with the target's name."""
    bound: set[tuple[str, str]] = set()  # (symbol around a place, what the place binds to)
    unread: set[tuple[str, str]] = set()  # (symbol around an unread place, the name called there)
    read: set[str] = set()
    for p in places:
        around = index.around(p["file"], p["line"])
        if p["label"] == "unread":
            unread.update((source, p["name"]) for source in around)
            continue
        read.update(around)
        nodes = {nid for file, line, name in p["targets"] for nid in index.defined_at(file, line, name)}
        bound.update((source, target) for source in around for target in nodes)
    tally: Counter = Counter()
    wrong = []
    for (source, target), confidence in index.links.items():
        name = target.rsplit(":", 1)[0].rsplit(":", 1)[-1].split("#")[0].rsplit(".", 1)[-1].rstrip("!")
        kind = "certain" if confidence >= CERTAIN else "possible"
        if (source, target) in bound:
            tally[f"{kind}: right"] += 1
        elif source not in read or (source, name) in unread:
            tally[f"{kind}: not judged"] += 1
        elif kind == "certain":
            tally["certain: wrong, an import that is no call" if (source, target) in index.import_links else "certain: wrong"] += 1
            line = index.span_of.get(source, (0, 0))[0]
            wrong.append({"file": index.file_of.get(source, ""), "line": line, "source": source, "target": target})
        else:
            tally["possible: not the declared target"] += 1
    return tally, wrong


def summarise(rows: list[dict], links: Counter, is_test) -> dict:
    """Counts by label (tests apart; ``linked`` by a certain link, ``possible`` by no other than a possible one), the missing ones by
    shape and by what the graph lacks, and the link verdicts."""
    parts: dict[str, Counter] = {"code": Counter(), "tests": Counter()}
    for r in rows:
        parts["tests" if is_test(r["file"]) else "code"]["possible" if r.get("possible") else r["label"]] += 1
    inside = [r for r in rows if r["label"] in ("linked", "MISSING")]
    shapes = Counter(r["shape"] for r in inside)
    missing = [r for r in rows if r["label"] == "MISSING"]
    by_shape = Counter(r["shape"] for r in missing)
    return {
        "places": len(rows),
        **{part: dict(c) for part, c in parts.items()},
        "possible_only": sum(1 for r in rows if r.get("possible")),
        "missing_by_shape": {s: f"{n} of {shapes[s]}" for s, n in by_shape.most_common()},
        "missing_because": dict(Counter(r["lacks"] for r in missing).most_common()),
        "missing_targets": dict(Counter(f"{r['targets'][0][0]}:{r['targets'][0][2]}" for r in missing).most_common(12)),
        "runtime_because": dict(Counter(r.get("why", "") for r in rows if r["label"] == "runtime").most_common()),
        "links": dict(links),
    }


def main(argv: list[str] | None = None) -> int:
    from code_intel.graph_diff import load_graph
    from eval.oracle.ts_truth import is_test_path

    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--sites", required=True, type=Path, help="the compiler's call places, JSON lines")
    ap.add_argument("--graph", required=True, type=Path)
    ap.add_argument("--out", type=Path, help="write every place with its label here, JSON lines")
    ap.add_argument("--wrong", type=Path, help="write the certain links the compiler contradicts here, JSON lines")
    ap.add_argument("--samples", type=int, default=0, help="print N missing places per shape and N wrong links")
    args = ap.parse_args(argv)
    index = GraphIndex(load_graph(args.graph))
    rows = [label(json.loads(line), index) for line in args.sites.read_text().splitlines()]
    links, wrong = judge_links(rows, index)
    for path, data in ((args.out, rows), (args.wrong, wrong)):
        if path:
            path.write_text("".join(json.dumps(r) + "\n" for r in data))
    is_test = lambda f: is_test_path(f) or f.endswith("_test.go") or f.split("/")[0] in ("tests", "benches")  # noqa: E731
    print(json.dumps(summarise(rows, links, is_test), indent=1))
    shown: Counter = Counter()
    for r in rows:
        if r["label"] == "MISSING" and shown[r["shape"]] < args.samples:
            shown[r["shape"]] += 1
            target = r["targets"][0]
            print(f"  missing {r['shape']:10s} {r['file']}:{r['line']} {r['name']} -> {target[0]}:{target[1]} {target[2]} ({r['lacks']})")
    for w in wrong[: args.samples]:
        print(f"  wrong   {w['file']}:{w['line']} {w['source']} -> {w['target']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
